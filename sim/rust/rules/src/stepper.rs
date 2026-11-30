//! Stepping the simple machine by Bend's raw answer number (`simple/main.bend`'s
//! `answer(state, n)`), for a caller that steps many states: the search plays
//! one move in every world of a belief and samples deals.
//!
//! A [`Stepper`] writes each answer's notes into one reused buffer, and keeps
//! the last Idle point's answer for the next state with the same menu inputs,
//! so a move played in many worlds builds its menu once.

use crate::domain::{Config, GameEvent, Label, Note, Range, Seat, Table};
use crate::machine::step_in_place;
use crate::point::request;
use crate::state::{Phase, Players, State};
use crate::{Answer, Notes, Request};

/// What an Idle point's request reads: the table, the seat, the players and
/// whether the barrel is sawed (`point::options` reads no more). States with
/// equal inputs have the same request.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct MenuInputs {
    table: Table,
    seat: Seat,
    sawed: bool,
    players: Players,
}

impl MenuInputs {
    /// The inputs of the state's Idle menu; `None` away from Idle.
    const fn of(config: &Config, state: &State) -> Option<Self> {
        if let Phase::Idle { seat } = state.phase {
            Some(Self {
                table: config.table(),
                seat,
                sawed: state.world.sawed,
                players: state.players,
            })
        } else {
            None
        }
    }
}

/// An Idle point's answer to `n`, kept for the next state with its inputs.
#[derive(Clone, Copy, Debug)]
struct Kept {
    inputs: MenuInputs,
    n: u32,
    answer: Option<Answer>,
}

/// The token `answer(state, n)` gives at `request`: a draw takes the n-th
/// value of its range, a choice the n-th move (the last past the end); an end
/// takes none.
fn token(request: &Request, n: u32) -> Option<Answer> {
    match request {
        Request::Draw { range, .. } => Some(Answer::Draw(range.value(n))),
        Request::Choose(menu) => menu.clamped(n).map(Answer::Choice),
        Request::Finished | Request::Stuck => None,
    }
}

/// Steps states by raw answer number (Bend's `answer(state, n)`), with each
/// answer's notes in one reused buffer.
#[derive(Clone, Debug, Default)]
pub struct Stepper {
    notes: Notes,
    kept: Option<Kept>,
    overflowed: bool,
}

impl Stepper {
    /// The draw the state's request asks for, or `None` at any other point.
    /// An Idle point's menu is not built: there the request is a menu or `Stuck`.
    #[must_use]
    pub fn draw(config: &Config, state: &State) -> Option<(Label, Range)> {
        if let Phase::Idle { .. } = state.phase {
            return None;
        }
        if let Request::Draw { label, range } = request(config, state) {
            Some((label, range))
        } else {
            None
        }
    }

    /// `answer(state, n)` in place: a draw takes the n-th value of its range
    /// (clamped), a choice the n-th move of the menu (the last past the end).
    /// Returns whether the request took an answer; at a Finished or Stuck
    /// point the state stands. Either way [`Stepper::notes`] are this
    /// answer's, none if it took none.
    pub fn answer(&mut self, config: &Config, state: &mut State, n: u32) -> bool {
        let Some(answer) = self.token(config, state, n) else {
            self.notes.clear();
            return false;
        };
        step_in_place(config, state, answer, &mut self.notes);
        self.overflowed |= self.notes.truncated();
        true
    }

    /// The state's token for `n`, reusing the kept Idle answer when the state
    /// has its menu inputs.
    fn token(&mut self, config: &Config, state: &State, n: u32) -> Option<Answer> {
        let Some(inputs) = MenuInputs::of(config, state) else {
            return token(&request(config, state), n);
        };
        if let Some(kept) = self.kept
            && kept.inputs == inputs
            && kept.n == n
        {
            return kept.answer;
        }
        let answer = token(&request(config, state), n);
        self.kept = Some(Kept { inputs, n, answer });
        answer
    }

    /// The last answer's notes, oldest first.
    #[must_use]
    pub fn notes(&self) -> &[Note] {
        self.notes.as_slice()
    }

    /// The round winner the last answer's notes announce: their first `RoundWon`.
    #[must_use]
    pub fn won(&self) -> Option<Seat> {
        self.notes().iter().find_map(|note| match *note {
            Note::Shown(GameEvent::RoundWon { seat, .. }) => Some(seat),
            Note::Shown(_) | Note::Told { .. } => None,
        })
    }

    /// Whether any answer's notes so far outgrew [`crate::NOTES_CAPACITY`]
    /// (see [`Notes::truncated`]). It stays set; no reachable state sets it.
    #[must_use]
    pub const fn overflowed(&self) -> bool {
        self.overflowed
    }
}
