//! The public turn history: the last [`HISTORY_LEN`] decisions of a match,
//! as every seat at the table saw them, for a policy that reads its past.
//!
//! [`History`] reads the moves played and the public events (`Note::Shown`)
//! alone. It never reads a `Note::Told` (what a glass or a phone showed its
//! user) or the [`State`](buckshot_rules::State), so a token holds no
//! hidden shell and no seat's secret: that a seat used a glass is public,
//! what it saw is not.
//!
//! Turns store table seats. [`History::encode`] writes them for one seat,
//! naming seats by their offset from it (0 is the seat itself) as
//! [`crate::obs`] and [`crate::action`] do, so one policy reads every seat's
//! history alike.
//!
//! [`History::encode`] writes [`HISTORY_LEN`] tokens of [`HISTORY_DIM`]
//! floats in `0..=1`, the most recent turn first, then zero tokens
//! (`valid = 0`) when fewer turns were played:
//!
//! | at | size | what                                                                    |
//! |----|------|-------------------------------------------------------------------------|
//! | 0  | 1    | valid: 1 for a turn, 0 for padding                                      |
//! | 1  | 4    | the actor's offset one-hot                                              |
//! | 5  | 5    | the move's kind one-hot: shoot, use, jam, steal, steal a jammer         |
//! | 10 | 7    | the item used or stolen, one-hot in `DIRECT_ITEMS` order                |
//! | 17 | 4    | the first seat's offset one-hot: the target shot or jammed, or the owner stolen from |
//! | 21 | 4    | the second seat's offset one-hot: the seat jammed with a stolen jammer  |
//! | 25 | 3    | the round index one-hot                                                 |
//! | 28 | 4    | the round's loads before this one one-hot (0, 1, 2, 3+)                 |
//! | 32 | 1    | shells left in the gun before the move / 8                              |
//! | 33 | 1    | the move was made on the load in the gun now                            |
//! | 34 | 1    | shells gone from the gun since the move began / 8, at most 1           |
//! | 35 | 4    | its shot fired live, fired blank; a beer ejected live, ejected blank    |
//! | 39 | 1    | damage dealt / 2                                                        |
//! | 40 | 1    | a seat healed                                                           |
//! | 41 | 1    | a glass or a phone was used (never what it showed)                      |
//! | 42 | 1    | a round ended before the next decision                                  |
//!
//! A turn's outcome is every public event from its move up to the next
//! decision of the match.

use std::collections::VecDeque;

use buckshot_rules::{GameEvent, Item, Move, Note, Seat, Shell, Table};

use crate::action::{DIRECT_ITEMS, direct, offset};
use crate::obs::Writer;

/// The turns a history keeps.
pub const HISTORY_LEN: usize = 64;
/// The floats of one turn's token.
pub const HISTORY_DIM: usize = 43;

const SEATS: usize = 4;
const KINDS: usize = 5;
const ROUNDS: usize = 3;
const LOADS: usize = 4;
const SHELL_SCALE: f32 = 8.0;
const DAMAGE_SCALE: f32 = 2.0;

/// What the table saw follow a move, up to the next decision.
#[expect(clippy::struct_excessive_bools, reason = "one flag per public outcome")]
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct Outcome {
    fired_live: bool,
    fired_blank: bool,
    ejected_live: bool,
    ejected_blank: bool,
    damage: u32,
    healed: bool,
    peeked: bool,
    round_ended: bool,
}

/// One decision and the public context it was made in.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Turn {
    actor: Seat,
    mv: Move,
    round: u32,
    /// The round's loads before the one in the gun.
    load_in_round: u32,
    /// The match's loads up to the one in the gun.
    loads: u32,
    shells_left: u32,
    /// The match's shells gone from the gun before the move.
    exited: u32,
    outcome: Outcome,
}

/// The last [`HISTORY_LEN`] turns of one match and the public counters
/// that place them (see the module docs).
#[derive(Clone, Debug)]
pub struct History {
    /// The most recent turn first.
    turns: VecDeque<Turn>,
    round: u32,
    /// Loads dealt this round.
    round_loads: u32,
    /// Loads dealt this match.
    loads: u32,
    shells_left: u32,
    /// Shells fired or ejected this match.
    exited: u32,
}

impl Default for History {
    fn default() -> Self {
        Self {
            turns: VecDeque::with_capacity(HISTORY_LEN),
            round: 0,
            round_loads: 0,
            loads: 0,
            shells_left: 0,
            exited: 0,
        }
    }
}

impl History {
    /// Forgets every turn, for a new match.
    pub fn reset(&mut self) {
        self.turns.clear();
        self.round = 0;
        self.round_loads = 0;
        self.loads = 0;
        self.shells_left = 0;
        self.exited = 0;
    }

    /// The turns kept, at most [`HISTORY_LEN`].
    #[must_use]
    pub fn len(&self) -> usize {
        self.turns.len()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.turns.is_empty()
    }

    /// Records `actor` playing `mv`, before its notes are observed; the
    /// oldest turn goes when [`HISTORY_LEN`] are kept.
    pub fn record(&mut self, actor: Seat, mv: Move) {
        if self.turns.len() == HISTORY_LEN {
            self.turns.pop_back();
        }
        self.turns.push_front(Turn {
            actor,
            mv,
            round: self.round,
            load_in_round: self.round_loads.saturating_sub(1),
            loads: self.loads,
            shells_left: self.shells_left,
            exited: self.exited,
            outcome: Outcome::default(),
        });
    }

    /// Reads one answer's notes: the public events only.
    pub fn observe(&mut self, notes: &[Note]) {
        for note in notes {
            if let Note::Shown(event) = *note {
                self.witness(event);
            }
        }
    }

    fn witness(&mut self, event: GameEvent) {
        let mut outcome = Outcome::default();
        match event {
            GameEvent::RoundBegan { round, .. } => {
                self.round = round;
                self.round_loads = 0;
                self.shells_left = 0;
            }
            GameEvent::Loaded { load } => {
                self.round_loads += 1;
                self.loads += 1;
                self.shells_left = load.live + load.blank;
            }
            GameEvent::Fired { shell, applied, .. } => {
                self.shell_gone();
                outcome.fired_live = shell == Shell::Live;
                outcome.fired_blank = shell == Shell::Blank;
                outcome.damage = applied;
            }
            GameEvent::Ejected { shell, .. } => {
                self.shell_gone();
                outcome.ejected_live = shell == Shell::Live;
                outcome.ejected_blank = shell == Shell::Blank;
            }
            GameEvent::Healed { .. } => outcome.healed = true,
            GameEvent::Used {
                item: Item::Glass | Item::Phone,
                ..
            } => outcome.peeked = true,
            GameEvent::RoundWon { .. } => outcome.round_ended = true,
            _ => return,
        }
        if let Some(turn) = self.turns.front_mut() {
            let seen = &mut turn.outcome;
            seen.fired_live |= outcome.fired_live;
            seen.fired_blank |= outcome.fired_blank;
            seen.ejected_live |= outcome.ejected_live;
            seen.ejected_blank |= outcome.ejected_blank;
            seen.damage += outcome.damage;
            seen.healed |= outcome.healed;
            seen.peeked |= outcome.peeked;
            seen.round_ended |= outcome.round_ended;
        }
    }

    fn shell_gone(&mut self) {
        self.shells_left = self.shells_left.saturating_sub(1);
        self.exited += 1;
    }

    /// Writes the turns for `me` (see the module docs) into `out`.
    ///
    /// # Panics
    ///
    /// If `out` is not `HISTORY_LEN * HISTORY_DIM` long.
    pub fn encode(&self, table: Table, me: Seat, out: &mut [f32]) {
        assert_eq!(
            out.len(),
            HISTORY_LEN * HISTORY_DIM,
            "a history has HISTORY_LEN * HISTORY_DIM entries"
        );
        out.fill(0.0);
        let at = |seat| offset(table, me, seat);
        for (turn, token) in self.turns.iter().zip(out.as_chunks_mut::<HISTORY_DIM>().0) {
            let (kind, item, first, second) = match turn.mv {
                Move::Shoot { target } => (0, None, Some(target), None),
                Move::Use { item } => (1, Some(item), None, None),
                Move::Jam { target } => (2, None, Some(target), None),
                Move::Steal { owner, item } => (3, Some(item), Some(owner), None),
                Move::StealJam { owner, target } => (4, None, Some(owner), Some(target)),
            };
            let mut w = Writer::new(token);
            w.flag(true);
            w.one_hot(at(turn.actor), SEATS);
            w.one_hot(Some(kind), KINDS);
            w.one_hot(item.and_then(direct), DIRECT_ITEMS.len());
            w.one_hot(first.and_then(at), SEATS);
            w.one_hot(second.and_then(at), SEATS);
            w.one_hot(usize::try_from(turn.round).ok(), ROUNDS);
            w.one_hot(usize::try_from(turn.load_in_round).ok().map(|i| i.min(LOADS - 1)), LOADS);
            w.scaled(turn.shells_left, SHELL_SCALE);
            w.flag(turn.loads == self.loads);
            w.put(capped(self.exited - turn.exited, SHELL_SCALE));
            let seen = turn.outcome;
            w.flag(seen.fired_live);
            w.flag(seen.fired_blank);
            w.flag(seen.ejected_live);
            w.flag(seen.ejected_blank);
            w.put(capped(seen.damage, DAMAGE_SCALE));
            w.flag(seen.healed);
            w.flag(seen.peeked);
            w.flag(seen.round_ended);
            w.finish(HISTORY_DIM);
        }
    }
}

/// `value / scale`, at most 1.
#[expect(clippy::cast_precision_loss, reason = "small counts")]
fn capped(value: u32, scale: f32) -> f32 {
    (value as f32 / scale).min(1.0)
}

#[cfg(test)]
#[expect(clippy::float_cmp, reason = "tokens hold exact small fractions")]
mod tests {
    use buckshot_rules::view::{Observer, View};
    use buckshot_rules::{Config, GameEvent, Note, Phase, Request, RoundRules, Seat, Secret, Shell, Stepper, Table, request, start};

    use super::{HISTORY_DIM, HISTORY_LEN, History};
    use crate::action::{encode_move, offset, position};
    use crate::rng::Rng;

    const ACTOR: usize = 1;
    const KIND: usize = 5;
    const ITEM: usize = 10;
    const FIRST: usize = 17;
    const SECOND: usize = 21;
    const ROUND: usize = 25;
    const LOAD: usize = 28;
    const SHELLS_LEFT: usize = 32;
    const SAME_LOAD: usize = 33;
    const CONSUMED: usize = 34;

    /// The index of the set flag of a one-hot field, if any.
    fn hot(token: &[f32], at: usize, size: usize) -> Option<usize> {
        token[at..at + size].iter().position(|x| *x == 1.0)
    }

    /// The action a token names, read from the seat it was encoded for.
    fn action_of(token: &[f32]) -> usize {
        let item = || hot(token, ITEM, 7).unwrap();
        let first = || hot(token, FIRST, 4).unwrap();
        let second = || hot(token, SECOND, 4).unwrap();
        match hot(token, KIND, 5).unwrap() {
            0 => first(),
            1 => 4 + item(),
            2 => 11 + first() - 1,
            3 => 14 + (first() - 1) * 7 + item(),
            _ => 35 + (first() - 1) * 3 + second() - 1,
        }
    }

    /// One decision of a random match, as the test saw it.
    struct Decision<'a> {
        table: Table,
        me: Seat,
        view: &'a View,
        history: &'a History,
        /// Every decision before this one: its seat and its action from that seat.
        played: &'a [(Seat, usize)],
        /// Every decision before this one: the match's loads, the round's
        /// loads and the gun's shells when it was made.
        context: &'a [(u32, u32, u32)],
        loads: u32,
    }

    /// Plays a random match at `table`, keeping a history from its notes, and
    /// calls `check` at every decision before the move is recorded. Returns
    /// the history at the end and the decisions made.
    fn play(table: Table, seed: u64, mut check: impl FnMut(&Decision<'_>)) -> (History, usize) {
        let config = Config::new(table, &[RoundRules::default_round(); 3]).unwrap();
        let mut rng = Rng::new(seed, 3);
        let started = start(&config);
        let mut state = started.state;
        let mut observer = Observer::new(table);
        let mut history = History::default();
        observer.observe(started.notes.as_slice());
        history.observe(started.notes.as_slice());
        let mut stepper = Stepper::default();
        let mut played = Vec::new();
        let mut context = Vec::new();
        let (mut loads, mut round_loads) = (0, 0);
        while !matches!(state.phase, Phase::Ended) {
            let answer = match request(&config, &state) {
                Request::Draw { range, .. } => rng.below(range.extra + 2),
                Request::Choose(menu) => {
                    let me = menu.seat();
                    let view = observer.view(&config, &state, me);
                    check(&Decision {
                        table,
                        me,
                        view: &view,
                        history: &history,
                        played: &played,
                        context: &context,
                        loads,
                    });
                    let n = rng.below(u32::try_from(menu.len()).unwrap());
                    let mv = menu.clamped(n).unwrap().to_move();
                    history.record(me, mv);
                    played.push((me, encode_move(table, me, mv).unwrap()));
                    context.push((loads, round_loads, view.board.gun.remaining));
                    n
                }
                Request::Finished | Request::Stuck => unreachable!("a default match ends"),
            };
            assert!(stepper.answer(&config, &mut state, answer));
            observer.observe(stepper.notes());
            history.observe(stepper.notes());
            for note in stepper.notes() {
                match note {
                    Note::Shown(GameEvent::RoundBegan { .. }) => round_loads = 0,
                    Note::Shown(GameEvent::Loaded { .. }) => {
                        loads += 1;
                        round_loads += 1;
                    }
                    _ => {}
                }
            }
        }
        (history, played.len())
    }

    fn encoded(history: &History, table: Table, me: Seat) -> Vec<f32> {
        let mut out = vec![f32::NAN; HISTORY_LEN * HISTORY_DIM];
        history.encode(table, me, &mut out);
        out
    }

    /// The history keeps the last `HISTORY_LEN` turns, newest first, then
    /// zero tokens, and a reset forgets every turn.
    #[test]
    fn the_ring_keeps_the_last_turns_and_resets() {
        let mut longest = 0;
        for (table, seed) in [Table::TwoSeats, Table::FourSeats]
            .into_iter()
            .flat_map(|t| (0..6).map(move |s| (t, s)))
        {
            let (mut history, decisions) = play(table, seed, |at| {
                assert_eq!(at.history.len(), at.played.len().min(HISTORY_LEN));
                let out = encoded(at.history, at.table, at.me);
                for (i, token) in out.chunks(HISTORY_DIM).enumerate() {
                    assert!(token.iter().all(|x| (0.0..=1.0).contains(x)), "token {i} in 0..=1");
                    if i < at.history.len() {
                        assert_eq!(token[0], 1.0, "token {i} is a turn");
                        let (actor, action) = at.played[at.played.len() - 1 - i];
                        let from = offset(at.table, at.me, actor).unwrap();
                        assert_eq!(hot(token, ACTOR, 4), Some(from), "token {i}: the actor's offset");
                        if from == 0 {
                            assert_eq!(action_of(token), action, "token {i}: one's own move");
                        }
                    } else {
                        assert!(token.iter().all(|x| *x == 0.0), "token {i} is padding");
                    }
                }
            });
            longest = longest.max(decisions);
            assert_eq!(history.len(), decisions.min(HISTORY_LEN));
            history.reset();
            assert!(history.is_empty());
            assert!(
                encoded(&history, table, Seat::Seat0).iter().all(|x| *x == 0.0),
                "a reset history is all padding"
            );
        }
        assert!(longest > HISTORY_LEN, "no match outlasted the ring: {longest} decisions");
    }

    /// Every seat reads the same turns with the seats rotated to its own
    /// offsets, and the actor reads back the action it played.
    #[test]
    fn tokens_name_seats_by_offset_from_the_reader() {
        let mut checked = 0;
        for table in [Table::TwoSeats, Table::ThreeSeats, Table::FourSeats] {
            let seats = table.seats().len();
            for seed in 0..4 {
                play(table, seed, |at| {
                    let by_seat: Vec<Vec<f32>> = table.seats().iter().map(|reader| encoded(at.history, table, reader)).collect();
                    for i in 0..at.history.len() {
                        let (actor, action) = at.played[at.played.len() - 1 - i];
                        let own = &by_seat[position(table, actor).unwrap()];
                        let own_token = &own[i * HISTORY_DIM..(i + 1) * HISTORY_DIM];
                        assert_eq!(action_of(own_token), action, "{table:?}: the actor reads its own action");
                        for (reader, out) in table.seats().iter().zip(&by_seat) {
                            let token = &out[i * HISTORY_DIM..(i + 1) * HISTORY_DIM];
                            let shift = offset(table, reader, actor).unwrap();
                            assert_eq!(hot(token, ACTOR, 4), Some(shift));
                            for field in [FIRST, SECOND] {
                                let rotated = hot(own_token, field, 4).map(|o| (o + shift) % seats);
                                assert_eq!(hot(token, field, 4), rotated, "{table:?}: field {field} rotates with the reader");
                            }
                            assert_eq!(token[KIND..FIRST], own_token[KIND..FIRST], "the move and item read alike");
                            assert_eq!(token[ROUND..], own_token[ROUND..], "the context reads alike");
                        }
                        checked += 1;
                    }
                });
            }
        }
        assert!(checked > 1000, "few tokens checked: {checked}");
    }

    /// The history is a function of the moves and the public events: another
    /// seat's secrets (what its glass or phone showed) never reach a token.
    #[test]
    fn secrets_never_reach_the_history() {
        let mut compared = 0;
        for table in [Table::TwoSeats, Table::ThreeSeats, Table::FourSeats] {
            let config = Config::new(table, &[RoundRules::default_round(); 3]).unwrap();
            for seed in 0..4 {
                let mut rng = Rng::new(seed, 5);
                let started = start(&config);
                let mut state = started.state;
                let mut history = History::default();
                let mut misled = History::default();
                let rumours = |notes: &[Note]| -> Vec<Note> {
                    notes
                        .iter()
                        .map(|note| match *note {
                            Note::Told { seat, secret } => Note::Told {
                                seat,
                                secret: match secret {
                                    Secret::Glimpse { shell: Shell::Live } => Secret::Glimpse { shell: Shell::Blank },
                                    Secret::Clue { position, .. } => Secret::Clue {
                                        position: position + 1,
                                        shell: Shell::Live,
                                    },
                                    _ => Secret::Glimpse { shell: Shell::Live },
                                },
                            },
                            Note::Shown(_) => *note,
                        })
                        .collect()
                };
                history.observe(started.notes.as_slice());
                misled.observe(&rumours(started.notes.as_slice()));
                let mut stepper = Stepper::default();
                let mut told = 0;
                while !matches!(state.phase, Phase::Ended) {
                    let answer = match request(&config, &state) {
                        Request::Draw { range, .. } => rng.below(range.extra + 2),
                        Request::Choose(menu) => {
                            for reader in table.seats().iter() {
                                assert_eq!(
                                    encoded(&history, table, reader),
                                    encoded(&misled, table, reader),
                                    "{table:?} seed {seed}: a secret changed the history"
                                );
                                compared += 1;
                            }
                            let n = rng.below(u32::try_from(menu.len()).unwrap());
                            let mv = menu.clamped(n).unwrap().to_move();
                            history.record(menu.seat(), mv);
                            misled.record(menu.seat(), mv);
                            n
                        }
                        Request::Finished | Request::Stuck => unreachable!("a default match ends"),
                    };
                    assert!(stepper.answer(&config, &mut state, answer));
                    told += stepper.notes().iter().filter(|note| matches!(note, Note::Told { .. })).count();
                    history.observe(stepper.notes());
                    misled.observe(&rumours(stepper.notes()));
                }
                assert!(told > 0, "{table:?} seed {seed}: no secret was told");
            }
        }
        assert!(compared > 300, "few histories compared: {compared}");
    }

    /// Each token's context matches the board when its move was made, and
    /// `same load` and `shells gone since` follow the loads and the shots.
    #[test]
    fn context_follows_loads_and_shots() {
        let (mut same, mut other, mut gone) = (0, 0, 0);
        for table in [Table::TwoSeats, Table::ThreeSeats, Table::FourSeats] {
            for seed in 0..6 {
                let mut boards: Vec<(u32, u32, u32)> = Vec::new();
                play(table, seed, |at| {
                    let out = encoded(at.history, at.table, at.me);
                    for i in 0..at.history.len() {
                        let token = &out[i * HISTORY_DIM..(i + 1) * HISTORY_DIM];
                        let turn = at.played.len() - 1 - i;
                        let (loads, round_loads, shells) = at.context[turn];
                        let (round, load_index, remaining) = boards[turn];
                        assert_eq!(remaining, shells);
                        assert_eq!(hot(token, ROUND, 3), usize::try_from(round).ok());
                        let load = usize::try_from(round_loads - 1).unwrap().min(3);
                        assert_eq!(hot(token, LOAD, 4), Some(load));
                        if round_loads <= 4 {
                            assert_eq!(load, usize::try_from(load_index).unwrap(), "the board's load index");
                        }
                        assert_eq!(token[SHELLS_LEFT] * 8.0, f32::from(u16::try_from(shells).unwrap()));
                        let on_this_load = loads == at.loads;
                        assert_eq!(token[SAME_LOAD], f32::from(u8::from(on_this_load)), "token {i}");
                        if on_this_load {
                            let since = shells - at.view.board.gun.remaining;
                            assert_eq!(token[CONSUMED] * 8.0, f32::from(u16::try_from(since).unwrap()), "token {i}");
                            same += 1;
                            gone += usize::from(since > 0);
                        } else {
                            assert!(token[CONSUMED] > 0.0, "token {i}: another load came, so a shell went");
                            other += 1;
                        }
                    }
                    boards.push((at.view.board.round.index, at.view.load_index, at.view.board.gun.remaining));
                });
            }
        }
        assert!(same > 100 && other > 100 && gone > 100, "{same} {other} {gone}");
    }
}
