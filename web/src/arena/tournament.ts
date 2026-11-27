import { Redacted, Result, Schema } from "effect";

import { AgentId, EngineSeat, THINKING_LEVELS } from "./agent.ts";
import { BOTS, engineSeat } from "./config-catalogue.ts";
import type { Bot } from "./config-catalogue.ts";
import type { PriceTable } from "./cost.ts";
import { DELIVERIES } from "./runlog.ts";

// A tournament: a config, the schedule it expands to, and what the runner needs
// to start one match as a child process. Everything here is pure. Reading and
// writing the tournament directory is in tournament-dir.ts, and the statistics
// are in tournament-stats.ts.

const EntrantName = Schema.String.check(Schema.isPattern(/^[a-z0-9][a-z0-9.-]*$/));

const TournamentEndpoint = Schema.Struct({ api: Schema.Literals(["anthropic", "openai-responses"]), url: Schema.NonEmptyString, keyEnv: Schema.NonEmptyString, accounts: Schema.optional(Schema.NonEmptyArray(Schema.NonEmptyString)) });

const ModelEntrant = Schema.Struct({ endpoint: Schema.NonEmptyString, model: Schema.NonEmptyString, catalogModel: Schema.optional(Schema.NonEmptyString), effort: Schema.Literals(THINKING_LEVELS), instructionsAddendum: Schema.optional(Schema.NonEmptyString), effortLabel: Schema.optional(Schema.NonEmptyString) });

const BotEntrant = Schema.Struct({ bot: Schema.Literals(BOTS) });

/** The Rust search at one strength (engine.ts), a fixed yardstick for the models. */
const EngineEntrant = Schema.Struct({ engine: Schema.Struct({ depth: Schema.Int.check(Schema.isGreaterThanOrEqualTo(0)), budget: Schema.Int.check(Schema.isGreaterThanOrEqualTo(1)), reload: Schema.optional(Schema.Literal("sampled")) }) });

/** The seeds of a pairing's blocks, in block order, when they are not the config's seed plus the block, as from balancedSeeds in seeds.ts. */
const BlockSeeds = Schema.Array(Schema.Int);

const SeededPairing = Schema.Struct({ entrants: Schema.Array(EntrantName), seeds: BlockSeeds });

export const TournamentConfig = Schema.Struct({
  name: Schema.NonEmptyString,
  seed: Schema.Int,
  cohort: Schema.optional(Schema.NonEmptyString),
  delivery: Schema.Literals(DELIVERIES),
  endpoints: Schema.Record(Schema.String, TournamentEndpoint),
  entrants: Schema.Record(EntrantName, Schema.Union([ModelEntrant, BotEntrant, EngineEntrant])),
  pairings: Schema.Union([Schema.Array(Schema.Union([Schema.Array(EntrantName), SeededPairing])), Schema.Struct({ allOf: Schema.Array(EntrantName), size: Schema.Literals([2, 3, 4]), seeds: Schema.optional(BlockSeeds) })]),
  blocksPerPairing: Schema.Int.check(Schema.isGreaterThanOrEqualTo(1)),
});

export type TournamentConfig = typeof TournamentConfig.Type;

type Entrant = TournamentConfig["entrants"][string];

type ModelEntrant = typeof ModelEntrant.Type;

export class TournamentError extends Schema.TaggedError<TournamentError, { readonly brand: unique symbol }>()("TournamentError", { message: Schema.String }) {}

const fail = (message: string) => Result.fail(TournamentError.make({ message }));

/** An entrant name, as the pairings and the match directories use it. */
export type EntrantName = typeof EntrantName.Type;

const isModel = (entrant: Entrant): entrant is ModelEntrant => "model" in entrant;

/** The entrant of that name, if it is a model. */
export const modelEntrant = (config: TournamentConfig, name: string): ModelEntrant | undefined => {
  const entrant = config.entrants[name];

  return entrant !== undefined && isModel(entrant) ? entrant : undefined;
};

/** The entrants of a pairing, in pairing order. Its model entrants get agent letters A to D in that order. */
export type Pairing = ReadonlyArray<EntrantName>;

const combinations = <A>(items: ReadonlyArray<A>, size: number): ReadonlyArray<ReadonlyArray<A>> =>
  size === 0 ? [[]] : items.flatMap((item, index) => combinations(items.slice(index + 1), size - 1).map((rest) => [item, ...rest]));

const permutations = <A>(items: ReadonlyArray<A>): ReadonlyArray<ReadonlyArray<A>> =>
  items.length <= 1 ? [items] : items.flatMap((item, index) => permutations([...items.slice(0, index), ...items.slice(index + 1)]).map((rest) => [item, ...rest]));

/** Whether the arena plays someone in the pairing: a model or an engine. */
const hasModel = (config: TournamentConfig, pairing: Pairing): boolean => pairing.some((name) => modelEntrant(config, name) !== undefined || "engine" in (config.entrants[name] ?? {}));

const duplicateIn = (names: ReadonlyArray<string>): string | undefined => names.find((name, index) => names.indexOf(name) !== index);

const unknownIn = (config: TournamentConfig, names: ReadonlyArray<string>): string | undefined => names.find((name) => config.entrants[name] === undefined);

const explicitPairings = (config: TournamentConfig, listed: ReadonlyArray<Pairing>): Result.Result<ReadonlyArray<Pairing>, TournamentError> =>
  Result.gen(function* () {
    for (const [index, pairing] of listed.entries()) {
      const label = `pairing ${index + 1} (${pairing.join(", ")})`;
      const stranger = unknownIn(config, pairing);
      const twice = duplicateIn(pairing);

      if (stranger !== undefined) { return yield* fail(`${label} names the unknown entrant "${stranger}"`); }

      if (twice !== undefined) { return yield* fail(`${label} lists the entrant "${twice}" twice`); }

      if (pairing.length < 2 || pairing.length > 4) { return yield* fail(`${label} has ${pairing.length} entrants; a pairing has 2 to 4`); }

      if (!hasModel(config, pairing)) { return yield* fail(`${label} has only bots; a pairing needs at least one model or engine entrant`); }
    }

    return listed;
  });

/** Every combination of `size`, without the ones of bots only. */
const allOfPairings = (config: TournamentConfig, allOf: ReadonlyArray<EntrantName>, size: number): Result.Result<ReadonlyArray<Pairing>, TournamentError> => {
  const stranger = unknownIn(config, allOf);
  const twice = duplicateIn(allOf);

  if (stranger !== undefined) { return fail(`allOf names the unknown entrant "${stranger}"`); }

  if (twice !== undefined) { return fail(`allOf lists the entrant "${twice}" twice`); }

  if (allOf.length < size) { return fail(`allOf has ${allOf.length} entrants, fewer than its size ${size}`); }

  return Result.succeed(combinations(allOf, size).filter((pairing) => hasModel(config, pairing)));
};

/** Each pairing with the seeds of its blocks: the ones it lists, or else the config's seed plus the block. */
const seededPairingsOf = (config: TournamentConfig): Result.Result<ReadonlyArray<readonly [Pairing, ReadonlyArray<number>]>, TournamentError> => {
  const consecutive = Array.from({ length: config.blocksPerPairing }, (_, block) => config.seed + block);

  if ("allOf" in config.pairings) {
    const seeds = config.pairings.seeds ?? consecutive;

    return Result.map(allOfPairings(config, config.pairings.allOf, config.pairings.size), (pairings) => pairings.map((pairing) => [pairing, seeds] as const));
  }

  const listed = config.pairings.map((item) => ("entrants" in item ? ([item.entrants, item.seeds] as const) : ([item, consecutive] as const)));

  return Result.map(
    explicitPairings(
      config,
      listed.map(([pairing]) => pairing),
    ),
    () => listed,
  );
};

/** The config, once every entrant, endpoint and pairing in it is known to exist. */
export interface Tournament {
  readonly config: TournamentConfig;
  readonly pairings: ReadonlyArray<Pairing>;
  /** The seeds of each pairing's blocks, in pairing order. */
  readonly seeds: ReadonlyArray<ReadonlyArray<number>>;
}

/** A config whose every entrant, endpoint and pairing exists. */
export const resolveConfig = (config: TournamentConfig): Result.Result<Tournament, TournamentError> =>
  Result.gen(function* () {
    for (const [name, entrant] of Object.entries(config.entrants)) {
      if (isModel(entrant) && config.endpoints[entrant.endpoint] === undefined) { return yield* fail(`entrant "${name}" uses the unknown endpoint "${entrant.endpoint}"`); }
    }

    const seeded = yield* seededPairingsOf(config);
    const pairings = seeded.map(([pairing]) => pairing);
    const repeated = duplicateIn(pairings.map((pairing) => pairing.join(",")));

    if (repeated !== undefined) { return yield* fail(`the pairing (${repeated}) is listed twice`); }

    for (const [index, [pairing, seeds]] of seeded.entries()) {
      const label = `pairing ${index + 1} (${pairing.join(", ")})`;
      const twice = duplicateIn(seeds.map(String));

      if (seeds.length < config.blocksPerPairing) { return yield* fail(`${label} lists ${seeds.length} seeds for ${config.blocksPerPairing} blocks`); }

      if (twice !== undefined) { return yield* fail(`${label} lists the seed ${twice} twice`); }

      if (pairing.length > 2 && pairing.some((name) => "engine" in (config.entrants[name] ?? {}))) { return yield* fail(`${label} seats an engine at a table of ${pairing.length}; the engine's seats-2 build (engine.ts) plays two-seat tables only`); }
    }

    return { config, pairings, seeds: seeded.map(([, seeds]) => seeds) };
  });

/** Decodes a config from its JSON text. A mistyped key is an error, and so is a name that points at nothing. */
export const parseConfig = (text: string): Result.Result<Tournament, TournamentError> =>
  Result.flatMap(
    Result.mapError(Schema.decodeResult(Schema.fromJsonString(TournamentConfig))(text, { onExcessProperty: "error" }), (error) => TournamentError.make({ message: `the config is not valid: ${error.message}` })),
    resolveConfig,
  );

/** Every model entrant's `model` must have a price, since that is the id the calls are logged and priced under. */
export const checkPrices = ({ config }: Tournament, prices: PriceTable): Result.Result<void, TournamentError> => {
  const unpriced = Object.keys(config.entrants).find((name) => {
    const entrant = modelEntrant(config, name);

    return entrant !== undefined && prices.models[entrant.model] === undefined;
  });

  return unpriced === undefined ? Result.void : fail(`the model of entrant "${unpriced}" has no entry in prices.json; add a price for it first`);
};

/** The seats a match can have: an agent letter, a bot or an engine. */
const Seat = Schema.Union([AgentId, Schema.Literals(BOTS), EngineSeat]);

export const ScheduledMatch = Schema.Struct({
  name: Schema.String,
  pairing: Schema.Int,
  block: Schema.Int,
  seed: Schema.Int,
  /** In table order: the agent's letter, the bot's name, or the engine's seat. */
  seats: Schema.Array(Seat),
  /** The entrant at each seat, in the same order. */
  entrants: Schema.Array(EntrantName),
});

export type ScheduledMatch = typeof ScheduledMatch.Type;

type Seat = typeof Seat.Type;

/** A seed block is one seed and every permutation of the pairing's seats. */
const blockOf = ({ config }: Tournament, pairing: Pairing, pairingIndex: number, block: number, seed: number): ReadonlyArray<ScheduledMatch> => {
  const letters = AgentId.literals.values();

  const seated = pairing.flatMap((name): ReadonlyArray<readonly [Seat, EntrantName]> => {
    const entrant = config.entrants[name];

    if (entrant === undefined) { return []; }

    if (isModel(entrant)) {
      const letter = letters.next().value;

      return letter === undefined ? [] : [[letter, name]];
    }

    return "bot" in entrant ? [[entrant.bot, name]] : [[engineSeat({ depth: entrant.engine.depth, budget: entrant.engine.budget, sampled: entrant.engine.reload !== undefined }), name]];
  });

  return permutations(seated).map((table, index) => ({
    name: [...pairing, `b${block}`, `p${index}`].join("_"),
    pairing: pairingIndex,
    block,
    seed,
    seats: table.map(([seat]) => seat),
    entrants: table.map(([, name]) => name),
  }));
};

/** Block by block, so a tournament stopped half way has balanced pairings. */
export const scheduleOf = (tournament: Tournament): ReadonlyArray<ScheduledMatch> =>
  Array.from({ length: tournament.config.blocksPerPairing }, (_, block) =>
    tournament.pairings.flatMap((pairing, index) => {
      // resolveConfig checks that every pairing has a seed for every block.
      const seed = tournament.seeds[index]?.[block];

      return seed === undefined ? [] : blockOf(tournament, pairing, index, block, seed);
    }),
  ).flat();

export type Env = Readonly<Record<string, string | undefined>>;

/** Which bot the entrant of that name is, if it is one. */
export const botEntrant = (config: TournamentConfig, name: string): Bot | undefined => {
  const entrant = config.entrants[name];

  return entrant !== undefined && "bot" in entrant ? entrant.bot : undefined;
};

/** The endpoint a model entrant plays through. */
export const endpointOf = (config: TournamentConfig, name: string) => config.endpoints[modelEntrant(config, name)?.endpoint ?? ""];

/** Per-agent account ids fixed for one match, absent for endpoints without a pool. */
export type MatchAccounts = Readonly<Record<string, string>>;

/** Assign each configured agent an available account with the fewest seats playing on it, counting the seats this match has assigned so far. Ties go to the `preferred` accounts in their order, then to config order. */
export const assignAccounts = (
  config: TournamentConfig,
  match: ScheduledMatch,
  isCooling: (model: string, account: string) => boolean,
  running: (account: string) => number,
  preferred: ReadonlyArray<string> = [],
): MatchAccounts | undefined => {
  const rank = (account: string) => (preferred.includes(account) ? preferred.indexOf(account) : preferred.length);

  const assigned: Record<string, string> = {};
  const load = (account: string) => running(account) + Object.values(assigned).filter((id) => id === account).length;

  for (const [index, seat] of match.seats.entries()) {
    const name = match.entrants[index] ?? "";
    const entrant = modelEntrant(config, name);
    const accounts = endpointOf(config, name)?.accounts;

    if (entrant === undefined || accounts === undefined) { continue; }

    const account = accounts.filter((id) => !isCooling(entrant.model, id)).toSorted((a, b) => load(a) - load(b) || rank(a) - rank(b))[0];

    if (account === undefined) { return undefined; }

    assigned[seat] = account;
  }

  return assigned;
};

/** Each key variable the model entrants of the schedule use, read from the environment. A missing one is named, never shown. */
export const resolveKeys = (config: TournamentConfig, schedule: ReadonlyArray<ScheduledMatch>, env: Env): Result.Result<ReadonlyMap<string, Redacted.Redacted>, TournamentError> => {
  const variables = [...new Set(schedule.flatMap((match) => match.entrants.flatMap((name) => endpointOf(config, name)?.keyEnv ?? [])))];

  const missing = variables.filter((variable) => (env[variable] ?? "") === "");

  if (missing.length > 0) { return fail(`set ${missing.join(", ")} in the environment or in web/.env: ${missing.length > 1 ? "they hold" : "it holds"} the key of an endpoint this tournament uses`); }

  return Result.succeed(new Map(variables.map((variable) => [variable, Redacted.make(env[variable] ?? "")] as const)));
};

/** The command of a match, from the web/ directory. The settings are flags and the keys are in the environment, so no key shows in a process list. */
export const childCommand = (matchDir: string, config: TournamentConfig, match: ScheduledMatch): ReadonlyArray<string> => [
  "nice", "-n", "10", "bun", "--no-env-file", "scripts/arena.ts",
  "--dir", matchDir,
  "--seed", String(match.seed),
  "--seats", match.seats.join(","),
  "--rotation", "0",
  "--delivery", config.delivery,
];

/** The runner's environment, without any PLAYER_* variable, plus ARENA_PROJECT (the config's name) and the PLAYER_<letter>_* variables of this match's model entrants. */
export const childEnv = (base: Env, config: TournamentConfig, match: ScheduledMatch, keys: ReadonlyMap<string, Redacted.Redacted>, accounts: MatchAccounts = {}): Env => {
  const inherited = Object.entries(base).filter(([name]) => !name.startsWith("PLAYER_"));

  const seats = match.seats.flatMap((seat, index): Array<[string, string]> => {
    const entrant = modelEntrant(config, match.entrants[index] ?? "");
    const endpoint = endpointOf(config, match.entrants[index] ?? "");
    const key = keys.get(endpoint?.keyEnv ?? "");

    if (entrant === undefined || endpoint === undefined || key === undefined) { return []; }

    const prefix = `PLAYER_${seat}_`;
    const api = endpoint.api === "anthropic" ? "ANT" : "OAI";

    const variables: Array<[string, string]> = [
      [`${prefix}${api}_URL`, endpoint.url],
      [`${prefix}${api}_KEY`, Redacted.value(key)],
      [`${prefix}MODEL`, entrant.model],
    ];

    if (entrant.catalogModel !== undefined) { variables.push([`${prefix}CATALOG_MODEL`, entrant.catalogModel]); }

    variables.push([`${prefix}EFFORT`, entrant.effort]);

    if (entrant.instructionsAddendum !== undefined) { variables.push([`${prefix}INSTRUCTIONS_ADDENDUM`, entrant.instructionsAddendum]); }

    if (entrant.effortLabel !== undefined) { variables.push([`${prefix}EFFORT_LABEL`, entrant.effortLabel]); }

    const account = accounts[seat];

    if (account !== undefined) { variables.push([`${prefix}ACCOUNT_ID`, account]); }

    return variables;
  });

  return Object.fromEntries([...inherited, ["ARENA_PROJECT", config.name], ...seats]);
};

/** The scheduled matches whose names are not finished. */
export const unfinished = (schedule: ReadonlyArray<ScheduledMatch>, finished: ReadonlySet<string>): ReadonlyArray<ScheduledMatch> => schedule.filter((match) => !finished.has(match.name));
