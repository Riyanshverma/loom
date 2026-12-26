/**
 * `PushSession` — one turn of a push source, run from the owner's own service.
 *
 * A push source is a document source assigned with reader `push` to the service account
 * the owner's service runs as (`knowledge.source.worker_assign` with `PUSH_PROFILE_DIGEST`,
 * selection `listed` and the one item `*`). The service sends its documents on the worker
 * turn protocol, and a session runs one turn of it: `knowledge.source.sync_now` asks for
 * the turn, a claim opens it, `stored` skips each document already stored at its revision,
 * `put_batch` sends the rest, and commits record the progress:
 *
 *     const result = await PushSession.run(agent, { namespace: "handbook", source: "pages", full: true },
 *       async (push) => {
 *         for (const page of pages) {
 *           await push.put({ id: page.id, title: page.title, text: page.text, revision: page.etag });
 *         }
 *         return push.finish();
 *       });
 *
 * A full session replaces the source's set: `finish()` retires every copy the session did
 * not name, unless the deployment's share guard holds the loss (`result.status === "held"`;
 * `knowledge.source.sync_now` with `accept_absent` lets the next full session retire it).
 * An incremental session (`full: false`, the default) adds and changes documents and
 * retires nothing. On a source assigned `mirrored`, a copy whose access list is older than
 * half the source's `permission_lag_bound_s` is sent again with the document's list.
 *
 * A turn lasts `turn_ends_in_s` seconds, the server's
 * `knowledge_source_sync_max_pass_seconds`, and a full session must fit one turn: load a
 * large set with incremental sessions, then run one full session that names the unchanged
 * documents with `keep()` instead of sending them. The session never waits inside a turn:
 * a dependency the server reports down throws `PushError` with its `retryAfterS`, and the
 * owner runs the session again after it. Mirrors the Python SDK's `loom.push_session`.
 */

import type { Agent } from "./agent.js";
import type { OpInput } from "./client.js";
import { sha256Hex } from "./digest.js";
import { classed, type ErrorCategory, isErrorCategory, LoomError, NEVER_RETRIED, NotAppliedError } from "./errors.js";
import type { OpName } from "./generated/ops.js";

/** The profile digest a push source is assigned with: SHA-256 of `loom push contract 1`. */
export const PUSH_PROFILE_DIGEST = "496002fa3640d826b415861a8df681f4efbd74b85c29cbcf9c63dcceae4e8ed6";
/** The reader a push source is assigned with. */
export const PUSH_READER = "push";
/** The word a claim answer's `server_features` lists when the server serves the contract. */
export const PUSH_CONTRACT = "push_contract";
/** Entries, and characters of payload, one `put_batch` carries at most. */
export const BATCH_ENTRIES = 500;
export const BATCH_PAYLOAD_CHARS = 8_000_000;
/** Ids one `stored` call asks about at most. */
export const STORED_PAGE = 500;
/** `absent` observations one commit carries: the server's default retirements per pass. */
export const OBSERVATIONS_PER_COMMIT = 40;
/** Seconds of the turn a call needs left; with less, the session throws `PushTurnExpired`. */
export const DEADLINE_MARGIN_S = 30;
/** Claims a session sends while the source is not due, the first one included. */
export const CLAIM_TRIES = 4;
/** Seconds a session waits in all, by default, for a turn the source is not due for. */
export const MAX_WAIT_S = 60;
/** Bytes of text above which an entry's payload is sent as base64 of gzip. */
export const GZIP_ABOVE_BYTES = 64 * 1024;
// The longest document id, in bytes, and the longest title the wire takes, in characters.
const ID_BYTES = 2048;
const TITLE_CHARS = 4096;
const TAGS = 32;
const TAG_CHARS = 64;
// Codes of a put_batch entry that refused that entry alone: the entries after it are sent
// again whole.
const ONE_ENTRY = new Set(["SECRET_REFUSED", "VALIDATION_FAILED", "SOURCE_ADDRESS_TAKEN", "CHECKS_REQUIRED"]);
// Entry statuses the commit's counts name; any other refusal counts `failed`.
const COUNTED = new Set(["too_large", "over_cap", "over_budget", "access_missing"]);
const NO_WEB_CRYPTO = "a push session needs Web Crypto (globalThis.crypto.subtle)";

/** Who may read a document, as the owner's system lists it when `checked_at` says. */
export interface AccessList {
  emails?: string[];
  groups?: string[];
  domains?: string[];
  anyone?: boolean;
  checked_at: string;
}

/**
 * One document of the owner's set. `revision` changes whenever the text, the access list
 * or any other field changes: a document stored at its revision is not sent again.
 * `access` is required on a source assigned `mirrored`; `labels` or `derivedFromRun` on a
 * source assigned `derived`.
 */
export interface PushDocument {
  id: string;
  title: string;
  text: string;
  revision: string;
  link?: string;
  mimeType?: "text/plain" | "text/markdown";
  modifiedAt?: string;
  createdAt?: string;
  author?: string;
  tags?: string[];
  access?: AccessList;
  labels?: string[];
  derivedFromRun?: string;
}

/**
 * What a session did. `status`: `ok`; `held` when the share guard held the retirement of
 * the copies a full session did not name (`absentHeld` of them); `partial` for a session
 * finished with `complete: false`. `refused` counts the refused entries by status or
 * reason, such as `access_missing`, `too_large`, `derivation_required` or
 * `validation_failed`, which also counts a document `put()` refused itself.
 */
export interface PushResult {
  status: "ok" | "held" | "partial";
  written: number;
  unchanged: number;
  retired: number;
  absentHeld: number;
  refused: Record<string, number>;
}

export interface PushSessionOptions {
  /** The namespace of the push source. */
  namespace: string;
  /** The push source's name. */
  source: string;
  /** Replace the source's set: `finish()` retires every copy the session did not name. */
  full?: boolean;
  /** Default the Agent's. */
  org?: string;
  /**
   * Seconds the session waits in all for a turn the source is not due for; default
   * `MAX_WAIT_S`. A claim answer that asks for more throws `PushNotDue` at once, as one
   * whose source waits for a person does.
   */
  maxWaitS?: number;
  /** The wait between claims while the source is not due; default a timer. */
  sleep?: (ms: number) => Promise<void>;
}

export interface PushErrorOptions {
  code?: string;
  retryAfterS?: number;
  documents?: number;
  requestId?: string;
  cause?: unknown;
}

// The SDK's own class, `[category, retryable]`, of a push error with no wait, by its code.
// A wait above 0 is a dependency to wait out, and a code not listed has the category of a
// code the SDK never resends, else `internal`, and is not retryable (`pushClass`). The
// class the server gave a failed entry wins over all of it, but for a lost claim
// (`PushSession.failed`).
type ErrorClass = readonly [ErrorCategory, boolean];
const OWN_CLASS: ReadonlyMap<string, ErrorClass> = new Map<string, ErrorClass>([
  ["EMPTY_LISTING", ["input", false]], // the caller named no document
  ["PUSH_TURN_EXPIRED", ["input", false]], // the session has to be split
  ["PUSH_NOT_DUE", ["configuration", false]], // the source waits for a person
  // Their messages say to run the session again, which finds the answered documents stored.
  ["CLAIM_LOST", ["dependency", true]],
  ["PUSH_FAILED", ["dependency", true]],
]);

/** The SDK's own class of a push error: by the wait, then the code (`OWN_CLASS`). */
function pushClass(code: string, retryAfterS: number): ErrorClass {
  if (retryAfterS > 0) return ["dependency", true];
  return OWN_CLASS.get(code) ?? [NEVER_RETRIED.get(code) ?? "internal", false];
}

/**
 * A push turn that cannot go on. `code` names why (the server's code, such as `CLAIM_LOST`
 * or `PROVIDER_UNAVAILABLE`); `retryAfterS` is the wait before running the session again,
 * 0 for none; `documents` counts the documents the server answered before it, which a
 * session run again finds stored. Its class, `category` and `retryable`, is the one the
 * server gave the entry that failed. `CLAIM_LOST` keeps the SDK's class however it arrives,
 * and a server that sends no class leaves it to the SDK: an error with a wait above 0 is a
 * `dependency` one and retryable. With no wait, `EMPTY_LISTING` and `PUSH_TURN_EXPIRED` are
 * `input`, `PUSH_NOT_DUE` is `configuration`, `CLAIM_LOST` and `PUSH_FAILED` are
 * `dependency` and retryable, and any other code is not retryable and has the category of a
 * code the SDK never resends, such as `configuration` for `MODEL_ENDPOINT_INSECURE`, else
 * `internal`.
 */
export class PushError extends LoomError {
  readonly retryAfterS: number;
  readonly documents: number;

  constructor(message: string, opts: PushErrorOptions = {}, fallbackCode = "PUSH_FAILED") {
    super(message, { code: opts.code || fallbackCode, requestId: opts.requestId, cause: opts.cause });
    this.retryAfterS = opts.retryAfterS ?? 0;
    this.documents = opts.documents ?? 0;
    classed(this, ...pushClass(this.code, this.retryAfterS));
  }
}

/**
 * The source took no turn: another turn of it runs, it waits for a person, or it is not a
 * push source assigned to the caller.
 */
export class PushNotDue extends PushError {
  constructor(message: string, opts: PushErrorOptions = {}) {
    super(message, opts, "PUSH_NOT_DUE");
  }
}

/** Less than `DEADLINE_MARGIN_S` of the turn is left. */
export class PushTurnExpired extends PushError {
  constructor(message: string, opts: PushErrorOptions = {}) {
    super(message, opts, "PUSH_TURN_EXPIRED");
  }
}

type Json = Record<string, unknown>;
type Entry = Json & { document_id: string; revision: string; payload: string };
type Listing = "complete" | "partial";
interface CommitOptions {
  done?: boolean;
  listing?: Listing;
  error?: string;
  observations?: readonly string[];
  absenceChecked?: boolean;
  guarded?: boolean;
}

const timer = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/**
 * One turn of one push source. `full: true` replaces the source's set: `finish()` retires
 * every copy the session did not name, under the deployment's share guard, and refuses a
 * session that named none. Open it with `PushSession.run`, which ends the turn whatever the
 * callback does, or with `PushSession.open` and `close`.
 */
export class PushSession {
  readonly namespace: string;
  readonly source: string;
  readonly full: boolean;
  readonly org: string;
  readonly maxWaitS: number;
  private readonly sleep: (ms: number) => Promise<void>;
  // The source the claim names: another one only from an older server.
  private turn: [string, string];
  // Whether the claimed turn is full: one a waiting full request made full is, for an
  // incremental session too.
  private turnFull = false;
  // Seconds after which a stored copy's access list is sent again: half the bound the
  // server trusts a list for, on a mirrored source; 0 elsewhere.
  private refreshAfterS = 0;
  private claim = "";
  private keyPrefix = "";
  private turnEndsInS = 0;
  private endsAt = 0;
  private seq = 0;
  private batches = 0;
  private buffer: Entry[] = [];
  private bufferChars = 0;
  private readonly named = new Set<string>();
  // Ids keep() named whose stored access list is due: each may still be put once.
  private readonly staleKept = new Set<string>();
  private readonly counts: Record<string, number> = {};
  private readonly refused: Record<string, number> = {};
  private written = 0;
  private unchanged = 0;
  private retired = 0;
  private absentHeld = 0;
  private result: PushResult | null = null;

  private constructor(
    readonly agent: Agent,
    opts: PushSessionOptions,
  ) {
    this.namespace = opts.namespace;
    this.source = opts.source;
    this.full = opts.full ?? false;
    this.org = opts.org ?? agent.org;
    this.maxWaitS = opts.maxWaitS ?? MAX_WAIT_S;
    this.sleep = opts.sleep ?? timer;
    this.turn = [opts.namespace, opts.source];
  }

  /** Ask for the turn and claim it. Close the session with `close()`. */
  static async open(agent: Agent, opts: PushSessionOptions): Promise<PushSession> {
    const session = new PushSession(agent, opts);
    await session.start();
    return session;
  }

  /**
   * Open a session, run `body` with it and close it: a `body` that throws ends the turn
   * with an error, and one that returns without `finish()` ends it partial, or with an
   * error when sending what is left throws.
   */
  static async run<T>(agent: Agent, opts: PushSessionOptions, body: (push: PushSession) => Promise<T>): Promise<T> {
    const session = await PushSession.open(agent, opts);
    let out: T;
    try {
      out = await body(session);
    } catch (e) {
      await session.close(e);
      throw e;
    }
    await session.close();
    return out;
  }

  /**
   * End the turn when `finish()` did not: with `error`, the turn ends failed (a turn that
   * already ended is left as it is); without one, as `finish({ complete: false })`, and
   * failed when that throws.
   */
  async close(error?: unknown): Promise<void> {
    if (this.result !== null || !this.claim) return;
    if (error !== undefined) {
      await this.endWithError();
      return;
    }
    try {
      await this.finish({ complete: false });
    } catch (e) {
      await this.endWithError();
      throw e;
    }
  }

  private async start(): Promise<void> {
    // Checked before the claim: a turn claimed and never committed holds the source until
    // its lease runs out.
    if (!globalThis.crypto?.subtle) throw invalid(NO_WEB_CRYPTO);
    await this.call("knowledge.source.sync_now", {
      namespace: this.namespace,
      name: this.source,
      full: this.full,
    });
    let waited = 0;
    for (let attempt = 0; attempt < CLAIM_TRIES; attempt++) {
      const answer = await this.call("knowledge.source.worker.claim", {
        readers: [PUSH_READER],
        profile_digests: [PUSH_PROFILE_DIGEST],
        namespace: this.namespace,
        name: this.source,
      });
      const claimed = answer.status === "claimed";
      if (claimed) await this.openTurn(answer);
      const features = Array.isArray(answer.server_features) ? answer.server_features : [];
      if (!features.includes(PUSH_CONTRACT)) {
        // An older server: it may have handed out another source's turn.
        if (claimed) await this.closeTurn("partial");
        throw new NotAppliedError(
          "the server does not serve the push contract; run the session once every Loom server is upgraded",
          [PUSH_CONTRACT],
          false,
        );
      }
      if (claimed) break;
      // The claim names the source, so the attention it answers is that source's, and each
      // status in it waits for a person.
      const waiting = Array.isArray(answer.attention) ? (answer.attention as Json[])[0] : undefined;
      if (waiting !== undefined) {
        const reason = waiting.reason ? ` (${String(waiting.reason)})` : "";
        throw new PushNotDue(
          `source "${this.source}" waits for a person: ${String(waiting.status)}${reason}; knowledge.source.inspect names what to do`,
        );
      }
      const wait = Number(answer.retry_after_s ?? 0);
      if (attempt === CLAIM_TRIES - 1 || waited + wait > this.maxWaitS) {
        throw new PushNotDue(
          `source "${this.source}" took no turn: another turn of it runs, or it is not a push source assigned to this caller; run the session again after ${wait} s`,
          { retryAfterS: wait },
        );
      }
      waited += wait;
      await this.sleep(wait * 1000);
    }
    if (this.full && !this.turnFull) {
      // The turn started with a plain request the full one could not replace, as one a
      // running turn held when the session asked: its empty listing answers that request,
      // and the full request waits for the next turn.
      await this.closeTurn("complete");
      throw new PushError(
        "the claimed turn is not full: a plain request of the source was waiting; run the session again",
      );
    }
  }

  private async openTurn(answer: Json): Promise<void> {
    this.claim = String(answer.claim);
    this.keyPrefix = (await sha256(new TextEncoder().encode(this.claim))).slice(0, 32);
    this.turnEndsInS = Number(answer.turn_ends_in_s ?? 0);
    this.endsAt = Date.now() + this.turnEndsInS * 1000;
    const turn = (answer.source ?? {}) as Json;
    this.turn = [String(turn.namespace ?? ""), String(turn.name ?? "")];
    this.turnFull = Boolean(turn.full);
    if (turn.access === "mirrored") this.refreshAfterS = Math.floor(Number(turn.permission_lag_bound_s ?? 0) / 2);
  }

  private async closeTurn(listing: Listing): Promise<void> {
    await this.commit({ done: true, listing });
    this.result = partial();
  }

  /** End the turn failed; one that already ended answers CLAIM_LOST. */
  private async endWithError(): Promise<void> {
    this.result = partial();
    try {
      await this.commit({ done: true, error: "internal" });
    } catch (e) {
      if (!(e instanceof LoomError)) throw e;
    }
  }

  // ---- documents ---------------------------------------------------------------

  /**
   * Send `doc` with this session; the session sends documents in batches. Throws for a
   * document without an id, title, text or revision, with an unknown media type or with
   * tags past their bounds. One with a valid id is named first and counted
   * `refused.validation_failed`, so a full session keeps its copy, as it keeps that of a
   * document the server refuses. A field the server refuses that put() does not check,
   * such as an author past its length, counts the same once the server answers, and the
   * session goes on.
   */
  async put(doc: PushDocument): Promise<void> {
    this.requireOpen();
    const id = documentId(doc);
    if (this.staleKept.has(id)) {
      this.staleKept.delete(id); // keep() named it
    } else if (this.named.has(id)) {
      throw invalid(`document "${id}" is put once a session`);
    } else {
      this.named.add(id);
      this.count("listed");
    }
    try {
      checkDocument(doc);
    } catch (e) {
      this.refuse("validation_failed");
      throw e;
    }
    const entry = await toEntry(doc);
    const chars = entry.payload.length;
    if (chars > BATCH_PAYLOAD_CHARS) {
      // The server would refuse the whole call: the document alone is refused.
      this.refuse("too_large");
      return;
    }
    if (this.buffer.length && this.bufferChars + chars > BATCH_PAYLOAD_CHARS) await this.flush();
    this.buffer.push(entry);
    this.bufferChars += chars;
    if (this.buffer.length >= BATCH_ENTRIES) await this.flush();
  }

  /**
   * Name documents of a full session that are stored and unchanged, without sending them:
   * `finish()` retires none of them. On a mirrored source, a copy whose access list is older
   * than half the source's `permission_lag_bound_s` needs a fresh one: keep() answers those
   * ids, which stay named, and `put()` sends each with its list. One left unsent keeps its
   * copy, which search stops serving once the list is past the bound.
   */
  async keep(ids: Iterable<string>): Promise<string[]> {
    this.requireOpen();
    if (!this.full) {
      throw invalid("keep() names documents of a full session; this one is incremental");
    }
    const added = [...new Set(ids)].filter((id) => !this.named.has(id));
    if (!added.length) return [];
    const held = this.refreshAfterS ? await this.held(added) : new Map<string, Json>();
    const due = added.filter((id) => {
      const copy = held.get(id);
      return copy !== undefined && this.listDue(copy);
    });
    for (const id of added) this.named.add(id);
    for (const id of due) this.staleKept.add(id);
    this.count("listed", added.length);
    this.count("unchanged", added.length - due.length);
    this.unchanged += added.length - due.length;
    return due;
  }

  /**
   * Send what is buffered and end the turn. A full session finished complete retires each
   * copy it did not name, `OBSERVATIONS_PER_COMMIT` a commit, and stops once the share guard
   * holds them; one that named no document retires nothing, ends its turn partial and throws
   * `PushError` (`EMPTY_LISTING`), as an empty set is more likely a failed export than a
   * source to empty. An incremental session retires nothing, and ends a turn that a waiting
   * full request made full partial, since it named only what it sent. With
   * `complete: false` the turn ends partial and retires nothing.
   */
  async finish(opts: { complete?: boolean } = {}): Promise<PushResult> {
    const complete = opts.complete ?? true;
    this.requireOpen();
    await this.flush();
    let checked = false;
    if (complete && this.full) {
      if (!this.named.size) {
        await this.closeTurn("partial");
        throw new PushError(
          "a full session that names no document retires nothing; put() or keep() the source's documents, " +
            "or remove the source to retire every copy",
          { code: "EMPTY_LISTING" },
        );
      }
      const stored = await this.storedIds();
      const absent = [...stored].filter((id) => !this.named.has(id)).sort();
      this.counts.absent = absent.length;
      for (let start = 0; start < absent.length; start += OBSERVATIONS_PER_COMMIT) {
        if (this.absentHeld) break; // nothing more retires until a person accepts the loss
        const observations = absent.slice(start, start + OBSERVATIONS_PER_COMMIT);
        await this.commit({ listing: "complete", observations, guarded: true });
      }
      checked = true;
    }
    const whole = complete && (this.full || !this.turnFull);
    await this.commit({ done: true, listing: whole ? "complete" : "partial", absenceChecked: checked });
    this.result = {
      status: complete ? (this.absentHeld ? "held" : "ok") : "partial",
      written: this.written,
      unchanged: this.unchanged,
      retired: this.retired,
      absentHeld: this.absentHeld,
      refused: { ...this.refused },
    };
    return this.result;
  }

  private requireOpen(): void {
    if (!this.claim || this.result !== null) {
      throw invalid("the push session is not open: use PushSession.run or open");
    }
  }

  // ---- the wire ----------------------------------------------------------------

  private turnBody(fields: Json): Json {
    const [namespace, name] = this.turn;
    return { namespace, name, claim: this.claim, ...fields };
  }

  private async call(op: OpName, body: Json, key?: string): Promise<Json> {
    const input = { ...this.agent.identity(), org: this.org, ...body } as OpInput<OpName>;
    return (await this.agent.client.call(op, input, key ? { idempotencyKey: key } : undefined)) as Json;
  }

  /** `op` on the turn. A guarded call, one that starts new work, throws `PushTurnExpired`
   *  instead when less than `DEADLINE_MARGIN_S` of the turn is left. */
  private async turnCall(op: OpName, body: Json, opts: { key?: string; guarded?: boolean } = {}): Promise<Json> {
    if ((opts.guarded ?? true) && this.endsAt - Date.now() < DEADLINE_MARGIN_S * 1000) {
      throw new PushTurnExpired(
        `the push turn ends in under ${DEADLINE_MARGIN_S} s after ${this.counts.listed ?? 0} documents; ` +
          `a turn lasts ${this.turnEndsInS} s (the server's knowledge_source_sync_max_pass_seconds). ` +
          "Load a large set with incremental sessions (full: false), then run one full session that names " +
          "the unchanged documents with keep() instead of sending them",
        { documents: this.answered() },
      );
    }
    try {
      return await this.call(op, this.turnBody(body), opts.key);
    } catch (e) {
      if (!(e instanceof LoomError) || e.code !== "CLAIM_LOST") throw e;
      throw new PushError(`the push turn ended before ${op} (request ${e.requestId}); run the session again`, {
        code: "CLAIM_LOST",
        documents: this.answered(),
        requestId: e.requestId,
        cause: e,
      });
    }
  }

  private answered(): number {
    return this.written + this.unchanged + Object.values(this.refused).reduce((a, b) => a + b, 0);
  }

  private count(key: string, n = 1): void {
    this.counts[key] = (this.counts[key] ?? 0) + n;
  }

  private refuse(why: string): void {
    this.refused[why] = (this.refused[why] ?? 0) + 1;
    this.count(COUNTED.has(why) ? why : "failed");
  }

  /** A commit records what was sent, so it is not guarded unless it carries observations
   *  that retire copies. */
  private async commit(opts: CommitOptions): Promise<Json> {
    this.seq += 1;
    const body: Json = {
      seq: this.seq,
      counts: { ...this.counts },
      done: opts.done ?? false,
      listing: opts.listing ?? "partial",
      error: opts.error ?? "",
      observations: (opts.observations ?? []).map((id) => ({ document_id: id, kind: "absent" })),
    };
    if (opts.absenceChecked) body.absence_checked = true;
    const answer = await this.turnCall("knowledge.source.worker.commit", body, { guarded: opts.guarded ?? false });
    this.retired += Number(answer.retired ?? 0);
    this.absentHeld = Math.max(this.absentHeld, Number(answer.absent_held ?? 0));
    return answer;
  }

  /** Every page `stored` answers for `fields`, paged by `after`. */
  private async stored(fields: Json = {}): Promise<Json[]> {
    const items: Json[] = [];
    let after = "";
    for (;;) {
      const page = await this.turnCall("knowledge.source.worker.stored", { after, ...fields });
      items.push(...((page.items as Json[] | undefined) ?? []));
      const following = String(page.next ?? "");
      if (!following) return items;
      // The same page again would never end.
      if (following === after) throw new PushError("the stored answer is unreadable", { code: "UNREADABLE" });
      after = following;
    }
  }

  private async storedIds(): Promise<Set<string>> {
    return new Set((await this.stored()).map((item) => String(item.document_id)));
  }

  /** The stored copies of `ids` by document id, `STORED_PAGE` ids a call. */
  private async held(ids: string[]): Promise<Map<string, Json>> {
    const held = new Map<string, Json>();
    for (let start = 0; start < ids.length; start += STORED_PAGE) {
      const page = await this.stored({ document_ids: ids.slice(start, start + STORED_PAGE) });
      for (const item of page) held.set(String(item.document_id), item);
    }
    return held;
  }

  /** Whether the access list of the stored `copy` is sent again: on a mirrored source, once
   *  it is older than half the bound the server trusts it for, or has no time it was read. */
  private listDue(copy: Json): boolean {
    if (!this.refreshAfterS) return false;
    const at = Date.parse(String(copy.access_checked_at ?? ""));
    return Number.isNaN(at) || Date.now() - at >= this.refreshAfterS * 1000;
  }

  /** `entries` less those whose copy is searchable at the entry's revision, with an access
   *  list that is not due, which count unchanged. */
  private async unstored(entries: Entry[]): Promise<Entry[]> {
    const held = await this.held(entries.map((e) => e.document_id));
    const fresh: Entry[] = [];
    for (const entry of entries) {
      const item = held.get(entry.document_id);
      if (item?.searchable && item.revision === entry.revision && !this.listDue(item)) this.answer("unchanged");
      else fresh.push(entry);
    }
    return fresh;
  }

  private answer(status: string): void {
    if (status === "stored") {
      this.written += 1;
      this.count("uploaded");
    } else if (status === "unchanged") {
      this.unchanged += 1;
      this.count("unchanged");
    } else {
      this.refuse(status);
    }
  }

  /** Send the buffered entries and commit. A call refused whole, for its size or a field of
   *  one entry, goes again in halves until the entry at fault goes alone and is counted.
   *  Each put_batch call answers at least one entry, sends smaller parts again, or throws,
   *  so the flush ends. */
  private async flush(): Promise<void> {
    const entries = this.buffer;
    this.buffer = [];
    this.bufferChars = 0;
    if (!entries.length) return;
    const fresh = await this.unstored(entries);
    const queue: Entry[][] = fresh.length ? [fresh] : [];
    while (queue.length) {
      const chunk = queue.shift() as Entry[];
      this.batches += 1;
      let answer: Json;
      try {
        answer = await this.turnCall(
          "knowledge.source.worker.put_batch",
          { entries: chunk },
          { key: `${this.keyPrefix}:${this.batches}` },
        );
      } catch (e) {
        const why = batchRefusal(e);
        if (!why) throw e;
        if (chunk.length > 1) halve(chunk, queue);
        else this.refuse(why);
        continue;
      }
      const results = (answer.results as Json[] | undefined) ?? [];
      if (results.length !== chunk.length) throw unreadable();
      for (const [i, result] of results.entries()) {
        const status = String(result.status ?? "");
        if (status === "failed") {
          this.failed(result, chunk, i, queue);
          break;
        }
        if (status === "not_attempted") {
          if (i === 0) throw unreadable();
          queue.unshift(chunk.slice(i));
          break;
        }
        this.answer(status);
      }
    }
    await this.commit({});
  }

  /** Entry `i` of `chunk` stopped the batch: what is left goes back on `queue`. */
  private failed(result: Json, chunk: Entry[], i: number, queue: Entry[][]): void {
    const code = String(result.error_code ?? "");
    const left = chunk.slice(i);
    if (code === "BATCH_SPLIT") {
      if (chunk.length < 2) throw unreadable(); // a one-entry write never answers it
      // The entries before it are answered; it and the rest go again in halves, or alone
      // when it is the last.
      halve(left, queue);
    } else if (ONE_ENTRY.has(code)) {
      // A validation refusal says which rule in `reason`, such as derivation_required.
      const reason = code === "VALIDATION_FAILED" ? String(result.reason ?? "") : "";
      this.refuse(reason || code.toLowerCase());
      if (left.length > 1) queue.unshift(left.slice(1));
    } else {
      const wait = Number(result.retry_after_s ?? 0);
      const err = new PushError(
        `the server could not store document "${left[0]?.document_id}": ${code}; ` +
          `${this.answered()} documents were answered, run the session again` +
          (wait > 0 ? ` after ${wait} s` : ""),
        { code: code || "INTERNAL_ERROR", retryAfterS: wait, documents: this.answered() },
      );
      // The class the server gave the entry wins over the SDK's own. A lost claim keeps the
      // SDK's: the server classes the call, which cannot pass again, and the session run
      // again takes a new turn, as after a call refused for it.
      const category = result.category;
      if (isErrorCategory(category) && code !== "CLAIM_LOST") classed(err, category, result.retryable === true);
      throw err;
    }
  }
}

function partial(): PushResult {
  return { status: "partial", written: 0, unchanged: 0, retired: 0, absentHeld: 0, refused: {} };
}

/** Put `entries` first on `queue` in two halves, sent in turn; one entry goes alone. */
function halve(entries: Entry[], queue: Entry[][]): void {
  const half = Math.max(Math.floor(entries.length / 2), 1);
  queue.unshift(...[entries.slice(0, half), entries.slice(half)].filter((part) => part.length));
}

/**
 * What the entry at fault counts once it goes alone, when `e` refused a put_batch call
 * whole: the request is over a size cap, or the op's input refuses a field of an entry,
 * such as an author past its length. "" for an error no entry causes.
 */
function batchRefusal(e: unknown): string {
  if (!(e instanceof LoomError)) return "";
  if (e.status === 413) return "too_large";
  return e.code === "VALIDATION_FAILED" ? "validation_failed" : "";
}

function unreadable(): PushError {
  return new PushError("the put_batch answer is unreadable", { code: "UNREADABLE" });
}

/** A refusal made before anything is sent. */
function invalid(message: string): LoomError {
  return classed(new LoomError(message), "input", false);
}

/** The id of `doc`. Throws for none, or one over 2,048 bytes. */
function documentId(doc: PushDocument): string {
  if (typeof doc.id !== "string" || !doc.id) throw invalid("a push document names its id as text");
  if (new TextEncoder().encode(doc.id).length > ID_BYTES) throw invalid(`a document id is at most ${ID_BYTES} bytes`);
  return doc.id;
}

/**
 * Throws for a document with a valid id but no title, text or revision, with an unknown
 * media type or more than 32 tags of 64 characters.
 */
function checkDocument(doc: PushDocument): void {
  const missing = (["title", "text", "revision"] as const).filter((f) => typeof doc[f] !== "string");
  if (missing.length) {
    throw invalid(`a push document names title, text and revision as text: ${missing.join(", ")}`);
  }
  const mimeType = doc.mimeType ?? "text/plain";
  if (mimeType !== "text/plain" && mimeType !== "text/markdown") {
    throw invalid("mimeType is text/plain or text/markdown");
  }
  const tags = doc.tags ?? [];
  if (tags.length > TAGS || tags.some((t) => !t || [...t].length > TAG_CHARS)) {
    throw invalid(`tags: at most ${TAGS}, each 1-${TAG_CHARS} characters`);
  }
}

/** The put_batch entry of `doc`, which `checkDocument` passed. */
async function toEntry(doc: PushDocument): Promise<Entry> {
  const raw = new TextEncoder().encode(doc.text);
  const digest = await sha256(raw);
  let payload = doc.text;
  let encoding = "identity";
  if (raw.length > GZIP_ABOVE_BYTES) {
    payload = await gzipBase64(raw);
    encoding = "gzip";
  }
  const title = doc.title.length > TITLE_CHARS ? [...doc.title].slice(0, TITLE_CHARS).join("") : doc.title;
  const entry: Entry = {
    document_id: doc.id,
    revision: doc.revision,
    text_sha256: digest,
    title,
    mime_type: doc.mimeType ?? "text/plain",
    tags: [...(doc.tags ?? [])],
    payload,
    payload_encoding: encoding,
  };
  const optional: [keyof PushDocument, string][] = [
    ["link", "source_link"],
    ["modifiedAt", "modified_at"],
    ["createdAt", "created_at"],
    ["author", "source_author"],
    ["access", "access"],
    ["labels", "labels"],
    ["derivedFromRun", "derived_from_run"],
  ];
  for (const [name, wire] of optional) {
    if (doc[name] !== undefined) entry[wire] = doc[name];
  }
  return entry;
}

/** SHA-256 of `bytes` as hex. `start()` checks Web Crypto before the claim. */
async function sha256(bytes: Uint8Array): Promise<string> {
  const digest = await sha256Hex(bytes);
  if (digest === undefined) throw invalid(NO_WEB_CRYPTO);
  return digest;
}

/** Base64 of one gzip member of `bytes`. */
async function gzipBase64(bytes: Uint8Array): Promise<string> {
  const stream = new Blob([bytes as BlobPart]).stream().pipeThrough(new CompressionStream("gzip"));
  const zipped = new Uint8Array(await new Response(stream).arrayBuffer());
  let binary = "";
  for (let i = 0; i < zipped.length; i += 0x8000) {
    binary += String.fromCharCode(...zipped.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}
