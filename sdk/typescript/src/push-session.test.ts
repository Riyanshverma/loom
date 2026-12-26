/**
 * A push session runs one turn of a push source on the worker turn protocol. A scripted
 * server behind the injected fetch answers the claim, keeps the source's copies, answers
 * `stored` from them, stores what `put_batch` sends unless a test scripts its answer or
 * refuses the call whole, and retires what a commit's `absent` observations name.
 */
import { describe, expect, it, vi } from "vitest";
import { Agent } from "./agent.js";
import { LoomClient } from "./client.js";
import { NotAppliedError } from "./errors.js";
import {
  OBSERVATIONS_PER_COMMIT,
  PUSH_PROFILE_DIGEST,
  type PushDocument,
  PushError,
  type PushErrorOptions,
  PushNotDue,
  type PushResult,
  PushSession,
  type PushSessionOptions,
  PushTurnExpired,
} from "./push-session.js";
import { Transport } from "./transport.js";

type Json = Record<string, unknown>;
type Sent = { op: string; body: Json; key: string };
type Copy = { revision: string; searchable: boolean; access_checked_at?: string };

class FakeTurn {
  readonly sent: Sent[] = [];
  readonly copies = new Map<string, Copy>();
  features: string[] | undefined = ["put_batch", "push_contract"];
  claims: Json[] = [];
  turnEndsInS = 600;
  fullTurn: boolean | undefined;
  // More of the claimed source, such as its access and permission lag bound.
  source: Json = {};
  absentHeld = 0;
  putBatch: (ids: string[]) => Json[] | undefined = () => undefined;
  // The answer to a put_batch call refused whole, for the ids it sends; undefined stores.
  refuseCall: (ids: string[]) => Response | undefined = () => undefined;
  private askedFull = false;

  ops(op: string): Json[] {
    return this.sent.filter((s) => s.op === op).map((s) => s.body);
  }

  readonly fetch = async (url: string, init: RequestInit): Promise<Response> => {
    const op = url.split("/v1/")[1] ?? "";
    const body = JSON.parse(String(init.body)) as Json;
    const key = (init.headers as Record<string, string>)["Idempotency-Key"] ?? "";
    this.sent.push({ op, body, key });
    if (op === "knowledge.source.sync_now") {
      this.askedFull = body.full === true;
      return json({ status: "queued" });
    }
    if (op === "knowledge.source.worker.claim") return json(this.claim());
    if (op === "knowledge.source.worker.stored") return json(this.stored(body));
    if (op === "knowledge.source.worker.put_batch") {
      const ids = (body.entries as { document_id: string }[]).map((e) => e.document_id);
      return this.refuseCall(ids) ?? json(this.put(body));
    }
    if (op === "knowledge.source.worker.commit") return json(this.commit(body));
    return json({});
  };

  private claim(): Json {
    const scripted = this.claims.shift();
    const answer = scripted ?? {
      status: "claimed",
      claim: "claim-1",
      turn_ends_in_s: this.turnEndsInS,
      source: { namespace: "docs", name: "pages", full: this.fullTurn ?? this.askedFull, ...this.source },
    };
    return this.features === undefined ? answer : { ...answer, server_features: this.features };
  }

  private stored(body: Json): Json {
    const asked = body.document_ids as string[] | undefined;
    const ids = asked ?? [...this.copies.keys()].sort().filter((id) => id > String(body.after ?? ""));
    const page = asked ? ids : ids.slice(0, 500);
    const items = page
      .filter((id) => this.copies.has(id))
      .map((id) => ({ document_id: id, ...(this.copies.get(id) as Copy) }));
    return { items, next: !asked && ids.length > 500 ? page[page.length - 1] : "" };
  }

  private put(body: Json): Json {
    const entries = body.entries as { document_id: string; revision: string }[];
    const scripted = this.putBatch(entries.map((e) => e.document_id));
    if (scripted) {
      entries.forEach((e, i) => {
        if (scripted[i]?.status === "stored")
          this.copies.set(e.document_id, { revision: e.revision, searchable: true });
      });
      return { results: scripted };
    }
    for (const e of entries) this.copies.set(e.document_id, { revision: e.revision, searchable: true });
    return { results: entries.map(() => ({ status: "stored" })) };
  }

  private commit(body: Json): Json {
    const observed = (body.observations as { document_id: string }[]).map((o) => o.document_id);
    if (this.absentHeld && observed.length) return { status: "ok", retired: 0, absent_held: this.absentHeld };
    for (const id of observed) this.copies.delete(id);
    return { status: "ok", retired: observed.length, absent_held: 0 };
  }
}

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), { status: 200, headers: { "X-Request-Id": "r1" } });
}

function harness(fake = new FakeTurn()) {
  const t = new Transport({ baseUrl: "http://x", fetch: fake.fetch, sleep: async () => {}, retry: { maxAttempts: 1 } });
  return { fake, bot: new Agent("acme", "docs", "svc", new LoomClient(t)) };
}

function doc(id: string, revision = "r1"): PushDocument {
  return { id, title: `Page ${id}`, text: `the text of ${id}`, revision };
}

const OPTS: PushSessionOptions = { namespace: "docs", source: "pages" };
const FULL: PushSessionOptions = { ...OPTS, full: true };

// What a refused call rejects with: the class and a word of the message.
function refused(word: string) {
  return { category: "input", message: expect.stringContaining(word) };
}

function stores(fake: FakeTurn, ids: Iterable<string>, revision = "r1"): void {
  for (const id of ids) fake.copies.set(id, { revision, searchable: true });
}

// A put_batch entry the server failed, less its status.
type FailedEntry = { error_code: string; retry_after_s?: number; category?: string; retryable?: boolean };

// What a session whose one put_batch entry the server failed with `entry` rejects with.
async function failedWith(entry: FailedEntry): Promise<unknown> {
  const { fake, bot } = harness();
  fake.putBatch = () => [{ status: "failed", ...entry }];
  return PushSession.run(bot, OPTS, async (push) => {
    await push.put(doc("a"));
    return push.finish();
  }).catch((e: unknown) => e);
}

describe("PushSession", () => {
  it("asks for the turn, claims it by name, sends, commits and retires in commits of 40", async () => {
    const { fake, bot } = harness();
    const old = Array.from({ length: 45 }, (_, i) => `old-${String(i).padStart(2, "0")}`);
    stores(fake, old);
    const result = await PushSession.run(bot, FULL, async (push) => {
      await push.put(doc("a"));
      await push.put(doc("b"));
      return push.finish();
    });
    expect(fake.sent.map((s) => s.op)).toEqual([
      "knowledge.source.sync_now",
      "knowledge.source.worker.claim",
      "knowledge.source.worker.stored",
      "knowledge.source.worker.put_batch",
      "knowledge.source.worker.commit",
      "knowledge.source.worker.stored",
      "knowledge.source.worker.commit",
      "knowledge.source.worker.commit",
      "knowledge.source.worker.commit",
    ]);
    const [claim] = fake.ops("knowledge.source.worker.claim");
    expect(claim).toMatchObject({
      org: "acme",
      namespace: "docs",
      name: "pages",
      readers: ["push"],
      profile_digests: [PUSH_PROFILE_DIGEST],
    });
    expect(fake.ops("knowledge.source.sync_now")[0]).toMatchObject({ name: "pages", full: true });
    const commits = fake.ops("knowledge.source.worker.commit");
    expect(commits.map((c) => (c.observations as unknown[]).length)).toEqual([0, OBSERVATIONS_PER_COMMIT, 5, 0]);
    expect(commits.map((c) => c.seq)).toEqual([1, 2, 3, 4]);
    expect(commits[3]).toMatchObject({ done: true, listing: "complete", absence_checked: true, claim: "claim-1" });
    expect(commits[3]?.counts).toMatchObject({ listed: 2, uploaded: 2, absent: 45 });
    const expected: PushResult = { status: "ok", written: 2, unchanged: 0, retired: 45, absentHeld: 0, refused: {} };
    expect(result).toEqual(expected);
    // A push turn has no upstream to pace: no renew, and no budget asked for.
    expect(fake.ops("knowledge.source.worker.renew")).toEqual([]);
    expect(fake.sent.some((s) => "budget_want_rps" in s.body)).toBe(false);
  });

  it("halves a batch the embedder split until the failing entry goes alone, each call under a new key", async () => {
    const { fake, bot } = harness();
    fake.putBatch = (ids) => {
      if (!ids.includes("e07")) return undefined;
      if (ids.length === 1) return [{ status: "failed", error_code: "VALIDATION_FAILED" }];
      return ids.map((_, i) =>
        i === 0 ? { status: "failed", error_code: "BATCH_SPLIT" } : { status: "not_attempted" },
      );
    };
    const result = await PushSession.run(bot, OPTS, async (push) => {
      for (let i = 0; i < 16; i++) await push.put(doc(`e${String(i).padStart(2, "0")}`));
      return push.finish();
    });
    const calls = fake.sent.filter((s) => s.op === "knowledge.source.worker.put_batch");
    // 16; then the failing half of 8, its halves of 4, 2 and 1; then the other 8.
    expect(calls.map((c) => (c.body.entries as unknown[]).length)).toEqual([16, 8, 4, 4, 2, 2, 1, 1, 8]);
    expect(new Set(calls.map((c) => c.key)).size).toBe(calls.length);
    expect(calls.map((c) => c.key.split(":")[1])).toEqual(["1", "2", "3", "4", "5", "6", "7", "8", "9"]);
    expect(result.written).toBe(15);
    expect(result.refused).toEqual({ validation_failed: 1 });
  });

  // Fails when a batch the server splits at its last entry, as it does once the texts before
  // that entry fill the call's bound, ends the session instead of sending that entry again.
  it("sends the last entry of a batch split there again alone", async () => {
    const { fake, bot } = harness();
    let first = true;
    fake.putBatch = () => {
      if (!first) return undefined;
      first = false;
      return [{ status: "stored" }, { status: "failed", error_code: "BATCH_SPLIT" }];
    };
    const result = await PushSession.run(bot, OPTS, async (push) => {
      await push.put(doc("a"));
      await push.put(doc("b"));
      return push.finish();
    });
    const sent = fake
      .ops("knowledge.source.worker.put_batch")
      .map((b) => (b.entries as { document_id: string }[]).map((e) => e.document_id));
    expect(sent).toEqual([["a", "b"], ["b"]]);
    expect([result.written, result.refused, [...fake.copies.keys()].sort()]).toEqual([2, {}, ["a", "b"]]);
  });

  // Fails when a put_batch call the server refuses whole, for a field of one entry that put()
  // does not check or for the request's size, ends the session instead of counting that
  // entry and storing the rest.
  it("halves a call refused whole until the entry at fault goes alone, and counts it", async () => {
    const { fake, bot } = harness();
    fake.refuseCall = (ids) => {
      if (ids.includes("e05")) {
        const detail = { code: "VALIDATION_FAILED", message: "source_author: too long" };
        return new Response(JSON.stringify({ detail }), { status: 422 });
      }
      if (ids.includes("e09")) return new Response("request entity too large", { status: 413 });
      return undefined;
    };
    const ids = Array.from({ length: 12 }, (_, i) => `e${String(i).padStart(2, "0")}`);
    const result = await PushSession.run(bot, OPTS, async (push) => {
      for (const id of ids) await push.put(doc(id));
      return push.finish();
    });
    const calls = fake.ops("knowledge.source.worker.put_batch").map((b) => (b.entries as unknown[]).length);
    // 12, its halves of 6, 3 and 1 down to e05 alone; then e09's half of 6, down to it.
    expect(calls).toEqual([12, 6, 3, 3, 1, 2, 1, 1, 6, 3, 3, 1, 2]);
    expect([...fake.copies.keys()].sort()).toEqual(ids.filter((id) => id !== "e05" && id !== "e09"));
    expect(result).toMatchObject({ status: "ok", written: 10, refused: { validation_failed: 1, too_large: 1 } });
    const done = fake.ops("knowledge.source.worker.commit").at(-1) as Json;
    expect(done.counts).toMatchObject({ failed: 1, too_large: 1 });
  });

  it("refuses one entry a derived source needs labels for and sends the rest again under the next key", async () => {
    const { fake, bot } = harness();
    let first = true;
    fake.putBatch = () => {
      if (!first) return undefined;
      first = false;
      return [
        { status: "stored" },
        { status: "stored" },
        { status: "failed", error_code: "VALIDATION_FAILED", reason: "derivation_required" },
        { status: "not_attempted" },
        { status: "not_attempted" },
      ];
    };
    const result = await PushSession.run(bot, OPTS, async (push) => {
      for (const id of ["d1", "d2", "d3", "d4", "d5"]) await push.put(doc(id));
      return push.finish();
    });
    const calls = fake.sent.filter((s) => s.op === "knowledge.source.worker.put_batch");
    expect(calls).toHaveLength(2);
    const resent = (calls[1]?.body.entries ?? []) as { document_id: string }[];
    expect(resent.map((e) => e.document_id)).toEqual(["d4", "d5"]);
    expect(calls[1]?.key).not.toBe(calls[0]?.key);
    expect(result.refused).toEqual({ derivation_required: 1 });
    expect(result.written).toBe(4);
  });

  it("ends the turn with an error on a dependency outage and carries its wait", async () => {
    const { fake, bot } = harness();
    fake.putBatch = () => [{ status: "failed", error_code: "PROVIDER_UNAVAILABLE", retry_after_s: 30 }];
    const run = PushSession.run(bot, OPTS, async (push) => {
      await push.put(doc("a"));
      return push.finish();
    });
    const err = await run.catch((e: unknown) => e);
    expect(err).toBeInstanceOf(PushError);
    expect(err).toMatchObject({
      code: "PROVIDER_UNAVAILABLE",
      retryAfterS: 30,
      documents: 0,
      retryable: true,
      category: "dependency",
    });
    expect((err as PushError).message).toMatch(/run the session again after 30 s$/);
    const commits = fake.ops("knowledge.source.worker.commit");
    expect(commits.at(-1)).toMatchObject({ done: true, error: "internal" });
  });

  // Fails when an entry the server failed with a code and no wait, such as one whose
  // embedding call it does not send for its endpoint, is counted and the session goes on,
  // the error names a wait, or a code the SDK never resends does not read its category.
  it.each([
    { entry: { error_code: "MODEL_ENDPOINT_INSECURE" }, code: "MODEL_ENDPOINT_INSECURE", category: "configuration" },
    {
      entry: { error_code: "MODEL_ENDPOINT_INSECURE", retry_after_s: 0 },
      code: "MODEL_ENDPOINT_INSECURE",
      category: "configuration",
    },
    { entry: { error_code: "PUBLICATION_PENDING" }, code: "PUBLICATION_PENDING", category: "dependency" },
    // An entry that names no code: the session names the server's own failure.
    { entry: {}, code: "INTERNAL_ERROR", category: "internal" },
  ])(
    "ends the turn with the entry's code and no wait on a failed entry that asks none ($entry)",
    async ({ entry, code, category }) => {
      const { fake, bot } = harness();
      fake.putBatch = () => [{ status: "failed", ...entry }];
      const run = PushSession.run(bot, OPTS, async (push) => {
        await push.put(doc("a"));
        return push.finish();
      });
      const err = await run.catch((e: unknown) => e);
      expect(err).toBeInstanceOf(PushError);
      expect(err).toMatchObject({ code, retryAfterS: 0, documents: 0, retryable: false, category });
      expect((err as PushError).message).toMatch(/run the session again$/);
      const commits = fake.ops("knowledge.source.worker.commit");
      expect(commits.at(-1)).toMatchObject({ done: true, error: "internal" });
    },
  );

  // Fails when the PushError of an entry the server failed with a `category` reads the
  // SDK's own class of its code or its wait instead of the entry's `category` and
  // `retryable`.
  it.each<{ entry: FailedEntry }>([
    // Codes the SDK's own rule would read `internal`.
    { entry: { error_code: "LEGAL_HOLD", category: "input", retryable: false } },
    { entry: { error_code: "PROVIDER_REFUSED", category: "configuration", retryable: false } },
    // The server's class wins over the wait, which alone reads `dependency`.
    { entry: { error_code: "MODEL_CALL_DEFERRED", retry_after_s: 3, category: "capacity", retryable: true } },
    { entry: { error_code: "PROVIDER_REFUSED", retry_after_s: 30, category: "dependency", retryable: true } },
  ])("ends the turn with the class the server gave a failed entry ($entry)", async ({ entry }) => {
    const err = await failedWith(entry);
    expect(err).toBeInstanceOf(PushError);
    expect(err).toMatchObject({
      code: entry.error_code,
      category: entry.category,
      retryable: entry.retryable,
      retryAfterS: entry.retry_after_s ?? 0,
    });
  });

  // Fails when an entry that names a `category` and no `retryable` reads as retryable,
  // as its wait alone would.
  it("reads a classed entry that names no retryable as not retryable", async () => {
    const err = await failedWith({ error_code: "MODEL_CALL_DEFERRED", retry_after_s: 3, category: "capacity" });
    expect(err).toBeInstanceOf(PushError);
    expect(err).toMatchObject({ category: "capacity", retryable: false, retryAfterS: 3 });
  });

  // Fails when the PushError of an entry that carries no `category` reads `dependency` for
  // a wait that is not above 0, is retryable without one, or takes `retryable` from an
  // entry whose `category` names none.
  it.each<{ entry: FailedEntry; category: string; retryable: boolean }>([
    // A server one version older sends no class: the wait decides, then the code.
    { entry: { error_code: "PROVIDER_UNAVAILABLE", retry_after_s: 30 }, category: "dependency", retryable: true },
    { entry: { error_code: "PROVIDER_UNAVAILABLE", retry_after_s: -5 }, category: "internal", retryable: false },
    {
      entry: { error_code: "MODEL_ENDPOINT_INSECURE", retry_after_s: -5 },
      category: "configuration",
      retryable: false,
    },
    { entry: { error_code: "LEGAL_HOLD" }, category: "internal", retryable: false },
    { entry: { error_code: "CLAIM_LOST" }, category: "dependency", retryable: true },
    // An empty category is no class, and neither is a word that names no category.
    { entry: { error_code: "LEGAL_HOLD", category: "", retryable: true }, category: "internal", retryable: false },
    {
      entry: { error_code: "LEGAL_HOLD", category: "novel", retryable: true },
      category: "internal",
      retryable: false,
    },
  ])("classes a failed entry the server did not class ($entry)", async ({ entry, category, retryable }) => {
    const err = await failedWith(entry);
    expect(err).toBeInstanceOf(PushError);
    expect(err).toMatchObject({ category, retryable });
    expect((err as PushError).message.includes("after")).toBe((entry.retry_after_s ?? 0) > 0);
  });

  // Fails when a turn call the server refuses with CLAIM_LOST throws a PushError that reads
  // as Loom's fault or as not retryable: its message says to run the session again.
  it("ends the turn to run again when a call is refused for a lost claim", async () => {
    const { fake, bot } = harness();
    const detail = { code: "CLAIM_LOST", message: "the turn ended" };
    fake.refuseCall = () => new Response(JSON.stringify({ detail }), { status: 409 });
    const err = await PushSession.run(bot, OPTS, async (push) => {
      await push.put(doc("a"));
      return push.finish();
    }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(PushError);
    expect(err).toMatchObject({ code: "CLAIM_LOST", category: "dependency", retryable: true });
    expect((err as PushError).message).toMatch(/run the session again$/);
  });

  // Fails when an entry the server failed with CLAIM_LOST takes the entry's class, `input`
  // and not retryable (the class of the call, which cannot pass again), where a call
  // refused for a lost claim is `dependency` and retryable: both messages say to run the
  // session again.
  it("ends the turn as a refused call does when an entry failed for a lost claim", async () => {
    const err = await failedWith({ error_code: "CLAIM_LOST", category: "input", retryable: false });
    expect(err).toBeInstanceOf(PushError);
    expect(err).toMatchObject({ code: "CLAIM_LOST", category: "dependency", retryable: true });
    expect((err as PushError).message).toMatch(/run the session again$/);
  });

  it("names kept documents without sending them, and a full session retires none of them", async () => {
    const { fake, bot } = harness();
    const kept = Array.from({ length: 1000 }, (_, i) => `k${i}`);
    stores(fake, kept);
    const changed = Array.from({ length: 10 }, (_, i) => `c${i}`);
    stores(fake, changed, "r1");
    const result = await PushSession.run(bot, FULL, async (push) => {
      await push.keep(kept);
      for (const id of changed) await push.put(doc(id, "r2"));
      return push.finish();
    });
    const entries = fake
      .ops("knowledge.source.worker.put_batch")
      .flatMap((b) => b.entries as { document_id: string }[]);
    expect(entries.map((e) => e.document_id)).toEqual(changed);
    const observed = fake.ops("knowledge.source.worker.commit").flatMap((c) => c.observations as unknown[]);
    expect(observed).toEqual([]);
    expect(result).toMatchObject({ status: "ok", written: 10, unchanged: 1000, retired: 0 });
    expect(fake.copies.size).toBe(1010);
  });

  it("stops sending absent observations once the share guard holds them", async () => {
    const { fake, bot } = harness();
    stores(
      fake,
      Array.from({ length: 100 }, (_, i) => `p${String(i).padStart(3, "0")}`),
    );
    fake.absentHeld = 90;
    const result = await PushSession.run(bot, FULL, async (push) => {
      await push.keep(Array.from({ length: 10 }, (_, i) => `p${String(i).padStart(3, "0")}`));
      return push.finish();
    });
    const commits = fake.ops("knowledge.source.worker.commit");
    expect(commits.filter((c) => (c.observations as unknown[]).length)).toHaveLength(1);
    expect(result).toMatchObject({ status: "held", absentHeld: 90, retired: 0 });
  });

  it("does not run against a server without the push contract, after ending the turn it claimed", async () => {
    const { fake, bot } = harness();
    fake.features = undefined;
    const err = await PushSession.open(bot, OPTS).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(NotAppliedError);
    expect((err as NotAppliedError).fields).toEqual(["push_contract"]);
    expect(fake.ops("knowledge.source.worker.commit")).toEqual([
      expect.objectContaining({ seq: 1, done: true, listing: "partial" }),
    ]);
  });

  it("ends the turn with an error when the session's code throws", async () => {
    const { fake, bot } = harness();
    const boom = new Error("the owner's export failed");
    const run = PushSession.run(bot, OPTS, async (push) => {
      await push.put(doc("a"));
      throw boom;
    });
    await expect(run).rejects.toBe(boom);
    expect(fake.ops("knowledge.source.worker.put_batch")).toEqual([]);
    expect(fake.ops("knowledge.source.worker.commit")).toEqual([
      expect.objectContaining({ done: true, error: "internal" }),
    ]);
  });

  // Fails when closing a session without finish() sends what is buffered, that send fails,
  // and the turn is left to run out instead of ending with an error.
  it("ends the turn with an error when the last send of a session left unfinished fails", async () => {
    const { fake, bot } = harness();
    fake.putBatch = () => [{ status: "failed", error_code: "PROVIDER_UNAVAILABLE", retry_after_s: 30 }];
    const err = await PushSession.run(bot, OPTS, async (push) => {
      await push.put(doc("a"));
    }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(PushError);
    expect(err).toMatchObject({ code: "PROVIDER_UNAVAILABLE" });
    expect(fake.ops("knowledge.source.worker.commit")).toEqual([
      expect.objectContaining({ done: true, error: "internal" }),
    ]);
  });

  it("stops before a call the turn has no time left for, and names the way through", async () => {
    const { fake, bot } = harness();
    fake.turnEndsInS = 20;
    const err = await PushSession.run(bot, OPTS, async (push) => {
      await push.put(doc("a"));
      return push.finish();
    }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(PushTurnExpired);
    const message = (err as Error).message;
    expect(message).toContain("a turn lasts 20 s");
    expect(message).toContain("knowledge_source_sync_max_pass_seconds");
    expect(message).toContain("keep()");
    expect(err).toMatchObject({ category: "input", retryable: false });
    expect(fake.ops("knowledge.source.worker.commit")).toEqual([expect.objectContaining({ error: "internal" })]);
  });

  it("claims again after the answer's wait, then reports the source not due", async () => {
    const fake = new FakeTurn();
    fake.claims = Array.from({ length: 4 }, () => ({ status: "none", retry_after_s: 15 }));
    const { bot } = harness(fake);
    const waits: number[] = [];
    const err = await PushSession.open(bot, { ...OPTS, sleep: async (ms) => void waits.push(ms) }).catch(
      (e: unknown) => e,
    );
    expect(err).toBeInstanceOf(PushNotDue);
    expect((err as PushNotDue).retryAfterS).toBe(15);
    expect(err).toMatchObject({ category: "dependency", retryable: true });
    expect(waits).toEqual([15_000, 15_000, 15_000]);
    expect(fake.ops("knowledge.source.worker.claim")).toHaveLength(4);
  });

  it("ends the turn on a stored answer that repeats its page", async () => {
    const fake = new FakeTurn();
    Object.assign(fake, { stored: () => ({ items: [], next: "page-2" }) });
    const { bot } = harness(fake);
    const err = await PushSession.run(bot, FULL, async (push) => {
      await push.keep(["a"]);
      return push.finish();
    }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(PushError);
    expect((err as PushError).code).toBe("UNREADABLE");
    expect(err).toMatchObject({ category: "internal", retryable: false });
    expect(fake.ops("knowledge.source.worker.stored")).toHaveLength(2);
    expect(fake.ops("knowledge.source.worker.commit").at(-1)).toMatchObject({ error: "internal" });
  });

  it("claims no turn where Web Crypto is missing", async () => {
    vi.stubGlobal("crypto", {});
    try {
      const { fake, bot } = harness();
      await expect(PushSession.open(bot, OPTS)).rejects.toMatchObject(refused("Web Crypto"));
      expect(fake.sent).toEqual([]);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  // Fails when a session sleeps a wait past `maxWaitS`, or any wait for a source the claim
  // answer says waits for a person, instead of throwing PushNotDue at once: a dependency
  // to wait out with a wait, and the source's configuration, which only a person changes,
  // with none.
  it.each([
    // The sync interval: the source is not one the caller may claim, or a turn runs.
    { answer: { status: "none", retry_after_s: 900 }, maxWaitS: 60, waits: [], retryAfterS: 900 },
    { answer: { status: "none", retry_after_s: 15 }, maxWaitS: 20, waits: [15_000], retryAfterS: 15 },
    // Only a person ends the wait: no claim is sent again, and nothing says when.
    {
      answer: {
        status: "none",
        retry_after_s: 900,
        attention: [{ namespace: "docs", name: "pages", status: "blocked", reason: "x" }],
      },
      maxWaitS: 60,
      waits: [],
      retryAfterS: 0,
    },
  ])("waits for its turn no longer than it may ($retryAfterS)", async ({ answer, maxWaitS, waits, retryAfterS }) => {
    const fake = new FakeTurn();
    fake.claims = Array.from({ length: 4 }, () => ({ ...answer }));
    const { bot } = harness(fake);
    const slept: number[] = [];
    const err = await PushSession.open(bot, {
      ...OPTS,
      maxWaitS,
      sleep: async (ms) => void slept.push(ms),
    }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(PushNotDue);
    expect(slept).toEqual(waits);
    expect((err as PushNotDue).retryAfterS).toBe(retryAfterS);
    expect((err as PushNotDue).retryable).toBe(retryAfterS > 0);
    expect((err as PushNotDue).category).toBe(retryAfterS > 0 ? "dependency" : "configuration");
    expect(fake.ops("knowledge.source.worker.claim")).toHaveLength(waits.length + 1);
    if ("attention" in answer) expect((err as Error).message).toContain("waits for a person: blocked (x)");
  });

  // The turn started with a plain request that still waited: its empty listing answers that
  // request, so the next session's full request is the one that waits, and the error says
  // the session can be run again.
  it("ends a turn that is not full when a full one was asked for", async () => {
    const { fake, bot } = harness();
    fake.fullTurn = false;
    stores(fake, ["old"]);
    const err = await PushSession.open(bot, FULL).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(PushError);
    expect((err as PushError).message).toContain("not full");
    expect(err).toMatchObject({ code: "PUSH_FAILED", category: "dependency", retryable: true });
    const commits = fake.ops("knowledge.source.worker.commit");
    expect(commits).toEqual([expect.objectContaining({ done: true, listing: "complete", observations: [] })]);
    expect(commits[0]).not.toHaveProperty("absence_checked");
    expect(fake.copies.has("old")).toBe(true);
  });

  it("retires nothing from a full session that names no document, and says so", async () => {
    const { fake, bot } = harness();
    stores(fake, ["old"]);
    const err = await PushSession.run(bot, FULL, (push) => push.finish()).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(PushError);
    expect(err).toMatchObject({ code: "EMPTY_LISTING", category: "input", retryable: false });
    expect((err as Error).message).toContain("names no document");
    expect(fake.ops("knowledge.source.worker.commit")).toEqual([
      expect.objectContaining({ done: true, listing: "partial", observations: [] }),
    ]);
    expect(fake.copies.has("old")).toBe(true);
  });

  it("sends the last commit however little of the turn is left", async () => {
    const { fake, bot } = harness();
    fake.turnEndsInS = 20;
    const result = await PushSession.run(bot, OPTS, (push) => push.finish());
    expect(result.status).toBe("ok");
    expect(fake.ops("knowledge.source.worker.commit")).toEqual([
      expect.objectContaining({ done: true, listing: "complete", error: "" }),
    ]);
  });

  it("sends a mirrored copy whose list is due again, and keep() answers such a copy for put()", async () => {
    const { fake, bot } = harness();
    fake.source = { access: "mirrored", permission_lag_bound_s: 3600 };
    const now = Date.now();
    const fresh = new Date(now - 10 * 60_000).toISOString();
    const stale = new Date(now - 40 * 60_000).toISOString();
    const checked: [string, string][] = [
      ["fresh", fresh],
      ["stale", stale],
      ["kept-fresh", fresh],
      ["kept-stale", stale],
      ["kept-unread", ""],
    ];
    for (const [id, at] of checked) fake.copies.set(id, { revision: "r1", searchable: true, access_checked_at: at });
    const access = { emails: ["a@example.com"], checked_at: new Date(now).toISOString() };
    const result = await PushSession.run(bot, FULL, async (push) => {
      expect(await push.keep(["kept-fresh", "kept-stale", "kept-unread"])).toEqual(["kept-stale", "kept-unread"]);
      await expect(push.put({ ...doc("kept-fresh"), access })).rejects.toMatchObject(refused("once"));
      for (const id of ["fresh", "stale", "kept-stale"]) await push.put({ ...doc(id), access });
      return push.finish();
    });
    const sent = fake
      .ops("knowledge.source.worker.put_batch")
      .flatMap((b) => b.entries as { document_id: string }[])
      .map((e) => e.document_id);
    expect(sent).toEqual(["stale", "kept-stale"]);
    expect(result).toMatchObject({ written: 2, unchanged: 2, retired: 0 });
  });

  it("keeps documents only in a full session", async () => {
    const { bot } = harness();
    await PushSession.run(bot, OPTS, async (push) => {
      await expect(push.keep(["a"])).rejects.toMatchObject(refused("full session"));
    });
  });

  it("puts a document once a session", async () => {
    const { bot } = harness();
    await PushSession.run(bot, OPTS, async (push) => {
      await push.put(doc("a"));
      await expect(push.put(doc("a"))).rejects.toMatchObject(refused("once"));
    });
  });

  // A full request still waits, so the turn is full: the incremental session's listing names
  // only what it sent, and must not stand as the source's full listing.
  it("ends a full turn partial from an incremental session", async () => {
    const { fake, bot } = harness();
    fake.fullTurn = true;
    stores(fake, ["old"]);
    const result = await PushSession.run(bot, OPTS, async (push) => {
      await push.put(doc("a"));
      return push.finish();
    });
    expect([result.status, result.written, result.retired]).toEqual(["ok", 1, 0]);
    const done = fake.ops("knowledge.source.worker.commit").at(-1) as Json;
    expect([done.done, done.listing, done.observations]).toEqual([true, "partial", []]);
    expect(done).not.toHaveProperty("absence_checked");
    expect(fake.copies.has("old")).toBe(true);
  });

  // Fails when a document whose put() throws for a field the wire refuses goes unnamed, so
  // the full session retires its stored copy, or is not counted refused.
  it("keeps the copy of a document put() refuses in a full session", async () => {
    const { fake, bot } = harness();
    stores(fake, ["a", "b"]);
    const result = await PushSession.run(bot, FULL, async (push) => {
      const tags = Array.from({ length: 33 }, (_, i) => `t${i}`);
      await expect(push.put({ ...doc("a"), tags })).rejects.toMatchObject(refused("tags"));
      await expect(push.put({ ...doc("x"), id: "" })).rejects.toMatchObject(refused("id"));
      await push.put(doc("b", "r2"));
      return push.finish();
    });
    expect(fake.copies.has("a")).toBe(true);
    expect([result.written, result.retired, result.refused]).toEqual([1, 0, { validation_failed: 1 }]);
    const done = fake.ops("knowledge.source.worker.commit").at(-1) as Json;
    expect(done.counts).toMatchObject({ listed: 2, failed: 1 });
  });

  it("sends a long text as base64 of gzip, and the optional fields under their wire names", async () => {
    const { fake, bot } = harness();
    const text = "x".repeat(70 * 1024);
    await PushSession.run(bot, OPTS, async (push) => {
      await push.put({
        ...doc("long"),
        text,
        link: "https://docs.example.com/long",
        author: "Ada",
        labels: [],
        access: { emails: ["a@example.com"], checked_at: "2026-01-02T03:04:05Z" },
      });
      return push.finish();
    });
    const [entry] = (fake.ops("knowledge.source.worker.put_batch")[0]?.entries ?? []) as Json[];
    expect(entry).toMatchObject({
      payload_encoding: "gzip",
      source_link: "https://docs.example.com/long",
      source_author: "Ada",
      labels: [],
      access: { emails: ["a@example.com"] },
    });
    const zipped = Uint8Array.from(atob(String(entry?.payload)), (c) => c.charCodeAt(0));
    const stream = new Blob([zipped]).stream().pipeThrough(new DecompressionStream("gzip"));
    expect(await new Response(stream).text()).toBe(text);
  });
});

describe("PushError", () => {
  it("carries what its options name, and PUSH_FAILED with no wait, documents or request id by default", () => {
    const opts: PushErrorOptions = { code: "PROVIDER_UNAVAILABLE", retryAfterS: 30, documents: 3, requestId: "req-1" };
    expect(new PushError("the provider is down", opts)).toMatchObject({
      ...opts,
      category: "dependency",
      retryable: true,
    });
    // The default code is the SDK's for a turn to run again.
    expect(new PushError("stopped")).toMatchObject({
      code: "PUSH_FAILED",
      retryAfterS: 0,
      documents: 0,
      requestId: "",
      category: "dependency",
      retryable: true,
    });
  });

  // Fails when a PushError reads `dependency` for a wait that is not above 0, or `internal`,
  // Loom's fault, for a code the SDK raises itself.
  it.each([
    { err: new PushError("no document", { code: "EMPTY_LISTING" }), category: "input", retryable: false },
    { err: new PushTurnExpired("no time"), category: "input", retryable: false },
    { err: new PushNotDue("waits for a person"), category: "configuration", retryable: false },
    { err: new PushNotDue("a turn runs", { retryAfterS: 15 }), category: "dependency", retryable: true },
    { err: new PushError("the turn ended", { code: "CLAIM_LOST" }), category: "dependency", retryable: true },
    { err: new PushError("not full"), category: "dependency", retryable: true },
    { err: new PushError("no answer", { code: "UNREADABLE" }), category: "internal", retryable: false },
    // A code the SDK never resends keeps its category; any other code is `internal`.
    {
      err: new PushError("plain HTTP", { code: "MODEL_ENDPOINT_INSECURE" }),
      category: "configuration",
      retryable: false,
    },
    { err: new PushError("committed", { code: "PUBLICATION_PENDING" }), category: "dependency", retryable: false },
    { err: new PushError("held", { code: "LEGAL_HOLD" }), category: "internal", retryable: false },
    // A wait above 0 is a dependency to wait out, whatever the code.
    {
      err: new PushError("no document", { code: "EMPTY_LISTING", retryAfterS: 5 }),
      category: "dependency",
      retryable: true,
    },
    { err: new PushTurnExpired("no time", { retryAfterS: 0.5 }), category: "dependency", retryable: true },
    // A wait that is not above 0 is none.
    {
      err: new PushError("down", { code: "PROVIDER_UNAVAILABLE", retryAfterS: -1 }),
      category: "internal",
      retryable: false,
    },
    { err: new PushNotDue("waits for a person", { retryAfterS: -1 }), category: "configuration", retryable: false },
  ])("classes $err.code by its wait, then its code", ({ err, category, retryable }) => {
    expect(err).toMatchObject({ category, retryable });
  });
});
