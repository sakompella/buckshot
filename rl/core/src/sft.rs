//! Search-labelled decisions for supervised fine-tuning (behaviour cloning).
//!
//! [`generate_sft_dataset`] plays default three-round matches and, at each
//! decision, asks the `bounded-v1` minimax player (`buckshot-search`) for the
//! value of every legal move. A row holds what the policy sees there (`obs`,
//! the legal-action mask), the hidden state for a critic (`priv_obs`), the
//! search's best action and every action's score.
//!
//! The search reads a position only through [`InfoSet::parse`] of its number
//! line (ADR-0052). [`encode_position_line`] writes that line from the acting
//! seat's board and its own log (`hear`), so the labels never see the gun's
//! order, the decks or another seat's secrets.
//!
//! Scores are the search's values over [`WIN`]: in `0..=1`, a won round
//! being 1. Actions not on the menu score `-1`. With pruning off (the
//! default) every legal move's score is exact; with pruning on, only the
//! best move's is, and the others are lower bounds.

use std::num::NonZero;

use buckshot_rules::view::{Board, Briefcase, Counter, Heard, Mode, Observer, SeatView, Stage, hear};
use buckshot_rules::{
    Config, Damage, Direction, GameEvent, Item, Menu, Phase, Request, RoundRules, Seat, Secret, Shell, Slot, State, Stepper, Table,
    request, start,
};
use buckshot_search::{BoundedV1, InfoSet, Limits, Pruning, Reload, WIN};
use rayon::ThreadPool;
use rayon::prelude::*;

use crate::action::{NUM_ACTIONS, encode_move, write_legal_mask};
use crate::history::{HISTORY_DIM, HISTORY_LEN, History};
use crate::obs::{OBS_DIM, PRIV_OBS_DIM, encode_obs, encode_priv_obs};
use crate::rng::Rng;
use crate::vec_env::EnvError;

/// The score of an action that is not on the menu.
pub const ILLEGAL_SCORE: f32 = -1.0;

/// The rounds of every match, as [`InfoSet::parse`] configures a position.
const ROUNDS: usize = 3;

/// A first guess of the rows one match gives, high so the first wave of
/// matches undershoots; later waves use the rows matches actually gave.
const FIRST_ROWS_PER_MATCH: usize = 64;

/// The fewest matches played in one wave.
const MIN_WAVE: usize = 4;

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct SftConfig {
    /// 2, 3 or 4.
    pub seats: u8,
    /// Decisions the search looks ahead.
    pub depth: u32,
    /// Search nodes per decision.
    pub budget: u64,
    /// 0 values a reload by its static evaluation; more, by the mean over
    /// that many dealt reloads (two seats only).
    pub reload_samples: u32,
    /// Off searches every move exactly; on proves the other moves no better.
    pub pruning: bool,
    /// The chance that the match goes on with the search's best move rather
    /// than an exploratory move, so the rows cover the positions the search
    /// reaches and others.
    pub expert_play_prob: f32,
    /// When taking an exploratory move (`1 - expert_play_prob`), `0` picks a
    /// uniformly random legal move; `> 0` samples from a softmax over the
    /// search's scores (`exp((score - best_score) / explore_temp)`).
    pub explore_temp: f32,
    /// Skips decisions with a single legal move (they are still played).
    pub skip_forced: bool,
    /// Writes each row's history (see [`crate::history`]).
    pub with_history: bool,
    pub seed: u64,
    /// 1 plays on the caller's thread, 0 on rayon's global pool, more on a
    /// pool of that many.
    pub num_threads: usize,
}

impl Default for SftConfig {
    fn default() -> Self {
        Self {
            seats: 2,
            depth: 5,
            budget: 50_000,
            reload_samples: 0,
            pruning: false,
            expert_play_prob: 0.5,
            explore_temp: 0.0,
            skip_forced: true,
            with_history: false,
            seed: 0,
            num_threads: 0,
        }
    }
}

/// Labelled decisions, row-major: `obs` is `len * OBS_DIM`, `action_masks`
/// and `move_scores` `len * NUM_ACTIONS`, `priv_obs` `len * PRIV_OBS_DIM`,
/// `best_actions` and `best_values` `len`, and `history`
/// `len * HISTORY_LEN * HISTORY_DIM` with [`SftConfig::with_history`]
/// (empty without).
#[derive(Clone, Debug, Default, PartialEq)]
pub struct SftDataset {
    pub len: usize,
    pub obs: Vec<f32>,
    pub action_masks: Vec<u8>,
    pub priv_obs: Vec<f32>,
    pub best_actions: Vec<i64>,
    pub move_scores: Vec<f32>,
    pub best_values: Vec<f32>,
    pub history: Vec<f32>,
}

/// One labelled decision.
struct Row {
    obs: [f32; OBS_DIM],
    action_mask: [u8; NUM_ACTIONS],
    priv_obs: [f32; PRIV_OBS_DIM],
    best_action: usize,
    move_scores: [f32; NUM_ACTIONS],
    /// Empty without [`SftConfig::with_history`].
    history: Vec<f32>,
}

/// The search's position line (`web/src/analysis/native-input.ts`
/// `nativeInput`, read by `buckshot-search`'s `position.rs`): the table's
/// seats, the items flag, `me`, the board and `me`'s log. A value is its
/// constructor's tag then its fields in order (a type with one constructor
/// has no tag), and a list is its count then its items last first.
#[must_use]
pub fn encode_position_line(table: Table, items: bool, me: Seat, board: &Board, log: &[Heard]) -> String {
    let mut line = Line(Vec::new());
    line.count(table.seats().len());
    line.flag(items);
    line.seat(me);
    line.board(board);
    line.count(log.len());
    for heard in log.iter().rev() {
        line.heard(*heard);
    }
    line.0.iter().map(u64::to_string).collect::<Vec<_>>().join(" ")
}

/// The numbers of a position line.
struct Line(Vec<u64>);

impl Line {
    fn put(&mut self, number: impl Into<u64>) {
        self.0.push(number.into());
    }

    /// A list's count or a ring's size.
    fn count(&mut self, count: usize) {
        self.0.push(u64::try_from(count).unwrap_or(u64::MAX));
    }

    fn flag(&mut self, on: bool) {
        self.put(u32::from(on));
    }

    fn seat(&mut self, seat: Seat) {
        self.put(u8::from(seat));
    }

    fn item(&mut self, item: Item) {
        self.put(u8::from(item));
    }

    fn slot(&mut self, slot: Slot) {
        self.put(u8::from(slot));
    }

    fn shell(&mut self, shell: Shell) {
        self.put(match shell {
            Shell::Live => 0u8,
            Shell::Blank => 1,
        });
    }

    fn damage(&mut self, damage: Damage) {
        self.put(match damage {
            Damage::Single => 0u8,
            Damage::Double => 1,
        });
    }

    fn direction(&mut self, direction: Direction) {
        self.put(match direction {
            Direction::Clockwise => 0u8,
            Direction::CounterClockwise => 1,
        });
    }

    fn board(&mut self, board: &Board) {
        self.put(board.round.index);
        self.put(board.round.rounds);
        self.put(board.round.health);
        // `Duo`, `Trio` or `Quad`, then each seat's view in socket order.
        self.count(board.views.table().seats().len() - 2);
        for (_, view) in board.views.entries() {
            self.seat_view(view);
        }
        self.put(board.gun.shown.live);
        self.put(board.gun.shown.blank);
        self.put(board.gun.remaining);
        self.flag(board.gun.sawed);
        self.direction(board.direction);
        match board.stage {
            Stage::Setup => self.put(0u8),
            Stage::Distributing => self.put(1u8),
            Stage::Loading => self.put(2u8),
            Stage::Playing { seat, mode } => {
                self.put(3u8);
                self.seat(seat);
                self.put(match mode {
                    Mode::Idle => 0u8,
                    Mode::Aiming => 1,
                    Mode::Jamming => 2,
                    Mode::Stealing => 3,
                });
            }
            Stage::MatchOver => self.put(4u8),
        }
    }

    fn seat_view(&mut self, view: SeatView) {
        match view.counter {
            Counter::Unjammed { health } => {
                self.put(0u8);
                self.put(health);
            }
            Counter::Jammed => self.put(1u8),
        }
        for slot in Slot::ORDER {
            match view.slots.get(slot) {
                None => self.put(0u8),
                Some(item) => {
                    self.put(1u8);
                    self.item(item);
                }
            }
        }
        self.put(view.cash);
        match view.briefcase {
            Briefcase::NotGrabbing => self.put(0u8),
            Briefcase::Grabbing => self.put(1u8),
            Briefcase::Holding(item) => {
                self.put(2u8);
                self.item(item);
            }
        }
    }

    fn heard(&mut self, heard: Heard) {
        match heard {
            Heard::Witnessed(event) => {
                self.put(0u8);
                self.event(event);
            }
            Heard::Learned(secret) => {
                self.put(1u8);
                self.secret(secret);
            }
        }
    }

    fn secret(&mut self, secret: Secret) {
        match secret {
            Secret::Glimpse { shell } => {
                self.put(0u8);
                self.shell(shell);
            }
            Secret::Clue { position, shell } => {
                self.put(1u8);
                self.put(position);
                self.shell(shell);
            }
            Secret::NoClue => self.put(2u8),
            Secret::EmptyBriefcase => self.put(3u8),
        }
    }

    #[expect(clippy::too_many_lines, reason = "one arm per GameEvent constructor")]
    fn event(&mut self, event: GameEvent) {
        match event {
            GameEvent::RoundBegan { round, health, first } => {
                self.put(0u8);
                self.put(round);
                self.put(health);
                self.seat(first);
            }
            GameEvent::GrabbingBegan { seats } => {
                self.put(1u8);
                self.count(seats.len());
                for seat in seats.iter().rev() {
                    self.seat(seat);
                }
            }
            GameEvent::Granted { seat, item } => {
                self.put(2u8);
                self.seat(seat);
                self.item(item);
            }
            GameEvent::Placed { seat, slot, item } => {
                self.put(3u8);
                self.seat(seat);
                self.slot(slot);
                self.item(item);
            }
            GameEvent::GrabbingEnded { seat } => {
                self.put(4u8);
                self.seat(seat);
            }
            GameEvent::DistributionDone => self.put(5u8),
            GameEvent::Loaded { load } => {
                self.put(6u8);
                self.put(load.live);
                self.put(load.blank);
            }
            GameEvent::TurnSkipped { seat } => {
                self.put(7u8);
                self.seat(seat);
            }
            GameEvent::JamLifted { seat } => {
                self.put(8u8);
                self.seat(seat);
            }
            GameEvent::TurnGiven { seat } => {
                self.put(9u8);
                self.seat(seat);
            }
            GameEvent::PickedUp { seat } => {
                self.put(10u8);
                self.seat(seat);
            }
            GameEvent::Fired {
                shooter,
                target,
                shell,
                captured,
                applied,
                health,
            } => {
                self.put(11u8);
                self.seat(shooter);
                self.seat(target);
                self.shell(shell);
                self.damage(captured);
                self.put(applied);
                self.put(health);
            }
            GameEvent::Died { seat } => {
                self.put(12u8);
                self.seat(seat);
            }
            GameEvent::Used { seat, owner, slot, item } => {
                self.put(13u8);
                self.seat(seat);
                self.seat(owner);
                self.slot(slot);
                self.item(item);
            }
            GameEvent::Healed { seat, health } => {
                self.put(14u8);
                self.seat(seat);
                self.put(health);
            }
            GameEvent::Ejected { seat, shell } => {
                self.put(15u8);
                self.seat(seat);
                self.shell(shell);
            }
            GameEvent::Inverted { seat } => {
                self.put(16u8);
                self.seat(seat);
            }
            GameEvent::JamApplied { by, target } => {
                self.put(17u8);
                self.seat(by);
                self.seat(target);
            }
            GameEvent::DirectionFlipped { direction } => {
                self.put(18u8);
                self.direction(direction);
            }
            GameEvent::RoundWon { seat, prize } => {
                self.put(19u8);
                self.seat(seat);
                self.put(prize);
            }
            GameEvent::MatchConcluded => self.put(20u8),
        }
    }
}

/// What every match of a run shares.
struct Shared {
    rules: Config,
    table: Table,
    searcher: BoundedV1<'static>,
    limits: Limits,
    /// The chance of the best move, out of `1 << 24`.
    expert_odds: u32,
    explore_temp: f32,
    skip_forced: bool,
    with_history: bool,
    seed: u64,
}

/// How the matches of a wave are played.
enum Threads {
    Caller,
    Global,
    Pool(ThreadPool),
}

impl Threads {
    /// Each match of `matches`, in order.
    fn play(&self, shared: &Shared, matches: std::ops::Range<usize>) -> Vec<Result<Vec<Row>, EnvError>> {
        let play = |index| play_match(shared, index);
        match self {
            Self::Caller => matches.map(play).collect(),
            Self::Global => matches.into_par_iter().map(play).collect(),
            Self::Pool(pool) => pool.install(|| matches.into_par_iter().map(play).collect()),
        }
    }
}

/// `num_samples` labelled decisions (see the module docs).
///
/// Match `i` draws from stream `i` of the seed. Matches are played in waves,
/// each sized from the rows the matches before gave, and their rows are kept
/// in match order up to `num_samples`, so a dataset depends on the config
/// alone, not on the threads.
///
/// # Errors
///
/// [`EnvError::Config`] for a config out of range (`reload_samples > 0`
/// needs two seats) or a pool that cannot start, and [`EnvError::Search`]
/// if the search refuses a position of a real match.
pub fn generate_sft_dataset(num_samples: usize, config: SftConfig) -> Result<SftDataset, EnvError> {
    let invalid = |reason: String| Err(EnvError::Config(reason));
    let Some(table) = Table::of_seats(u64::from(config.seats)) else {
        return invalid(format!("seats must be 2, 3 or 4, not {}", config.seats));
    };
    if config.depth == 0 {
        return invalid("depth must be at least 1".to_owned());
    }
    if config.budget == 0 {
        return invalid("budget must be at least 1".to_owned());
    }
    if !(0.0..=1.0).contains(&config.expert_play_prob) {
        return invalid(format!("expert_play_prob must be in 0..=1, not {}", config.expert_play_prob));
    }
    if !(config.explore_temp.is_finite() && config.explore_temp >= 0.0) {
        return invalid(format!("explore_temp must be finite and non-negative, not {}", config.explore_temp));
    }
    let reload = match NonZero::new(config.reload_samples) {
        None => Reload::Static,
        Some(_) if table != Table::TwoSeats => {
            return invalid(format!("reload_samples > 0 deals reloads at two seats only, not {}", config.seats));
        }
        Some(count) => Reload::Sampled { count },
    };
    let rules = Config::new(table, &[RoundRules::default_round(); ROUNDS]).map_err(|error| EnvError::Config(error.to_string()))?;
    let threads = match config.num_threads {
        0 => Threads::Global,
        1 => Threads::Caller,
        n => Threads::Pool(
            rayon::ThreadPoolBuilder::new()
                .num_threads(n)
                .build()
                .map_err(|error| EnvError::Config(error.to_string()))?,
        ),
    };
    let shared = Shared {
        rules,
        table,
        searcher: BoundedV1 {
            reload,
            pruning: if config.pruning { Pruning::On } else { Pruning::Off },
            pool: None,
        },
        limits: Limits {
            depth: config.depth,
            budget: config.budget,
        },
        expert_odds: odds(config.expert_play_prob),
        explore_temp: config.explore_temp,
        skip_forced: config.skip_forced,
        with_history: config.with_history,
        seed: config.seed,
    };

    let mut rows: Vec<Row> = Vec::with_capacity(num_samples);
    let mut played = 0;
    let mut per_match = FIRST_ROWS_PER_MATCH;
    while rows.len() < num_samples {
        let wave = (num_samples - rows.len()).div_ceil(per_match).max(MIN_WAVE);
        for one in threads.play(&shared, played..played + wave) {
            rows.extend(one?);
        }
        played += wave;
        per_match = (rows.len() / played).max(1);
    }
    rows.truncate(num_samples);
    Ok(dataset(&rows))
}

/// `probability` out of `1 << 24`.
#[expect(
    clippy::cast_possible_truncation,
    clippy::cast_sign_loss,
    reason = "a probability in 0..=1 scaled to 0..=2^24"
)]
fn odds(probability: f32) -> u32 {
    (f64::from(probability) * f64::from(1u32 << 24)).round() as u32
}

/// A search score over [`WIN`].
#[expect(clippy::cast_possible_truncation, reason = "a score in 0..=1")]
fn fraction(score: u32) -> f32 {
    (f64::from(score) / f64::from(WIN)) as f32
}

fn dataset(rows: &[Row]) -> SftDataset {
    SftDataset {
        len: rows.len(),
        obs: rows.iter().flat_map(|row| row.obs).collect(),
        action_masks: rows.iter().flat_map(|row| row.action_mask).collect(),
        priv_obs: rows.iter().flat_map(|row| row.priv_obs).collect(),
        best_actions: rows.iter().map(|row| i64::try_from(row.best_action).unwrap_or(-1)).collect(),
        best_values: rows.iter().map(|row| row.move_scores[row.best_action]).collect(),
        move_scores: rows.iter().flat_map(|row| row.move_scores).collect(),
        history: rows.iter().flat_map(|row| row.history.iter().copied()).collect(),
    }
}

/// Plays match `index` to its end and returns the rows of its decisions.
fn play_match(shared: &Shared, index: usize) -> Result<Vec<Row>, EnvError> {
    let mut rng = Rng::new(shared.seed, index as u64);
    let started = start(&shared.rules);
    let mut state = started.state;
    let mut observer = Observer::new(shared.table);
    observer.observe(started.notes.as_slice());
    let mut history = History::default();
    history.observe(started.notes.as_slice());
    // Each seat's log, by socket.
    let mut logs: [Vec<Heard>; 4] = Default::default();
    for seat in shared.table.seats().iter() {
        logs[seat.index()].extend(hear(started.notes.as_slice(), seat));
    }
    let mut stepper = Stepper::default();
    let mut rows = Vec::new();
    while !matches!(state.phase, Phase::Ended) {
        let answer = match request(&shared.rules, &state) {
            Request::Draw { range, .. } => rng.below(range.extra.saturating_add(2)),
            Request::Choose(menu) => {
                let me = menu.seat();
                let choice = if shared.skip_forced && menu.len() <= 1 {
                    0
                } else {
                    let (row, choice) = label(shared, &state, &observer, &history, &logs[me.index()], &menu, &mut rng)?;
                    rows.push(row);
                    choice
                };
                if let Some(chosen) = menu.clamped(choice) {
                    history.record(me, chosen.to_move());
                }
                choice
            }
            Request::Finished | Request::Stuck => return Err(EnvError::Stuck(index)),
        };
        if !stepper.answer(&shared.rules, &mut state, answer) {
            return Err(EnvError::Stuck(index));
        }
        if stepper.overflowed() {
            return Err(EnvError::NotesOverflowed(index));
        }
        observer.observe(stepper.notes());
        history.observe(stepper.notes());
        for seat in shared.table.seats().iter() {
            logs[seat.index()].extend(hear(stepper.notes(), seat));
        }
    }
    Ok(rows)
}

/// The row of the decision at `state` for the menu's seat, and the menu index played next.
fn label(
    shared: &Shared,
    state: &State,
    observer: &Observer,
    history: &History,
    log: &[Heard],
    menu: &Menu,
    rng: &mut Rng,
) -> Result<(Row, u32), EnvError> {
    let me = menu.seat();
    let view = observer.view(&shared.rules, state, me);
    let line = encode_position_line(shared.table, true, me, &view.board, log);
    let refused = |reason: String| EnvError::Search(format!("{reason} at position {line:?}"));
    let info = InfoSet::parse(&line).map_err(|error| refused(error.to_string()))?;
    let analysed = shared
        .searcher
        .analyse(&info, shared.limits, None)
        .map_err(|refusal| refused(refusal.to_string()))?;

    let mut row = Row {
        obs: [0.0; OBS_DIM],
        action_mask: [0; NUM_ACTIONS],
        priv_obs: [0.0; PRIV_OBS_DIM],
        best_action: 0,
        move_scores: [ILLEGAL_SCORE; NUM_ACTIONS],
        history: Vec::new(),
    };
    if shared.with_history {
        row.history = vec![0.0; HISTORY_LEN * HISTORY_DIM];
        history.encode(shared.table, me, &mut row.history);
    }
    write_legal_mask(&view, &mut row.action_mask);
    encode_obs(&view, &mut row.obs);
    encode_priv_obs(state, me, &mut row.priv_obs);
    let action_of = |scored: &buckshot_search::Line| {
        encode_move(shared.table, me, scored.r#move)
            .filter(|action| row.action_mask[*action] == 1)
            .ok_or_else(|| refused(format!("the search's move {:?} is not on the menu", scored.r#move)))
    };
    let mut scores = [ILLEGAL_SCORE; NUM_ACTIONS];
    for scored in &analysed.lines {
        scores[action_of(scored)?] = fraction(scored.score);
    }
    let best = analysed
        .lines
        .iter()
        .find(|scored| scored.index == analysed.best)
        .ok_or_else(|| refused(format!("no line for the best move {}", analysed.best)))?;
    row.best_action = action_of(best)?;
    row.move_scores = scores;
    let best_choice = menu
        .find(best.r#move)
        .and_then(|at| u32::try_from(at).ok())
        .ok_or_else(|| refused(format!("the best move {:?} is not on the menu", best.r#move)))?;
    let choice = if rng.below(1 << 24) < shared.expert_odds {
        best_choice
    } else if shared.explore_temp == 0.0 {
        rng.below(u32::try_from(menu.len()).unwrap_or(u32::MAX))
    } else {
        let best_score = f64::from(fraction(best.score));
        let temp = f64::from(shared.explore_temp);
        let weights: Vec<f64> = analysed
            .lines
            .iter()
            .map(|scored| ((f64::from(fraction(scored.score)) - best_score) / temp).exp())
            .collect();
        let total: f64 = weights.iter().sum();
        let threshold = (f64::from(rng.below(1 << 24)) / f64::from(1u32 << 24)) * total;
        let mut acc = 0.0;
        let mut chosen_line = best;
        for (scored, weight) in analysed.lines.iter().zip(weights) {
            acc += weight;
            if acc >= threshold {
                chosen_line = scored;
                break;
            }
        }
        menu.find(chosen_line.r#move)
            .and_then(|at| u32::try_from(at).ok())
            .ok_or_else(|| refused(format!("the sampled move {:?} is not on the menu", chosen_line.r#move)))?
    };
    Ok((row, choice))
}

#[cfg(test)]
mod tests {
    use buckshot_rules::view::{Board, Briefcase, Counter, GunView, Heard, Mode, RoundView, SeatView, Stage, board, hear};
    use buckshot_rules::{
        Config, Damage, Direction, GameEvent, Item, Load, Phase, Request, RoundRules, Seat, Seats, Secret, Shell, Slot, Slots, Stepper,
        Table, request, start,
    };
    use buckshot_search::InfoSet;

    use super::{ILLEGAL_SCORE, SftConfig, SftDataset, encode_position_line, generate_sft_dataset};
    use crate::action::NUM_ACTIONS;
    use crate::history::{HISTORY_DIM, HISTORY_LEN};
    use crate::obs::{OBS_DIM, PRIV_OBS_DIM};
    use crate::rng::Rng;
    use crate::vec_env::EnvError;

    /// The `Debug` of the `InfoSet` the parser makes of this view: its
    /// position is private to `buckshot-search`, so its `Debug` is the one
    /// way to compare every field the parser read.
    fn parsed_as(config: &Config, board: &Board, log: &[Heard], me: Seat) -> String {
        format!("InfoSet {{ position: Position {{ config: {config:?}, board: {board:?}, log: {log:?}, me: {me:?} }} }}")
    }

    /// Random matches at every table, a seat's view encoded at every point
    /// (draws and other seats' turns included, seats in turn) and parsed back.
    #[test]
    fn position_lines_parse_back_to_the_seats_view() {
        let (mut grabbing, mut learned, mut jammed) = (false, false, false);
        let mut checked = 0;
        for table in [Table::TwoSeats, Table::ThreeSeats, Table::FourSeats] {
            let config = Config::new(table, &[RoundRules::default_round(); 3]).unwrap();
            let seats: Vec<Seat> = table.seats().iter().collect();
            for seed in 0..4 {
                let mut rng = Rng::new(seed, 7);
                let started = start(&config);
                let mut state = started.state;
                let mut logs: [Vec<Heard>; 4] = Default::default();
                for seat in &seats {
                    logs[seat.index()].extend(hear(started.notes.as_slice(), *seat));
                }
                let mut stepper = Stepper::default();
                for point in 0.. {
                    {
                        let me = seats[point % seats.len()];
                        let shown = board(&config, &state);
                        let log = &logs[me.index()];
                        let info = InfoSet::parse(&encode_position_line(table, true, me, &shown, log)).unwrap();
                        assert_eq!(
                            format!("{info:?}"),
                            parsed_as(&config, &shown, log, me),
                            "{table:?} seed {seed} point {point}"
                        );
                        checked += 1;
                        grabbing |= log
                            .iter()
                            .any(|heard| matches!(heard, Heard::Witnessed(GameEvent::GrabbingBegan { seats }) if seats.len() > 1));
                        learned |= log.iter().any(|heard| matches!(heard, Heard::Learned(_)));
                        jammed |= shown.views.entries().any(|(_, view)| view.counter == Counter::Jammed);
                    }
                    if matches!(state.phase, Phase::Ended) {
                        break;
                    }
                    let size = match request(&config, &state) {
                        Request::Draw { range, .. } => range.extra + 2,
                        Request::Choose(menu) => u32::try_from(menu.len()).unwrap(),
                        Request::Finished | Request::Stuck => unreachable!("a default match ends"),
                    };
                    assert!(stepper.answer(&config, &mut state, rng.below(size)));
                    for seat in &seats {
                        logs[seat.index()].extend(hear(stepper.notes(), *seat));
                    }
                }
            }
        }
        assert!(checked > 300, "few points checked: {checked}");
        assert!(grabbing && learned && jammed, "{grabbing} {learned} {jammed}");
    }

    /// One log entry of every constructor, events then secrets.
    fn every_heard() -> Vec<Heard> {
        let mut seats = Seats::EMPTY;
        for seat in [Seat::Seat2, Seat::Seat0, Seat::Seat3] {
            seats.push(seat);
        }
        let events = [
            GameEvent::RoundBegan {
                round: 1,
                health: 4,
                first: Seat::Seat2,
            },
            GameEvent::GrabbingBegan { seats },
            GameEvent::Granted {
                seat: Seat::Seat1,
                item: Item::Adrenaline,
            },
            GameEvent::Placed {
                seat: Seat::Seat1,
                slot: Slot::Slot6,
                item: Item::Adrenaline,
            },
            GameEvent::GrabbingEnded { seat: Seat::Seat3 },
            GameEvent::DistributionDone,
            GameEvent::Loaded {
                load: Load { live: 3, blank: 5 },
            },
            GameEvent::TurnSkipped { seat: Seat::Seat2 },
            GameEvent::JamLifted { seat: Seat::Seat2 },
            GameEvent::TurnGiven { seat: Seat::Seat0 },
            GameEvent::PickedUp { seat: Seat::Seat0 },
            GameEvent::Fired {
                shooter: Seat::Seat0,
                target: Seat::Seat3,
                shell: Shell::Blank,
                captured: Damage::Double,
                applied: 0,
                health: 3,
            },
            GameEvent::Died { seat: Seat::Seat3 },
            GameEvent::Used {
                seat: Seat::Seat1,
                owner: Seat::Seat2,
                slot: Slot::Slot4,
                item: Item::Remote,
            },
            GameEvent::Healed {
                seat: Seat::Seat1,
                health: 2,
            },
            GameEvent::Ejected {
                seat: Seat::Seat1,
                shell: Shell::Live,
            },
            GameEvent::Inverted { seat: Seat::Seat2 },
            GameEvent::JamApplied {
                by: Seat::Seat2,
                target: Seat::Seat1,
            },
            GameEvent::DirectionFlipped {
                direction: Direction::CounterClockwise,
            },
            GameEvent::RoundWon {
                seat: Seat::Seat1,
                prize: 70_000,
            },
            GameEvent::MatchConcluded,
        ];
        let secrets = [
            Secret::Glimpse { shell: Shell::Live },
            Secret::Clue {
                position: 5,
                shell: Shell::Blank,
            },
            Secret::NoClue,
            Secret::EmptyBriefcase,
        ];
        events
            .into_iter()
            .map(Heard::Witnessed)
            .chain(secrets.into_iter().map(Heard::Learned))
            .collect()
    }

    /// Every constructor a line can hold, the ones no point of a random match
    /// shows included (a held briefcase, a mode other than Idle).
    #[test]
    fn every_constructor_parses_back() {
        let table = Table::FourSeats;
        let config = Config::new(table, &[RoundRules::default_round(); 3]).unwrap();
        let start_board = board(&config, &start(&config).state);
        let log = every_heard();
        let stages = [
            Stage::Setup,
            Stage::Distributing,
            Stage::Loading,
            Stage::Playing {
                seat: Seat::Seat1,
                mode: Mode::Idle,
            },
            Stage::Playing {
                seat: Seat::Seat2,
                mode: Mode::Aiming,
            },
            Stage::Playing {
                seat: Seat::Seat3,
                mode: Mode::Jamming,
            },
            Stage::Playing {
                seat: Seat::Seat0,
                mode: Mode::Stealing,
            },
            Stage::MatchOver,
        ];
        let view = start_board.views.get(Seat::Seat0).unwrap();
        let slots = Slots::EMPTY.put(Slot::Slot0, Some(Item::Saw)).put(Slot::Slot7, Some(Item::Remote));
        let views = start_board
            .views
            .set(
                Seat::Seat0,
                SeatView {
                    counter: Counter::Jammed,
                    slots,
                    cash: 145_000,
                    briefcase: Briefcase::Holding(Item::Beer),
                },
            )
            .set(
                Seat::Seat2,
                SeatView {
                    briefcase: Briefcase::Grabbing,
                    ..view
                },
            );
        for stage in stages {
            let shown = Board {
                round: RoundView {
                    index: 2,
                    rounds: 3,
                    health: 5,
                },
                views,
                gun: GunView {
                    shown: Load { live: 4, blank: 4 },
                    remaining: 6,
                    sawed: true,
                },
                direction: Direction::CounterClockwise,
                stage,
            };
            let info = InfoSet::parse(&encode_position_line(table, true, Seat::Seat1, &shown, &log)).unwrap();
            assert_eq!(format!("{info:?}"), parsed_as(&config, &shown, &log, Seat::Seat1), "{stage:?}");
        }
    }

    fn check(data: &SftDataset, rows: usize) {
        assert_eq!(data.len, rows);
        assert_eq!(data.obs.len(), rows * OBS_DIM);
        assert_eq!(data.action_masks.len(), rows * NUM_ACTIONS);
        assert_eq!(data.priv_obs.len(), rows * PRIV_OBS_DIM);
        assert_eq!(data.best_actions.len(), rows);
        assert_eq!(data.move_scores.len(), rows * NUM_ACTIONS);
        assert_eq!(data.best_values.len(), rows);
        assert!(
            data.obs.iter().chain(&data.priv_obs).all(|x| (0.0..=1.0).contains(x)),
            "obs in 0..=1"
        );
        for i in 0..rows {
            let mask = &data.action_masks[i * NUM_ACTIONS..(i + 1) * NUM_ACTIONS];
            let scores = &data.move_scores[i * NUM_ACTIONS..(i + 1) * NUM_ACTIONS];
            let best = usize::try_from(data.best_actions[i]).unwrap();
            let value = data.best_values[i];
            assert_eq!(mask[best], 1, "row {i}: the best action is legal");
            assert!((0.0..=1.0).contains(&value), "row {i}: best value {value}");
            assert_eq!(
                scores[best].to_bits(),
                value.to_bits(),
                "row {i}: the best action scores the best value"
            );
            assert!(
                mask.iter().map(|m| usize::from(*m)).sum::<usize>() > 1,
                "row {i}: a forced decision was kept"
            );
            for (action, (legal, score)) in mask.iter().zip(scores).enumerate() {
                if *legal == 1 {
                    assert!(
                        (0.0..=value).contains(score),
                        "row {i} action {action}: score {score} over the best {value}"
                    );
                } else {
                    assert_eq!(score.to_bits(), ILLEGAL_SCORE.to_bits(), "row {i} action {action}: off the menu");
                }
            }
        }
    }

    #[test]
    fn datasets_are_labelled_and_reproducible() {
        for seats in 2..=4 {
            let config = SftConfig {
                seats,
                depth: 2,
                budget: 2_000,
                seed: 3,
                num_threads: 1,
                ..SftConfig::default()
            };
            let data = generate_sft_dataset(40, config).unwrap();
            check(&data, 40);
            assert_eq!(data, generate_sft_dataset(40, config).unwrap(), "{seats} seats: a rerun differs");
            let threaded = generate_sft_dataset(40, SftConfig { num_threads: 4, ..config }).unwrap();
            assert_eq!(data, threaded, "{seats} seats: four threads differ from one");
            let other = generate_sft_dataset(40, SftConfig { seed: 4, ..config }).unwrap();
            assert_ne!(data.obs, other.obs, "{seats} seats: another seed gives the same rows");
            assert!(data.history.is_empty(), "no history unless asked");
            let with = generate_sft_dataset(
                40,
                SftConfig {
                    with_history: true,
                    ..config
                },
            )
            .unwrap();
            assert_eq!(with.history.len(), 40 * HISTORY_LEN * HISTORY_DIM);
            assert!(with.history.iter().all(|x| (0.0..=1.0).contains(x)), "history in 0..=1");
            assert!(with.history.chunks(HISTORY_DIM).any(|token| token[0] > 0.0), "some turns recorded");
            assert_eq!(
                SftDataset {
                    history: Vec::new(),
                    ..with
                },
                data,
                "{seats} seats: the history changes no row"
            );
        }
        let sampled = SftConfig {
            depth: 2,
            budget: 2_000,
            reload_samples: 2,
            expert_play_prob: 1.0,
            num_threads: 1,
            ..SftConfig::default()
        };
        check(&generate_sft_dataset(10, sampled).unwrap(), 10);
        assert_eq!(generate_sft_dataset(0, sampled).unwrap(), SftDataset::default());

        let softmax = SftConfig {
            seats: 2,
            depth: 2,
            budget: 2_000,
            expert_play_prob: 0.0,
            explore_temp: 0.05,
            seed: 5,
            num_threads: 1,
            ..SftConfig::default()
        };
        let soft_one = generate_sft_dataset(25, softmax).unwrap();
        check(&soft_one, 25);
        assert_eq!(
            soft_one,
            generate_sft_dataset(25, SftConfig { num_threads: 4, ..softmax }).unwrap(),
            "softmax exploration differs across threads"
        );
    }

    #[test]
    fn configs_out_of_range_are_refused() {
        let base = SftConfig {
            num_threads: 1,
            ..SftConfig::default()
        };
        for bad in [
            SftConfig { seats: 1, ..base },
            SftConfig { seats: 5, ..base },
            SftConfig { depth: 0, ..base },
            SftConfig { budget: 0, ..base },
            SftConfig {
                expert_play_prob: 1.5,
                ..base
            },
            SftConfig {
                expert_play_prob: f32::NAN,
                ..base
            },
            SftConfig {
                explore_temp: -0.1,
                ..base
            },
            SftConfig {
                explore_temp: f32::NAN,
                ..base
            },
            SftConfig {
                explore_temp: f32::INFINITY,
                ..base
            },
            SftConfig {
                seats: 3,
                reload_samples: 4,
                ..base
            },
        ] {
            assert!(matches!(generate_sft_dataset(1, bad), Err(EnvError::Config(_))), "{bad:?}");
        }
    }
}
