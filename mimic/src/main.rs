//! Replays recorded arena matches through the Rust rules and writes, at every
//! recorded non-forced decision, the RL encoders' `obs`, `history` and legal
//! mask with the chosen action.
//!
//! The arena records public events and per-seat secrets, not its draws. Pass 1
//! searches the draw answers (and menu indices) whose notes reproduce the
//! recorded stream exactly, backtracking when a draw's effect only shows later.
//! The shuffle is not searched: the gun order is read off the recorded shots,
//! ejections, glimpses and phone clues, and each swap is chosen to build it.
//! Pass 2 replays the found answers with an `Observer` and a `History`, as
//! `rl/core/src/vec_env.rs` does, and checks each Idle menu against the
//! recorded legal moves and the recorded choice.
//!
//! Usage: `buckshot-mimic-extract OUT_PREFIX < matches.jsonl`, the JSONL from
//! `python -m buckshot_mimic.dump_matches`. Writes `OUT_PREFIX.obs.f32`,
//! `.history.f32`, `.mask.u8`, `.rows.jsonl` (one row per agent decision) and
//! `.report.jsonl` (one line per match, with the reason a match was skipped).

use std::io::{BufRead, BufWriter, Write};

use buckshot_env::{HISTORY_DIM, HISTORY_LEN, History, NUM_ACTIONS, OBS_DIM, encode_move, encode_obs, write_legal_mask};
use buckshot_rules::view::Observer;
use buckshot_rules::{
    Config, GameEvent, Item, Move, Note, Phase, Request, RoundRules, Seat, Secret, Shell, State, Stepper, Table, request, start,
};
use rayon::prelude::*;
use serde_json::{Value, json};

const MAX_NODES: usize = 2_000_000;

fn seat_n(seat: Seat) -> usize {
    seat.index()
}

fn shell_s(shell: Shell) -> &'static str {
    match shell {
        Shell::Live => "Live",
        Shell::Blank => "Blank",
    }
}

fn item_s(item: Item) -> String {
    format!("{item:?}")
}

fn note_value(note: &Note) -> Value {
    match *note {
        Note::Told { seat, secret } => {
            let secret = match secret {
                Secret::Glimpse { shell } => json!({"_tag": "Glimpse", "shell": shell_s(shell)}),
                Secret::Clue { position, shell } => json!({"_tag": "Clue", "position": position, "shell": shell_s(shell)}),
                Secret::NoClue => json!({"_tag": "NoClue"}),
                Secret::EmptyBriefcase => json!({"_tag": "EmptyBriefcase"}),
            };
            json!({"_tag": "Told", "socket": seat_n(seat), "secret": secret})
        }
        Note::Shown(event) => match event {
            GameEvent::RoundBegan { round, health, first } => {
                json!({"_tag": "RoundBegan", "round": round, "health": health, "first": seat_n(first)})
            }
            GameEvent::GrabbingBegan { seats } => {
                json!({"_tag": "GrabbingBegan", "seats": seats.iter().map(seat_n).collect::<Vec<_>>()})
            }
            GameEvent::Granted { seat, item } => json!({"_tag": "Granted", "seat": seat_n(seat), "item": item_s(item)}),
            GameEvent::Placed { seat, slot, item } => {
                json!({"_tag": "Placed", "seat": seat_n(seat), "slot": slot.index(), "item": item_s(item)})
            }
            GameEvent::GrabbingEnded { seat } => json!({"_tag": "GrabbingEnded", "seat": seat_n(seat)}),
            GameEvent::DistributionDone => json!({"_tag": "DistributionDone"}),
            GameEvent::Loaded { load } => json!({"_tag": "Loaded", "load": {"live": load.live, "blank": load.blank}}),
            GameEvent::TurnSkipped { seat } => json!({"_tag": "TurnSkipped", "seat": seat_n(seat)}),
            GameEvent::JamLifted { seat } => json!({"_tag": "JamLifted", "seat": seat_n(seat)}),
            GameEvent::TurnGiven { seat } => json!({"_tag": "TurnGiven", "seat": seat_n(seat)}),
            GameEvent::PickedUp { seat } => json!({"_tag": "PickedUp", "seat": seat_n(seat)}),
            GameEvent::Fired {
                shooter,
                target,
                shell,
                captured,
                applied,
                health,
            } => json!({
                "_tag": "Fired", "shooter": seat_n(shooter), "target": seat_n(target), "shell": shell_s(shell),
                "captured": format!("{captured:?}"), "applied": applied, "health": health
            }),
            GameEvent::Died { seat } => json!({"_tag": "Died", "seat": seat_n(seat)}),
            GameEvent::Used { seat, owner, slot, item } => json!({
                "_tag": "Used", "seat": seat_n(seat), "owner": seat_n(owner), "slot": slot.index(), "item": item_s(item)
            }),
            GameEvent::Healed { seat, health } => json!({"_tag": "Healed", "seat": seat_n(seat), "health": health}),
            GameEvent::Ejected { seat, shell } => json!({"_tag": "Ejected", "seat": seat_n(seat), "shell": shell_s(shell)}),
            GameEvent::Inverted { seat } => json!({"_tag": "Inverted", "seat": seat_n(seat)}),
            GameEvent::JamApplied { by, target } => json!({"_tag": "JamApplied", "by": seat_n(by), "target": seat_n(target)}),
            GameEvent::DirectionFlipped { direction } => json!({"_tag": "DirectionFlipped", "direction": format!("{direction:?}")}),
            GameEvent::RoundWon { seat, prize } => json!({"_tag": "RoundWon", "seat": seat_n(seat), "prize": prize}),
            GameEvent::MatchConcluded => json!({"_tag": "MatchConcluded"}),
        },
    }
}

fn tag(v: &Value) -> &str {
    v["_tag"].as_str().unwrap_or("")
}

fn shell_of(v: &Value) -> Option<Shell> {
    match v.as_str()? {
        "Live" => Some(Shell::Live),
        "Blank" => Some(Shell::Blank),
        _ => None,
    }
}

fn flip(shell: Shell) -> Shell {
    match shell {
        Shell::Live => Shell::Blank,
        Shell::Blank => Shell::Live,
    }
}

/// The gun order the recorded stream implies for the load whose `Loaded` is
/// at `expected[at]`: shots and ejections (undoing inversions), glimpses and
/// phone clues, the unseen rest filled with the shells left.
fn target_gun(expected: &[Value], at: usize, live: u32, blank: u32) -> Option<Vec<Shell>> {
    let len = (live + blank) as usize;
    let mut order: Vec<Option<Shell>> = vec![None; len];
    let set = |order: &mut Vec<Option<Shell>>, i: usize, s: Shell| -> Option<()> {
        match order.get(i)? {
            Some(old) if *old != s => None,
            _ => {
                order[i] = Some(s);
                Some(())
            }
        }
    };
    let mut pos = 0usize;
    let mut inverted = false;
    for v in &expected[at + 1..] {
        match tag(v) {
            "Loaded" | "RoundBegan" | "MatchConcluded" => break,
            "Inverted" => inverted = !inverted,
            "Fired" | "Ejected" => {
                let s = shell_of(&v["shell"])?;
                set(&mut order, pos, if inverted { flip(s) } else { s })?;
                pos += 1;
                inverted = false;
            }
            "Told" => {
                let secret = &v["secret"];
                match tag(secret) {
                    "Glimpse" => {
                        let s = shell_of(&secret["shell"])?;
                        set(&mut order, pos, if inverted { flip(s) } else { s })?;
                    }
                    "Clue" => {
                        let p = usize::try_from(secret["position"].as_u64()?).ok()?;
                        set(&mut order, pos + p - 1, shell_of(&secret["shell"])?)?;
                    }
                    _ => {}
                }
            }
            _ => {}
        }
    }
    let known_live = order.iter().filter(|s| **s == Some(Shell::Live)).count();
    let known_blank = order.iter().filter(|s| **s == Some(Shell::Blank)).count();
    let mut live_left = (live as usize).checked_sub(known_live)?;
    let mut blank_left = (blank as usize).checked_sub(known_blank)?;
    Some(
        order
            .into_iter()
            .map(|s| {
                s.unwrap_or_else(|| {
                    if live_left > 0 {
                        live_left -= 1;
                        Shell::Live
                    } else {
                        blank_left -= 1;
                        Shell::Blank
                    }
                })
            })
            .collect(),
    )
}

struct Frame {
    /// Each candidate: (answer, next state, next cursor).
    cands: Vec<(u32, State, usize)>,
    next: usize,
}

fn matches_at(expected: &[Value], cursor: usize, notes: &[Note]) -> bool {
    cursor + notes.len() <= expected.len() && notes.iter().zip(&expected[cursor..]).all(|(n, e)| note_value(n) == *e)
}

/// The candidates at `state`: every answer whose notes continue the stream.
fn candidates(config: &Config, state: &State, cursor: usize, expected: &[Value], stepper: &mut Stepper) -> Vec<(u32, State, usize)> {
    let mut out = Vec::new();
    let mut try_n = |n: u32, out: &mut Vec<(u32, State, usize)>| {
        let mut next = *state;
        if stepper.answer(config, &mut next, n) && matches_at(expected, cursor, stepper.notes()) {
            out.push((n, next, cursor + stepper.notes().len()));
        }
    };
    match state.phase {
        Phase::NeedSwap { load, shells, i } if i > 0 => {
            // The next public note must be this load's `Loaded`.
            let Some(at) = expected[cursor..].iter().position(|v| tag(v) != "Told").map(|k| cursor + k) else {
                return out;
            };
            let e = &expected[at];
            if tag(e) != "Loaded" || e["load"]["live"] != json!(load.live) || e["load"]["blank"] != json!(load.blank) {
                return out;
            }
            let Some(target) = target_gun(expected, at, load.live, load.blank) else {
                return out;
            };
            let want = target[i as usize];
            if let Some(j) = (0..=i).find(|&j| shells.nth(j) == Some(want)) {
                try_n(j, &mut out);
            }
        }
        _ => match request(config, state) {
            Request::Draw { range, .. } => {
                for n in 0..=range.extra + 1 {
                    try_n(n, &mut out);
                }
            }
            Request::Choose(menu) => {
                for n in (0..).take(menu.len()) {
                    try_n(n, &mut out);
                }
            }
            Request::Finished | Request::Stuck => {}
        },
    }
    out
}

/// Pass 1: the answers that reproduce the recorded stream, or why none do.
fn search(config: &Config, expected: &[Value]) -> Result<(Vec<u32>, usize), String> {
    let started = start(config);
    let mut cursor0 = 0;
    if !matches_at(expected, 0, started.notes.as_slice()) {
        return Err("start notes differ".into());
    }
    cursor0 += started.notes.as_slice().len();
    let mut stepper = Stepper::default();
    let mut frames: Vec<Frame> = Vec::new();
    let (mut state, mut cursor) = (started.state, cursor0);
    let mut nodes = 0usize;
    let mut backtracks = 0usize;
    loop {
        nodes += 1;
        if nodes > MAX_NODES {
            return Err(format!("search budget exhausted at cursor {cursor}/{}", expected.len()));
        }
        if matches!(state.phase, Phase::Ended) && cursor == expected.len() {
            return Ok((frames.iter().map(|f| f.cands[f.next].0).collect(), backtracks));
        }
        let cands = if matches!(state.phase, Phase::Ended) {
            Vec::new()
        } else {
            candidates(config, &state, cursor, expected, &mut stepper)
        };
        if cands.is_empty() {
            backtracks += 1;
            loop {
                let Some(top) = frames.last_mut() else {
                    return Err(format!(
                        "no answer continues the stream (deepest cursor {cursor}/{})",
                        expected.len()
                    ));
                };
                top.next += 1;
                if top.next < top.cands.len() {
                    let (_, s, c) = top.cands[top.next];
                    state = s;
                    cursor = c;
                    break;
                }
                frames.pop();
            }
            continue;
        }
        let (_, s, c) = cands[0];
        frames.push(Frame { cands, next: 0 });
        state = s;
        cursor = c;
    }
}

fn parse_move(v: &Value) -> Option<Move> {
    let seat = |key: &str| Seat::try_from(u8::try_from(v[key].as_u64()?).ok()?).ok();
    let item = || -> Option<Item> {
        let name = v["i"].as_str()?;
        Item::ORDER.into_iter().find(|it| format!("{it:?}") == name)
    };
    Some(match v["k"].as_str()? {
        "Shoot" => Move::Shoot { target: seat("t")? },
        "Use" => Move::Use { item: item()? },
        "Jam" => Move::Jam { target: seat("t")? },
        "Steal" => Move::Steal {
            owner: seat("o")?,
            item: item()?,
        },
        "StealJam" => Move::StealJam {
            owner: seat("o")?,
            target: seat("t")?,
        },
        _ => return None,
    })
}

struct Sample {
    ordinal: u64,
    socket: usize,
    action: usize,
    obs: Vec<f32>,
    history: Vec<f32>,
    mask: [u8; NUM_ACTIONS],
}

struct Outcome {
    match_id: String,
    result: Result<(Vec<Sample>, usize, usize), String>,
}

/// Pass 2: replay `answers` with the encoders and check every Idle menu.
fn replay(config: &Config, m: &Value, answers: &[u32]) -> Result<(Vec<Sample>, usize), String> {
    let table = Table::TwoSeats;
    let expected = m["expected"].as_array().ok_or("no expected")?;
    let decisions = m["decisions"].as_array().ok_or("no decisions")?;
    let started = start(config);
    let mut state = started.state;
    let mut observer = Observer::new(table);
    let mut history = History::default();
    observer.observe(started.notes.as_slice());
    history.observe(started.notes.as_slice());
    let shown = |notes: &[Note]| notes.iter().filter(|n| matches!(n, Note::Shown(_))).count();
    let mut events = shown(started.notes.as_slice());
    let mut stepper = Stepper::default();
    let mut used = vec![false; decisions.len()];
    let mut samples = Vec::new();
    let mut idle_points = 0;
    for &n in answers {
        if let Phase::Idle { .. } = state.phase {
            let Request::Choose(menu) = request(config, &state) else {
                return Err("idle without a menu".into());
            };
            idle_points += 1;
            let seat = menu.seat();
            let chosen = menu.clamped(n).ok_or("empty menu")?.to_move();
            let action = encode_move(table, seat, chosen).ok_or("chosen move has no action")?;
            let k = decisions
                .iter()
                .enumerate()
                .position(|(k, d)| !used[k] && d["events_before"].as_u64() == Some(events as u64))
                .ok_or_else(|| format!("no recorded decision at events_before={events}"))?;
            used[k] = true;
            let d = &decisions[k];
            if d["socket"].as_u64() != Some(seat_n(seat) as u64) {
                return Err(format!("decision {} seat differs", d["ordinal"]));
            }
            let view = observer.view(config, &state, seat);
            let mut mask = [0u8; NUM_ACTIONS];
            write_legal_mask(&view, &mut mask);
            let mut recorded = [0u8; NUM_ACTIONS];
            for mv in d["moves"].as_array().ok_or("no moves")? {
                let a = parse_move(mv)
                    .and_then(|mv| encode_move(table, seat, mv))
                    .ok_or("recorded move has no action")?;
                recorded[a] = 1;
            }
            if recorded != mask {
                return Err(format!("decision {}: legal mask differs from legal_json", d["ordinal"]));
            }
            let selected = parse_move(&d["selected"])
                .and_then(|mv| encode_move(table, seat, mv))
                .ok_or("bad selected")?;
            if selected != action {
                return Err(format!("decision {}: replayed move differs from selected_move", d["ordinal"]));
            }
            if d["by"].as_str() == Some("agent") {
                let mut obs = vec![0f32; OBS_DIM];
                encode_obs(&view, &mut obs);
                let mut hist = vec![0f32; HISTORY_LEN * HISTORY_DIM];
                history.encode(table, seat, &mut hist);
                samples.push(Sample {
                    ordinal: d["ordinal"].as_u64().unwrap_or(0),
                    socket: seat_n(seat),
                    action,
                    obs,
                    history: hist,
                    mask,
                });
            }
            history.record(seat, chosen);
        }
        if !stepper.answer(config, &mut state, n) {
            return Err("replay answer refused".into());
        }
        observer.observe(stepper.notes());
        history.observe(stepper.notes());
        events += shown(stepper.notes());
    }
    if !matches!(state.phase, Phase::Ended) {
        return Err("replay did not end".into());
    }
    let total_events = expected.iter().filter(|v| tag(v) != "Told").count();
    if events != total_events {
        return Err(format!("replay saw {events} events, recorded {total_events}"));
    }
    if let Some(k) = used.iter().position(|u| !u) {
        return Err(format!("recorded decision {} never reached", decisions[k]["ordinal"]));
    }
    Ok((samples, idle_points))
}

fn process(config: &Config, line: &str) -> Outcome {
    let m: Value = match serde_json::from_str(line) {
        Ok(m) => m,
        Err(e) => {
            return Outcome {
                match_id: String::new(),
                result: Err(format!("bad json: {e}")),
            };
        }
    };
    let match_id = m["match_id"].as_str().unwrap_or("").to_owned();
    let result = (|| {
        if m["secrets_unplaced"].as_u64() != Some(0) {
            return Err("secrets past the event stream".to_owned());
        }
        let expected = m["expected"].as_array().ok_or("no expected")?;
        let (answers, backtracks) = search(config, expected)?;
        let (samples, idle) = replay(config, &m, &answers)?;
        Ok((samples, backtracks, idle))
    })();
    Outcome { match_id, result }
}

fn main() -> std::io::Result<()> {
    let Some(prefix) = std::env::args().nth(1) else {
        eprintln!("usage: buckshot-mimic-extract OUT_PREFIX < matches.jsonl");
        std::process::exit(2);
    };
    let config = Config::new(Table::TwoSeats, &[RoundRules::default_round(); 3]).expect("default config");
    let lines: Vec<String> = std::io::stdin().lock().lines().collect::<Result<_, _>>()?;
    eprintln!("replaying {} matches", lines.len());
    let outcomes: Vec<Outcome> = lines.par_iter().map(|line| process(&config, line)).collect();
    let create = |suffix: &str| std::fs::File::create(format!("{prefix}.{suffix}")).map(BufWriter::new);
    let mut obs_f = create("obs.f32")?;
    let mut hist_f = create("history.f32")?;
    let mut mask_f = create("mask.u8")?;
    let mut rows_f = create("rows.jsonl")?;
    let mut report_f = create("report.jsonl")?;
    let (mut ok, mut bad, mut rows) = (0, 0, 0);
    for o in outcomes {
        match o.result {
            Ok((samples, backtracks, idle)) => {
                ok += 1;
                for s in &samples {
                    for x in &s.obs {
                        obs_f.write_all(&x.to_le_bytes())?;
                    }
                    for x in &s.history {
                        hist_f.write_all(&x.to_le_bytes())?;
                    }
                    mask_f.write_all(&s.mask)?;
                    writeln!(
                        rows_f,
                        "{}",
                        json!({"match_id": o.match_id, "ordinal": s.ordinal, "socket": s.socket, "action": s.action})
                    )?;
                }
                rows += samples.len();
                writeln!(
                    report_f,
                    "{}",
                    json!({"match_id": o.match_id, "ok": true, "samples": samples.len(), "idle_points": idle, "backtracks": backtracks})
                )?;
            }
            Err(reason) => {
                bad += 1;
                writeln!(report_f, "{}", json!({"match_id": o.match_id, "ok": false, "reason": reason}))?;
            }
        }
    }
    for f in [&mut obs_f, &mut hist_f, &mut mask_f, &mut rows_f, &mut report_f] {
        f.flush()?;
    }
    eprintln!("ok={ok} skipped={bad} rows={rows}");
    Ok(())
}
