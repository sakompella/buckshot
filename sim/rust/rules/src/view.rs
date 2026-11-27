//! What one seat sees of a match, and what that tells of the rest: the
//! [`Board`] every seat sees, built from a state by [`board`]
//! (`simple/point.bend`), and the seat's [`Heard`] log, cut from an answer's
//! notes by [`hear`] (domain.bend). From a board and a log, the pieces of the
//! player's belief (`player/belief.bend`) follow: the state behind an Idle
//! board ([`idle_state`]), the shell orders the log allows ([`Shells`]) and
//! the loads drawn from the deck ([`dealt_loads`]).
//!
//! An [`Observer`] keeps the same reading up to date one answer at a time,
//! for every seat at once and without allocating: it folds each answer's
//! notes into the shells each seat knows and the counters the log replays,
//! and builds one seat's [`View`] at any point.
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
use crate::point::request;
use crate::rules::{load_actual, load_next, predecessor, world_load_rule};
use crate::state::{Deck, FirstDeathCheck, Jam, Phase, Players, SeatRecord, State, World};
use crate::{Menu, Request};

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
    /// What an empty log tells: no gun yet.
    pub const EMPTY: Self = Self {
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
        witnessed(log).fold(Self::EMPTY, Self::observe_event)
    }

    /// What the log tells its own seat: the public events and its secrets.
    #[must_use]
    pub fn private(log: &[Heard]) -> Self {
        log.iter().fold(Self::EMPTY, |shells, heard| shells.observe_heard(*heard))
    }

    /// What one more log entry tells.
    #[must_use]
    pub fn observe_heard(self, heard: Heard) -> Self {
        match heard {
            Heard::Witnessed(event) => self.observe_event(event),
            Heard::Learned(secret) => self.learn(secret),
        }
    }

    /// What an answer's notes tell `me`: their public events and, for
    /// `Some(seat)`, that seat's secrets ([`hear`]); `None` reads the public
    /// events only.
    #[must_use]
    pub fn observe_notes(self, notes: &[Note], me: Option<Seat>) -> Self {
        notes.iter().fold(self, |shells, note| match *note {
            Note::Shown(event) => shells.observe_event(event),
            Note::Told { seat, secret } if Some(seat) == me => shells.learn(secret),
            Note::Told { .. } => shells,
        })
    }

    /// What one more public event tells (player/belief.bend `orders.event`).
    #[must_use]
    pub fn observe_event(self, event: GameEvent) -> Self {
        match event {
            GameEvent::Loaded { load } => Self {
                load: Some(load),
                ..Self::EMPTY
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

    /// The last load shown, `None` before the first.
    #[must_use]
    pub const fn load(&self) -> Option<Load> {
        self.load
    }

    /// The shells of the load that have left the gun, fired or ejected.
    #[must_use]
    pub const fn gone(&self) -> u32 {
        self.gone
    }

    /// The shells still in the gun: the load's shells less the gone ones, 0
    /// before the first load.
    #[must_use]
    pub fn remaining(&self) -> u32 {
        self.load
            .map_or(0, |load| load.live.saturating_add(load.blank).saturating_sub(self.gone))
    }

    /// False once two facts disagree, or one names a shell the gun does not
    /// hold; then no order is possible.
    #[must_use]
    pub const fn is_possible(&self) -> bool {
        self.possible
    }

    /// The gun's `offset`-th shell (0 is the chamber) as it would fire now,
    /// if the log fixes it: the dealt shell, flipped if an inverter flipped it.
    #[must_use]
    pub fn known_at(&self, offset: u32) -> Option<Shell> {
        let at = bit(self.at(offset)?);
        if self.known & at == 0 {
            return None;
        }
        let dealt = if self.live & at == 0 { Shell::Blank } else { Shell::Live };
        Some(if self.inverted & at == 0 { dealt } else { invert(dealt) })
    }

    /// Whether an inverter flipped the gun's `offset`-th shell (0 is the chamber).
    #[must_use]
    pub fn inverted_at(&self, offset: u32) -> bool {
        self.at(offset).is_some_and(|position| self.inverted & bit(position) != 0)
    }

    /// The gone shells by how they were dealt: `(live, blank)`, counting each
    /// fired or ejected shell as the load dealt it, before any inverter. So
    /// `load.live - live` dealt-live shells are still in the gun. Every gone
    /// shell is known while the log [`is_possible`](Self::is_possible).
    #[must_use]
    pub fn exited_counts(&self) -> (u32, u32) {
        let gone = bit(self.gone).wrapping_sub(1) & self.known;
        let live = (gone & self.live).count_ones();
        (live, gone.count_ones().saturating_sub(live))
    }

    /// How many of the orders [`Shells::orders`] lists hold a live shell at
    /// each offset, computed without listing them. `None` when the log is
    /// impossible, before the first load, or when a count outgrows `u32`.
    #[must_use]
    pub fn marginals(self) -> Option<ShellMarginals> {
        let load = self.load.filter(|_| self.possible)?;
        let len = load.live.checked_add(load.blank).filter(|len| *len <= Gun::CAPACITY)?;
        let fixed = self.known.count_ones();
        let fixed_live = (self.known & self.live).count_ones();
        let unknown = len.checked_sub(fixed)?;
        // An order deals the unknown positions the live shells the fixed ones
        // leave over; any choice of them is one order.
        let need_live = load.live.checked_sub(fixed_live);
        let need_blank = load.blank.checked_sub(fixed.checked_sub(fixed_live)?);
        let (total, unknown_live) = if let (Some(need_live), Some(_)) = (need_live, need_blank) {
            // One unknown position is live in the orders that deal the rest of
            // the unknown positions one live shell fewer.
            let with_live = if let (Some(others), Some(rest)) = (unknown.checked_sub(1), need_live.checked_sub(1)) {
                choose(others, rest)?
            } else {
                0
            };
            (choose(unknown, need_live)?, with_live)
        } else {
            (0, 0)
        };
        let remaining = self.remaining();
        let mut live_at = [0; ShellMarginals::OFFSETS];
        let mut live_remaining_sum = 0u64;
        for offset in 0..remaining {
            let at = bit(self.gone.checked_add(offset)?);
            let dealt_live = match (self.known & at != 0, self.live & at != 0) {
                (true, true) => total,
                (true, false) => 0,
                (false, _) => unknown_live,
            };
            let live = if self.inverted & at == 0 {
                dealt_live
            } else {
                total.checked_sub(dealt_live)?
            };
            live_remaining_sum = live_remaining_sum.checked_add(live)?;
            if let Some(cell) = live_at.get_mut(usize::try_from(offset).ok()?) {
                *cell = u32::try_from(live).ok()?;
            }
        }
        Some(ShellMarginals {
            total_orders: u32::try_from(total).ok()?,
            remaining,
            live_at,
            live_remaining_sum: u32::try_from(live_remaining_sum).ok()?,
        })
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

/// How many of the orders a log allows hold a live shell where: the counts
/// [`Shells::orders`] would give, from binomials instead of the list. Divide
/// by `total_orders` for the chance of each.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ShellMarginals {
    /// The orders the log allows, each order of the load once (the length of [`Shells::orders`]).
    pub total_orders: u32,
    /// The shells left in the gun.
    pub remaining: u32,
    /// For each of the first [`ShellMarginals::OFFSETS`] shells left (0 is the
    /// chamber), the orders in which it fires live now, inverters included; 0
    /// past `remaining`.
    pub live_at: [u32; ShellMarginals::OFFSETS],
    /// The live shells left, summed over the orders: the sum of `live_at`
    /// over every shell left, also past the first [`ShellMarginals::OFFSETS`].
    pub live_remaining_sum: u32,
}

impl ShellMarginals {
    /// The offsets `live_at` counts: every shell of a load from the deck.
    pub const OFFSETS: usize = 8;
}

/// The binomial coefficient `n` choose `k`, or `None` past `u64`.
fn choose(n: u32, k: u32) -> Option<u64> {
    let Some(other) = n.checked_sub(k) else {
        return Some(0);
    };
    (0..k.min(other)).try_fold(1u64, |product, i| {
        // Each partial product is itself a binomial, so the division is exact.
        product
            .checked_mul(u64::from(n.checked_sub(i)?))?
            .checked_div(u64::from(i.checked_add(1)?))
    })
}

/// One answer's notes as every seat hears them, folded into what each seat
/// knows: the shells in public and to each seat with its secrets
/// ([`Shells`]), and the counters the log replays (each seat's health and
/// jammer state as the log last set them, and the load index). Feeding it
/// every answer's notes from [`crate::start`] on keeps it equal to the batch
/// reading of each seat's whole log ([`Shells::public`], [`Shells::private`],
/// [`idle_state`]). It is `Copy` and never allocates.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Observer {
    table: Table,
    public: Shells,
    private: Ring<Shells>,
    /// `None` until an event of the log sets it.
    health: Ring<Option<u32>>,
    jam: Ring<Option<Jam>>,
    load_index: u32,
    first_sequence: bool,
}

impl Observer {
    /// What an empty log tells at `table`.
    #[must_use]
    pub const fn new(table: Table) -> Self {
        Self {
            table,
            public: Shells::EMPTY,
            private: Ring::fill(table, Shells::EMPTY),
            health: Ring::fill(table, None),
            jam: Ring::fill(table, None),
            load_index: 0,
            first_sequence: false,
        }
    }

    /// Forgets the log, for a new match at the same table.
    pub fn reset(&mut self) {
        *self = Self::new(self.table);
    }

    #[must_use]
    pub const fn table(&self) -> Table {
        self.table
    }

    /// Reads one answer's notes, oldest first.
    pub fn observe(&mut self, notes: &[Note]) {
        for note in notes {
            match *note {
                Note::Shown(event) => self.witness(event),
                Note::Told { seat, secret } => {
                    if let Some(shells) = self.private.get(seat) {
                        self.private = self.private.set(seat, shells.learn(secret));
                    }
                }
            }
        }
    }

    /// One public event: every seat's shells, and the counters
    /// player/belief.bend `players.event` and `world.event` replay.
    fn witness(&mut self, event: GameEvent) {
        self.public = self.public.observe_event(event);
        self.private = self
            .private
            .entries()
            .fold(self.private, |ring, (seat, shells)| ring.set(seat, shells.observe_event(event)));
        match event {
            GameEvent::RoundBegan { health, .. } => {
                self.health = Ring::fill(self.table, Some(health));
                self.jam = Ring::fill(self.table, Some(Jam::Free));
                self.load_index = 0;
                self.first_sequence = true;
            }
            GameEvent::Loaded { .. } => {
                self.load_index = load_next(self.first_sequence, self.load_index);
                self.first_sequence = false;
            }
            GameEvent::Fired { target: seat, health, .. } | GameEvent::Healed { seat, health } => {
                self.health = self.health.set(seat, Some(health));
            }
            GameEvent::JamApplied { target, .. } => self.jam = self.jam.set(target, Some(Jam::Jammed)),
            GameEvent::TurnSkipped { seat } => self.jam = self.jam.set(seat, Some(Jam::JammedSkipped)),
            GameEvent::JamLifted { seat } => self.jam = self.jam.set(seat, Some(Jam::Free)),
            GameEvent::GrabbingBegan { .. }
            | GameEvent::Granted { .. }
            | GameEvent::Placed { .. }
            | GameEvent::GrabbingEnded { .. }
            | GameEvent::DistributionDone
            | GameEvent::TurnGiven { .. }
            | GameEvent::PickedUp { .. }
            | GameEvent::Died { .. }
            | GameEvent::Used { .. }
            | GameEvent::Ejected { .. }
            | GameEvent::Inverted { .. }
            | GameEvent::DirectionFlipped { .. }
            | GameEvent::RoundWon { .. }
            | GameEvent::MatchConcluded => {}
        }
    }

    /// The shells as the public events tell them.
    #[must_use]
    pub const fn public_shells(&self) -> Shells {
        self.public
    }

    /// The shells as `seat` knows them, its secrets included. A seat not at
    /// the table is told no secret, so it knows the public shells.
    #[must_use]
    pub fn private_shells(&self, seat: Seat) -> Shells {
        self.private.get(seat).unwrap_or(self.public)
    }

    /// `seat`'s health as the log last set it, `None` before any event set it.
    #[must_use]
    pub fn known_health(&self, seat: Seat) -> Option<u32> {
        self.health.get(seat).flatten()
    }

    /// `seat`'s jammer state as the log last set it, `None` before any event set it.
    #[must_use]
    pub fn known_jam(&self, seat: Seat) -> Option<Jam> {
        self.jam.get(seat).flatten()
    }

    /// The round's load index, as player/belief.bend `world.event` replays it.
    #[must_use]
    pub const fn load_index(&self) -> u32 {
        self.load_index
    }

    /// What `me` sees at `state`: the board, what this log tells it, and its
    /// menu when it is `me`'s turn to choose. `state` must be the state the
    /// observed notes led to; only its board and `me`'s menu are read, so the
    /// gun's order, the decks and other seats' secrets never reach the view.
    #[must_use]
    pub fn view(&self, config: &Config, state: &State, me: Seat) -> View {
        let board = board(config, state);
        let menu = if let Phase::Idle { seat } = state.phase
            && seat == me
            && let Request::Choose(menu) = request(config, state)
        {
            Some(menu)
        } else {
            None
        };
        // player/belief.bend `seat.of` then `players.event`: the log's value,
        // else what the board shows (a jammed counter shows no health).
        let known_health = Ring::from_fn(board.views.table(), |seat| {
            let shown = board.views.get(seat).and_then(|view| match view.counter {
                Counter::Unjammed { health } => Some(health),
                Counter::Jammed => None,
            });
            self.known_health(seat).or(shown)
        });
        let known_jam = Ring::from_fn(board.views.table(), |seat| {
            let shown = match board.views.get(seat).map(|view| view.counter) {
                Some(Counter::Jammed) => Jam::Jammed,
                Some(Counter::Unjammed { .. }) | None => Jam::Free,
            };
            self.known_jam(seat).unwrap_or(shown)
        });
        View {
            me,
            board,
            public_shells: self.public,
            private_shells: self.private_shells(me),
            known_health,
            known_jam,
            load_index: self.load_index,
            menu,
        }
    }
}

/// What one seat may know at one point, from its board and its log: no
/// field holds the gun's order, the decks or another seat's secrets. It
/// holds its menu inline, so building one never allocates.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct View {
    pub me: Seat,
    pub board: Board,
    /// The shells as the public events tell them.
    pub public_shells: Shells,
    /// The shells as `me` knows them, its secrets included.
    pub private_shells: Shells,
    /// Each seat's health, as [`idle_state`] reads it: the log's last value,
    /// else the board's; `None` only for a jammed seat no event has told.
    pub known_health: Ring<Option<u32>>,
    /// Each seat's jammer state, as [`idle_state`] reads it: the log's last
    /// value, else what the board's counter shows.
    pub known_jam: Ring<Jam>,
    /// The round's load index, as [`idle_state`] replays it.
    pub load_index: u32,
    /// `me`'s legal moves, when the point asks `me` to choose; `None` at a
    /// draw, at another seat's turn and at a finished or stuck point.
    pub menu: Option<Menu>,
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
    use super::{Heard, Observer, ShellMarginals, Shells, hear, idle_state};
    use crate::domain::{Config, Damage, GameEvent, Gun, Load, Note, RoundRules, Seat, Secret, Shell, Table};
    use crate::state::Phase;
    use crate::{Request, Stepper, request, start};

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

    fn marginals(total_orders: u32, live_at: &[u32]) -> ShellMarginals {
        let mut cells = [0; ShellMarginals::OFFSETS];
        cells.iter_mut().zip(live_at).for_each(|(cell, live)| *cell = *live);
        ShellMarginals {
            total_orders,
            remaining: u32::try_from(live_at.len()).expect("a short gun"),
            live_at: cells,
            live_remaining_sum: live_at.iter().sum(),
        }
    }

    /// The counts of `a_clue_follows_its_shell`'s orders: the public log
    /// allows blank-blank and live-live, the private one live-live only.
    #[test]
    fn marginals_count_the_orders() {
        let load = Heard::Witnessed(GameEvent::Loaded {
            load: Load { live: 2, blank: 1 },
        });
        let clue = Heard::Learned(Secret::Clue {
            position: 2,
            shell: Shell::Blank,
        });
        let log = [load, clue, fired(Shell::Live), INVERTED];
        assert_eq!(Shells::public(&log).marginals(), Some(marginals(2, &[1, 1])));
        let private = Shells::private(&log);
        assert_eq!(private.marginals(), Some(marginals(1, &[1, 1])));
        assert_eq!((private.gone(), private.remaining(), private.exited_counts()), (1, 2, (1, 0)));
        assert_eq!(
            (private.known_at(0), private.known_at(1)),
            (Some(Shell::Live), None),
            "the clue's blank fires live once inverted"
        );
        assert!(private.inverted_at(0) && !private.inverted_at(1), "only the chamber was inverted");
    }

    #[test]
    fn marginals_of_a_log_that_allows_no_order() {
        let two_live = [LOADED, fired(Shell::Live), fired(Shell::Live)];
        assert_eq!(
            Shells::public(&two_live).marginals(),
            Some(marginals(0, &[])),
            "a second live shell of one"
        );
        let glimpse = Heard::Learned(Secret::Glimpse { shell: Shell::Blank });
        assert_eq!(
            Shells::private(&[LOADED, glimpse, fired(Shell::Live)]).marginals(),
            None,
            "contradiction"
        );
        assert_eq!(Shells::EMPTY.marginals(), None, "no gun before a load");
    }

    fn rounds(table: Table) -> Config {
        Config::new(table, &[RoundRules::default_round(); 3]).expect("the default plan")
    }

    /// An observer fed every answer's notes reads each seat's whole log as
    /// the batch functions do, at every Idle point of whole games.
    #[test]
    fn an_observer_follows_whole_games() {
        let tables = [
            Table::TwoSeats,
            #[cfg(feature = "seats-2-4")]
            Table::ThreeSeats,
            #[cfg(feature = "seats-2-4")]
            Table::FourSeats,
        ];
        for (table, seed) in tables.into_iter().flat_map(|table| (1u64..=3).map(move |seed| (table, seed))) {
            let config = rounds(table);
            let started = start(&config);
            let mut state = started.state;
            let mut log = started.notes.as_slice().to_vec();
            let mut observer = Observer::new(table);
            observer.observe(&log);
            let mut stepper = Stepper::default();
            let mut n = seed;
            let mut idles = 0u32;
            while !matches!(state.phase, Phase::Ended) {
                n = n.wrapping_mul(6_364_136_223_846_793_005).wrapping_add(1_442_695_040_888_963_407);
                let pick = u32::try_from(n >> 40_u32).expect("24 bits");
                if let Phase::Idle { seat: actor } = state.phase {
                    idles = idles.saturating_add(1);
                    for seat in table.seats().iter() {
                        let heard: Vec<Heard> = hear(&log, seat).collect();
                        assert_eq!(observer.public_shells(), Shells::public(&heard), "public shells");
                        assert_eq!(observer.private_shells(seat), Shells::private(&heard), "private shells");
                        let view = observer.view(&config, &state, seat);
                        let idle = idle_state(&config, &view.board, &heard).expect("an Idle board");
                        assert_eq!(view.load_index, idle.world.load_index, "load index");
                        for (at, record) in idle.players.entries() {
                            assert_eq!(view.known_health.get(at), Some(Some(record.health)), "{at:?}'s health");
                            assert_eq!(view.known_jam.get(at), Some(record.jam), "{at:?}'s jammer");
                        }
                        let menu = match request(&config, &state) {
                            Request::Choose(menu) if seat == actor => Some(menu),
                            Request::Choose(_) | Request::Draw { .. } | Request::Finished | Request::Stuck => None,
                        };
                        assert_eq!(view.menu, menu, "the menu is the actor's only");
                    }
                }
                let size = match request(&config, &state) {
                    Request::Draw { range, .. } => range.extra.saturating_add(2),
                    Request::Choose(menu) => u32::try_from(menu.len()).expect("a short menu"),
                    Request::Finished | Request::Stuck => 0,
                };
                assert!(
                    stepper.answer(&config, &mut state, pick.checked_rem(size).unwrap_or(0)),
                    "the game stopped before its end"
                );
                observer.observe(stepper.notes());
                log.extend_from_slice(stepper.notes());
            }
            assert!(idles > 10, "a whole game has many turns");
        }
    }
}
