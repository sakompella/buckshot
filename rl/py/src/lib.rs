//! The Python module `buckshot_rl._native`: [`buckshot_env::VecEnv`] over
//! NumPy buffers the caller allocates once. Every call checks each buffer's
//! dtype, shape and C order, then fills it in place with the GIL released.

use buckshot_env::{ACTION_NAMES, EnvConfig, EnvError, MAX_SEATS, NUM_ACTIONS, OBS_DIM, Outputs, PRIV_OBS_DIM, RewardMode, VecEnv};
use numpy::{
    PyArray1, PyArray2, PyArrayMethods, PyReadonlyArray1, PyReadwriteArray1, PyReadwriteArray2, PyUntypedArray, PyUntypedArrayMethods,
};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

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

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("OBS_DIM", OBS_DIM)?;
    m.add("PRIV_OBS_DIM", PRIV_OBS_DIM)?;
    m.add("NUM_ACTIONS", NUM_ACTIONS)?;
    m.add("MAX_SEATS", MAX_SEATS)?;
    m.add("ACTION_NAMES", ACTION_NAMES.to_vec())?;
    m.add_class::<NativeVecEnv>()?;
    Ok(())
}
