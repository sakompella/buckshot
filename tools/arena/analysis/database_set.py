"""The analysis database set: the analysis database and the databases derived from it, opened read-only from one directory.

`<directory>/buckshot.sqlite` is the analysis database (`main`). `<directory>/derived` holds the regret file (`regret`, PRODUCTION
unless named), the knowledge database (`knowledge`, web/scripts/arena-knowledge.ts), the certain-mistakes database (`certain`,
certain_mistakes.py) and the luck database (`luck`, aivat.py). A set attaches the members an analysis reads under those schema
names, so every query names a derived table the same way, such as `regret.regret` or `knowledge.decisions`; the tables of `main`
need no prefix. Research runs in the regret file's format are attached beside them under the names a caller gives.

Opening checks the set before any query reads it: `main` was imported by this checkout's importer, `regret` holds one run, and
the members agree on what each input is. A derived database records in its provenance table the fingerprint of each input it was
built from (web/src/analysis/provenance.json), and the set refuses one whose record differs from an input it opens or from
another member's record. Derived databases built before the table existed carry none and are not checked.
"""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
from collections import defaultdict
from collections.abc import Generator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import cache
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import quote

REPO = Path(__file__).resolve().parents[3]
ANALYSIS = REPO / "_work/arena/analysis"

# The production regret file: the one run the site, the export and the doc tables read.
PRODUCTION = "regret-rust-bounded-v1-d7-b50m-sampled256.sqlite"

PROVENANCE = json.loads((REPO / "web/src/analysis/provenance.json").read_text())

Member = Literal["main", "regret", "knowledge", "certain", "luck"]
Input = Literal["main", "regret"]
MEMBERS: tuple[Member, ...] = get_args(Member)
INPUTS: tuple[Input, ...] = get_args(Input)
DERIVED: tuple[Member, ...] = ("knowledge", "certain", "luck")
FLAGS: dict[Member, str] = {
    "main": "--db",
    "regret": "--regret",
    "knowledge": "--knowledge",
    "certain": "--mistakes",
    "luck": "--luck",
}


@dataclass(frozen=True)
class Paths:
    """Where each member of a set lives; only the members a set opens need to exist."""

    main: Path
    regret: Path
    knowledge: Path
    certain: Path
    luck: Path

    @classmethod
    def under(cls, directory: Path = ANALYSIS, regret: str = PRODUCTION) -> "Paths":
        derived = directory / "derived"
        return cls(
            directory / "buckshot.sqlite",
            derived / regret,
            derived / "knowledge.sqlite",
            derived / "certain-mistakes.sqlite",
            derived / "luck.sqlite",
        )

    def __getitem__(self, member: Member) -> Path:
        path: Path = getattr(self, member)
        return path


def add_arguments(parser: argparse.ArgumentParser, *members: Member) -> None:
    """The set's flags: --analysis, the directory, and a path override for each of `members` (every member by default)."""
    parser.add_argument(
        "--analysis",
        type=Path,
        default=ANALYSIS,
        help="directory of buckshot.sqlite and derived/ (default %(default)s)",
    )
    for member in members or MEMBERS:
        parser.add_argument(FLAGS[member], dest=member, type=Path)


def paths_from(args: argparse.Namespace) -> Paths:
    """The paths of the set the flags of add_arguments name."""
    overrides = {
        member: getattr(args, member)
        for member in MEMBERS
        if getattr(args, member, None) is not None
    }
    return replace(Paths.under(args.analysis), **overrides)


def read_only_uri(path: Path) -> str:
    return f"file:{quote(str(path))}?mode=ro"


def read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(read_only_uri(path), uri=True)


@dataclass(frozen=True)
class Run:
    evaluator: str
    max_depth: int
    budget: int
    reload: str
    samples: int


def run_of(path: Path) -> Run:
    """The one run a regret file holds; a file with none or several stops the analysis, naming what it found."""
    with closing(read_only(path)) as db:
        runs = db.execute(
            "SELECT DISTINCT evaluator, max_depth, budget, reload, samples FROM regret"
        ).fetchall()
    if len(runs) != 1:
        raise SystemExit(
            f"{path} must hold exactly one regret run (evaluator, max_depth, budget, reload, samples); it holds {runs}."
        )
    return Run(*runs[0])


@cache
def importer_hash() -> str:
    """web/src/analysis/importer-hash.ts's hash, which it prints when run: the SHA-256 of the JSON object mapping each file the importer records to the SHA-256 of its code without comments and whitespace."""
    return subprocess.run(
        [os.environ.get("BUN", "bun"), str(REPO / "web/src/analysis/importer-hash.ts")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def require_current(db: sqlite3.Connection, path: Path) -> None:
    """Stops unless every validated match in the analysis database was replayed by this checkout's importer, replay and rules code. A database without validated matches, as a test builds, needs no hash."""
    if db.execute(
        "SELECT 1 FROM main.matches WHERE replay_status = 'validated' LIMIT 1"
    ).fetchone():
        current = importer_hash()
        stale = db.execute(
            "SELECT name, validated_with FROM main.matches WHERE replay_status = 'validated' AND validated_with IS NOT ? LIMIT 3",
            (current,),
        ).fetchall()
        if stale:
            raise SystemExit(
                f"{path} was validated by other replay or rules code (now {current}); re-import it. Such as: {stale}"
            )


def fingerprint(path: Path, input: Input) -> str:
    """The SHA-256 of an input's fingerprint rows, one line each: a new or rescored row changes it."""
    with closing(read_only(path)) as db:
        lines = [line for (line,) in db.execute(PROVENANCE["fingerprints"][input])]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def write_provenance(db: sqlite3.Connection, inputs: Mapping[str, str]) -> None:
    """Records in a derived database being built the fingerprint of each input it was built from."""
    db.execute(PROVENANCE["table"])
    db.executemany("INSERT INTO provenance VALUES (?, ?)", inputs.items())


def provenance_of(db: sqlite3.Connection, schema: str) -> dict[str, str]:
    """The fingerprints a derived database records, none when it predates the provenance table."""
    if not db.execute(
        f"SELECT 1 FROM {schema}.sqlite_master WHERE type = 'table' AND name = 'provenance'"
    ).fetchone():
        return {}
    return dict(db.execute(f"SELECT input, fingerprint FROM {schema}.provenance"))


@dataclass(frozen=True)
class DatabaseSet:
    db: sqlite3.Connection
    paths: Paths
    members: tuple[Member, ...]
    recorded: dict[
        str, str
    ]  # each input's fingerprint as the derived members record it

    def inputs(self) -> dict[str, str]:
        """What a database built from this set records: each input's fingerprint, taken from the input itself when the set holds it."""
        return self.recorded | {
            input: fingerprint(self.paths[input], input)
            for input in INPUTS
            if input in self.members
        }


def recorded_inputs(
    db: sqlite3.Connection, paths: Paths, members: tuple[Member, ...]
) -> dict[str, str]:
    """Each input's fingerprint as the derived members record it; stops when two records, or a record and the input the set holds, disagree."""
    claims: dict[str, dict[str, str]] = defaultdict(dict)
    for member in members:
        if member in DERIVED:
            for input, value in provenance_of(db, member).items():
                claims[input][str(paths[member])] = value
    for own in INPUTS:
        if own in members and own in claims:
            claims[own][str(paths[own])] = fingerprint(paths[own], own)
    for input, by_file in claims.items():
        if len(set(by_file.values())) > 1:
            raise SystemExit(
                f"The analysis database set disagrees on its {input} input; rebuild the derived databases from the current one. Fingerprint by file: {by_file}"
            )
    return {input: next(iter(by_file.values())) for input, by_file in claims.items()}


@contextmanager
def open_set(
    paths: Paths, *members: Member, compare: Mapping[str, Path] | None = None
) -> Generator[DatabaseSet]:
    """The members, read-only and checked, on one connection under their own names, with each `compare` file attached under its key."""
    if "regret" in members:
        run_of(paths.regret)
    with closing(
        read_only(paths.main)
        if "main" in members
        else sqlite3.connect(":memory:", uri=True)
    ) as db:
        attached = {m: paths[m] for m in members if m != "main"} | dict(compare or {})
        for schema, path in attached.items():
            db.execute(f"ATTACH DATABASE ? AS {schema}", (read_only_uri(path),))
        if "main" in members:
            require_current(db, paths.main)
        yield DatabaseSet(db, paths, members, recorded_inputs(db, paths, members))


def live_chance(private_live_json: str, private_orders: int) -> Fraction | None:
    """P(live): the chance the chamber is live given the deciding player's own information, from a knowledge decision's private belief. None when the belief allows no order."""
    live = json.loads(private_live_json)
    return Fraction(live[0], private_orders) if live and private_orders else None
