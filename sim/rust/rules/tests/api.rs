//! The public helpers the tape replay does not reach: menu lookups, the
//! shell list and item set builders, rings at unseated sockets and range
//! enumeration. The rules themselves are checked against Bend by `tapes.rs`;
//! these pin the helpers that consumers such as `buckshot-search` call.

use buckshot_rules::{
    AmountRule, Answer, Config, Deck, EnumMap, Event, Gun, HealthRule, Item, ItemRule, Items, Load, LoadRule, Move, Phase, Range, Request,
    Ring, RoundRules, RuleError, Seat, Seats, Shell, ShellRule, State, Stepper, Table, request, start, step, step_event,
};

/// Every table this build holds.
fn tables() -> Vec<Table> {
    vec![
        Table::TwoSeats,
        #[cfg(feature = "seats-2-4")]
        Table::ThreeSeats,
        #[cfg(feature = "seats-2-4")]
        Table::FourSeats,
    ]
}

fn config(table: Table) -> Result<Config, RuleError> {
    let round = RoundRules {
        health: HealthRule::Fixed(3),
        loads: [LoadRule {
            shells: ShellRule::Random,
            items: AmountRule::Fixed(4),
        }; 4],
        items: EnumMap::from_fn(|_| ItemRule {
            enabled: true,
            per_player: 8,
            on_table: 32,
        }),
    };
    Config::new(table, &[round, round])
}

/// Plays a few games with fixed answers, checks every menu's helpers against
/// its own move list, and steps a reused [`Stepper`] alongside.
#[test]
fn menu_helpers_agree_with_the_move_list() {
    let mut menus = 0_u32;
    for (table, seed) in tables().into_iter().flat_map(|table| (1_u32..=5).map(move |seed| (table, seed))) {
        let config = config(table).expect("a valid config");
        let mut state = start(&config).state;
        let mut n = seed;
        let mut reused = Stepper::default();
        for _ in 0..600_u32 {
            // A fixed walk, not a Hegel one, so `menus > 20` below holds on every run.
            n = n.wrapping_mul(1_103_515_245).wrapping_add(12_345);
            let pick = n >> 16_u32;
            let asked = request(&config, &state);
            let draw = if let Request::Draw { label, range } = asked {
                Some((label, range))
            } else {
                None
            };
            assert_eq!(Stepper::draw(&config, &state), draw, "Stepper::draw is the request's draw");
            let answer = match asked {
                Request::Choose(menu) => {
                    menus = menus.wrapping_add(1);
                    let moves: Vec<Move> = menu.moves().map(buckshot_rules::LegalMove::to_move).collect();
                    assert_eq!(menu.len(), moves.len(), "len counts the moves");
                    assert!(!menu.is_empty(), "a Choose menu has a move");
                    for wanted in &moves {
                        let first = moves.iter().position(|m| m == wanted);
                        assert_eq!(menu.find(*wanted), first, "find names the first entry making {wanted:?}");
                    }
                    let absent = Move::Jam { target: Seat::Seat0 };
                    if !moves.contains(&absent) {
                        assert_eq!(menu.find(absent), None, "find of a move not on the menu");
                    }
                    let by_event = step_event(&config, state, Event::Choose(pick)).unwrap_or_else(|e| panic!("a Choose event: {e}"));
                    let legal = menu.clamped(pick).unwrap_or_else(|| panic!("a non-empty menu clamps"));
                    assert_eq!(
                        by_event,
                        step(&config, state, Answer::Choice(legal)),
                        "step_event clamps as clamped does"
                    );
                    Answer::Choice(legal)
                }
                Request::Draw { range, .. } => Answer::Draw(range.value(pick)),
                Request::Finished | Request::Stuck => break,
            };
            let stepped = step(&config, state, answer);
            let mut answered = state;
            assert!(reused.answer(&config, &mut answered, pick), "the stepper answers {pick}");
            assert_eq!(
                (answered, reused.notes()),
                (stepped.state, stepped.notes.as_slice()),
                "the stepper clamps as the request does and replaces its notes"
            );
            state = stepped.state;
        }
        assert!(!reused.overflowed(), "no notes outgrew their buffer");
    }
    assert!(menus > 20, "the games reached menus ({menus})");
}

#[test]
fn guns_keep_their_shells_in_order() {
    let shells: Vec<Shell> = (0..64_u32)
        .map(|i| if i.is_multiple_of(3) { Shell::Live } else { Shell::Blank })
        .collect();
    for len in [0_usize, 1, 5, 63, 64] {
        let part = &shells[..len];
        let gun = Gun::from_shells(part.iter().copied()).expect("at most the capacity");
        assert_eq!(usize::try_from(gun.len()).ok(), Some(len), "from_shells keeps every shell");
        assert_eq!(gun.is_empty(), len == 0, "is_empty");
        for (i, shell) in part.iter().enumerate() {
            assert_eq!(gun.nth(u32::try_from(i).expect("small")), Some(*shell), "shell {i} of {len}");
        }
        assert_eq!(gun.nth(u32::try_from(len).expect("small")), None, "nothing past the end");
    }
    let most = Gun::from_shells(shells.iter().copied().skip(1)).expect("under the capacity");
    let pushed = most.push_front(Shell::Live);
    assert_eq!(pushed.len(), 64, "push_front adds a shell");
    assert_eq!(pushed.nth(0), Some(Shell::Live), "push_front puts the shell first");
    assert_eq!(pushed.nth(1), most.nth(0), "and moves the rest back");
}

#[test]
fn a_gun_past_its_capacity_is_refused_not_cut() {
    assert_eq!(Gun::from_shells([Shell::Blank; 65]), None);
}

#[test]
#[should_panic = "a seat list outgrew one table's seats"]
fn a_fifth_seat_panics_rather_than_drop() {
    let mut seats = Seats::EMPTY;
    for seat in [Seat::Seat0, Seat::Seat1, Seat::Seat2, Seat::Seat3, Seat::Seat0] {
        seats.push(seat);
    }
}

#[test]
#[should_panic = "a load outgrew the gun"]
fn a_load_past_the_gun_panics_rather_than_cut() {
    std::hint::black_box(Gun::of_load(Load { live: 33, blank: 32 }));
}

#[test]
fn a_loaded_gun_holds_the_live_shells_first() {
    let gun = Gun::of_load(Load { live: 2, blank: 3 });
    let shells: Vec<Option<Shell>> = (0..6).map(|i| gun.nth(i)).collect();
    let want = [
        Some(Shell::Live),
        Some(Shell::Live),
        Some(Shell::Blank),
        Some(Shell::Blank),
        Some(Shell::Blank),
        None,
    ];
    assert_eq!(shells, want, "live shells, then blanks");
}

#[test]
fn item_sets_know_when_they_are_empty() {
    assert!(Items::EMPTY.is_empty(), "the empty set");
    for item in Item::ORDER {
        assert!(!Items::EMPTY.with(item).is_empty(), "a set holding {item:?}");
    }
}

#[test]
fn rings_ignore_sockets_off_the_table() {
    let ring = Ring::fill(Table::TwoSeats, 1_u8);
    for seat in [Seat::Seat0, Seat::Seat2] {
        assert_eq!(ring.get(seat), None, "{seat:?} is not at a two-seat table");
        assert_eq!(ring.set(seat, 2), ring, "setting {seat:?} leaves the ring unchanged");
        assert!(!Table::TwoSeats.has(seat), "has {seat:?}");
    }
    #[cfg(feature = "seats-2-4")]
    assert!(!Table::ThreeSeats.has(Seat::Seat3), "has Seat3 at three seats");
    assert_eq!(
        ring.set(Seat::Seat1, 2).get(Seat::Seat1),
        Some(2),
        "a seated socket takes the value"
    );
    let same = Ring::fill(Table::TwoSeats, 0_u8).set(Seat::Seat1, 1).set(Seat::Seat3, 1);
    assert_eq!(same, ring, "rings equal on their seats are equal");
    let state = std::collections::hash_map::RandomState::new();
    assert_eq!(
        std::hash::BuildHasher::hash_one(&state, same),
        std::hash::BuildHasher::hash_one(&state, ring),
        "and hash alike"
    );
}

#[test]
fn a_table_is_found_by_its_seat_count() {
    for table in tables() {
        let seats = u64::try_from(table.seats().len()).expect("a few seats");
        assert_eq!(Table::of_seats(seats), Some(table), "{table:?}");
    }
    let built = u64::try_from(tables().len()).expect("a few tables");
    for seats in [0, 1, built.saturating_add(2), 5] {
        assert_eq!(Table::of_seats(seats), None, "{seats} seats");
    }
}

#[test]
fn a_range_lists_every_value() {
    let values: Vec<u32> = Range { lo: 3, extra: 2 }.values().map(buckshot_rules::DrawValue::get).collect();
    assert_eq!(values, [3, 4, 5, 6], "lo through lo + extra + 1");
}

/// Bend's `answer.idle` leaves the state alone when the seat to move is not
/// at the table, which only a forged state can hold.
#[test]
fn an_unseated_seat_to_move_is_stuck() {
    let config = config(Table::TwoSeats).expect("a valid config");
    let mut state = start(&config).state;
    let mut n = 7_u32;
    while !matches!(state.phase, Phase::Idle { .. }) {
        n = n.wrapping_mul(1_103_515_245).wrapping_add(12_345);
        let answer = match request(&config, &state) {
            Request::Draw { range, .. } => Answer::Draw(range.value(n >> 16_u32)),
            other @ (Request::Choose(_) | Request::Finished | Request::Stuck) => panic!("a draw before the first move, got {other:?}"),
        };
        state = step(&config, state, answer).state;
    }
    let forged = State {
        phase: Phase::Idle { seat: Seat::Seat0 },
        ..state
    };
    assert_eq!(request(&config, &forged), Request::Stuck, "no menu for an unseated seat");
    for event in [Event::Choose(0), Event::Draw(0)] {
        let stepped = step_event(&config, forged, event).expect("an answer at a stuck point");
        assert_eq!(stepped.state, forged, "{event:?} leaves the state alone");
        assert!(stepped.notes.as_slice().is_empty(), "{event:?} makes no notes");
    }
}

#[test]
fn deck_ids_form_a_set_inside_the_table_deck() {
    for table in tables() {
        let deck = Deck::of_ids(table, [2, 0, 2]).expect("ids inside the deck");
        let ids: Vec<u32> = deck.iter().map(|batch| batch.id).collect();
        assert_eq!(ids, [0, 2], "{table:?}: repeats collapse");
        assert_eq!(deck.len(), 2, "{table:?}: len");
        let kept = Deck::of_ids(table, [0]).expect("an id inside the deck");
        assert_eq!(deck.filtered(|id| id <= 1), kept, "{table:?}: filtered keeps what is in both");
        assert_eq!(Deck::of_ids(table, [0, 15]), None, "{table:?}: an id past the deck");
        assert_eq!(Deck::of_ids(table, [40]), None, "{table:?}: an id past any deck");
    }
}
