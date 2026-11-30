import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";

import { isEngine } from "../src/arena/agent.ts";
import { ANCHOR_ENGINE, describeConfig, describeModel, engineSeat } from "../src/arena/config-catalogue.ts";
import type { ModelKind } from "../src/arena/config-catalogue.ts";

const CONFIGS: ReadonlyArray<readonly [string, string, { readonly kind: ModelKind; readonly label: string; readonly compactLabel: string; readonly isClaude: boolean; readonly isPromptedOff: boolean }]> = [
  ["claude-opus-5-5", "max", { kind: "model", label: "Opus 5.5 max", compactLabel: "Opus 5.5 max", isClaude: true, isPromptedOff: false }],
  ["claude-opus-5-5", "off/low", { kind: "model", label: "Opus 5.5 none/low", compactLabel: "Opus 5.5 none/low", isClaude: true, isPromptedOff: false }],
  ["claude-haiku-4-5-20251001", "medium", { kind: "model", label: "Haiku 4.5 medium", compactLabel: "Haiku 4.5 medium", isClaude: true, isPromptedOff: false }],
  ["gpt-6.1-terra", "max", { kind: "model", label: "GPT-6.1 Terra max", compactLabel: "Terra 6.1 max", isClaude: false, isPromptedOff: false }],
  ["gpt-5.6-terra", "high", { kind: "model", label: "GPT-5.6 Terra high", compactLabel: "Terra 5.6 high", isClaude: false, isPromptedOff: false }],
  ["gpt-6-astra", "off", { kind: "model", label: "GPT-6 Astra none*", compactLabel: "Astra 6 none*", isClaude: false, isPromptedOff: true }],
  ["gpt-6-astra", "low", { kind: "model", label: "GPT-6 Astra low", compactLabel: "Astra 6 low", isClaude: false, isPromptedOff: false }],
  ["claude-new-9", "high", { kind: "model", label: "claude-new-9 high", compactLabel: "claude-new-9 high", isClaude: false, isPromptedOff: false }],
  ["Engine/7/2000000/sampled", "", { kind: "engine", label: "Search engine, depth 7 (sampled reloads)", compactLabel: "Depth-7 search", isClaude: false, isPromptedOff: false }],
  ["Engine/2/20000", "", { kind: "engine", label: "Search engine, depth 2", compactLabel: "Depth-2 search", isClaude: false, isPromptedOff: false }],
  ["DoN", "", { kind: "bot", label: "Double or Nothing dealer AI", compactLabel: "DoN AI", isClaude: false, isPromptedOff: false }],
  ["Story", "", { kind: "bot", label: "Story dealer AI", compactLabel: "Story AI", isClaude: false, isPromptedOff: false }],
  ["story", "", { kind: "model", label: "story", compactLabel: "story", isClaude: false, isPromptedOff: false }],
  ["toString", "", { kind: "model", label: "toString", compactLabel: "toString", isClaude: false, isPromptedOff: false }],
];

test.each(CONFIGS)("%s at effort %p reads as the catalogue names it", (model, effort, expected) => {
  const described = describeConfig(model, effort);

  expect({ kind: described.model.kind, label: described.label, compactLabel: described.compactLabel, isClaude: described.model.isClaude, isPromptedOff: described.isPromptedOff }).toEqual(expected);
  expect(described.key).toBe(`${model}|${effort}`);
});

test("an engine seat is read as the arena's seat schema reads it, and only the depth-7 search is the reference engine", () => {
  for (const seat of ["Engine/2/20000", "Engine/6/20000/sampled", "Engine/6/20000/static", "Engine/x/1", "claude-opus-5-5"]) { expect(describeModel(seat).kind === "engine").toBe(isEngine(seat)); }

  expect(["Engine/7/2000000/sampled", "Engine/7/20000", "Engine/6/20000/sampled"].map((seat) => {
    const described = describeModel(seat);

    return described.kind === "engine" && described.isReferenceEngine;
  })).toEqual([true, true, false]);
  expect(describeModel(ANCHOR_ENGINE)).toMatchObject({ kind: "engine", depth: 7, budget: 2_000_000, sampled: true, isReferenceEngine: true });
  expect(engineSeat({ depth: 4, budget: 20_000, sampled: false })).toBe("Engine/4/20000");
});

test("the catalogue imports nothing at run time, so the viewer, the findings build and scripts read it without Effect", () => {
  const imports = readFileSync(new URL("../src/arena/config-catalogue.ts", import.meta.url), "utf8").match(/^import .*$/gm) ?? [];

  expect(imports.filter((line) => !line.startsWith("import type "))).toEqual([]);
});
