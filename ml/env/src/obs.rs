//! The observation vectors: what the acting seat may know ([`encode_obs`],
//! from a [`View`] only), and the hidden state for a critic
//! ([`encode_priv_obs`]).
//!
//! Every value is in `0..=1`. Seats come in offset order from the actor
//! (block 0 is the actor, then the seats after it in table order), padded
//! to four blocks of zeros (with `seated = 0`) at smaller tables, so every
//! table has the same shape.
//!
//! [`encode_obs`] layout ([`OBS_DIM`] = 171):
//!
//! | at      | size | what                                                                 |
//! |---------|------|----------------------------------------------------------------------|
//! | 0       | 3    | table one-hot: 2, 3, 4 seats                                         |
//! | 3       | 3    | round index one-hot                                                  |
//! | 6       | 1    | rounds in the match / 3                                              |
//! | 7       | 1    | the round's starting health / 6                                      |
//! | 8       | 1    | shells left in the gun / 8                                           |
//! | 9       | 2    | the load shown: live / 8, blank / 8                                  |
//! | 11      | 1    | sawed barrel                                                         |
//! | 12      | 1    | direction is clockwise (table order)                                 |
//! | 13      | 4    | load index one-hot (0..4, cycling mod 4 as the rules report it)      |
//! | 17      | 37   | shells as the public events tell them (see below)                    |
//! | 54      | 37   | shells as the actor knows them, its own secrets included             |
//! | 91      | 80   | four seat blocks of 20 (see below)                                   |
//!
//! A shells block, for the shells left at offsets `k = 0..8` (0 is the chamber):
//! known live at `k` (8), known blank at `k` (8), inverted at `k` (8), the
//! chance that `k` fires live over the orders the log allows (8), the
//! expected live and blank shells left / 8 (2), the gone shells as dealt,
//! live and blank / 8 (2), and whether any order is possible (1).
//!
//! A seat block: seated, alive, health known, health / 6, jammer one-hot
//! (free, jammed, jammed and skipped), cash / 225000 (every prize of a
//! match), item counts in `Item::ORDER` / 8 (9), briefcase one-hot (not
//! grabbing, grabbing, holding).
//!
//! [`encode_priv_obs`] layout ([`PRIV_OBS_DIM`] = 46): the gun's shells at
//! `k = 0..8` as present and live (16), its live shells and length / 8 (2),
//! each seat's true health / 6 and jammer one-hot in offset order (16), the
//! table's deck as one flag per batch still in it (10) and its length / 10,
//! and the distribution's item amount / 8.

use buckshot_rules::view::{Briefcase, Counter, ShellMarginals, Shells, View};
use buckshot_rules::{Item, Jam, Seat, State, Table};

use crate::action::seat_from;

pub const OBS_DIM: usize = HEADER + 2 * SHELLS + SEATS * SEAT;
pub const PRIV_OBS_DIM: usize = 2 * OFFSETS + 2 + SEATS * 4 + DECK + 1 + 1;

const HEADER: usize = 17;
const SHELLS: usize = 4 * OFFSETS + 5;
const SEAT: usize = 20;
const SEATS: usize = 4;
const OFFSETS: usize = ShellMarginals::OFFSETS;
/// The most batches a table's deck holds.
const DECK: usize = 10;

const SHELL_SCALE: f32 = 8.0;
const HEALTH_SCALE: f32 = 6.0;
/// Every prize of a three-round match.
const CASH_SCALE: f32 = 225_000.0;
const ITEM_SCALE: f32 = 8.0;

/// Fills a buffer front to back.
pub(crate) struct Writer<'a> {
    out: &'a mut [f32],
    at: usize,
}

impl<'a> Writer<'a> {
    pub(crate) fn new(out: &'a mut [f32]) -> Self {
        Self { out, at: 0 }
    }

    pub(crate) fn put(&mut self, value: f32) {
        self.out[self.at] = value;
        self.at += 1;
    }

    pub(crate) fn flag(&mut self, on: bool) {
        self.put(if on { 1.0 } else { 0.0 });
    }

    #[expect(clippy::cast_precision_loss, reason = "small counts")]
    pub(crate) fn scaled(&mut self, value: u32, scale: f32) {
        self.put(value as f32 / scale);
    }

    /// `size` flags, the `index`-th set (none for `None` or past the end).
    pub(crate) fn one_hot(&mut self, index: Option<usize>, size: usize) {
        for i in 0..size {
            self.flag(index == Some(i));
        }
    }

    fn zeros(&mut self, size: usize) {
        for _ in 0..size {
            self.put(0.0);
        }
    }

    pub(crate) fn finish(self, size: usize) {
        assert_eq!(self.at, size, "an observation filled its buffer");
    }
}

fn table_index(table: Table) -> usize {
    table.seats().len() - 2
}

#[expect(clippy::cast_precision_loss, reason = "small counts")]
fn ratio(part: u32, whole: u32) -> f32 {
    if whole == 0 { 0.0 } else { part as f32 / whole as f32 }
}

fn shells_block(w: &mut Writer<'_>, shells: Shells) {
    for k in (0u32..).take(OFFSETS) {
        w.flag(shells.known_at(k) == Some(buckshot_rules::Shell::Live));
    }
    for k in (0u32..).take(OFFSETS) {
        w.flag(shells.known_at(k) == Some(buckshot_rules::Shell::Blank));
    }
    for k in (0u32..).take(OFFSETS) {
        w.flag(shells.inverted_at(k));
    }
    let marginals = shells.marginals().filter(|m| m.total_orders > 0);
    match marginals {
        Some(m) => {
            for live in m.live_at {
                w.put(ratio(live, m.total_orders));
            }
            #[expect(clippy::cast_precision_loss, reason = "small counts")]
            let left = m.remaining as f32;
            let live = ratio(m.live_remaining_sum, m.total_orders);
            w.put(live / SHELL_SCALE);
            w.put((left - live) / SHELL_SCALE);
        }
        None => w.zeros(OFFSETS + 2),
    }
    let (live_gone, blank_gone) = shells.exited_counts();
    w.scaled(live_gone, SHELL_SCALE);
    w.scaled(blank_gone, SHELL_SCALE);
    w.flag(marginals.is_some());
}

fn jam_index(jam: Jam) -> usize {
    match jam {
        Jam::Free => 0,
        Jam::Jammed => 1,
        Jam::JammedSkipped => 2,
    }
}

/// Writes what `view.me` may know into `out`. It reads the view only, so the
/// observation cannot depend on anything the seat cannot see.
///
/// # Panics
///
/// If `out` is not [`OBS_DIM`] long.
pub fn encode_obs(view: &View, out: &mut [f32]) {
    assert_eq!(out.len(), OBS_DIM, "an observation has OBS_DIM entries");
    let board = &view.board;
    let table = board.views.table();
    let mut w = Writer { out, at: 0 };
    w.one_hot(Some(table_index(table)), 3);
    w.one_hot(usize::try_from(board.round.index).ok(), 3);
    w.scaled(board.round.rounds, 3.0);
    w.scaled(board.round.health, HEALTH_SCALE);
    w.scaled(board.gun.remaining, SHELL_SCALE);
    w.scaled(board.gun.shown.live, SHELL_SCALE);
    w.scaled(board.gun.shown.blank, SHELL_SCALE);
    w.flag(board.gun.sawed);
    w.flag(board.direction == buckshot_rules::Direction::Clockwise);
    w.one_hot(usize::try_from(view.load_index).ok().map(|i| i.min(3)), 4);
    shells_block(&mut w, view.public_shells);
    shells_block(&mut w, view.private_shells);
    for at in 0..SEATS {
        let Some((seat, seen)) = seat_from(table, view.me, at).and_then(|seat| Some((seat, board.views.get(seat)?))) else {
            w.zeros(SEAT);
            continue;
        };
        let health = view.known_health.get(seat).flatten();
        w.flag(true);
        w.flag(health.is_none_or(|health| health > 0));
        w.flag(health.is_some());
        w.scaled(health.unwrap_or(0), HEALTH_SCALE);
        let jam = view.known_jam.get(seat).unwrap_or(match seen.counter {
            Counter::Jammed => Jam::Jammed,
            Counter::Unjammed { .. } => Jam::Free,
        });
        w.one_hot(Some(jam_index(jam)), 3);
        w.scaled(seen.cash, CASH_SCALE);
        for item in Item::ORDER {
            w.scaled(seen.slots.copies(item), ITEM_SCALE);
        }
        let briefcase = match seen.briefcase {
            Briefcase::NotGrabbing => 0,
            Briefcase::Grabbing => 1,
            Briefcase::Holding(_) => 2,
        };
        w.one_hot(Some(briefcase), 3);
    }
    w.finish(OBS_DIM);
}

/// Writes the hidden state at `state` into `out`, with seats in offset order
/// from `me`: for a critic only, never for a policy.
///
/// # Panics
///
/// If `out` is not [`PRIV_OBS_DIM`] long.
pub fn encode_priv_obs(state: &State, me: Seat, out: &mut [f32]) {
    assert_eq!(out.len(), PRIV_OBS_DIM, "a private observation has PRIV_OBS_DIM entries");
    let table = state.players.table();
    let world = &state.world;
    let mut w = Writer { out, at: 0 };
    for k in (0u32..).take(OFFSETS) {
        w.flag(world.gun.nth(k).is_some());
    }
    for k in (0u32..).take(OFFSETS) {
        w.flag(world.gun.nth(k) == Some(buckshot_rules::Shell::Live));
    }
    w.scaled(world.gun.live(), SHELL_SCALE);
    w.scaled(world.gun.len(), SHELL_SCALE);
    for at in 0..SEATS {
        match seat_from(table, me, at).and_then(|seat| state.players.get(seat)) {
            Some(record) => {
                w.scaled(record.health, HEALTH_SCALE);
                w.one_hot(Some(jam_index(record.jam)), 3);
            }
            None => w.zeros(4),
        }
    }
    let deck = world.decks.get(table);
    let mut held = [false; DECK];
    for batch in deck.iter() {
        if let Some(cell) = usize::try_from(batch.id).ok().and_then(|id| held.get_mut(id)) {
            *cell = true;
        }
    }
    for on in held {
        w.flag(on);
    }
    w.scaled(deck.len(), 10.0);
    w.scaled(world.item_amount, ITEM_SCALE);
    w.finish(PRIV_OBS_DIM);
}

#[cfg(test)]
mod tests {
    use buckshot_rules::view::Observer;
    use buckshot_rules::{Config, Decks, Gun, Note, Phase, Request, RoundRules, Secret, Shell, Stepper, Table, request, start};

    use super::{OBS_DIM, PRIV_OBS_DIM, encode_obs, encode_priv_obs};
    use crate::rng::Rng;

    /// Two states with the same board and log as the actor hears it, but
    /// another gun order, other decks and other seats' secrets, give the
    /// actor the same observation and a different private one.
    #[test]
    fn the_observation_hides_the_hidden_state() {
        let mut compared = 0;
        for table in [Table::TwoSeats, Table::ThreeSeats, Table::FourSeats] {
            let config = Config::new(table, &[RoundRules::default_round(); 3]).unwrap();
            let mut rng = Rng::new(table.seats().len() as u64, 0);
            let started = start(&config);
            let mut state = started.state;
            let mut log: Vec<Note> = started.notes.as_slice().to_vec();
            let mut stepper = Stepper::default();
            while !matches!(state.phase, Phase::Ended) {
                let size = match request(&config, &state) {
                    Request::Draw { range, .. } => range.extra + 2,
                    Request::Choose(menu) => u32::try_from(menu.len()).unwrap(),
                    Request::Finished | Request::Stuck => unreachable!("a default match ends"),
                };
                if let Phase::Idle { seat: me } = state.phase
                    && !state.world.gun.is_empty()
                {
                    let mut observer = Observer::new(table);
                    observer.observe(&log);
                    // Every other seat's secrets swapped for a glimpse of a live shell.
                    let rumours: Vec<Note> = log
                        .iter()
                        .map(|note| match *note {
                            Note::Told { seat, .. } if seat != me => Note::Told {
                                seat,
                                secret: Secret::Glimpse { shell: Shell::Live },
                            },
                            Note::Told { .. } | Note::Shown(_) => *note,
                        })
                        .collect();
                    let mut misled = Observer::new(table);
                    misled.observe(&rumours);
                    let mut twin = state;
                    twin.world.gun = Gun::from_shells(state.world.gun.iter().map(|shell| match shell {
                        Shell::Live => Shell::Blank,
                        Shell::Blank => Shell::Live,
                    }))
                    .unwrap();
                    twin.world.decks = Decks::full().set(table, state.world.decks.get(table).remove(0));
                    let mut seen = [[0.0; OBS_DIM]; 2];
                    encode_obs(&observer.view(&config, &state, me), &mut seen[0]);
                    encode_obs(&misled.view(&config, &twin, me), &mut seen[1]);
                    assert_eq!(
                        seen[0].map(f32::to_bits),
                        seen[1].map(f32::to_bits),
                        "the observation depends on the hidden state"
                    );
                    let mut hidden = [[0.0; PRIV_OBS_DIM]; 2];
                    encode_priv_obs(&state, me, &mut hidden[0]);
                    encode_priv_obs(&twin, me, &mut hidden[1]);
                    assert_ne!(
                        hidden[0].map(f32::to_bits),
                        hidden[1].map(f32::to_bits),
                        "the private observation shows the gun"
                    );
                    compared += 1;
                }
                assert!(stepper.answer(&config, &mut state, rng.below(size)));
                log.extend_from_slice(stepper.notes());
            }
        }
        assert!(compared > 30, "few decisions compared: {compared}");
    }
}
