import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";

import { configsOf, isTopTier, modelsInShadeOrder } from "../src/findings/configs.ts";
import { decodeFindingsData } from "../src/findings/data.ts";
import type { FindingsData } from "../src/findings/data.ts";
import { ogCard } from "../src/findings/og.ts";
import { renderFindingsPage } from "../src/findings/plugin.ts";
import { articleHtml } from "../src/findings/page.ts";
import { ABSTRACT, DESCRIPTION, LIMITATIONS, METHODS, RESULTS_REST, RESULTS_SELF_SHOTS, RESULTS_TOP_GROUP, SMALL_MODELS, TITLE } from "../src/findings/prose.ts";
import { costFigure, thinkingFigure } from "../src/findings/scatter.ts";
import { selfShotFigure } from "../src/findings/selfshoot.ts";
import { varianceFigure } from "../src/findings/variance.ts";
import { FINDINGS_JSON, SUMMARY_JSON } from "./fixtures.ts";

const decode = (findingsJson = JSON.stringify(FINDINGS_JSON)): FindingsData => decodeFindingsData(JSON.stringify(SUMMARY_JSON), findingsJson);

const DATA = decode();

const CONFIGS = configsOf(DATA.summary);

const MODELS = CONFIGS.filter(({ isFixed }) => !isFixed);

const unescape = (text: string): string => text.replaceAll("&quot;", '"').replaceAll("&#39;", "'").replaceAll("&lt;", "<").replaceAll("&gt;", ">").replaceAll("&amp;", "&");

/** The tip of every mark in some HTML, in order. */
const tipsOf = (html: string): ReadonlyArray<string> => [...html.matchAll(/data-tip="([^"]*)"/g)].map(([, tip = ""]) => unescape(tip));

const drawingsOf = (html: string): ReadonlyArray<string> => html.split(/(?=<svg class="fig-)/).filter((part) => part.startsWith("<svg "));

test("findings.json decodes, and a curve that leaves out headline shots or a variance split that does not sum to 1 does not", () => {
  expect(DATA.findings.curve).toHaveLength(FINDINGS_JSON.curve.length);
  expect(() => decode(JSON.stringify({ ...FINDINGS_JSON, headline: { ...FINDINGS_JSON.headline, cleanShotsN: 3891 } }))).toThrow(/below even odds/);
  expect(() => decode(JSON.stringify({ ...FINDINGS_JSON, gStudy: { ...FINDINGS_JSON.gStudy, rounds: { ...FINDINGS_JSON.gStudy.rounds, residual: 0.5 } } }))).toThrow(/sum to 1/);
  expect(() => decode(JSON.stringify({ ...FINDINGS_JSON, curve: FINDINGS_JSON.curve.map((point) => ({ ...point, group: "opus" })) }))).toThrow();
});

test("every mark's tooltip is also its accessible name", () => {
  const html = articleHtml(DATA);
  const marks = [...html.matchAll(/<g class="mark"[^>]*>/g)].map(([tag]) => tag);

  expect(marks.length).toBeGreaterThan(0);

  for (const tag of marks) { expect(/aria-label="([^"]*)"/.exec(tag)?.[1]).toBe(/data-tip="([^"]*)"/.exec(tag)?.[1]); }
});

test("every figure draws a wide and a narrow layout", () => {
  for (const figure of [selfShotFigure(DATA.findings), thinkingFigure(CONFIGS), costFigure(CONFIGS), varianceFigure(DATA.findings)]) {
    expect(drawingsOf(figure).map((drawing) => /class="(fig-\w+)"/.exec(drawing)?.[1])).toEqual(["fig-wide", "fig-narrow"]);
  }
});

const PPO_EH_BINS = 7;

test("the self-shot figure marks every curve point, the engine on the strong states, every PPO-EH bin and every effort, in each layout", () => {
  const strong = FINDINGS_JSON.curve.filter(({ group }) => group === "strong").length;

  for (const drawing of drawingsOf(selfShotFigure(DATA.findings))) { expect(tipsOf(drawing)).toHaveLength(FINDINGS_JSON.curve.length + strong + PPO_EH_BINS + FINDINGS_JSON.sonnetEffort.length); }
});

test("the self-shot figure draws PPO-EH as its own labelled line, from 1/4 to 3/4 live", () => {
  const [wide = "", narrow = ""] = drawingsOf(selfShotFigure(DATA.findings));

  for (const [drawing, label] of [[wide, "Self-play PPO-EH"], [narrow, "PPO-EH"]] as const) {
    const ppo = tipsOf(drawing).filter((tip) => tip.startsWith("Self-play transformer"));

    expect(drawing.match(/<path class="s-ppo" d="M[^"]+"/g)).toHaveLength(1);
    expect(drawing.match(/<circle class="d-ppo"/g)).toHaveLength(PPO_EH_BINS);
    expect(drawing).toContain(`l-ppo" text-anchor="end">${label}</text>`);
    expect(ppo.map((tip) => /P\(live\) (\d\/\d)/.exec(tip)?.[1])).toEqual(["1/4", "1/3", "2/5", "1/2", "3/5", "2/3", "3/4"]);
    expect(ppo[0]).toContain("13.9% of 417 shots");
    expect(drawing.match(/class="tick" text-anchor="middle">1\/3</g)).toHaveLength(1);
  }

  expect(wide).toContain("the self-play transformer on 12%");
});

test("every model the data holds has a shade, in the legend above each scatter", () => {
  expect(modelsInShadeOrder(CONFIGS).map(({ modelLabel }) => modelLabel)).toEqual(["Opus 5.5", "Sonnet 5.5", "Terra 6.1", "Sol 6.1"]);
  expect([...thinkingFigure(CONFIGS).matchAll(/<li data-family="([^"]+)"/g)].map(([, id]) => id)).toEqual(["claude-opus-5-5", "claude-sonnet-5-5", "gpt-6.1-terra", "gpt-6.1-sol"]);
});

test("the thinking scatter places the settings with a thinking count, with the search and the game's AI as reference lines", () => {
  const [wide = ""] = drawingsOf(thinkingFigure(CONFIGS));
  const counted = MODELS.filter(({ tokensPerMove }) => tokensPerMove !== null);

  expect(counted.length).toBeLessThan(MODELS.length);
  expect(tipsOf(wide)).toHaveLength(counted.length);
  expect(wide.match(/<polyline class="join"/g)).toBeNull();
  expect([...wide.matchAll(/class="ref-label halo" text-anchor="\w+">([^<]+)</g)].map(([, text]) => text)).toEqual(["Depth-7 search (0)", "Story AI"]);
  expect(wide.match(/class="whisker"/g)).toHaveLength(counted.filter(isTopTier).length);
});

test("the cost scatter places every priced setting, joins a model's efforts and brackets the top group's prices", () => {
  const [wide = ""] = drawingsOf(costFigure(CONFIGS));

  expect(tipsOf(wide)).toHaveLength(MODELS.length);
  expect([...wide.matchAll(/<polyline class="join" data-family="([^"]+)"/g)].map(([, id]) => id)).toEqual(["claude-sonnet-5-5"]);
  expect(wide).toContain("38x the price, same top group");
  expect(wide).toContain('class="frontier"');
});

test("the variance figure gives each bar's segments and the seeds each measure needs", () => {
  const [wide = ""] = drawingsOf(varianceFigure(DATA.findings));

  expect(tipsOf(wide)).toEqual([
    "Round wins \u00b7 the setting explains 6.6% of the variance",
    "Round wins \u00b7 the seed explains 0.4% of the variance",
    "Round wins \u00b7 setting by seed explains 0.8% of the variance",
    "Round wins \u00b7 the rest explains 92.2% of the variance",
    "Move scores \u00b7 the setting explains 43.9% of the variance",
    "Move scores \u00b7 the seed explains 0.7% of the variance",
    "Move scores \u00b7 setting by seed explains 2.0% of the variance",
    "Move scores \u00b7 the rest explains 53.4% of the variance",
  ]);
  expect(wide).toContain("65 for round wins, 6 for move scores");
});

test("the article runs title, abstract and four numbered sections, with each figure after the prose it belongs to", () => {
  const html = articleHtml(DATA);
  const at = (part: string) => html.indexOf(part);
  const order = [`<h1>${TITLE}</h1>`, ABSTRACT, METHODS, 'id="fig-variance"', RESULTS_TOP_GROUP, 'id="fig-cost"', 'id="fig-thinking"', RESULTS_SELF_SHOTS, 'id="fig-self-shots"', RESULTS_REST, SMALL_MODELS, LIMITATIONS];

  expect(order.map(at).every((index, position, all) => index >= 0 && index > (all[position - 1] ?? -1))).toBe(true);
  expect([...html.matchAll(/<h2 id="([^"]+)">([^<]+)</g)].map(([, id, text]) => `${id} ${text}`)).toEqual(["methods 1. Methods", "results 2. Results", "small-models 3. Small neural models", "limitations 4. Limitations"]);
  expect([...html.matchAll(/<b>Figure (\d)\.<\/b>/g)].map(([, number]) => number)).toEqual(["1", "2", "3", "4"]);
  expect(html).not.toMatch(/<h3|<details|class="pipeline|class="sub"|class="by"/);
});

test("the share card holds one title and the strong models' and the search's rates", () => {
  const card = ogCard(DATA.findings);

  expect([...card.matchAll(/<text[^>]*>([^<]+)<\/text>/g)].map(([, text]) => text)).toEqual(["Two blanks, one live", "50% live", "80%", "17%"]);
});

test("findings.html holds no counts or rates of its own: the build fills its meta tags and article from the data", () => {
  const template = readFileSync(new URL("../findings.html", import.meta.url), "utf8");
  const page = renderFindingsPage(template, JSON.stringify(SUMMARY_JSON), JSON.stringify(FINDINGS_JSON));
  const meta = (attribute: string) => new RegExp(`<meta ${attribute} content="([^"]*)"`).exec(page)?.[1];

  expect(template).not.toMatch(/\d+%|\d+ (settings|models)/);
  expect(page).not.toMatch(/\{\{findings:|<!-- findings:/);
  expect(page).toContain(`<title>${TITLE}</title>`);
  expect(meta('property="og:title"')).toBe(TITLE);
  expect(meta('name="description"')).toBe(DESCRIPTION);
  expect(meta('property="og:description"')).toContain("80% of shots without modifiers. The minimax engine does so on 17%.");
  expect(meta('property="og:image:alt"')).toContain("about 80% of the time");
  expect(meta('property="og:image:width"')).toBe("1200");
});
