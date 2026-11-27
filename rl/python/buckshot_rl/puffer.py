"""PufferLib 3 integration: `BuckshotPufferEnv` and `train_puffer` (PufferLib's `PuffeRL` trainer).

    python -m buckshot_rl.puffer --seats 2 --rounds 1 --num-envs 256 --total-timesteps 1000000

`BuckshotPufferEnv` is a native `pufferlib.PufferEnv`: one agent per
environment, its packed observation `[obs | action_mask | priv_obs]` in
`observations` (`priv_obs` only when asymmetric). PufferLib's `terminals`,
`truncations` (bool) and `rewards` buffers are the native vector's own
outputs, filled in place; `obs`, `action_mask` and `priv_obs` are copied into
the packed rows after each step.

Seats:

- `controlled_seat=c` (vs-random, the default `c = 0`): every decision is
  seat `c`'s and `rewards` is its reward, so each row is one ordinary
  agent. This is what `train_puffer` trains.
- `controlled_seat=None` (self-play): every decision of every seat comes back
  and a row's seat changes from step to step (`acting_seats`). `rewards` is
  the reward of the seat whose action was just played, and `seat_rewards`
  holds every seat's. PuffeRL computes GAE along each row as if it were one
  agent, which credits one seat's decisions with another's rewards, so
  `train_puffer` refuses self-play: use `buckshot_rl.ppo`, whose
  `RolloutRecorder` follows each seat's own decisions.

This module imports without PufferLib; constructing the env or training needs
it (`pip install --no-build-isolation --no-deps pufferlib==3.0.0`, see `rl/README.md`).
"""

from __future__ import annotations

import argparse
import ast
import configparser
import os
from typing import Any

import numpy as np

from ._native import MAX_SEATS, NUM_ACTIONS, OBS_DIM, PRIV_OBS_DIM, NativeVecEnv

try:
    import pufferlib
except ImportError:
    pufferlib = None

_PufferEnv: Any = pufferlib.PufferEnv if pufferlib is not None else object


class BuckshotPufferEnv(_PufferEnv):
    """`num_envs` Buckshot matches as a PufferLib native env (see the module doc)."""

    def __init__(
        self,
        num_envs: int = 256,
        seats: int = 2,
        rounds: int = 3,
        reward_mode: str = "match_win",
        controlled_seat: int | None = 0,
        asymmetric: bool = True,
        num_threads: int = 1,
        buf: dict[str, np.ndarray] | None = None,
        seed: int = 0,
    ) -> None:
        if pufferlib is None:
            raise ImportError("BuckshotPufferEnv needs pufferlib (see rl/README.md)")
        from gymnasium import spaces

        self.num_agents = num_envs
        self.asymmetric = asymmetric
        self.controlled_seat = controlled_seat
        width = OBS_DIM + NUM_ACTIONS + (PRIV_OBS_DIM if asymmetric else 0)
        self.single_observation_space = spaces.Box(0.0, 1.0, (width,), np.float32)
        self.single_action_space = spaces.Discrete(NUM_ACTIONS)
        self.render_mode = None
        super().__init__(buf)
        self._seed = seed
        self._native = NativeVecEnv(num_envs, seats, rounds, reward_mode, controlled_seat, seed, num_threads)
        n = num_envs
        self.obs = np.zeros((n, OBS_DIM), np.float32)
        self.action_masks = np.zeros((n, NUM_ACTIONS), np.uint8)
        self.priv_obs = np.zeros((n, PRIV_OBS_DIM), np.float32)
        self.seat_rewards = np.zeros((n, MAX_SEATS), np.float32)
        self.acting_seats = np.zeros(n, np.uint8)
        self._actions = np.zeros(n, np.int64)
        self._returns = np.zeros(n, np.float64)

    def _buffers(self) -> tuple[np.ndarray, ...]:
        # PufferLib's bool buffers hold 0 or 1 in one byte each: the native uint8 layout.
        return (
            self.obs,
            self.action_masks,
            self.priv_obs,
            self.rewards,
            self.seat_rewards,
            self.terminals.view(np.uint8),
            self.truncations.view(np.uint8),
            self.acting_seats,
        )

    def _pack(self) -> None:
        self.observations[:, :OBS_DIM] = self.obs
        self.observations[:, OBS_DIM : OBS_DIM + NUM_ACTIONS] = self.action_masks
        if self.asymmetric:
            self.observations[:, OBS_DIM + NUM_ACTIONS :] = self.priv_obs

    def reset(self, seed: int | None = None) -> tuple[np.ndarray, list[dict[str, float]]]:
        if seed is not None:
            self._seed = seed
        self._native.reset_into(self._seed, *self._buffers())
        self._returns[:] = 0
        self._pack()
        return self.observations, []

    def step(self, actions: Any) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[dict[str, float]]]:
        np.copyto(self._actions, np.asarray(actions).reshape(self.num_agents), casting="same_kind")
        self._native.step_into(self._actions, *self._buffers())
        self._pack()
        infos: list[dict[str, float]] = []
        if self.controlled_seat is not None:
            self._returns += self.rewards
            ended = np.flatnonzero(self.terminals)
            if len(ended):
                returns = self._returns[ended]
                infos.append({"episode_return": float(returns.mean()), "win_rate": float((returns > 0).mean())})
                self._returns[ended] = 0
        return self.observations, self.rewards, self.terminals, self.truncations, infos

    def close(self) -> None:
        """Nothing to release."""


def puffer_train_config(**overrides: Any) -> dict[str, Any]:
    """PufferLib's `[train]` defaults (`config/default.ini` of the installed package) with `overrides`."""
    if pufferlib is None:
        raise ImportError("train_puffer needs pufferlib (see rl/README.md)")
    parser = configparser.ConfigParser()
    parser.read(os.path.join(os.path.dirname(pufferlib.__file__), "config", "default.ini"))
    config: dict[str, Any] = {}
    for key, value in parser["train"].items():
        try:
            config[key] = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            config[key] = value
    return config | overrides


def train_puffer(
    *,
    seats: int = 2,
    rounds: int = 3,
    reward_mode: str = "match_win",
    controlled_seat: int | None = 0,
    asymmetric: bool = True,
    hidden: int = 256,
    num_envs: int = 256,
    bptt_horizon: int = 64,
    minibatch_size: int | None = None,
    total_timesteps: int = 1_000_000,
    learning_rate: float = 3e-4,
    update_epochs: int = 1,
    num_threads: int = 1,
    device: str = "auto",
    seed: int = 0,
    data_dir: str = "experiments",
    checkpoint_out: str | None = None,
) -> Any:
    """Trains a `BuckshotPolicy` with PufferLib's `PuffeRL` against random seats; returns it.

    `PuffeRL` writes its own checkpoints under `data_dir`; `checkpoint_out`
    also saves one in `buckshot_rl.policy.save_checkpoint` format.
    """
    if controlled_seat is None:
        raise ValueError("PuffeRL credits each row as one agent: train self-play with buckshot_rl.ppo")
    if pufferlib is None:
        raise ImportError("train_puffer needs pufferlib (see rl/README.md)")
    from pufferlib import pufferl, vector

    from .policy import BuckshotPolicy, save_checkpoint
    from .ppo import resolve_device

    torch_device = resolve_device(device)
    batch_size = num_envs * bptt_horizon
    config = puffer_train_config(
        env="buckshot",
        device=torch_device.type,
        seed=seed,
        total_timesteps=total_timesteps,
        learning_rate=learning_rate,
        update_epochs=update_epochs,
        optimizer="adam",
        batch_size=batch_size,
        bptt_horizon=bptt_horizon,
        minibatch_size=minibatch_size or min(batch_size, 8192),
        compile=False,
        use_rnn=False,
        data_dir=data_dir,
    )
    vecenv = vector.make(
        BuckshotPufferEnv,
        env_kwargs={
            "num_envs": num_envs,
            "seats": seats,
            "rounds": rounds,
            "reward_mode": reward_mode,
            "controlled_seat": controlled_seat,
            "asymmetric": asymmetric,
            "num_threads": num_threads,
            "seed": seed,
        },
    )
    policy = BuckshotPolicy(hidden, asymmetric).to(torch_device)
    trainer = pufferl.PuffeRL(config, vecenv, policy)
    while trainer.global_step < total_timesteps:
        trainer.evaluate()
        trainer.train()
    trainer.close()
    if checkpoint_out:
        save_checkpoint(checkpoint_out, policy, puffer_config={k: v for k, v in config.items() if isinstance(v, (int, float, str, bool))})
    return policy


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Train Buckshot with PufferLib's PuffeRL (vs random seats).")
    parser.add_argument("--seats", type=int, choices=(2, 3, 4), default=2)
    parser.add_argument("--rounds", type=int, choices=(1, 2, 3), default=3)
    parser.add_argument("--reward-mode", choices=("round_win", "match_win", "pot_share"), default="match_win")
    parser.add_argument("--asymmetric", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--hidden", type=int, default=256)
    parser.add_argument("--num-envs", type=int, default=256)
    parser.add_argument("--bptt-horizon", type=int, default=64)
    parser.add_argument("--minibatch-size", type=int, default=None)
    parser.add_argument("--total-timesteps", type=int, default=1_000_000)
    parser.add_argument("--learning-rate", type=float, default=3e-4)
    parser.add_argument("--update-epochs", type=int, default=1)
    parser.add_argument("--num-threads", type=int, default=1)
    parser.add_argument("--device", default="auto")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--data-dir", default="experiments")
    parser.add_argument("--checkpoint-out", default=None)
    parser.add_argument("--eval-episodes", type=int, default=512)
    args = vars(parser.parse_args(argv))
    episodes = args.pop("eval_episodes")
    policy = train_puffer(**args)

    from .ppo import evaluate_vs_random

    result = evaluate_vs_random(
        policy,
        seats=args["seats"],
        rounds=args["rounds"],
        reward_mode=args["reward_mode"],
        episodes=episodes,
        device=next(policy.parameters()).device,
    )
    print(f"vs random: {result}", flush=True)


if __name__ == "__main__":
    main()
