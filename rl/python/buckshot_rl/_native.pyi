"""Type stubs of the PyO3 module built from rl/py (see `NativeVecEnv` there)."""

import numpy as np
import numpy.typing as npt

OBS_DIM: int
PRIV_OBS_DIM: int
NUM_ACTIONS: int
MAX_SEATS: int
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
