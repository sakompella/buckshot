"""Type stubs of the PyO3 module built from ml/env-py (see `NativeVecEnv` there)."""

from typing import Any

import numpy as np
import numpy.typing as npt

OBS_DIM: int
PRIV_OBS_DIM: int
NUM_ACTIONS: int
MAX_SEATS: int
HISTORY_LEN: int
HISTORY_DIM: int
ACTION_NAMES: list[str]

class NativeVecEnv:
    def __init__(
        self,
        num_envs: int,
        seats: int = 2,
        rounds: int = 3,
        reward_mode: str = "match_win",
        controlled_seat: int | None = None,
        seed: int = 0,
        num_threads: int = 1,
    ) -> None: ...
    @property
    def num_envs(self) -> int: ...
    def reset_into(
        self,
        seed: int,
        obs: npt.NDArray[np.float32],
        action_masks: npt.NDArray[np.uint8],
        priv_obs: npt.NDArray[np.float32],
        rewards: npt.NDArray[np.float32],
        seat_rewards: npt.NDArray[np.float32],
        terminals: npt.NDArray[np.uint8],
        truncations: npt.NDArray[np.uint8],
        acting_seats: npt.NDArray[np.uint8],
    ) -> None: ...
    def step_into(
        self,
        actions: npt.NDArray[np.int64],
        obs: npt.NDArray[np.float32],
        action_masks: npt.NDArray[np.uint8],
        priv_obs: npt.NDArray[np.float32],
        rewards: npt.NDArray[np.float32],
        seat_rewards: npt.NDArray[np.float32],
        terminals: npt.NDArray[np.uint8],
        truncations: npt.NDArray[np.uint8],
        acting_seats: npt.NDArray[np.uint8],
    ) -> None: ...
    def history_into(self, history: npt.NDArray[np.float32]) -> None: ...
    def allocate(
        self,
    ) -> tuple[
        npt.NDArray[np.float32],
        npt.NDArray[np.uint8],
        npt.NDArray[np.float32],
        npt.NDArray[np.float32],
        npt.NDArray[np.float32],
        npt.NDArray[np.uint8],
        npt.NDArray[np.uint8],
        npt.NDArray[np.uint8],
    ]: ...

class NativeSearchMatchVec:
    def __init__(
        self,
        num_blocks: int,
        seats: int = 2,
        depth: int = 7,
        budget: int = 2_000_000,
        reload_samples: int = 256,
        pruning: bool = False,
        seed: int = 0,
        num_threads: int = 0,
    ) -> None: ...
    @property
    def num_matches(self) -> int: ...
    @property
    def num_blocks(self) -> int: ...
    @property
    def remaining(self) -> int: ...
    def reset(
        self,
        seed: int | None = None,
    ) -> tuple[npt.NDArray[np.float32], npt.NDArray[np.uint8], npt.NDArray[np.uint8]]: ...
    def step(
        self,
        actions: npt.NDArray[np.int64],
    ) -> tuple[npt.NDArray[np.float32], npt.NDArray[np.uint8], npt.NDArray[np.uint8]]: ...
    def history(self) -> npt.NDArray[np.float32]: ...
    def results(self) -> dict[str, npt.NDArray[np.generic]]: ...

def generate_sft_dataset(
    num_samples: int,
    seats: int = 2,
    depth: int = 5,
    budget: int = 50_000,
    reload_samples: int = 0,
    pruning: bool = False,
    expert_play_prob: float = 0.5,
    explore_temp: float = 0.0,
    skip_forced: bool = True,
    seed: int = 0,
    num_threads: int = 0,
    with_history: bool = False,
) -> dict[str, npt.NDArray[np.generic]]: ...

class NativePlayMatch:
    def __init__(self, seats: int = 2, rounds: int = 3, human_seat: int = 0, seed: int = 0) -> None: ...
    @property
    def seats(self) -> int: ...
    @property
    def rounds(self) -> int: ...
    @property
    def human_seat(self) -> int: ...
    @property
    def actor(self) -> int | None: ...
    @property
    def match_over(self) -> bool: ...
    def step_action(self, action: int) -> list[dict[str, Any]]: ...
    def events(self) -> list[dict[str, Any]]: ...
    def human_view(self) -> dict[str, Any]: ...
    def spoiler_state(self) -> dict[str, Any]: ...
    def actor_moves(self) -> list[dict[str, Any]]: ...
    def actor_inputs(self) -> tuple[npt.NDArray[np.float32], npt.NDArray[np.uint8], npt.NDArray[np.float32]]: ...
    def actor_history(self) -> npt.NDArray[np.float32]: ...
