//! A vectorized Buckshot environment for reinforcement learning, over the
//! `buckshot-rules` simple machine.
//!
//! - [`action`]: the 44 ego-centric actions and the legal-action mask.
//! - [`history`]: the last decisions of a match, public facts only, for a
//!   policy that reads its past.
//! - [`obs`]: the observation of one seat, built from its
//!   [`View`](buckshot_rules::view::View) alone, and the hidden state for a critic.
//! - [`vec_env`]: many matches stepped together into caller-owned buffers.
//! - [`sft`]: decisions labelled by the minimax search, for supervised
//!   fine-tuning, and the search's position line.
//! - [`search_match`]: paired-seed-block matches against the minimax engine.
//! - [`play`]: one match for a person against bots, with what the person may know kept apart.

#![forbid(unsafe_code)]

pub mod action;
pub mod history;
pub mod obs;
pub mod play;
pub mod rng;
pub mod search_match;
pub mod sft;
pub mod vec_env;

pub use action::{ACTION_NAMES, NUM_ACTIONS, decode_action, encode_move, write_legal_mask};
pub use history::{HISTORY_DIM, HISTORY_LEN, History};
pub use obs::{OBS_DIM, PRIV_OBS_DIM, encode_obs, encode_priv_obs};
pub use play::{PlayConfig, PlayError, PlayMatch};
pub use search_match::{SearchMatchConfig, SearchMatchVec, SearchResults, SearchStep};
pub use sft::{ILLEGAL_SCORE, SftConfig, SftDataset, encode_position_line, generate_sft_dataset};
pub use vec_env::{EnvConfig, EnvError, MAX_SEATS, Outputs, RewardMode, VecEnv};
