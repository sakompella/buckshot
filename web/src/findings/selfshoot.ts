import { linScale } from "../charts/scales.ts";
import type { Scale } from "../charts/scales.ts";
import { cellPath, tapCells } from "../charts/tap-cells.ts";
import type { CurvePoint, EffortRow, Findings, Group } from "./data.ts";
import { isBelowEven } from "./data.ts";
import { drawing, line, LAYOUTS, pct, pctInterval, points, pointsInterval, px, svgText, tipped } from "./svg.ts";
import type { Layout } from "./svg.ts";

type Series = Group | "search" | "ppo";

const GROUP_NAMES: Readonly<Record<Group, string>> = { strong: "Strong LLMs", haiku: "Haiku 4.5 and 5.5", luna: "Luna 6" };

const LINE_LABELS: Readonly<Record<Layout, Readonly<Record<Series, string>>>> = {
  wide: { strong: "Strong LLMs", search: "Minimax engine", ppo: "Self-play PPO-EH", haiku: "Haiku", luna: "Luna" },
  narrow: { strong: "Strong", search: "Engine", ppo: "PPO-EH", haiku: "Haiku", luna: "Luna" },
};

interface PolicyPoint {
  readonly pLive: number;
  readonly pLabel: string;
  readonly n: number;
  readonly rate: number;
}

/** The self-play transformer on the strong LLMs' plain shots: the share where its top move between the two shots is to shoot itself. */
const PPO_EH: ReadonlyArray<PolicyPoint> = [
  { pLive: 0.25, pLabel: "1/4", n: 417, rate: 0.13908872901678657 },
  { pLive: 1 / 3, pLabel: "1/3", n: 1262, rate: 0.12916006339144215 },
  { pLive: 0.4, pLabel: "2/5", n: 227, rate: 0.03524229074889868 },
  { pLive: 0.5, pLabel: "1/2", n: 4335, rate: 0.09596309111880046 },
  { pLive: 0.6, pLabel: "3/5", n: 472, rate: 0.0211864406779661 },
  { pLive: 2 / 3, pLabel: "2/3", n: 2187, rate: 0.02240512117055327 },
  { pLive: 0.75, pLabel: "3/4", n: 770, rate: 0.02207792207792208 },
];

const PPO_EH_BELOW = PPO_EH.filter(isBelowEven);

const PPO_EH_BELOW_EVEN = PPO_EH_BELOW.reduce((total, { n, rate }) => total + n * rate, 0) / PPO_EH_BELOW.reduce((total, { n }) => total + n, 0);

const FRAME = {
  wide: { width: 960, height: 400, left: 48, right: 604, top: 44, bottom: 340, panelX: 700, panelRight: 944, panelTop: 44, panelBottom: 340 },
  narrow: { width: 360, height: 580, left: 36, right: 350, top: 40, bottom: 268, panelX: 36, panelRight: 350, panelTop: 372, panelBottom: 540 },
} as const;

const DRAWN: ReadonlyArray<Group> = ["luna", "haiku", "strong"];

const REACH = 16;

interface Dot {
  readonly x: number;
  readonly y: number;
  readonly r: number;
  readonly series: Series;
  readonly tip: string;
}

const modelTip = (point: CurvePoint): string =>
  `${GROUP_NAMES[point.group]} at P(live) ${point.pLabel} \u00b7 shot themselves on ${pct(point.modelRate)} ${pctInterval(point.modelLo, point.modelHi)} of ${point.n.toLocaleString("en-US")} plain shots \u00b7 minimax engine on the same states ${pct(point.searchRate)} ${pctInterval(point.searchLo, point.searchHi)}`;

const searchTip = (point: CurvePoint): string =>
  `Minimax engine on the strong LLMs' states at P(live) ${point.pLabel} \u00b7 prefers shooting itself on ${pct(point.searchRate)} ${pctInterval(point.searchLo, point.searchHi)} of ${point.n.toLocaleString("en-US")} shots`;

const ppoTip = (point: PolicyPoint): string =>
  `Self-play transformer (PPO-EH) on the strong LLMs' states at P(live) ${point.pLabel} \u00b7 its top shot is at itself on ${pct(point.rate)} of ${point.n.toLocaleString("en-US")} shots`;

const RADIUS: Readonly<Record<Series, number>> = { strong: 4, search: 3.5, ppo: 3.5, haiku: 3, luna: 2.5 };

const separateLabels = (ys: ReadonlyArray<number>, gap: number): ReadonlyArray<number> => {
  const order = ys.map((y, index) => ({ y, index })).toSorted((left, right) => left.y - right.y);
  const placed: Array<number> = [];

  for (const { y } of order) { placed.push(Math.max(y, (placed.at(-1) ?? -Infinity) + gap)); }

  return ys.map((_, index) => placed[order.findIndex((entry) => entry.index === index)] ?? 0);
};

const pathOf = (spots: ReadonlyArray<readonly [number, number]>): string => spots.map(([x, y], index) => `${index === 0 ? "M" : "L"}${px(x)},${px(y)}`).join("");

const mainPanel = (curve: ReadonlyArray<CurvePoint>, layout: Layout): string => {
  const frame = FRAME[layout];
  const pValues = [...new Map([...curve, ...PPO_EH].map((point) => [point.pLabel, point.pLive])).entries()].map(([label, p]) => [p, label] as const).toSorted(([left], [right]) => left - right);
  const x: Scale = linScale(layout === "wide" ? 0.1 : 0.08, 0.8, frame.left, frame.right, pValues.map(([p]) => p));
  const y: Scale = linScale(0, 1, frame.bottom, frame.top, [0, 0.25, 0.5, 0.75, 1]);
  const byGroup = (group: Group) => curve.filter((point) => point.group === group).toSorted((left, right) => left.pLive - right.pLive);
  const strong = byGroup("strong");

  const dots: ReadonlyArray<Dot> = [
    ...DRAWN.flatMap((group) => byGroup(group).map((point) => ({ x: x.at(point.pLive), y: y.at(point.modelRate), r: RADIUS[group], series: group, tip: modelTip(point) }))),
    ...strong.map((point) => ({ x: x.at(point.pLive), y: y.at(point.searchRate), r: RADIUS.search, series: "search" as const, tip: searchTip(point) })),
    ...PPO_EH.map((point) => ({ x: x.at(point.pLive), y: y.at(point.rate), r: RADIUS.ppo, series: "ppo" as const, tip: ppoTip(point) })),
  ];

  const cells = tapCells(dots, REACH);
  const lineOf = (group: Group) => `<path class="s-${group}" d="${pathOf(byGroup(group).map((point) => [x.at(point.pLive), y.at(point.modelRate)]))}"/>`;
  const whiskers = strong.flatMap((point) => [line(x.at(point.pLive), y.at(point.modelLo), x.at(point.pLive), y.at(point.modelHi), ' class="w-strong"'), line(x.at(point.pLive), y.at(point.searchLo), x.at(point.pLive), y.at(point.searchHi), ' class="w-search"')]);

  const first = (group: Group) => byGroup(group)[0];

  const labelled: ReadonlyArray<readonly [Series, number]> = [
    ...DRAWN.flatMap((group) => {
      const point = first(group);

      return point === undefined ? [] : [[group, y.at(point.modelRate)] as const];
    }),
    ...(strong[0] === undefined ? [] : [["search", y.at(strong[0].searchRate)] as const]),
    ...(PPO_EH[0] === undefined ? [] : [["ppo", y.at(PPO_EH[0].rate)] as const]),
  ];

  const labelYs = separateLabels(labelled.map(([, at]) => at + 4), layout === "wide" ? 15 : 13);
  const labelX = x.at(pValues[0]?.[0] ?? 0.25) - 9;
  const half = x.at(0.5);

  return [
    `<rect class="band" x="${px(x.at(0.2))}" y="${frame.top}" width="${px(half - x.at(0.2))}" height="${frame.bottom - frame.top}"/>`,
    svgText(half - 6, frame.top + 14, layout === "wide" ? "more blanks than lives" : "more blanks", ' class="note" text-anchor="end"'),
    ...y.ticks.map((tick) => line(frame.left, y.at(tick), frame.right, y.at(tick), ' class="grid"') + svgText(frame.left - 6, y.at(tick) + 4, pct(tick, 0), ' class="tick" text-anchor="end"')),
    ...pValues.map(([p, label]) => line(x.at(p), frame.bottom, x.at(p), frame.bottom + 4, ' class="axis"') + svgText(x.at(p), frame.bottom + 17, label, ' class="tick" text-anchor="middle"')),
    line(half, frame.top - 4, half, frame.bottom, ' class="rule"'),
    svgText(half + 6, frame.top - 9, "50% live", ' class="note" text-anchor="start"'),
    svgText(frame.left, frame.top - 22, "% of plain shots aimed at self", ' class="title"'),
    svgText((frame.left + frame.right) / 2, frame.bottom + 36, layout === "wide" ? "Chance the chambered shell is live, P(live)" : "P(live) of the chambered shell", ' class="axis-title" text-anchor="middle"'),
    ...whiskers,
    `<path class="s-search" d="${pathOf(strong.map((point) => [x.at(point.pLive), y.at(point.searchRate)]))}"/>`,
    `<path class="s-ppo" d="${pathOf(PPO_EH.map((point) => [x.at(point.pLive), y.at(point.rate)]))}"/>`,
    ...DRAWN.map(lineOf),
    ...labelled.map(([series], index) => svgText(labelX, labelYs[index] ?? 0, LINE_LABELS[layout][series], ` class="label halo l-${series}" text-anchor="end"`)),
    ...dots.map((dot, index) => tipped(dot.tip, `<path class="hit" d="${cellPath(cells[index] ?? [])}"/><circle class="d-${dot.series}" cx="${px(dot.x)}" cy="${px(dot.y)}" r="${dot.r}"/>`)),
  ].join("");
};

const effortTip = (row: EffortRow): string =>
  `Sonnet 5.5 \u00b7 ${row.effort} \u00b7 shot itself on ${pct(row.modelRate)} of ${row.n} plain shots below 50% live \u00b7 minimax engine ${pct(row.searchRate)} \u00b7 gap ${points(row.gap)} ${pointsInterval(row.gapLo, row.gapHi)} points`;

const effortPanel = (rows: ReadonlyArray<EffortRow>, layout: Layout): string => {
  const frame = FRAME[layout];
  const { panelX, panelRight, panelTop, panelBottom } = frame;
  const step = (panelRight - panelX - 36) / Math.max(1, rows.length - 1);
  const xAt = (index: number) => panelX + 24 + index * step;
  const y = linScale(0, 1, panelBottom, panelTop, [0, 0.5, 1]);
  const first = rows[0];
  const last = rows.at(-1);

  const ends = [
    first === undefined ? "" : svgText(xAt(0) - 4, y.at(first.modelRate) - 11, `${first.effort} ${pct(first.modelRate, 0)}`, ' class="label halo l-strong" text-anchor="start"'),
    last === undefined ? "" : svgText(xAt(rows.length - 1) + 4, y.at(last.modelRate) + (last.modelRate < last.searchRate ? 19 : -11), `${last.effort} ${pct(last.modelRate, 0)}`, ' class="label halo l-strong" text-anchor="end"'),
  ];

  return [
    svgText(panelX, panelTop - 22, "Sonnet 5.5 by effort", ' class="title"'),
    ...y.ticks.map((tick) => line(panelX + 12, y.at(tick), panelRight, y.at(tick), ' class="grid"') + svgText(panelX + 6, y.at(tick) + 4, pct(tick, 0), ' class="tick" text-anchor="end"')),
    ...rows.map((row, index) => svgText(xAt(index), panelBottom + 17, row.effort, ' class="tick" text-anchor="middle"')),
    `<path class="s-search" d="${pathOf(rows.map((row, index) => [xAt(index), y.at(row.searchRate)]))}"/>`,
    `<path class="s-strong" d="${pathOf(rows.map((row, index) => [xAt(index), y.at(row.modelRate)]))}"/>`,
    ...ends,
    ...rows.map((row, index) =>
      tipped(effortTip(row), [
        `<rect class="hit" x="${px(xAt(index) - step / 2)}" y="${panelTop}" width="${px(step)}" height="${panelBottom - panelTop}"/>`,
        `<circle class="d-search" cx="${px(xAt(index))}" cy="${px(y.at(row.searchRate))}" r="3"/>`,
        `<circle class="d-strong" cx="${px(xAt(index))}" cy="${px(y.at(row.modelRate))}" r="4.5"/>`,
      ].join(""))),
  ].join("");
};

const label = (findings: Findings): string =>
  `Chart. Below 50% live, strong LLMs shoot themselves on ${pct(findings.headline.strongModelRate, 0)} of plain shots; the minimax engine prefers it on ${pct(findings.headline.strongSearchRate, 0)} and the self-play transformer on ${pct(PPO_EH_BELOW_EVEN, 0)}.`;

export const selfShotFigure = (findings: Findings): string =>
  LAYOUTS.map((layout) => drawing(layout, FRAME[layout].width, FRAME[layout].height, label(findings), mainPanel(findings.curve, layout) + effortPanel(findings.sonnetEffort, layout))).join("");
