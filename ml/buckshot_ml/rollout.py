"""`RolloutRecorder`: per-seat transitions and GAE for turn-based play.

A seat's transition opens when the seat acts. It closes:

- when the seat acts again in the same environment: `done = False`, and the
  next value is the critic's value of that new decision;
- when the match ends (`terminals[env] == 1`): every open transition of the
  environment closes with `done = True` and a next value of 0.

Its reward is the sum of `seat_rewards[env, seat]` while it is open, which
`BuckshotVecEnv` delivers exactly when one of the two happens. Other seats'
decisions in between are not steps of this seat, so `gamma` and `lambda`
discount per decision of the seat itself.

With a controlled seat every decision is that seat's, and this is plain GAE.

At the end of a rollout `finish` closes the transition of each acting seat
with the value of the decision in front of it. The other seats' transitions
stay open (their next decision is unknown) and are carried into the next
rollout, trained when they close. Their `logprobs` come from the policy that
acted, so PPO's ratio stays the true importance ratio.

With `use_history=True` each row also keeps the decision's turn history
(`history`, `HISTORY_LEN x HISTORY_DIM`), carried like the rest. It is
stored as float16, which holds every value a token takes (multiples of 1/8
in `[0, 1]`) exactly, at half the memory.

Rows `0..MAX_SEATS` hold the transitions carried in, by seat; row
`MAX_SEATS + t` holds the decisions of step `t`. An environment's row is
empty where its decision belonged to a seat not recorded (a frozen opponent).
"""

from __future__ import annotations

import numpy as np

from ._native import HISTORY_DIM, HISTORY_LEN, MAX_SEATS, NUM_ACTIONS, OBS_DIM, PRIV_OBS_DIM

_CARRIED = ("obs", "action_masks", "priv_obs", "actions", "logprobs", "values", "rewards")


class RolloutRecorder:
    """The transitions of `num_envs` environments over rollouts of `num_steps` steps."""

    def __init__(self, num_envs: int, num_steps: int, use_history: bool = False) -> None:
        self.num_envs = num_envs
        self.num_steps = num_steps
        shape = (MAX_SEATS + num_steps, num_envs)
        self.history = np.zeros((*shape, HISTORY_LEN, HISTORY_DIM), np.float16) if use_history else None
        self._carried = _CARRIED + (("history",) if use_history else ())
        self.obs = np.zeros((*shape, OBS_DIM), np.float32)
        self.action_masks = np.zeros((*shape, NUM_ACTIONS), np.uint8)
        self.priv_obs = np.zeros((*shape, PRIV_OBS_DIM), np.float32)
        self.actions = np.zeros(shape, np.int64)
        self.logprobs = np.zeros(shape, np.float32)
        self.values = np.zeros(shape, np.float32)
        self.rewards = np.zeros(shape, np.float32)
        self.dones = np.zeros(shape, bool)
        self.next_values = np.zeros(shape, np.float32)
        # The row of the same seat's next decision, -1 if none recorded.
        self.next_rows = np.full(shape, -1, np.int64)
        self.closed = np.zeros(shape, bool)
        # The row of each seat's open transition, -1 if none.
        self.open_rows = np.full((num_envs, MAX_SEATS), -1, np.int64)
        self._step = 0

    def begin(self) -> None:
        """Starts a rollout, carrying the open transitions into rows `0..MAX_SEATS`."""
        env, seat = np.nonzero(self.open_rows >= 0)
        rows = self.open_rows[env, seat]
        carried = {name: getattr(self, name)[rows, env] for name in self._carried}
        self.rewards.fill(0)
        self.dones.fill(False)
        self.next_values.fill(0)
        self.next_rows.fill(-1)
        self.closed.fill(False)
        for name, values in carried.items():
            getattr(self, name)[seat, env] = values
        self.open_rows[env, seat] = seat
        self._step = 0

    def act(
        self,
        seats: np.ndarray,
        obs: np.ndarray,
        action_masks: np.ndarray,
        priv_obs: np.ndarray,
        actions: np.ndarray,
        logprobs: np.ndarray,
        values: np.ndarray,
        record: np.ndarray | None = None,
        history: np.ndarray | None = None,
    ) -> None:
        """Records one decision per environment (where `record`), before the step.

        `history` is needed exactly when the recorder was made with `use_history`.

        Closes the acting seat's previous transition with `values` as its
        next value, and opens a new one.
        """
        if self._step == self.num_steps:
            raise RuntimeError("the rollout is full: call finish, then begin")
        if (history is None) != (self.history is None):
            raise ValueError("history must be given exactly when the recorder uses it")
        row = MAX_SEATS + self._step
        self._step += 1
        env = np.arange(self.num_envs) if record is None else np.flatnonzero(record)
        seat = seats[env].astype(np.int64)
        prev = self.open_rows[env, seat]
        has = prev >= 0
        self._close(prev[has], env[has], done=False, next_values=values[env[has]], next_row=row)
        self.open_rows[env, seat] = row
        self.obs[row, env] = obs[env]
        self.action_masks[row, env] = action_masks[env]
        self.priv_obs[row, env] = priv_obs[env]
        self.actions[row, env] = actions[env]
        self.logprobs[row, env] = logprobs[env]
        self.values[row, env] = values[env]
        if self.history is not None:
            self.history[row, env] = history[env]

    def observe(self, seat_rewards: np.ndarray, terminals: np.ndarray) -> None:
        """Takes the step's rewards, and closes every open transition of a finished match."""
        env, seat = np.nonzero(self.open_rows >= 0)
        rows = self.open_rows[env, seat]
        self.rewards[rows, env] += seat_rewards[env, seat]
        ended = terminals[env] != 0
        self._close(rows[ended], env[ended], done=True, next_values=0.0, next_row=-1)
        self.open_rows[terminals != 0] = -1

    def finish(self, seats: np.ndarray, values: np.ndarray, record: np.ndarray | None = None) -> None:
        """Ends the rollout: closes the acting seats' transitions with the value of their decision now."""
        env = np.arange(self.num_envs) if record is None else np.flatnonzero(record)
        seat = seats[env].astype(np.int64)
        prev = self.open_rows[env, seat]
        has = prev >= 0
        self._close(prev[has], env[has], done=False, next_values=values[env[has]], next_row=-1)
        self.open_rows[env[has], seat[has]] = -1

    def _close(self, rows: np.ndarray, env: np.ndarray, done: bool, next_values: np.ndarray | float, next_row: int) -> None:
        self.closed[rows, env] = True
        self.dones[rows, env] = done
        self.next_values[rows, env] = next_values
        self.next_rows[rows, env] = next_row

    def advantages(self, gamma: float, gae_lambda: float) -> tuple[np.ndarray, np.ndarray]:
        """GAE advantages and returns of every row, along each seat's own decisions (0 where not closed).

        A closed transition whose successor is still open bootstraps from the
        successor's value alone.
        """
        live = (~self.dones).astype(np.float32)
        deltas = self.rewards + gamma * live * self.next_values - self.values
        advantages = np.zeros_like(self.values)
        envs = np.arange(self.num_envs)
        for row in reversed(range(len(advantages))):
            successor = self.next_rows[row]
            follow = np.where(successor >= 0, advantages[np.maximum(successor, 0), envs], 0.0)
            advantages[row] = np.where(self.closed[row], deltas[row] + gamma * gae_lambda * live[row] * follow, 0.0)
        return advantages, advantages + self.values

    def batch(self, gamma: float, gae_lambda: float) -> dict[str, np.ndarray]:
        """The closed transitions as flat arrays, with their advantages and returns."""
        advantages, returns = self.advantages(gamma, gae_lambda)
        closed = self.closed
        extra = {} if self.history is None else {"history": self.history[closed]}
        return extra | {
            "obs": self.obs[closed],
            "action_masks": self.action_masks[closed],
            "priv_obs": self.priv_obs[closed],
            "actions": self.actions[closed],
            "logprobs": self.logprobs[closed],
            "values": self.values[closed],
            "advantages": advantages[closed],
            "returns": returns[closed],
        }
