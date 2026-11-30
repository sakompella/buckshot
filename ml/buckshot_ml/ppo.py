"""Masked PPO for Buckshot, self-contained (NumPy, PyTorch and `buckshot_ml`), so it runs on Colab.

    python -m buckshot_ml.ppo --mode vs-random --seats 2 --rounds 1 --device auto
    python -m buckshot_ml.ppo --mode self-play --seats 4 --opponent-pool-size 4 --checkpoint-out ckpt.pt

- `vs-random`: the policy plays seat 0; the other seats play uniformly random legal moves.
- `self-play`: the policy plays every seat, and `RolloutRecorder` stitches each
  seat's own decisions into its trajectory (see `rollout.py`). With
  `--opponent-pool-size K > 0`, environment `i` trains seat `i % seats` only;
  the other seats play frozen snapshots of the policy from a pool of the last
  `K`, one per environment, drawn again every rollout.

`--arch mlp` trains `BuckshotPolicy` (`--hidden`); `--arch entity_history`
trains `EntityHistoryPolicy` (`--d-model`, `--n-heads`, `--entity-layers`,
`--history-layers`, `--ffn-mult`), which also reads the turn history.
`--anchor-checkpoint` loads any architecture, so a learner of one
architecture can play pinned anchors of the other; the vector writes the
history whenever the learner or an anchor reads it.

`--init-checkpoint path.pt` starts from saved weights (a `buckshot_ml.sft`
or an earlier PPO checkpoint) instead of a fresh policy. The checkpoint's
architecture and shape win over `--arch` and the shape flags, and the saved
config records them.
"""

from __future__ import annotations

import argparse
import copy
import os
import time
from collections import deque
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import torch
from torch import nn

from ._native import MAX_SEATS
from .policy import ARCHS, build_policy, load_checkpoint, save_checkpoint
from .rollout import RolloutRecorder
from .vec_env import BuckshotVecEnv

if TYPE_CHECKING:
    from .policy import Policy

MODES = ("vs-random", "self-play")


@dataclass
class PPOConfig:
    mode: str = "vs-random"
    seats: int = 2
    rounds: int = 3
    reward_mode: str = "match_win"
    asymmetric: bool = True
    arch: str = "mlp"
    # The MLP's width (`arch="mlp"`).
    hidden: int = 256
    # EntityHistoryPolicy's shape (`arch="entity_history"`).
    d_model: int = 64
    n_heads: int = 4
    entity_layers: int = 2
    history_layers: int = 1
    ffn_mult: int = 2
    num_envs: int = 256
    num_steps: int = 64
    # Environment steps: every decision of every seat, opponents' included.
    total_timesteps: int = 2_000_000
    lr: float = 2.5e-4
    anneal_lr: bool = False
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
    # Draw K distinct pool opponents per rollout (`0` = all eligible every rollout).
    opponent_active_per_rollout: int = 0
    # Pin the initial policy permanently in self-play pools alongside extra anchors.
    pin_init_opponent: bool = True
    anchor_checkpoints: tuple[str, ...] = ()
    # Fraction of opponent envs per rollout playing greedy argmax instead of T=1 sampling.
    opponent_greedy_frac: float = 0.5
    # Initial updates with the actor frozen so the critic warms up before policy steps.
    critic_warmup_updates: int = 0
    # Updates between evaluations against random seats / regret set; 0 for none.
    eval_every: int = 10
    eval_episodes: int = 512
    eval_regret_data: str | None = None
    checkpoint_every: int = 0
    checkpoint_out: str | None = None
    # Weights to start from; their architecture and shape override `arch` and the shape fields.
    init_checkpoint: str | None = None
    seed: int = 0
    device: str = "auto"


def resolve_device(name: str) -> torch.device:
    if name == "auto":
        return torch.device("cuda" if torch.cuda.is_available() else "cpu")
    return torch.device(name)


def tensors(device: torch.device, *arrays: np.ndarray) -> list[torch.Tensor]:
    return [torch.as_tensor(array, device=device) for array in arrays]


def optional_tensor(device: torch.device, array: np.ndarray | None) -> torch.Tensor | None:
    return None if array is None else torch.as_tensor(array, device=device)


def frozen_copy(policy: Policy) -> Policy:
    snapshot = copy.deepcopy(policy).eval()
    snapshot.requires_grad_(False)
    return snapshot


def atomic_save(path: str | Path, policy: Policy, **extra: Any) -> None:
    """Writes checkpoint atomically via a temporary sibling file."""
    dst = Path(path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
    save_checkpoint(tmp, policy, **extra)
    os.replace(tmp, dst)


@torch.no_grad()
def evaluate_vs_random(
    policy: Policy,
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
    if episodes <= 0:
        raise ValueError(f"episodes must be positive, not {episodes}")
    device = torch.device(device)
    env = BuckshotVecEnv(
        num_envs, seats=seats, rounds=rounds, reward_mode=reward_mode, controlled_seat=0, seed=seed, with_history=policy.needs_history
    )
    returns: list[float] = []
    was_training = policy.training
    policy.eval()
    wave_idx = 0
    while len(returns) < episodes:
        wave = min(num_envs, episodes - len(returns))
        env.reset(seed + wave_idx)
        wave_idx += 1
        done = np.zeros(wave, dtype=bool)
        wave_returns = np.zeros(wave, dtype=np.float64)
        while not done.all():
            obs, masks = tensors(device, env.obs, env.action_masks)
            logits = policy.logits(obs, masks, optional_tensor(device, env.history))
            actions = logits.argmax(-1) if greedy else torch.distributions.Categorical(logits=logits).sample()
            env.step(actions.cpu().numpy())
            wave_returns[~done] += env.rewards[:wave][~done]
            done |= env.terminals[:wave] != 0
        returns.extend(wave_returns.tolist())
    policy.train(was_training)
    played = np.array(returns)
    return {"win_rate": float((played > 0).mean()), "mean_return": float(played.mean()), "episodes": float(len(played))}


def ppo_update(
    policy: Policy,
    optimizer: torch.optim.Optimizer,
    batch: dict[str, np.ndarray],
    config: PPOConfig,
    device: torch.device,
    actor_frozen: bool = False,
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
    history = optional_tensor(device, batch.get("history"))
    hist_lens = None if history is None else (history[..., 0] != 0).sum(dim=1)
    size = len(actions)
    totals = {"policy_loss": 0.0, "value_loss": 0.0, "entropy": 0.0, "approx_kl": 0.0, "clipfrac": 0.0}
    if size == 0:
        return totals
    if size > 1:
        advantages = (advantages - advantages.mean()) / (advantages.std() + 1e-8)
    n_chunks = min(config.num_minibatches, size)
    samples = 0
    for _ in range(config.update_epochs):
        perm = torch.randperm(size, device=device)
        if hist_lens is not None:
            ordered = perm[torch.argsort(hist_lens[perm], stable=True)]
            chunks = list(torch.tensor_split(ordered, n_chunks))
            batches = [chunks[i] for i in torch.randperm(len(chunks)).tolist()]
        else:
            batches = list(torch.tensor_split(perm, n_chunks))
        for idx in batches:
            n = len(idx)
            history_idx = None if history is None else history[idx]
            if actor_frozen:
                values = policy.value(obs[idx], priv_obs[idx] if policy.asymmetric else None, history_idx, detach_encoder=True)
                value_loss = 0.5 * (values - returns[idx]).pow(2).mean()
                loss = config.vf_coef * value_loss
                optimizer.zero_grad(set_to_none=True)
                loss.backward()
                nn.utils.clip_grad_norm_(policy.critic_parameters(), config.max_grad_norm)
                optimizer.step()
                with torch.no_grad():
                    totals["value_loss"] += value_loss.item() * n
                samples += n
                continue
            _, logprobs, entropy, values = policy.get_action_and_value(obs[idx], masks[idx], priv_obs[idx], actions[idx], history_idx)
            logratio = logprobs - old_logprobs[idx]
            ratio = logratio.exp()
            adv = advantages[idx]
            policy_loss = torch.max(-adv * ratio, -adv * ratio.clamp(1 - config.clip_coef, 1 + config.clip_coef)).mean()
            value_loss = 0.5 * (values - returns[idx]).pow(2).mean()
            entropy_mean = entropy.mean()
            loss = policy_loss + config.vf_coef * value_loss - config.ent_coef * entropy_mean
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            nn.utils.clip_grad_norm_(policy.parameters(), config.max_grad_norm)
            optimizer.step()
            with torch.no_grad():
                totals["policy_loss"] += policy_loss.item() * n
                totals["value_loss"] += value_loss.item() * n
                totals["entropy"] += entropy_mean.item() * n
                totals["approx_kl"] += ((ratio - 1) - logratio).mean().item() * n
                totals["clipfrac"] += ((ratio - 1).abs() > config.clip_coef).float().mean().item() * n
            samples += n
    return {name: total / max(samples, 1) for name, total in totals.items()}


def initial_policy(config: PPOConfig, device: torch.device, log: bool = True) -> tuple[Policy, PPOConfig]:
    """A fresh policy, or the one at `config.init_checkpoint` with `config` taking its architecture and shape."""
    if not config.init_checkpoint:
        return build_policy(config.arch, config).to(device), config
    policy, _ = load_checkpoint(config.init_checkpoint, device)
    shape = {"arch": policy.arch, **policy.spec()}
    flags = {name: getattr(config, name) for name in shape}
    if log and shape != flags:
        print(f"{config.init_checkpoint}: using its shape {shape} over {flags}", flush=True)
    return policy, replace(config, **shape)


def train_ppo(config: PPOConfig, log: bool = True) -> tuple[Policy, list[dict[str, Any]]]:
    """Trains a policy, fresh or from `config.init_checkpoint`; returns it and one stats dict per update."""
    if config.mode not in MODES:
        raise ValueError(f"mode {config.mode!r} is not one of {MODES}")
    if not (0.0 <= config.opponent_greedy_frac <= 1.0):
        raise ValueError(f"opponent_greedy_frac must be in 0..=1, not {config.opponent_greedy_frac}")
    if config.opponent_active_per_rollout < 0:
        raise ValueError(f"opponent_active_per_rollout must be non-negative, not {config.opponent_active_per_rollout}")
    if config.critic_warmup_updates < 0:
        raise ValueError(f"critic_warmup_updates must be non-negative, not {config.critic_warmup_updates}")
    if config.checkpoint_every < 0:
        raise ValueError(f"checkpoint_every must be non-negative, not {config.checkpoint_every}")
    if config.eval_episodes < 0:
        raise ValueError(f"eval_episodes must be non-negative, not {config.eval_episodes}")
    if config.arch not in ARCHS:
        raise ValueError(f"arch {config.arch!r} is not one of {ARCHS}")
    if config.mode == "vs-random" and (config.opponent_pool_size > 0 or config.anchor_checkpoints):
        raise ValueError("--opponent-pool-size and --anchor-checkpoint need --mode self-play")
    use_pool = config.mode == "self-play" and (config.opponent_pool_size > 0 or bool(config.anchor_checkpoints))
    device = resolve_device(config.device)
    torch.manual_seed(config.seed)
    rng = np.random.default_rng(config.seed)

    policy, config = initial_policy(config, device, log)
    optimizer = torch.optim.Adam(policy.parameters(), lr=config.lr, eps=1e-5)
    eval_regret_tensors: dict[str, torch.Tensor] | None = None
    if config.eval_regret_data:
        from .sft import read_dataset, to_tensors

        eval_regret_tensors = to_tensors(read_dataset(config.eval_regret_data), device)
        if policy.needs_history and "history" not in eval_regret_tensors:
            raise ValueError(f"{config.eval_regret_data} has no history for {config.arch}: generate it with_history=True")
    anchors: list[Policy] = []
    snapshots: deque[Policy] = deque(maxlen=config.opponent_pool_size) if config.opponent_pool_size > 0 else deque()
    if use_pool:
        if config.pin_init_opponent:
            anchors.append(frozen_copy(policy))
        for path in config.anchor_checkpoints:
            anchor, _ = load_checkpoint(path, device)
            anchors.append(frozen_copy(anchor))
        if not anchors:
            snapshots.append(frozen_copy(policy))
    controlled = 0 if config.mode == "vs-random" else None
    env = BuckshotVecEnv(
        config.num_envs,
        seats=config.seats,
        rounds=config.rounds,
        reward_mode=config.reward_mode,
        controlled_seat=controlled,
        seed=config.seed,
        num_threads=config.num_threads,
        with_history=policy.needs_history or any(anchor.needs_history for anchor in anchors),
    )
    env.reset()
    recorder = RolloutRecorder(config.num_envs, config.num_steps, use_history=policy.needs_history)
    # The seat each environment trains, or None where every seat trains.
    learner_seats = np.arange(config.num_envs) % config.seats if use_pool else None
    # The seat whose returns are reported: the controlled or learning seat.
    tracked = np.zeros(config.num_envs, np.int64) if controlled is not None else learner_seats
    running = np.zeros((config.num_envs, MAX_SEATS), np.float64)

    per_update = config.num_envs * config.num_steps
    updates = max(1, config.total_timesteps // per_update)
    history: list[dict[str, Any]] = []
    started = time.perf_counter()
    for update in range(1, updates + 1):
        if config.anneal_lr:
            frac = max(0.05, 1.0 - (update - 1) / updates)
            for group in optimizer.param_groups:
                group["lr"] = config.lr * frac
        recorder.begin()
        full_pool = [*anchors, *snapshots] if use_pool else []
        if full_pool and 0 < config.opponent_active_per_rollout < len(full_pool):
            pick = rng.choice(len(full_pool), size=config.opponent_active_per_rollout, replace=False)
            opponents_pool = [full_pool[int(i)] for i in pick]
        else:
            opponents_pool = full_pool
        opponents = rng.integers(len(opponents_pool), size=config.num_envs) if opponents_pool else None
        opponent_greedy = rng.random(config.num_envs) < config.opponent_greedy_frac if opponents_pool else None
        episode_returns: list[float] = []
        for _ in range(config.num_steps):
            seats = env.acting_seats.copy()
            record = None if learner_seats is None else seats == learner_seats
            with torch.no_grad():
                obs, masks, priv_obs = tensors(device, env.obs, env.action_masks, env.priv_obs)
                turns = optional_tensor(device, env.history)
                if opponents is not None and record is not None:
                    assert opponent_greedy is not None
                    actions = torch.zeros(config.num_envs, dtype=torch.long, device=device)
                    logprobs = torch.zeros(config.num_envs, dtype=torch.float32, device=device)
                    values = torch.zeros(config.num_envs, dtype=torch.float32, device=device)
                    learner_idx = np.flatnonzero(record)
                    if len(learner_idx) > 0:
                        l_rows = torch.as_tensor(learner_idx, device=device)
                        l_turns = None if turns is None else turns[l_rows]
                        l_act, l_lp, _, l_val = policy.get_action_and_value(obs[l_rows], masks[l_rows], priv_obs[l_rows], history=l_turns)
                        actions[l_rows] = l_act
                        logprobs[l_rows] = l_lp
                        values[l_rows] = l_val
                    for k in np.unique(opponents[~record]):
                        mask_k = ~record & (opponents == k)
                        rows = torch.as_tensor(np.flatnonzero(mask_k), device=device)
                        opp_logits = opponents_pool[k].logits(obs[rows], masks[rows], None if turns is None else turns[rows])
                        greedy_k = torch.as_tensor(opponent_greedy[mask_k], device=device)
                        sampled_k = torch.distributions.Categorical(logits=opp_logits).sample()
                        actions[rows] = torch.where(greedy_k, opp_logits.argmax(-1), sampled_k)
                else:
                    actions, logprobs, _, values = policy.get_action_and_value(obs, masks, priv_obs, history=turns)
            actions_np = actions.cpu().numpy()
            recorder.act(
                seats,
                env.obs,
                env.action_masks,
                env.priv_obs,
                actions_np,
                logprobs.cpu().numpy(),
                values.cpu().numpy(),
                record=record,
                history=env.history if policy.needs_history else None,
            )
            env.step(actions_np)
            recorder.observe(env.seat_rewards, env.terminals)
            running += env.seat_rewards
            for i in np.flatnonzero(env.terminals):
                if tracked is not None:
                    episode_returns.append(float(running[i, tracked[i]]))
                running[i] = 0
        seats = env.acting_seats
        finish_record = None if learner_seats is None else seats == learner_seats
        with torch.no_grad():
            obs, priv_obs = tensors(device, env.obs, env.priv_obs)
            turns = optional_tensor(device, env.history)
            if finish_record is not None:
                last_values = np.zeros(config.num_envs, np.float32)
                f_idx = np.flatnonzero(finish_record)
                if len(f_idx) > 0:
                    f_rows = torch.as_tensor(f_idx, device=device)
                    last_values[f_idx] = policy.value(obs[f_rows], priv_obs[f_rows], None if turns is None else turns[f_rows]).cpu().numpy()
            else:
                last_values = policy.value(obs, priv_obs, turns).cpu().numpy()
        recorder.finish(seats, last_values, record=finish_record)

        batch = recorder.batch(config.gamma, config.gae_lambda)
        stats: dict[str, Any] = {"update": update, "env_steps": update * per_update, "transitions": len(batch["actions"])}
        if config.anneal_lr:
            stats["lr"] = float(optimizer.param_groups[0]["lr"])
        stats |= ppo_update(policy, optimizer, batch, config, device, actor_frozen=update <= config.critic_warmup_updates)
        stats["sps"] = stats["env_steps"] / (time.perf_counter() - started)
        if episode_returns:
            stats["episode_return"] = float(np.mean(episode_returns))
        if use_pool and config.opponent_pool_size > 0 and update % config.opponent_pool_every == 0:
            snapshots.append(frozen_copy(policy))
        if config.eval_every and (update % config.eval_every == 0 or update == updates):
            if config.eval_episodes > 0:
                result = evaluate_vs_random(
                    policy,
                    seats=config.seats,
                    rounds=config.rounds,
                    reward_mode=config.reward_mode,
                    episodes=config.eval_episodes,
                    device=device,
                )
                stats |= {f"eval_{name}": value for name, value in result.items()}
            if eval_regret_tensors is not None:
                from .sft import evaluate_regret

                regret = evaluate_regret(policy, eval_regret_tensors, device)
                stats |= {f"regret_{name}": value for name, value in regret.items()}
            if config.checkpoint_out:
                atomic_save(config.checkpoint_out, policy, config=asdict(config), update=update, env_steps=stats["env_steps"])
        if config.checkpoint_out and config.checkpoint_every and (update % config.checkpoint_every == 0 or update == updates):
            dst = Path(config.checkpoint_out)
            milestone = dst.with_name(f"{dst.stem}_u{update:04d}{dst.suffix}")
            atomic_save(milestone, policy, config=asdict(config), update=update, env_steps=stats["env_steps"])
        history.append(stats)
        if log:
            print(
                " ".join(f"{name}={value:.4g}" if isinstance(value, float) else f"{name}={value}" for name, value in stats.items()),
                flush=True,
            )
    if config.checkpoint_out:
        atomic_save(config.checkpoint_out, policy, config=asdict(config), update=updates, env_steps=updates * per_update)
    return policy, history


def parse_args(argv: list[str] | None = None) -> PPOConfig:
    defaults = PPOConfig()
    parser = argparse.ArgumentParser(description="Masked PPO for Buckshot.", formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument("--mode", choices=MODES, default=defaults.mode)
    parser.add_argument("--seats", type=int, choices=(2, 3, 4), default=defaults.seats)
    parser.add_argument("--rounds", type=int, choices=(1, 2, 3), default=defaults.rounds)
    parser.add_argument("--reward-mode", choices=("round_win", "match_win", "pot_share"), default=defaults.reward_mode)
    parser.add_argument("--asymmetric", action=argparse.BooleanOptionalAction, default=defaults.asymmetric)
    parser.add_argument("--arch", choices=ARCHS, default=defaults.arch)
    parser.add_argument("--anneal-lr", action=argparse.BooleanOptionalAction, default=defaults.anneal_lr)
    parser.add_argument("--pin-init-opponent", action=argparse.BooleanOptionalAction, default=defaults.pin_init_opponent)
    parser.add_argument("--anchor-checkpoint", action="append", dest="anchor_checkpoints", default=[])
    parser.add_argument("--device", default=defaults.device, help="auto, cpu, cuda or any torch device")
    for name, value in asdict(defaults).items():
        flag = "--" + name.replace("_", "-")
        if name in {
            "mode",
            "seats",
            "rounds",
            "reward_mode",
            "asymmetric",
            "arch",
            "anneal_lr",
            "pin_init_opponent",
            "anchor_checkpoints",
            "device",
        }:
            continue
        kind = str if name in {"checkpoint_out", "init_checkpoint", "eval_regret_data"} else type(value)
        parser.add_argument(flag, type=kind, default=value)
    parsed = vars(parser.parse_args(argv))
    parsed["anchor_checkpoints"] = tuple(parsed["anchor_checkpoints"])
    return PPOConfig(**parsed)


def main(argv: list[str] | None = None) -> None:
    config = parse_args(argv)
    print(f"config: {asdict(config)} device={resolve_device(config.device)}", flush=True)
    train_ppo(config)


if __name__ == "__main__":
    main()
