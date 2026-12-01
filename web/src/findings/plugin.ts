import { readFileSync } from "node:fs";
import { join } from "node:path";

import type { Plugin } from "vite";

import { decodeFindingsData } from "./data.ts";
import { OG_HEIGHT, OG_WIDTH } from "./og.ts";
import { articleHtml, pageMeta } from "./page.ts";
import { esc } from "./svg.ts";

const read = (dataDir: string, name: string): string => readFileSync(join(dataDir, `${name}.json`), "utf8");

export const renderFindingsPage = (template: string, summaryJson: string, findingsJson: string): string => {
  const data = decodeFindingsData(summaryJson, findingsJson);
  const { title, description, ogDescription, ogImageAlt } = pageMeta(data);

  const slots: ReadonlyArray<readonly [string, string]> = [
    ["<!-- findings:article -->", articleHtml(data)],
    ["{{findings:title}}", esc(title)],
    ["{{findings:description}}", esc(description)],
    ["{{findings:og-description}}", esc(ogDescription)],
    ["{{findings:og-image-alt}}", esc(ogImageAlt)],
    ["{{findings:og-image-width}}", String(OG_WIDTH)],
    ["{{findings:og-image-height}}", String(OG_HEIGHT)],
  ];

  return slots.reduce((html, [slot, value]) => html.replaceAll(slot, () => value), template);
};

export const findingsPage = (page: string, dataDir: string): Plugin => ({
  name: "findings-page",
  transformIndexHtml: {
    order: "pre",
    handler: () => renderFindingsPage(readFileSync(page, "utf8"), read(dataDir, "summary"), read(dataDir, "findings")),
  },
});
