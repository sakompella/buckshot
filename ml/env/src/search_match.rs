//! Paired-seed-block matches against `buckshot-search`'s `BoundedV1` player.
//!
//! [`SearchMatchVec`] plays `num_blocks * seats` three-round matches in
//! parallel: for every seed block `b`, `policy_seat` rotates through every
//! table position (`0..seats`) over the exact same RNG stream `Rng::new(seed, b)`
//! while every other seat is played by `BoundedV1`.
//!
//! Matches are stepped through draws and engine turns on the configured thread
//! pool until every unfinished match needs a decision from its policy seat, so
//! Python can evaluate a whole batch in one forward pass with the GIL released.

use std::num::NonZero;

use buckshot_rules::view::{Heard, Observer, hear};
use buckshot_rules::{Config, GameEvent, Menu, Note, Phase, Request, RoundRules, Seat, State, Stepper, Table, request, start};
use buckshot_search::{BoundedV1, InfoSet, Limits, Pruning, Reload};
use rayon::ThreadPool;
use rayon::prelude::*;

use crate::action::{NUM_ACTIONS, decode_action, seat_at, write_legal_mask};
use crate::history::{HISTORY_DIM, HISTORY_LEN, History};
use crate::obs::{OBS_DIM, encode_obs};
use crate::rng::Rng;
use crate::sft::encode_position_line;
use crate::vec_env::{EnvError, MAX_SEATS};

/// Matches use three default rounds, matching `InfoSet::parse` and `sft.rs`.
const ROUNDS: usize = 3;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SearchMatchConfig {
    /// 2, 3 or 4.
    pub seats: u8,
    /// Decisions the engine looks ahead.
    pub depth: u32,
    /// Node budget per engine decision.
    pub budget: u64,
    /// 0 for `Reload::Static`; more deals that many reloads (two seats only).
    pub reload_samples: u32,
    /// `false` searches every root move accurately (matching `web/src/arena/engine.ts`);
    /// `true` proves non-best moves no better (`Pruning::On`).
    pub pruning: bool,
    pub seed: u64,
    /// 1 plays on the caller's thread, 0 on rayon's global pool, more on a pool
    /// of that many threads.
    pub num_threads: usize,
}

impl Default for SearchMatchConfig {
    fn default() -> Self {
        Self {
            seats: 2,
            depth: 7,
            budget: 2_000_000,
            reload_samples: 256,
            pruning: false,
            seed: 0,
            num_threads: 0,
        }
    }
}

/// One step's policy-facing outputs across all `num_matches = num_blocks * seats`.
#[derive(Clone, Debug, PartialEq)]
pub struct SearchStep {
    pub obs: Vec<f32>,
    pub action_masks: Vec<u8>,
    pub active: Vec<u8>,
}

/// Final outcomes and engine statistics across all `num_matches`.
#[derive(Clone, Debug, PartialEq)]
pub struct SearchResults {
    pub policy_seats: Vec<u8>,
    pub block_ids: Vec<i64>,
    pub match_shares: Vec<f32>,
    pub pot_shares: Vec<f32>,
    pub policy_round_wins: Vec<u32>,
    pub opponent_round_wins: Vec<u32>,
    pub engine_moves: Vec<u64>,
    pub engine_limited_moves: Vec<u64>,
    pub engine_nodes: Vec<u64>,
}

struct Shared {
    rules: Config,
    table: Table,
    seats: usize,
    searcher: BoundedV1<'static>,
    limits: Limits,
}

enum Threads {
    Caller,
    Global,
    Pool(ThreadPool),
}

struct MatchEnv {
    block_id: i64,
    policy_seat_pos: u8,
    policy_seat: Seat,
    state: State,
    stepper: Stepper,
    observer: Observer,
    history: History,
    logs: [Vec<Heard>; MAX_SEATS],
    rng: Rng,
    menu: Option<Menu>,
    obs: [f32; OBS_DIM],
    action_mask: [u8; NUM_ACTIONS],
    done: bool,
    match_share: f32,
    pot_share: f32,
    policy_round_wins: u32,
    opponent_round_wins: u32,
    engine_moves: u64,
    engine_limited_moves: u64,
    engine_nodes: u64,
}

impl MatchEnv {
    fn new(rules: &Config, table: Table, block_id: usize, policy_seat_pos: usize, seed: u64) -> Self {
        Self {
            block_id: i64::try_from(block_id).unwrap_or(i64::MAX),
            policy_seat_pos: u8::try_from(policy_seat_pos).unwrap_or(u8::MAX),
            policy_seat: seat_at(table, policy_seat_pos).expect("valid seat position"),
            state: start(rules).state,
            stepper: Stepper::default(),
            observer: Observer::new(table),
            history: History::default(),
            logs: Default::default(),
            rng: Rng::new(seed, block_id as u64),
            menu: None,
            obs: [0.0; OBS_DIM],
            action_mask: [0; NUM_ACTIONS],
            done: false,
            match_share: 0.0,
            pot_share: 0.0,
            policy_round_wins: 0,
            opponent_round_wins: 0,
            engine_moves: 0,
            engine_limited_moves: 0,
            engine_nodes: 0,
        }
    }

    fn reset(&mut self, shared: &Shared, env: usize, seed: u64) -> Result<(), EnvError> {
        let block = u64::try_from(self.block_id).unwrap_or(0);
        self.rng = Rng::new(seed, block);
        let started = start(&shared.rules);
        self.state = started.state;
        self.stepper = Stepper::default();
        self.observer.reset();
        self.observer.observe(started.notes.as_slice());
        self.history.reset();
        self.history.observe(started.notes.as_slice());
        for log in &mut self.logs {
            log.clear();
        }
        for seat in shared.table.seats().iter() {
            self.logs[seat.index()].extend(hear(started.notes.as_slice(), seat));
        }
        self.menu = None;
        self.obs = [0.0; OBS_DIM];
        self.action_mask = [0; NUM_ACTIONS];
        self.done = false;
        self.match_share = 0.0;
        self.pot_share = 0.0;
        self.policy_round_wins = 0;
        self.opponent_round_wins = 0;
        self.engine_moves = 0;
        self.engine_limited_moves = 0;
        self.engine_nodes = 0;
        self.advance(shared, env)
    }

    fn answer(&mut self, shared: &Shared, env: usize, n: u32) -> Result<(), EnvError> {
        if !self.stepper.answer(&shared.rules, &mut self.state, n) {
            return Err(EnvError::Stuck(env));
        }
        if self.stepper.overflowed() {
            return Err(EnvError::NotesOverflowed(env));
        }
        let notes = self.stepper.notes();
        self.observer.observe(notes);
        self.history.observe(notes);
        for seat in shared.table.seats().iter() {
            self.logs[seat.index()].extend(hear(notes, seat));
        }
        for note in notes {
            if let Note::Shown(GameEvent::RoundWon { seat: winner, .. }) = *note {
                if winner == self.policy_seat {
                    self.policy_round_wins += 1;
                } else {
                    self.opponent_round_wins += 1;
                }
            }
        }
        Ok(())
    }

    fn engine_choice(&mut self, shared: &Shared, seat: Seat, menu: &Menu) -> Result<u32, EnvError> {
        if menu.len() <= 1 {
            return Ok(0);
        }
        let view = self.observer.view(&shared.rules, &self.state, seat);
        let line = encode_position_line(shared.table, true, seat, &view.board, &self.logs[seat.index()]);
        let refused = |reason: String| EnvError::Search(format!("{reason} at position {line:?}"));
        let info = InfoSet::parse(&line).map_err(|error| refused(error.to_string()))?;
        let analysed = shared
            .searcher
            .analyse(&info, shared.limits, None)
            .map_err(|refusal| refused(refusal.to_string()))?;
        let best = analysed
            .lines
            .iter()
            .find(|scored| scored.index == analysed.best)
            .ok_or_else(|| refused(format!("no line for the best move {}", analysed.best)))?;
        let choice = menu
            .find(best.r#move)
            .and_then(|at| u32::try_from(at).ok())
            .ok_or_else(|| refused(format!("the best move {:?} is not on the menu", best.r#move)))?;
        self.engine_moves += 1;
        self.engine_limited_moves += u64::from(analysed.limited);
        self.engine_nodes += analysed.nodes;
        Ok(choice)
    }

    fn conclude(&mut self, shared: &Shared) {
        let cash = |seat| self.state.players.get(seat).map_or(0, |record| record.cash);
        let seats = shared.table.seats();
        let best = seats.iter().map(cash).max().unwrap_or(0);
        let winners = seats.iter().filter(|seat| cash(*seat) == best).count();
        let my_cash = cash(self.policy_seat);
        #[expect(clippy::cast_precision_loss, reason = "at most four winners")]
        {
            self.match_share = if my_cash == best { 1.0 / winners as f32 } else { 0.0 };
        }
        let total: u64 = seats.iter().map(|seat| u64::from(cash(seat))).sum();
        #[expect(clippy::cast_precision_loss, reason = "cash fits f32 well enough for a share")]
        {
            self.pot_share = if total == 0 {
                1.0 / shared.seats as f32
            } else {
                u64::from(my_cash) as f32 / total as f32
            };
        }
    }

    fn advance(&mut self, shared: &Shared, env: usize) -> Result<(), EnvError> {
        loop {
            match self.state.phase {
                Phase::Ended => {
                    self.conclude(shared);
                    self.done = true;
                    self.menu = None;
                    self.obs.fill(0.0);
                    self.action_mask.fill(0);
                    return Ok(());
                }
                Phase::Idle { seat } if seat == self.policy_seat => {
                    let view = self.observer.view(&shared.rules, &self.state, seat);
                    write_legal_mask(&view, &mut self.action_mask);
                    encode_obs(&view, &mut self.obs);
                    self.menu = view.menu;
                    if self.menu.is_none() {
                        return Err(EnvError::Stuck(env));
                    }
                    return Ok(());
                }
                Phase::Idle { seat } => {
                    let Request::Choose(menu) = request(&shared.rules, &self.state) else {
                        return Err(EnvError::Stuck(env));
                    };
                    let choice = self.engine_choice(shared, seat, &menu)?;
                    if let Some(chosen) = menu.clamped(choice) {
                        self.history.record(seat, chosen.to_move());
                    }
                    self.answer(shared, env, choice)?;
                }
                _ => {
                    let Some((_, range)) = Stepper::draw(&shared.rules, &self.state) else {
                        return Err(EnvError::Stuck(env));
                    };
                    let n = self.rng.below(range.extra.saturating_add(2));
                    self.answer(shared, env, n)?;
                }
            }
        }
    }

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
        let mv = decode_action(shared.table, self.policy_seat, index).ok_or_else(|| illegal.clone())?;
        let found = self.menu.as_ref().and_then(|menu| menu.find(mv)).ok_or_else(|| illegal.clone())?;
        u32::try_from(found).map_err(|_| illegal)
    }

    fn step(&mut self, shared: &Shared, env: usize, choice: u32) -> Result<(), EnvError> {
        if self.done {
            return Ok(());
        }
        if let Some(chosen) = self.menu.as_ref().and_then(|menu| menu.clamped(choice)) {
            self.history.record(self.policy_seat, chosen.to_move());
        }
        self.answer(shared, env, choice)?;
        self.advance(shared, env)
    }
}

/// A vector of paired-seed-block matches against `buckshot-search`'s `BoundedV1` engine.
pub struct SearchMatchVec {
    shared: Shared,
    threads: Threads,
    num_blocks: usize,
    envs: Vec<MatchEnv>,
    choices: Vec<u32>,
}

impl SearchMatchVec {
    /// Creates `num_blocks * seats` matches; call [`SearchMatchVec::reset`] before stepping.
    ///
    /// # Errors
    ///
    /// [`EnvError::Config`] for invalid config values or a thread pool that cannot start.
    pub fn new(num_blocks: usize, config: SearchMatchConfig) -> Result<Self, EnvError> {
        let invalid = |reason: String| Err(EnvError::Config(reason));
        if num_blocks == 0 {
            return invalid("num_blocks must be at least 1".to_owned());
        }
        let Some(table) = Table::of_seats(u64::from(config.seats)) else {
            return invalid(format!("seats must be 2, 3 or 4, not {}", config.seats));
        };
        if config.depth == 0 {
            return invalid("depth must be at least 1".to_owned());
        }
        if config.budget == 0 {
            return invalid("budget must be at least 1".to_owned());
        }
        let reload = match NonZero::new(config.reload_samples) {
            None => Reload::Static,
            Some(_) if table != Table::TwoSeats => {
                return invalid(format!("reload_samples > 0 deals reloads at two seats only, not {}", config.seats));
            }
            Some(count) => Reload::Sampled { count },
        };
        let rules = Config::new(table, &[RoundRules::default_round(); ROUNDS]).map_err(|error| EnvError::Config(error.to_string()))?;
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
        let seats = table.seats().len();
        let mut envs = Vec::with_capacity(num_blocks * seats);
        for block in 0..num_blocks {
            for pos in 0..seats {
                envs.push(MatchEnv::new(&rules, table, block, pos, config.seed));
            }
        }
        let num_matches = envs.len();
        Ok(Self {
            shared: Shared {
                rules,
                table,
                seats,
                searcher: BoundedV1 {
                    reload,
                    pruning: if config.pruning { Pruning::On } else { Pruning::Off },
                    pool: None,
                },
                limits: Limits {
                    depth: config.depth,
                    budget: config.budget,
                },
            },
            threads,
            num_blocks,
            envs,
            choices: vec![0; num_matches],
        })
    }

    #[must_use]
    pub fn num_matches(&self) -> usize {
        self.envs.len()
    }

    #[must_use]
    pub const fn num_blocks(&self) -> usize {
        self.num_blocks
    }

    #[must_use]
    pub fn remaining(&self) -> usize {
        self.envs.iter().filter(|env| !env.done).count()
    }

    fn each(&mut self, run: impl Fn(&Shared, usize, &mut MatchEnv, u32) -> Result<(), EnvError> + Sync) -> Result<(), EnvError> {
        let shared = &self.shared;
        let step_one = |(idx, (env, choice)): (usize, (&mut MatchEnv, &u32))| run(shared, idx, env, *choice);
        match &self.threads {
            Threads::Caller => self.envs.iter_mut().zip(&self.choices).enumerate().try_for_each(step_one),
            Threads::Global => self
                .envs
                .par_iter_mut()
                .zip(self.choices.par_iter())
                .enumerate()
                .try_for_each(step_one),
            Threads::Pool(pool) => pool.install(|| {
                self.envs
                    .par_iter_mut()
                    .zip(self.choices.par_iter())
                    .enumerate()
                    .try_for_each(step_one)
            }),
        }
    }

    fn snapshot(&self) -> SearchStep {
        let n = self.envs.len();
        let mut obs = Vec::with_capacity(n * OBS_DIM);
        let mut action_masks = Vec::with_capacity(n * NUM_ACTIONS);
        let mut active = Vec::with_capacity(n);
        for env in &self.envs {
            obs.extend_from_slice(&env.obs);
            action_masks.extend_from_slice(&env.action_mask);
            active.push(u8::from(!env.done));
        }
        SearchStep { obs, action_masks, active }
    }

    /// Starts fresh matches from `seed` and advances to the first policy turn
    /// of every match (or completion if a match finishes before the policy acts).
    ///
    /// # Errors
    ///
    /// [`EnvError::Search`], [`EnvError::Stuck`] or [`EnvError::NotesOverflowed`].
    pub fn reset(&mut self, seed: u64) -> Result<SearchStep, EnvError> {
        self.each(|shared, idx, env, _| env.reset(shared, idx, seed))?;
        Ok(self.snapshot())
    }

    /// Plays `actions[i]` for every unfinished match `i` (ignored where `active[i] == 0`)
    /// and advances through draws and engine turns to the next policy turn.
    ///
    /// # Errors
    ///
    /// Refuses before any match mutates for wrong length or out-of-range/illegal
    /// action on an unfinished match.
    pub fn step(&mut self, actions: &[i64]) -> Result<SearchStep, EnvError> {
        if actions.len() != self.envs.len() {
            return Err(EnvError::Buffer {
                name: "actions",
                expected: self.envs.len(),
                got: actions.len(),
            });
        }
        for (idx, (env, action)) in self.envs.iter().zip(actions).enumerate() {
            self.choices[idx] = if env.done { 0 } else { env.choice(&self.shared, idx, *action)? };
        }
        self.each(|shared, idx, env, choice| env.step(shared, idx, choice))?;
        Ok(self.snapshot())
    }

    /// Each match's history (see [`crate::history`]) for its policy seat,
    /// `num_matches * HISTORY_LEN * HISTORY_DIM` long, zeros for a finished match.
    #[must_use]
    pub fn history(&self) -> Vec<f32> {
        const SIZE: usize = HISTORY_LEN * HISTORY_DIM;
        let mut out = vec![0.0; self.envs.len() * SIZE];
        for (env, chunk) in self.envs.iter().zip(out.as_chunks_mut::<SIZE>().0) {
            if !env.done {
                env.history.encode(self.shared.table, env.policy_seat, chunk);
            }
        }
        out
    }

    /// Match outcomes and engine diagnostics collected so far.
    #[must_use]
    pub fn results(&self) -> SearchResults {
        SearchResults {
            policy_seats: self.envs.iter().map(|env| env.policy_seat_pos).collect(),
            block_ids: self.envs.iter().map(|env| env.block_id).collect(),
            match_shares: self.envs.iter().map(|env| env.match_share).collect(),
            pot_shares: self.envs.iter().map(|env| env.pot_share).collect(),
            policy_round_wins: self.envs.iter().map(|env| env.policy_round_wins).collect(),
            opponent_round_wins: self.envs.iter().map(|env| env.opponent_round_wins).collect(),
            engine_moves: self.envs.iter().map(|env| env.engine_moves).collect(),
            engine_limited_moves: self.envs.iter().map(|env| env.engine_limited_moves).collect(),
            engine_nodes: self.envs.iter().map(|env| env.engine_nodes).collect(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{SearchMatchConfig, SearchMatchVec};
    use crate::action::NUM_ACTIONS;
    use crate::history::{HISTORY_DIM, HISTORY_LEN};
    use crate::obs::OBS_DIM;
    use crate::rng::Rng;
    use crate::vec_env::EnvError;

    fn pick_actions(masks: &[u8], active: &[u8], rng: &mut Rng) -> Vec<i64> {
        masks
            .chunks(NUM_ACTIONS)
            .zip(active)
            .map(|(mask, is_active)| {
                if *is_active == 0 {
                    return 0;
                }
                let legal: Vec<usize> = (0..NUM_ACTIONS).filter(|action| mask[*action] == 1).collect();
                let idx = usize::try_from(rng.below(u32::try_from(legal.len()).unwrap())).unwrap();
                i64::try_from(legal[idx]).unwrap()
            })
            .collect()
    }

    #[test]
    fn paired_blocks_run_deterministically_and_sum_cleanly() {
        let play = |seats: u8, reload_samples: u32, num_threads: usize| {
            let config = SearchMatchConfig {
                seats,
                depth: 2,
                budget: 2_000,
                reload_samples,
                pruning: false,
                seed: 7,
                num_threads,
            };
            let mut vec = SearchMatchVec::new(2, config).unwrap();
            assert_eq!(vec.num_blocks(), 2);
            assert_eq!(vec.num_matches(), 2 * usize::from(seats));
            let mut step = vec.reset(7).unwrap();
            let mut rng = Rng::new(19, 0);
            let mut turns = 0;
            while vec.remaining() > 0 {
                let history = vec.history();
                assert_eq!(history.len(), vec.num_matches() * HISTORY_LEN * HISTORY_DIM);
                assert!(history.iter().all(|x| (0.0..=1.0).contains(x)));
                turns = turns.max(history.chunks(HISTORY_DIM).filter(|token| token[0] > 0.0).count());
                assert_eq!(step.obs.len(), vec.num_matches() * OBS_DIM);
                assert_eq!(step.action_masks.len(), vec.num_matches() * NUM_ACTIONS);
                assert!(step.obs.iter().all(|x| x.is_finite() && (0.0..=1.0).contains(x)));
                let actions = pick_actions(&step.action_masks, &step.active, &mut rng);
                step = vec.step(&actions).unwrap();
            }
            assert!(step.active.iter().all(|a| *a == 0));
            assert!(turns > vec.num_matches(), "the policy's histories grew");
            assert!(vec.history().iter().all(|x| *x == 0.0), "finished matches have no history");
            vec.results()
        };

        let one = play(2, 0, 1);
        let four = play(2, 0, 4);
        assert_eq!(one, four, "thread count must not alter outcomes");
        assert_eq!(one.block_ids, vec![0, 0, 1, 1]);
        assert_eq!(one.policy_seats, vec![0, 1, 0, 1]);
        for i in 0..4 {
            assert_eq!(one.policy_round_wins[i] + one.opponent_round_wins[i], 3);
            assert!((0.0..=1.0).contains(&one.match_shares[i]));
            assert!((0.0..=1.0).contains(&one.pot_shares[i]));
            assert!(one.engine_moves[i] > 0);
        }

        let sampled = play(2, 2, 1);
        assert_eq!(sampled.block_ids, vec![0, 0, 1, 1]);

        let three = play(3, 0, 0);
        assert_eq!(three.block_ids, vec![0, 0, 0, 1, 1, 1]);
        assert_eq!(three.policy_seats, vec![0, 1, 2, 0, 1, 2]);
        for i in 0..6 {
            assert_eq!(three.policy_round_wins[i] + three.opponent_round_wins[i], 3);
        }
    }

    #[test]
    fn invalid_configs_and_actions_are_refused() {
        let base = SearchMatchConfig {
            depth: 2,
            budget: 2_000,
            reload_samples: 0,
            num_threads: 1,
            ..SearchMatchConfig::default()
        };
        assert!(matches!(SearchMatchVec::new(0, base), Err(EnvError::Config(_))));
        for bad in [
            SearchMatchConfig { seats: 5, ..base },
            SearchMatchConfig {
                seats: 3,
                reload_samples: 4,
                ..base
            },
            SearchMatchConfig { depth: 0, ..base },
            SearchMatchConfig { budget: 0, ..base },
        ] {
            assert!(matches!(SearchMatchVec::new(1, bad), Err(EnvError::Config(_))), "{bad:?}");
        }

        let mut vec = SearchMatchVec::new(1, base).unwrap();
        let step = vec.reset(0).unwrap();
        let illegal = i64::try_from(step.action_masks[..NUM_ACTIONS].iter().position(|m| *m == 0).unwrap()).unwrap();
        assert!(matches!(vec.step(&[illegal, 0]), Err(EnvError::IllegalAction { env: 0, .. })));
        assert!(matches!(vec.step(&[0]), Err(EnvError::Buffer { name: "actions", .. })));
        assert!(matches!(vec.step(&[99, 0]), Err(EnvError::ActionOutOfRange { env: 0, action: 99 })));
    }
}
