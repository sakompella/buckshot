//! A vectorized Buckshot environment for reinforcement learning, over the
//! `buckshot-rules` simple machine.
//!
//! - [`action`]: the 44 ego-centric actions and the legal-action mask.
//! - [`obs`]: the observation of one seat, built from its
//!   [`View`](buckshot_rules::view::View) alone, and the hidden state for a critic.
//! - [`vec_env`]: many matches stepped together into caller-owned buffers.

#![forbid(unsafe_code)]

pub mod action;
pub mod obs;
pub mod rng;
pub mod vec_env;

pub use action::{ACTION_NAMES, NUM_ACTIONS, decode_action, encode_move, write_legal_mask};
pub use obs::{OBS_DIM, PRIV_OBS_DIM, encode_obs, encode_priv_obs};
pub use vec_env::{EnvConfig, EnvError, MAX_SEATS, Outputs, RewardMode, VecEnv};
