import type { Html, HtmlBuilder } from "foldkit/html";

import { describeModel } from "../../arena/config-catalogue.ts";
import { fmtRating } from "./data.ts";
import type { Derived, ModelStats } from "./derived.ts";
import { inRankOrder } from "./leaderboard.ts";
import type { Message } from "./model.ts";
import { INTERVAL_PERCENT } from "./ratings.ts";
import type { Rating } from "./ratings.ts";

type H = HtmlBuilder<Message>;

// The first chart: every ranked config's headline rating (derived.ts) with its interval, best first, and the search engines as
// labelled reference lines. Each bar is one config's own interval.

interface Rated {
  readonly m: ModelStats;
  readonly elo: Rating;
}

const STEP = 50;

const scaleOf = (rated: ReadonlyArray<Rated>) => {
  const ends = rated.flatMap(({ elo }) => [elo.rating, elo.interval?.lo ?? elo.rating, elo.interval?.hi ?? elo.rating]);
  const from = Math.floor(Math.min(0, ...ends) / STEP) * STEP;
  const to = Math.ceil(Math.max(0, ...ends) / STEP) * STEP;

  return { at: (elo: number) => ((elo - from) / (to - from)) * 100, ticks: Array.from({ length: (to - from) / STEP + 1 }, (_, index) => from + index * STEP) };
};

const ratedOf = (stats: ReadonlyArray<ModelStats>, ratings: ReadonlyMap<string, Rating>): ReadonlyArray<Rated> =>
  stats.flatMap((m) => {
    const elo = ratings.get(m.key);

    return elo === undefined ? [] : [{ m, elo }];
  });

export const forestView = (h: H, derived: Derived): Html => {
  const ranked = inRankOrder(derived.pooled, derived.ranks, derived.ratings).filter(({ key }) => derived.ranks.has(key));
  const rows = ratedOf(ranked.filter(({ model }) => describeModel(model).kind === "model"), derived.ratings);
  const anchors = ratedOf(ranked.filter(({ model }) => describeModel(model).kind !== "model"), derived.ratings);

  if (rows.length === 0) { return h.p([h.Class("k")], ["No ranked config for this filter."]); }

  const scale = scaleOf([...rows, ...anchors]);
  const left = (elo: number) => ({ left: `${scale.at(elo)}%` });
  const lines = [h.div([h.Class("fzero"), h.Style(left(0))], []), ...anchors.map(({ elo }) => h.div([h.Class("fanchor"), h.Style(left(elo.rating))], []))];

  // The tracks only draw the numbers beside them, so screen readers skip them and read each row's name and value.
  const row = (name: ReadonlyArray<Html | string>, track: ReadonlyArray<Html>, value: ReadonlyArray<Html | string>, className = "frow", isDrawing = true) =>
    h.div([h.Class(className)], [h.span([h.Class("fname")], name), h.div([h.Class("ftrack"), ...(isDrawing ? [h.AriaHidden(true)] : [])], [...lines, ...track]), h.span([h.Class("fval")], value)]);

  return h.div(
    [h.Class("forest")],
    [
      ...anchors.map(({ m, elo }) =>
        row([], [h.span([h.Class(scale.at(elo.rating) > 50 ? "falabel end" : "falabel"), h.Style(left(elo.rating))], [`${m.label} ${fmtRating(elo.rating)}`])], [], "frow fhead", false),
      ),
      ...rows.map(({ m, elo }) =>
        row(
          [m.label],
          [
            ...(elo.interval === null ? [] : [h.div([h.Class("fci"), h.Style({ left: `${scale.at(elo.interval.lo)}%`, width: `${scale.at(elo.interval.hi) - scale.at(elo.interval.lo)}%`, background: m.color })], [])]),
            h.div([h.Class(`fdot ${describeModel(m.model).isClaude ? "a" : "o"}`), h.Style({ ...left(elo.rating), background: m.color })], []),
          ],
          [fmtRating(elo.rating), ...(elo.interval === null ? [] : [h.span([h.Class("sr")], [`, ${INTERVAL_PERCENT} interval`]), h.span([h.Class("pm")], [` ${fmtRating(elo.interval.lo)} to ${fmtRating(elo.interval.hi)}`])])],
        ),
      ),
      row([], [h.div([h.Class("faxis")], scale.ticks.map((tick) => h.span([h.Style(left(tick))], [fmtRating(tick)])))], [], "frow ffoot"),
    ],
  );
};
