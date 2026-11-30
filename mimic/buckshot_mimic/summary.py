"""Collects the dataset metadata, the training logs and the evaluations into one JSON, against the real arena.

    python -m buckshot_mimic.summary --dataset llm-traces --real real_stats.json --runs ceh=ceh.pt \
        --offline offline.json --paired paired.json --engine engine-d2.json --h2h h2h.json --regret regret.json --out summary.json

`--real` is the output of `buckshot_mimic.real_stats`. Each `--engine` and
`--h2h` file is keyed by its file name (without `.json`); an engine file is
compared with the real matches against the arena entrant of the same depth
(`engine-d2` or `engine-d7`).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import torch

from .models import EFFORT_LOOPS
from .train import load_meta, named_paths


def jl(path: str | None):
    if path is None:
        return None
    with open(path) as fh:
        return json.load(fh)


def pearson(x: np.ndarray, y: np.ndarray) -> float:
    return float(np.corrcoef(x, y)[0, 1])


def ranks(x: np.ndarray) -> np.ndarray:
    """Average ranks (ties share the mean rank)."""
    order = np.argsort(x, kind="stable")
    r = np.empty(len(x))
    r[order] = np.arange(len(x))
    for v in np.unique(x):
        r[x == v] = r[x == v].mean()
    return r


def corr(x, y) -> dict:
    x, y = np.asarray(x, float), np.asarray(y, float)
    out = {
        "n": int(len(x)),
        "mae": float(np.abs(x - y).mean()) if len(x) else None,
        "mean_signed_error_mimic_minus_real": float((x - y).mean()) if len(x) else None,
    }
    if len(x) >= 3:
        out["pearson"] = pearson(x, y)
        out["spearman"] = pearson(ranks(x), ranks(y))
    return out


def engine_compare(mimic: dict, real: dict, min_matches: int = 20) -> dict:
    rows = []
    for p, r in mimic.items():
        rc = real["personas"][p]
        re_ = rc["vs_engine"][f"engine-d{r['depth']}"]
        rows.append(
            {
                "persona": p,
                "mimic_match_score": r["match_win_share"],
                "mimic_ci90": r["match_win_ci90"],
                "mimic_matches": r["matches"],
                "mimic_round_share": r["round_win_share"],
                "real_match_score": re_["match_score"],
                "real_ci90": re_["match_score_ci90"],
                "real_matches": re_["matches"],
                "real_round_share": re_["round_win_share"],
                "real_overall_match_score": rc["overall_match_score"],
                "real_mean_regret_pp": rc["regret"]["mean_points"],
            }
        )
    have = [r for r in rows if r["real_matches"] >= min_matches]
    return {
        "rows": rows,
        f"vs_real_same_engine (personas with >= {min_matches} real matches)": corr(
            [r["mimic_match_score"] for r in have], [r["real_match_score"] for r in have]
        ),
        "personas_compared": [r["persona"] for r in have],
        "rank_vs_real_overall_score (all slate personas)": corr(
            [r["mimic_match_score"] for r in rows], [r["real_overall_match_score"] for r in rows]
        ),
        "vs_real_mean_regret (all slate personas; expect negative)": corr(
            [r["mimic_match_score"] for r in rows], [r["real_mean_regret_pp"] for r in rows]
        ),
    }


def h2h_compare(h2h: dict, real: dict, min_matches: int = 10) -> dict:
    rows = []
    names = h2h["participants"]
    score = {n: [] for n in names}
    for k, r in h2h["pairs"].items():
        a, b = k.split(" vs ")
        score[a].append(r["a_score"])
        score[b].append(1 - r["a_score"])
        rr = real["head_to_head"].get(a, {}).get(b)
        if rr and rr["matches"] >= min_matches:
            rows.append({"pair": k, "mimic": r["a_score"], "real": rr["match_score"], "real_matches": rr["matches"]})
    mimics = [n for n in names if "|" in n]
    rr_mean = {n: float(np.mean(v)) for n, v in score.items()}
    return {
        "pairs_with_real_h2h": rows,
        f"pairwise_vs_real (real >= {min_matches} matches)": corr([r["mimic"] for r in rows], [r["real"] for r in rows]),
        "round_robin_mean_score": rr_mean,
        "mimic_rr_score_vs_real_overall_score": corr(
            [rr_mean[n] for n in mimics], [real["personas"][n]["overall_match_score"] for n in mimics]
        ),
        "mimic_rr_score_vs_real_llm_opponents_score": corr(
            [rr_mean[n] for n in mimics], [real["personas"][n]["llm_opponents_match_score"] for n in mimics]
        ),
        "vs_opponents": {k: v for k, v in h2h["pairs"].items() if not all("|" in n for n in k.split(" vs "))},
    }


def regret_compare(reg: dict, real: dict) -> dict:
    out = {"engine7_oracle_profile": reg["engine7_oracle"], "refs": reg["refs"], "runs": {}}
    for run, per in reg["runs"].items():
        personas = list(per)
        rr = [real["personas"][p]["regret"]["mean_points"] for p in personas]
        rb = [real["personas"][p]["regret"]["blunder_percent"] for p in personas]
        rp = [real["personas"][p]["action_profile_percent"] for p in personas]
        out["runs"][run] = {
            "per_persona": {
                p: {
                    **per[p],
                    "real": {
                        "mean_regret_pp": rr[i],
                        "blunder_pct": rb[i],
                        "use_phone_pct": rp[i]["use_burner_phone"],
                        "steal_pct": rp[i]["steal"],
                        "shoot_self_pct": rp[i]["shoot_self"],
                    },
                }
                for i, p in enumerate(personas)
            },
            "sampled_regret_vs_real_regret": corr([per[p]["sampled"]["mean_regret_pp"] for p in personas], rr),
            "sampled_blunder_vs_real_blunder": corr([per[p]["sampled"]["blunder_pct"] for p in personas], rb),
            "greedy_regret_vs_real_regret": corr([per[p]["greedy"]["mean_regret_pp"] for p in personas], rr),
        }
    return out


def offline_tables(off: dict, meta: dict) -> dict:
    """Adds row-weighted per-effort and per-model tables; keeps the looped model's loops up to each row's own count."""
    loops = dict(zip(meta["efforts"], EFFORT_LOOPS, strict=True))
    for res in off["models"].values():
        for key, part in (("per_effort", 1), ("per_model", 0)):
            acc = {}
            for persona, pc in res["per_persona"].items():
                d = acc.setdefault(persona.split("|")[part], [0.0, 0.0, 0.0, 0])
                d[0] += pc["nll"] * pc["n"]
                d[1] += pc["top1"] * pc["n"]
                d[2] += pc["top3"] * pc["n"]
                d[3] += pc["n"]
            res[key] = {k: {"n": v[3], "nll": v[0] / v[3], "top1": v[1] / v[3], "top3": v[2] / v[3]} for k, v in acc.items()}
        if "per_loop_by_effort" in res:
            res["per_loop_by_effort"] = {
                e: {t: v for t, v in d.items() if int(t) <= loops[e]} for e, d in res["per_loop_by_effort"].items()
            }
    return off


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--dataset", required=True, help="PREFIX of PREFIX.meta.json")
    ap.add_argument("--real", required=True, help="real_stats.json")
    ap.add_argument("--runs", nargs="*", default=[], metavar="NAME=PATH", help="buckshot_mimic.train checkpoints")
    ap.add_argument("--offline", help="offline_eval output")
    ap.add_argument("--paired", help="offline_paired output")
    ap.add_argument("--engine", nargs="*", default=[], help="online engine outputs")
    ap.add_argument("--h2h", nargs="*", default=[], help="online h2h outputs")
    ap.add_argument("--regret", help="online regret output")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    meta = load_meta(args.dataset)
    real = jl(args.real)
    training = {}
    for name, path in named_paths(args.runs).items():
        ck = torch.load(path, map_location="cpu", weights_only=False)
        training[name] = {
            "checkpoint": path,
            "args": ck["args"],
            "init": ck["init"],
            "best_epoch": ck["best_epoch"],
            "best_dev_nll": ck["best_dev_nll"],
            "log": ck["log"],
        }
    out = {
        "dataset": {
            "split": meta["split"],
            "validation": meta["validation"],
            "extraction": meta["extraction"],
            "n_models": len(meta["models"]),
            "n_personas": len(meta["personas"]),
        },
        "training": training,
        "engine": {Path(p).stem: engine_compare(jl(p), real) for p in args.engine},
        "h2h": {Path(p).stem: h2h_compare(jl(p), real) for p in args.h2h},
    }
    if args.offline:
        out["offline"] = offline_tables(jl(args.offline), meta)
    if args.paired:
        out["offline_paired_bootstrap"] = jl(args.paired)
    if args.regret:
        out["depth7_oracle"] = regret_compare(jl(args.regret), real)
    with open(args.out, "w") as fh:
        json.dump(out, fh, indent=1)
    print("wrote", args.out)


if __name__ == "__main__":
    main()
