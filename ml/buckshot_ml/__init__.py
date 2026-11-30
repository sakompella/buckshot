"""Buckshot Roulette as a vectorized reinforcement learning environment.

The rules are the Rust `buckshot-rules` simple machine; `_native` is the PyO3
build of `ml/env-py` (`bash ml/build.sh`). See `ml/README.md` for the layout of
observations, actions and rewards.

The environment and `generate_sft_dataset` (decisions labelled by the minimax
search) need only NumPy. The trainers load on first use: PyTorch for
`BuckshotPolicy`, `EntityHistoryPolicy`, the PPO and the SFT names (`pip install buckshot-ml[train]`),
and PufferLib as well for `train_puffer`.
"""

from __future__ import annotations

import importlib
from typing import Any

from ._native import (
    ACTION_NAMES,
    HISTORY_DIM,
    HISTORY_LEN,
    MAX_SEATS,
    NUM_ACTIONS,
    OBS_DIM,
    PRIV_OBS_DIM,
    NativeSearchMatchVec,
    NativeVecEnv,
    generate_sft_dataset,
)
from .rollout import RolloutRecorder
from .vec_env import BuckshotVecEnv

# Names of the modules that need PyTorch (or PufferLib), imported on first use.
_LAZY = {
    "BuckshotPolicy": "policy",
    "EntityHistoryPolicy": "transformer",
    "load_checkpoint": "policy",
    "save_checkpoint": "policy",
    "PPOConfig": "ppo",
    "evaluate_vs_random": "ppo",
    "train_ppo": "ppo",
    "SFTConfig": "sft",
    "evaluate_regret": "sft",
    "train_sft": "sft",
    "evaluate_vs_search": "eval",
    "BuckshotPufferEnv": "puffer",
    "train_puffer": "puffer",
}

__all__ = [
    "ACTION_NAMES",
    "HISTORY_DIM",
    "HISTORY_LEN",
    "MAX_SEATS",
    "NUM_ACTIONS",
    "OBS_DIM",
    "PRIV_OBS_DIM",
    "BuckshotVecEnv",
    "NativeSearchMatchVec",
    "NativeVecEnv",
    "RolloutRecorder",
    "generate_sft_dataset",
]


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    try:
        return getattr(importlib.import_module(f".{module}", __name__), name)
    except ModuleNotFoundError as error:
        raise ImportError(f"buckshot_ml.{name} needs {error.name}: pip install 'buckshot-ml[train]' (see ml/README.md)") from error
