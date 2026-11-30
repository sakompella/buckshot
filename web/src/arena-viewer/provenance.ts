import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

import type { Database } from "bun:sqlite";
import { Schema } from "effect";

import { readOnly } from "./read-only.ts";

// The provenance of a derived database (knowledge, certain-mistakes, luck): the fingerprint of each input it was built from,
// the analysis database (main) and the regret file. tools/arena/analysis/database_set.py reads and writes the same table, from
// the same definitions. Derived databases built before the table existed carry none and are not checked.

const Definitions = Schema.Struct({ table: Schema.String, fingerprints: Schema.Struct({ main: Schema.String, regret: Schema.String }) });

const DEFINITIONS = Schema.decodeSync(Schema.fromJsonString(Definitions))(readFileSync(new URL("../analysis/provenance.json", import.meta.url), "utf8"));

export type Input = keyof typeof DEFINITIONS.fingerprints;

const decodeRows = Schema.decodeUnknownSync(Schema.Array(Schema.Struct({ input: Schema.String, fingerprint: Schema.String })));

const decodeLines = Schema.decodeUnknownSync(Schema.Array(Schema.Tuple([Schema.String])));

/** The SHA-256 of an input's fingerprint rows, one line each: a new or rescored row changes it. */
export const fingerprintOf = (db: Database, input: Input): string =>
  createHash("sha256")
    .update(decodeLines(db.query(DEFINITIONS.fingerprints[input]).values()).map(([line]) => line).join("\n"))
    .digest("hex");

/** Records in a derived database being built the fingerprint of each input it was built from. */
export const writeProvenance = (db: Database, inputs: Readonly<Partial<Record<Input, string>>>): void => {
  db.run(DEFINITIONS.table);

  for (const [input, fingerprint] of Object.entries(inputs)) { db.query("INSERT INTO provenance VALUES (?, ?)").run(input, fingerprint); }
};

const provenanceOf = (db: Database) =>
  db.query("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'provenance'").get() === null ? [] : decodeRows(db.query("SELECT input, fingerprint FROM provenance").all());

export interface DerivedPaths {
  readonly regret?: string | undefined;
  readonly knowledge?: string | undefined;
  readonly certain?: string | undefined;
  readonly luck?: string | undefined;
}

/**
 * Refuses derived databases that record another analysis database than `db` or another regret file than `paths.regret`, or
 * that disagree with each other on an input. An input's own fingerprint is worked out only when a derived database records it.
 */
export const assertProvenance = (db: Database, paths: DerivedPaths): void => {
  const claims = new Map<string, Map<string, string>>();

  for (const path of [paths.knowledge, paths.certain, paths.luck]) {
    if (path === undefined) { continue; }

    for (const { input, fingerprint } of readOnly(path, provenanceOf)) { claims.set(input, (claims.get(input) ?? new Map<string, string>()).set(path, fingerprint)); }
  }

  const ownOf = (input: string): readonly [string, string] | undefined => {
    const regret = paths.regret;

    if (input === "main") { return ["the analysis database", fingerprintOf(db, "main")]; }

    return input === "regret" && regret !== undefined ? [regret, readOnly(regret, (file) => fingerprintOf(file, "regret"))] : undefined;
  };

  for (const [input, byFile] of claims) {
    const own = ownOf(input);

    if (own !== undefined) { byFile.set(...own); }

    if (new Set(byFile.values()).size > 1) { throw new Error(`the derived databases disagree on their ${input} input; rebuild them from the current one. Fingerprint by file: ${JSON.stringify(Object.fromEntries(byFile))}`); }
  }
};
