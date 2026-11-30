//! The Python module `buckshot_rl._native`: [`buckshot_env::VecEnv`] over
//! NumPy buffers the caller allocates once. Every call checks each buffer's
//! dtype, shape and C order, then fills it in place with the GIL released.
//! [`generate_sft_dataset`] returns the search-labelled decisions of
//! [`buckshot_env::sft`] as new arrays. `history_into` and `history` write
//! the turn histories of [`buckshot_env::history`], and `NativePlayMatch` is
//! one match for a person against bots, its views as Python data.

use buckshot_env::{
    ACTION_NAMES, EnvConfig, EnvError, HISTORY_DIM, HISTORY_LEN, MAX_SEATS, NUM_ACTIONS, OBS_DIM, Outputs, PRIV_OBS_DIM, RewardMode,
    SearchMatchConfig, SearchMatchVec, SearchStep, SftConfig, VecEnv,
};
use numpy::{
    PyArray1, PyArray2, PyArray3, PyArrayMethods, PyReadonlyArray1, PyReadwriteArray1, PyReadwriteArray2, PyReadwriteArray3,
    PyUntypedArray, PyUntypedArrayMethods,
};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;

fn value_error(error: &EnvError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

/// Checks a buffer's shape and C order.
fn check(name: &str, array: &Bound<'_, PyUntypedArray>, shape: &[usize]) -> PyResult<()> {
    if array.shape() != shape {
        return Err(PyValueError::new_err(format!(
            "{name} has shape {:?}, expected {shape:?}",
            array.shape()
        )));
    }
    if !array.is_c_contiguous() {
        return Err(PyValueError::new_err(format!("{name} is not C-contiguous")));
    }
    Ok(())
}

/// A vector of Buckshot matches stepped into caller-owned NumPy buffers.
///
/// Buffers, for `n = num_envs`: `obs` float32 `(n, OBS_DIM)`, `action_masks`
/// uint8 `(n, NUM_ACTIONS)`, `priv_obs` float32 `(n, PRIV_OBS_DIM)`,
/// `rewards` float32 `(n,)`, `seat_rewards` float32 `(n, 4)`, `terminals`,
/// `truncations` and `acting_seats` uint8 `(n,)`; `actions` int64 `(n,)`.
/// See `buckshot_rl.BuckshotVecEnv` for what each holds.
#[pyclass(module = "buckshot_rl._native")]
struct NativeVecEnv {
    env: VecEnv,
}

/// The buffers of one call, borrowed from NumPy.
struct Buffers<'py> {
    obs: PyReadwriteArray2<'py, f32>,
    action_masks: PyReadwriteArray2<'py, u8>,
    priv_obs: PyReadwriteArray2<'py, f32>,
    rewards: PyReadwriteArray1<'py, f32>,
    seat_rewards: PyReadwriteArray2<'py, f32>,
    terminals: PyReadwriteArray1<'py, u8>,
    truncations: PyReadwriteArray1<'py, u8>,
    acting_seats: PyReadwriteArray1<'py, u8>,
}

impl Buffers<'_> {
    /// Checks every buffer, then runs `with` on their slices without the GIL.
    fn run(mut self, py: Python<'_>, n: usize, with: impl FnOnce(&mut Outputs<'_>) -> Result<(), EnvError> + Send) -> PyResult<()> {
        check("obs", self.obs.as_untyped(), &[n, OBS_DIM])?;
        check("action_masks", self.action_masks.as_untyped(), &[n, NUM_ACTIONS])?;
        check("priv_obs", self.priv_obs.as_untyped(), &[n, PRIV_OBS_DIM])?;
        check("rewards", self.rewards.as_untyped(), &[n])?;
        check("seat_rewards", self.seat_rewards.as_untyped(), &[n, MAX_SEATS])?;
        check("terminals", self.terminals.as_untyped(), &[n])?;
        check("truncations", self.truncations.as_untyped(), &[n])?;
        check("acting_seats", self.acting_seats.as_untyped(), &[n])?;
        let mut outputs = Outputs {
            obs: self.obs.as_slice_mut()?,
            action_masks: self.action_masks.as_slice_mut()?,
            priv_obs: self.priv_obs.as_slice_mut()?,
            rewards: self.rewards.as_slice_mut()?,
            seat_rewards: self.seat_rewards.as_slice_mut()?,
            terminals: self.terminals.as_slice_mut()?,
            truncations: self.truncations.as_slice_mut()?,
            acting_seats: self.acting_seats.as_slice_mut()?,
        };
        py.detach(|| with(&mut outputs)).map_err(|error| value_error(&error))
    }
}

#[pymethods]
impl NativeVecEnv {
    #[new]
    #[pyo3(signature = (num_envs, seats = 2, rounds = 3, reward_mode = "match_win", controlled_seat = None, seed = 0, num_threads = 1))]
    fn new(
        num_envs: usize,
        seats: u8,
        rounds: u8,
        reward_mode: &str,
        controlled_seat: Option<u8>,
        seed: u64,
        num_threads: usize,
    ) -> PyResult<Self> {
        let config = EnvConfig {
            seats,
            rounds,
            reward_mode: reward_mode.parse::<RewardMode>().map_err(|error| value_error(&error))?,
            controlled_seat,
            seed,
            num_threads,
        };
        let env = VecEnv::new(num_envs, config).map_err(|error| value_error(&error))?;
        Ok(Self { env })
    }

    #[getter]
    fn num_envs(&self) -> usize {
        self.env.num_envs()
    }

    /// Starts a new match in every environment and writes its first decision.
    #[expect(clippy::too_many_arguments, reason = "one argument per NumPy buffer")]
    #[pyo3(signature = (seed, obs, action_masks, priv_obs, rewards, seat_rewards, terminals, truncations, acting_seats))]
    fn reset_into<'py>(
        &mut self,
        py: Python<'py>,
        seed: u64,
        obs: PyReadwriteArray2<'py, f32>,
        action_masks: PyReadwriteArray2<'py, u8>,
        priv_obs: PyReadwriteArray2<'py, f32>,
        rewards: PyReadwriteArray1<'py, f32>,
        seat_rewards: PyReadwriteArray2<'py, f32>,
        terminals: PyReadwriteArray1<'py, u8>,
        truncations: PyReadwriteArray1<'py, u8>,
        acting_seats: PyReadwriteArray1<'py, u8>,
    ) -> PyResult<()> {
        let buffers = Buffers {
            obs,
            action_masks,
            priv_obs,
            rewards,
            seat_rewards,
            terminals,
            truncations,
            acting_seats,
        };
        let n = self.env.num_envs();
        let env = &mut self.env;
        buffers.run(py, n, |outputs| env.reset_into(seed, outputs))
    }

    /// Plays one action per environment and writes the next decisions.
    /// Raises `ValueError` for an action out of range or off the actor's
    /// menu, before anything is played.
    #[expect(clippy::too_many_arguments, reason = "one argument per NumPy buffer")]
    #[expect(clippy::needless_pass_by_value, reason = "PyO3 extracts the readonly borrow by value")]
    #[pyo3(signature = (actions, obs, action_masks, priv_obs, rewards, seat_rewards, terminals, truncations, acting_seats))]
    fn step_into<'py>(
        &mut self,
        py: Python<'py>,
        actions: PyReadonlyArray1<'py, i64>,
        obs: PyReadwriteArray2<'py, f32>,
        action_masks: PyReadwriteArray2<'py, u8>,
        priv_obs: PyReadwriteArray2<'py, f32>,
        rewards: PyReadwriteArray1<'py, f32>,
        seat_rewards: PyReadwriteArray2<'py, f32>,
        terminals: PyReadwriteArray1<'py, u8>,
        truncations: PyReadwriteArray1<'py, u8>,
        acting_seats: PyReadwriteArray1<'py, u8>,
    ) -> PyResult<()> {
        let n = self.env.num_envs();
        check("actions", actions.as_untyped(), &[n])?;
        let actions = actions.as_slice()?;
        let buffers = Buffers {
            obs,
            action_masks,
            priv_obs,
            rewards,
            seat_rewards,
            terminals,
            truncations,
            acting_seats,
        };
        let env = &mut self.env;
        buffers.run(py, n, |outputs| env.step_into(actions, outputs))
    }

    /// Writes each environment's turn history for its acting seat into
    /// `history`, float32 `(num_envs, HISTORY_LEN, HISTORY_DIM)`: call it
    /// after `reset_into` or `step_into`.
    fn history_into<'py>(&self, py: Python<'py>, mut history: PyReadwriteArray3<'py, f32>) -> PyResult<()> {
        check("history", history.as_untyped(), &[self.env.num_envs(), HISTORY_LEN, HISTORY_DIM])?;
        let out = history.as_slice_mut()?;
        let env = &self.env;
        py.detach(|| env.history_into(out)).map_err(|error| value_error(&error))
    }

    /// The `(obs, action_masks, priv_obs, rewards, seat_rewards, terminals,
    /// truncations, acting_seats)` buffers for this vector, freshly allocated.
    #[expect(clippy::type_complexity, reason = "one array per buffer, as Python receives them")]
    fn allocate<'py>(
        &self,
        py: Python<'py>,
    ) -> (
        Bound<'py, PyArray2<f32>>,
        Bound<'py, PyArray2<u8>>,
        Bound<'py, PyArray2<f32>>,
        Bound<'py, PyArray1<f32>>,
        Bound<'py, PyArray2<f32>>,
        Bound<'py, PyArray1<u8>>,
        Bound<'py, PyArray1<u8>>,
        Bound<'py, PyArray1<u8>>,
    ) {
        let n = self.env.num_envs();
        (
            PyArray2::zeros(py, [n, OBS_DIM], false),
            PyArray2::zeros(py, [n, NUM_ACTIONS], false),
            PyArray2::zeros(py, [n, PRIV_OBS_DIM], false),
            PyArray1::zeros(py, n, false),
            PyArray2::zeros(py, [n, MAX_SEATS], false),
            PyArray1::zeros(py, n, false),
            PyArray1::zeros(py, n, false),
            PyArray1::zeros(py, n, false),
        )
    }
}

/// `num_samples` decisions labelled by the minimax search, generated with
/// the GIL released (see `buckshot_env::sft`): a dict of `obs` float32
/// `(n, OBS_DIM)`, `action_masks` uint8 `(n, NUM_ACTIONS)`, `priv_obs`
/// float32 `(n, PRIV_OBS_DIM)`, `best_actions` int64 `(n,)`, `move_scores`
/// float32 `(n, NUM_ACTIONS)` (`-1` off the menu) and `best_values` float32
/// `(n,)`, and with `with_history` `history` float32
/// `(n, HISTORY_LEN, HISTORY_DIM)`. Raises `ValueError` for a config out of range.
#[pyfunction]
#[pyo3(signature = (
    num_samples,
    seats = 2,
    depth = 5,
    budget = 50_000,
    reload_samples = 0,
    pruning = false,
    expert_play_prob = 0.5,
    explore_temp = 0.0,
    skip_forced = true,
    seed = 0,
    num_threads = 0,
    with_history = false,
))]
#[expect(clippy::too_many_arguments, reason = "one keyword per SftConfig field")]
fn generate_sft_dataset(
    py: Python<'_>,
    num_samples: usize,
    seats: u8,
    depth: u32,
    budget: u64,
    reload_samples: u32,
    pruning: bool,
    expert_play_prob: f32,
    explore_temp: f32,
    skip_forced: bool,
    seed: u64,
    num_threads: usize,
    with_history: bool,
) -> PyResult<Bound<'_, PyDict>> {
    let config = SftConfig {
        seats,
        depth,
        budget,
        reload_samples,
        pruning,
        expert_play_prob,
        explore_temp,
        skip_forced,
        with_history,
        seed,
        num_threads,
    };
    let data = py
        .detach(|| buckshot_env::generate_sft_dataset(num_samples, config))
        .map_err(|error| value_error(&error))?;
    let n = data.len;
    let dict = PyDict::new(py);
    dict.set_item("obs", PyArray1::from_vec(py, data.obs).reshape([n, OBS_DIM])?)?;
    dict.set_item("action_masks", PyArray1::from_vec(py, data.action_masks).reshape([n, NUM_ACTIONS])?)?;
    dict.set_item("priv_obs", PyArray1::from_vec(py, data.priv_obs).reshape([n, PRIV_OBS_DIM])?)?;
    dict.set_item("best_actions", PyArray1::from_vec(py, data.best_actions))?;
    dict.set_item("move_scores", PyArray1::from_vec(py, data.move_scores).reshape([n, NUM_ACTIONS])?)?;
    dict.set_item("best_values", PyArray1::from_vec(py, data.best_values))?;
    if with_history {
        dict.set_item(
            "history",
            PyArray1::from_vec(py, data.history).reshape([n, HISTORY_LEN, HISTORY_DIM])?,
        )?;
    }
    Ok(dict)
}

type StepArrays<'py> = (Bound<'py, PyArray2<f32>>, Bound<'py, PyArray2<u8>>, Bound<'py, PyArray1<u8>>);

fn step_arrays(py: Python<'_>, n: usize, step: SearchStep) -> PyResult<StepArrays<'_>> {
    Ok((
        PyArray1::from_vec(py, step.obs).reshape([n, OBS_DIM])?,
        PyArray1::from_vec(py, step.action_masks).reshape([n, NUM_ACTIONS])?,
        PyArray1::from_vec(py, step.active),
    ))
}

/// Paired-seed-block matches against `buckshot-search`'s `BoundedV1` engine.
#[pyclass(module = "buckshot_rl._native")]
struct NativeSearchMatchVec {
    vec: SearchMatchVec,
    default_seed: u64,
}

#[pymethods]
impl NativeSearchMatchVec {
    #[new]
    #[pyo3(signature = (
        num_blocks,
        seats = 2,
        depth = 7,
        budget = 2_000_000,
        reload_samples = 256,
        pruning = false,
        seed = 0,
        num_threads = 0,
    ))]
    #[expect(clippy::too_many_arguments, reason = "one keyword per SearchMatchConfig field")]
    fn new(
        num_blocks: usize,
        seats: u8,
        depth: u32,
        budget: u64,
        reload_samples: u32,
        pruning: bool,
        seed: u64,
        num_threads: usize,
    ) -> PyResult<Self> {
        let config = SearchMatchConfig {
            seats,
            depth,
            budget,
            reload_samples,
            pruning,
            seed,
            num_threads,
        };
        let vec = SearchMatchVec::new(num_blocks, config).map_err(|error| value_error(&error))?;
        Ok(Self { vec, default_seed: seed })
    }

    #[getter]
    fn num_matches(&self) -> usize {
        self.vec.num_matches()
    }

    #[getter]
    fn num_blocks(&self) -> usize {
        self.vec.num_blocks()
    }

    #[getter]
    fn remaining(&self) -> usize {
        self.vec.remaining()
    }

    #[pyo3(signature = (seed = None))]
    fn reset<'py>(&mut self, py: Python<'py>, seed: Option<u64>) -> PyResult<StepArrays<'py>> {
        let s = seed.unwrap_or(self.default_seed);
        let n = self.vec.num_matches();
        let vec = &mut self.vec;
        let step = py.detach(|| vec.reset(s)).map_err(|error| value_error(&error))?;
        step_arrays(py, n, step)
    }

    #[expect(clippy::needless_pass_by_value, reason = "PyO3 extracts the readonly borrow by value")]
    fn step<'py>(&mut self, py: Python<'py>, actions: PyReadonlyArray1<'py, i64>) -> PyResult<StepArrays<'py>> {
        let n = self.vec.num_matches();
        check("actions", actions.as_untyped(), &[n])?;
        let slice = actions.as_slice()?;
        let vec = &mut self.vec;
        let step = py.detach(|| vec.step(slice)).map_err(|error| value_error(&error))?;
        step_arrays(py, n, step)
    }

    /// Each match's turn history for its policy seat, float32
    /// `(num_matches, HISTORY_LEN, HISTORY_DIM)`, zeros for a finished match.
    fn history<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyArray3<f32>>> {
        let n = self.vec.num_matches();
        let vec = &self.vec;
        let history = py.detach(|| vec.history());
        PyArray1::from_vec(py, history).reshape([n, HISTORY_LEN, HISTORY_DIM])
    }

    fn results<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let out = self.vec.results();
        let dict = PyDict::new(py);
        dict.set_item("policy_seats", PyArray1::from_vec(py, out.policy_seats))?;
        dict.set_item("block_ids", PyArray1::from_vec(py, out.block_ids))?;
        dict.set_item("match_shares", PyArray1::from_vec(py, out.match_shares))?;
        dict.set_item("pot_shares", PyArray1::from_vec(py, out.pot_shares))?;
        dict.set_item("policy_round_wins", PyArray1::from_vec(py, out.policy_round_wins))?;
        dict.set_item("opponent_round_wins", PyArray1::from_vec(py, out.opponent_round_wins))?;
        dict.set_item("engine_moves", PyArray1::from_vec(py, out.engine_moves))?;
        dict.set_item("engine_limited_moves", PyArray1::from_vec(py, out.engine_limited_moves))?;
        dict.set_item("engine_nodes", PyArray1::from_vec(py, out.engine_nodes))?;
        Ok(dict)
    }
}

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("OBS_DIM", OBS_DIM)?;
    m.add("PRIV_OBS_DIM", PRIV_OBS_DIM)?;
    m.add("NUM_ACTIONS", NUM_ACTIONS)?;
    m.add("MAX_SEATS", MAX_SEATS)?;
    m.add("HISTORY_LEN", HISTORY_LEN)?;
    m.add("HISTORY_DIM", HISTORY_DIM)?;
    m.add("ACTION_NAMES", ACTION_NAMES.to_vec())?;
    m.add_class::<NativeVecEnv>()?;
    m.add_class::<NativeSearchMatchVec>()?;
    m.add_class::<NativePlayMatch>()?;
    m.add_function(wrap_pyfunction!(generate_sft_dataset, m)?)?;
    Ok(())
}

use buckshot_env::{PlayConfig, PlayError, PlayMatch};

type ActorInputs<'py> = (Bound<'py, PyArray1<f32>>, Bound<'py, PyArray1<u8>>, Bound<'py, PyArray1<f32>>);

fn play_error(error: &PlayError) -> PyErr {
    PyValueError::new_err(error.to_string())
}

/// `value` as Python data, through JSON.
fn to_py<'py>(py: Python<'py>, value: &impl serde::Serialize) -> PyResult<Bound<'py, PyAny>> {
    let text = serde_json::to_string(value).map_err(|error| PyValueError::new_err(error.to_string()))?;
    py.import("json")?.call_method1("loads", (text,))
}

/// One match for a person against bots (see `buckshot_env::play`). Seats
/// are table positions; the caller plays every seat's moves, the human's and
/// the bots', with `step_action`.
#[pyclass(module = "buckshot_rl._native")]
struct NativePlayMatch {
    game: PlayMatch,
}

#[pymethods]
impl NativePlayMatch {
    #[new]
    #[pyo3(signature = (seats = 2, rounds = 3, human_seat = 0, seed = 0))]
    fn new(seats: u8, rounds: u8, human_seat: u8, seed: u64) -> PyResult<Self> {
        let config = PlayConfig {
            seats,
            rounds,
            human_seat,
            seed,
        };
        let game = PlayMatch::new(config).map_err(|error| play_error(&error))?;
        Ok(Self { game })
    }

    #[getter]
    fn seats(&self) -> usize {
        self.game.seats()
    }

    #[getter]
    fn rounds(&self) -> u32 {
        self.game.rounds()
    }

    #[getter]
    fn human_seat(&self) -> usize {
        self.game.human_seat()
    }

    /// The table position whose move it is, `None` once the match is over.
    #[getter]
    fn actor(&self) -> Option<usize> {
        self.game.actor()
    }

    #[getter]
    fn match_over(&self) -> bool {
        self.game.match_over()
    }

    /// Plays `action` for the acting seat and returns the log lines it added.
    /// Raises `ValueError` for an action off the actor's menu or a finished match.
    fn step_action<'py>(&mut self, py: Python<'py>, action: usize) -> PyResult<Bound<'py, PyAny>> {
        let events = self.game.step_action(action).map_err(|error| play_error(&error))?;
        to_py(py, &events)
    }

    /// The human's whole log: public events and its own secrets.
    fn events<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py(py, &self.game.events())
    }

    /// What the human seat may know now.
    fn human_view<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py(py, &self.game.human_view())
    }

    /// The hidden state: the gun's shells, true health and jammers.
    fn spoiler_state<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py(py, &self.game.spoiler_state())
    }

    /// The acting seat's legal actions, labelled from its side of the table.
    fn actor_moves<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py(py, &self.game.actor_moves())
    }

    /// The acting seat's `(obs, action_mask, priv_obs)`, for a policy.
    fn actor_inputs<'py>(&self, py: Python<'py>) -> PyResult<ActorInputs<'py>> {
        let (mut obs, mut mask, mut priv_obs) = (vec![0.0; OBS_DIM], vec![0; NUM_ACTIONS], vec![0.0; PRIV_OBS_DIM]);
        self.game
            .write_actor_inputs(&mut obs, &mut mask, &mut priv_obs)
            .map_err(|error| play_error(&error))?;
        Ok((
            PyArray1::from_vec(py, obs),
            PyArray1::from_vec(py, mask),
            PyArray1::from_vec(py, priv_obs),
        ))
    }

    /// The acting seat's turn history, float32 `(HISTORY_LEN, HISTORY_DIM)`:
    /// the moves played and the public events, never a seat's secrets.
    fn actor_history<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyArray2<f32>>> {
        let mut history = vec![0.0; HISTORY_LEN * HISTORY_DIM];
        self.game.write_actor_history(&mut history).map_err(|error| play_error(&error))?;
        PyArray1::from_vec(py, history).reshape([HISTORY_LEN, HISTORY_DIM])
    }
}
