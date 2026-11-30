"""Offline fidelity on the held-out matches (`split == 2`).

    python -m buckshot_mimic.offline_eval --dataset llm-traces --runs ceh=ceh.pt mlp=mlp.pt \
        --refs ppo-eh=ppo-eh.pt --personas "model-a|xhigh" "model-b|off" --out offline.json

For each `--runs NAME=PATH` model: top-1, top-3, NLL and calibration, overall
and per persona, with each persona's predicted and real action profile; the same
metrics with the personas shuffled across rows; and, on identical states, how
often each pair of `--personas` disagree (argmax and total variation). A
looped model also gets its NLL after every loop, per effort. `--refs` scores
unconditioned `buckshot_rl` checkpoints on the same rows.
"""

from __future__ import annotations

import argparse
import itertools
import json

import numpy as np
import torch

from buckshot_rl.policy import load_checkpoint

from .models import final_logits, load
from .train import batch, forward, load_dataset, named_paths


def category(name: str) -> str:
    if name == "shoot:self":
        return "shoot_self"
    if name.startswith("shoot:"):
        return "shoot_opponent"
    if name.startswith("use:"):
        return name.replace(":", "_")
    if name.startswith("jam"):
        return "jam"
    return "steal"


def ece(conf: np.ndarray, correct: np.ndarray, bins: int = 15) -> float:
    edges = np.linspace(0, 1, bins + 1)
    which = np.clip(np.digitize(conf, edges[1:-1]), 0, bins - 1)
    total = 0.0
    for b in range(bins):
        sel = which == b
        if sel.any():
            total += sel.mean() * abs(conf[sel].mean() - correct[sel].mean())
    return float(total)


def metrics(logp: np.ndarray, a: np.ndarray) -> dict:
    p = np.exp(logp)
    top = np.argsort(-logp, 1)
    correct = top[:, 0] == a
    return {
        "n": int(len(a)),
        "top1": float(correct.mean()),
        "top3": float((top[:, :3] == a[:, None]).any(1).mean()),
        "nll": float(-logp[np.arange(len(a)), a].mean()),
        "ece_top1": ece(p.max(1), correct),
        "mean_conf": float(p.max(1).mean()),
    }


@torch.no_grad()
def logp_with(model, data, idx, persona=None, bs=4096):
    """Log-probs; `persona` (model_id, effort_id, pair_id) arrays override the rows' own."""
    out = []
    for s in range(0, len(idx), bs):
        b = batch(data, idx[s : s + bs])
        if persona is not None:
            for k, v in zip(("model_id", "effort_id", "pair_id"), persona, strict=True):
                b[k] = torch.as_tensor(v[s : s + bs])
        logits = final_logits(model, forward(model, b), b["effort_id"])
        out.append(torch.log_softmax(logits, -1).numpy())
    return np.concatenate(out)


@torch.no_grad()
def looped_per_loop(model, data, idx, bs=4096):
    """NLL and top-1 after every loop t, by effort.

    A row stays frozen after its own loop count, so only t up to that count is informative (`summary` keeps those).
    """
    res = {}
    for s in range(0, len(idx), bs):
        b = batch(data, idx[s : s + bs])
        outs = forward(model, b)
        e = b["effort_id"].numpy()
        a = b["action"].numpy()
        for t, o in enumerate(outs):
            lp = torch.log_softmax(o, -1).numpy()
            for eff in np.unique(e):
                sel = e == eff
                d = res.setdefault(int(eff), {}).setdefault(t + 1, [0.0, 0, 0])
                d[0] += float(-lp[sel, a[sel]].sum())
                d[1] += int((lp[sel].argmax(1) == a[sel]).sum())
                d[2] += int(sel.sum())
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--dataset", required=True, help="PREFIX of PREFIX.npz and PREFIX.meta.json")
    ap.add_argument("--runs", nargs="+", required=True, metavar="NAME=PATH", help="buckshot_mimic.train checkpoints")
    ap.add_argument("--refs", nargs="*", default=[], metavar="NAME=PATH", help="unconditioned buckshot_rl checkpoints")
    ap.add_argument(
        "--personas", nargs="*", default=[], metavar="MODEL|EFFORT", help="personas whose predictions are compared on identical states"
    )
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    torch.set_num_threads(args.threads)
    data, meta = load_dataset(args.dataset)
    val = np.flatnonzero(data["split"] == 2)
    a = data["action"][val]
    dataset_personas = meta["personas"]
    pair = data["pair_id"][val]
    names = meta["action_names"]
    cats = sorted({category(n) for n in names})
    cat_of = np.array([cats.index(category(n)) for n in names])
    out = {"val_rows": int(len(val)), "val_matches": meta["split"]["matches"]["val"], "models": {}, "references": {}}

    for ref, path in named_paths(args.refs).items():
        pol, _ = load_checkpoint(path, "cpu")
        pol.eval()
        lps = []
        with torch.no_grad():
            for s in range(0, len(val), 4096):
                b = batch(data, val[s : s + 4096])
                lps.append(torch.log_softmax(pol.logits(b["obs"], b["mask"], b["history"]), -1).numpy())
        lp = np.concatenate(lps)
        out["references"][ref] = {
            "overall": metrics(lp, a),
            "per_persona": {dataset_personas[c]: metrics(lp[pair == c], a[pair == c]) for c in np.unique(pair)},
        }
        print(ref, out["references"][ref]["overall"], flush=True)

    rng = np.random.default_rng(0)
    for name, path in named_paths(args.runs).items():
        model, ck = load(path)
        lp = logp_with(model, data, val)
        res = {
            "best_epoch": ck["best_epoch"],
            "best_dev_nll": ck["best_dev_nll"],
            "epochs_run": len(ck["log"]),
            "params": sum(p.numel() for n, p in model.named_parameters() if not n.startswith("critic.")),
            "overall": metrics(lp, a),
            "per_persona": {},
        }
        p = np.exp(lp)
        for c in np.unique(pair):
            sel = pair == c
            m = metrics(lp[sel], a[sel])
            pred = np.array([p[sel][:, cat_of == k].sum(1).mean() for k in range(len(cats))])
            real = np.bincount(cat_of[a[sel]], minlength=len(cats)) / sel.sum()
            m["action_profile_tv"] = float(0.5 * np.abs(pred - real).sum())
            m["action_profile_pred"] = dict(zip(cats, np.round(pred * 100, 2).tolist(), strict=True))
            m["action_profile_real"] = dict(zip(cats, np.round(real * 100, 2).tolist(), strict=True))
            res["per_persona"][dataset_personas[c]] = m
        perm = rng.permutation(len(val))
        shuffled = tuple(data[k][val][perm] for k in ("model_id", "effort_id", "pair_id"))
        res["persona_shuffled"] = metrics(logp_with(model, data, val, shuffled), a)
        preds, probs = {}, {}
        for persona in args.personas:
            mdl, eff = persona.split("|")
            ids = (
                np.full(len(val), meta["models"].index(mdl)),
                np.full(len(val), meta["efforts"].index(eff)),
                np.full(len(val), dataset_personas.index(persona)),
            )
            lp_persona = logp_with(model, data, val, ids)
            preds[persona], probs[persona] = lp_persona.argmax(1), np.exp(lp_persona)
        pairs = {}
        for x, y in itertools.combinations(args.personas, 2):
            pairs[f"{x} vs {y}"] = {
                "argmax_disagree_pct": float((preds[x] != preds[y]).mean() * 100),
                "mean_tv": float(0.5 * np.abs(probs[x] - probs[y]).sum(1).mean()),
            }
        if args.personas:
            first = preds[args.personas[0]]
            any_disagree = np.any([preds[persona] != first for persona in args.personas], axis=0)
            res["counterfactual"] = {
                "personas": args.personas,
                "pairs": pairs,
                "any_disagree_pct": float(any_disagree.mean() * 100),
                "greedy_profile_pct": {
                    persona: dict(
                        zip(
                            cats,
                            np.round(np.bincount(cat_of[preds[persona]], minlength=len(cats)) / len(val) * 100, 2).tolist(),
                            strict=True,
                        )
                    )
                    for persona in args.personas
                },
            }
        if ck["arch_key"] == "looped":
            per = looped_per_loop(model, data, val)
            res["per_loop_by_effort"] = {
                meta["efforts"][e]: {t: {"nll": v[0] / v[2], "top1": v[1] / v[2], "n": v[2]} for t, v in d.items()} for e, d in per.items()
            }
        out["models"][name] = res
        print(name, res["overall"], "shuffled:", res["persona_shuffled"]["nll"], flush=True)
    with open(args.out, "w") as fh:
        json.dump(out, fh, indent=1)


if __name__ == "__main__":
    main()
