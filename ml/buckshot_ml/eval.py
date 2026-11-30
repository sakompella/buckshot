"""Paired-seed-block evaluation of a policy (any architecture) against `buckshot-search` (`BoundedV1`).

python -m buckshot_ml.eval --checkpoint sft-kl.pt --blocks 24 --depth 7 --budget 2000000 --reload-samples 256
"""

from __future__ import annotations

import argparse
import json
import math
import time
from typing import TYPE_CHECKING, Any

import numpy as np
import torch

from ._native import NativeSearchMatchVec
from .policy import load_checkpoint
from .ppo import resolve_device, tensors

if TYPE_CHECKING:
    from .policy import Policy

# Logistic-Elo scale used across tools/arena/analysis/bt.py.
ELO_SCALE = 400.0 / math.log(10.0)


def implied_elo(share: float, *, seats: int = 2) -> float | None:
    """Logistic Elo difference relative to `seats - 1` equal opponents (0 Elo), or None at 0/1."""
    if seats < 2:
        raise ValueError(f"seats must be at least 2, not {seats}")
    if share <= 0.0 or share >= 1.0:
        return None
    return 400.0 * math.log10((seats - 1) * share / (1.0 - share))


def seed_block_bootstrap_ci90(block_values: np.ndarray, *, samples: int = 2000, seed: int = 0) -> tuple[float, float]:
    """90% bootstrap confidence interval resampling whole seed blocks."""
    values = np.asarray(block_values, dtype=np.float64)
    if len(values) == 0:
        raise ValueError("need at least one block")
    if len(values) == 1:
        val = float(values[0])
        return val, val
    rng = np.random.default_rng(seed)
    idx = rng.integers(len(values), size=(samples, len(values)))
    means = values[idx].mean(axis=1)
    lo, hi = np.percentile(means, [5.0, 95.0])
    return float(lo), float(hi)


def paired_diff_ci90(
    block_a: np.ndarray | list[float],
    block_b: np.ndarray | list[float],
    *,
    samples: int = 2000,
    seed: int = 0,
) -> dict[str, float]:
    """Mean `a - b` and 90% seed-block bootstrap interval on paired blocks."""
    a = np.asarray(block_a, dtype=np.float64)
    b = np.asarray(block_b, dtype=np.float64)
    if a.shape != b.shape or len(a) == 0:
        raise ValueError(f"paired blocks must share a non-empty shape, got {a.shape} vs {b.shape}")
    diff = a - b
    lo, hi = seed_block_bootstrap_ci90(diff, samples=samples, seed=seed)
    return {"mean": float(diff.mean()), "ci90_lo": lo, "ci90_hi": hi, "blocks": float(len(diff))}


def _elo_ci(ci: tuple[float, float], *, seats: int = 2) -> list[float | None]:
    return [implied_elo(ci[0], seats=seats), implied_elo(ci[1], seats=seats)]


@torch.no_grad()
def evaluate_vs_search(
    policy: Policy,
    *,
    num_blocks: int = 24,
    seats: int = 2,
    depth: int = 7,
    budget: int = 2_000_000,
    reload_samples: int = 256,
    pruning: bool = False,
    greedy: bool = True,
    temperature: float = 1.0,
    seed: int = 0,
    num_threads: int = 0,
    device: str | torch.device = "cpu",
    bootstrap_samples: int = 2000,
) -> dict[str, Any]:
    """Plays `num_blocks * seats` paired matches against `BoundedV1` (`Engine/<depth>/<budget>`)."""
    if not (math.isfinite(temperature) and temperature > 0.0):
        raise ValueError(f"temperature must be finite and positive, not {temperature}")
    dev = resolve_device(str(device)) if isinstance(device, str) else device
    vec = NativeSearchMatchVec(
        num_blocks,
        seats=seats,
        depth=depth,
        budget=budget,
        reload_samples=reload_samples,
        pruning=pruning,
        seed=seed,
        num_threads=num_threads,
    )
    was_training = policy.training
    policy.eval()
    gen = torch.Generator(device=dev).manual_seed(seed + 1)

    started = time.perf_counter()
    obs, masks, active = vec.reset(seed)
    actions = np.zeros(vec.num_matches, dtype=np.int64)
    try:
        while active.any():
            idx = np.flatnonzero(active)
            obs_t, masks_t = tensors(dev, obs[idx], masks[idx])
            history = torch.as_tensor(vec.history()[idx], device=dev) if policy.needs_history else None
            logits = policy.logits(obs_t, masks_t, history)
            if greedy:
                chosen = logits.argmax(-1)
            else:
                masked = logits.masked_fill(~masks_t.bool(), float("-inf"))
                shifted = masked - masked.max(dim=-1, keepdim=True).values
                probs = torch.softmax(shifted / temperature, dim=-1)
                chosen = torch.multinomial(probs, 1, generator=gen).squeeze(-1)
            actions.fill(0)
            actions[idx] = chosen.cpu().numpy()
            obs, masks, active = vec.step(actions)
    finally:
        policy.train(was_training)
    elapsed = time.perf_counter() - started

    res = vec.results()
    block_ids = res["block_ids"]
    policy_seats = res["policy_seats"]
    match_shares = res["match_shares"].astype(np.float64)
    pot_shares = res["pot_shares"].astype(np.float64)
    p_rounds = res["policy_round_wins"].astype(np.float64)
    o_rounds = res["opponent_round_wins"].astype(np.float64)

    block_match = np.zeros(num_blocks, dtype=np.float64)
    block_pot = np.zeros(num_blocks, dtype=np.float64)
    block_round = np.zeros(num_blocks, dtype=np.float64)
    for b in range(num_blocks):
        in_block = block_ids == b
        block_match[b] = match_shares[in_block].mean()
        block_pot[b] = pot_shares[in_block].mean()
        total_r = (p_rounds[in_block] + o_rounds[in_block]).sum()
        block_round[b] = p_rounds[in_block].sum() / total_r if total_r > 0 else 0.0

    match_win_share = float(match_shares.mean())
    pot_share = float(pot_shares.mean())
    total_policy_rounds = int(res["policy_round_wins"].sum())
    total_opp_rounds = int(res["opponent_round_wins"].sum())
    total_rounds = total_policy_rounds + total_opp_rounds
    round_win_share = float(total_policy_rounds / total_rounds) if total_rounds > 0 else 0.0

    match_ci = seed_block_bootstrap_ci90(block_match, samples=bootstrap_samples, seed=seed)
    round_ci = seed_block_bootstrap_ci90(block_round, samples=bootstrap_samples, seed=seed + 1)
    pot_ci = seed_block_bootstrap_ci90(block_pot, samples=bootstrap_samples, seed=seed + 2)

    seat_match = [float(match_shares[policy_seats == s].mean()) for s in range(seats)]
    seat_round = []
    for s in range(seats):
        at_s = policy_seats == s
        tot_s = (p_rounds[at_s] + o_rounds[at_s]).sum()
        seat_round.append(float(p_rounds[at_s].sum() / tot_s) if tot_s > 0 else 0.0)

    engine_moves = int(res["engine_moves"].sum())
    engine_limited = int(res["engine_limited_moves"].sum())
    engine_nodes = int(res["engine_nodes"].sum())

    summary: dict[str, Any] = {
        "seats": seats,
        "depth": depth,
        "budget": budget,
        "reload_samples": reload_samples,
        "pruning": pruning,
        "greedy": greedy,
        "temperature": temperature,
        "seed": seed,
        "blocks": num_blocks,
        "matches": vec.num_matches,
        "rounds": total_rounds,
        "policy_round_wins": total_policy_rounds,
        "opponent_round_wins": total_opp_rounds,
        "match_win_share": match_win_share,
        "match_win_ci90": [match_ci[0], match_ci[1]],
        "round_win_share": round_win_share,
        "round_win_ci90": [round_ci[0], round_ci[1]],
        "pot_share": pot_share,
        "pot_share_ci90": [pot_ci[0], pot_ci[1]],
        "implied_match_elo": implied_elo(match_win_share, seats=seats),
        "implied_match_elo_ci90": _elo_ci(match_ci, seats=seats),
        "implied_round_elo": implied_elo(round_win_share, seats=seats),
        "implied_round_elo_ci90": _elo_ci(round_ci, seats=seats),
        "seat_match_shares": seat_match,
        "seat_round_shares": seat_round,
        "engine_moves": engine_moves,
        "engine_limited_moves": engine_limited,
        "engine_limited_pct": (100.0 * engine_limited / engine_moves) if engine_moves > 0 else 0.0,
        "engine_mean_nodes": (engine_nodes / engine_moves) if engine_moves > 0 else 0.0,
        "elapsed_sec": elapsed,
        "block_match_shares": block_match.tolist(),
        "block_round_shares": block_round.tolist(),
        "block_pot_shares": block_pot.tolist(),
    }
    if seats == 2:
        summary["seat0_match_share"] = seat_match[0]
        summary["seat1_match_share"] = seat_match[1]
        summary["seat0_round_share"] = seat_round[0]
        summary["seat1_round_share"] = seat_round[1]
    return summary


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate a policy checkpoint (mlp or entity_history) against buckshot-search.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--blocks", type=int, default=24)
    parser.add_argument("--seats", type=int, choices=(2, 3, 4), default=2)
    parser.add_argument("--depth", type=int, default=7)
    parser.add_argument("--budget", type=int, default=2_000_000)
    parser.add_argument("--reload-samples", type=int, default=256)
    parser.add_argument("--pruning", action=argparse.BooleanOptionalAction, default=False)
    parser.add_argument("--greedy", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--temperature", type=float, default=1.0)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--num-threads", type=int, default=0)
    parser.add_argument("--device", default="auto")
    parser.add_argument("--json-out", type=str, default=None)
    args = parser.parse_args(argv)

    dev = resolve_device(args.device)
    policy, _ = load_checkpoint(args.checkpoint, dev)
    result = evaluate_vs_search(
        policy,
        num_blocks=args.blocks,
        seats=args.seats,
        depth=args.depth,
        budget=args.budget,
        reload_samples=args.reload_samples,
        pruning=args.pruning,
        greedy=args.greedy,
        temperature=args.temperature,
        seed=args.seed,
        num_threads=args.num_threads,
        device=dev,
    )
    print(
        f"checkpoint={args.checkpoint} blocks={result['blocks']} matches={result['matches']} "
        f"match={result['match_win_share']:.3f} [{result['match_win_ci90'][0]:.3f}, {result['match_win_ci90'][1]:.3f}] "
        f"round={result['round_win_share']:.3f} [{result['round_win_ci90'][0]:.3f}, {result['round_win_ci90'][1]:.3f}] "
        f"elo_match={result['implied_match_elo']} limited={result['engine_limited_pct']:.1f}% elapsed={result['elapsed_sec']:.1f}s",
        flush=True,
    )
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2)


if __name__ == "__main__":
    main()
