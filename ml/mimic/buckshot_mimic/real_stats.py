"""Reference statistics of the real arena per LLM persona, for `summary` to compare the mimics with.

    python -m buckshot_mimic.real_stats --db buckshot.sqlite --regret-db regret.sqlite \
        --knowledge-db knowledge.sqlite --out real_stats.json

Every database is opened read-only. The population is the two-seat matches
with `status='completed'` and `replay_status='validated'`; a persona is the raw
`(entrants.model, entrants.effort)` pair.

- Match score is the persona seat's `match_seats.win_share`, with a 90%
  bootstrap interval over matches (10,000 draws, fixed seed). Against the
  engines it counts matches against the entrants `engine-d2` and `engine-d7`;
  the LLM-opponent score counts matches whose other seat has a model.
- Round-win share counts `RoundWon` events, `$.seat` matched to `match_seats.socket`.
- The action profile is the share of agent decisions whose `label` is each
  move (prefixes for steals, jams and shots at the opponent).
- Regret comes from a regret run (`--regret-db`, joined through
  `--knowledge-db`'s decisions and players, as in
  `tools/arena/analysis/regret.py`): searched rows only, in millionths of
  round-win chance, reported in points. A blunder is a regret of 15 points or
  more (`CONTEXT.md`).
- Head-to-head entries exist only for persona pairs that played; the score is the row persona's.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
from collections import Counter, defaultdict

BOOTSTRAP_DRAWS = 10_000
BOOTSTRAP_SEED = 20261129
ENGINES = ("engine-d2", "engine-d7")
PROFILE_LABELS = {
    "Use burner phone": "use_burner_phone",
    "Shoot yourself": "shoot_self",
    "Use magnifying glass": "magnifying_glass",
    "Use beer": "beer",
    "Use handsaw": "handsaw",
    "Use cigarettes": "cigarettes",
    "Use inverter": "inverter",
}
PROFILE_PREFIXES = {"Steal ": "steal", "Shoot Player ": "shoot_opponent", "Jam ": "jam"}
PROFILE_KEYS = [
    "use_burner_phone",
    "steal",
    "shoot_self",
    "shoot_opponent",
    "magnifying_glass",
    "beer",
    "handsaw",
    "cigarettes",
    "inverter",
    "jam",
]
VALID = "m.status='completed' AND m.replay_status='validated'"


def percentile(values: list[float], p: float) -> float:
    values = sorted(values)
    pos = (len(values) - 1) * p
    lo = int(pos)
    hi = min(lo + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (pos - lo)


def ci90(scores: list[float], rng: random.Random) -> list[float] | None:
    if not scores:
        return None
    n = len(scores)
    means = [sum(scores[rng.randrange(n)] for _ in range(n)) / n for _ in range(BOOTSTRAP_DRAWS)]
    return [round(percentile(means, 0.05), 6), round(percentile(means, 0.95), 6)]


def mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 6) if values else None


def profile_key(label: str) -> str | None:
    if label in PROFILE_LABELS:
        return PROFILE_LABELS[label]
    return next((key for prefix, key in PROFILE_PREFIXES.items() if label.startswith(prefix)), None)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--db", required=True, help="the arena SQLite database")
    ap.add_argument("--regret-db", required=True, help="a regret run's SQLite database")
    ap.add_argument("--knowledge-db", required=True, help="the knowledge SQLite database of the same import")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    db = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    db.execute("ATTACH DATABASE ? AS regret", (f"file:{args.regret_db}?mode=ro",))
    db.execute("ATTACH DATABASE ? AS knowledge", (f"file:{args.knowledge_db}?mode=ro",))

    seats_by_match = defaultdict(list)
    for mid, player, socket, share, model, effort, name in db.execute(
        f"""SELECT m.id, s.player, s.socket, s.win_share, e.model, e.effort, e.name
        FROM matches m JOIN match_seats s ON s.match_id=m.id JOIN entrants e ON e.id=s.entrant_id
        WHERE {VALID} ORDER BY m.id, s.position"""
    ):
        seats_by_match[mid].append(
            {
                "player": player,
                "socket": socket,
                "win_share": share,
                "name": name,
                "persona": (model, effort) if model is not None else None,
            }
        )
    games = [(mid, seats) for mid, seats in seats_by_match.items() if len(seats) == 2]
    personas = sorted({seat["persona"] for _, seats in games for seat in seats if seat["persona"] is not None})
    records = defaultdict(list)
    head = defaultdict(list)
    for mid, (a, b) in games:
        for own, opp in ((a, b), (b, a)):
            if own["persona"] is None:
                continue
            score = float(own["win_share"] or 0)
            records[own["persona"]].append({"match_id": mid, "score": score, "opponent": opp["persona"], "opponent_name": opp["name"]})
            if opp["persona"] is not None:
                head[(own["persona"], opp["persona"])].append(score)

    round_wins = defaultdict(Counter)
    for mid, event_json in db.execute(
        f"SELECT e.match_id, e.json FROM events e JOIN matches m ON m.id=e.match_id WHERE {VALID} AND e.kind='RoundWon'"
    ):
        round_wins[mid][json.loads(event_json).get("seat")] += 1

    action_counts = defaultdict(Counter)
    decision_counts = Counter()
    for model, effort, label in db.execute(
        f"""SELECT e.model, e.effort, d.label FROM decisions d
        JOIN matches m ON m.id=d.match_id JOIN match_seats s ON s.match_id=d.match_id AND s.player=d.player
        JOIN entrants e ON e.id=s.entrant_id WHERE {VALID} AND d.by_whom='agent' AND e.model IS NOT NULL"""
    ):
        decision_counts[(model, effort)] += 1
        if key := profile_key(label):
            action_counts[(model, effort)][key] += 1

    regrets = defaultdict(list)
    for model, effort, value in db.execute(
        f"""SELECT p.model, p.effort, r.regret FROM regret.regret r
        JOIN knowledge.decisions d ON d.match_id=r.match_id AND d.ordinal=r.ordinal AND d.by_whom='agent'
        JOIN knowledge.players p ON p.match_id=d.match_id AND p.player=d.player
        JOIN main.matches m ON m.id=r.match_id
        WHERE {VALID} AND r.status='searched' AND r.regret IS NOT NULL"""
    ):
        if model is not None:
            regrets[(model, effort)].append(value / 10_000.0)

    rng = random.Random(BOOTSTRAP_SEED)
    out_personas = {}
    for persona in personas:
        recs = records[persona]
        by_engine = {}
        for engine in ENGINES:
            played = [r for r in recs if r["opponent_name"] == engine]
            scores = [r["score"] for r in played]
            own_rounds = all_rounds = 0
            for r in played:
                wins = round_wins[r["match_id"]]
                own_socket = next(s["socket"] for s in seats_by_match[r["match_id"]] if s["persona"] == persona)
                own_rounds += wins[own_socket]
                all_rounds += sum(wins.values())
            by_engine[engine] = {
                "matches": len(scores),
                "match_score": mean(scores),
                "wins": sum(x == 1 for x in scores),
                "losses": sum(x == 0 for x in scores),
                "ties": sum(x == 0.5 for x in scores),
                "round_win_share": round(own_rounds / all_rounds, 6) if all_rounds else None,
                "match_score_ci90": ci90(scores, rng),
            }
        decisions = decision_counts[persona]
        rv = regrets[persona]
        out_personas[f"{persona[0]}|{persona[1]}"] = {
            "model": persona[0],
            "effort": persona[1],
            "n_matches": len(recs),
            "n_agent_decisions": decisions,
            "vs_engine": by_engine,
            "overall_match_score": mean([r["score"] for r in recs]),
            "llm_opponents_match_score": mean([r["score"] for r in recs if r["opponent"] is not None]),
            "action_profile_percent": {
                k: round(100 * action_counts[persona][k] / decisions, 6) if decisions else None for k in PROFILE_KEYS
            },
            "regret": {
                "scored_decisions": len(rv),
                "mean_points": mean(rv),
                "blunder_percent": round(100 * sum(v >= 15 for v in rv) / len(rv), 6) if rv else None,
            },
        }
    h2h = {}
    for (a, b), scores in sorted(head.items()):
        h2h.setdefault(f"{a[0]}|{a[1]}", {})[f"{b[0]}|{b[1]}"] = {"matches": len(scores), "match_score": mean(scores)}
    with open(args.out, "w") as fh:
        json.dump({"personas": out_personas, "head_to_head": h2h}, fh, indent=2, sort_keys=True)
        fh.write("\n")
    print(f"wrote {args.out}: {len(out_personas)} personas, {len(games)} matches")


if __name__ == "__main__":
    main()
