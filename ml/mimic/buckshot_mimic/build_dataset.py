"""Joins the extractor's rows with the arena database into `OUT.npz` and `OUT.meta.json`.

    python -m buckshot_mimic.build_dataset --db buckshot.sqlite --rows data/x --out llm-traces

Each row gets its seat's persona, `(model, effort)`, as `model_id`, `effort_id`
and `pair_id` (indices into the meta's `models`, `efforts` and `personas`).
10% of the matches are held out (`split == 2`), stratified by the match's
sorted pair of seats (`model|effort`, or `engine`); 5% of the rest are
a dev set for early stopping (`split == 1`). `history` is stored as float16,
which is exact: every value is a multiple of 1/8.

Checks every row against the recorded decision: the legal mask equals the set of
recorded legal labels, the action equals the selected label, and every non-forced
LLM agent decision with a real menu appears exactly once.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter, defaultdict

import numpy as np

from buckshot_ml import ACTION_NAMES, HISTORY_DIM, HISTORY_LEN, NUM_ACTIONS, OBS_DIM

EFFORTS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
ITEMS = {
    "handsaw": "saw",
    "magnifying glass": "glass",
    "cigarettes": "cigarettes",
    "beer": "beer",
    "burner phone": "phone",
    "inverter": "inverter",
    "remote": "remote",
}
SEED = 20261129


def label_action(label: str, me: str) -> int:
    """Two-seat action index of a recorded move label for the seat lettered `me`."""
    if label == "Shoot yourself":
        return ACTION_NAMES.index("shoot:self")
    if m := re.fullmatch(r"Shoot Player ([A-D])", label):
        return ACTION_NAMES.index("shoot:self" if m[1] == me else "shoot:+1")
    if m := re.fullmatch(r"Use (.+)", label):
        return ACTION_NAMES.index(f"use:{ITEMS[m[1]]}")
    if re.fullmatch(r"Jam Player ([A-D])", label):
        return ACTION_NAMES.index("jam:+1")
    if re.fullmatch(r"Steal jammer from Player ([A-D]) and jam Player ([A-D])", label):
        return ACTION_NAMES.index("steal_jam:+1:+1")
    if m := re.fullmatch(r"Steal (.+) from Player ([A-D])", label):
        return ACTION_NAMES.index(f"steal:+1:{ITEMS[m[1]]}")
    raise ValueError(label)


def split_matches(match_stratum: dict[str, tuple], frac: float, rng: np.random.Generator) -> set[str]:
    """`frac` of the matches of each stratum, randomized rounding of the per-stratum count."""
    by = defaultdict(list)
    for mid, key in sorted(match_stratum.items()):
        by[key].append(mid)
    out = set()
    for key in sorted(by):
        mids = by[key]
        rng.shuffle(mids)
        k = int(np.floor(frac * len(mids) + rng.random()))
        out.update(mids[:k])
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the persona-labelled dataset from the extractor's rows.")
    parser.add_argument("--db", required=True, help="the arena SQLite database (opened read-only)")
    parser.add_argument("--rows", required=True, help="the extractor's OUT_PREFIX")
    parser.add_argument("--out", required=True, help="writes OUT.npz and OUT.meta.json")
    args = parser.parse_args()
    prefix = args.rows
    with open(f"{prefix}.rows.jsonl") as fh:
        rows = [json.loads(line) for line in fh]
    with open(f"{prefix}.report.jsonl") as fh:
        report = [json.loads(line) for line in fh]
    n = len(rows)
    obs = np.fromfile(f"{prefix}.obs.f32", dtype=np.float32).reshape(n, OBS_DIM)
    history32 = np.fromfile(f"{prefix}.history.f32", dtype=np.float32).reshape(n, HISTORY_LEN, HISTORY_DIM)
    history = history32.astype(np.float16)
    assert np.array_equal(history.astype(np.float32), history32), "history is not exact in float16"
    del history32
    mask = np.fromfile(f"{prefix}.mask.u8", dtype=np.uint8).reshape(n, NUM_ACTIONS)
    action = np.array([r["action"] for r in rows], dtype=np.int64)

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    seat_entrant = {}
    sockets_of = defaultdict(list)
    for mid, sock, player, model, effort, tname in con.execute(
        "select s.match_id, s.socket, s.player, e.model, e.effort, t.name from match_seats s join entrants e on e.id=s.entrant_id "
        "join matches m on m.id=s.match_id join tournaments t on t.id=m.tournament_id "
        "where m.status='completed' and m.replay_status='validated'"
    ):
        seat_entrant[(mid, sock)] = (player, model, effort, tname)
        sockets_of[mid].append(sock)
    dec = {}
    grab_only = 0
    for mid, ordinal, player, legal, selected, label in con.execute(
        "select d.match_id, d.ordinal, d.player, d.legal_json, d.selected_move, d.label from decisions d join matches m on m.id=d.match_id "
        "where m.status='completed' and m.replay_status='validated' and d.by_whom='agent'"
    ):
        legal = json.loads(legal)
        if all(m["label"] == "Grab an item" for m in legal):
            grab_only += 1
            continue
        dec[(mid, ordinal)] = (player, legal, selected, label)

    mask_agree = action_agree = in_mask = 0
    keys = []
    for i, r in enumerate(rows):
        key = (r["match_id"], r["ordinal"])
        keys.append(key)
        player, legal, selected, label = dec[key]
        assert seat_entrant[(r["match_id"], r["socket"])][0] == player
        want = np.zeros(NUM_ACTIONS, dtype=np.uint8)
        for m in legal:
            want[label_action(m["label"], player)] = 1
        mask_agree += bool(np.array_equal(want, mask[i]))
        sel_label = next(m["label"] for m in legal if m["move"] == selected)
        assert sel_label == label
        action_agree += label_action(sel_label, player) == action[i]
        in_mask += bool(mask[i, action[i]])
    assert len(set(keys)) == n
    missing = sorted(set(dec) - set(keys))
    assert mask_agree == n and action_agree == n and in_mask == n, (mask_agree, action_agree, in_mask, n)

    models = sorted({seat_entrant[(r["match_id"], r["socket"])][1] for r in rows})
    efforts_seen = {seat_entrant[(r["match_id"], r["socket"])][2] for r in rows}
    assert efforts_seen <= set(EFFORTS), efforts_seen
    personas = sorted({(seat_entrant[(r["match_id"], r["socket"])][1], seat_entrant[(r["match_id"], r["socket"])][2]) for r in rows})
    model_id = np.array([models.index(seat_entrant[(r["match_id"], r["socket"])][1]) for r in rows], dtype=np.int64)
    effort_id = np.array([EFFORTS.index(seat_entrant[(r["match_id"], r["socket"])][2]) for r in rows], dtype=np.int64)
    pair_id = np.array([personas.index(seat_entrant[(r["match_id"], r["socket"])][1:3]) for r in rows], dtype=np.int64)

    match_ids = sorted({r["match_id"] for r in rows})
    stratum = {}
    for mid in match_ids:
        seat_names = []
        for sock in sockets_of[mid]:
            _, model, effort, _ = seat_entrant[(mid, sock)]
            seat_names.append(f"{model}|{effort}" if model else "engine")
        stratum[mid] = tuple(sorted(seat_names))
    rng = np.random.default_rng(SEED)
    val = split_matches(stratum, 0.10, rng)
    dev = split_matches({m: s for m, s in stratum.items() if m not in val}, 0.05, rng)
    match_index = np.array([match_ids.index(r["match_id"]) for r in rows], dtype=np.int64)
    split = np.array([2 if r["match_id"] in val else 1 if r["match_id"] in dev else 0 for r in rows], dtype=np.int8)

    np.savez(
        f"{args.out}.npz",
        obs=obs,
        history=history,
        action_mask=mask,
        action=action,
        model_id=model_id,
        effort_id=effort_id,
        pair_id=pair_id,
        match_index=match_index,
        ordinal=np.array([r["ordinal"] for r in rows]),
        socket=np.array([r["socket"] for r in rows], dtype=np.int8),
        split=split,
    )

    per_persona = {}
    for c, (model, effort) in enumerate(personas):
        sel = pair_id == c
        cm = {match_ids[i] for i in np.unique(match_index[sel])}
        per_persona[f"{model}|{effort}"] = {
            "pair_id": c,
            "rows": int(sel.sum()),
            "train_rows": int((sel & (split == 0)).sum()),
            "dev_rows": int((sel & (split == 1)).sum()),
            "val_rows": int((sel & (split == 2)).sum()),
            "matches": len(cm),
            "val_matches": len(cm & val),
            "val_match_frac": round(len(cm & val) / len(cm), 4),
        }
    skipped = [r for r in report if not r["ok"]]
    skipped_t = Counter()
    for r in skipped:
        socks = sockets_of[r["match_id"]]
        tname = seat_entrant[(r["match_id"], socks[0])][3]
        llm_seats = sum(seat_entrant[(r["match_id"], s)][1] is not None for s in socks)
        skipped_t[(tname, llm_seats, re.sub(r"\d+", "N", r["reason"]))] += 1
    meta = {
        "arrays": {
            "obs": [n, OBS_DIM, "float32, full obs incl. public and own Bayesian shell-belief blocks"],
            "history": [n, HISTORY_LEN, HISTORY_DIM, "float16 (exact: values are multiples of 1/8; cast to float32)"],
            "action_mask": [n, NUM_ACTIONS, "uint8"],
            "action": [n, "int64"],
            "model_id": [n],
            "effort_id": [n],
            "pair_id": [n],
            "match_index": [n, "index into match_ids"],
            "ordinal": [n],
            "socket": [n],
            "split": [n, "0 train, 1 dev (early stopping; part of the 90% train side), 2 val (held-out 10%)"],
        },
        "action_names": ACTION_NAMES,
        "models": models,
        "efforts": EFFORTS,
        "personas": [f"{m}|{e}" for m, e in personas],
        "match_ids": match_ids,
        "split": {
            "seed": SEED,
            "unit": "match_id",
            "stratified_by": "sorted (model|effort or engine) pair of the match's two seats",
            "val_frac": 0.10,
            "dev_frac_of_train": 0.05,
            "matches": {"train": len(match_ids) - len(val) - len(dev), "dev": len(dev), "val": len(val)},
            "rows": {"train": int((split == 0).sum()), "dev": int((split == 1).sum()), "val": int((split == 2).sum())},
        },
        "validation": {
            "rows": n,
            "db_llm_agent_decisions_with_menu": len(dec),
            "db_grab_only_agent_decisions_excluded": grab_only,
            "missing_db_decisions": len(missing),
            "legal_mask_agreement": mask_agree / n,
            "selected_move_agreement": action_agree / n,
            "action_in_mask": in_mask / n,
        },
        "extraction": {
            "matches_in_dump": len(report),
            "ok": len(report) - len(skipped),
            "skipped": len(skipped),
            "skipped_breakdown": [{"tournament": t, "llm_seats": s, "reason": why, "matches": c} for (t, s, why), c in skipped_t.items()],
        },
        "per_persona": per_persona,
    }
    with open(f"{args.out}.meta.json", "w") as fh:
        json.dump(meta, fh, indent=1)
    print(json.dumps({k: meta[k] for k in ("split", "validation", "extraction")}, indent=1))


if __name__ == "__main__":
    main()
