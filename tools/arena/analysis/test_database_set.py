"""Tests for the analysis database set: python3 -m unittest discover -s tools/arena/analysis"""

import argparse
import sqlite3
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from unittest import mock

import database_set as ds
from testdb import ANALYSIS, KNOWLEDGE, REGRET, insert, paths, written


def regret_file(path: Path, *runs: tuple[str, int]) -> None:
    """A regret file with one searched row of match m1 per (evaluator, regret) run."""
    path.unlink(missing_ok=True)
    with written(path, REGRET) as db:
        for ordinal, (evaluator, regret) in enumerate(runs):
            insert(
                db,
                "regret",
                match_id="m1",
                ordinal=ordinal,
                evaluator=evaluator,
                max_depth=7,
                budget=50,
                reload="sampled",
                samples=256,
                status="searched",
                regret=regret,
            )


def main_file(path: Path, *matches: str, validated_with: str | None = None) -> None:
    path.unlink(missing_ok=True)
    with written(path, ANALYSIS) as db:
        for match in matches:
            insert(
                db,
                "matches",
                id=match,
                name=match,
                status="completed",
                replay_status="unavailable" if validated_with is None else "validated",
                validated_with=validated_with,
            )


def derived_file(
    path: Path, ddl: str, provenance: dict[str, str] | None = None
) -> None:
    path.unlink(missing_ok=True)
    with written(path, ddl) as db:
        if provenance is not None:
            ds.write_provenance(db, provenance)


LUCK = "CREATE TABLE luck (match_id TEXT, player TEXT, correction REAL);"


class Opening(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = paths(self.dir)
        main_file(self.paths.main, "m1")
        regret_file(self.paths.regret, ("e", 5))
        derived_file(self.paths.knowledge, KNOWLEDGE)
        with closing(sqlite3.connect(self.paths.knowledge)) as db, db:
            insert(db, "matches", match_id="m1", status="completed")

    def test_members_are_attached_read_only_under_their_own_names(self):
        derived_file(self.paths.luck, LUCK)
        with ds.open_set(self.paths, "main", "regret", "knowledge", "luck") as opened:
            found = opened.db.execute(
                "SELECT m.id, k.status, r.regret FROM main.matches m JOIN knowledge.matches k ON k.match_id = m.id"
                " JOIN regret.regret r ON r.match_id = m.id"
            ).fetchall()
            self.assertEqual(found, [("m1", "completed", 5)])
            with self.assertRaises(sqlite3.OperationalError):
                opened.db.execute("DELETE FROM regret.regret")

    def test_a_set_without_main_still_attaches_its_members(self):
        with ds.open_set(self.paths, "knowledge") as opened:
            self.assertEqual(
                opened.db.execute("SELECT match_id FROM knowledge.matches").fetchall(),
                [("m1",)],
            )

    def test_comparison_files_are_attached_under_their_keys_with_any_number_of_runs(
        self,
    ):
        regret_file(self.dir / "static.sqlite", ("a", 1), ("b", 2))
        with ds.open_set(
            self.paths, "knowledge", compare={"static": self.dir / "static.sqlite"}
        ) as opened:
            self.assertEqual(
                opened.db.execute("SELECT COUNT(*) FROM static.regret").fetchone(), (2,)
            )

    def test_a_regret_file_must_hold_exactly_one_run(self):
        self.assertEqual(
            ds.run_of(self.paths.regret), ds.Run("e", 7, 50, "sampled", 256)
        )
        regret_file(self.paths.regret, ("e", 5), ("new", 3))
        with self.assertRaises(SystemExit), ds.open_set(self.paths, "regret"):
            pass

    def test_main_is_checked_against_the_importer_only_when_it_holds_validated_matches(
        self,
    ):
        with (
            mock.patch.object(ds, "importer_hash", side_effect=AssertionError),
            ds.open_set(self.paths, "main"),
        ):
            pass
        main_file(self.paths.main, "m1", validated_with="old")
        with (
            mock.patch.object(ds, "importer_hash", return_value="old"),
            ds.open_set(self.paths, "main"),
        ):
            pass
        with (
            mock.patch.object(ds, "importer_hash", return_value="new"),
            self.assertRaises(SystemExit),
            ds.open_set(self.paths, "main"),
        ):
            pass


class Provenance(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = paths(self.dir)
        main_file(self.paths.main, "m1")
        regret_file(self.paths.regret, ("e", 5))

    def built_luck(self) -> None:
        with ds.open_set(self.paths, "main", "regret") as opened:
            derived_file(self.paths.luck, LUCK, opened.inputs())

    def test_a_derived_database_records_the_inputs_it_was_built_from(self):
        self.built_luck()
        with ds.open_set(self.paths, "main", "regret", "luck") as opened:
            self.assertEqual(
                opened.inputs(),
                {
                    "main": ds.fingerprint(self.paths.main, "main"),
                    "regret": ds.fingerprint(self.paths.regret, "regret"),
                },
            )

    def test_a_derived_database_of_another_input_is_refused(self):
        self.built_luck()
        regret_file(self.paths.regret, ("e", 6))
        with ds.open_set(self.paths, "main", "luck"):
            pass
        with self.assertRaises(SystemExit), ds.open_set(self.paths, "regret", "luck"):
            pass
        main_file(self.paths.main, "m1", "m2")
        with self.assertRaises(SystemExit), ds.open_set(self.paths, "main", "luck"):
            pass

    def test_derived_databases_must_agree_on_an_input_the_set_does_not_open(self):
        derived_file(self.paths.knowledge, KNOWLEDGE, {"main": "a"})
        derived_file(self.paths.certain, "", {"main": "a"})
        with ds.open_set(self.paths, "knowledge", "certain", "regret") as opened:
            self.assertEqual(opened.inputs()["main"], "a")
        derived_file(self.paths.certain, "", {"main": "b"})
        with (
            self.assertRaises(SystemExit),
            ds.open_set(self.paths, "knowledge", "certain"),
        ):
            pass

    def test_a_derived_database_from_before_provenance_is_not_checked(self):
        derived_file(self.paths.luck, LUCK)
        with ds.open_set(self.paths, "main", "regret", "luck") as opened:
            self.assertEqual(set(opened.inputs()), {"main", "regret"})


class Arguments(unittest.TestCase):
    def test_paths_come_from_the_directory_unless_a_member_is_named(self):
        parser = argparse.ArgumentParser()
        ds.add_arguments(parser)
        args = parser.parse_args(["--analysis", "/a", "--regret", "/elsewhere.sqlite"])
        self.assertEqual(
            ds.paths_from(args),
            ds.Paths(
                Path("/a/buckshot.sqlite"),
                Path("/elsewhere.sqlite"),
                Path("/a/derived/knowledge.sqlite"),
                Path("/a/derived/certain-mistakes.sqlite"),
                Path("/a/derived/luck.sqlite"),
            ),
        )


class LiveChance(unittest.TestCase):
    def test_the_share_of_allowed_orders_with_a_live_chamber(self):
        self.assertEqual(ds.live_chance("[1,2,2]", 3), Fraction(1, 3))
        self.assertIsNone(ds.live_chance("[]", 0))


if __name__ == "__main__":
    unittest.main()
