"""Buckshot Roulette as a vectorized reinforcement learning environment.

The rules are the Rust `buckshot-rules` simple machine; `_native` is the PyO3
build of `rl/py` (`bash rl/build.sh`). See `rl/README.md` for the layout of
observations, actions and rewards.
"""

from ._native import ACTION_NAMES, MAX_SEATS, NUM_ACTIONS, OBS_DIM, PRIV_OBS_DIM, NativeVecEnv
from .vec_env import BuckshotVecEnv

__all__ = [
    "ACTION_NAMES",
    "MAX_SEATS",
    "NUM_ACTIONS",
    "OBS_DIM",
    "PRIV_OBS_DIM",
    "BuckshotVecEnv",
    "NativeVecEnv",
]
