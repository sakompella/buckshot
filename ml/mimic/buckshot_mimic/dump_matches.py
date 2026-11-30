"""Dumps completed, replay-validated arena matches as JSONL for `buckshot-mimic-extract`.

    python -m buckshot_mimic.dump_matches --db buckshot.sqlite --out matches.jsonl

Each line: {match_id, sockets: {letter: socket}, expected: [note...], decisions: [...]}.
`expected` interleaves public events and secrets as the machine emits them: the
secrets told at `at == i` come right before event i. A decision's `moves` are its
legal labels parsed into move descriptors (sockets, not letters).
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys

ITEMS = {
    "burner phone": "Phone",
    "magnifying glass": "Glass",
    "handsaw": "Saw",
    "beer": "Beer",
    "cigarettes": "Cigarettes",
    "inverter": "Inverter",
    "jammer": "Jammer",
    "adrenaline": "Adrenaline",
    "remote": "Remote",
}
ITEM_RE = "|".join(re.escape(k) for k in ITEMS)


def parse_move(label: str, me: int, sockets: dict[str, int]) -> dict:
    if label == "Shoot yourself":
        return {"k": "Shoot", "t": me}
    if m := re.fullmatch(r"Shoot Player ([A-D])", label):
        return {"k": "Shoot", "t": sockets[m[1]]}
    if m := re.fullmatch(rf"Use ({ITEM_RE})", label):
        return {"k": "Use", "i": ITEMS[m[1]]}
    if m := re.fullmatch(r"Jam Player ([A-D])", label):
        return {"k": "Jam", "t": sockets[m[1]]}
    if m := re.fullmatch(r"Steal jammer from Player ([A-D]) and jam Player ([A-D])", label):
        return {"k": "StealJam", "o": sockets[m[1]], "t": sockets[m[2]]}
    if m := re.fullmatch(rf"Steal ({ITEM_RE}) from Player ([A-D])", label):
        return {"k": "Steal", "o": sockets[m[2]], "i": ITEMS[m[1]]}
    raise ValueError(f"unparsed label {label!r}")


def match_line(con: sqlite3.Connection, mid: str) -> dict:
    sockets = dict(con.execute("select player, socket from match_seats where match_id=? order by position", (mid,)).fetchall())
    events = [json.loads(j) for (j,) in con.execute("select json from events where match_id=? order by idx", (mid,))]
    told: dict[int, list] = {}
    for socket, at, js in con.execute("select socket, at, json from secrets where match_id=? order by idx", (mid,)):
        told.setdefault(at, []).append({"_tag": "Told", "socket": socket, "secret": json.loads(js)})
    expected = []
    for i, ev in enumerate(events):
        expected.extend(told.pop(i, []))
        expected.append(ev)
    expected.extend(told.pop(len(events), []))
    decisions = []
    for ordinal, player, by, legal, selected, eb in con.execute(
        "select ordinal, player, by_whom, legal_json, selected_move, events_before from decisions "
        "where match_id=? and by_whom != 'forced' order by ordinal",
        (mid,),
    ):
        me = sockets[player]
        legal_moves = json.loads(legal)
        if all(m["label"] == "Grab an item" for m in legal_moves):
            continue
        labels = {m["move"]: m["label"] for m in legal_moves}
        decisions.append(
            {
                "ordinal": ordinal,
                "socket": me,
                "by": by,
                "events_before": eb,
                "moves": [parse_move(m["label"], me, sockets) for m in legal_moves],
                "selected": parse_move(labels[selected], me, sockets),
            }
        )
    unplaced = sum(len(v) for v in told.values())
    return {"match_id": mid, "sockets": sockets, "expected": expected, "decisions": decisions, "secrets_unplaced": unplaced}


def main() -> None:
    parser = argparse.ArgumentParser(description="Dump arena matches for buckshot-mimic-extract.")
    parser.add_argument("--db", required=True, help="the arena SQLite database (opened read-only)")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    matches = [r[0] for r in con.execute("select id from matches where status='completed' and replay_status='validated' order by id")]
    with open(args.out, "w", encoding="utf-8") as out:
        for n, mid in enumerate(matches):
            out.write(json.dumps(match_line(con, mid)) + "\n")
            if n % 500 == 0:
                print(f"dumped {n}/{len(matches)}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
