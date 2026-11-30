"""Mimics played in the Rust simulator: against the search engine, head to head, and on a depth-7 regret set.

    python -m buckshot_mimic.online engine --dataset llm-traces --checkpoint ceh.pt --engine d2 --blocks 500 --out engine-d2.json
    python -m buckshot_mimic.online h2h --dataset llm-traces --checkpoint ceh.pt --opponents ppo-eh=ppo-eh.pt --out h2h.json
    python -m buckshot_mimic.online regret --dataset llm-traces --eval-set eval-d7.npz --runs ceh=ceh.pt --out regret.json

A mimic is the trained model fixed to one persona (`PersonaBound`), one per
`--personas` entry (default: every persona of the dataset). Mimics
sample at `--temperature` (default 0.85), or play the argmax with `--greedy`.

- `engine`: `evaluate_vs_search` against Engine/2 (`d2`: depth 2, budget
  20,000, no reload sampling) or Engine/7 (`d7`: depth 7, budget 2,000,000,
  256 reload samples), both pruned.
- `h2h`: a round robin of the mimics and the `--opponents` checkpoints
  (greedy; opponents do not play each other), `--per-side` matches with each
  side in each seat.
- `regret`: on a search-labelled `.npz` (`generate_sft_dataset` rows with
  `history`), each mimic's regret and blunder share, greedy and expected under
  sampling, and its share of phone use, steals and self-shots.
"""

from __future__ import annotations

import argparse
import itertools
import json
import time

import numpy as np
import torch

from buckshot_ml import ACTION_NAMES, BuckshotVecEnv
from buckshot_ml.eval import evaluate_vs_search, seed_block_bootstrap_ci90
from buckshot_ml.policy import load_checkpoint
from buckshot_ml.sft import BLUNDER_POINTS

from .models import PersonaBound, load
from .train import load_meta, named_paths

ENGINES = {
    "d2": dict(depth=2, budget=20_000, reload_samples=0, pruning=True),
    "d7": dict(depth=7, budget=2_000_000, reload_samples=256, pruning=True),
}
CATEGORIES = ("use:phone", "steal", "shoot:self")


def mimics(checkpoint: str, meta: dict, personas: list[str] | None) -> dict[str, PersonaBound]:
    model, _ = load(checkpoint)
    out = {}
    for persona in personas or meta["personas"]:
        m, e = persona.split("|")
        out[persona] = PersonaBound(model, meta["models"].index(m), meta["efforts"].index(e), meta["personas"].index(persona)).eval()
    return out


def write(res: dict, path: str) -> None:
    with open(path, "w") as fh:
        json.dump(res, fh, indent=1)


def public(res: dict) -> dict:
    return {k: v for k, v in res.items() if not k.startswith("block_")}


def cmd_engine(args) -> None:
    res = {}
    for persona, pol in mimics(args.checkpoint, load_meta(args.dataset), args.personas).items():
        started = time.perf_counter()
        r = evaluate_vs_search(
            pol,
            num_blocks=args.blocks,
            seats=2,
            greedy=args.greedy,
            temperature=args.temperature,
            seed=args.seed,
            num_threads=0,
            device="cpu",
            **ENGINES[args.engine],
        )
        res[persona] = public(r)
        print(
            f"[{persona} vs Engine/{args.engine}] match={r['match_win_share']:.3f} ci={r['match_win_ci90']} "
            f"round={r['round_win_share']:.3f} {time.perf_counter() - started:.0f}s",
            flush=True,
        )
        write(res, args.out)


class Player:
    """Plays a policy's argmax (`temperature=None`) or samples its softmax at `temperature`."""

    def __init__(self, policy, temperature: float | None, seed: int) -> None:
        self.policy, self.temperature = policy.eval(), temperature
        self.gen = torch.Generator().manual_seed(seed)

    def act(self, obs, masks, hist) -> np.ndarray:
        logits = self.policy.logits(obs, masks, hist if self.policy.needs_history else None)
        if self.temperature is None:
            return logits.argmax(-1).numpy()
        return torch.multinomial(torch.softmax(logits / self.temperature, -1), 1, generator=self.gen).squeeze(-1).numpy()


@torch.no_grad()
def play_half(a: Player, b: Player, matches: int, seat_a: int, seed: int) -> np.ndarray:
    num_envs = min(256, matches)
    env = BuckshotVecEnv(
        num_envs, seats=2, rounds=3, reward_mode="match_win", controlled_seat=None, seed=seed, num_threads=4, with_history=True
    )
    results: list[float] = []
    wave_idx = 0
    while len(results) < matches:
        wave = min(num_envs, matches - len(results))
        env.reset(seed + wave_idx)
        wave_idx += 1
        done = np.zeros(wave, dtype=bool)
        ret = np.zeros(wave)
        while not done.all():
            obs, masks, hist = torch.as_tensor(env.obs), torch.as_tensor(env.action_masks), torch.as_tensor(env.history)
            is_a = env.acting_seats == seat_a
            actions = np.zeros(num_envs, dtype=np.int64)
            for p, sel in ((a, is_a), (b, ~is_a)):
                if sel.any():
                    idx = np.flatnonzero(sel)
                    actions[idx] = p.act(obs[idx], masks[idx], hist[idx])
            env.step(actions)
            ret[~done] += env.seat_rewards[:wave, seat_a][~done]
            done |= env.terminals[:wave] != 0
        results.extend(ret.tolist())
    return np.array(results)


def balanced(a: Player, b: Player, per_side: int, seed: int) -> dict:
    r0, r1 = play_half(a, b, per_side, 0, seed), play_half(a, b, per_side, 1, seed)
    lo, hi = seed_block_bootstrap_ci90(((r0 + r1) * 0.5 + 1.0) * 0.5, seed=seed)
    both = np.concatenate([r0, r1])
    return {
        "a_score": float(((both + 1) * 0.5).mean()),
        "a_score_ci90": [float(lo), float(hi)],
        "a_wins": int((both > 0).sum()),
        "a_losses": int((both < 0).sum()),
        "ties": int((both == 0).sum()),
        "matches": len(both),
    }


def cmd_h2h(args) -> None:
    temperature = None if args.greedy else args.temperature
    found = mimics(args.checkpoint, load_meta(args.dataset), args.personas)
    players = {persona: Player(p, temperature, 7 + i) for i, (persona, p) in enumerate(found.items())}
    opponents = named_paths(args.opponents)
    for i, (name, path) in enumerate(opponents.items()):
        players[name] = Player(load_checkpoint(path, "cpu")[0], None, 100 + i)
    names = list(players)
    res = {"participants": names, "per_side": args.per_side, "mimic_temperature": temperature, "opponents": "greedy", "pairs": {}}
    started = time.perf_counter()
    for k, (x, y) in enumerate(itertools.combinations(names, 2)):
        if x in opponents and y in opponents:
            continue
        r = balanced(players[x], players[y], args.per_side, seed=20000 + 10 * k)
        res["pairs"][f"{x} vs {y}"] = r
        print(f"[h2h {k}] {x} vs {y}: {r['a_score']:.3f} ({time.perf_counter() - started:.0f}s)", flush=True)
        write(res, args.out)


def category(i: int) -> str:
    n = ACTION_NAMES[i]
    return "steal" if n.startswith("steal") else n


def cmd_regret(args) -> None:
    with np.load(args.eval_set) as z:
        d = {k: z[k] for k in z.files}
    obs, masks, hist = torch.as_tensor(d["obs"]), torch.as_tensor(d["action_masks"]), torch.as_tensor(d["history"])
    regret = (d["best_values"][:, None] - d["move_scores"]) * 100.0
    legal = d["action_masks"] > 0
    regret = np.where(legal, regret, 0.0)
    cat_idx = {c: np.array([category(i) == c for i in range(len(ACTION_NAMES))]) for c in CATEGORIES}
    out = {"eval_set": args.eval_set, "temperature": args.temperature, "states": int(len(obs)), "blunder_pp": BLUNDER_POINTS, "runs": {}}

    def profile(pol) -> dict:
        with torch.no_grad():
            p = torch.softmax(pol.logits(obs, masks, hist if pol.needs_history else None) / args.temperature, -1).numpy()
        g = p.argmax(1)
        gr = regret[np.arange(len(g)), g]
        exp_r = (p * regret).sum(1)
        return {
            "greedy": {
                "mean_regret_pp": float(gr.mean()),
                "blunder_pct": float((gr >= BLUNDER_POINTS).mean() * 100),
                "top1_vs_engine": float((g == d["best_actions"]).mean()),
                **{f"{c.replace(':', '_')}_pct": float(cat_idx[c][g].mean() * 100) for c in CATEGORIES},
            },
            "sampled": {
                "mean_regret_pp": float(exp_r.mean()),
                "blunder_pct": float((p * (regret >= BLUNDER_POINTS)).sum(1).mean() * 100),
                **{f"{c.replace(':', '_')}_pct": float(p[:, cat_idx[c]].sum(1).mean() * 100) for c in CATEGORIES},
            },
        }

    out["engine7_oracle"] = {f"{c.replace(':', '_')}_pct": float(cat_idx[c][d["best_actions"]].mean() * 100) for c in CATEGORIES}
    out["refs"] = {name: profile(load_checkpoint(path, "cpu")[0].eval()) for name, path in named_paths(args.refs).items()}
    meta = load_meta(args.dataset)
    for run, path in named_paths(args.runs).items():
        out["runs"][run] = {persona: profile(p) for persona, p in mimics(path, meta, args.personas).items()}
        print(run, json.dumps({persona: v["sampled"] for persona, v in out["runs"][run].items()})[:2000], flush=True)
    write(out, args.out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--threads", type=int, default=4)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dataset", required=True, help="PREFIX of PREFIX.meta.json, the persona vocabulary")
    common.add_argument("--personas", nargs="*", metavar="MODEL|EFFORT", help="the personas to play (default: all)")
    common.add_argument("--temperature", type=float, default=0.85, help="mimics sample their softmax at this temperature")
    common.add_argument("--out", required=True)
    decoding = argparse.ArgumentParser(add_help=False)
    decoding.add_argument("--greedy", action="store_true", help="mimics play their argmax instead of sampling")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("engine", parents=[common, decoding], formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    e.add_argument("--checkpoint", required=True)
    e.add_argument("--engine", choices=ENGINES, required=True)
    e.add_argument("--blocks", type=int, default=100)
    e.add_argument("--seed", type=int, default=1000)
    h = sub.add_parser("h2h", parents=[common, decoding], formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    h.add_argument("--checkpoint", required=True)
    h.add_argument("--opponents", nargs="*", default=[], metavar="NAME=PATH", help="buckshot_ml checkpoints, played greedy")
    h.add_argument("--per-side", type=int, default=250)
    r = sub.add_parser("regret", parents=[common], formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    r.add_argument("--eval-set", required=True, help="search-labelled .npz with history")
    r.add_argument("--runs", nargs="+", required=True, metavar="NAME=PATH")
    r.add_argument("--refs", nargs="*", default=[], metavar="NAME=PATH", help="buckshot_ml checkpoints profiled alongside")
    args = ap.parse_args()
    torch.set_num_threads(args.threads)
    {"engine": cmd_engine, "h2h": cmd_h2h, "regret": cmd_regret}[args.cmd](args)


if __name__ == "__main__":
    main()
