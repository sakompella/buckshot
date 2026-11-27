import { Option } from "effect";
import type { Html, HtmlBuilder } from "foldkit/html";

import { describeConfig, describeModel, keyOf } from "../../arena/config-catalogue.ts";
import { CERTAIN_TYPES } from "../api.ts";
import type { CertainMistakes, CertainRate, CertainType, OpportunityType } from "../api.ts";
import { linScale } from "../../charts/scales.ts";
import { anchorId, chartWidth, REFERENCE, REFERENCE_DASH, tippedDot } from "./charts.ts";
import { baseOrder, CERTAIN_NAMES, byEffort, colorOf, fmtShare, fmtTime, groupBy, sumOf } from "./data.ts";
import type { MatchRow, SeatFull } from "./data.ts";
import { memoLast } from "./derived.ts";
import { Message } from "./model.ts";
import type { CertainCell } from "./model.ts";

type H = HtmlBuilder<Message>;

const CERTAIN_TABLE = "certain-table";

const FEWEST_FOR_RATE = 20;

export interface Cell {
  readonly type: CertainType;
  readonly mistakes: number;
  readonly opportunities: number;
  readonly bounds: CertainRate["bounds"];
}

export interface Row {
  readonly key: string;
  readonly model: string;
  readonly effort: string;
  readonly cells: ReadonlyArray<Cell>;
}

export interface Tallies {
  readonly rows: ReadonlyArray<Row>;
  readonly models: ReadonlyArray<Row>;
  readonly pooled: ReadonlyArray<Cell>;
  readonly provenBlanks: { readonly gaveTurnAway: number; readonly total: number };
  readonly hiddenHealth: number;
}

const hasRate = ({ opportunities }: Cell): boolean => opportunities >= FEWEST_FOR_RATE;

const cellOf = (type: CertainType, parts: ReadonlyArray<CertainRate>, whole: CertainRate | undefined): Cell => ({
  type,
  mistakes: sumOf(parts.map(({ chose }) => chose)),
  opportunities: sumOf(parts.map(({ opportunities }) => opportunities)),
  bounds: whole?.bounds ?? null,
});

const inStrengthOrder = <A extends { readonly model: string; readonly effort: string }>(items: ReadonlyArray<A>): ReadonlyArray<A> =>
  items.toSorted((left, right) => baseOrder(left.model) - baseOrder(right.model) || byEffort(left.effort, right.effort));

const ofType = (own: ReadonlyArray<CertainRate>, type: OpportunityType) => own.filter((rate) => rate.type === type);

/** A model's or the pooled row keeps its written interval only while all its configs are shown; a filtered selection has no interval. */
export const talliesOf = memoLast((rates: ReadonlyArray<CertainRate>, kept: ReadonlySet<string>): Tallies => {
  const configs = rates.filter(({ scope }) => scope === "config");
  const shown = configs.filter((rate) => kept.has(keyOf(rate)));
  const writtenOf = (scope: CertainRate["scope"], model: string, type: OpportunityType) => rates.find((rate) => rate.scope === scope && rate.model === model && rate.type === type);
  const modelNames = [...new Set(shown.map(({ model }) => model))].toSorted((left, right) => baseOrder(left) - baseOrder(right));
  const blanks = ofType(shown, "gave_turn_away");

  return {
    rows: inStrengthOrder([...groupBy(shown, keyOf).values()].flatMap(([first]) => (first === undefined ? [] : [first]))).map(({ model, effort }) => ({
      key: keyOf({ model, effort }),
      model,
      effort,
      cells: CERTAIN_TYPES.map((type) => {
        const own = shown.filter((rate) => rate.model === model && rate.effort === effort && rate.type === type);

        return cellOf(type, own, own[0]);
      }),
    })),
    models: modelNames.map((model) => {
      const mine = shown.filter((rate) => rate.model === model);
      const isWhole = mine.length === configs.filter((rate) => rate.model === model).length;

      return { key: model, model, effort: "", cells: CERTAIN_TYPES.map((type) => cellOf(type, ofType(mine, type), isWhole ? writtenOf("model", model, type) : undefined)) };
    }),
    pooled: CERTAIN_TYPES.map((type) => cellOf(type, ofType(shown, type), shown.length === configs.length ? writtenOf("all", "", type) : undefined)),
    provenBlanks: { gaveTurnAway: sumOf(blanks.map(({ chose }) => chose)), total: sumOf(blanks.map(({ opportunities }) => opportunities)) },
    hiddenHealth: sumOf(ofType(shown, "hidden_health").map(({ opportunities }) => opportunities)),
  };
});

const matchesById = memoLast((matches: ReadonlyArray<MatchRow>): ReadonlyMap<string, MatchRow> => new Map(matches.map((match) => [match.matchId, match])));

/** The arena server's per-move certain mistakes, which let a count open the matches it was made in. */
export interface CertainLinks {
  readonly certain: CertainMistakes;
  readonly seats: ReadonlyArray<SeatFull>;
  readonly allMatches: ReadonlyArray<MatchRow>;
}

interface Listed {
  readonly count: number;
  readonly startedAt: string;
  readonly opponent: SeatFull | undefined;
}

const listedOf = ({ certain, seats, allMatches }: CertainLinks, { key, type }: CertainCell): ReadonlyArray<Listed> => {
  const matches = matchesById(allMatches);

  const found = certain.moveSeat.flatMap((seatAt, move) => {
    const seat = seats[seatAt];

    return seat !== undefined && keyOf(seat) === key && certain.moveType[move] === CERTAIN_TYPES.indexOf(type) ? [{ seat }] : [];
  });

  return [...groupBy(found, ({ seat }) => seat.matchId).values()]
    .flatMap((moves): ReadonlyArray<Listed> => {
      const [first] = moves;

      return first === undefined
        ? []
        : [
            {
              count: moves.length,
              startedAt: first.seat.startedAt,
              opponent: matches.get(first.seat.matchId)?.seats.find(({ player }) => player !== first.seat.player),
            },
          ];
    })
    .toSorted((left, right) => right.startedAt.localeCompare(left.startedAt));
};

/**
 * A resample of zero mistakes is all zeros, and decisions within a match are not independent, so no interval is drawn for
 * a zero count: it shows as zero observed out of its opportunities.
 */
const boundsOf = (cell: Cell): CertainRate["bounds"] => (cell.mistakes === 0 ? null : cell.bounds);

const fmtBounds = (cell: Cell): string => {
  const bounds = boundsOf(cell);

  return bounds === null ? "" : ` [${fmtShare(bounds.lo)}, ${fmtShare(bounds.hi)}]`;
};

const intervalView = (h: H, cell: Cell): Html => h.span([h.Class("pm")], [fmtBounds(cell)]);

const cellView = (h: H, cell: Cell, link: { readonly key: string; readonly isOpen: boolean } | null): Html => {
  const label = h.DataAttribute("label", CERTAIN_NAMES[cell.type]);

  if (cell.opportunities === 0) { return h.td([label], ["–"]); }

  const counts = `${cell.mistakes.toLocaleString()} / ${cell.opportunities.toLocaleString()}`;

  return h.td(
    [label],
    [
      link !== null && cell.mistakes > 0
        ? h.button([h.Type("button"), h.Class("cmb"), h.AriaExpanded(link.isOpen), h.OnClick(Message.ClickedCertainCount({ key: link.key, type: cell.type }))], [counts])
        : h.span([], [counts]),
      hasRate(cell) ? h.span([h.Class("cmr")], [h.b([], [fmtShare(cell.mistakes / cell.opportunities)]), cell.bounds === null ? h.empty : intervalView(h, cell)]) : h.empty,
    ],
  );
};

const matchesView = (h: H, listed: ReadonlyArray<Listed>): Html =>
  h.div(
    [h.Class("chips cmmatches")],
    listed.map(({ count, startedAt, opponent }) =>
      h.span(
        [h.Class("chip")],
        [
          opponent === undefined ? h.empty : h.i([h.Style({ background: colorOf(opponent.model) })], []),
          `${fmtTime(startedAt)}${opponent === undefined ? "" : ` · vs ${describeConfig(opponent.model, opponent.effort).label}`}${count > 1 ? ` · ${count} mistakes` : ""}`,
        ],
      ),
    ),
  );

const rowView = (h: H, maybeLinks: Option.Option<CertainLinks>, row: Row, maybeOpen: Option.Option<CertainCell>): ReadonlyArray<Html> => {
  const open = Option.filter(maybeOpen, ({ key }) => key === row.key);
  const isLinked = Option.isSome(maybeLinks);

  return [
    h.keyed("tr")(
      row.key,
      [h.Class(Option.isSome(open) ? "sel" : "")],
      [
        h.td([], [h.span([h.Class("dot"), h.Style({ background: colorOf(row.model) })], []), `${describeModel(row.model).label} `, h.span([h.Class("eff")], [`[${describeConfig(row.model, row.effort).effortLabel}]`])]),
        ...row.cells.map((cell) => cellView(h, cell, isLinked ? { key: row.key, isOpen: Option.exists(open, ({ type }) => type === cell.type) } : null)),
      ],
    ),
    Option.match(Option.all([open, maybeLinks]), {
      onNone: () => h.empty,
      onSome: ([cell, links]) => h.keyed("tr")(`drill-${row.key}`, [h.Class("drill")], [h.td([h.Colspan(CERTAIN_TYPES.length + 1)], [matchesView(h, listedOf(links, cell))])]),
    }),
  ];
};

export const certainTableView = (h: H, rates: ReadonlyArray<CertainRate>, kept: ReadonlySet<string>, maybeLinks: Option.Option<CertainLinks>, maybeOpen: Option.Option<CertainCell>): Html => {
  const { rows, pooled } = talliesOf(rates, kept);

  return h.div(
    [h.Id(CERTAIN_TABLE)],
    [
      h.h3([], ["Certain mistakes by config"]),
      rows.length === 0
        ? h.div([h.Class("empty")], ["No config in this filter has a decision with a proven shell."])
        : h.div(
            [h.Class("card")],
            [
              h.table(
                [h.Class("cmt")],
                [
                  h.thead([], [h.tr([], ["Model", ...CERTAIN_TYPES.map((type) => CERTAIN_NAMES[type])].map((title) => h.th([], [title])))]),
                  h.tbody([], [...rows.flatMap((row) => rowView(h, maybeLinks, row, maybeOpen)), h.tr([h.Class("pooled")], [h.td([], ["All shown configs"]), ...pooled.map((cell) => cellView(h, cell, null))])]),
                ],
              ),
            ],
          ),
    ],
  );
};

const ROW = 24;

const TOP = 8;

const BOTTOM = 26;

const stepOf = (most: number): number => [0.005, 0.01, 0.02, 0.05, 0.1].find((step) => most / step <= 5) ?? 0.2;

const tickLabel = (value: number) => `${+(value * 100).toFixed(1)}%`;

const panelView = (h: H, type: CertainType, models: ReadonlyArray<Row>, pooled: Cell, width: number): Html => {
  const isNarrow = width < 420;
  const [left, right] = isNarrow ? [78, 78] : [96, 92];
  const cellsOf = models.flatMap(({ model, cells }) => cells.filter((cell) => cell.type === type).map((cell) => ({ model, cell })));
  const pooledShare = pooled.opportunities === 0 ? 0 : pooled.mistakes / pooled.opportunities;
  const most = Math.max(pooledShare, ...cellsOf.map(({ cell }) => cell.bounds?.hi ?? (hasRate(cell) ? cell.mistakes / cell.opportunities : 0)));
  const step = stepOf(most);
  const top = Math.max(step, Math.ceil(most / step) * step);
  const ticks = Array.from({ length: Math.round(top / step) + 1 }, (_tick, index) => index * step);
  const x = linScale(0, top, left, width - right, ticks);
  const height = TOP + models.length * ROW + BOTTOM;

  return h.svg(
    [h.Width(String(width)), h.Height(String(height))],
    [
      ...x.ticks.map((tick) =>
        h.g(
          [],
          [
            h.line([h.Class("grid"), h.X1(String(x.at(tick))), h.X2(String(x.at(tick))), h.Y1(String(TOP)), h.Y2(String(height - BOTTOM))], []),
            h.text([h.X(String(x.at(tick))), h.Y(String(height - BOTTOM + 16)), h.TextAnchor("middle")], [tickLabel(tick)]),
          ],
        ),
      ),
      h.line([h.X1(String(x.at(pooledShare))), h.X2(String(x.at(pooledShare))), h.Y1(String(TOP)), h.Y2(String(height - BOTTOM)), h.Stroke(REFERENCE), h.StrokeDasharray(REFERENCE_DASH)], []),
      ...cellsOf.map(({ model, cell }, index) => {
        const y = TOP + index * ROW + ROW / 2;
        const color = colorOf(model);
        const counts = cell.opportunities === 0 ? "–" : `${cell.mistakes.toLocaleString()} / ${cell.opportunities.toLocaleString()}`;
        const bounds = boundsOf(cell);
        const name = isNarrow ? describeModel(model).compactLabel : describeModel(model).label;

        return h.g(
          [],
          [
            h.text([h.X(String(left - 8)), h.Y(String(y + 4)), h.TextAnchor("end"), h.Style({ fill: color })], [name]),
            hasRate(cell)
              ? h.g(
                  [],
                  [
                    bounds === null
                      ? h.empty
                      : h.line([h.X1(String(x.at(bounds.lo))), h.X2(String(x.at(bounds.hi))), h.Y1(String(y)), h.Y2(String(y)), h.Stroke(color), h.StrokeOpacity("0.4"), h.StrokeWidth("3")], []),
                    tippedDot(
                      h,
                      anchorId("certain", type, model),
                      `${describeModel(model).label} · ${cell.mistakes.toLocaleString()} of ${cell.opportunities.toLocaleString()} opportunities, ${fmtShare(cell.mistakes / cell.opportunities)}${fmtBounds(cell)}`,
                      String(x.at(cell.mistakes / cell.opportunities)),
                      String(y),
                      "3.5",
                      color,
                    ),
                  ],
                )
              : h.empty,
            h.text([h.X(String(width - right + 8)), h.Y(String(y + 4))], [counts]),
          ],
        );
      }),
    ],
  );
};

const pooledNote = (cell: Cell): string =>
  `All shown configs: ${cell.mistakes.toLocaleString()} of ${cell.opportunities.toLocaleString()}${hasRate(cell) ? `, ${fmtShare(cell.mistakes / cell.opportunities)}${fmtBounds(cell)}` : ""}`;

export const certainView = (h: H, rates: ReadonlyArray<CertainRate>, kept: ReadonlySet<string>, width: number, content: number): Html => {
  const { models, pooled, provenBlanks, hiddenHealth } = talliesOf(rates, kept);
  const figure = chartWidth(width, content);

  return h.div(
    [],
    [
      h.h3([], ["Certain mistakes"]),
      h.p([h.Class("sub")], ["All selected efforts, pooled. Opportunities are the decisions where the mistake was one of the legal moves."]),
      models.length === 0
        ? h.div([h.Class("empty")], ["No config in this filter has a decision with a proven shell."])
        : h.div(
            [h.Class("chartrow")],
            pooled.map((cell) => h.figure([], [h.h4([], [CERTAIN_NAMES[cell.type]]), h.p([h.Class("sub")], [pooledNote(cell)]), panelView(h, cell.type, models, cell, figure)])),
          ),
      h.p(
        [h.Class("k")],
        [
          `Not counted: giving the turn away on a proven blank (${provenBlanks.gaveTurnAway.toLocaleString()} of ${provenBlanks.total.toLocaleString()}), because it is not proven worse, and ${hiddenHealth.toLocaleString()} decisions where a jammed opponent hid its health. `,
          h.button([h.Type("button"), h.Class("tablelink"), h.OnClick(Message.ClickedTableLink({ id: CERTAIN_TABLE }))], ["Each config's counts and matches are in a table further down."]),
        ],
      ),
    ],
  );
};
