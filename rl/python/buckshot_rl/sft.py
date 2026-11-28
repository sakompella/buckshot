"""Supervised fine-tuning (behaviour cloning) of a policy on decisions the minimax search labels.

    python -m buckshot_rl.sft --seats 2 --samples 20000 --depth 5 --checkpoint-out sft.pt
    python -m buckshot_rl.ppo --mode self-play --seats 2 --init-checkpoint sft.pt

`generate_sft_dataset` (Rust, `rl/core/src/sft.rs`) plays default three-round
matches and asks the `bounded-v1` search, at each decision, for every legal
move's score: the round win chance it leaves the mover, from the mover's own
information. The actor learns the search's choice:

- `--loss ce`: cross-entropy on the search's best action.
- `--loss kl`: KL divergence to soft targets, a softmax over the legal moves
  of `(score - best score) / --soft-temp`, so near-equal moves share the mass.

With `--vf-coef > 0` the critic regresses the best score as a centered
outcome, `(n * value - 1) / (n - 1)` at a table of `n`: the scale of
`BuckshotVecEnv`'s rewards, so a warm-started PPO critic starts calibrated.

`--arch mlp` (the default) trains `BuckshotPolicy`; `--arch entity_history`
trains `EntityHistoryPolicy`, which also reads each row's turn history, so
its rows carry `history` (generated with it, or read from a `.npz` saved
with it). `--with-history` keeps the history in the rows of any arch.

The rows are split by position: the last `--val-frac` rows are the validation
set, so apart from one match at the boundary no match has rows on both sides.
Each epoch reports the validation top-1 agreement with the search, the mean
regret (the best score minus the chosen move's, in points of round win chance)
and the share of blunders (a regret of 15 points or more). The weights with the
lowest validation regret are kept, scored against random seats and saved.
"""

from __future__ import annotations

import argparse
import time
from dataclasses import asdict, dataclass, fields
from typing import TYPE_CHECKING, Any

import numpy as np
import torch
import torch.nn.functional as F

from ._native import generate_sft_dataset
from .policy import ARCHS, build_policy, policy_class, save_checkpoint
from .ppo import evaluate_vs_random, resolve_device

if TYPE_CHECKING:
    from .policy import Policy

LOSSES = ("ce", "kl")
# The arrays of a dataset, as `generate_sft_dataset` returns them.
DATA_KEYS = ("obs", "action_masks", "priv_obs", "best_actions", "move_scores", "best_values")
# The turn history of each row, in datasets generated `with_history`. It is kept
# as float16, which holds every value of a token exactly at half the memory.
HISTORY_KEY = "history"
# A blunder gives up this many points of round win chance or more (CONTEXT.md).
BLUNDER_POINTS = 15.0


@dataclass
class SFTConfig:
    seats: int = 2
    # Rows to generate (ignored with --load-data).
    samples: int = 20_000
    depth: int = 5
    budget: int = 50_000
    reload_samples: int = 0
    pruning: bool = False
    expert_play_prob: float = 0.5
    explore_temp: float = 0.0
    skip_forced: bool = True
    # Keep each row's turn history (always on for an arch that reads it).
    with_history: bool = False
    num_threads: int = 0
    load_data: str | None = None
    save_data: str | None = None
    val_frac: float = 0.1
    loss: str = "ce"
    soft_temp: float = 0.05
    vf_coef: float = 0.5
    arch: str = "mlp"
    # The MLP's width (`arch="mlp"`).
    hidden: int = 256
    # EntityHistoryPolicy's shape (`arch="entity_history"`).
    d_model: int = 64
    n_heads: int = 4
    entity_layers: int = 2
    history_layers: int = 1
    ffn_mult: int = 2
    asymmetric: bool = True
    epochs: int = 20
    batch_size: int = 256
    lr: float = 1e-3
    max_grad_norm: float = 1.0
    eval_episodes: int = 512
    checkpoint_out: str | None = None
    seed: int = 0
    device: str = "auto"


def read_dataset(path: str) -> dict[str, np.ndarray]:
    """The rows saved at `path`, with their history if it was saved."""
    with np.load(path) as saved:
        data = {key: saved[key] for key in (*DATA_KEYS, HISTORY_KEY) if key in saved}
    if HISTORY_KEY in data:
        data[HISTORY_KEY] = data[HISTORY_KEY].astype(np.float16)
    return data


def needs_history(config: SFTConfig) -> bool:
    return config.with_history or policy_class(config.arch).needs_history


def load_dataset(config: SFTConfig, log: bool = True) -> dict[str, np.ndarray]:
    """The rows of `--load-data`, or freshly generated ones."""
    if config.load_data:
        data = read_dataset(config.load_data)
        if log:
            print(f"loaded {len(data['best_actions'])} rows from {config.load_data}", flush=True)
    else:
        started = time.perf_counter()
        data = generate_sft_dataset(
            config.samples,
            seats=config.seats,
            depth=config.depth,
            budget=config.budget,
            reload_samples=config.reload_samples,
            pruning=config.pruning,
            expert_play_prob=config.expert_play_prob,
            explore_temp=config.explore_temp,
            skip_forced=config.skip_forced,
            seed=config.seed,
            num_threads=config.num_threads,
            with_history=needs_history(config),
        )
        if HISTORY_KEY in data:
            data[HISTORY_KEY] = data[HISTORY_KEY].astype(np.float16)
        elapsed = time.perf_counter() - started
        if log:
            rows = len(data["best_actions"])
            print(f"generated {rows} rows in {elapsed:.1f}s ({rows / max(elapsed, 1e-9):.0f} rows/s)", flush=True)
    return data


def split_dataset(data: dict[str, np.ndarray], val_frac: float) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]]:
    """`(train, val)`: the last `val_frac` of the rows are the validation set."""
    rows = len(data["best_actions"])
    val = min(rows - 1, int(round(rows * val_frac))) if rows > 1 else 0
    return {key: array[: rows - val] for key, array in data.items()}, {key: array[rows - val :] for key, array in data.items()}


def centered_value(obs: torch.Tensor, best_values: torch.Tensor) -> torch.Tensor:
    """`(n * value - 1) / (n - 1)` at each row's table of `n` (the one-hot in `obs[:, :3]`)."""
    seats = 2.0 + obs[:, :3].argmax(-1).to(best_values.dtype)
    return (seats * best_values - 1.0) / (seats - 1.0)


def to_tensors(data: dict[str, np.ndarray] | dict[str, torch.Tensor], device: torch.device) -> dict[str, torch.Tensor]:
    """The arrays of `data` (its history too, if it has one) as tensors on `device`."""
    return {key: torch.as_tensor(data[key], device=device) for key in (*DATA_KEYS, HISTORY_KEY) if key in data}


def losses(policy: Policy, batch: dict[str, torch.Tensor], config: SFTConfig) -> tuple[torch.Tensor, torch.Tensor]:
    """`(policy_loss, value_loss)` of one batch; the value loss is 0 with `vf_coef == 0`."""
    history = batch.get(HISTORY_KEY)
    logits = policy.logits(batch["obs"], batch["action_masks"], history)
    if config.loss == "ce":
        policy_loss = F.cross_entropy(logits, batch["best_actions"])
    else:
        legal = batch["action_masks"] == 1
        advantage = (batch["move_scores"] - batch["best_values"][:, None]) / config.soft_temp
        target = torch.softmax(advantage.masked_fill(~legal, float("-inf")), dim=-1)
        log_probs = torch.log_softmax(logits, dim=-1)
        terms = torch.where(legal, target * (torch.log(target + 1e-12) - log_probs), torch.zeros_like(target))
        policy_loss = terms.sum(-1).mean()
    if config.vf_coef == 0:
        return policy_loss, torch.zeros((), device=logits.device)
    values = policy.value(batch["obs"], batch["priv_obs"] if policy.asymmetric else None, history)
    value_loss = 0.5 * (values - centered_value(batch["obs"], batch["best_values"])).pow(2).mean()
    return policy_loss, value_loss


def chunks(rows: int, size: int = 4096) -> list[slice]:
    """The rows in order, `size` at a time, for evaluation."""
    return [slice(start, start + size) for start in range(0, rows, size)]


@torch.no_grad()
def mean_loss(policy: Policy, data: dict[str, torch.Tensor], config: SFTConfig) -> float:
    """The mean of `policy_loss + vf_coef * value_loss` over `data`."""
    rows = len(data["best_actions"])
    total = 0.0
    for part in chunks(rows):
        policy_loss, value_loss = losses(policy, {key: array[part] for key, array in data.items()}, config)
        total += float(policy_loss + config.vf_coef * value_loss) * len(data["best_actions"][part])
    return total / max(rows, 1)


@torch.no_grad()
def evaluate_regret(
    policy: Policy, data: dict[str, np.ndarray] | dict[str, torch.Tensor], device: str | torch.device = "cpu"
) -> dict[str, float]:
    """How the policy's greedy move compares with the search's, over the rows of `data`.

    - `top1_acc`: the share of rows where it is the search's best action.
    - `mean_regret_pp`: the mean of the best score minus the chosen move's, in
      points (0 to 100) of round win chance.
    - `blunder_pct`: the percentage of rows with a regret of 15 points or more.
    """
    device = torch.device(device)
    tensors = to_tensors(data, device)
    history = tensors.get(HISTORY_KEY)
    if policy.needs_history and history is None:
        raise ValueError(f"{type(policy).__name__} needs rows with a history")
    was_training = policy.training
    policy.eval()
    chosen = torch.cat(
        [
            policy.logits(tensors["obs"][part], tensors["action_masks"][part], None if history is None else history[part]).argmax(-1)
            for part in chunks(len(tensors["best_actions"]))
        ]
    )
    policy.train(was_training)
    scores = tensors["move_scores"].gather(1, chosen[:, None]).squeeze(1)
    regret = (tensors["best_values"] - scores) * 100.0
    return {
        "top1_acc": float((chosen == tensors["best_actions"]).float().mean()),
        "mean_regret_pp": float(regret.mean()),
        "blunder_pct": float((regret >= BLUNDER_POINTS).float().mean() * 100.0),
    }


def train_sft(
    config: SFTConfig, data: dict[str, np.ndarray] | None = None, log: bool = True
) -> tuple[Policy, list[dict[str, Any]], dict[str, Any]]:
    """Trains a fresh policy on `data` (by default `load_dataset(config)`), saved to `save_data` if set.

    Returns the policy, one stats dict per epoch and a summary. The policy has
    the weights of the epoch with the lowest validation regret (the last epoch
    without a validation set); the summary holds that epoch (`best_epoch`),
    its validation scores (`val_*`) and, with `eval_episodes > 0`, its scores
    at seat 0 against random seats over three-round matches (`eval_*`).
    """
    if config.loss not in LOSSES:
        raise ValueError(f"loss {config.loss!r} is not one of {LOSSES}")
    if config.soft_temp <= 0:
        raise ValueError("soft_temp must be positive")
    if config.arch not in ARCHS:
        raise ValueError(f"arch {config.arch!r} is not one of {ARCHS}")
    if config.eval_episodes < 0:
        raise ValueError(f"eval_episodes must be non-negative, not {config.eval_episodes}")
    device = resolve_device(config.device)
    torch.manual_seed(config.seed)
    generator = torch.Generator().manual_seed(config.seed)
    if data is None:
        data = load_dataset(config, log=log)
    if policy_class(config.arch).needs_history and HISTORY_KEY not in data:
        raise ValueError(f"arch {config.arch!r} needs rows with a history: generate them with_history")
    if config.save_data:
        np.savez_compressed(config.save_data, **data)
    train_np, val_np = split_dataset(data, config.val_frac)
    train, val = to_tensors(train_np, device), to_tensors(val_np, device)
    rows, val_rows = len(train["best_actions"]), len(val["best_actions"])
    if rows == 0:
        raise ValueError("no rows to train on")

    policy = build_policy(config.arch, config).to(device)
    optimizer = torch.optim.Adam(policy.parameters(), lr=config.lr)
    history: list[dict[str, Any]] = []
    best_state: dict[str, torch.Tensor] | None = None
    best_epoch, best_regret = 0, float("inf")
    for epoch in range(1, config.epochs + 1):
        policy.train()
        total = 0.0
        for idx in torch.randperm(rows, generator=generator).split(config.batch_size):
            batch = {key: array[idx.to(device)] for key, array in train.items()}
            policy_loss, value_loss = losses(policy, batch, config)
            loss = policy_loss + config.vf_coef * value_loss
            optimizer.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(policy.parameters(), config.max_grad_norm)
            optimizer.step()
            total += loss.item() * len(idx)
        stats: dict[str, Any] = {"epoch": epoch, "train_loss": total / rows}
        if val_rows:
            stats["val_loss"] = mean_loss(policy, val, config)
            stats |= {f"val_{name}": value for name, value in evaluate_regret(policy, val, device).items()}
            if stats["val_mean_regret_pp"] < best_regret:
                best_epoch, best_regret = epoch, stats["val_mean_regret_pp"]
                best_state = {name: tensor.detach().clone() for name, tensor in policy.state_dict().items()}
        history.append(stats)
        if log:
            print(format_stats(stats), flush=True)
    if best_state is not None:
        policy.load_state_dict(best_state)
    summary: dict[str, Any] = {"best_epoch": best_epoch or config.epochs}
    if val_rows:
        summary |= {f"val_{name}": value for name, value in evaluate_regret(policy, val, device).items()}
    if config.eval_episodes > 0:
        result = evaluate_vs_random(policy, seats=config.seats, rounds=3, episodes=config.eval_episodes, device=device)
        summary |= {f"eval_{name}": value for name, value in result.items()}
    if log:
        print("final " + format_stats(summary), flush=True)
    if config.checkpoint_out:
        save_checkpoint(config.checkpoint_out, policy, sft_config=asdict(config), summary=summary)
    return policy, history, summary


def format_stats(stats: dict[str, Any]) -> str:
    return " ".join(f"{name}={value:.4g}" if isinstance(value, float) else f"{name}={value}" for name, value in stats.items())


def parse_args(argv: list[str] | None = None) -> SFTConfig:
    defaults = SFTConfig()
    parser = argparse.ArgumentParser(
        description="Supervised fine-tuning of a policy on search-labelled decisions.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    for field in fields(SFTConfig):
        flag = "--" + field.name.replace("_", "-")
        value = getattr(defaults, field.name)
        if field.name == "seats":
            parser.add_argument(flag, type=int, choices=(2, 3, 4), default=value)
        elif field.name == "loss":
            parser.add_argument(flag, choices=LOSSES, default=value)
        elif field.name == "arch":
            parser.add_argument(flag, choices=ARCHS, default=value)
        elif isinstance(value, bool):
            parser.add_argument(flag, action=argparse.BooleanOptionalAction, default=value)
        elif value is None:
            parser.add_argument(flag, type=str, default=None)
        else:
            parser.add_argument(flag, type=type(value), default=value)
    return SFTConfig(**vars(parser.parse_args(argv)))


def main(argv: list[str] | None = None) -> None:
    config = parse_args(argv)
    print(f"config: {asdict(config)} device={resolve_device(config.device)}", flush=True)
    train_sft(config)


if __name__ == "__main__":
    main()
