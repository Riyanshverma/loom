import { afterEach, describe, expect, it, vi } from "vitest";

// The request bodies Settings → Structure sends, against the server's input models.
const post = vi.hoisted(() => vi.fn());
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import {
  RELATION_DEFAULTS,
  applyOntology,
  confirmOntology,
  decisionSpellings,
  listOntology,
  listOntologyNames,
  listRecordSchemas,
  listStarters,
  ontologyVerbs,
  planOntology,
  previewOntologyEntry,
  queryRecords,
  recordConflicts,
  refFiles,
  refSymbols,
  registerDerivedRule,
  registerOntologyTerm,
  setInherited,
  termMoved,
  tryOntology,
} from "./structure";
import type { OntologyEntry } from "./structure";
import { NotAppliedError } from "../lib/notApplied";
import { ApiError } from "../lib/errors";

const id = { org: "acme", namespace: "team" };

afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});

/** A confirmation's 503 while a check holds the term's repository. */
const busy = () =>
  new ApiError({
    status: 503,
    code: "OVERLOADED",
    message: "Not confirmed: a check of acme/app is running; try again in 10 seconds.",
    detail: { reason: "repository_busy", retry_after_s: 10, repo: "acme/app" },
  });

describe("structure client", () => {
  it("lists every term at every status in the server's order, the fields an older server leaves out at their defaults", async () => {
    post.mockResolvedValueOnce({
      entries: [
        { kind: "entity_type", name: "Customer", status: "accepted", description: "", cardinality: "" },
        { kind: "relation_verb", name: "backport_of", status: "tombstoned", description: "", cardinality: "" },
        { kind: "relation_verb", name: "works_at", status: "pending", description: "", cardinality: "one" },
      ],
    });
    const { entries, delivery } = await listOntology(id);
    // A server that does not deliver terms says nothing of delivery.
    expect(delivery).toBeNull();
    expect(post).toHaveBeenCalledWith("/v1/namespace.list_ontology", { ...id, status: null }, undefined);
    expect(entries.map((e) => [e.name, e.status])).toEqual([
      ["Customer", "accepted"],
      ["backport_of", "tombstoned"],
      ["works_at", "pending"],
    ]);
    expect(entries[0]).toMatchObject({
      usage_notes: "",
      code_refs: [],
      code_refs_hidden: 0,
      code_refs_unread: false,
      transitive: false,
      rejected: false,
      reserved: false,
      shadowed: false,
    });
  });

  it("reads a decision relation's reserved and shadowed flags as served, and false when left out", async () => {
    const seed = { kind: "relation_verb", status: "accepted", description: "", cardinality: "", origin: "seed" };
    post.mockResolvedValueOnce({
      entries: [
        { ...seed, name: "fixes" },
        { ...seed, name: "supersedes", reserved: true, shadowed: true },
        { ...seed, name: "revises", reserved: true, shadowed: false },
      ],
    });
    const { entries } = await listOntology(id);
    expect(entries.map((e) => [e.name, e.reserved, e.shadowed])).toEqual([
      ["fixes", false, false],
      ["supersedes", true, true],
      ["revises", true, false],
    ]);
  });

  // Fails if a namespace relation's spelling or a reserved entry without an inverse counts
  // as a decision relation's: a row would then name a spelling it did not lose.
  it("reads the decision relations' names and inverses off the reserved seed entries alone", async () => {
    const seed = { kind: "relation_verb", status: "accepted", description: "", cardinality: "", origin: "seed" };
    post.mockResolvedValueOnce({
      entries: [
        { ...seed, name: "fixes", inverse: "fixed_by" },
        { ...seed, name: "revises", inverse: "revised_by", reserved: true },
        { ...seed, name: "restates", reserved: true },
        { ...seed, name: "supersedes", inverse: "replaced_by", origin: "namespace", reserved: true },
      ],
    });
    expect([...decisionSpellings((await listOntology(id)).entries)].sort()).toEqual([
      "restates",
      "revised_by",
      "revises",
    ]);
  });

  // Fails if a degraded listing reads as whole: a ref edit would then drop the refs it hid.
  it("marks a term whose refs a degraded listing hid, and only that one, in both reads", async () => {
    const listed = [
      { kind: "entity_type", name: "Customer", status: "accepted", code_refs_hidden: 2 },
      { kind: "entity_type", name: "Invoice", status: "accepted", code_refs_hidden: 0 },
    ];
    const degraded = ["identity: repo_registry_unread (the repository registry did not read)"];
    post.mockResolvedValueOnce({ entries: listed, degraded });
    expect((await listOntology(id)).entries.map((e) => e.code_refs_unread)).toEqual([true, false]);
    post.mockResolvedValueOnce({ entries: listed });
    expect((await listOntology(id)).entries.map((e) => e.code_refs_unread)).toEqual([false, false]);
    // The create dialog's folded match opens for editing too ("Open {term}").
    post.mockResolvedValueOnce({ entries: listed, degraded });
    expect((await listOntologyNames(id, ["customers"])).map((e) => e.code_refs_unread)).toEqual([true, false]);
  });

  it("passes on whether agents are told the namespace's terms", async () => {
    const delivery = { enabled: true, deliverable: 12, capped: 2 };
    post.mockResolvedValueOnce({ entries: [{ kind: "entity_type", name: "Customer", status: "accepted" }], delivery });
    expect((await listOntology(id)).delivery).toEqual(delivery);
  });

  // Fails if a try sends a field the op does not take, or a preview sends anything beside its
  // entry (the op refuses an entry sent with a prompt or a file path).
  it("tries a prompt and a file, and previews a term's line with its entry alone", async () => {
    const preview = { line: "- customer — A paying account.", tokens: 9, code: "none", delivered: true };
    post.mockResolvedValueOnce({ matched: [], skipped: [], enabled: true, entries: 1, budget_tokens: 250 });
    post.mockResolvedValueOnce({ enabled: true, budget_tokens: 250, preview });
    await tryOntology(id, { prompt: "why is the customer count off?", filePath: "src/a.py", repo: "repo:0a1b2c3d4e" });
    const entry = {
      kind: "entity_type",
      name: "customer",
      status: "accepted",
      description: "A paying account.",
    } as const;
    expect(await previewOntologyEntry(id, entry)).toEqual({ preview, budget_tokens: 250, layer_effect: null });
    expect(post.mock.calls.map((c) => [c[0], c[1]])).toEqual([
      [
        "/v1/namespace.try_ontology",
        { ...id, prompt: "why is the customer count off?", file_path: "src/a.py", repo: "repo:0a1b2c3d4e" },
      ],
      ["/v1/namespace.try_ontology", { ...id, entry }],
    ]);
  });

  // Fails if a server that ignores `names` (which answers every term) is read as names held,
  // or if the check asks for the seed relations, which a register never compares a new name
  // with: Add term would then refuse `Block` beside the seed `blocks`.
  // Fails if the check leaves out a seed relation, which a register compares too.
  it("checks names against every term with the server's fold, and refuses an answer that ignored the names", async () => {
    post.mockResolvedValueOnce({ entries: [{ kind: "entity_type", name: "Customer", status: "accepted" }] });
    expect((await listOntologyNames(id, ["customers"])).map((e) => e.name)).toEqual(["Customer"]);
    expect(post).toHaveBeenCalledWith(
      "/v1/namespace.list_ontology",
      { ...id, status: null, names: ["customers"] },
      undefined,
    );
    post.mockResolvedValueOnce({ entries: [], ignored_args: ["names"] });
    await expect(listOntologyNames(id, ["customers"])).rejects.toBeInstanceOf(NotAppliedError);
  });

  const listed: OntologyEntry = {
    kind: "relation_verb",
    name: "works_at",
    description: "employer",
    cardinality: "one",
    status: "pending",
    created_by: "agent",
    updated_at: "2000-01-01 00:00:00",
    usage_notes: "",
    code_refs: [],
    code_refs_declared: [],
    code_refs_hidden: 0,
    code_refs_unread: false,
    transitive: false,
    rejected: false,
    reserved: false,
    shadowed: false,
  };

  // Fails if a save sends no status (the server stores that as accepted) or sends the
  // fields only the list returns.
  it("sends a term's stored description, cardinality and status and only the fields that change", async () => {
    post.mockResolvedValue({ registered: true });
    await registerOntologyTerm(id, listed, { usage_notes: "Read the employer from HR." });
    await registerOntologyTerm(id, listed, { status: "accepted" });
    expect(post.mock.calls.map((c) => c[1])).toEqual([
      {
        ...id,
        kind: "relation_verb",
        name: "works_at",
        description: "employer",
        cardinality: "one",
        status: "pending",
        usage_notes: "Read the employer from HR.",
      },
      {
        ...id,
        kind: "relation_verb",
        name: "works_at",
        description: "employer",
        cardinality: "one",
        status: "accepted",
      },
    ]);
  });

  // Fails if a save of an applying seed relation sends the status the list served: the
  // register keeps the stored one (used for memory facts or not), and refuses a sent one
  // that differs from it, as after a hide made since the read, as a show. Fails too if a
  // hidden one's save leaves it out, which a server a release behind stores as accepted.
  it("leaves a seed relation's status out unless the save changes it or it is hidden", async () => {
    post.mockResolvedValue({ registered: true });
    const seed: OntologyEntry = { ...listed, name: "fixes", status: "accepted", origin: "seed" };
    await registerOntologyTerm(id, seed, { description: "Ours." });
    await registerOntologyTerm(id, { ...seed, status: "pending" }, { status: "accepted" });
    await registerOntologyTerm(id, { ...seed, status: "tombstoned" }, { description: "Ours." });
    const fixes = { ...id, kind: "relation_verb", name: "fixes", cardinality: "one" };
    expect(post.mock.calls.map((c) => c[1])).toStrictEqual([
      { ...fixes, description: "Ours." },
      { ...fixes, description: "employer", status: "accepted" },
      { ...fixes, description: "Ours.", status: "tombstoned" },
    ]);
  });

  it("sends a relation's fields when they change", async () => {
    post.mockResolvedValueOnce({ registered: true });
    await registerOntologyTerm(id, { ...listed, name: "fixes" }, { ...RELATION_DEFAULTS, inverse: "fixed_by" });
    expect(post.mock.calls[0][1]).toEqual({
      ...id,
      kind: "relation_verb",
      name: "fixes",
      description: "employer",
      cardinality: "one",
      status: "pending",
      ...RELATION_DEFAULTS,
      inverse: "fixed_by",
    });
  });

  // Fails if a server that stored the term without its usage notes and code refs is shown
  // as a save.
  it("names the fields a server ignored as not applied", async () => {
    post.mockResolvedValueOnce({ registered: true, ignored_args: ["usage_notes", "code_refs"] });
    await expect(registerOntologyTerm(id, listed, { usage_notes: "x", code_refs: ["repo:1:a.py"] })).rejects.toThrow(
      "Not applied by this server: Usage notes and Code refs. Try again after the upgrade.",
    );
  });

  // Fails if a save lands over a term changed since it was read, or if a server a release
  // behind, which ignores the digest, is shown as not having saved.
  it("sends the term's digest so a save lands only over the term as read", async () => {
    const sha = "a".repeat(64);
    post.mockResolvedValue({ registered: true, sha256: "b".repeat(64), written: true });
    await registerOntologyTerm(id, { ...listed, sha256: sha }, { status: "accepted" });
    await registerOntologyTerm(id, listed, { status: "accepted" });
    expect(post.mock.calls.map((c) => c[1].if_match_sha256)).toEqual([sha, undefined]);
    post.mockResolvedValueOnce({ registered: true, ignored_args: ["if_match_sha256"] });
    await expect(registerOntologyTerm(id, { ...listed, sha256: sha })).resolves.toMatchObject({ registered: true });
  });

  // Fails if a save refused while other saves of the namespace held its vocabulary past the
  // server's 5 s wait is shown at once, sent again before the wait it names, with another
  // body or more than once, or if a 503 that waits for an upgrade is sent again.
  it("sends a save a busy vocabulary refused once more after the wait it names", async () => {
    vi.useFakeTimers();
    const sha = "a".repeat(64);
    const busyVocabulary = () =>
      new ApiError({
        status: 503,
        code: "OVERLOADED",
        message: "another change to this vocabulary is being saved; retry shortly",
        detail: { retry_after_s: 1 },
      });
    post.mockRejectedValueOnce(busyVocabulary()).mockResolvedValueOnce({ registered: true, written: true });
    const once = registerOntologyTerm(id, { ...listed, sha256: sha }, { status: "accepted" });
    await vi.advanceTimersByTimeAsync(999);
    expect(post).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    await expect(once).resolves.toMatchObject({ registered: true, written: true });
    expect(post).toHaveBeenCalledTimes(2);
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
    expect(post.mock.calls[1][1].if_match_sha256).toBe(sha);

    post.mockReset();
    post.mockRejectedValueOnce(busyVocabulary()).mockRejectedValueOnce(busyVocabulary());
    const twice = expect(registerOntologyTerm(id, listed)).rejects.toMatchObject({ status: 503 });
    await vi.advanceTimersByTimeAsync(1_000);
    await twice;
    expect(post).toHaveBeenCalledTimes(2);

    post.mockReset();
    post.mockRejectedValueOnce(
      new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete", retry_after_s: 30 } }),
    );
    await expect(registerOntologyTerm(id, listed)).rejects.toMatchObject({ status: 503 });
    expect(post).toHaveBeenCalledTimes(1);
  });

  // Fails if an edit of a derived rule lands over a rule changed since it was listed, or
  // if a save a busy vocabulary refused is shown at once rather than sent once more.
  it("saves a derived rule over its listed digest, once more when the vocabulary is busy", async () => {
    vi.useFakeTimers();
    const sha256 = "a".repeat(64);
    const rule = { path: [{ relation: "fixes", direction: "out" as const, optional: false }], project: "" };
    post
      .mockRejectedValueOnce(
        new ApiError({ status: 503, code: "OVERLOADED", message: "busy", detail: { retry_after_s: 1 } }),
      )
      .mockResolvedValue({ registered: true });
    const saved = registerDerivedRule(id, "fix_scope", rule, { description: "", status: "accepted", sha256 });
    await vi.advanceTimersByTimeAsync(1_000);
    await expect(saved).resolves.toMatchObject({ registered: true });
    expect(post).toHaveBeenCalledTimes(2);
    expect(post.mock.calls[1]).toEqual(post.mock.calls[0]);
    expect(post.mock.calls[0][1]).toEqual({
      ...id,
      kind: "relation_verb",
      name: "fix_scope",
      cardinality: "",
      description: "",
      status: "accepted",
      derived: rule,
      if_match_sha256: sha256,
    });
    // A new rule has no digest to send.
    await registerDerivedRule(id, "fix_scope", rule);
    expect(post.mock.calls[2][1]).not.toHaveProperty("if_match_sha256");
  });

  it("reads who changed a term from a save's 409, and nothing from another failure", () => {
    const refused = (detail: Record<string, unknown>) =>
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "works_at changed since it was read", detail });
    const moved = {
      reason: "ontology_entry_moved",
      current_sha256: "c".repeat(64),
      changed_by: "ann@example.com",
      changed_at: "2026-05-01T12:00:00.000Z",
    };
    expect(termMoved(refused(moved))).toEqual({
      sha256: "c".repeat(64),
      changed_by: "ann@example.com",
      changed_at: "2026-05-01T12:00:00.000Z",
    });
    expect(termMoved(refused({ ...moved, reason: "ontology_changed_since_seen" }))).toBeNull();
    expect(termMoved(new Error("down"))).toBeNull();
  });

  // Fails if a seed term's change lands over a term changed since it was read, or if a
  // busy answer, which wrote nothing, ends the change.
  it("changes a seed term over its digest, as a dry run when asked, and sends it once more when busy", async () => {
    const term = { kind: "relation_verb" as const, name: "caused_by", status: "accepted" as const };
    const answer = { entry: term, previous: term, written: true, consequence: "", folds: ["causes"] };
    post.mockResolvedValueOnce(answer);
    const got = await setInherited(id, { ...term, sha256: "a".repeat(64) }, "use_for_memory_facts", { dryRun: true });
    expect(got.folds).toEqual(["causes"]);
    expect(got.entry.code_refs).toEqual([]);
    expect(post).toHaveBeenLastCalledWith("/v1/namespace.set_inherited_ontology", {
      ...id,
      kind: "relation_verb",
      name: "caused_by",
      action: "use_for_memory_facts",
      dry_run: true,
      if_match_sha256: "a".repeat(64),
    });
    vi.useFakeTimers();
    try {
      post
        .mockRejectedValueOnce(
          new ApiError({ status: 503, code: "OVERLOADED", message: "busy", detail: { retry_after_s: 1 } }),
        )
        .mockResolvedValueOnce(answer);
      const sent = setInherited(id, term, "hide");
      await vi.advanceTimersByTimeAsync(1000);
      expect((await sent).written).toBe(true);
      expect(post.mock.calls.slice(-2).map((c) => c[1].action)).toEqual(["hide", "hide"]);
      expect(post.mock.lastCall?.[1]).not.toHaveProperty("if_match_sha256");
    } finally {
      vi.useRealTimers();
    }
  });

  it("reads the verbs outside the vocabulary, and stored forms alone with no limit", async () => {
    post.mockResolvedValueOnce({
      verbs: [{ stored: "manag_by", facts: 12, memories: 9 }],
      truncated: false,
      stored_forms: {},
    });
    expect((await ontologyVerbs(id, { limit: 5 })).verbs).toHaveLength(1);
    expect(post).toHaveBeenLastCalledWith(
      "/v1/namespace.ontology_verbs",
      { ...id, limit: 5, stored_form_of: [] },
      undefined,
    );
    post.mockResolvedValueOnce({ verbs: [], truncated: false, stored_forms: { managed_by: "manag_by" } });
    expect((await ontologyVerbs(id, { storedFormOf: ["managed_by"] })).stored_forms).toEqual({
      managed_by: "manag_by",
    });
    expect(post).toHaveBeenLastCalledWith(
      "/v1/namespace.ontology_verbs",
      { ...id, limit: 0, stored_form_of: ["managed_by"] },
      undefined,
    );
  });

  it("reads code ref suggestions from the code index, each symbol once", async () => {
    post.mockResolvedValueOnce({ files: [{ path: "src/a.py" }] });
    // An overloaded method, or a property's getter and setter, is one outline row each.
    post.mockResolvedValueOnce({
      entries: [
        { qualified_name: "Billing.run" },
        { qualified_name: "Billing.total" },
        { qualified_name: "Billing.run" },
      ],
    });
    expect(await refFiles("acme", "code-ns", "src/")).toEqual(["src/a.py"]);
    expect(await refSymbols("acme", "code-ns", "src/a.py")).toEqual(["Billing.run", "Billing.total"]);
    expect(post.mock.calls.map((c) => [c[0], c[1]])).toEqual([
      ["/v1/code.files", { org: "acme", namespace: "code-ns", path_prefix: "src/", limit: 20 }],
      ["/v1/code.outline", { org: "acme", namespace: "code-ns", path: "src/a.py", kinds: expect.any(Array) }],
    ]);
  });

  // Fails if the symbol step leaves the kinds to code.outline's default, which lists no
  // interface, enum, type alias, trait or record: the types a term most often names. Fails
  // too if it drops the data-access code a term names, such as a sqlc named query.
  it("asks the outline for the type kinds a code ref names, within the op's 16", async () => {
    post.mockResolvedValueOnce({ entries: [] });
    await refSymbols("acme", "code-ns", "src/billing.ts");
    const kinds: string[] = post.mock.calls[0][1].kinds;
    expect(kinds).toEqual(expect.arrayContaining(["class", "struct", "interface", "enum", "type", "trait", "record"]));
    expect(kinds).toEqual(expect.arrayContaining(["function", "method", "table", "view", "query", "model"]));
    expect(kinds.length).toBeLessThanOrEqual(16);
    expect(new Set(kinds).size).toBe(kinds.length);
  });

  it("lists proposed schemas and bounds the record reads", async () => {
    post.mockResolvedValue({ schemas: [], rows: [], truncated: false });
    await listRecordSchemas(id);
    await queryRecords(id, "invoice");
    await recordConflicts(id, "invoice");
    expect(post.mock.calls.map((c) => [c[0], c[1]])).toEqual([
      ["/v1/memory_schema.list", { ...id, include_proposed: true, limit: 500 }],
      ["/v1/memory.record.query", { ...id, schema_name: "invoice", limit: 100 }],
      ["/v1/memory.record.conflicts", { ...id, schema_name: "invoice", limit: 100 }],
    ]);
  });

  // Fails if a time chosen in the control is left out of the query, which then reads
  // today's records, or if a query of now sends an empty time field.
  it("sends the two times of a record query only when they are chosen", async () => {
    post.mockResolvedValue({ rows: [], truncated: false });
    await queryRecords(id, "invoice", { known_as_of: "2030-01-01T09:00:00Z", as_of: "2029-06-01" });
    await queryRecords(id, "invoice", { known_as_of: null, as_of: null });
    expect(post.mock.calls.map((c) => c[1])).toEqual([
      { ...id, schema_name: "invoice", limit: 100, known_as_of: "2030-01-01T09:00:00Z", as_of: "2029-06-01" },
      { ...id, schema_name: "invoice", limit: 100 },
    ]);
  });

  it("confirms a term at the commits read, with its note", async () => {
    const answer = { confirmed: true, commits: ["3f2a9c1e0b7d55"], cleared: 1, refs: [] };
    post.mockResolvedValueOnce(answer);
    const term = { kind: "entity_type", name: "Customer" } as const;
    expect(await confirmOntology(id, term, ["3f2a9c1e0b7d"], "still the paying account")).toEqual(answer);
    expect(post).toHaveBeenCalledExactlyOnceWith("/v1/namespace.confirm_ontology", {
      ...id,
      kind: "entity_type",
      name: "Customer",
      seen_commits: ["3f2a9c1e0b7d"],
      note: "still the paying account",
    });
  });

  // Fails if a busy answer is shown at once (a check holds a repository for a few seconds
  // at a time), sent again before its wait, or sent again more than once, or if the caller
  // is not told when the wait starts and when the second request goes.
  it("sends a confirmation a check held once more after the wait it names, and throws a second busy answer", async () => {
    vi.useFakeTimers();
    const onBusy = vi.fn();
    const onRetry = vi.fn(() => expect(post).toHaveBeenCalledTimes(1));
    const term = { kind: "entity_type", name: "Customer" } as const;
    post.mockRejectedValueOnce(busy()).mockResolvedValueOnce({ confirmed: true, commits: [], cleared: 1, refs: [] });
    const once = confirmOntology(id, term, ["3f2a9c1e0b7d"], "", { onBusy, onRetry });
    await vi.advanceTimersByTimeAsync(9_000);
    expect(onBusy).toHaveBeenCalledOnce();
    expect(onRetry).not.toHaveBeenCalled();
    expect(post).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1_000);
    await expect(once).resolves.toMatchObject({ confirmed: true });
    expect(onRetry).toHaveBeenCalledOnce();
    expect(post).toHaveBeenCalledTimes(2);

    post.mockReset();
    post.mockRejectedValueOnce(busy()).mockRejectedValueOnce(busy());
    const twice = expect(confirmOntology(id, term, ["3f2a9c1e0b7d"], "")).rejects.toMatchObject({ status: 503 });
    await vi.advanceTimersByTimeAsync(10_000);
    await twice;
    expect(post).toHaveBeenCalledTimes(2);

    post.mockReset();
    post.mockRejectedValueOnce(new ApiError({ status: 409, detail: { reason: "ontology_ref_missing" } }));
    await expect(confirmOntology(id, term, ["3f2a9c1e0b7d"], "")).rejects.toMatchObject({ status: 409 });
    expect(post).toHaveBeenCalledTimes(1);
  });

  // Fails if a starter's plan or apply sends `document` or `format` beside `starter`, which the
  // ops refuse, or if the starter list sends more than the org.
  it("plans and applies a starter by name alone, and lists the starters for the org", async () => {
    const only = [{ kind: "entity_type", name: "team" }] as const;
    const digests = [{ kind: "entity_type", name: "team", sha256: "a".repeat(64) }] as const;
    post.mockResolvedValue({ starters: [] });
    await planOntology(id, { starter: "engineering@1", status: "pending", only: [...only] });
    await applyOntology(id, { starter: "engineering@1", status: "pending", only: [...only] }, [...digests]);
    expect(await listStarters("acme")).toEqual([]);
    const sent = { ...id, starter: "engineering@1", only, status: "pending" };
    expect(post.mock.calls.map((c) => [c[0], c[1]])).toStrictEqual([
      ["/v1/namespace.plan_ontology", sent],
      ["/v1/namespace.apply_ontology", { ...sent, expect: digests }],
      ["/v1/namespace.list_ontology_starters", { org: "acme" }],
    ]);
  });

  // Fails if a person who backs out during the wait has the term confirmed anyway.
  it("sends nothing more once its signal ends the wait", async () => {
    vi.useFakeTimers();
    const onRetry = vi.fn();
    const stop = new AbortController();
    post.mockRejectedValueOnce(busy());
    const term = { kind: "entity_type", name: "Customer" } as const;
    const stopped = expect(
      confirmOntology(id, term, ["3f2a9c1e0b7d"], "", { onRetry, signal: stop.signal }),
    ).rejects.toMatchObject({ name: "AbortError" });
    await vi.advanceTimersByTimeAsync(4_000);
    stop.abort();
    await stopped;
    await vi.advanceTimersByTimeAsync(10_000);
    expect(onRetry).not.toHaveBeenCalled();
    expect(post).toHaveBeenCalledTimes(1);
  });
});
