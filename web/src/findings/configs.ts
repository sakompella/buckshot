import type { ConfigSummary, Summary } from "../arena-viewer/aggregates.ts";
import { isProvisional } from "../arena-viewer/page/data.ts";
import { describeConfig } from "../arena/config-catalogue.ts";
import type { ModelKind } from "../arena/config-catalogue.ts";

export interface Config {
  readonly key: string;
  readonly model: string;
  readonly effort: string;
  readonly kind: ModelKind;
  readonly modelLabel: string;
  readonly effortLabel: string;
  readonly label: string;
  readonly compactLabel: string;
  readonly isFixed: boolean;
  readonly isReference: boolean;
  readonly isClaude: boolean;
  readonly isProvisional: boolean;
  readonly rating: number;
  readonly lo: number;
  readonly hi: number;
  readonly tier: number | null;
  readonly scored: number;
  readonly cost: number;
  readonly secondsPerMove: number | null;
  readonly tokensPerMove: number | null;
  readonly reasonedShare: number | null;
  readonly meanLost: number | null;
  readonly vsEngine: ConfigSummary["vsEngine"];
}

const perMove = (total: number | null, moves: number): number | null => (total === null || moves === 0 ? null : total / moves);

const configOf = (summary: ConfigSummary): Config | undefined => {
  const { model, effort, luckRating } = summary;

  if (luckRating === null || luckRating.interval === null) { return undefined; }

  const described = describeConfig(model, effort);
  const { kind, isClaude } = described.model;
  const isFixed = kind !== "model";

  return {
    key: described.key,
    model,
    effort,
    kind,
    modelLabel: isFixed ? described.model.label : described.model.compactLabel,
    effortLabel: described.effortLabel,
    label: isFixed ? described.label : `${described.model.compactLabel} \u00b7 ${described.effortLabel}`,
    compactLabel: described.compactLabel,
    isFixed,
    isReference: kind === "bot" || (described.model.kind === "engine" && described.model.isReferenceEngine),
    isClaude,
    isProvisional: isProvisional(summary),
    rating: luckRating.rating,
    lo: luckRating.interval.lo,
    hi: luckRating.interval.hi,
    tier: luckRating.tier,
    scored: summary.scored,
    cost: summary.avgCost,
    secondsPerMove: isFixed ? null : perMove(summary.scoredLatency / 1000, summary.scoredMoves),
    tokensPerMove: perMove(summary.scoredReasoning ?? (effort === "off" ? 0 : null), summary.scoredMoves),
    reasonedShare: summary.scoredReasoning === null ? null : perMove(summary.scoredReasonedMoves, summary.scoredMoves),
    meanLost: summary.regret?.meanLost ?? null,
    vsEngine: summary.vsEngine,
  };
};

export const configsOf = (summary: Summary): ReadonlyArray<Config> =>
  summary.configs.flatMap((config) => configOf(config) ?? []).toSorted((left, right) => right.rating - left.rating);

export const TOP_TIER = 1;

export const isTopTier = ({ tier }: Pick<Config, "tier">): boolean => tier === TOP_TIER;

interface Shade {
  readonly model: string;
  readonly light: string;
  readonly dark: string;
}

const SHADES: ReadonlyArray<Shade> = [
  { model: "claude-opus-5-5", light: "#7c2706", dark: "#ffb47e" },
  { model: "claude-sonnet-5-5", light: "#b2400c", dark: "#ff8a45" },
  { model: "claude-haiku-5-5", light: "#dc6c28", dark: "#d4672a" },
  { model: "claude-haiku-4-5-20251001", light: "#eda06e", dark: "#a4542a" },
  { model: "gpt-6.1-terra", light: "#0c2c63", dark: "#b5d6ff" },
  { model: "gpt-6-astra", light: "#1d4f9a", dark: "#84b7ff" },
  { model: "gpt-6.1-sol", light: "#3b72bd", dark: "#5d97ea" },
  { model: "gpt-5.6-terra", light: "#6d9dd8", dark: "#3f73c2" },
  { model: "gpt-6-luna", light: "#9cc1ea", dark: "#2d5794" },
];

export const modelsInShadeOrder = (configs: ReadonlyArray<Config>): ReadonlyArray<Config> =>
  SHADES.flatMap(({ model }) => configs.find((config) => !config.isFixed && config.model === model) ?? []);

export const shadeCss = (): string => SHADES.map(({ model, light, dark }) => `[data-family="${model}"]{--c:light-dark(${light},${dark})}`).join("");
