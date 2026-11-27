"""Masked PPO for Buckshot, self-contained (NumPy, PyTorch and `buckshot_rl`), so it runs on Colab.

    python -m buckshot_rl.ppo --mode vs-random --seats 2 --rounds 1 --device auto
    python -m buckshot_rl.ppo --mode self-play --seats 4 --opponent-pool-size 4 --checkpoint-out ckpt.pt

- `vs-random`: the policy plays seat 0; the other seats play uniformly random legal moves.
- `self-play`: the policy plays every seat, and `RolloutRecorder` stitches each
  seat's own decisions into its trajectory (see `rollout.py`). With
  `--opponent-pool-size K > 0`, environment `i` trains seat `i % seats` only;
  the other seats play frozen snapshots of the policy from a pool of the last
  `K`, one per environment, drawn again every rollout.

`--init-checkpoint path.pt` starts from saved weights (a `buckshot_rl.sft`
or an earlier PPO checkpoint) instead of a fresh policy. The checkpoint's
shape wins: its `hidden` and `asymmetric` replace `--hidden` and
`--asymmetric`, and the saved config records them.
"""

from __future__ import annotations

import argparse
import copy
import time
from collections import deque
from dataclasses import asdict, dataclass, replace
from typing import Any

import numpy as np
import torch
from torch import nn

from ._native import MAX_SEATS
from .policy import BuckshotPolicy, load_checkpoint, save_checkpoint
from .rollout import RolloutRecorder
from .vec_env import BuckshotVecEnv

MODES = ("vs-random", "self-play")


@dataclass
class PPOConfig:
    mode: str = "vs-random"
    seats: int = 2
    rounds: int = 3
    reward_mode: str = "match_win"
    asymmetric: bool = True
    hidden: int = 256
    num_envs: int = 256
    num_steps: int = 64
    # Environment steps: every decision of every seat, opponents' included.
    total_timesteps: int = 2_000_000
    lr: float = 2.5e-4
    gamma: float = 0.99
    gae_lambda: float = 0.95
    clip_coef: float = 0.2
    ent_coef: float = 0.01
    vf_coef: float = 0.5
    max_grad_norm: float = 0.5
    update_epochs: int = 4
    num_minibatches: int = 4
    num_threads: int = 1
    opponent_pool_size: int = 0
    # Updates between snapshots added to the opponent pool.
    opponent_pool_every: int = 10
    # Updates between evaluations against random seats; 0 for none.
    eval_every: int = 10
    eval_episodes: int = 512
    checkpoint_out: str | None = None
    # Weights to start from; their shape overrides `hidden` and `asymmetric`.
    init_checkpoint: str | None = None
    seed: int = 0
    device: str = "auto"


def resolve_device(name: str) -> torch.device:
    if name == "auto":
        return torch.device("cuda" if torch.cuda.is_available() else "cpu")
    return torch.device(name)


def tensors(device: torch.device, *arrays: np.ndarray) -> list[torch.Tensor]:
    return [torch.as_tensor(array, device=device) for array in arrays]


def frozen_copy(policy: BuckshotPolicy) -> BuckshotPolicy:
    snapshot = copy.deepcopy(policy).eval()
    snapshot.requires_grad_(False)
    return snapshot


@torch.no_grad()
def evaluate_vs_random(
    policy: BuckshotPolicy,
    *,
    seats: int = 2,
    rounds: int = 3,
    reward_mode: str = "match_win",
    episodes: int = 512,
    num_envs: int = 128,
    greedy: bool = True,
    seed: int = 12345,
    device: str | torch.device = "cpu",
) -> dict[str, float]:
    """The policy at seat 0 against uniformly random seats, over `episodes` matches.

    A match is a win when the seat's return is positive: better than an even
    share (a lone winner under `match_win`).
    """
    device = torch.device(device)
    env = BuckshotVecEnv(num_envs, seats=seats, rounds=rounds, reward_mode=reward_mode, controlled_seat=0, seed=seed)
    env.reset()
    running = np.zeros(num_envs, np.float64)
    returns: list[float] = []
    was_training = policy.training
    policy.eval()
    while len(returns) < episodes:
        obs, masks = tensors(device, env.obs, env.action_masks)
        logits = policy.logits(obs, masks)
        actions = logits.argmax(-1) if greedy else torch.distributions.Categorical(logits=logits).sample()
        env.step(actions.cpu().numpy())
        running += env.rewards
        for i in np.flatnonzero(env.terminals):
            returns.append(float(running[i]))
            running[i] = 0
    policy.train(was_training)
    played = np.array(returns[:episodes])
    return {"win_rate": float((played > 0).mean()), "mean_return": float(played.mean()), "episodes": float(len(played))}


def ppo_update(
    policy: BuckshotPolicy, optimizer: torch.optim.Optimizer, batch: dict[str, np.ndarray], config: PPOConfig, device: torch.device
) -> dict[str, float]:
    """`update_epochs` passes of clipped PPO over the batch's closed transitions."""
    obs, masks, priv_obs, actions, old_logprobs, advantages, returns = tensors(
        device,
        batch["obs"],
        batch["action_masks"],
        batch["priv_obs"],
        batch["actions"],
        batch["logprobs"],
        batch["advantages"],
        batch["returns"],
    )
    size = len(actions)
    minibatch = max(1, size // config.num_minibatches)
    totals = {"policy_loss": 0.0, "value_loss": 0.0, "entropy": 0.0, "approx_kl": 0.0, "clipfrac": 0.0}
    count = 0
    for _ in range(config.update_epochs):
        order = torch.randperm(size, device=device)
        for start in range(0, size, minibatch):
            idx = order[start : start + minibatch]
            _, logprobs, entropy, values = policy.get_action_and_value(obs[idx], masks[idx], priv_obs[idx], actions[idx])
            logratio = logprobs - old_logprobs[idx]
            ratio = logratio.exp()
            adv = advantages[idx]
            if len(idx) > 1:
                adv = (adv - adv.mean()) / (adv.std() + 1e-8)
            policy_loss = torch.max(-adv * ratio, -adv * ratio.clamp(1 - config.clip_coef, 1 + config.clip_coef)).mean()
            value_loss = 0.5 * (values - returns[idx]).pow(2).mean()
            entropy_mean = entropy.mean()
            loss = policy_loss + config.vf_coef * value_loss - config.ent_coef * entropy_mean
            optimizer.zero_grad()
            loss.backward()
            nn.utils.clip_grad_norm_(policy.parameters(), config.max_grad_norm)
            optimizer.step()
            with torch.no_grad():
                totals["policy_loss"] += policy_loss.item()
                totals["value_loss"] += value_loss.item()
                totals["entropy"] += entropy_mean.item()
                totals["approx_kl"] += ((ratio - 1) - logratio).mean().item()
                totals["clipfrac"] += ((ratio - 1).abs() > config.clip_coef).float().mean().item()
            count += 1
    return {name: total / max(count, 1) for name, total in totals.items()}


def initial_policy(config: PPOConfig, device: torch.device, log: bool = True) -> tuple[BuckshotPolicy, PPOConfig]:
    """A fresh policy, or the one at `config.init_checkpoint` with `config` taking its shape."""
    if not config.init_checkpoint:
        return BuckshotPolicy(config.hidden, config.asymmetric).to(device), config
    policy, _ = load_checkpoint(config.init_checkpoint, device)
    shape = {"hidden": policy.hidden, "asymmetric": policy.asymmetric}
    if log and shape != {"hidden": config.hidden, "asymmetric": config.asymmetric}:
        print(f"{config.init_checkpoint}: using its shape {shape} over hidden={config.hidden} asymmetric={config.asymmetric}", flush=True)
    return policy, replace(config, **shape)


def train_ppo(config: PPOConfig, log: bool = True) -> tuple[BuckshotPolicy, list[dict[str, Any]]]:
    """Trains a policy, fresh or from `config.init_checkpoint`; returns it and one stats dict per update."""
    if config.mode not in MODES:
        raise ValueError(f"mode {config.mode!r} is not one of {MODES}")
    pool_size = config.opponent_pool_size if config.mode == "self-play" else 0
    if config.mode == "vs-random" and config.opponent_pool_size > 0:
        raise ValueError("--opponent-pool-size needs --mode self-play")
    device = resolve_device(config.device)
    torch.manual_seed(config.seed)
    rng = np.random.default_rng(config.seed)

    controlled = 0 if config.mode == "vs-random" else None
    env = BuckshotVecEnv(
        config.num_envs,
        seats=config.seats,
        rounds=config.rounds,
        reward_mode=config.reward_mode,
        controlled_seat=controlled,
        seed=config.seed,
        num_threads=config.num_threads,
    )
    env.reset()
    policy, config = initial_policy(config, device, log)
    optimizer = torch.optim.Adam(policy.parameters(), lr=config.lr, eps=1e-5)
    recorder = RolloutRecorder(config.num_envs, config.num_steps)
    pool: deque[BuckshotPolicy] = deque([frozen_copy(policy)], maxlen=pool_size) if pool_size else deque()
    # The seat each environment trains, or None where every seat trains.
    learner_seats = np.arange(config.num_envs) % config.seats if pool_size else None
    # The seat whose returns are reported: the controlled or learning seat.
    tracked = np.zeros(config.num_envs, np.int64) if controlled is not None else learner_seats
    running = np.zeros((config.num_envs, MAX_SEATS), np.float64)

    per_update = config.num_envs * config.num_steps
    updates = max(1, config.total_timesteps // per_update)
    history: list[dict[str, Any]] = []
    started = time.perf_counter()
    for update in range(1, updates + 1):
        recorder.begin()
        opponents = rng.integers(len(pool), size=config.num_envs) if pool else None
        episode_returns: list[float] = []
        for _ in range(config.num_steps):
            seats = env.acting_seats.copy()
            record = None if learner_seats is None else seats == learner_seats
            with torch.no_grad():
                obs, masks, priv_obs = tensors(device, env.obs, env.action_masks, env.priv_obs)
                actions, logprobs, _, values = policy.get_action_and_value(obs, masks, priv_obs)
                if opponents is not None and record is not None:
                    for k in np.unique(opponents[~record]):
                        rows = torch.as_tensor(np.flatnonzero(~record & (opponents == k)), device=device)
                        actions[rows] = pool[k].get_action_and_value(obs[rows], masks[rows], priv_obs[rows])[0]
            actions_np = actions.cpu().numpy()
            recorder.act(
                seats, env.obs, env.action_masks, env.priv_obs, actions_np, logprobs.cpu().numpy(), values.cpu().numpy(), record=record
            )
            env.step(actions_np)
            recorder.observe(env.seat_rewards, env.terminals)
            running += env.seat_rewards
            for i in np.flatnonzero(env.terminals):
                if tracked is not None:
                    episode_returns.append(float(running[i, tracked[i]]))
                running[i] = 0
        seats = env.acting_seats
        with torch.no_grad():
            obs, priv_obs = tensors(device, env.obs, env.priv_obs)
            last_values = policy.value(obs, priv_obs).cpu().numpy()
        recorder.finish(seats, last_values, record=None if learner_seats is None else seats == learner_seats)

        batch = recorder.batch(config.gamma, config.gae_lambda)
        stats: dict[str, Any] = {"update": update, "env_steps": update * per_update, "transitions": len(batch["actions"])}
        stats |= ppo_update(policy, optimizer, batch, config, device)
        stats["sps"] = stats["env_steps"] / (time.perf_counter() - started)
        if episode_returns:
            stats["episode_return"] = float(np.mean(episode_returns))
        if pool and update % config.opponent_pool_every == 0:
            pool.append(frozen_copy(policy))
        if config.eval_every and (update % config.eval_every == 0 or update == updates):
            result = evaluate_vs_random(
                policy,
                seats=config.seats,
                rounds=config.rounds,
                reward_mode=config.reward_mode,
                episodes=config.eval_episodes,
                device=device,
            )
            stats |= {f"eval_{name}": value for name, value in result.items()}
            if config.checkpoint_out:
                save_checkpoint(config.checkpoint_out, policy, config=asdict(config), update=update)
        history.append(stats)
        if log:
            print(
                " ".join(f"{name}={value:.4g}" if isinstance(value, float) else f"{name}={value}" for name, value in stats.items()),
                flush=True,
            )
    if config.checkpoint_out:
        save_checkpoint(config.checkpoint_out, policy, config=asdict(config), update=updates)
    return policy, history


def parse_args(argv: list[str] | None = None) -> PPOConfig:
    defaults = PPOConfig()
    parser = argparse.ArgumentParser(description="Masked PPO for Buckshot.", formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument("--mode", choices=MODES, default=defaults.mode)
    parser.add_argument("--seats", type=int, choices=(2, 3, 4), default=defaults.seats)
    parser.add_argument("--rounds", type=int, choices=(1, 2, 3), default=defaults.rounds)
    parser.add_argument("--reward-mode", choices=("round_win", "match_win", "pot_share"), default=defaults.reward_mode)
    parser.add_argument("--asymmetric", action=argparse.BooleanOptionalAction, default=defaults.asymmetric)
    parser.add_argument("--device", default=defaults.device, help="auto, cpu, cuda or any torch device")
    for name, value in asdict(defaults).items():
        flag = "--" + name.replace("_", "-")
        if name in {"mode", "seats", "rounds", "reward_mode", "asymmetric", "device"}:
            continue
        kind = str if name in {"checkpoint_out", "init_checkpoint"} else type(value)
        parser.add_argument(flag, type=kind, default=value)
    return PPOConfig(**vars(parser.parse_args(argv)))


def main(argv: list[str] | None = None) -> None:
    config = parse_args(argv)
    print(f"config: {asdict(config)} device={resolve_device(config.device)}", flush=True)
    train_ppo(config)


if __name__ == "__main__":
    main()
