//! One match for a person to play against bots, one move at a time.
//!
//! [`PlayMatch`] answers every draw (the deal, the shuffle, the first seat)
//! from its own generator and stops at each Idle point, whoever's turn it is:
//! the caller plays the human seat's moves and the bots' alike, through
//! [`PlayMatch::step_action`], and gets back the log lines the move led to.
//!
//! What the human may know is kept apart from the rest:
//!
//! - [`PlayMatch::events`] and [`PlayMatch::step_action`] hold the public
//!   events and the human seat's own secrets, never another seat's.
//! - [`PlayMatch::human_view`] is built by [`human_view_of`] from the human
//!   seat's [`View`] alone, which has no field for the gun's order, the decks
//!   or another seat's secrets.
//! - [`PlayMatch::spoiler_state`] is the hidden state (the gun's shells, true
//!   health and jammers), for a study mode the person opts into.
//! - [`PlayMatch::write_actor_inputs`] is the acting seat's observation, mask
//!   and critic input, and [`PlayMatch::write_actor_history`] its turn
//!   history (see [`crate::history`]), for a policy to choose its move.
//!
//! Seats are table positions, `0..seats`, named Player A to Player D in table
//! order; the human seat is "You".

use buckshot_rules::view::{Briefcase, Observer, Shells, Stage, View};
use buckshot_rules::{
    Config, Direction, GameEvent, Item, Jam, Menu, Move, Note, Phase, Request, RoundRules, Seat, Secret, Shell, State, Stepper, Table,
    request, start,
};
use serde::Serialize;

use crate::action::{ACTION_NAMES, NUM_ACTIONS, decode_action, encode_move, position, seat_at, write_legal_mask};
use crate::history::History;
use crate::obs::{encode_obs, encode_priv_obs};
use crate::rng::Rng;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PlayConfig {
    /// 2, 3 or 4.
    pub seats: u8,
    /// Rounds in the match, 1 to 3.
    pub rounds: u8,
    /// The human's table position, `0..seats`.
    pub human_seat: u8,
    pub seed: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, thiserror::Error)]
pub enum PlayError {
    #[error("invalid config: {0}")]
    Config(String),
    #[error("action {0} is outside 0..{NUM_ACTIONS}")]
    ActionOutOfRange(usize),
    #[error("action {action} ({name}) is not on the acting seat's menu")]
    IllegalAction { action: usize, name: &'static str },
    #[error("the match is over")]
    MatchOver,
    #[error("the match is stuck (an unreachable rules state)")]
    Stuck,
}

/// One line of the human's log: what happened, for a program, and in English.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct PlayEvent {
    #[serde(flatten)]
    pub what: EventKind,
    pub text: String,
    /// Bookkeeping a reader may skip: turns passing, the shotgun picked up,
    /// items drawn and placed during distribution.
    pub minor: bool,
}

/// A public event with seats as table positions and items and shells by
/// name, or a secret told to the human seat (`glimpse` to `empty_briefcase`).
#[derive(Clone, Debug, PartialEq, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum EventKind {
    RoundBegan {
        round: u32,
        health: u32,
        first: usize,
    },
    GrabbingBegan {
        seats: Vec<usize>,
    },
    Granted {
        seat: usize,
        item: &'static str,
    },
    Placed {
        seat: usize,
        item: &'static str,
    },
    GrabbingEnded {
        seat: usize,
    },
    DistributionDone,
    Loaded {
        live: u32,
        blank: u32,
    },
    TurnSkipped {
        seat: usize,
    },
    JamLifted {
        seat: usize,
    },
    TurnGiven {
        seat: usize,
    },
    PickedUp {
        seat: usize,
    },
    Fired {
        shooter: usize,
        target: usize,
        shell: &'static str,
        sawed: bool,
        damage: u32,
        health: u32,
    },
    Died {
        seat: usize,
    },
    Used {
        seat: usize,
        owner: usize,
        item: &'static str,
    },
    Healed {
        seat: usize,
        health: u32,
    },
    Ejected {
        seat: usize,
        shell: &'static str,
    },
    Inverted {
        seat: usize,
    },
    JamApplied {
        by: usize,
        target: usize,
    },
    DirectionFlipped {
        clockwise: bool,
    },
    /// `left_in_gun` is the gun's shells when the round ended, chamber first:
    /// shown to everyone once the round is over.
    RoundWon {
        seat: usize,
        prize: u32,
        left_in_gun: Vec<&'static str>,
    },
    MatchConcluded,
    Glimpse {
        shell: &'static str,
    },
    /// `position` counts from 1, the chambered shell.
    Clue {
        position: u32,
        shell: &'static str,
    },
    NoClue,
    EmptyBriefcase,
}

/// One legal action of the acting seat.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct MoveView {
    pub action: usize,
    pub category: &'static str,
    pub label: String,
}

/// The legal actions of one category: `shoot`, `use`, `jam`, `steal` or `steal_jam`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct MoveGroup {
    pub category: &'static str,
    pub moves: Vec<MoveView>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct PlayerView {
    pub position: usize,
    pub name: String,
    pub is_human: bool,
    /// `None` while the seat is jammed and no event has told its health.
    pub health: Option<u32>,
    pub alive: bool,
    /// `free`, `jammed` or `skipped` (jammed, and its turn already lost).
    pub jam: &'static str,
    pub cash: u32,
    /// Item names in slot order.
    pub items: Vec<&'static str>,
    /// `idle`, `grabbing` or `holding`.
    pub briefcase: &'static str,
    pub holding: Option<&'static str>,
}

/// One shell left in the gun as a log tells it.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct ShellView {
    /// `live` or `blank` when the log fixes it.
    pub known: Option<&'static str>,
    pub inverted: bool,
    /// The chance it fires live over the orders the log allows.
    pub p_live: Option<f64>,
}

/// What a log tells of the gun: one entry per shell left, chamber first.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct ShellsView {
    pub shells: Vec<ShellView>,
    /// The live shells left, expected over the orders the log allows.
    pub expected_live: Option<f64>,
    /// The shells that left the gun this load, as dealt.
    pub gone_live: u32,
    pub gone_blank: u32,
}

/// Everything the human seat may know, from its [`View`] alone.
#[derive(Clone, Debug, PartialEq, Serialize)]
#[expect(clippy::struct_excessive_bools, reason = "independent flags of a payload for a UI")]
pub struct HumanView {
    pub seats: usize,
    pub human: usize,
    /// The round index, from 0.
    pub round: u32,
    pub rounds: u32,
    /// The round's starting health.
    pub round_health: u32,
    /// `setup`, `distributing`, `loading`, `playing` or `match_over`.
    pub stage: &'static str,
    /// The table position whose turn it is.
    pub turn: Option<usize>,
    pub your_turn: bool,
    pub match_over: bool,
    pub clockwise: bool,
    pub sawed: bool,
    /// The last load shown.
    pub load_live: u32,
    pub load_blank: u32,
    pub load_index: u32,
    pub shells_left: u32,
    pub players: Vec<PlayerView>,
    /// The shells as the public events tell them.
    pub public_shells: ShellsView,
    /// The shells as the human knows them, its own glass and phone included.
    pub your_shells: ShellsView,
    /// The human's legal actions, empty unless it is its turn.
    pub moves: Vec<MoveGroup>,
}

/// The hidden state, for a study mode: never part of [`HumanView`].
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct SpoilerState {
    /// The gun's shells, chamber first.
    pub gun: Vec<&'static str>,
    /// Each seat's true health and jammer, by table position.
    pub health: Vec<u32>,
    pub jam: Vec<&'static str>,
}

#[must_use]
pub fn item_name(item: Item) -> &'static str {
    match item {
        Item::Saw => "saw",
        Item::Glass => "glass",
        Item::Jammer => "jammer",
        Item::Cigarettes => "cigarettes",
        Item::Beer => "beer",
        Item::Phone => "phone",
        Item::Inverter => "inverter",
        Item::Adrenaline => "adrenaline",
        Item::Remote => "remote",
    }
}

/// An item as the game calls it.
fn item_words(item: Item) -> &'static str {
    match item {
        Item::Saw => "handsaw",
        Item::Glass => "magnifying glass",
        Item::Jammer => "jammer",
        Item::Cigarettes => "cigarettes",
        Item::Beer => "beer",
        Item::Phone => "burner phone",
        Item::Inverter => "inverter",
        Item::Adrenaline => "adrenaline",
        Item::Remote => "remote",
    }
}

fn shell_name(shell: Shell) -> &'static str {
    match shell {
        Shell::Live => "live",
        Shell::Blank => "blank",
    }
}

fn jam_name(jam: Jam) -> &'static str {
    match jam {
        Jam::Free => "free",
        Jam::Jammed => "jammed",
        Jam::JammedSkipped => "skipped",
    }
}

fn ordinal(n: u32) -> String {
    let suffix = match (n % 10, n % 100) {
        (_, 11..=13) | (0 | 4..=9, _) => "th",
        (1, _) => "st",
        (2, _) => "nd",
        (3, _) => "rd",
        _ => unreachable!("n % 10 is a digit"),
    };
    format!("{n}{suffix}")
}

/// `$70,000`.
fn dollars(amount: u32) -> String {
    let digits = amount.to_string();
    let mut out = String::from("$");
    for (i, digit) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(digit);
    }
    out
}

/// The words for seats at one table, seen from the human seat.
#[derive(Clone, Copy, Debug)]
struct Names {
    table: Table,
    human: Seat,
}

impl Names {
    fn at(self, seat: Seat) -> usize {
        position(self.table, seat).unwrap_or(0)
    }

    /// The seat as a subject: "You" or "Player B".
    fn name(self, seat: Seat) -> String {
        if seat == self.human {
            "You".to_owned()
        } else {
            let letter = char::from(b'A' + u8::try_from(self.at(seat)).unwrap_or(0));
            format!("Player {letter}")
        }
    }

    /// The seat as an object: "you" or "Player B".
    fn object(self, seat: Seat) -> String {
        if seat == self.human { "you".to_owned() } else { self.name(seat) }
    }

    /// `you` for the human seat, `other` for the rest.
    fn verb(self, seat: Seat, you: &'static str, other: &'static str) -> &'static str {
        if seat == self.human { you } else { other }
    }

    /// The English for one legal move of `me`.
    fn move_label(self, me: Seat, mv: Move) -> String {
        match mv {
            Move::Shoot { target } if target == me => self.verb(me, "Shoot yourself", "Shoot self").to_owned(),
            Move::Shoot { target } => format!("Shoot {}", self.object(target)),
            Move::Use { item } => format!("Use {}", item_words(item)),
            Move::Jam { target } => format!("Jam {}", self.object(target)),
            Move::Steal { owner, item } => format!("Steal {} from {}", item_words(item), self.object(owner)),
            Move::StealJam { owner, target } => format!("Steal jammer from {}, jam {}", self.object(owner), self.object(target)),
        }
    }

    /// A note the human hears, as a log line; `None` for another seat's secret.
    fn event(self, note: Note, rounds: u32, gun: impl Iterator<Item = Shell>) -> Option<PlayEvent> {
        let line = |what, text: String, minor| Some(PlayEvent { what, text, minor });
        let secret = match note {
            Note::Told { seat, secret } if seat == self.human => secret,
            Note::Told { .. } => return None,
            Note::Shown(event) => return Some(self.public(event, rounds, gun)),
        };
        match secret {
            Secret::Glimpse { shell } => line(
                EventKind::Glimpse { shell: shell_name(shell) },
                format!("Your magnifying glass shows a {} shell in the chamber.", shell_name(shell)),
                false,
            ),
            Secret::Clue { position, shell } => line(
                EventKind::Clue {
                    position,
                    shell: shell_name(shell),
                },
                format!("Your burner phone says the {} shell is {}.", ordinal(position), shell_name(shell)),
                false,
            ),
            Secret::NoClue => line(EventKind::NoClue, "Your burner phone gave no clue.".to_owned(), false),
            Secret::EmptyBriefcase => line(EventKind::EmptyBriefcase, "The briefcase was empty.".to_owned(), true),
        }
    }

    #[expect(clippy::too_many_lines, reason = "one arm per public event")]
    fn public(self, event: GameEvent, rounds: u32, gun: impl Iterator<Item = Shell>) -> PlayEvent {
        let (n, at) = (|seat| self.name(seat), |seat| self.at(seat));
        let (what, text, minor) = match event {
            GameEvent::RoundBegan { round, health, first } => (
                EventKind::RoundBegan {
                    round,
                    health,
                    first: at(first),
                },
                format!(
                    "Round {} of {rounds} begins. Everyone has {health} charges; {} {} first.",
                    round + 1,
                    self.object(first),
                    self.verb(first, "go", "goes")
                ),
                false,
            ),
            GameEvent::GrabbingBegan { seats } => (
                EventKind::GrabbingBegan {
                    seats: seats.iter().map(at).collect(),
                },
                format!("Items: {} open the briefcase.", seats.iter().map(n).collect::<Vec<_>>().join(", ")),
                true,
            ),
            GameEvent::Granted { seat, item } => (
                EventKind::Granted {
                    seat: at(seat),
                    item: item_name(item),
                },
                format!("{} drew {}.", n(seat), item_words(item)),
                true,
            ),
            GameEvent::Placed { seat, item, .. } => (
                EventKind::Placed {
                    seat: at(seat),
                    item: item_name(item),
                },
                format!("{} placed {}.", n(seat), item_words(item)),
                true,
            ),
            GameEvent::GrabbingEnded { seat } => (
                EventKind::GrabbingEnded { seat: at(seat) },
                format!("{} finished grabbing.", n(seat)),
                true,
            ),
            GameEvent::DistributionDone => (EventKind::DistributionDone, "Items are handed out.".to_owned(), true),
            GameEvent::Loaded { load } => (
                EventKind::Loaded {
                    live: load.live,
                    blank: load.blank,
                },
                format!(
                    "The shotgun is loaded: {} live, {} blank, in an unknown order.",
                    load.live, load.blank
                ),
                false,
            ),
            GameEvent::TurnSkipped { seat } => (
                EventKind::TurnSkipped { seat: at(seat) },
                format!(
                    "{} {} jammed and {} the turn.",
                    n(seat),
                    self.verb(seat, "are", "is"),
                    self.verb(seat, "lose", "loses")
                ),
                false,
            ),
            GameEvent::JamLifted { seat } => (
                EventKind::JamLifted { seat: at(seat) },
                format!("{} {} no longer jammed.", n(seat), self.verb(seat, "are", "is")),
                false,
            ),
            GameEvent::TurnGiven { seat } => (
                EventKind::TurnGiven { seat: at(seat) },
                if seat == self.human {
                    "Your turn.".to_owned()
                } else {
                    format!("{}'s turn.", n(seat))
                },
                true,
            ),
            GameEvent::PickedUp { seat } => (
                EventKind::PickedUp { seat: at(seat) },
                format!("{} picked up the shotgun.", n(seat)),
                true,
            ),
            GameEvent::Fired {
                shooter,
                target,
                shell,
                captured,
                applied,
                health,
            } => {
                let whom = if shooter == target {
                    self.verb(shooter, "yourself", "themselves").to_owned()
                } else {
                    self.object(target)
                };
                let result = match shell {
                    Shell::Live => format!(
                        "LIVE, {applied} damage{}; {} {} {health} left",
                        if captured.amount() > 1 { " (sawed-off)" } else { "" },
                        self.object(target),
                        self.verb(target, "have", "has")
                    ),
                    Shell::Blank => "blank".to_owned(),
                };
                (
                    EventKind::Fired {
                        shooter: at(shooter),
                        target: at(target),
                        shell: shell_name(shell),
                        sawed: captured.amount() > 1,
                        damage: applied,
                        health,
                    },
                    format!("{} shot {whom}: {result}.", n(shooter)),
                    false,
                )
            }
            GameEvent::Died { seat } => (
                EventKind::Died { seat: at(seat) },
                format!("{} {} out of the round.", n(seat), self.verb(seat, "are", "is")),
                false,
            ),
            GameEvent::Used { seat, owner, item, .. } => (
                EventKind::Used {
                    seat: at(seat),
                    owner: at(owner),
                    item: item_name(item),
                },
                if seat == owner {
                    format!("{} used {}.", n(seat), item_words(item))
                } else {
                    format!("{} took {} from {} and used it.", n(seat), item_words(item), self.object(owner))
                },
                false,
            ),
            GameEvent::Healed { seat, health } => (
                EventKind::Healed { seat: at(seat), health },
                format!("{} healed to {health}.", n(seat)),
                false,
            ),
            GameEvent::Ejected { seat, shell } => (
                EventKind::Ejected {
                    seat: at(seat),
                    shell: shell_name(shell),
                },
                format!("{} racked out a {} shell.", n(seat), shell_name(shell)),
                false,
            ),
            GameEvent::Inverted { seat } => (
                EventKind::Inverted { seat: at(seat) },
                format!("{} inverted the chambered shell.", n(seat)),
                false,
            ),
            GameEvent::JamApplied { by, target } => (
                EventKind::JamApplied {
                    by: at(by),
                    target: at(target),
                },
                format!("{} jammed {}.", n(by), self.object(target)),
                false,
            ),
            GameEvent::DirectionFlipped { direction } => (
                EventKind::DirectionFlipped {
                    clockwise: direction == Direction::Clockwise,
                },
                format!(
                    "Turn order is now {}.",
                    if direction == Direction::Clockwise {
                        "clockwise"
                    } else {
                        "counterclockwise"
                    }
                ),
                false,
            ),
            GameEvent::RoundWon { seat, prize } => {
                let left_in_gun: Vec<&'static str> = gun.map(shell_name).collect();
                let left = if left_in_gun.is_empty() {
                    String::new()
                } else {
                    format!(" The gun still held: {}.", left_in_gun.join(", "))
                };
                (
                    EventKind::RoundWon {
                        seat: at(seat),
                        prize,
                        left_in_gun,
                    },
                    format!(
                        "{} {} the round and {}.{left}",
                        n(seat),
                        self.verb(seat, "win", "wins"),
                        dollars(prize)
                    ),
                    false,
                )
            }
            GameEvent::MatchConcluded => (EventKind::MatchConcluded, "The match is over.".to_owned(), false),
        };
        PlayEvent { what, text, minor }
    }
}

fn shells_view(shells: Shells) -> ShellsView {
    let marginals = shells.marginals().filter(|m| m.total_orders > 0);
    let chance = |count: u32| marginals.map(|m| f64::from(count) / f64::from(m.total_orders));
    let (gone_live, gone_blank) = shells.exited_counts();
    ShellsView {
        shells: (0..shells.remaining())
            .map(|k| ShellView {
                known: shells.known_at(k).map(shell_name),
                inverted: shells.inverted_at(k),
                p_live: marginals.and_then(|m| chance(*m.live_at.get(usize::try_from(k).ok()?)?)),
            })
            .collect(),
        expected_live: marginals.and_then(|m| chance(m.live_remaining_sum)),
        gone_live,
        gone_blank,
    }
}

/// The legal actions of `me`'s menu, one per action, in action order.
fn move_views(names: Names, me: Seat, menu: &Menu) -> Vec<MoveView> {
    let table = names.table;
    let mut moves: Vec<MoveView> = menu
        .moves()
        .filter_map(|legal| {
            let mv = legal.to_move();
            let action = encode_move(table, me, mv)?;
            let category = match mv {
                Move::Shoot { .. } => "shoot",
                Move::Use { .. } => "use",
                Move::Jam { .. } => "jam",
                Move::Steal { .. } => "steal",
                Move::StealJam { .. } => "steal_jam",
            };
            Some(MoveView {
                action,
                category,
                label: names.move_label(me, mv),
            })
        })
        .collect();
    moves.sort_by_key(|mv| mv.action);
    moves.dedup_by_key(|mv| mv.action);
    moves
}

fn group(moves: Vec<MoveView>) -> Vec<MoveGroup> {
    let mut groups: Vec<MoveGroup> = Vec::new();
    for mv in moves {
        match groups.last_mut() {
            Some(last) if last.category == mv.category => last.moves.push(mv),
            _ => groups.push(MoveGroup {
                category: mv.category,
                moves: vec![mv],
            }),
        }
    }
    groups
}

/// What `view.me` may know, as the human sees it: it reads the view alone,
/// so it cannot show the gun's order, the decks or another seat's secrets.
#[must_use]
pub fn human_view_of(view: &View) -> HumanView {
    let board = &view.board;
    let table = board.views.table();
    let names = Names { table, human: view.me };
    let (stage, turn) = match board.stage {
        Stage::Setup => ("setup", None),
        Stage::Distributing => ("distributing", None),
        Stage::Loading => ("loading", None),
        Stage::Playing { seat, .. } => ("playing", Some(seat)),
        Stage::MatchOver => ("match_over", None),
    };
    let players = board
        .views
        .entries()
        .map(|(seat, seen)| {
            let health = view.known_health.get(seat).flatten();
            let (briefcase, holding) = match seen.briefcase {
                Briefcase::NotGrabbing => ("idle", None),
                Briefcase::Grabbing => ("grabbing", None),
                Briefcase::Holding(item) => ("holding", Some(item_name(item))),
            };
            PlayerView {
                position: names.at(seat),
                name: names.name(seat),
                is_human: seat == view.me,
                health,
                alive: health != Some(0),
                jam: jam_name(view.known_jam.get(seat).unwrap_or(Jam::Free)),
                cash: seen.cash,
                items: seen.slots.items().map(item_name).collect(),
                briefcase,
                holding,
            }
        })
        .collect();
    HumanView {
        seats: table.seats().len(),
        human: names.at(view.me),
        round: board.round.index,
        rounds: board.round.rounds,
        round_health: board.round.health,
        stage,
        turn: turn.map(|seat| names.at(seat)),
        your_turn: view.menu.is_some(),
        match_over: board.stage == Stage::MatchOver,
        clockwise: board.direction == Direction::Clockwise,
        sawed: board.gun.sawed,
        load_live: board.gun.shown.live,
        load_blank: board.gun.shown.blank,
        load_index: view.load_index,
        shells_left: board.gun.remaining,
        players,
        public_shells: shells_view(view.public_shells),
        your_shells: shells_view(view.private_shells),
        moves: view
            .menu
            .as_ref()
            .map(|menu| group(move_views(names, view.me, menu)))
            .unwrap_or_default(),
    }
}

/// One match in progress, stopped at a decision or at its end (see the module docs).
#[derive(Clone, Debug)]
pub struct PlayMatch {
    config: Config,
    names: Names,
    state: State,
    stepper: Stepper,
    observer: Observer,
    history: History,
    rng: Rng,
    events: Vec<PlayEvent>,
}

impl PlayMatch {
    /// A new match, played to its first decision.
    ///
    /// # Errors
    ///
    /// [`PlayError::Config`] for a config out of range, and
    /// [`PlayError::Stuck`] for an unreachable rules state.
    pub fn new(config: PlayConfig) -> Result<Self, PlayError> {
        let invalid = |reason: String| Err(PlayError::Config(reason));
        let Some(table) = Table::of_seats(u64::from(config.seats)) else {
            return invalid(format!("seats must be 2, 3 or 4, not {}", config.seats));
        };
        if !(1..=3).contains(&config.rounds) {
            return invalid(format!("rounds must be 1 to 3, not {}", config.rounds));
        }
        let Some(human) = seat_at(table, usize::from(config.human_seat)) else {
            return invalid(format!(
                "human_seat must be below seats ({}), not {}",
                config.seats, config.human_seat
            ));
        };
        let plan = vec![RoundRules::default_round(); usize::from(config.rounds)];
        let rules = Config::new(table, &plan).map_err(|error| PlayError::Config(error.to_string()))?;
        let started = start(&rules);
        let mut game = Self {
            config: rules,
            names: Names { table, human },
            state: started.state,
            stepper: Stepper::default(),
            observer: Observer::new(table),
            history: History::default(),
            rng: Rng::new(config.seed, 0),
            events: Vec::new(),
        };
        game.hear(started.notes.as_slice());
        game.advance()?;
        Ok(game)
    }

    #[must_use]
    pub fn seats(&self) -> usize {
        self.names.table.seats().len()
    }

    #[must_use]
    pub fn rounds(&self) -> u32 {
        self.config.plan_length()
    }

    /// The human's table position.
    #[must_use]
    pub fn human_seat(&self) -> usize {
        self.names.at(self.names.human)
    }

    /// The table position whose move it is, `None` once the match is over.
    #[must_use]
    pub fn actor(&self) -> Option<usize> {
        match self.state.phase {
            Phase::Idle { seat } => Some(self.names.at(seat)),
            _ => None,
        }
    }

    #[must_use]
    pub fn match_over(&self) -> bool {
        self.state.phase == Phase::Ended
    }

    /// The human's log so far: every public event and the human's own secrets.
    #[must_use]
    pub fn events(&self) -> &[PlayEvent] {
        &self.events
    }

    /// What the human seat may know now.
    #[must_use]
    pub fn human_view(&self) -> HumanView {
        human_view_of(&self.observer.view(&self.config, &self.state, self.names.human))
    }

    /// The hidden state (see [`SpoilerState`]).
    #[must_use]
    pub fn spoiler_state(&self) -> SpoilerState {
        let seats = self.names.table.seats();
        let record = |seat| self.state.players.get(seat);
        SpoilerState {
            gun: self.state.world.gun.iter().map(shell_name).collect(),
            health: seats.iter().map(|seat| record(seat).map_or(0, |r| r.health)).collect(),
            jam: seats
                .iter()
                .map(|seat| jam_name(record(seat).map_or(Jam::Free, |r| r.jam)))
                .collect(),
        }
    }

    /// The acting seat's legal actions, labelled from its side of the table.
    #[must_use]
    pub fn actor_moves(&self) -> Vec<MoveView> {
        match (self.state.phase, request(&self.config, &self.state)) {
            (Phase::Idle { seat }, Request::Choose(menu)) => move_views(self.names, seat, &menu),
            _ => Vec::new(),
        }
    }

    /// Writes the acting seat's observation, legal-action mask and critic
    /// input (the hidden state, for `BuckshotPolicy::value` only).
    ///
    /// # Errors
    ///
    /// [`PlayError::MatchOver`] once nobody acts.
    ///
    /// # Panics
    ///
    /// If a buffer is not [`OBS_DIM`](crate::OBS_DIM), [`NUM_ACTIONS`] or
    /// [`PRIV_OBS_DIM`](crate::PRIV_OBS_DIM) long.
    pub fn write_actor_inputs(&self, obs: &mut [f32], mask: &mut [u8], priv_obs: &mut [f32]) -> Result<(), PlayError> {
        let Phase::Idle { seat } = self.state.phase else {
            return Err(PlayError::MatchOver);
        };
        let view = self.observer.view(&self.config, &self.state, seat);
        encode_obs(&view, obs);
        write_legal_mask(&view, mask);
        encode_priv_obs(&self.state, seat, priv_obs);
        Ok(())
    }

    /// Writes the acting seat's turn history (see [`crate::history`]): the
    /// moves played and the public events, never a seat's secrets.
    ///
    /// # Errors
    ///
    /// [`PlayError::MatchOver`] once nobody acts.
    ///
    /// # Panics
    ///
    /// If `out` is not [`HISTORY_LEN`](crate::HISTORY_LEN) `*`
    /// [`HISTORY_DIM`](crate::HISTORY_DIM) long.
    pub fn write_actor_history(&self, out: &mut [f32]) -> Result<(), PlayError> {
        let Phase::Idle { seat } = self.state.phase else {
            return Err(PlayError::MatchOver);
        };
        self.history.encode(self.names.table, seat, out);
        Ok(())
    }

    /// Plays `action` (see [`crate::action`]) for the acting seat, and the
    /// draws after it up to the next decision, and returns the log lines it
    /// added.
    ///
    /// # Errors
    ///
    /// For an action out of range or off the actor's menu, or a finished
    /// match, nothing is played. [`PlayError::Stuck`] for an unreachable
    /// rules state.
    pub fn step_action(&mut self, action: usize) -> Result<&[PlayEvent], PlayError> {
        let Phase::Idle { seat } = self.state.phase else {
            return Err(PlayError::MatchOver);
        };
        let name = *ACTION_NAMES.get(action).ok_or(PlayError::ActionOutOfRange(action))?;
        let illegal = PlayError::IllegalAction { action, name };
        let Request::Choose(menu) = request(&self.config, &self.state) else {
            return Err(PlayError::Stuck);
        };
        let mv = decode_action(self.names.table, seat, action).ok_or_else(|| illegal.clone())?;
        let index = menu.find(mv).and_then(|index| u32::try_from(index).ok()).ok_or(illegal)?;
        let from = self.events.len();
        self.history.record(seat, mv);
        self.answer(index)?;
        self.advance()?;
        Ok(&self.events[from..])
    }

    /// Answers `n` and logs what the human hears of it.
    fn answer(&mut self, n: u32) -> Result<(), PlayError> {
        if !self.stepper.answer(&self.config, &mut self.state, n) || self.stepper.overflowed() {
            return Err(PlayError::Stuck);
        }
        let notes = self.stepper.notes().to_vec();
        self.hear(&notes);
        Ok(())
    }

    fn hear(&mut self, notes: &[Note]) {
        self.observer.observe(notes);
        self.history.observe(notes);
        let rounds = self.config.plan_length();
        let gun = self.state.world.gun;
        self.events
            .extend(notes.iter().filter_map(|note| self.names.event(*note, rounds, gun.iter())));
    }

    /// Answers the draws up to the next decision or the end of the match.
    fn advance(&mut self) -> Result<(), PlayError> {
        while !matches!(self.state.phase, Phase::Idle { .. } | Phase::Ended) {
            let (_, range) = Stepper::draw(&self.config, &self.state).ok_or(PlayError::Stuck)?;
            let n = self.rng.below(range.extra.saturating_add(2));
            self.answer(n)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use buckshot_rules::view::Observer;
    use buckshot_rules::{Config, Decks, Gun, Note, Phase, Request, RoundRules, Seat, Secret, Shell, Stepper, Table, request, start};

    use super::{EventKind, Names, PlayConfig, PlayError, PlayMatch, human_view_of};
    use crate::action::{NUM_ACTIONS, decode_action};
    use crate::history::{HISTORY_DIM, HISTORY_LEN, History};
    use crate::obs::{OBS_DIM, PRIV_OBS_DIM};
    use crate::rng::Rng;
    use crate::vec_env::{EnvConfig, MAX_SEATS, Outputs, VecEnv};

    fn legal_actions(game: &PlayMatch) -> Vec<usize> {
        let (mut obs, mut mask, mut priv_obs) = ([0.0; OBS_DIM], [0; NUM_ACTIONS], [0.0; PRIV_OBS_DIM]);
        game.write_actor_inputs(&mut obs, &mut mask, &mut priv_obs).unwrap();
        (0..NUM_ACTIONS).filter(|action| mask[*action] == 1).collect()
    }

    fn random_legal(game: &PlayMatch, rng: &mut Rng) -> usize {
        let legal = legal_actions(game);
        legal[usize::try_from(rng.below(u32::try_from(legal.len()).unwrap())).unwrap()]
    }

    fn actor_history(game: &PlayMatch) -> Vec<f32> {
        let mut out = vec![f32::NAN; HISTORY_LEN * HISTORY_DIM];
        game.write_actor_history(&mut out).unwrap();
        out
    }

    /// A self-play `VecEnv` of one environment, reset with the match's seed,
    /// plays the same match as a `PlayMatch` under the same actions, and
    /// writes the same history for the acting seat at every decision.
    #[test]
    fn the_history_is_the_vec_envs() {
        let (mut decisions, mut longest) = (0, 0);
        for seats in 2..=4u8 {
            for rounds in 1..=3u8 {
                let seed = u64::from(seats * 10 + rounds);
                let mut game = PlayMatch::new(PlayConfig {
                    seats,
                    rounds,
                    human_seat: 0,
                    seed,
                })
                .unwrap();
                let config = EnvConfig {
                    seats,
                    rounds,
                    seed,
                    ..EnvConfig::default()
                };
                let mut env = VecEnv::new(1, config).unwrap();
                let (mut obs, mut masks, mut priv_obs) = ([0.0; OBS_DIM], [0; NUM_ACTIONS], [0.0; PRIV_OBS_DIM]);
                let (mut rewards, mut seat_rewards, mut terminals, mut truncations, mut acting) = ([0.0], [0.0; MAX_SEATS], [0], [0], [0]);
                let mut history = vec![0.0; HISTORY_LEN * HISTORY_DIM];
                env.reset_into(
                    seed,
                    &mut Outputs {
                        obs: &mut obs,
                        action_masks: &mut masks,
                        priv_obs: &mut priv_obs,
                        rewards: &mut rewards,
                        seat_rewards: &mut seat_rewards,
                        terminals: &mut terminals,
                        truncations: &mut truncations,
                        acting_seats: &mut acting,
                    },
                )
                .unwrap();
                let mut rng = Rng::new(seed, 7);
                let mut turns = 0;
                while let Some(actor) = game.actor() {
                    assert_eq!(usize::from(acting[0]), actor, "{seats} seats {rounds} rounds: the same seat acts");
                    let (mut play_obs, mut mask, mut play_priv) = ([0.0; OBS_DIM], [0; NUM_ACTIONS], [0.0; PRIV_OBS_DIM]);
                    game.write_actor_inputs(&mut play_obs, &mut mask, &mut play_priv).unwrap();
                    assert_eq!((play_obs, mask), (obs, masks), "the same decision");
                    env.history_into(&mut history).unwrap();
                    assert_eq!(actor_history(&game), history, "{seats} seats {rounds} rounds: turn {turns}");
                    decisions += 1;
                    turns += 1;
                    let action = random_legal(&game, &mut rng);
                    game.step_action(action).unwrap();
                    env.step_into(
                        &[i64::try_from(action).unwrap()],
                        &mut Outputs {
                            obs: &mut obs,
                            action_masks: &mut masks,
                            priv_obs: &mut priv_obs,
                            rewards: &mut rewards,
                            seat_rewards: &mut seat_rewards,
                            terminals: &mut terminals,
                            truncations: &mut truncations,
                            acting_seats: &mut acting,
                        },
                    )
                    .unwrap();
                    assert_eq!(terminals[0] == 1, game.match_over(), "the matches end together");
                }
                longest = longest.max(turns);
                assert_eq!(game.write_actor_history(&mut history), Err(PlayError::MatchOver));
            }
        }
        assert!(
            decisions > 500 && longest > HISTORY_LEN,
            "{decisions} decisions, the longest match {longest}"
        );
    }

    /// The acting seat's history is the one a `History` writes from the
    /// moves and the public events with every secret (what a glass or a
    /// phone showed) replaced by a lie: no seat's secret reaches it.
    #[test]
    fn secrets_never_reach_the_actors_history() {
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
        let (mut compared, mut told) = (0, 0);
        for table in [Table::TwoSeats, Table::ThreeSeats, Table::FourSeats] {
            let seats = u8::try_from(table.seats().len()).unwrap();
            for seed in 0..4 {
                let mut game = PlayMatch::new(PlayConfig {
                    seats,
                    rounds: 3,
                    human_seat: 0,
                    seed,
                })
                .unwrap();
                let config = Config::new(table, &[RoundRules::default_round(); 3]).unwrap();
                let mut draws = Rng::new(seed, 0);
                let mut picks = Rng::new(seed, 9);
                let started = start(&config);
                let mut state = started.state;
                let mut misled = History::default();
                misled.observe(&rumours(started.notes.as_slice()));
                let mut stepper = Stepper::default();
                loop {
                    let n = match state.phase {
                        Phase::Ended => break,
                        Phase::Idle { seat } => {
                            assert_eq!(game.state, state, "the replay is the match");
                            let mut expected = vec![0.0; HISTORY_LEN * HISTORY_DIM];
                            misled.encode(table, seat, &mut expected);
                            assert_eq!(
                                actor_history(&game),
                                expected,
                                "{table:?} seed {seed}: a secret reached the history"
                            );
                            compared += 1;
                            let action = random_legal(&game, &mut picks);
                            let mv = decode_action(table, seat, action).unwrap();
                            let Request::Choose(menu) = request(&config, &state) else {
                                unreachable!("an idle seat chooses")
                            };
                            game.step_action(action).unwrap();
                            misled.record(seat, mv);
                            u32::try_from(menu.find(mv).unwrap()).unwrap()
                        }
                        _ => {
                            let (_, range) = Stepper::draw(&config, &state).unwrap();
                            draws.below(range.extra.saturating_add(2))
                        }
                    };
                    assert!(stepper.answer(&config, &mut state, n));
                    told += stepper.notes().iter().filter(|note| matches!(note, Note::Told { .. })).count();
                    misled.observe(&rumours(stepper.notes()));
                }
                assert!(game.match_over());
            }
        }
        assert!(compared > 300 && told > 20, "{compared} histories compared, {told} secrets told");
    }

    /// Every table, plan and human seat plays to its end under random legal
    /// moves; the human is offered moves exactly on its turns, the same ones
    /// the mask and the actor's menu list, and an illegal action is refused.
    #[test]
    fn matches_play_to_their_end() {
        let mut rng = Rng::new(3, 0);
        for seats in 2..=4u8 {
            for rounds in 1..=3u8 {
                for human_seat in 0..seats {
                    let config = PlayConfig {
                        seats,
                        rounds,
                        human_seat,
                        seed: u64::from(seats * 10 + rounds),
                    };
                    let mut game = PlayMatch::new(config).unwrap();
                    assert_eq!(game.human_seat(), usize::from(human_seat));
                    let mut won = 0;
                    while let Some(actor) = game.actor() {
                        let legal = legal_actions(&game);
                        let listed: Vec<usize> = game.actor_moves().iter().map(|mv| mv.action).collect();
                        assert_eq!(listed, legal, "the actor's moves are its mask");
                        let view = game.human_view();
                        let offered: Vec<usize> = view.moves.iter().flat_map(|g| g.moves.iter().map(|mv| mv.action)).collect();
                        assert_eq!(view.your_turn, actor == game.human_seat());
                        assert_eq!(offered, if view.your_turn { legal.clone() } else { Vec::new() });
                        let illegal = (0..NUM_ACTIONS).find(|a| !legal.contains(a)).unwrap();
                        assert!(matches!(game.step_action(illegal), Err(PlayError::IllegalAction { .. })));
                        let pick = legal[usize::try_from(rng.below(u32::try_from(legal.len()).unwrap())).unwrap()];
                        let events = game.step_action(pick).unwrap();
                        won += events.iter().filter(|e| matches!(e.what, EventKind::RoundWon { .. })).count();
                    }
                    assert!(game.match_over());
                    assert_eq!(won, usize::from(rounds), "{config:?}");
                    assert!(matches!(game.events().last().map(|e| &e.what), Some(EventKind::MatchConcluded)));
                    assert_eq!(game.step_action(0), Err(PlayError::MatchOver));
                    assert!(game.human_view().match_over);
                }
            }
        }
    }

    /// Two states with the same board and the same log as the human hears
    /// it, but another gun order, other decks and other seats' secrets, give
    /// the human the same view.
    #[test]
    fn the_human_view_hides_the_hidden_state() {
        let (mut compared, mut others_secrets) = (0, 0);
        for table in [Table::TwoSeats, Table::ThreeSeats, Table::FourSeats] {
            let config = Config::new(table, &[RoundRules::default_round(); 3]).unwrap();
            let mut rng = Rng::new(table.seats().len() as u64, 1);
            let started = start(&config);
            let mut state = started.state;
            let mut log: Vec<Note> = started.notes.as_slice().to_vec();
            let mut stepper = Stepper::default();
            while state.phase != Phase::Ended {
                let size = match request(&config, &state) {
                    Request::Draw { range, .. } => range.extra + 2,
                    Request::Choose(menu) => u32::try_from(menu.len()).unwrap(),
                    Request::Finished | Request::Stuck => unreachable!("a default match ends"),
                };
                if matches!(state.phase, Phase::Idle { .. }) && !state.world.gun.is_empty() {
                    let mut twin = state;
                    twin.world.gun = Gun::from_shells(state.world.gun.iter().map(|shell| match shell {
                        Shell::Live => Shell::Blank,
                        Shell::Blank => Shell::Live,
                    }))
                    .unwrap();
                    twin.world.decks = Decks::full().set(table, state.world.decks.get(table).remove(0));
                    let mut observer = Observer::new(table);
                    observer.observe(&log);
                    for me in table.seats().iter() {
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
                        others_secrets += usize::from(rumours != log);
                        let mut misled = Observer::new(table);
                        misled.observe(&rumours);
                        assert_eq!(
                            human_view_of(&observer.view(&config, &state, me)),
                            human_view_of(&misled.view(&config, &twin, me)),
                            "the human view depends on the hidden state"
                        );
                        compared += 1;
                    }
                }
                assert!(stepper.answer(&config, &mut state, rng.below(size)));
                log.extend_from_slice(stepper.notes());
            }
        }
        assert!(
            compared > 100 && others_secrets > 10,
            "{compared} views, {others_secrets} with others' secrets"
        );
    }

    /// The human's log holds its own secrets and no other seat's.
    #[test]
    fn the_log_holds_only_the_humans_secrets() {
        let names = Names {
            table: Table::ThreeSeats,
            human: Seat::Seat1,
        };
        let told = |seat| Note::Told {
            seat,
            secret: Secret::Glimpse { shell: Shell::Live },
        };
        assert!(names.event(told(Seat::Seat0), 3, Gun::EMPTY.iter()).is_none());
        assert!(names.event(told(Seat::Seat2), 3, Gun::EMPTY.iter()).is_none());
        let mine = names.event(told(Seat::Seat1), 3, Gun::EMPTY.iter()).unwrap();
        assert_eq!(mine.what, EventKind::Glimpse { shell: "live" });
    }

    #[test]
    fn words() {
        assert_eq!(super::dollars(70_000), "$70,000");
        assert_eq!(super::dollars(225_000), "$225,000");
        assert_eq!(super::dollars(0), "$0");
        let ordinals: Vec<String> = [1, 2, 3, 4, 7, 11, 12, 13, 21].into_iter().map(super::ordinal).collect();
        assert_eq!(ordinals, ["1st", "2nd", "3rd", "4th", "7th", "11th", "12th", "13th", "21st"]);
    }
}
