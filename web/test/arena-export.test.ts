import { Database } from "bun:sqlite";
import { afterAll, beforeAll, expect, test } from "bun:test";
import { Effect } from "effect";
import { cpSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { importTournaments } from "../src/analysis/import.ts";
import { openArena } from "../src/arena-viewer/load.ts";
import { privacyViolations } from "../src/arena-viewer/privacy.ts";
import { fingerprintOf, writeProvenance } from "../src/arena-viewer/provenance.ts";
import type { Input } from "../src/arena-viewer/provenance.ts";
import { playFauxRun } from "./faux-run.ts";
import { readManifest } from "./json-file.ts";

const WEB = join(import.meta.dir, "..");

const SEED = 913_377;

const root = mkdtempSync(join(tmpdir(), "buckshot-export-"));

const database = join(root, "analysis.sqlite");


/** Text the database holds per call or match, planted so the export can be shown to leave it behind. */
const POISON = {
  error: "quota exceeded for someone@example.com",
  reasoning: "I will shoot myself because the shell is blank",
  response: "shoot opponent please",
  reason: "stopped by operator xyz",
};

/** One played match between two configs, imported as the arena database has it, provenance and all. */
beforeAll(async () => {
  const source = join(root, "tournament");
  const played = join(root, "played");

  mkdirSync(source);
  await playFauxRun(played, ["Agent", "Agent"], "on-turn", String(SEED));
  cpSync(played, join(source, "a_b_b0_p0"), { recursive: true });

  // The faux agents play as the configs the tournament below names.
  const manifest = join(source, "a_b_b0_p0", "manifest.json");

  const manifestJson = readManifest(manifest);
  const { agents } = manifestJson.provenance;

  writeFileSync(manifest, JSON.stringify({ ...manifestJson, provenance: { ...manifestJson.provenance, agents: { ...agents, A: { ...agents.A, effort: "medium" }, B: { ...agents.B, effort: "high" } } }, labels: ["faux-a-medium", "faux-b-high"] }));

  const config = {
    name: "test",
    seed: SEED,
    cohort: "test",
    delivery: "on-turn",
    endpoints: { fake: { api: "anthropic", url: "http://invalid", keyEnv: "UNUSED" } },
    entrants: { a: { endpoint: "fake", model: "faux-a", effort: "medium" }, b: { endpoint: "fake", model: "faux-b", effort: "high" } },
    pairings: [["a", "b"]],
    blocksPerPairing: 1,
  };

  const schedule = [{ name: "a_b_b0_p0", pairing: 0, block: 0, seed: SEED, seats: ["A", "B"], entrants: ["a", "b"] }];

  writeFileSync(join(source, "tournament.json"), JSON.stringify({ format: 1, created_at: "2026-01-01T00:00:00Z", git_commit: "test", config, schedule }));
  importTournaments({ database, sources: [source] });
});

afterAll(() => { rmSync(root, { recursive: true, force: true }); });

const exportTo = async (out: string, ...flags: ReadonlyArray<string>) => {
  const child = Bun.spawn(["nice", "-n", "10", "bun", "scripts/arena-export.ts", database, "--out", out, ...flags], { cwd: WEB, stdout: "pipe", stderr: "pipe" });

  return { code: await child.exited, stderr: await new Response(child.stderr).text() };
};

const readExport = (out: string): ReadonlyMap<string, string> => new Map(readdirSync(out).map((file) => [file.replace(/\.json$/, ""), readFileSync(join(out, file), "utf8")]));

test("the analysis database exports aggregate files that pass the privacy check and hold no seed or seed block", async () => {
  const db = new Database(database);

  const planted = [
    db.run(`update calls set error = '${POISON.error}', reasoning_text = '${POISON.reasoning}', response_text = '${POISON.response}'`),
    db.run(`update matches set status_reason = '${POISON.reason}'`),
  ];

  expect(planted.every(({ changes }) => changes > 0)).toBe(true);

  const blocks = db.query<{ readonly id: string }, []>("select distinct seed_block_id id from matches").all();

  db.close();

  const out = join(root, "exported");
  const { code, stderr } = await exportTo(out);

  expect([code, stderr]).toEqual([0, ""]);

  const files = readExport(out);
  const everything = [...files.values()].join("\n");

  expect(privacyViolations(files)).toEqual([]);
  expect(JSON.parse(files.get("summary") ?? "")).toMatchObject({ configs: [{ model: "faux-a", effort: "medium", scored: 1 }, { model: "faux-b", effort: "high", scored: 1 }] });
  expect(everything).not.toContain(String(SEED));

  for (const { id } of blocks) { expect(everything).not.toContain(id); }

  for (const poison of Object.values(POISON)) { expect(everything).not.toContain(poison); }
});

test("the privacy check names each kind of leak in the exported files", () => {
  const files = readExport(join(root, "exported"));
  const poisoned = (name: string, edit: (json: string) => string) => new Map([...files].map(([file, json]) => [file, file === name ? edit(json) : json]));

  const cases: ReadonlyArray<readonly [string, ReadonlyMap<string, string>, string]> = [
    ["a per-match key", poisoned("pairs", (json) => json.replace('{"first"', '{"matchId":"m1","first"')), "forbidden key"],
    ["an id", poisoned("summary", (json) => json.replace('"faux-a"', '"faux-a-0123456789abcdef"')), "12 or more hex digits"],
    ["an email", poisoned("consistency", () => '[{"model":"someone@example.com","effort":"medium","positions":1,"agree":1,"lo":1,"hi":1}]'), "looks like an email"],
    ["a stray string", poisoned("odds", () => '[{"config":"seat B of match 4","bins":[]}]'), "unexpected string"],
    ["a timestamp", poisoned("manifest", (json) => json.replace(/"generated":"[^"]*"/, '"generated":"2026-11-04T07:00:00Z"')), "manifest"],
    ["an extra file", new Map([...files, ["matches", "[]"]]), "not an export file"],
  ];

  expect(files.size).toBe(7);

  for (const [, leaky, expected] of cases) { expect(privacyViolations(leaky).join("\n")).toContain(expected); }
});

test("the export refuses to replace a directory it did not write, and replaces one it did", async () => {
  const out = join(root, "not-an-export");
  const sentinel = join(out, "keep.txt");

  mkdirSync(out);
  writeFileSync(sentinel, "not an export");

  const refused = await exportTo(out);

  expect(refused.code).toBe(1);
  expect(refused.stderr).toContain("holds no export manifest");
  expect(readFileSync(sentinel, "utf8")).toBe("not an export");

  const again = await exportTo(join(root, "exported"));

  expect([again.code, again.stderr]).toEqual([0, ""]);
});

/** A luck file with a zero correction for each of these seats of the exported match, recording `provenance` when given. */
const luckFile = (players: ReadonlyArray<string>, provenance?: Readonly<Partial<Record<Input, string>>>): string => {
  const path = join(mkdtempSync(join(root, "luck-")), "luck.sqlite");
  const source = new Database(database, { readonly: true });
  const [match] = source.query<{ readonly id: string }, []>("select id from matches").all();

  source.close();

  const db = new Database(path);

  db.run("create table luck (match_id text, player text, correction real)");

  for (const player of players) { db.query("insert into luck values (?, ?, 0)").run(match?.id ?? "", player); }

  if (provenance !== undefined) { writeProvenance(db, provenance); }

  db.close();

  return path;
};

test("the export needs a luck file that covers both seats of every scored match, and names the file it read", async () => {
  const out = join(root, "with-luck");
  const partial = await exportTo(out, "--luck", luckFile(["A"]));

  expect(partial.code).toBe(1);
  expect(partial.stderr).toContain("lacks 1 of the 2 scored seats");

  const covered = await exportTo(out, "--luck", luckFile(["A", "B"]));

  expect([covered.code, covered.stderr]).toEqual([0, ""]);
  expect(readFileSync(join(out, "manifest.json"), "utf8")).toMatch(/"sources":\{"luck":"sha256:[0-9a-f]{64}","certain":null\}/);
});

test("a luck file built from another analysis database is refused, and one from this database is read", () => {
  const source = new Database(database, { readonly: true });
  const main = fingerprintOf(source, "main");

  source.close();

  expect(Effect.runSync(openArena(database, { luck: luckFile(["A", "B"], { main }) })).luck.size).toBe(2);
  expect(() => Effect.runSync(openArena(database, { luck: luckFile(["A", "B"], { main: "another" }) }))).toThrow("disagree on their main input");
});

const latencyOf = (path: string) => Effect.runSync(openArena(path)).seats.map(({ lat }) => lat);

test("a failed call, such as a 429 usage-limit reply, adds nothing to a seat's latency", () => {
  const copy = join(root, "with-429.sqlite");

  cpSync(database, copy);

  const db = new Database(copy);
  const { n } = db.query<{ readonly n: number }, []>("select count(*) n from calls where status = 'returned'").get() ?? { n: 0 };

  expect(n).toBeGreaterThan(0);
  db.run("update calls set latency_ms = 100 where status = 'returned'");

  const before = latencyOf(copy);

  db.run(`insert into calls (id, match_id, decision_id, ordinal, player, position, model, provider, api, t, status, error, stop_reason, latency_ms, reasoning_text, reasoning_provenance, response_text, tool_calls_json, usage_json, source_record)
    select id || '-429', match_id, decision_id, ordinal + 1000, player, position, model, provider, api, t, 'failed', '429 usage limit', 'error', 1000000, '', '', '', '[]', '{}', source_record from calls`);
  expect(db.query("select count(*) n from calls where status = 'failed'").get()).toEqual({ n });
  db.close();

  expect(before.some((lat) => (lat ?? 0) > 0)).toBe(true);
  expect(latencyOf(copy)).toEqual(before);
});
