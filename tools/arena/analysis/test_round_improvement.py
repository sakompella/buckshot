"""Tests for the within-match round change: python3 -m unittest discover -s tools/arena/analysis"""

import random
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import round_improvement as ri
from certain_mistakes import CREATE_OPPORTUNITIES
from database_set import open_set
from rules import POINT
from testdb import ANALYSIS, KNOWLEDGE, REGRET, events, insert, paths, rounds, written


def seat(
    n: int, wins: frozenset[int] = frozenset(), block: str | None = None
) -> ri.Seat:
    return ri.Seat(f"m{n}", "A", "opus", "high", block or f"b{n}", False, wins)


def move(
    s: ri.Seat,
    round: int,
    regret: int,
    shot: bool = True,
    left: int = 2,
    mistake: bool | None = None,
) -> ri.Move:
    return ri.Move(s, round, shot, left, regret, mistake)


class Adjustment(unittest.TestCase):
    def test_a_shift_to_easier_strata_is_not_an_improvement(self):
        # Long chambers are cheap and short ones dear for everyone, so a seat that meets short ones in round 1 and long ones in round 3 has no real change.
        s = seat(1)
        moves = ri.with_excess(
            [
                move(s, 1, 40 * POINT, left=2),
                move(s, 3, 10 * POINT, left=5),
                move(seat(2), 1, 40 * POINT, left=2),
                move(seat(2), 3, 10 * POINT, left=5),
            ]
        )
        values = ri.seat_values(moves)
        self.assertEqual(ri.changes(values, "raw regret", 3)[0][1], -30)
        self.assertEqual(ri.changes(values, "regret", 3)[0][1], 0)


class Changes(unittest.TestCase):
    def test_a_win_counts_for_a_seat_that_never_moved_in_the_round(self):
        s = seat(1, wins=frozenset({1, 3}))
        values = ri.seat_values([move(s, 1, 0), move(s, 2, 0)])
        self.assertEqual(ri.changes(values, "win", 2), [(s, -100.0)])
        self.assertEqual(ri.changes(values, "win", 3), [(s, 0.0)])

    def test_regret_changes_need_moves_in_both_rounds(self):
        s = seat(1)
        values = ri.seat_values([move(s, 1, 2 * POINT), move(s, 2, 5 * POINT)])
        self.assertEqual(ri.changes(values, "regret", 2), [(s, 0.0)])
        self.assertEqual(ri.changes(values, "regret", 3), [])

    def test_self_shots_are_rated_over_opportunities_only(self):
        s = seat(1)
        values = ri.seat_values(
            [
                move(s, 1, 0, mistake=True),
                move(s, 1, 0, mistake=False),
                move(s, 1, 0),
                move(s, 3, 0, mistake=False),
            ]
        )
        self.assertEqual(ri.changes(values, "self on live", 3), [(s, -50.0)])


class Estimates(unittest.TestCase):
    def deltas(self, values: list[float]) -> list[tuple[ri.Seat, float]]:
        return [(seat(n), v) for n, v in enumerate(values)]

    def test_a_steady_drop_has_an_interval_below_zero(self):
        e = ri.estimate(self.deltas([-1.0] * 40), random.Random(0))
        assert e is not None
        self.assertEqual((e.n, e.mean, e.low, e.high), (40, -1.0, -1.0, -1.0))
        self.assertEqual(ri.verdict(e), "better")

    def test_noise_around_zero_is_flat(self):
        rng = random.Random(1)
        e = ri.estimate(
            self.deltas([rng.gauss(0, 3) for _ in range(200)]), random.Random(0)
        )
        assert e is not None
        self.assertLess(e.low, e.mean)
        self.assertLess(e.mean, e.high)
        self.assertEqual(ri.verdict(e), "flat")

    def test_seats_of_one_block_are_resampled_together(self):
        # Five blocks all +1 and five all -1: a resample of whole blocks swings the mean both ways, where resampling the seats alone would not.
        deltas = [(seat(n, block=f"up{n // 4}"), 1.0) for n in range(20)] + [
            (seat(n + 20, block=f"down{n // 4}"), -1.0) for n in range(20)
        ]
        e = ri.estimate(deltas, random.Random(0))
        assert e is not None
        self.assertLess(e.low, -0.4)
        self.assertGreater(e.high, 0.4)

    def test_too_few_blocks_give_no_estimate(self):
        self.assertIsNone(ri.estimate(self.deltas([1.0] * 5), random.Random(0)))

    def test_win_improves_upward(self):
        e = ri.Estimate(50, 5.0, 1.0, 9.0, 0.01)
        self.assertEqual(
            (ri.verdict(e), ri.verdict(e, lower_is_better=False)), ("worse", "better")
        )


class Multiplicity(unittest.TestCase):
    def test_benjamini_hochberg_keeps_the_ranks_under_their_line(self):
        self.assertEqual(ri.surviving([0.001, 0.2, 0.9]), 1)
        self.assertEqual(ri.surviving([0.03, 0.02, 0.01]), 3)
        self.assertEqual(ri.surviving([0.3, 0.6]), 0)


def flat_rows(count: int) -> list[ri.Row]:
    flat = ri.Estimate(100, 0.0, -1.0, 1.0, 0.5)
    return [
        ri.Row(f"model{n}", 100, {key: flat for key in ri.COLUMNS + ri.EXTRA})
        for n in range(count)
    ]


class Figures(unittest.TestCase):
    def test_both_figures_are_well_formed_svg(self):
        rows = flat_rows(2)
        rows.append(ri.Row("opus all", 3, {key: None for key in ri.COLUMNS + ri.EXTRA}))
        for figure in (
            ri.by_round_figure(rows),
            ri.config_figure([ri.Row("opus high", r.seats, r.estimates) for r in rows]),
        ):
            self.assertEqual(
                ET.fromstring(figure).tag, "{http://www.w3.org/2000/svg}svg"
            )


class Load(unittest.TestCase):
    def test_reads_seats_rounds_and_self_shot_opportunities(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with written(root / "buckshot.sqlite", ANALYSIS) as db:
                for player, socket in (("A", 0), ("B", 1)):
                    insert(
                        db,
                        "match_seats",
                        match_id="m1",
                        position=socket + 1,
                        player=player,
                        socket=socket,
                    )
                events(db, "m1", *rounds(0, 1, 0))
            with written(root / "knowledge.sqlite", KNOWLEDGE) as knowledge:
                insert(
                    knowledge,
                    "matches",
                    match_id="m1",
                    status="completed",
                    seed_block_id="block1",
                )
                for player, model, effort in (
                    ("A", "opus", "high"),
                    ("B", "sol", "low"),
                ):
                    insert(
                        knowledge,
                        "players",
                        match_id="m1",
                        player=player,
                        model=model,
                        effort=effort,
                    )
                alive = '[{"_tag": "Unjammed", "health": 3}, {"_tag": "Unjammed", "health": 3}]'
                for ordinal, player, round, shot, chamber in (
                    (0, "A", 0, "self", "Live"),
                    (1, "B", 1, None, None),
                ):
                    insert(
                        knowledge,
                        "decisions",
                        match_id="m1",
                        ordinal=ordinal,
                        player=player,
                        by_whom="agent",
                        round=round,
                        remaining=3,
                        shot=shot,
                        chamber=chamber,
                        source="public",
                        health_json=alive,
                        own_items_json="[]",
                        opponent_items_json="[]",
                        private_known="",
                    )
            with written(root / "regret.sqlite", REGRET) as regret:
                for ordinal, value in ((0, 30_000), (1, 0)):
                    insert(
                        regret,
                        "regret",
                        match_id="m1",
                        ordinal=ordinal,
                        evaluator="e",
                        max_depth=6,
                        budget=20000,
                        reload="static",
                        samples=0,
                        status="searched",
                        regret=value,
                    )
            with written(
                root / "certain-mistakes.sqlite", CREATE_OPPORTUNITIES
            ) as mistakes:
                insert(
                    mistakes,
                    "opportunities",
                    match_id="m1",
                    ordinal=0,
                    player="A",
                    type="self_on_live",
                    outcome="mistake",
                    source="public",
                )
            with open_set(
                paths(root), "main", "regret", "knowledge", "certain"
            ) as opened:
                moves = ri.load_moves(opened.db)
        first, second = sorted(moves, key=lambda m: m.round)
        self.assertEqual(
            (first.seat.model, first.seat.wins, first.seat.level, first.seat.block),
            ("opus", frozenset({1, 3}), True, "block1"),
        )
        self.assertEqual(
            (first.round, first.shot, first.shells_left, first.regret, first.mistake),
            (1, True, 3, 30_000, True),
        )
        self.assertEqual(
            (
                second.seat.model,
                second.seat.wins,
                second.round,
                second.shot,
                second.mistake,
            ),
            ("sol", frozenset({2}), 2, False, None),
        )


if __name__ == "__main__":
    unittest.main()
