//! What one seat sees of a match, and what that tells of the rest: the
//! [`Board`] every seat sees, built from a state by [`board`]
//! (`simple/point.bend`), and the seat's [`Heard`] log, cut from an answer's
//! notes by [`hear`] (domain.bend). From a board and a log, the pieces of the
//! player's belief (`player/belief.bend`) follow: the state behind an Idle
//! board ([`idle_state`]), the shell orders the log allows ([`Shells`]) and
//! the loads drawn from the deck ([`dealt_loads`]).
//!
//! A board and a log hold no hidden state: neither type has a field for the
//! gun's order or the deck, and a log holds one seat's secrets only. So all
//! the inference here runs on what that seat could see.
//!
//! The rules machine never calls this module, so no Bend branch is labelled
//! here; `branch-map.toml` lists it as Rust-only.

use crate::domain::{Config, Direction, GameEvent, Gun, Item, Load, LoadRule, Note, Ring, Seat, Secret, Shell, Slots, Table};
use crate::items::invert;
use crate::machine::initial;
use crate::rules::{load_actual, load_next, predecessor, world_load_rule};
use crate::state::{Deck, FirstDeathCheck, Jam, Phase, Players, SeatRecord, State, World};

/// One log entry as one seat heard it (domain.bend `Heard`). It has no seat
/// field, so another seat's secret has nowhere to go.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Heard {
    Witnessed(GameEvent),
    Learned(Secret),
}

/// domain.bend `hear`: every public event of `notes` and the secrets told to `me`, in order.
pub fn hear(notes: &[Note], me: Seat) -> impl Iterator<Item = Heard> + '_ {
    notes.iter().filter_map(move |note| match *note {
        Note::Shown(event) => Some(Heard::Witnessed(event)),
        Note::Told { seat, secret } => (seat == me).then_some(Heard::Learned(secret)),
    })
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RoundView {
    pub index: u32,
    pub rounds: u32,
    pub health: u32,
}

/// A seat's health counter, hidden while the seat is jammed (domain.bend `Counter`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Counter {
    Unjammed { health: u32 },
    Jammed,
}

/// A seat's part in item distribution (domain.bend `Briefcase`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Briefcase {
    NotGrabbing,
    Grabbing,
    Holding(Item),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SeatView {
    pub counter: Counter,
    pub slots: Slots,
    pub cash: u32,
    pub briefcase: Briefcase,
}

/// The gun as every seat sees it: the last shown load and the shells left,
/// not their order or their live and blank split.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct GunView {
    pub shown: Load,
    pub remaining: u32,
    pub sawed: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    Idle,
    Aiming,
    Jamming,
    Stealing,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Stage {
    Setup,
    Distributing,
    Loading,
    Playing { seat: Seat, mode: Mode },
    MatchOver,
}

/// What every seat sees of the table (domain.bend `Board`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Board {
    pub round: RoundView,
    pub views: Ring<SeatView>,
    pub gun: GunView,
    pub direction: Direction,
    pub stage: Stage,
}

/// simple/point.bend `board`.
#[must_use]
pub fn board(config: &Config, state: &State) -> Board {
    let world = &state.world;
    Board {
        round: RoundView {
            index: world.round_index,
            rounds: config.plan_length(),
            health: world.round_health,
        },
        views: Ring::from_fn(config.table(), |seat| seat_view(state, seat)),
        gun: GunView {
            shown: world.shown,
            remaining: world.gun.len(),
            sawed: world.sawed,
        },
        direction: world.direction,
        stage: stage(state.phase),
    }
}

/// simple/point.bend `seat.view`, with `counter.of` and sm/items.bend `briefcase`.
fn seat_view(state: &State, seat: Seat) -> SeatView {
    let record = state.players.get(seat).unwrap_or(SeatRecord::FRESH);
    let counter = if record.jam.jammed() {
        Counter::Jammed
    } else {
        Counter::Unjammed { health: record.health }
    };
    let grabbing = state.grabs.grabbing.get(seat).unwrap_or(false);
    let briefcase = match (grabbing, state.grabs.holding.get(seat).flatten()) {
        (false, _) => Briefcase::NotGrabbing,
        (true, None) => Briefcase::Grabbing,
        (true, Some(item)) => Briefcase::Holding(item),
    };
    SeatView {
        counter,
        slots: record.slots,
        cash: record.cash,
        briefcase,
    }
}

/// simple/point.bend `phase.stage`.
const fn stage(phase: Phase) -> Stage {
    match phase {
        Phase::NeedBatch | Phase::NeedSwap { .. } => Stage::Loading,
        Phase::Idle { seat } | Phase::NeedPhone { seat, .. } => Stage::Playing { seat, mode: Mode::Idle },
        Phase::Ended => Stage::MatchOver,
        Phase::NeedTurnAmount { .. } | Phase::NeedItem { .. } | Phase::Stalled => Stage::Distributing,
        Phase::NeedFirst | Phase::NeedHealth | Phase::NeedAmount | Phase::Blocked { .. } => Stage::Setup,
    }
}

/// player/belief.bend `world.event`: the round and load counters an event moves.
fn world_event(event: GameEvent, world: World) -> World {
    match event {
        GameEvent::RoundBegan { round, health, first } => World {
            round_index: round,
            round_health: health,
            first_turn: first,
            load_index: 0,
            first_sequence: true,
            checking_first_death: FirstDeathCheck::On,
            ..world
        },
        GameEvent::Loaded { load } => World {
            shown: load,
            load_index: load_next(world.first_sequence, world.load_index),
            first_sequence: false,
            ..world
        },
        GameEvent::GrabbingBegan { .. }
        | GameEvent::Granted { .. }
        | GameEvent::Placed { .. }
        | GameEvent::GrabbingEnded { .. }
        | GameEvent::DistributionDone
        | GameEvent::TurnSkipped { .. }
        | GameEvent::JamLifted { .. }
        | GameEvent::TurnGiven { .. }
        | GameEvent::PickedUp { .. }
        | GameEvent::Fired { .. }
        | GameEvent::Died { .. }
        | GameEvent::Used { .. }
        | GameEvent::Healed { .. }
        | GameEvent::Ejected { .. }
        | GameEvent::Inverted { .. }
        | GameEvent::JamApplied { .. }
        | GameEvent::DirectionFlipped { .. }
        | GameEvent::RoundWon { .. }
        | GameEvent::MatchConcluded => world,
    }
}

/// The public events of a log.
fn witnessed(log: &[Heard]) -> impl Iterator<Item = GameEvent> + '_ {
    log.iter().filter_map(|heard| match *heard {
        Heard::Witnessed(event) => Some(event),
        Heard::Learned(_) => None,
    })
}

/// player/belief.bend `seat.of`: a jammed counter reads as no health, which
/// the log's events may restore.
const fn seat_of(view: SeatView) -> SeatRecord {
    let (health, jam) = match view.counter {
        Counter::Unjammed { health } => (health, Jam::Free),
        Counter::Jammed => (0, Jam::Jammed),
    };
    SeatRecord {
        health,
        jam,
        cash: view.cash,
        slots: view.slots,
    }
}

fn update(players: Players, seat: Seat, change: impl FnOnce(SeatRecord) -> SeatRecord) -> Players {
    match players.get(seat) {
        Some(record) => players.set(seat, change(record)),
        None => players,
    }
}

/// player/belief.bend `players.event`: only the counters are replayed.
fn players_event(event: GameEvent, players: Players) -> Players {
    match event {
        GameEvent::RoundBegan { health, .. } => players.entries().fold(players, |all, (seat, record)| {
            all.set(
                seat,
                SeatRecord {
                    health,
                    jam: Jam::Free,
                    cash: record.cash,
                    slots: Slots::EMPTY,
                },
            )
        }),
        GameEvent::Fired { target, health, .. } => update(players, target, |record| SeatRecord { health, ..record }),
        GameEvent::Healed { seat, health } => update(players, seat, |record| SeatRecord { health, ..record }),
        GameEvent::JamApplied { target, .. } => update(players, target, |record| SeatRecord {
            jam: Jam::Jammed,
            ..record
        }),
        GameEvent::TurnSkipped { seat } => update(players, seat, |record| SeatRecord {
            jam: Jam::JammedSkipped,
            ..record
        }),
        GameEvent::JamLifted { seat } => update(players, seat, |record| SeatRecord { jam: Jam::Free, ..record }),
        GameEvent::GrabbingBegan { .. }
        | GameEvent::Granted { .. }
        | GameEvent::Placed { .. }
        | GameEvent::GrabbingEnded { .. }
        | GameEvent::DistributionDone
        | GameEvent::Loaded { .. }
        | GameEvent::TurnGiven { .. }
        | GameEvent::PickedUp { .. }
        | GameEvent::Died { .. }
        | GameEvent::Used { .. }
        | GameEvent::Ejected { .. }
        | GameEvent::Inverted { .. }
        | GameEvent::DirectionFlipped { .. }
        | GameEvent::RoundWon { .. }
        | GameEvent::MatchConcluded => players,
    }
}

/// player/belief.bend `state.of`: the state at an Idle board, `None` at any
/// other board. It is the initial state with the log's counters replayed and
/// the board's visible records restored; its gun is empty and its decks
/// full, for the belief to fill with each order and deck it allows.
#[must_use]
pub fn idle_state(config: &Config, board: &Board, log: &[Heard]) -> Option<State> {
    let Stage::Playing { seat, mode: Mode::Idle } = board.stage else {
        return None;
    };
    let base = initial(config);
    let replayed = witnessed(log).fold(base.world, |world, event| world_event(event, world));
    let world = World {
        round_index: board.round.index,
        round_health: board.round.health,
        shown: board.gun.shown,
        direction: board.direction,
        sawed: board.gun.sawed,
        turn: Some(seat),
        ..replayed
    };
    let views = board.views;
    let of_views = views
        .entries()
        .fold(Players::fill(views.table(), SeatRecord::FRESH), |players, (at, view)| {
            players.set(at, seat_of(view))
        });
    let counted = witnessed(log).fold(of_views, |players, event| players_event(event, players));
    let players = views.entries().fold(counted, |players, (at, view)| {
        update(players, at, |record| SeatRecord {
            slots: view.slots,
            cash: view.cash,
            ..record
        })
    });
    Some(State {
        world,
        players,
        grabs: base.grabs,
        phase: Phase::Idle { seat },
    })
}

/// A load the log saw dealt: the load shown and the rule it was dealt under.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DealtLoad {
    table: Table,
    rule: LoadRule,
    shown: Load,
}

impl DealtLoad {
    /// player/belief.bend `deck.load` for one deck the table may hold: the
    /// deck the load was drawn from (an empty deck is refilled first), and
    /// for each of its batches that shows this load, the deck that batch
    /// leaves, in batch order.
    pub fn draws(self, deck: Deck) -> (Deck, impl Iterator<Item = Deck>) {
        let from = if deck.is_empty() { Deck::full(self.table) } else { deck };
        let left = from
            .iter()
            .filter(move |batch| load_actual(self.rule, batch.load) == self.shown)
            .map(move |batch| from.without(batch.id));
        (from, left)
    }
}

/// Every load the log saw dealt, in order (player/belief.bend `deck.log`).
pub fn dealt_loads<'a>(config: &'a Config, log: &'a [Heard]) -> impl Iterator<Item = DealtLoad> + 'a {
    witnessed(log)
        .scan(initial(config).world, |world, event| {
            *world = world_event(event, *world);
            Some(match event {
                GameEvent::Loaded { load } => Some(DealtLoad {
                    table: config.table(),
                    rule: world_load_rule(config, world),
                    shown: load,
                }),
                GameEvent::RoundBegan { .. }
                | GameEvent::GrabbingBegan { .. }
                | GameEvent::Granted { .. }
                | GameEvent::Placed { .. }
                | GameEvent::GrabbingEnded { .. }
                | GameEvent::DistributionDone
                | GameEvent::TurnSkipped { .. }
                | GameEvent::JamLifted { .. }
                | GameEvent::TurnGiven { .. }
                | GameEvent::PickedUp { .. }
                | GameEvent::Fired { .. }
                | GameEvent::Died { .. }
                | GameEvent::Used { .. }
                | GameEvent::Healed { .. }
                | GameEvent::Ejected { .. }
                | GameEvent::Inverted { .. }
                | GameEvent::JamApplied { .. }
                | GameEvent::DirectionFlipped { .. }
                | GameEvent::RoundWon { .. }
                | GameEvent::MatchConcluded => None,
            })
        })
        .flatten()
}

/// Position `i`'s bit of a load's shells.
const fn bit(i: u32) -> u64 {
    match 1u64.checked_shl(i) {
        Some(b) => b,
        None => 0,
    }
}

/// What a log tells of the gun since its last `Loaded`: the load, how many of
/// its shells have left the gun, which were inverted while chambered, and the
/// shells the log fixes (each fired or ejected shell, and with the seat's
/// secrets each glimpse and phone clue). Positions count from the load's
/// first shell, so a shot moves the chamber one position on and every clue
/// stays where it was.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Shells {
    /// `None` before the log's first `Loaded`: there is no gun yet.
    load: Option<Load>,
    gone: u32,
    inverted: u64,
    /// The positions with a known shell, and which of them were dealt live.
    known: u64,
    live: u64,
    /// False once two facts disagree, or one names a shell the gun does not hold.
    possible: bool,
}

impl Shells {
    const NONE: Self = Self {
        load: None,
        gone: 0,
        inverted: 0,
        known: 0,
        live: 0,
        possible: true,
    };

    /// What the log's public events tell.
    #[must_use]
    pub fn public(log: &[Heard]) -> Self {
        witnessed(log).fold(Self::NONE, Self::witness)
    }

    /// What the log tells its own seat: the public events and its secrets.
    #[must_use]
    pub fn private(log: &[Heard]) -> Self {
        log.iter().fold(Self::NONE, |shells, heard| match *heard {
            Heard::Witnessed(event) => shells.witness(event),
            Heard::Learned(secret) => shells.learn(secret),
        })
    }

    /// player/belief.bend `orders.event`.
    fn witness(self, event: GameEvent) -> Self {
        match event {
            GameEvent::Loaded { load } => Self {
                load: Some(load),
                ..Self::NONE
            },
            GameEvent::Fired { shell, .. } | GameEvent::Ejected { shell, .. } => {
                let shells = self.fix(0, shell);
                Self {
                    gone: shells.gone.saturating_add(1),
                    ..shells
                }
            }
            GameEvent::Inverted { .. } => match self.at(0) {
                Some(chamber) => Self {
                    inverted: self.inverted ^ bit(chamber),
                    ..self
                },
                None => self.impossible(),
            },
            GameEvent::RoundBegan { .. }
            | GameEvent::GrabbingBegan { .. }
            | GameEvent::Granted { .. }
            | GameEvent::Placed { .. }
            | GameEvent::GrabbingEnded { .. }
            | GameEvent::DistributionDone
            | GameEvent::TurnSkipped { .. }
            | GameEvent::JamLifted { .. }
            | GameEvent::TurnGiven { .. }
            | GameEvent::PickedUp { .. }
            | GameEvent::Died { .. }
            | GameEvent::Used { .. }
            | GameEvent::Healed { .. }
            | GameEvent::JamApplied { .. }
            | GameEvent::DirectionFlipped { .. }
            | GameEvent::RoundWon { .. }
            | GameEvent::MatchConcluded => self,
        }
    }

    /// player/belief.bend `orders.secret`: a phone's position counts from 1.
    fn learn(self, secret: Secret) -> Self {
        match secret {
            Secret::Glimpse { shell } => self.fix(0, shell),
            Secret::Clue { position, shell } => self.fix(predecessor(position), shell),
            Secret::NoClue | Secret::EmptyBriefcase => self,
        }
    }

    const fn impossible(self) -> Self {
        Self { possible: false, ..self }
    }

    /// The load position of the gun's `k`-th shell (0 is the chamber), if the gun has one.
    fn at(self, k: u32) -> Option<u32> {
        let load = self.load?;
        let position = self.gone.checked_add(k)?;
        (position < load.live.saturating_add(load.blank)).then_some(position)
    }

    /// The gun's `k`-th shell is `shell`.
    fn fix(self, k: u32, shell: Shell) -> Self {
        let Some(position) = self.at(k) else {
            return self.impossible();
        };
        let at = bit(position);
        let dealt = if self.inverted & at == 0 { shell } else { invert(shell) };
        let live = if dealt == Shell::Live { at } else { 0 };
        if self.known & at != 0 && self.live & at != live {
            return self.impossible();
        }
        Self {
            known: self.known | at,
            live: self.live | live,
            ..self
        }
    }

    /// The gun now, had the load been dealt in `order`; `None` if the log rules that order out.
    fn now(self, order: Gun) -> Option<Gun> {
        let dealt_live = |position| order.nth(position) == Some(Shell::Live);
        let agrees =
            (0..order.len()).all(|position| self.known & bit(position) == 0 || (self.live & bit(position) != 0) == dealt_live(position));
        if !agrees {
            return None;
        }
        let left = (self.gone..order.len()).filter_map(|position| {
            let shell = order.nth(position)?;
            Some(if self.inverted & bit(position) == 0 { shell } else { invert(shell) })
        });
        Gun::from_shells(left)
    }

    /// player/belief.bend `orders.log`: every order the gun may now hold, one
    /// per order of the load the log allows (so a repeated order keeps its
    /// multiplicity), in the order Bend lists them.
    #[must_use]
    pub fn orders(self) -> Vec<Gun> {
        match self.load {
            Some(load) if self.possible => dealt_orders(load).into_iter().filter_map(|order| self.now(order)).collect(),
            Some(_) | None => Vec::new(),
        }
    }
}

fn prepend(shell: Shell, orders: Vec<Gun>) -> Vec<Gun> {
    orders.into_iter().map(|order| order.push_front(shell)).collect()
}

/// player/belief.bend `orders`: every order of `live` live and `blank` blank
/// shells, live first. `fuel` is the shells still to place.
fn orders(fuel: u32, live: u32, blank: u32) -> Vec<Gun> {
    match (fuel.checked_sub(1), live.checked_sub(1), blank.checked_sub(1)) {
        (None, None, None) => vec![Gun::EMPTY],
        (Some(fuel), None, Some(blank)) => prepend(Shell::Blank, orders(fuel, 0, blank)),
        (Some(fuel), Some(live), None) => prepend(Shell::Live, orders(fuel, live, 0)),
        (Some(less), Some(fewer_live), Some(fewer_blank)) => {
            let mut all = prepend(Shell::Live, orders(less, fewer_live, blank));
            all.extend(prepend(Shell::Blank, orders(less, live, fewer_blank)));
            all
        }
        (None, _, _) | (Some(_), None, None) => Vec::new(),
    }
}

/// player/belief.bend `orders.load`.
fn dealt_orders(load: Load) -> Vec<Gun> {
    orders(load.live.wrapping_add(load.blank), load.live, load.blank)
}

#[cfg(test)]
mod tests {
    use super::{Heard, Shells, hear};
    use crate::domain::{Damage, GameEvent, Gun, Load, Note, Seat, Secret, Shell};

    fn fired(shell: Shell) -> Heard {
        Heard::Witnessed(GameEvent::Fired {
            shooter: Seat::Seat1,
            target: Seat::Seat3,
            shell,
            captured: Damage::Single,
            applied: 0,
            health: 2,
        })
    }

    fn gun(shells: &[Shell]) -> Gun {
        Gun::from_shells(shells.iter().copied()).expect("a short gun")
    }

    const LOADED: Heard = Heard::Witnessed(GameEvent::Loaded {
        load: Load { live: 1, blank: 1 },
    });
    const INVERTED: Heard = Heard::Witnessed(GameEvent::Inverted { seat: Seat::Seat1 });

    #[test]
    fn a_seat_hears_the_events_and_only_its_own_secrets() {
        let mine = Secret::Glimpse { shell: Shell::Live };
        let event = GameEvent::Inverted { seat: Seat::Seat1 };
        let notes = [
            Note::Told {
                seat: Seat::Seat3,
                secret: Secret::NoClue,
            },
            Note::Shown(event),
            Note::Told {
                seat: Seat::Seat1,
                secret: mine,
            },
        ];
        assert_eq!(
            hear(&notes, Seat::Seat1).collect::<Vec<_>>(),
            [Heard::Witnessed(event), Heard::Learned(mine)]
        );
    }

    /// An inverted chamber fires as the flipped shell: of live-blank and
    /// blank-live, only the second fires live once inverted, leaving a live shell.
    #[test]
    fn a_shot_after_an_inverter_fixes_the_dealt_shell() {
        let log = [LOADED, INVERTED, fired(Shell::Live)];
        assert_eq!(Shells::public(&log).orders(), [gun(&[Shell::Live])]);
    }

    /// A clue keeps its shell as shots move the chamber on, and an inverter
    /// flips it while it is chambered.
    #[test]
    fn a_clue_follows_its_shell() {
        let load = Heard::Witnessed(GameEvent::Loaded {
            load: Load { live: 2, blank: 1 },
        });
        let clue = Heard::Learned(Secret::Clue {
            position: 2,
            shell: Shell::Blank,
        });
        let log = [load, clue, fired(Shell::Live), INVERTED];
        assert_eq!(Shells::private(&log).orders(), [gun(&[Shell::Live, Shell::Live])]);
        assert_eq!(
            Shells::public(&log).orders(),
            [gun(&[Shell::Blank, Shell::Blank]), gun(&[Shell::Live, Shell::Live])]
        );
    }

    #[test]
    fn a_log_that_contradicts_itself_allows_no_order() {
        let glimpse = Heard::Learned(Secret::Glimpse { shell: Shell::Blank });
        assert_eq!(Shells::private(&[LOADED, glimpse, fired(Shell::Live)]).orders(), []);
        let past = Heard::Learned(Secret::Clue {
            position: 3,
            shell: Shell::Live,
        });
        assert_eq!(Shells::private(&[LOADED, past]).orders(), []);
        assert_eq!(Shells::public(&[LOADED, past]).orders().len(), 2, "a secret is not public");
        assert_eq!(Shells::public(&[fired(Shell::Live)]).orders(), [], "no gun before a load");
    }
}
