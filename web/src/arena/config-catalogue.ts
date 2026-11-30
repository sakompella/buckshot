import type { ModelThinkingLevel } from "@earendil-works/pi-ai";

export type ModelKind = "model" | "engine" | "bot";

type Maker = "anthropic" | "openai" | "deepseek";

interface ModelEntry {
  readonly label: string;
  readonly compactLabel: string;
  readonly maker: Maker;
  readonly isPromptedOff?: true;
}

const MODELS: ReadonlyMap<string, ModelEntry> = new Map<string, ModelEntry>([
  ["claude-opus-5-5", { label: "Opus 5.5", compactLabel: "Opus 5.5", maker: "anthropic" }],
  ["claude-sonnet-5-5", { label: "Sonnet 5.5", compactLabel: "Sonnet 5.5", maker: "anthropic" }],
  ["claude-haiku-5-5", { label: "Haiku 5.5", compactLabel: "Haiku 5.5", maker: "anthropic" }],
  ["claude-haiku-4-5-20251001", { label: "Haiku 4.5", compactLabel: "Haiku 4.5", maker: "anthropic" }],
  ["gpt-6-astra", { label: "GPT-6 Astra", compactLabel: "Astra 6", maker: "openai", isPromptedOff: true }],
  ["gpt-6.1-sol", { label: "GPT-6.1 Sol", compactLabel: "Sol 6.1", maker: "openai" }],
  ["gpt-6.1-terra", { label: "GPT-6.1 Terra", compactLabel: "Terra 6.1", maker: "openai" }],
  ["gpt-5.6-terra", { label: "GPT-5.6 Terra", compactLabel: "Terra 5.6", maker: "openai" }],
  ["gpt-6-luna", { label: "GPT-6 Luna", compactLabel: "Luna 6", maker: "openai" }],
  ["oc/deepseek-v4.1-flash-free", { label: "DeepSeek V4.1 Flash", compactLabel: "DeepSeek V4.1", maker: "deepseek" }],
]);

export const BOTS = ["DoN", "Story"] as const;

export type Bot = (typeof BOTS)[number];

const BOT_NAMES: Readonly<Record<Bot, { readonly label: string; readonly compactLabel: string }>> = {
  DoN: { label: "Double or Nothing dealer AI", compactLabel: "DoN AI" },
  Story: { label: "Story dealer AI", compactLabel: "Story AI" },
};

const isBot = (model: string): model is Bot => Object.hasOwn(BOT_NAMES, model);

export interface Engine {
  readonly depth: number;
  readonly budget: number;
  readonly sampled: boolean;
}

export type EngineSeatName = `Engine/${number}/${number}` | `Engine/${number}/${number}/sampled`;

export const engineSeat = ({ depth, budget, sampled }: Engine): EngineSeatName => (sampled ? `Engine/${depth}/${budget}/sampled` : `Engine/${depth}/${budget}`);

const ENGINE_SEAT = /^Engine\/(\d+)\/(\d+)(\/sampled)?$/;

const engineOf = (model: string): Engine | undefined => {
  const [, depth, budget, sampled] = ENGINE_SEAT.exec(model) ?? [];

  return depth === undefined || budget === undefined ? undefined : { depth: Number(depth), budget: Number(budget), sampled: sampled !== undefined };
};

export const ANCHOR_ENGINE_DEPTH = 7;

export const ANCHOR_ENGINE: EngineSeatName = engineSeat({ depth: ANCHOR_ENGINE_DEPTH, budget: 2_000_000, sampled: true });

interface Named {
  readonly id: string;
  readonly label: string;
  readonly compactLabel: string;
  readonly isClaude: boolean;
}

export type ModelDescription =
  | (Named & { readonly kind: "model" })
  | (Named & Engine & { readonly kind: "engine"; readonly isReferenceEngine: boolean })
  | (Named & { readonly kind: "bot" });

export const describeModel = (id: string): ModelDescription => {
  const engine = engineOf(id);

  if (engine !== undefined) {
    const label = `Search engine, depth ${engine.depth}${engine.sampled ? " (sampled reloads)" : ""}`;

    return { kind: "engine", id, label, compactLabel: `Depth-${engine.depth} search`, isClaude: false, ...engine, isReferenceEngine: engine.depth === ANCHOR_ENGINE_DEPTH };
  }

  if (isBot(id)) { return { kind: "bot", id, ...BOT_NAMES[id], isClaude: false }; }

  const entry = MODELS.get(id);

  return { kind: "model", id, label: entry?.label ?? id, compactLabel: entry?.compactLabel ?? id, isClaude: entry?.maker === "anthropic" };
};

const EFFORT_NAMES = { off: "none", minimal: "minimal", low: "low", medium: "medium", high: "high", xhigh: "xhigh", max: "max" } as const satisfies Record<ModelThinkingLevel, string>;

export const EFFORTS = Object.keys(EFFORT_NAMES);

const isLevel = (effort: string): effort is ModelThinkingLevel => Object.hasOwn(EFFORT_NAMES, effort);

export const effortName = (effort: string): string => (isLevel(effort) ? EFFORT_NAMES[effort] : effort);

export const effortParts = (effort: string): ReadonlyArray<string> => effort.split("/");

export const keyOf = (config: { readonly model: string; readonly effort: string }): string => `${config.model}|${config.effort}`;

export const splitKey = (key: string): readonly [string, string] => {
  const [model = "", effort = ""] = key.split("|");

  return [model, effort];
};

export interface ConfigDescription {
  readonly key: string;
  readonly model: ModelDescription;
  readonly effort: string;
  readonly effortLabel: string;
  readonly label: string;
  readonly compactLabel: string;
  readonly isPromptedOff: boolean;
}

export const describeConfig = (model: string, effort: string): ConfigDescription => {
  const described = describeModel(model);
  const isPromptedOff = effort === "off" && MODELS.get(model)?.isPromptedOff === true;
  const effortLabel = `${effortParts(effort).map(effortName).join("/")}${isPromptedOff ? "*" : ""}`;
  const withEffort = (name: string): string => (effort === "" ? name : `${name} ${effortLabel}`);

  return { key: keyOf({ model, effort }), model: described, effort, effortLabel, label: withEffort(described.label), compactLabel: withEffort(described.compactLabel), isPromptedOff };
};

export const configLabel = (model: string, effort: string | undefined): string => (effort === undefined ? model : `${model}-${effort}`);

export const configOfLabel = (label: string): { readonly model: string; readonly effort: string } => {
  const at = label.lastIndexOf("-");
  const effort = label.slice(at + 1);

  return at > 0 && EFFORTS.includes(effort) ? { model: label.slice(0, at), effort } : { model: label, effort: "" };
};
