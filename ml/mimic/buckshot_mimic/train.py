"""Cross-entropy behaviour cloning of a persona-conditioned policy on the dataset of `build_dataset`.

    python -m buckshot_mimic.train --dataset llm-traces --arch ceh --out ceh.pt
    python -m buckshot_mimic.train --dataset llm-traces --arch ceh --init sft-eh.pt --lr 5e-4 --out ceh-warm.pt

Trains on `split == 0` with AdamW and keeps the epoch with the lowest dev
(`split == 1`) NLL, stopping after `--patience` epochs without a better one.
`--init` loads an `entity_history` checkpoint into every shared weight; only
the persona (and loop) embeddings start fresh.
"""

from __future__ import annotations

import argparse
import json
import time

import numpy as np
import torch
import torch.nn.functional as F

from .models import ARCHS, EFFORT_LOOPS, build, final_logits


def load_meta(prefix: str) -> dict:
    with open(f"{prefix}.meta.json") as fh:
        return json.load(fh)


def load_dataset(prefix: str) -> tuple[dict[str, np.ndarray], dict]:
    """The arrays of `PREFIX.npz` and the metadata of `PREFIX.meta.json`."""
    with np.load(f"{prefix}.npz") as z:
        data = {k: z[k] for k in z.files}
    return data, load_meta(prefix)


def named_paths(items: list[str]) -> dict[str, str]:
    """`NAME=PATH` arguments as a dict."""
    return dict(item.split("=", 1) for item in items)


def vocab_sizes(meta: dict) -> tuple[int, int, int]:
    return len(meta["models"]), len(meta["efforts"]), len(meta["personas"])


def batch(data: dict[str, np.ndarray], idx: np.ndarray) -> dict[str, torch.Tensor]:
    return {
        "obs": torch.from_numpy(data["obs"][idx]),
        "history": torch.from_numpy(data["history"][idx].astype(np.float32)),
        "mask": torch.from_numpy(data["action_mask"][idx]),
        "action": torch.from_numpy(data["action"][idx]),
        "model_id": torch.from_numpy(data["model_id"][idx]),
        "effort_id": torch.from_numpy(data["effort_id"][idx]),
        "pair_id": torch.from_numpy(data["pair_id"][idx]),
    }


def forward(model, b):
    return model.persona_logits(b["obs"], b["mask"], b["history"], b["model_id"], b["effort_id"], b["pair_id"])


def loss_of(model, outs, b) -> torch.Tensor:
    if len(outs) == 1:
        return F.cross_entropy(outs[0], b["action"])
    per = torch.stack([F.cross_entropy(o, b["action"], reduction="none") for o in outs], 1)
    return (per * model.loop_weights(b["effort_id"], len(outs))).sum(1).mean()


@torch.no_grad()
def predict(model, data, idx: np.ndarray, bs: int = 4096) -> np.ndarray:
    """Log-probabilities (N, 44) at each row's final loop."""
    model.eval()
    out = []
    for s in range(0, len(idx), bs):
        b = batch(data, idx[s : s + bs])
        logits = final_logits(model, forward(model, b), b["effort_id"])
        out.append(torch.log_softmax(logits, -1).numpy())
    return np.concatenate(out)


def epoch_batches(train_idx: np.ndarray, data, args, rng: np.random.Generator) -> list[np.ndarray]:
    """Shuffled batches; the looped model's batches hold one loop count each, so a batch costs its own loops."""
    if args.arch != "looped":
        perm = rng.permutation(train_idx)
        return [np.sort(perm[s : s + args.batch_size]) for s in range(0, len(perm), args.batch_size)]
    loops = np.asarray(EFFORT_LOOPS)[data["effort_id"][train_idx]]
    out = []
    for t in np.unique(loops):
        perm = rng.permutation(train_idx[loops == t])
        out += [np.sort(perm[s : s + args.batch_size]) for s in range(0, len(perm), args.batch_size)]
    return [out[i] for i in rng.permutation(len(out))]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--dataset", required=True, help="PREFIX of PREFIX.npz and PREFIX.meta.json")
    ap.add_argument("--arch", choices=ARCHS, required=True)
    ap.add_argument("--init", default=None, help="EntityHistoryPolicy checkpoint to warm-start the shared weights from")
    ap.add_argument("--out", required=True)
    ap.add_argument("--epochs", type=int, default=30)
    ap.add_argument("--patience", type=int, default=4)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--batch-size", type=int, default=512)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--max-batches", type=int, default=0, help="per epoch; 0 runs every batch")
    args = ap.parse_args()
    torch.set_num_threads(args.threads)
    torch.manual_seed(args.seed)
    data, meta = load_dataset(args.dataset)
    sizes = vocab_sizes(meta)
    model = build(args.arch, *sizes)
    init_report = None
    if args.init:
        ck = torch.load(args.init, map_location="cpu", weights_only=True)
        if ck["arch"] != "entity_history":
            raise ValueError(f"--init needs an entity_history checkpoint, not {ck['arch']}")
        res = model.load_state_dict(ck["state_dict"], strict=False)
        new = [k for k in res.missing_keys if not k.startswith(("persona.", "loop_emb"))]
        if res.unexpected_keys or new:
            raise ValueError(f"--init does not fit: unexpected {res.unexpected_keys}, missing {new}")
        init_report = {"from": args.init, "missing (new)": res.missing_keys, "policy": ck["policy"]}
        print("warm start:", init_report, flush=True)
    train_idx = np.flatnonzero(data["split"] == 0)
    dev_idx = np.flatnonzero(data["split"] == 1)
    opt = torch.optim.AdamW([p for n, p in model.named_parameters() if not n.startswith("critic.")], lr=args.lr, weight_decay=1e-4)
    rng = np.random.default_rng(args.seed)
    best = (float("inf"), -1, None)
    log = []
    for epoch in range(1, args.epochs + 1):
        model.train()
        started = time.perf_counter()
        total, count = 0.0, 0
        for k, rows in enumerate(epoch_batches(train_idx, data, args, rng)):
            if args.max_batches and k >= args.max_batches:
                break
            b = batch(data, rows)
            loss = loss_of(model, forward(model, b), b)
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            total += float(loss.detach()) * len(b["action"])
            count += len(b["action"])
        logp = predict(model, data, dev_idx)
        a = data["action"][dev_idx]
        dev_nll = float(-logp[np.arange(len(a)), a].mean())
        dev_acc = float((logp.argmax(1) == a).mean())
        row = {
            "epoch": epoch,
            "train_loss": round(total / count, 5),
            "dev_nll": round(dev_nll, 5),
            "dev_top1": round(dev_acc, 4),
            "sec": round(time.perf_counter() - started, 1),
        }
        log.append(row)
        print(json.dumps(row), flush=True)
        if dev_nll < best[0]:
            best = (dev_nll, epoch, {k: v.clone() for k, v in model.state_dict().items()})
        elif epoch - best[1] >= args.patience:
            break
    torch.save(
        {
            "arch_key": args.arch,
            "vocab_sizes": sizes,
            "state_dict": best[2],
            "best_epoch": best[1],
            "best_dev_nll": best[0],
            "log": log,
            "args": vars(args),
            "init": init_report,
        },
        args.out,
    )
    print(f"final best_epoch={best[1]} dev_nll={best[0]:.5f}", flush=True)


if __name__ == "__main__":
    main()
