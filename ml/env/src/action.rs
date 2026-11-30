//! The ego-centric action space: every move of every Idle menu, at any
//! table, as one of [`NUM_ACTIONS`] numbers.
//!
//! Seats are named by their offset from the acting seat in table order (0 is
//! the actor, 1 the next seat, and so on), so one policy plays every seat:
//!
//! | actions   | move                                                         |
//! |-----------|--------------------------------------------------------------|
//! | `0..4`    | `Shoot` the seat at offset `0..4` (0 shoots oneself)         |
//! | `4..11`   | `Use` one of [`DIRECT_ITEMS`]                                |
//! | `11..14`  | `Jam` the seat at offset `1..4`                              |
//! | `14..35`  | `Steal` from offset `o` in `1..4` the direct item `i`: `14 + (o - 1) * 7 + i` |
//! | `35..44`  | `StealJam` from offset `o` onto offset `t`, both in `1..4`: `35 + (o - 1) * 3 + (t - 1)` |
//!
//! The jammer and the adrenaline are never used on their own: they are part
//! of `Jam`, `Steal` and `StealJam`. Offsets past the table's seats are never legal.

use buckshot_rules::view::View;
use buckshot_rules::{Item, Move, Seat, Table};

pub const NUM_ACTIONS: usize = 44;

/// The items a seat uses or steals by themselves, in action order.
pub const DIRECT_ITEMS: [Item; 7] = [
    Item::Saw,
    Item::Glass,
    Item::Cigarettes,
    Item::Beer,
    Item::Phone,
    Item::Inverter,
    Item::Remote,
];

/// One name per action, `+k` for the seat `k` places after the actor.
pub const ACTION_NAMES: [&str; NUM_ACTIONS] = [
    "shoot:self",
    "shoot:+1",
    "shoot:+2",
    "shoot:+3",
    "use:saw",
    "use:glass",
    "use:cigarettes",
    "use:beer",
    "use:phone",
    "use:inverter",
    "use:remote",
    "jam:+1",
    "jam:+2",
    "jam:+3",
    "steal:+1:saw",
    "steal:+1:glass",
    "steal:+1:cigarettes",
    "steal:+1:beer",
    "steal:+1:phone",
    "steal:+1:inverter",
    "steal:+1:remote",
    "steal:+2:saw",
    "steal:+2:glass",
    "steal:+2:cigarettes",
    "steal:+2:beer",
    "steal:+2:phone",
    "steal:+2:inverter",
    "steal:+2:remote",
    "steal:+3:saw",
    "steal:+3:glass",
    "steal:+3:cigarettes",
    "steal:+3:beer",
    "steal:+3:phone",
    "steal:+3:inverter",
    "steal:+3:remote",
    "steal_jam:+1:+1",
    "steal_jam:+1:+2",
    "steal_jam:+1:+3",
    "steal_jam:+2:+1",
    "steal_jam:+2:+2",
    "steal_jam:+2:+3",
    "steal_jam:+3:+1",
    "steal_jam:+3:+2",
    "steal_jam:+3:+3",
];

const SHOOT: usize = 0;
const USE: usize = 4;
const JAM: usize = 11;
const STEAL: usize = 14;
const STEAL_JAM: usize = 35;
/// The most opponents a table has.
const OPPONENTS: usize = 3;

/// `seat`'s position in table order (ascending sockets), if it is seated.
#[must_use]
pub fn position(table: Table, seat: Seat) -> Option<usize> {
    table.seats().iter().position(|s| s == seat)
}

/// The seat at `position` in table order.
#[must_use]
pub fn seat_at(table: Table, position: usize) -> Option<Seat> {
    table.seats().iter().nth(position)
}

/// `other`'s offset from `me` in table order: 0 for `me`, 1 for the next seat.
#[must_use]
pub fn offset(table: Table, me: Seat, other: Seat) -> Option<usize> {
    let seats = table.seats().len();
    Some((position(table, other)? + seats - position(table, me)?) % seats)
}

/// The seat at `offset` from `me` in table order.
#[must_use]
pub fn seat_from(table: Table, me: Seat, offset: usize) -> Option<Seat> {
    let seats = table.seats().len();
    if offset >= seats {
        return None;
    }
    seat_at(table, (position(table, me)? + offset) % seats)
}

/// `item`'s index in [`DIRECT_ITEMS`].
pub(crate) fn direct(item: Item) -> Option<usize> {
    DIRECT_ITEMS.iter().position(|direct| *direct == item)
}

/// An opponent's offset from `me`, `1..4`, as `0..3`.
fn opponent(table: Table, me: Seat, other: Seat) -> Option<usize> {
    offset(table, me, other)?.checked_sub(1)
}

/// The action of `me`'s move, `None` for a move no menu offers (a seat off
/// the table, or a jam or steal on oneself).
#[must_use]
pub fn encode_move(table: Table, me: Seat, mv: Move) -> Option<usize> {
    match mv {
        Move::Shoot { target } => Some(SHOOT + offset(table, me, target)?),
        Move::Use { item } => Some(USE + direct(item)?),
        Move::Jam { target } => Some(JAM + opponent(table, me, target)?),
        Move::Steal { owner, item } => Some(STEAL + opponent(table, me, owner)? * DIRECT_ITEMS.len() + direct(item)?),
        Move::StealJam { owner, target } => Some(STEAL_JAM + opponent(table, me, owner)? * OPPONENTS + opponent(table, me, target)?),
    }
}

/// The move `action` names for `me`, `None` past [`NUM_ACTIONS`] or for a
/// seat the table does not have. The move may still be off `me`'s menu.
#[must_use]
pub fn decode_action(table: Table, me: Seat, action: usize) -> Option<Move> {
    let seat = |offset| seat_from(table, me, offset);
    match action {
        SHOOT..USE => Some(Move::Shoot {
            target: seat(action - SHOOT)?,
        }),
        USE..JAM => Some(Move::Use {
            item: DIRECT_ITEMS[action - USE],
        }),
        JAM..STEAL => Some(Move::Jam {
            target: seat(action - JAM + 1)?,
        }),
        STEAL..STEAL_JAM => {
            let at = action - STEAL;
            let (owner, item) = (at / DIRECT_ITEMS.len(), at % DIRECT_ITEMS.len());
            Some(Move::Steal {
                owner: seat(owner + 1)?,
                item: DIRECT_ITEMS[item],
            })
        }
        STEAL_JAM..NUM_ACTIONS => {
            let at = action - STEAL_JAM;
            Some(Move::StealJam {
                owner: seat(at / OPPONENTS + 1)?,
                target: seat(at % OPPONENTS + 1)?,
            })
        }
        _ => None,
    }
}

/// Writes 1 for each action on the view's menu and 0 for the rest, and
/// returns how many are legal (0 when the view has no menu).
///
/// # Panics
///
/// If `mask` is not [`NUM_ACTIONS`] long.
pub fn write_legal_mask(view: &View, mask: &mut [u8]) -> usize {
    assert_eq!(mask.len(), NUM_ACTIONS, "an action mask has NUM_ACTIONS entries");
    mask.fill(0);
    let Some(menu) = &view.menu else {
        return 0;
    };
    let table = view.board.views.table();
    let mut legal = 0;
    for action in menu.moves().filter_map(|legal| encode_move(table, view.me, legal.to_move())) {
        legal += usize::from(mask[action] == 0);
        mask[action] = 1;
    }
    legal
}

#[cfg(test)]
mod tests {
    use buckshot_rules::{Seat, Table};

    use super::{ACTION_NAMES, NUM_ACTIONS, decode_action, encode_move};

    /// Every action that names a move at a table names it back, at every seat.
    #[test]
    fn decoding_inverts_encoding() {
        for table in [Table::TwoSeats, Table::ThreeSeats, Table::FourSeats] {
            for me in table.seats().iter() {
                let mut named = 0;
                for (action, name) in ACTION_NAMES.iter().enumerate() {
                    if let Some(mv) = decode_action(table, me, action) {
                        named += 1;
                        assert_eq!(encode_move(table, me, mv), Some(action), "{name} at {table:?}");
                    }
                }
                let opponents = table.seats().len() - 1;
                assert_eq!(
                    named,
                    opponents + 1 + 7 + opponents + opponents * 7 + opponents * opponents,
                    "{table:?}"
                );
            }
            assert_eq!(decode_action(table, Seat::Seat1, NUM_ACTIONS), None, "past the actions");
        }
    }

    /// Every move of every menu of random games maps to its own action and
    /// back, and the mask marks exactly the menu's moves.
    #[test]
    fn every_menu_move_has_its_own_action() {
        use buckshot_rules::view::Observer;
        use buckshot_rules::{Config, Phase, Request, RoundRules, Stepper, request, start};

        use super::write_legal_mask;
        use crate::rng::Rng;

        let mut moves = [0usize; NUM_ACTIONS];
        for (table, seed) in [Table::TwoSeats, Table::ThreeSeats, Table::FourSeats]
            .into_iter()
            .flat_map(|table| (0..20).map(move |seed| (table, seed)))
        {
            let config = Config::new(table, &[RoundRules::default_round(); 3]).unwrap();
            let mut rng = Rng::new(seed, 1);
            let started = start(&config);
            let mut state = started.state;
            let mut observer = Observer::new(table);
            observer.observe(started.notes.as_slice());
            let mut stepper = Stepper::default();
            while !matches!(state.phase, Phase::Ended) {
                let size = match request(&config, &state) {
                    Request::Draw { range, .. } => range.extra + 2,
                    Request::Choose(menu) => {
                        let me = menu.seat();
                        let mut actions: Vec<usize> = menu.moves().map(|legal| encode_move(table, me, legal.to_move()).unwrap()).collect();
                        for (action, legal) in actions.iter().zip(menu.moves()) {
                            assert_eq!(
                                decode_action(table, me, *action),
                                Some(legal.to_move()),
                                "{}",
                                ACTION_NAMES[*action]
                            );
                            moves[*action] += 1;
                        }
                        let mut mask = [0; NUM_ACTIONS];
                        assert_eq!(
                            write_legal_mask(&observer.view(&config, &state, me), &mut mask),
                            menu.len(),
                            "one bit per move"
                        );
                        assert!(actions.iter().all(|action| mask[*action] == 1), "the mask has every move");
                        actions.sort_unstable();
                        actions.dedup();
                        assert_eq!(actions.len(), menu.len(), "two moves share an action");
                        u32::try_from(menu.len()).unwrap()
                    }
                    Request::Finished | Request::Stuck => unreachable!("a default match ends"),
                };
                assert!(stepper.answer(&config, &mut state, rng.below(size)));
                observer.observe(stepper.notes());
            }
        }
        let unseen: Vec<&str> = ACTION_NAMES
            .iter()
            .zip(moves)
            .filter(|(_, n)| *n == 0)
            .map(|(name, _)| *name)
            .collect();
        assert!(
            unseen.len() < NUM_ACTIONS / 2,
            "most actions occur in random games; unseen: {unseen:?}"
        );
    }
}
