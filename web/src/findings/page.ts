import { configsOf, shadeCss } from "./configs.ts";
import type { FindingsData } from "./data.ts";
import {
  ABSTRACT,
  COST_CAPTION,
  DESCRIPTION,
  LIMITATIONS,
  METHODS,
  ogDescription,
  ogImageAlt,
  RESULTS_REST,
  RESULTS_SELF_SHOTS,
  RESULTS_TOP_GROUP,
  SECTIONS,
  selfShotCaption,
  SMALL_MODELS,
  THINKING_CAPTION,
  TITLE,
  varianceCaption,
} from "./prose.ts";
import { costFigure, thinkingFigure } from "./scatter.ts";
import { selfShotFigure } from "./selfshoot.ts";
import { count } from "./svg.ts";
import { varianceFigure } from "./variance.ts";

const REPO = "https://github.com/sakompella/buckshot";

const figure = (id: string, number: number, body: string, caption: string): string =>
  `<figure class="wide" id="${id}">${body}<figcaption><b>Figure ${number}.</b> ${caption}</figcaption></figure>`;

const section = (id: string, heading: string, body: string): string => `<h2 id="${id}">${heading}</h2>\n${body}`;

export interface PageMeta {
  readonly title: string;
  readonly description: string;
  readonly ogDescription: string;
  readonly ogImageAlt: string;
}

export const pageMeta = ({ findings }: FindingsData): PageMeta => {
  const { strongModelRate, strongSearchRate } = findings.headline;

  return { title: TITLE, description: DESCRIPTION, ogDescription: ogDescription(strongModelRate, strongSearchRate), ogImageAlt: ogImageAlt(strongModelRate, strongSearchRate) };
};

export const articleHtml = ({ findings, summary }: FindingsData): string => {
  const configs = configsOf(summary);

  return [
    `<style>${shadeCss()}</style>`,
    `<header class="masthead wide">
<h1>${TITLE}</h1>
<ul class="pills"><li><a href="${REPO}">Code</a></li><li><a href="/data/summary.json">Data</a></li></ul>
</header>`,
    ABSTRACT,
    section("methods", SECTIONS.methods, [METHODS, figure("fig-variance", 1, varianceFigure(findings), varianceCaption(findings.gStudy.configs, findings.gStudy.seeds))].join("\n")),
    section("results", SECTIONS.results, [
      RESULTS_TOP_GROUP,
      figure("fig-cost", 2, costFigure(configs), COST_CAPTION),
      figure("fig-thinking", 3, thinkingFigure(configs), THINKING_CAPTION),
      RESULTS_SELF_SHOTS,
      figure("fig-self-shots", 4, selfShotFigure(findings), selfShotCaption(count(findings.headline.strongN))),
      RESULTS_REST,
    ].join("\n")),
    section("small-models", SECTIONS.smallModels, SMALL_MODELS),
    section("limitations", SECTIONS.limitations, LIMITATIONS),
  ].join("\n");
};
