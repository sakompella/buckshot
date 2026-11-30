"""Paired match-level bootstrap of held-out NLL and top-1 differences between trained models.

    python -m buckshot_mimic.offline_paired --dataset llm-traces --runs ceh=ceh.pt mlp=mlp.pt --out paired.json

The first of `--runs` is the baseline; each other run is reported as `run - baseline`.
"""

from __future__ import annotations

import argparse
import json

import numpy as np
import torch

from .models import load
from .offline_eval import logp_with
from .train import load_dataset, named_paths


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--dataset", required=True, help="PREFIX of PREFIX.npz and PREFIX.meta.json")
    ap.add_argument("--runs", nargs="+", required=True, metavar="NAME=PATH")
    ap.add_argument("--draws", type=int, default=2000)
    ap.add_argument("--threads", type=int, default=6)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    torch.set_num_threads(args.threads)
    data, _ = load_dataset(args.dataset)
    runs = named_paths(args.runs)
    val = np.flatnonzero(data["split"] == 2)
    a = data["action"][val]
    nll, hit = {}, {}
    for name, path in runs.items():
        lp = logp_with(load(path)[0], data, val)
        nll[name] = -lp[np.arange(len(a)), a]
        hit[name] = (lp.argmax(1) == a).astype(float)
    matches, inv = np.unique(data["match_index"][val], return_inverse=True)
    rng = np.random.default_rng(0)
    draws = rng.integers(len(matches), size=(args.draws, len(matches)))
    weights = np.stack([np.bincount(d, minlength=len(matches)) for d in draws])[:, inv]
    base, *others = runs
    out = {"unit": "held-out match", "draws": args.draws, "pairs": {}}
    for name in others:
        for metric, per_row in (("nll", nll), ("top1", hit)):
            diff = per_row[name] - per_row[base]
            boots = (weights * diff).sum(1) / weights.sum(1)
            out["pairs"][f"{name} - {base} {metric}"] = {
                "diff": float(diff.mean()),
                "ci90": [float(np.quantile(boots, 0.05)), float(np.quantile(boots, 0.95))],
            }
    print(json.dumps(out, indent=1))
    with open(args.out, "w") as fh:
        json.dump(out, fh, indent=1)


if __name__ == "__main__":
    main()
