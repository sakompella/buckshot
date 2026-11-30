"""`BuckshotVecEnv`: the native vector over buffers it allocates once."""

from __future__ import annotations

from typing import Any

import numpy as np

from ._native import HISTORY_DIM, HISTORY_LEN, MAX_SEATS, NUM_ACTIONS, OBS_DIM, PRIV_OBS_DIM, NativeVecEnv


class BuckshotVecEnv:
    """`num_envs` Buckshot matches stepped together, auto-resetting.

    Every call writes into the same arrays, so the returned arrays are views
    the next call overwrites: copy what must outlive a step.

    - `obs` float32 `(n, OBS_DIM)`: what the acting seat may know, in `[0, 1]`.
    - `rewards` float32 `(n,)`: the controlled seat's reward, or in self-play
      the reward delivered to the seat whose action was just played.
    - `terminals` uint8 `(n,)`: 1 where a match ended this step; `obs` is
      then the next match's first decision.
    - `truncations` uint8 `(n,)`: always 0 (matches always end).
    - `info["action_masks"]` uint8 `(n, NUM_ACTIONS)`: 1 for each legal action.
    - `info["acting_seats"]` uint8 `(n,)`: the table position of the seat to act.
    - `info["seat_rewards"]` float32 `(n, 4)`: rewards delivered to each seat
      this step. A seat's reward is delivered when it next chooses after an
      action of its own, and every seat's at the end of a match, so a seat's
      column sums to its return over a match.
    - `info["priv_obs"]` float32 `(n, PRIV_OBS_DIM)`: the hidden state, for a
      critic only.
    - `info["history"]` float32 `(n, HISTORY_LEN, HISTORY_DIM)`, with
      `with_history=True` only: the match's last turns, public facts only,
      for the acting seat (see `rl/core/src/history.rs`).

    With `controlled_seat=None` every seat's decisions come back (self-play);
    with a table position, the other seats play uniformly random legal moves.
    `reward_mode` is `"round_win"`, `"match_win"` or `"pot_share"`.
    """

    def __init__(
        self,
        num_envs: int,
        seats: int = 2,
        rounds: int = 3,
        reward_mode: str = "match_win",
        controlled_seat: int | None = None,
        seed: int = 0,
        num_threads: int = 1,
        with_history: bool = False,
    ) -> None:
        self.num_envs = num_envs
        self.seats = seats
        self._seed = seed
        self._native = NativeVecEnv(num_envs, seats, rounds, reward_mode, controlled_seat, seed, num_threads)
        n = num_envs
        self.obs = np.zeros((n, OBS_DIM), dtype=np.float32)
        self.action_masks = np.zeros((n, NUM_ACTIONS), dtype=np.uint8)
        self.priv_obs = np.zeros((n, PRIV_OBS_DIM), dtype=np.float32)
        self.rewards = np.zeros(n, dtype=np.float32)
        self.seat_rewards = np.zeros((n, MAX_SEATS), dtype=np.float32)
        self.terminals = np.zeros(n, dtype=np.uint8)
        self.truncations = np.zeros(n, dtype=np.uint8)
        self.acting_seats = np.zeros(n, dtype=np.uint8)
        self._actions = np.zeros(n, dtype=np.int64)
        self.info: dict[str, Any] = {
            "action_masks": self.action_masks,
            "priv_obs": self.priv_obs,
            "acting_seats": self.acting_seats,
            "seat_rewards": self.seat_rewards,
        }
        self.history: np.ndarray | None = None
        if with_history:
            self.history = np.zeros((n, HISTORY_LEN, HISTORY_DIM), dtype=np.float32)
            self.info["history"] = self.history
        self.single_observation_space, self.single_action_space = _spaces()

    def _buffers(self) -> tuple[np.ndarray, ...]:
        return (
            self.obs,
            self.action_masks,
            self.priv_obs,
            self.rewards,
            self.seat_rewards,
            self.terminals,
            self.truncations,
            self.acting_seats,
        )

    def reset(self, seed: int | None = None) -> tuple[np.ndarray, dict[str, Any]]:
        """Starts a new match everywhere; `seed=None` reuses the constructor's seed."""
        if seed is not None:
            self._seed = seed
        self._native.reset_into(self._seed, *self._buffers())
        self._write_history()
        return self.obs, self.info

    def step(self, actions: Any) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, dict[str, Any]]:
        """Plays one action per environment; raises `ValueError` for an
        action out of range or not legal, before anything is played."""
        actions = np.asarray(actions)
        if actions.shape != self._actions.shape:
            raise ValueError(f"actions has shape {actions.shape}, expected {self._actions.shape}")
        np.copyto(self._actions, actions, casting="same_kind")
        self._native.step_into(self._actions, *self._buffers())
        self._write_history()
        return self.obs, self.rewards, self.terminals, self.truncations, self.info

    def _write_history(self) -> None:
        if self.history is not None:
            self._native.history_into(self.history)

    def sample_legal_actions(self, rng: np.random.Generator) -> np.ndarray:
        """A uniformly random legal action per environment."""
        keys = rng.random(self.action_masks.shape)
        keys[self.action_masks == 0] = -1.0
        return keys.argmax(axis=1)

    def close(self) -> None:
        """Nothing to release: the buffers go with the object."""


def _spaces() -> tuple[Any, Any]:
    """Gymnasium spaces of one environment, `(None, None)` without Gymnasium."""
    try:
        from gymnasium import spaces  # ty: ignore[import-not-found]
    except ImportError:
        return None, None
    return spaces.Box(0.0, 1.0, (OBS_DIM,), np.float32), spaces.Discrete(NUM_ACTIONS)
