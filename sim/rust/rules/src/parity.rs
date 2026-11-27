//! The fast paths the rules take in place of Bend's walks, and the one
//! switch between them.
//!
//! Each pair computes one Bend def. The walk, in `items.rs` or `machine.rs`,
//! follows Bend branch by branch; the fast path here gets the same value from
//! packed bits or counts. Untraced builds take the fast path. The `trace`
//! build takes the walk, so it records Bend's branches, and asserts that the
//! fast path gives the same value.

use core::fmt::Debug;

use crate::domain::{Config, Item, Items, Seat, Slot, Slots};
use crate::items;
use crate::machine::{self, Distribution};
use crate::rules;
use crate::state::{Grabs, Players, State};

/// Bend is strict: it evaluates both sides of `&&` and `||`. The trace build
/// does too, to record Bend's branches; the others skip the pool checks whose
/// result cannot change the answer.
pub(crate) const STRICT: bool = cfg!(feature = "trace");

/// The fast path; under `trace`, Bend's walk, checked against the fast path.
#[track_caller]
fn fast_or_walk<T: PartialEq + Debug>(fast: impl FnOnce() -> T, walk: impl FnOnce() -> T) -> T {
    if cfg!(feature = "trace") {
        let walked = walk();
        assert_eq!(fast(), walked, "the fast path differs from Bend's walk");
        walked
    } else {
        fast()
    }
}

/// `occupied`.
pub(crate) fn occupied(slots: Slots) -> u32 {
    fast_or_walk(|| slots.occupied(), || items::occupied_walk(slots))
}

/// `slots.copies`.
pub(crate) fn slots_copies(slots: Slots, item: Item) -> u32 {
    fast_or_walk(|| slots.copies(item), || items::slots_copies_walk(slots, item))
}

/// `pool`: the items `seat` may still be granted, in item order. Held items
/// count against both caps.
pub(crate) fn pool(config: &Config, state: &State, seat: Seat) -> Items {
    fast_or_walk(|| pool_counted(config, state, seat), || items::pool_walk(config, state, seat))
}

/// `grab.act` with `grab.act.own` and `grab.taker`.
pub(crate) fn grab_act(config: &Config, state: &State, after: Seat) -> Distribution {
    fast_or_walk(
        || grab_act_direct(config, state, after),
        || machine::grab_act_walk(config, state, after),
    )
}

/// Each item's copies `seat` owns (`owned`), by rank.
fn owned_counts(players: &Players, grabs: &Grabs, seat: Seat) -> [u32; Item::ORDER.len()] {
    let mut counts = [0u32; Item::ORDER.len()];
    let held = items::seat_slots(players, seat).items().chain(items::seat_holding(grabs, seat));
    for item in held {
        if let Some(count) = usize::try_from(item.rank()).ok().and_then(|rank| counts.get_mut(rank)) {
            *count = count.saturating_add(1);
        }
    }
    counts
}

/// [`pool`] from every item's counts at once, where Bend counts one item at a time.
fn pool_counted(config: &Config, state: &State, seat: Seat) -> Items {
    let table = config.table();
    let rules = rules::world_rules_ref(config, &state.world);
    let mut owns = [0u32; Item::ORDER.len()];
    let mut totals = [0u32; Item::ORDER.len()];
    for at in table.seats().iter() {
        let counts = owned_counts(&state.players, &state.grabs, at);
        if at == seat {
            owns = counts;
        }
        for (sum, count) in totals.iter_mut().zip(counts) {
            *sum = sum.saturating_add(count);
        }
    }
    let mut pool = Items::EMPTY;
    for ((item, own), total) in Item::ORDER.into_iter().zip(owns).zip(totals) {
        let rule = rules.item(item);
        if rule.enabled && item.dealt_at(table) && own < rule.per_player && total < rule.on_table {
            pool = pool.with(item);
        }
    }
    pool
}

/// [`grab_act`] without building every seat's options: a seat's first option
/// is a put exactly when it grabs, holds an item and has an empty slot, and
/// its options are a lone take exactly when it grabs, holds nothing and its
/// intake is open while distributing.
fn grab_act_direct(config: &Config, state: &State, after: Seat) -> Distribution {
    let grabs = &state.grabs;
    let grabbing = |seat| grabs.grabbing.get(seat).unwrap_or(false);
    let holding = |seat| grabs.holding.get(seat).flatten();
    if grabbing(after) && holding(after).is_some() {
        let slots = items::seat_slots(&state.players, after);
        if let Some(slot) = Slot::ORDER.into_iter().find(|slot| slots.get(*slot).is_none()) {
            return Distribution::Placing { seat: after, slot };
        }
    }
    let takes = |seat| grabbing(seat) && holding(seat).is_none() && grabs.intake.get(seat).unwrap_or(false) && grabs.distributing;
    machine::seats_after(config.table().seats().as_slice(), after)
        .iter()
        .find(|seat| takes(*seat))
        .map_or(Distribution::NoTaker, |seat| Distribution::Taking { seat })
}

/// The fast paths equal the Bend walks on arbitrary states, not only on the
/// tapes' states the trace build checks.
#[cfg(test)]
mod tests {
    use hegel::TestCase;

    use super::{grab_act_direct, pool_counted};
    use crate::testing::{arbitrary_state, slots, supported_config};
    use crate::{Item, items, machine};

    #[hegel::test(test_cases = 512)]
    fn fast_paths_equal_bend_walks(tc: TestCase) {
        let config = supported_config(&tc);
        let state = arbitrary_state(&tc, config.table());
        for seat in config.table().seats().iter() {
            assert_eq!(
                pool_counted(&config, &state, seat),
                items::pool_walk(&config, &state, seat),
                "pool of {seat:?}"
            );
            assert_eq!(
                grab_act_direct(&config, &state, seat),
                machine::grab_act_walk(&config, &state, seat),
                "grab act after {seat:?}"
            );
        }
        let inventory = slots(&tc);
        assert_eq!(inventory.occupied(), items::occupied_walk(inventory), "occupied in {inventory:?}");
        for item in Item::ORDER {
            assert_eq!(
                inventory.copies(item),
                items::slots_copies_walk(inventory, item),
                "copies of {item:?}"
            );
        }
    }
}
