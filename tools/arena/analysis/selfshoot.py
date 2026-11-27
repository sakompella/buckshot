#!/usr/bin/env python3


import argparse
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Hashable, Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import TypedDict

import numpy as np
import regret
from boot import DRAWS, TAIL, bounds
from configs import config_effort
from load import DB, REPO, connect, require_current, round_winners
from regret import DERIVED
from rules import POINT, ROUNDS
from scipy.linalg import cho_factor, cho_solve
from scipy.optimize import minimize

RESAMPLE_SEED = 20261123
PLACES = 4

STRONG, HAIKU, LUNA = "strong", "haiku", "luna"
GROUP_OF = {
    "gpt-6-astra": STRONG,
    "gpt-6.1-sol": STRONG,
    "claude-sonnet-5-5": STRONG,
    "claude-opus-5-5": STRONG,
    "gpt-6.1-terra": STRONG,
    "gpt-5.6-terra": STRONG,
    "claude-haiku-4-5-20251001": HAIKU,
    "claude-haiku-5-5": HAIKU,
    "gpt-6-luna": LUNA,
}
SONNET = "claude-sonnet-5-5"
SONNET_EFFORTS = ("off", "low", "medium", "high", "xhigh", "max")

EVEN = Fraction(1, 2)
ODDS_BIN = {
    Fraction(1, 5): Fraction(1, 4),
    Fraction(1, 4): Fraction(1, 4),
    Fraction(1, 3): Fraction(1, 3),
    Fraction(2, 5): Fraction(2, 5),
    EVEN: EVEN,
    Fraction(3, 5): Fraction(3, 5),
    Fraction(2, 3): Fraction(2, 3),
    Fraction(3, 4): Fraction(3, 4),
    Fraction(4, 5): Fraction(3, 4),
}

EFFORT_STEP = {
    "off": 0,
    "minimal": 1,
    "low": 1,
    "medium": 2,
    "high": 3,
    "xhigh": 4,
    "max": 5,
}

SHARED_SEED_START, SHARED_SEED_END = 3000, 3030
SEAT_MATCHES_PER_SEED = 2
TOP_MAX_LOST_PER_MOVE = 1.0
G80, G90 = 0.8, 0.9


class SearchVote(float, Enum):
    OPPONENT = 0.0
    TIE = 0.5
    SELF = 1.0


class HeadlineFindings(TypedDict):
    cleanShotsN: int
    modelRate: float
    searchRate: float
    gap: float
    gapLo: float
    gapHi: float
    strongN: int
    strongModelRate: float
    strongSearchRate: float
    strongGap: float
    strongGapLo: float
    strongGapHi: float
    missedItemLossShare: float
    missedItemLossLo: float
    missedItemLossHi: float
    fixedPosEffortSlope: float
    fixedPosEffortLo: float
    fixedPosEffortHi: float
    fixedPosEffortShareOfRaw: float


class CurvePoint(TypedDict):
    group: str
    pLive: float
    pLabel: str
    n: int
    modelRate: float
    modelLo: float
    modelHi: float
    searchRate: float
    searchLo: float
    searchHi: float


class SonnetEffortRow(TypedDict):
    effort: str
    n: int
    modelRate: float
    searchRate: float
    gap: float
    gapLo: float
    gapHi: float


class VarianceShares(TypedDict):
    config: float
    seed: float
    configSeed: float
    residual: float


class SeedsNeeded(TypedDict):
    rounds: float
    regret: float


class GStudyFindings(TypedDict):
    configs: int
    seeds: int
    rounds: VarianceShares
    regret: VarianceShares
    seedsG80: SeedsNeeded
    seedsG90: SeedsNeeded
    ratioAll: float
    ratioTop14: float


class FindingsPayload(TypedDict):
    generated: str
    headline: HeadlineFindings
    curve: list[CurvePoint]
    sonnetEffort: list[SonnetEffortRow]
    gStudy: GStudyFindings


@dataclass(frozen=True, slots=True)
class Decision:
    seed: int
    model: str
    effort: str
    position: str
    lost_points: float
    missed_item: bool


@dataclass(frozen=True, slots=True)
class Shot:
    seed: int
    model: str
    effort: str
    odds: Fraction
    self_shot: bool
    search_self: SearchVote

    @property
    def group(self) -> str:
        try:
            return GROUP_OF[self.model]
        except KeyError:
            raise ValueError(f"{self.model} belongs to no shot group") from None


@dataclass(frozen=True, slots=True)
class SeatMatch:
    seed: int
    config: tuple[str, str]
    lost_points: float
    rounds: float


@dataclass(frozen=True, slots=True)
class Estimate:
    value: float
    lo: float
    hi: float


class Seeds:
    def __init__(self, seeds: Iterable[int]):
        self.index = {seed: i for i, seed in enumerate(sorted(set(seeds)))}
        n = len(self.index)
        self.counts = np.random.default_rng(RESAMPLE_SEED).multinomial(
            n, np.full(n, 1 / n), size=DRAWS
        )

    def sums(
        self, rows: Iterable[tuple[int, Sequence[float]]], width: int
    ) -> np.ndarray:
        out = np.zeros((len(self.index), width))
        for seed, values in rows:
            out[self.index[seed]] += values
        return out

    def estimate(
        self, sums: np.ndarray, stat: Callable[[np.ndarray], np.ndarray]
    ) -> Estimate:
        with np.errstate(divide="ignore", invalid="ignore"):
            value = stat(sums.sum(axis=0))
            draws = stat((self.counts @ sums).T)
        lo, hi = bounds(draws[~np.isnan(draws)].tolist(), TAIL)
        return Estimate(float(value), lo, hi)


def shot_scores(values_json: str) -> tuple[int, int]:
    scores = {m["label"]: m["score"] for m in json.loads(values_json)}
    (opponent,) = [
        s
        for label, s in scores.items()
        if label.startswith("Shoot ") and label != "Shoot yourself"
    ]
    return scores["Shoot yourself"], opponent


def search_self(own: int, opponent: int) -> SearchVote:
    if own > opponent:
        return SearchVote.SELF
    if own < opponent:
        return SearchVote.OPPONENT
    return SearchVote.TIE


def load(regret_path: Path, knowledge_path: Path) -> tuple[list[Decision], list[Shot]]:
    decisions, shots = [], []
    with closing(connect(str(regret_path), k=knowledge_path)) as db:
        rows = db.execute(
            """SELECT m.seed, p.model, p.effort, d.chamber IS NULL, d.shot, d.sawed, d.private_orders,
                  json_extract(d.private_live_json, '$[0]'), json_extract(d.health_json, '$[1]._tag'),
                  d.exact_key, r.regret, r.best_score, CASE WHEN d.shot IS NOT NULL THEN r.values_json END
           FROM regret r
           JOIN k.matches m ON m.match_id = r.match_id AND m.status = 'completed' AND m.disposition IS NULL
           JOIN k.decisions d ON d.match_id = r.match_id AND d.ordinal = r.ordinal AND d.by_whom = 'agent'
           JOIN k.players p ON p.match_id = d.match_id AND p.player = d.player
           WHERE r.status = 'searched'"""
        ).fetchall()
    for (
        seed,
        model,
        effort,
        unknown,
        shot,
        sawed,
        orders,
        live,
        jammed,
        position,
        regret_score,
        best,
        values,
    ) in rows:
        merged = config_effort(model, effort)
        missed_item = False
        if shot is not None:
            own, opponent = shot_scores(values)
            missed_item = best > max(own, opponent)
            clean_shot = unknown and not sawed and jammed != "Jammed"
            if clean_shot:
                shots.append(
                    Shot(
                        seed,
                        model,
                        merged,
                        Fraction(live, orders),
                        shot == "self",
                        search_self(own, opponent),
                    )
                )
        decisions.append(
            Decision(seed, model, merged, position, regret_score / POINT, missed_item)
        )
    return decisions, shots


def seat_matches(
    db_path: str, regret_path: Path, knowledge_path: Path
) -> list[SeatMatch]:
    with closing(connect(db_path)) as main:
        won = {
            match: Counter(winners.values())
            for match, winners in round_winners(main).items()
        }
    with closing(connect(str(regret_path), k=knowledge_path)) as db:
        rows = db.execute(
            """SELECT r.match_id, p.player, m.seed, p.model, p.effort, AVG(r.regret)
               FROM regret r
               JOIN k.matches m ON m.match_id = r.match_id AND m.status = 'completed' AND m.disposition IS NULL AND m.seed BETWEEN ? AND ?
               JOIN k.decisions d ON d.match_id = r.match_id AND d.ordinal = r.ordinal AND d.by_whom = 'agent'
               JOIN k.players p ON p.match_id = d.match_id AND p.player = d.player
               WHERE r.status = 'searched' GROUP BY r.match_id, p.player""",
            (SHARED_SEED_START, SHARED_SEED_END),
        ).fetchall()
    return [
        SeatMatch(
            seed,
            (model, config_effort(model, effort)),
            mean_lost / POINT,
            won[match][player] / len(ROUNDS),
        )
        for match, player, seed, model, effort, mean_lost in rows
    ]


def codes(values: Iterable[Hashable]) -> np.ndarray:
    items = list(values)
    place = {v: i for i, v in enumerate(sorted(set(items), key=repr))}
    return np.array([place[v] for v in items])


def reml(y: np.ndarray, factors: Sequence[np.ndarray]) -> list[float]:
    n = len(y)
    levels = [int(f.max()) + 1 for f in factors]
    z = np.zeros((n, sum(levels)))
    start = 0
    for f, count in zip(factors, levels):
        z[np.arange(n), start + f] = 1
        start += count
    base = np.empty((z.shape[1] + 1,) * 2)
    base[0, 0] = n
    base[0, 1:] = base[1:, 0] = z.sum(axis=0)
    base[1:, 1:] = z.T @ z
    rhs = np.concatenate([[y.sum()], z.T @ y])
    diagonal = np.arange(1, z.shape[1] + 1)

    def criterion(log_ratio: np.ndarray) -> tuple[float, float]:
        coefficients = base.copy()
        coefficients[diagonal, diagonal] += np.repeat(np.exp(-log_ratio), levels)
        factor = cho_factor(coefficients, lower=True, check_finite=False)
        residual = (y @ y - cho_solve(factor, rhs, check_finite=False) @ rhs) / (n - 1)
        return (
            (n - 1) * np.log(residual)
            + levels @ log_ratio
            + 2 * np.log(np.diag(factor[0])).sum(),
            residual,
        )

    best = min(
        (
            minimize(
                lambda r: criterion(r)[0],
                np.full(len(factors), at),
                method="L-BFGS-B",
                bounds=[(-20, 6)] * len(factors),
                options={"ftol": 1e-13, "gtol": 1e-9, "maxiter": 1000},
            )
            for at in (-1.0, -2.5, -4.0, -6.0)
        ),
        key=lambda fit: fit.fun,
    )
    residual = criterion(best.x)[1]
    return [*(float(v) for v in np.exp(best.x) * residual), float(residual)]


@dataclass(frozen=True)
class Components:
    config: float
    seed: float
    config_seed: float
    residual: float

    @property
    def total(self) -> float:
        return self.config + self.seed + self.config_seed + self.residual

    def seeds_for(self, reliability: float) -> float:
        signal = self.config
        noise_per_seed = self.config_seed + self.residual / SEAT_MATCHES_PER_SEED
        noise_of_mean_at_target = signal / reliability - signal
        return noise_per_seed / noise_of_mean_at_target

    def shares(self) -> VarianceShares:
        return {
            "config": rounded(self.config / self.total),
            "seed": rounded(self.seed / self.total),
            "configSeed": rounded(self.config_seed / self.total),
            "residual": rounded(self.residual / self.total),
        }


def components(
    seats: list[SeatMatch], metric: Callable[[SeatMatch], float]
) -> Components:
    return Components(
        *reml(
            np.array([metric(s) for s in seats]),
            [
                codes(s.config for s in seats),
                codes(s.seed for s in seats),
                codes((s.config, s.seed) for s in seats),
            ],
        )
    )


def fixed_position_slope(
    decisions: list[Decision], seeds: Seeds
) -> tuple[Estimate, float]:
    groups: dict[tuple[str, str], list[Decision]] = defaultdict(list)
    for d in decisions:
        groups[d.model, d.position].append(d)
    rows, raw = [], defaultdict(lambda: np.zeros(5))
    for d in decisions:
        x, y = EFFORT_STEP[d.effort.split("/")[0]], d.lost_points
        raw[d.model] += (1, x, y, x * y, x * x)
    for group in groups.values():
        x = np.array([EFFORT_STEP[d.effort.split("/")[0]] for d in group], dtype=float)
        if x.min() == x.max():
            continue
        y = np.array([d.lost_points for d in group])
        x, y = x - x.mean(), y - y.mean()
        rows.append((min(d.seed for d in group), (x @ y, x @ x)))
    within = seeds.estimate(seeds.sums(rows, 2), lambda s: s[0] / s[1])
    cross = sum(r[3] - r[1] * r[2] / r[0] for r in raw.values())
    spread = sum(r[4] - r[1] ** 2 / r[0] for r in raw.values())
    return within, within.value / (cross / spread)


@dataclass(frozen=True, slots=True)
class Rates:
    models: Estimate
    search: Estimate
    gap: Estimate


def rates(shots: list[Shot], seeds: Seeds) -> Rates:
    sums = seeds.sums(((s.seed, (1, s.self_shot, s.search_self)) for s in shots), 3)
    return Rates(
        seeds.estimate(sums, lambda a: a[1] / a[0]),
        seeds.estimate(sums, lambda a: a[2] / a[0]),
        seeds.estimate(sums, lambda a: (a[1] - a[2]) / a[0]),
    )


def odds_label(odds: Fraction) -> str:
    return f"{odds.numerator}/{odds.denominator}"


def rounded(x: float, places: int = PLACES) -> float:
    return round(float(x), places)


def headline(
    decisions: list[Decision], shots: list[Shot], seeds: Seeds
) -> HeadlineFindings:
    below = [s for s in shots if s.odds < EVEN]
    strong = [s for s in below if s.group == STRONG]
    all_below, all_strong = rates(below, seeds), rates(strong, seeds)
    missed = seeds.estimate(
        seeds.sums(
            (
                (d.seed, (d.missed_item * d.lost_points, d.lost_points))
                for d in decisions
            ),
            2,
        ),
        lambda a: a[0] / a[1],
    )
    slope, share = fixed_position_slope(decisions, seeds)
    return {
        "cleanShotsN": len(below),
        "modelRate": rounded(all_below.models.value),
        "searchRate": rounded(all_below.search.value),
        "gap": rounded(all_below.gap.value),
        "gapLo": rounded(all_below.gap.lo),
        "gapHi": rounded(all_below.gap.hi),
        "strongN": len(strong),
        "strongModelRate": rounded(all_strong.models.value),
        "strongSearchRate": rounded(all_strong.search.value),
        "strongGap": rounded(all_strong.gap.value),
        "strongGapLo": rounded(all_strong.gap.lo),
        "strongGapHi": rounded(all_strong.gap.hi),
        "missedItemLossShare": rounded(missed.value),
        "missedItemLossLo": rounded(missed.lo),
        "missedItemLossHi": rounded(missed.hi),
        "fixedPosEffortSlope": rounded(slope.value),
        "fixedPosEffortLo": rounded(slope.lo),
        "fixedPosEffortHi": rounded(slope.hi),
        "fixedPosEffortShareOfRaw": rounded(share),
    }


def curve(shots: list[Shot], seeds: Seeds) -> list[CurvePoint]:
    cells: dict[tuple[str, Fraction], list[Shot]] = defaultdict(list)
    for s in shots:
        cells[s.group, ODDS_BIN[s.odds]].append(s)
    rows: list[CurvePoint] = []
    for group in (STRONG, HAIKU, LUNA):
        for odds in sorted(o for g, o in cells if g == group):
            cell = cells[group, odds]
            r = rates(cell, seeds)
            rows.append(
                {
                    "group": group,
                    "pLive": rounded(float(odds)),
                    "pLabel": odds_label(odds),
                    "n": len(cell),
                    "modelRate": rounded(r.models.value),
                    "modelLo": rounded(r.models.lo),
                    "modelHi": rounded(r.models.hi),
                    "searchRate": rounded(r.search.value),
                    "searchLo": rounded(r.search.lo),
                    "searchHi": rounded(r.search.hi),
                }
            )
    return rows


def sonnet_effort(shots: list[Shot], seeds: Seeds) -> list[SonnetEffortRow]:
    rows: list[SonnetEffortRow] = []
    for effort in SONNET_EFFORTS:
        cell = [
            s
            for s in shots
            if s.odds < EVEN and s.model == SONNET and s.effort == effort
        ]
        if cell:
            r = rates(cell, seeds)
            rows.append(
                {
                    "effort": effort,
                    "n": len(cell),
                    "modelRate": rounded(r.models.value),
                    "searchRate": rounded(r.search.value),
                    "gap": rounded(r.gap.value),
                    "gapLo": rounded(r.gap.lo),
                    "gapHi": rounded(r.gap.hi),
                }
            )
    return rows


def seeds_needed(
    rounds: Components, lost: Components, reliability: float
) -> SeedsNeeded:
    return {
        "rounds": rounded(rounds.seeds_for(reliability), 1),
        "regret": rounded(lost.seeds_for(reliability), 1),
    }


def seeds_ratio(rounds: Components, lost: Components) -> float:
    return rounded(rounds.seeds_for(G80) / lost.seeds_for(G80), 1)


def g_study(seats: list[SeatMatch]) -> GStudyFindings:
    configs = {s.config for s in seats}
    mean_lost = {
        config: np.mean([s.lost_points for s in seats if s.config == config])
        for config in configs
    }
    top = [s for s in seats if mean_lost[s.config] <= TOP_MAX_LOST_PER_MOVE]
    rounds = components(seats, lambda s: s.rounds)
    lost = components(seats, lambda s: s.lost_points)
    top_rounds = components(top, lambda s: s.rounds)
    top_lost = components(top, lambda s: s.lost_points)
    return {
        "configs": len(configs),
        "seeds": len({s.seed for s in seats}),
        "rounds": rounds.shares(),
        "regret": lost.shares(),
        "seedsG80": seeds_needed(rounds, lost, G80),
        "seedsG90": seeds_needed(rounds, lost, G90),
        "ratioAll": seeds_ratio(rounds, lost),
        "ratioTop14": seeds_ratio(top_rounds, top_lost),
    }


def build(db_path: str, regret_path: Path, knowledge_path: Path) -> FindingsPayload:
    regret.run_of(regret_path)
    decisions, shots = load(regret_path, knowledge_path)
    seeds = Seeds(d.seed for d in decisions)
    return {
        "generated": date.today().isoformat(),
        "headline": headline(decisions, shots, seeds),
        "curve": curve(shots, seeds),
        "sonnetEffort": sonnet_effort(shots, seeds),
        "gStudy": g_study(seat_matches(db_path, regret_path, knowledge_path)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Write findings.json, the findings page's numbers, from the analysis databases."
    )
    parser.add_argument("--db", default=DB)
    parser.add_argument("--regret", type=Path, default=regret.PRODUCTION)
    parser.add_argument("--knowledge", type=Path, default=DERIVED / "knowledge.sqlite")
    parser.add_argument(
        "--out", type=Path, default=REPO / "web/online/data/findings.json"
    )
    args = parser.parse_args()
    require_current(args.db)
    findings = build(args.db, args.regret, args.knowledge)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(findings, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
