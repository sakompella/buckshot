//! The searcher's belief from its position (`player/belief.bend`): every
//! shell order and remaining deck consistent with the log, as weighted
//! worlds. What the board and the log tell comes from the rules crate's
//! [`view`]; this module weighs it.

use buckshot_rules::view::{self, Shells};
use buckshot_rules::{Config, Deck, Gun, State, World as Records};

use crate::num::Real;
use crate::position::{MAX_SHELLS, Position};
use crate::types::{Belief, Refusal, World};

/// A remaining deck and its weight.
#[derive(Clone, Copy, Debug, PartialEq)]
struct DeckMass {
    deck: Deck,
    weight: Real,
}

fn deck_insert(decks: &mut Vec<DeckMass>, deck: Deck, weight: Real) {
    match decks.iter_mut().find(|mass| mass.deck == deck) {
        Some(found) => found.weight = found.weight.add(weight),
        None => decks.push(DeckMass { deck, weight }),
    }
}

fn deck_normalize(decks: Vec<DeckMass>) -> Vec<DeckMass> {
    let total = Real::sum_right(decks.iter().map(|deck| deck.weight));
    decks
        .into_iter()
        .map(|mass| DeckMass {
            weight: mass.weight.div(total),
            ..mass
        })
        .collect()
}

/// `deck.log`: each load the log saw dealt splits every deck's weight evenly
/// over the deck's batches, and keeps the batches that show the load.
fn deck_log(config: &Config, log: &[view::Heard]) -> Vec<DeckMass> {
    let mut decks = vec![DeckMass {
        deck: Deck::full(config.table()),
        weight: Real::ONE,
    }];
    for dealt in view::dealt_loads(config, log) {
        let mut found = Vec::new();
        for mass in &decks {
            let (from, left) = dealt.draws(mass.deck);
            let weight = mass.weight.div(Real::from_u32(from.len()));
            for deck in left {
                deck_insert(&mut found, deck, weight);
            }
        }
        decks = deck_normalize(found);
    }
    decks
}

/// `worlds.decks`: one world per deck and shell order, at the deck's weight.
fn worlds(config: &Config, decks: &[DeckMass], orders: &[Gun], state: State) -> Vec<World> {
    let table = config.table();
    let mut all = Vec::with_capacity(decks.len().saturating_mul(orders.len()));
    for deck in decks {
        let records = Records {
            decks: state.world.decks.set(table, deck.deck),
            ..state.world
        };
        for gun in orders {
            all.push(World {
                state: State {
                    world: Records { gun: *gun, ..records },
                    ..state
                },
                weight: deck.weight,
                won: None,
            });
        }
    }
    all
}

fn normalize(worlds: Vec<World>) -> Vec<World> {
    let total = Real::sum_right(worlds.iter().map(|world| world.weight));
    worlds
        .into_iter()
        .map(|world| World {
            weight: world.weight.div(total),
            ..world
        })
        .collect()
}

/// `build`: the belief at an Idle board with at most ten shells shown, or why there is none.
///
/// # Errors
///
/// The reason Bend's `Rejected` gives.
pub fn build(position: &Position) -> Result<Belief, Refusal> {
    let Position { config, board, log, me } = position;
    let shown = board.gun.shown;
    let state = view::idle_state(config, board, log)
        .filter(|_| shown.live.saturating_add(shown.blank) <= MAX_SHELLS)
        .ok_or(Refusal::Board)?;
    let decks = deck_log(config, log);
    let public = worlds(config, &decks, &Shells::public(log).orders(), state);
    let private = worlds(config, &decks, &Shells::private(log).orders(), state);
    if public.is_empty() {
        return Err(Refusal::NoPublicBelief);
    }
    if private.is_empty() {
        return Err(Refusal::NoPrivateBelief);
    }
    Ok(Belief {
        public: normalize(public),
        private: normalize(private),
        me: *me,
    })
}

#[cfg(test)]
mod tests {
    use buckshot_rules::view::board;

    use super::build;
    use crate::position::parse;

    /// Every world of a golden decision's belief shows the board it was built
    /// from: the state behind it restores what the board shows, and each
    /// order holds the shells the board says are left.
    #[test]
    fn every_world_shows_its_board() {
        let decisions = include_str!("../tests/golden/decisions.jsonl");
        for line in decisions.lines() {
            let row: serde_json::Value = serde_json::from_str(line).expect("a JSON row");
            let input = row["input"].as_str().expect("an input line");
            let position = parse(input).expect("a golden position parses");
            let belief = build(&position).expect("a golden position has a belief");
            for world in belief.public.iter().chain(&belief.private) {
                assert_eq!(board(&position.config, &world.state), position.board, "{}", row["id"]);
            }
        }
    }
}
