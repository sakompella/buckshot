#!/usr/bin/env python3
"""Mean and 90th-percentile regret per config, and where regret sits relative to the next reload.

Reads the regret file (tools/arena/score_regret.py writes it) and the knowledge database (web/scripts/arena-knowledge.ts) of the
analysis database set (database_set.py) and prints markdown tables. With --doc FILE the tables replace the text between the tables markers of
that file. A config is a model with its effort. Regret is in percentage points of the deciding player's chance to win the
round. Excluded matches (a DeepSeek seat), unfinished matches and forced or fallback moves are left out.

    python3 tools/arena/analysis/regret.py [--analysis DIR] [--regret PATH] [--knowledge PATH] [--doc FILE]

A regret file holds one run (evaluator, depth, budget, reload rule, samples); every analysis reads the run its --regret file holds,
the production file (database_set.PRODUCTION) by default.
"""

import argparse
import sqlite3
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

import database_set
from boot import quantile
from configs import config_effort, effort_rank
from docs import publish
from fmt import pct, table
from rules import POINT


@dataclass(frozen=True)
class Decision:
    model: str
    effort: str
    shells_left: int
    shot: bool
    regret: int
    exact: bool
    limited: bool
    round: int  # from 1


@dataclass(frozen=True)
class Loaded:
    decisions: list[Decision]
    unsearched: int
    unscored: int


@dataclass(frozen=True)
class Summary:
    count: int
    mean: float
    p90: float
    exact: float


def summarise(decisions: list[Decision]) -> Summary:
    regrets = [d.regret for d in decisions]
    return Summary(
        len(regrets),
        sum(regrets) / len(regrets),
        quantile(sorted(regrets), 0.9),
        sum(d.exact for d in decisions) / len(decisions),
    )


def load(db: sqlite3.Connection) -> Loaded:
    """The scored agent decisions of finished matches in a set's regret run, with the deciding player's config and the shells left in the gun."""
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute(
        """SELECT p.model, p.effort, d.round + 1 AS round, d.remaining, d.shot IS NOT NULL AS shot, r.status, r.regret, r.exact, r.limited
           FROM regret.regret r
           JOIN knowledge.matches m ON m.match_id = r.match_id AND m.status = 'completed' AND m.disposition IS NULL
           JOIN knowledge.decisions d ON d.match_id = r.match_id AND d.ordinal = r.ordinal AND d.by_whom = 'agent'
           JOIN knowledge.players p ON p.match_id = d.match_id AND p.player = d.player""",
    ).fetchall()
    unscored = db.execute(
        """SELECT COUNT(*) FROM knowledge.decisions d JOIN knowledge.matches m ON m.match_id = d.match_id AND m.status = 'completed' AND m.disposition IS NULL
           WHERE d.by_whom = 'agent' AND NOT EXISTS (SELECT 1 FROM regret.regret r WHERE r.match_id = d.match_id AND r.ordinal = d.ordinal)""",
    ).fetchone()[0]
    searched = [row for row in rows if row["status"] == "searched"]
    return Loaded(
        [
            Decision(
                r["model"],
                config_effort(r["model"], r["effort"]),
                r["remaining"],
                bool(r["shot"]),
                r["regret"],
                bool(r["exact"]),
                bool(r["limited"]),
                r["round"],
            )
            for r in searched
        ],
        len(rows) - len(searched),
        unscored,
    )


def points(millionths: float) -> str:
    return f"{millionths / POINT:.1f}"


def by_config(decisions: list[Decision]) -> str:
    """Models from the lowest mean regret to the highest, each with its efforts from off to max."""
    key = lambda d: (d.model, effort_rank(d.effort))
    models = {
        model: summarise(list(group)).mean
        for model, group in groupby(sorted(decisions, key=key), lambda d: d.model)
    }
    rows = []
    for (model, effort), group in groupby(
        sorted(decisions, key=lambda d: (models[d.model], *key(d))),
        lambda d: (d.model, d.effort),
    ):
        s = summarise(list(group))
        rows.append(
            [model, effort, f"{s.count:,}", points(s.mean), points(s.p90), pct(s.exact)]
        )
    everyone = summarise(decisions)
    rows.append(
        [
            "all",
            "",
            f"{everyone.count:,}",
            points(everyone.mean),
            points(everyone.p90),
            pct(everyone.exact),
        ]
    )
    return table(
        ["model", "effort", "decisions", "mean regret", "90th percentile", "exact"],
        rows,
    )


def by_shells_left(decisions: list[Decision]) -> str:
    """Shots and item moves apart, by shells left in the gun when the player chose. Most searches with many shells left are stopped by the node budget."""
    rows = []
    for left in sorted({d.shells_left for d in decisions}):
        at = [d for d in decisions if d.shells_left == left]
        row = [str(left), pct(sum(d.limited for d in at) / len(at))]
        for shot in (True, False):
            s = summarise([d for d in at if d.shot == shot])
            row += [f"{s.count:,}", points(s.mean), points(s.p90)]
        rows.append(row)
    return table(
        [
            "shells left",
            "stopped by budget",
            "shots",
            "mean",
            "90th percentile",
            "item moves",
            "mean",
            "90th percentile",
        ],
        rows,
    )


def report(loaded: Loaded) -> str:
    decisions = loaded.decisions
    return (
        f"{len(decisions):,} searched decisions; {loaded.unsearched:,} left out for having no search; {loaded.unscored:,} agent decisions with no row.\n\n"
        "Mean regret averages every searched decision. The site's average points lost leaves out decisions whose moves all score within one point (`NO_CHOICE_POINTS` in web/src/arena-viewer/accuracy.ts), so it reads higher.\n\n"
        f"### Regret by config\n\n{by_config(decisions)}\n\n"
        f"### Regret by shells left in the gun\n\n{by_shells_left(decisions)}\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    database_set.add_arguments(parser)
    parser.add_argument("--doc", type=Path)
    args = parser.parse_args()
    with database_set.open_set(
        database_set.paths_from(args), "regret", "knowledge"
    ) as databases:
        text = report(load(databases.db))
    publish(text, args.doc, "tables")


if __name__ == "__main__":
    main()
