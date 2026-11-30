//! A vector of independent Buckshot matches, stepped together into
//! caller-owned buffers (no allocation per step for the outputs).
//!
//! Each environment plays matches of `rounds` default rounds at a table of
//! `seats`. Every draw (the deal, the shuffle, the first seat) is answered
//! from the environment's own generator. With `controlled_seat: Some(c)`
//! the other seats play uniformly random legal moves and every decision
//! returned is `c`'s; with `None` (self-play) every decision of every seat
//! is returned and the caller plays them all.
//!
//! Seats are numbered by their position in table order, `0..seats`.
//!
//! # Rewards
//!
//! Rewards are zero-sum over the seats of a match and follow the reward
//! mode: for a seat's share `w` of an outcome at a table of `n`, it gets
//! `(n * w - 1) / (n - 1)`, so a lone winner gets `+1` and each other seat
//! `-1 / (n - 1)`.
//!
//! - [`RewardMode::RoundWin`]: each round won, `w = 1` for its winner.
//! - [`RewardMode::MatchWin`]: at the end of the match, `w = 1 / k` for each
//!   of the `k` seats with the most cash.
//! - [`RewardMode::PotShare`]: at the end of the match, `w` is the seat's
//!   cash over all the cash (`1 / n` each if nobody has any).
//!
//! A seat's reward is held until the seat is next asked to choose after a
//! choice of its own, and then delivered in `seat_rewards[env, seat]` with
//! that observation: it is the reward of the seat's last action. At the end
//! of a match every seat's held reward is delivered (a reward before a
//! seat's first choice waits for its second decision). So summing
//! `seat_rewards[:, s]` over a match gives seat `s` its return, and the
//! seats' sums add to zero. `rewards[env]` is `seat_rewards[env, c]` with a
//! controlled seat `c`, and in self-play `seat_rewards[env, a]` for the seat
//! `a` whose action was just played (nonzero only when `a` chooses again
//! next, or at the end of the match).
//!
//! # Ends
//!
//! At the end of a match `terminals[env]` is 1, and the outputs already
//! show the first decision of the environment's next match (auto-reset).
//! Matches always end, so `truncations` stays 0.

use buckshot_rules::view::Observer;
use buckshot_rules::{Config, GameEvent, Menu, Note, Phase, Request, RoundRules, Seat, State, Stepper, Table, request, start};
use rayon::ThreadPool;
use rayon::prelude::*;

use crate::action::{NUM_ACTIONS, decode_action, position, seat_at, write_legal_mask};
use crate::history::{HISTORY_DIM, HISTORY_LEN, History};
use crate::obs::{OBS_DIM, PRIV_OBS_DIM, encode_obs, encode_priv_obs};
use crate::rng::Rng;

/// The most seats a table has: the width of `seat_rewards`.
pub const MAX_SEATS: usize = 4;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RewardMode {
    RoundWin,
    MatchWin,
    PotShare,
}

impl std::str::FromStr for RewardMode {
    type Err = EnvError;

    fn from_str(name: &str) -> Result<Self, EnvError> {
        match name {
            "round_win" => Ok(Self::RoundWin),
            "match_win" => Ok(Self::MatchWin),
            "pot_share" => Ok(Self::PotShare),
            _ => Err(EnvError::Config(format!(
                "unknown reward mode {name:?}: round_win, match_win or pot_share"
            ))),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct EnvConfig {
    /// 2, 3 or 4.
    pub seats: u8,
    /// Rounds per match, 1 to 3.
    pub rounds: u8,
    pub reward_mode: RewardMode,
    /// The seat (a table position) the caller plays; `None` for self-play.
    pub controlled_seat: Option<u8>,
    pub seed: u64,
    /// Threads to step with: 1 steps on the caller's thread, 0 uses rayon's
    /// global pool, more builds a pool of that many.
    pub num_threads: usize,
}

impl Default for EnvConfig {
    fn default() -> Self {
        Self {
            seats: 2,
            rounds: 3,
            reward_mode: RewardMode::MatchWin,
            controlled_seat: None,
            seed: 0,
            num_threads: 1,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, thiserror::Error)]
pub enum EnvError {
    #[error("invalid config: {0}")]
    Config(String),
    #[error("buffer {name} has {got} entries, expected {expected}")]
    Buffer { name: &'static str, expected: usize, got: usize },
    #[error("env {env}: action {action} is outside 0..{NUM_ACTIONS}")]
    ActionOutOfRange { env: usize, action: i64 },
    #[error("env {env}: action {action} ({name}) is not on the acting seat's menu")]
    IllegalAction { env: usize, action: usize, name: &'static str },
    #[error("env {0}: the match is stuck (an unreachable rules state); reset the vector")]
    Stuck(usize),
    #[error("env {0}: an answer's notes overflowed (an unreachable rules state); reset the vector")]
    NotesOverflowed(usize),
    /// The search could not read or analyse a position of a real match: a
    /// bug in the position encoding, never a property of the position.
    #[error("search: {0}")]
    Search(String),
}

/// The caller's buffers for one step of every environment, row-major by
/// environment: `obs` is `num_envs * OBS_DIM`, `action_masks` is
/// `num_envs * NUM_ACTIONS`, `priv_obs` is `num_envs * PRIV_OBS_DIM`,
/// `seat_rewards` is `num_envs * MAX_SEATS` and the rest `num_envs`.
#[derive(Debug)]
pub struct Outputs<'a> {
    pub obs: &'a mut [f32],
    pub action_masks: &'a mut [u8],
    pub priv_obs: &'a mut [f32],
    pub rewards: &'a mut [f32],
    pub seat_rewards: &'a mut [f32],
    pub terminals: &'a mut [u8],
    pub truncations: &'a mut [u8],
    pub acting_seats: &'a mut [u8],
}

/// One environment's rows of the outputs.
struct Row<'a> {
    obs: &'a mut [f32; OBS_DIM],
    action_mask: &'a mut [u8; NUM_ACTIONS],
    priv_obs: &'a mut [f32; PRIV_OBS_DIM],
    reward: &'a mut f32,
    seat_rewards: &'a mut [f32; MAX_SEATS],
    terminal: &'a mut u8,
    truncation: &'a mut u8,
    acting_seat: &'a mut u8,
}

impl Outputs<'_> {
    fn check(&self, envs: usize) -> Result<(), EnvError> {
        let sizes = [
            ("obs", self.obs.len(), OBS_DIM),
            ("action_masks", self.action_masks.len(), NUM_ACTIONS),
            ("priv_obs", self.priv_obs.len(), PRIV_OBS_DIM),
            ("rewards", self.rewards.len(), 1),
            ("seat_rewards", self.seat_rewards.len(), MAX_SEATS),
            ("terminals", self.terminals.len(), 1),
            ("truncations", self.truncations.len(), 1),
            ("acting_seats", self.acting_seats.len(), 1),
        ];
        for (name, got, width) in sizes {
            if got != envs * width {
                return Err(EnvError::Buffer {
                    name,
                    expected: envs * width,
                    got,
                });
            }
        }
        Ok(())
    }

    fn rows(&mut self) -> Vec<Row<'_>> {
        // `check` made every buffer a whole number of rows.
        self.obs
            .as_chunks_mut()
            .0
            .iter_mut()
            .zip(self.action_masks.as_chunks_mut().0)
            .zip(self.priv_obs.as_chunks_mut().0)
            .zip(self.rewards.iter_mut())
            .zip(self.seat_rewards.as_chunks_mut().0)
            .zip(self.terminals.iter_mut())
            .zip(self.truncations.iter_mut())
            .zip(self.acting_seats.iter_mut())
            .map(
                |(((((((obs, action_mask), priv_obs), reward), seat_rewards), terminal), truncation), acting_seat)| Row {
                    obs,
                    action_mask,
                    priv_obs,
                    reward,
                    seat_rewards,
                    terminal,
                    truncation,
                    acting_seat,
                },
            )
            .collect()
    }
}

/// One match in progress, stopped at a decision of `actor`.
#[derive(Clone, Debug)]
struct Env {
    state: State,
    stepper: Stepper,
    observer: Observer,
    history: History,
    rng: Rng,
    /// Each seat's reward not yet delivered, by table position.
    held: [f32; MAX_SEATS],
    /// The seats that have chosen in this match, by table position.
    acted: [bool; MAX_SEATS],
    actor: Seat,
    menu: Option<Menu>,
}

/// What the shared settings of every environment are.
struct Shared {
    config: Config,
    table: Table,
    seats: usize,
    reward_mode: RewardMode,
    controlled: Option<Seat>,
}

impl Shared {
    #[expect(clippy::cast_precision_loss, reason = "a table of at most four seats")]
    fn centered(&self, share: f32) -> f32 {
        let n = self.seats as f32;
        (n * share - 1.0) / (n - 1.0)
    }

    /// Adds each seat's centered share to what it is owed.
    fn credit(&self, held: &mut [f32; MAX_SEATS], share: impl Fn(Seat) -> f32) {
        for (at, seat) in self.table.seats().iter().enumerate() {
            held[at] += self.centered(share(seat));
        }
    }
}

impl Env {
    fn new(shared: &Shared, rng: Rng) -> Self {
        Self {
            state: start(&shared.config).state,
            stepper: Stepper::default(),
            observer: Observer::new(shared.table),
            history: History::default(),
            rng,
            held: [0.0; MAX_SEATS],
            acted: [false; MAX_SEATS],
            actor: Seat::Seat0,
            menu: None,
        }
    }

    /// A fresh match, played to its first decision.
    ///
    /// In controlled mode, random opponents can finish a one-round match
    /// before the controlled seat ever gets a turn; restart cleanly instead of
    /// treating that as stuck.
    fn begin(&mut self, shared: &Shared, env: usize) -> Result<(), EnvError> {
        let attempts = if shared.controlled.is_some() { 256 } else { 1 };
        for _ in 0..attempts {
            let started = start(&shared.config);
            self.state = started.state;
            self.observer.reset();
            self.observer.observe(started.notes.as_slice());
            self.history.reset();
            self.history.observe(started.notes.as_slice());
            self.held = [0.0; MAX_SEATS];
            self.acted = [false; MAX_SEATS];
            if !self.advance(shared, env)? {
                return Ok(());
            }
        }
        Err(EnvError::Stuck(env))
    }

    /// Answers `n` and reads its notes: the observer's log and the rewards.
    fn answer(&mut self, shared: &Shared, env: usize, n: u32) -> Result<(), EnvError> {
        if !self.stepper.answer(&shared.config, &mut self.state, n) {
            return Err(EnvError::Stuck(env));
        }
        if self.stepper.overflowed() {
            return Err(EnvError::NotesOverflowed(env));
        }
        let notes = self.stepper.notes();
        self.observer.observe(notes);
        self.history.observe(notes);
        if shared.reward_mode == RewardMode::RoundWin {
            for note in notes {
                if let Note::Shown(GameEvent::RoundWon { seat: winner, .. }) = *note {
                    shared.credit(&mut self.held, |seat| if seat == winner { 1.0 } else { 0.0 });
                }
            }
        }
        Ok(())
    }

    /// Plays draws and the other seats' turns up to the next decision the
    /// caller makes, or the end of the match (`true`).
    fn advance(&mut self, shared: &Shared, env: usize) -> Result<bool, EnvError> {
        loop {
            match self.state.phase {
                Phase::Ended => return Ok(true),
                Phase::Idle { seat } if shared.controlled.is_none_or(|controlled| controlled == seat) => {
                    self.actor = seat;
                    return Ok(false);
                }
                Phase::Idle { .. } => {
                    let Request::Choose(menu) = request(&shared.config, &self.state) else {
                        return Err(EnvError::Stuck(env));
                    };
                    let n = self.rng.below(u32::try_from(menu.len()).unwrap_or(u32::MAX));
                    if let Some(chosen) = menu.clamped(n) {
                        self.history.record(menu.seat(), chosen.to_move());
                    }
                    self.answer(shared, env, n)?;
                }
                _ => {
                    let Some((_, range)) = Stepper::draw(&shared.config, &self.state) else {
                        return Err(EnvError::Stuck(env));
                    };
                    let n = self.rng.below(range.extra.saturating_add(2));
                    self.answer(shared, env, n)?;
                }
            }
        }
    }

    /// The end-of-match rewards, by final cash.
    fn conclude(&mut self, shared: &Shared) {
        let cash = |seat| self.state.players.get(seat).map_or(0, |record| record.cash);
        let seats = shared.table.seats();
        match shared.reward_mode {
            RewardMode::RoundWin => {}
            RewardMode::MatchWin => {
                let best = seats.iter().map(cash).max().unwrap_or(0);
                let winners = seats.iter().filter(|seat| cash(*seat) == best).count();
                #[expect(clippy::cast_precision_loss, reason = "at most four winners")]
                let share = 1.0 / winners as f32;
                shared.credit(&mut self.held, |seat| if cash(seat) == best { share } else { 0.0 });
            }
            RewardMode::PotShare => {
                let total: u64 = seats.iter().map(|seat| u64::from(cash(seat))).sum();
                #[expect(clippy::cast_precision_loss, reason = "cash fits an f32's precision well enough for a share")]
                shared.credit(&mut self.held, |seat| {
                    if total == 0 {
                        1.0 / shared.seats as f32
                    } else {
                        u64::from(cash(seat)) as f32 / total as f32
                    }
                });
            }
        }
    }

    /// Writes the decision the environment stopped at, and delivers the
    /// actor's held reward if it has chosen before in this match.
    fn write(&mut self, shared: &Shared, row: &mut Row<'_>) {
        let view = self.observer.view(&shared.config, &self.state, self.actor);
        write_legal_mask(&view, row.action_mask);
        encode_obs(&view, row.obs);
        encode_priv_obs(&self.state, self.actor, row.priv_obs);
        let at = position(shared.table, self.actor).unwrap_or(0);
        if self.acted[at] {
            row.seat_rewards[at] += std::mem::take(&mut self.held[at]);
        }
        *row.acting_seat = u8::try_from(at).unwrap_or(u8::MAX);
        self.menu = view.menu;
    }

    fn reset(&mut self, shared: &Shared, env: usize, row: &mut Row<'_>) -> Result<(), EnvError> {
        self.begin(shared, env)?;
        row.seat_rewards.fill(0.0);
        *row.reward = 0.0;
        *row.terminal = 0;
        *row.truncation = 0;
        self.write(shared, row);
        Ok(())
    }

    /// The menu index of `action`, or why it is not on the menu.
    fn choice(&self, shared: &Shared, env: usize, action: i64) -> Result<u32, EnvError> {
        let index = usize::try_from(action)
            .ok()
            .filter(|index| *index < NUM_ACTIONS)
            .ok_or(EnvError::ActionOutOfRange { env, action })?;
        let illegal = EnvError::IllegalAction {
            env,
            action: index,
            name: crate::action::ACTION_NAMES[index],
        };
        let mv = decode_action(shared.table, self.actor, index).ok_or_else(|| illegal.clone())?;
        let found = self.menu.as_ref().and_then(|menu| menu.find(mv)).ok_or_else(|| illegal.clone())?;
        u32::try_from(found).map_err(|_| illegal)
    }

    fn step(&mut self, shared: &Shared, env: usize, choice: u32, row: &mut Row<'_>) -> Result<(), EnvError> {
        let played = position(shared.table, self.actor).unwrap_or(0);
        self.acted[played] = true;
        row.seat_rewards.fill(0.0);
        *row.truncation = 0;
        if let Some(chosen) = self.menu.as_ref().and_then(|menu| menu.clamped(choice)) {
            self.history.record(self.actor, chosen.to_move());
        }
        self.answer(shared, env, choice)?;
        let ended = self.advance(shared, env)?;
        if ended {
            self.conclude(shared);
            for (out, held) in row.seat_rewards.iter_mut().zip(&mut self.held) {
                *out += std::mem::take(held);
            }
            self.begin(shared, env)?;
        }
        *row.terminal = u8::from(ended);
        self.write(shared, row);
        let credited = shared.controlled.and_then(|seat| position(shared.table, seat)).unwrap_or(played);
        *row.reward = row.seat_rewards[credited];
        Ok(())
    }
}

/// How the environments are stepped.
enum Threads {
    Caller,
    Global,
    Pool(ThreadPool),
}

/// A vector of environments sharing one config (see the module docs).
pub struct VecEnv {
    shared: Shared,
    envs: Vec<Env>,
    threads: Threads,
    choices: Vec<u32>,
}

impl VecEnv {
    /// `num_envs` environments; call [`VecEnv::reset_into`] before stepping.
    ///
    /// # Errors
    ///
    /// [`EnvError::Config`] for a config out of range or a thread pool that cannot start.
    pub fn new(num_envs: usize, config: EnvConfig) -> Result<Self, EnvError> {
        let invalid = |reason: String| Err(EnvError::Config(reason));
        if num_envs == 0 {
            return invalid("num_envs must be at least 1".to_owned());
        }
        let Some(table) = Table::of_seats(u64::from(config.seats)) else {
            return invalid(format!("seats must be 2, 3 or 4, not {}", config.seats));
        };
        if !(1..=3).contains(&config.rounds) {
            return invalid(format!("rounds must be 1 to 3, not {}", config.rounds));
        }
        let controlled = match config.controlled_seat {
            None => None,
            Some(at) => match seat_at(table, usize::from(at)) {
                Some(seat) => Some(seat),
                None => return invalid(format!("controlled_seat must be below seats ({}), not {at}", config.seats)),
            },
        };
        let plan = vec![RoundRules::default_round(); usize::from(config.rounds)];
        let rules = Config::new(table, &plan).map_err(|error| EnvError::Config(error.to_string()))?;
        let threads = match config.num_threads {
            0 => Threads::Global,
            1 => Threads::Caller,
            n => Threads::Pool(
                rayon::ThreadPoolBuilder::new()
                    .num_threads(n)
                    .build()
                    .map_err(|error| EnvError::Config(error.to_string()))?,
            ),
        };
        let shared = Shared {
            config: rules,
            table,
            seats: table.seats().len(),
            reward_mode: config.reward_mode,
            controlled,
        };
        let envs = (0..num_envs)
            .map(|env| Env::new(&shared, Rng::new(config.seed, env as u64)))
            .collect();
        Ok(Self {
            shared,
            envs,
            threads,
            choices: vec![0; num_envs],
        })
    }

    #[must_use]
    pub fn num_envs(&self) -> usize {
        self.envs.len()
    }

    #[must_use]
    pub const fn obs_dim(&self) -> usize {
        OBS_DIM
    }

    #[must_use]
    pub const fn priv_obs_dim(&self) -> usize {
        PRIV_OBS_DIM
    }

    #[must_use]
    pub const fn num_actions(&self) -> usize {
        NUM_ACTIONS
    }

    /// Runs `each` over every environment and its rows, on the configured threads.
    fn each(
        &mut self,
        outputs: &mut Outputs<'_>,
        each: impl Fn(&Shared, usize, &mut Env, u32, &mut Row<'_>) -> Result<(), EnvError> + Sync,
    ) -> Result<(), EnvError> {
        outputs.check(self.envs.len())?;
        let shared = &self.shared;
        let mut rows = outputs.rows();
        let run = |(env, ((state, choice), row)): (usize, ((&mut Env, &u32), &mut Row<'_>))| each(shared, env, state, *choice, row);
        match &self.threads {
            Threads::Caller => self.envs.iter_mut().zip(&self.choices).zip(&mut rows).enumerate().try_for_each(run),
            Threads::Global => self
                .envs
                .par_iter_mut()
                .zip(self.choices.par_iter())
                .zip(rows.par_iter_mut())
                .enumerate()
                .try_for_each(run),
            Threads::Pool(pool) => pool.install(|| {
                self.envs
                    .par_iter_mut()
                    .zip(self.choices.par_iter())
                    .zip(rows.par_iter_mut())
                    .enumerate()
                    .try_for_each(run)
            }),
        }
    }

    /// Starts a new match in every environment, environment `i` drawing from
    /// stream `i` of `seed`, and writes each one's first decision. Rewards and
    /// terminals are zero.
    ///
    /// # Errors
    ///
    /// [`EnvError::Buffer`] for a buffer of the wrong length (nothing is
    /// written), or an unreachable rules state.
    pub fn reset_into(&mut self, seed: u64, outputs: &mut Outputs<'_>) -> Result<(), EnvError> {
        outputs.check(self.envs.len())?;
        for (env, state) in self.envs.iter_mut().enumerate() {
            state.rng = Rng::new(seed, env as u64);
        }
        self.each(outputs, |shared, env, state, _, row| state.reset(shared, env, row))
    }

    /// Plays `actions[i]` (see [`crate::action`]) in environment `i` for its
    /// acting seat and writes the next decision.
    ///
    /// # Errors
    ///
    /// For a buffer of the wrong length, or an action out of range or off
    /// the actor's menu, nothing is played and nothing is written. An
    /// unreachable rules state leaves the vector to be reset.
    pub fn step_into(&mut self, actions: &[i64], outputs: &mut Outputs<'_>) -> Result<(), EnvError> {
        outputs.check(self.envs.len())?;
        if actions.len() != self.envs.len() {
            return Err(EnvError::Buffer {
                name: "actions",
                expected: self.envs.len(),
                got: actions.len(),
            });
        }
        for (env, (state, action)) in self.envs.iter().zip(actions).enumerate() {
            self.choices[env] = state.choice(&self.shared, env, *action)?;
        }
        self.each(outputs, |shared, env, state, choice, row| state.step(shared, env, choice, row))
    }

    /// Writes each environment's history (see [`crate::history`]) for its
    /// acting seat into `out`, `num_envs * HISTORY_LEN * HISTORY_DIM` long:
    /// call it after [`VecEnv::reset_into`] or [`VecEnv::step_into`].
    ///
    /// # Errors
    ///
    /// [`EnvError::Buffer`] for a buffer of the wrong length (nothing is written).
    pub fn history_into(&self, out: &mut [f32]) -> Result<(), EnvError> {
        const SIZE: usize = HISTORY_LEN * HISTORY_DIM;
        if out.len() != self.envs.len() * SIZE {
            return Err(EnvError::Buffer {
                name: "history",
                expected: self.envs.len() * SIZE,
                got: out.len(),
            });
        }
        let table = self.shared.table;
        let rows = out.as_chunks_mut::<SIZE>().0;
        let write = |(env, out): (&Env, &mut [f32; SIZE])| env.history.encode(table, env.actor, out);
        match &self.threads {
            Threads::Caller => self.envs.iter().zip(rows).for_each(write),
            Threads::Global => self.envs.par_iter().zip(rows.par_iter_mut()).for_each(write),
            Threads::Pool(pool) => pool.install(|| self.envs.par_iter().zip(rows.par_iter_mut()).for_each(write)),
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::{EnvConfig, EnvError, MAX_SEATS, Outputs, RewardMode, VecEnv};
    use crate::action::NUM_ACTIONS;
    use crate::history::{HISTORY_DIM, HISTORY_LEN};
    use crate::obs::{OBS_DIM, PRIV_OBS_DIM};
    use crate::rng::Rng;

    /// Owned buffers for `n` environments.
    #[derive(Clone, Debug, PartialEq)]
    struct Buffers {
        obs: Vec<f32>,
        masks: Vec<u8>,
        priv_obs: Vec<f32>,
        rewards: Vec<f32>,
        seat_rewards: Vec<f32>,
        terminals: Vec<u8>,
        truncations: Vec<u8>,
        acting: Vec<u8>,
    }

    impl Buffers {
        fn new(n: usize) -> Self {
            Self {
                obs: vec![0.0; n * OBS_DIM],
                masks: vec![0; n * NUM_ACTIONS],
                priv_obs: vec![0.0; n * PRIV_OBS_DIM],
                rewards: vec![0.0; n],
                seat_rewards: vec![0.0; n * MAX_SEATS],
                terminals: vec![0; n],
                truncations: vec![0; n],
                acting: vec![0; n],
            }
        }

        fn outputs(&mut self) -> Outputs<'_> {
            Outputs {
                obs: &mut self.obs,
                action_masks: &mut self.masks,
                priv_obs: &mut self.priv_obs,
                rewards: &mut self.rewards,
                seat_rewards: &mut self.seat_rewards,
                terminals: &mut self.terminals,
                truncations: &mut self.truncations,
                acting_seats: &mut self.acting,
            }
        }

        /// A uniformly random legal action per environment.
        fn legal_actions(&self, rng: &mut Rng) -> Vec<i64> {
            self.masks
                .chunks(NUM_ACTIONS)
                .map(|mask| {
                    let legal: Vec<usize> = (0..NUM_ACTIONS).filter(|a| mask[*a] == 1).collect();
                    let pick = legal[usize::try_from(rng.below(u32::try_from(legal.len()).unwrap())).unwrap()];
                    i64::try_from(pick).unwrap()
                })
                .collect()
        }
    }

    fn config(seats: u8, controlled_seat: Option<u8>, reward_mode: RewardMode, num_threads: usize) -> EnvConfig {
        EnvConfig {
            seats,
            rounds: 3,
            reward_mode,
            controlled_seat,
            seed: 11,
            num_threads,
        }
    }

    /// Plays `steps` steps of random legal actions, checking every output,
    /// and returns the number of finished matches.
    fn roll(config: EnvConfig, envs: usize, steps: usize) -> usize {
        let mut env = VecEnv::new(envs, config).unwrap();
        let mut out = Buffers::new(envs);
        env.reset_into(5, &mut out.outputs()).unwrap();
        let mut rng = Rng::new(99, 0);
        let mut returns = vec![[0.0f32; MAX_SEATS]; envs];
        let seats = usize::from(config.seats);
        let mut finished = 0;
        for _ in 0..steps {
            let before = out.acting.clone();
            let actions = out.legal_actions(&mut rng);
            env.step_into(&actions, &mut out.outputs()).unwrap();
            assert!(
                out.obs
                    .iter()
                    .chain(&out.priv_obs)
                    .all(|x| x.is_finite() && (0.0..=1.0).contains(x)),
                "obs in 0..=1"
            );
            assert!(out.truncations.iter().all(|t| *t == 0), "matches end by themselves");
            for i in 0..envs {
                let row = &out.seat_rewards[i * MAX_SEATS..(i + 1) * MAX_SEATS];
                assert!(row.iter().all(|r| r.is_finite()), "finite rewards");
                assert!(row[seats..].iter().all(|r| *r == 0.0), "no reward for an empty seat");
                let mask = &out.masks[i * NUM_ACTIONS..(i + 1) * NUM_ACTIONS];
                assert!(mask.contains(&1), "a decision has a legal action");
                let acting = usize::from(out.acting[i]);
                assert!(acting < seats, "acting seat at the table");
                if let Some(controlled) = config.controlled_seat {
                    assert_eq!(acting, usize::from(controlled), "only the controlled seat acts");
                }
                let credited = config.controlled_seat.map_or(usize::from(before[i]), usize::from);
                assert_eq!(out.rewards[i].to_bits(), row[credited].to_bits(), "rewards is the credited seat's");
                for (total, r) in returns[i].iter_mut().zip(row) {
                    *total += r;
                }
                if out.terminals[i] == 1 {
                    finished += 1;
                    let sum: f32 = returns[i].iter().sum();
                    assert!(
                        sum.abs() < 1e-4,
                        "a match's returns sum to zero: {:?} {config:?} env {i}",
                        returns[i]
                    );
                    if config.reward_mode == RewardMode::MatchWin {
                        assert!(returns[i].iter().any(|r| *r > 0.0), "someone won: {:?}", returns[i]);
                    }
                    returns[i] = [0.0; MAX_SEATS];
                } else if config.controlled_seat.is_none() {
                    for (seat, r) in row.iter().enumerate() {
                        assert!(seat == acting || *r == 0.0, "a reward reaches its seat only when it acts");
                    }
                }
            }
        }
        finished
    }

    #[test]
    fn rollouts_hold_their_invariants() {
        for seats in 2..=4 {
            for controlled in [None, Some(0), Some(seats - 1)] {
                for mode in [RewardMode::RoundWin, RewardMode::MatchWin, RewardMode::PotShare] {
                    let finished = roll(config(seats, controlled, mode, 1), 8, 1000 / 8 * 4);
                    assert!(finished > 0, "{seats} seats {controlled:?} {mode:?}: no match finished");
                }
            }
        }
    }

    /// The same seed and actions give the same outputs, on any number of threads.
    #[test]
    fn runs_are_deterministic() {
        let run = |threads| {
            let mut env = VecEnv::new(16, config(3, None, RewardMode::RoundWin, threads)).unwrap();
            let mut out = Buffers::new(16);
            env.reset_into(3, &mut out.outputs()).unwrap();
            let mut rng = Rng::new(1, 2);
            let mut seen = vec![out.clone()];
            for _ in 0..300 {
                let actions = out.legal_actions(&mut rng);
                env.step_into(&actions, &mut out.outputs()).unwrap();
                seen.push(out.clone());
            }
            seen
        };
        let one = run(1);
        assert_eq!(one, run(1), "a rerun differs");
        assert_eq!(one, run(4), "four threads differ from one");
        assert_eq!(one, run(0), "the global pool differs from one thread");
    }

    /// Each environment's history holds its match's turns alone: a new
    /// match (after a reset or an end) starts with none.
    #[test]
    fn histories_hold_one_match_each() {
        let size = HISTORY_LEN * HISTORY_DIM;
        for threads in [1, 3] {
            let n = 8;
            let mut env = VecEnv::new(n, config(3, None, RewardMode::MatchWin, threads)).unwrap();
            let mut out = Buffers::new(n);
            let mut history = vec![f32::NAN; n * size];
            env.reset_into(2, &mut out.outputs()).unwrap();
            env.history_into(&mut history).unwrap();
            assert!(history.iter().all(|x| *x == 0.0), "a match starts with no history");
            let mut rng = Rng::new(4, 0);
            let mut turns = vec![0usize; n];
            let mut ended = 0;
            for _ in 0..400 {
                let actions = out.legal_actions(&mut rng);
                env.step_into(&actions, &mut out.outputs()).unwrap();
                env.history_into(&mut history).unwrap();
                for (i, turns) in turns.iter_mut().enumerate() {
                    *turns = if out.terminals[i] == 1 { 0 } else { *turns + 1 };
                    ended += usize::from(out.terminals[i]);
                    let valid = history[i * size..(i + 1) * size]
                        .chunks(HISTORY_DIM)
                        .filter(|token| token[0] > 0.0)
                        .count();
                    assert_eq!(valid, (*turns).min(HISTORY_LEN), "env {i}");
                }
            }
            assert!(ended > 0, "no match ended");
            assert!(matches!(
                env.history_into(&mut history[1..]),
                Err(EnvError::Buffer { name: "history", .. })
            ));
        }
    }

    #[test]
    fn bad_input_is_refused_before_anything_moves() {
        let mut env = VecEnv::new(2, config(2, Some(0), RewardMode::MatchWin, 1)).unwrap();
        let mut out = Buffers::new(2);
        env.reset_into(0, &mut out.outputs()).unwrap();
        let mut rng = Rng::new(0, 0);
        let legal = out.legal_actions(&mut rng);
        let illegal = i64::try_from(out.masks[..NUM_ACTIONS].iter().position(|m| *m == 0).unwrap()).unwrap();
        let before = out.clone();
        assert!(matches!(
            env.step_into(&[legal[0], illegal], &mut out.outputs()),
            Err(EnvError::IllegalAction { env: 1, .. })
        ));
        assert!(matches!(
            env.step_into(&[illegal, legal[1]], &mut out.outputs()),
            Err(EnvError::IllegalAction { env: 0, .. })
        ));
        assert!(matches!(
            env.step_into(&[44, legal[1]], &mut out.outputs()),
            Err(EnvError::ActionOutOfRange { env: 0, action: 44 })
        ));
        assert!(matches!(
            env.step_into(&[-1, legal[1]], &mut out.outputs()),
            Err(EnvError::ActionOutOfRange { env: 0, action: -1 })
        ));
        assert!(matches!(
            env.step_into(&[legal[0]], &mut out.outputs()),
            Err(EnvError::Buffer { name: "actions", .. })
        ));
        let mut short = Buffers::new(1);
        assert!(matches!(
            env.step_into(&legal, &mut short.outputs()),
            Err(EnvError::Buffer { name: "obs", .. })
        ));
        assert_eq!(out, before, "a refused step writes nothing");
        env.step_into(&legal, &mut out.outputs()).unwrap();
    }

    #[test]
    fn configs_out_of_range_are_refused() {
        for bad in [
            config(1, None, RewardMode::MatchWin, 1),
            config(5, None, RewardMode::MatchWin, 1),
            config(2, Some(2), RewardMode::MatchWin, 1),
            EnvConfig {
                rounds: 0,
                ..EnvConfig::default()
            },
            EnvConfig {
                rounds: 4,
                ..EnvConfig::default()
            },
        ] {
            assert!(matches!(VecEnv::new(1, bad), Err(EnvError::Config(_))), "{bad:?}");
        }
        assert!(matches!(VecEnv::new(0, EnvConfig::default()), Err(EnvError::Config(_))));
        assert!("nope".parse::<RewardMode>().is_err());
        assert_eq!("pot_share".parse::<RewardMode>(), Ok(RewardMode::PotShare));
    }

    #[test]
    fn controlled_single_round_never_stalls_before_first_turn() {
        for (seats, controlled) in [(4, 3), (2, 0)] {
            let finished = roll(
                EnvConfig {
                    seats,
                    rounds: 1,
                    reward_mode: RewardMode::MatchWin,
                    controlled_seat: Some(controlled),
                    seed: 17,
                    num_threads: 1,
                },
                16,
                500,
            );
            assert!(finished > 0, "{seats} seats controlled {controlled}: no match finished");
        }
    }
}
