"""Ties Round Elo's two fitters: python3 -m unittest discover -s tools/arena/analysis (needs node, as in nix develop)

Round Elo is fitted twice: here by bt.round_elo for the docs (net_points, aivat) and in TypeScript by the viewer for the
site (web/src/arena-viewer/page/ratings.ts). They cannot share code - each refits thousands of times on bootstrap
resamples in its own runtime - so this test feeds both the same matches and fails on any difference beyond float noise.
The tournament report's ratings (web/src/arena/tournament-stats.ts fitRatings) are a third Bradley-Terry: the same
winner-choice model on two-player tables, with a seat term and Gaussian priors of standard deviation 1, so the test
also ties them to bt.fit with the same priors, each match one game.
The matches are the analysis database's when this checkout has it, else a seeded synthetic tournament of the same shape,
so the tie also runs where the private data is absent (nix flake check).
"""

import json
import random
import subprocess
import unittest
from collections import defaultdict
from contextlib import closing
from pathlib import Path

import numpy as np

import aivat
import bt
from configs import config_label
from database_set import Paths, read_only
from load import round_winners

REPO = Path(__file__).resolve().parents[3]
RATINGS = REPO / "web/src/arena-viewer/page/ratings.ts"
TOURNAMENT_STATS = REPO / "web/src/arena/tournament-stats.ts"
TOLERANCE = 1e-6  # Elo points; on the real matches the two fits agree to about 1e-14


def from_database() -> list[tuple[str, str, float, float]] | None:
    """Every scored two-seat match as (first entrant, second entrant, rounds, the first's round wins), or None without the database."""
    path = Paths.under().main
    if not path.is_file():
        return None
    with closing(read_only(path)) as db:
        winners = round_winners(db)
        seats: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
        for match, position, player, name in db.execute(
            """SELECT s.match_id, s.position, s.player, e.name FROM match_seats s JOIN entrants e ON e.id = s.entrant_id
               JOIN matches m ON m.id = s.match_id WHERE m.status = 'completed' AND m.disposition IS NULL ORDER BY s.match_id, s.position"""
        ):
            seats[match].append((position, player, name))
    out = []
    for match, found in seats.items():
        won = winners.get(match, {})
        if len(found) == 2 and won:
            first, second = sorted(found)
            out.append(
                (
                    first[2],
                    second[2],
                    float(len(won)),
                    float(sum(w == first[1] for w in won.values())),
                )
            )
    return out


def synthetic() -> list[tuple[str, str, float, float]]:
    """A seeded tournament of the real one's shape: twelve configs of spread strength, both seat orders, repeated pairs."""
    rng = random.Random(20261111)
    names = [f"model-{i}" for i in range(12)]
    strength = {name: 0.04 * i for i, name in enumerate(names)}
    out = []
    for _ in range(400):
        first, second = rng.sample(names, 2)
        rounds = rng.randint(2, 6)
        wins = sum(
            rng.random() < 0.5 + strength[first] - strength[second]
            for _ in range(rounds)
        )
        out.append((first, second, float(rounds), float(wins)))
    return out


def matches() -> list[tuple[str, str, float, float]]:
    return from_database() or synthetic()


def viewer_ratings(rows: list[tuple[str, str, float, float]]) -> dict[str, float]:
    """The viewer's fit of the same matches: node runs the TypeScript (web/src/arena-viewer/page/ratings.ts) on them."""
    games = [
        {"a": a, "b": b, "sa": wins / rounds, "weight": rounds}
        for a, b, rounds, wins in rows
    ]
    read = 'import { readFileSync } from "node:fs"; const { bradleyTerry } = await import(process.argv[1]);'
    read += ' console.log(JSON.stringify(Object.fromEntries(bradleyTerry(JSON.parse(readFileSync(0, "utf8"))))))'
    fitted = subprocess.run(
        [
            "node",
            "--experimental-strip-types",
            "--input-type=module",
            "-e",
            read,
            RATINGS.as_uri(),
        ],
        input=json.dumps(games),
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(fitted.stdout)


def tournament_fit(rows: list[tuple[str, str, float, float]]) -> dict[str, float]:
    """The docs' fit of the report's model: bt.fit with its priors (theta and seat sd 1), each match one game.

    bt's `first` sits at position 2, where the report's seat term lands, so a cell's share is the second-listed config's.
    """
    cells: bt.Cells = {}
    for first, second, rounds, wins in rows:
        cell = cells.setdefault((second, first), [0.0, 0.0])
        cell[0] += 1.0
        cell[1] += 1.0 - wins / rounds
    return bt.fit(cells, seat=True, theta_sd=1.0, seat_sd=1.0).elo()


def report_ratings(rows: list[tuple[str, str, float, float]]) -> dict[str, float]:
    """The tournament report's fit of the same matches: node runs the TypeScript (web/src/arena/tournament-stats.ts) on them."""
    played = [
        {
            "name": str(at),
            "pairing": 0,
            "seed": 0,
            "code": "",
            "starter": 1,
            "players": [
                {
                    "entrant": first,
                    "share": wins / rounds,
                    "moves": 0,
                    "reminders": 0,
                    "interventions": 0,
                },
                {
                    "entrant": second,
                    "share": 1.0 - wins / rounds,
                    "moves": 0,
                    "reminders": 0,
                    "interventions": 0,
                },
            ],
        }
        for at, (first, second, rounds, wins) in enumerate(rows)
    ]
    read = 'import { readFileSync } from "node:fs"; const { fitRatings } = await import(process.argv[1]);'
    read += ' console.log(JSON.stringify(Object.fromEntries(fitRatings(JSON.parse(readFileSync(0, "utf8")), undefined).entrants)))'
    fitted = subprocess.run(
        [
            "node",
            "--experimental-strip-types",
            "--input-type=module",
            "-e",
            read,
            TOURNAMENT_STATS.as_uri(),
        ],
        input=json.dumps(played),
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(fitted.stdout)


def viewer_resamples(
    resamples: list[list[tuple[str, str, float, float]]],
) -> list[dict[str, float]]:
    """The viewer's fit of each resample, in one node run: only configs a resample mentions are rated."""
    batches = [
        [
            {"a": a, "b": b, "sa": wins / rounds, "weight": rounds}
            for a, b, rounds, wins in rows
        ]
        for rows in resamples
    ]
    read = 'import { readFileSync } from "node:fs"; const { bradleyTerry } = await import(process.argv[1]);'
    read += ' console.log(JSON.stringify(JSON.parse(readFileSync(0, "utf8")).map((games) => Object.fromEntries(bradleyTerry(games)))))'
    fitted = subprocess.run(
        [
            "node",
            "--experimental-strip-types",
            "--input-type=module",
            "-e",
            read,
            RATINGS.as_uri(),
        ],
        input=json.dumps(batches),
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(fitted.stdout)


def rare_config_tournament() -> aivat.Rated:
    """Forty seed blocks of three configs; `rare` plays in only two of them, and luck corrections shift each match's round wins."""
    rng = random.Random(7)
    names = ["engine", "mid", "rare"]
    first, second, rounds, raw, luck, seed, block = [], [], [], [], [], [], []
    for b in range(40):
        pair = ("mid", "rare") if b < 2 else ("engine", "mid")
        for order in (pair, pair[::-1]):
            first.append(names.index(order[0]))
            second.append(names.index(order[1]))
            rounds.append(3.0)
            raw.append(float(rng.randint(0, 3)))
            luck.append(rng.uniform(-0.5, 0.5))
            seed.append(b)
            block.append(b)
    return aivat.Rated(
        names,
        np.array(first),
        np.array(second),
        np.array(rounds),
        np.array(raw),
        np.array(luck),
        np.array(seed),
        np.array(block),
    )


class Resamples(unittest.TestCase):
    def test_a_resample_rates_only_the_configs_it_mentions_as_the_site_does(self):
        t = rare_config_tournament()
        rng = np.random.default_rng(1)
        wins = t.raw + t.luck
        blocks = t.block.max() + 1
        weights = [
            np.bincount(rng.integers(0, blocks, blocks), minlength=blocks).astype(float)
            for _ in range(30)
        ]
        self.assertTrue(
            any(w[:2].sum() == 0 for w in weights),
            "the fixture needs a resample without the rare config",
        )
        resamples = []
        for w in weights:
            counts = w[t.block].astype(int)
            resamples.append(
                [
                    (t.names[t.i[k]], t.names[t.j[k]], t.n[k], wins[k])
                    for k in range(len(t.i))
                    for _ in range(counts[k])
                ]
            )
        for w, theirs in zip(weights, viewer_resamples(resamples), strict=True):
            ours = aivat.fit(t, wins, w[t.block], None)
            for name, elo in zip(t.names, ours, strict=True):
                if name in theirs:
                    self.assertAlmostEqual(elo, theirs[name], delta=TOLERANCE, msg=name)
                else:
                    self.assertTrue(np.isnan(elo), name)


class RoundElo(unittest.TestCase):
    def test_a_merged_self_pair_changes_no_rating(self):
        """Efforts merged into one config (configs.config_label) make a match of two seat labels a self-pair: it says nothing of strength."""
        a, b = config_label("claude-opus-5-5-off"), "engine"
        self_pair = (a, config_label("claude-opus-5-5-low"), 3.0, 3.0)
        self.assertEqual(self_pair[0], self_pair[1])
        rows = [(a, b, 3.0, 2.0)]
        without, ours, theirs = (
            bt.round_elo(rows),
            bt.round_elo([*rows, self_pair]),
            viewer_ratings([*rows, self_pair]),
        )
        self.assertAlmostEqual(
            ours[a] - ours[b], without[a] - without[b], delta=TOLERANCE
        )
        self.assertAlmostEqual(
            ours[a] - ours[b], theirs[a] - theirs[b], delta=TOLERANCE
        )

    def test_the_docs_fit_is_the_sites_fit(self):
        rows = matches()
        ours, theirs = bt.round_elo(rows), viewer_ratings(rows)
        self.assertEqual(sorted(ours), sorted(theirs))
        for name, elo in ours.items():
            self.assertAlmostEqual(elo, theirs[name], delta=TOLERANCE, msg=name)

    def test_the_tournament_reports_fit_is_tied_too(self):
        rows = matches()
        ours, theirs = tournament_fit(rows), report_ratings(rows)
        self.assertEqual(sorted(ours), sorted(theirs))
        for name, elo in ours.items():
            self.assertAlmostEqual(elo, theirs[name], delta=TOLERANCE, msg=name)


if __name__ == "__main__":
    unittest.main()
