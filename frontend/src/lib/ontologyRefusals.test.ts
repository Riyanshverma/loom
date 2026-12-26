/**
 * The Structure page's multi-term applies: the document built from the exported terms with
 * only the action's field changed, `only`, `keep_source` and the plan's `expect` sent; a
 * refused plan sending nothing; one retry of a lease-busy apply; and each failure's toast.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { applyOntology, exportOntology, type OntologyPlan, planOntology } from "../api/structure";
import { ApiError } from "./errors";
import { applyTerms, entriesMax, fileBusySeconds, TermsRefused, termsFailure } from "./ontologyRefusals";

vi.mock("../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/structure")>()),
  exportOntology: vi.fn(),
  planOntology: vi.fn(),
  applyOntology: vi.fn(),
}));
vi.mock("./wait", () => ({ wait: vi.fn(() => Promise.resolve()) }));

const scope = { org: "acme", namespace: "billing" };
const SHA = "a".repeat(64);
const DOC = {
  format: "loom-ontology/1",
  scope,
  terms: [
    { kind: "entity_type", name: "service", status: "pending", description: "A unit." },
    { kind: "entity_type", name: "microservice", status: "pending", parent_type: "service" },
    { kind: "entity_type", name: "customer" },
  ],
};
const KEYS = [
  { kind: "entity_type" as const, name: "service" },
  { kind: "entity_type" as const, name: "microservice" },
];
const PLAN: OntologyPlan = {
  rows: KEYS.map((k) => ({ ...k, action: "change" as const, sha256: SHA })),
  totals: {},
  plan_sha256: SHA,
  expect: KEYS.map((k) => ({ ...k, sha256: SHA })),
};

function exported() {
  vi.mocked(exportOntology).mockResolvedValue({
    document: JSON.stringify(DOC),
    format: "json",
    terms: 3,
    partial: { code_refs_hidden: 0, unreadable: [] },
  });
}

afterEach(() => vi.clearAllMocks());

describe("applyTerms", () => {
  it("applies the listed terms as exported with the action's field changed, keeping their source", async () => {
    exported();
    vi.mocked(planOntology).mockResolvedValue(PLAN);
    vi.mocked(applyOntology).mockResolvedValue({ ...PLAN, applied: { written: 2, skipped: [] } });
    await applyTerms(scope, KEYS, (t) => ({ ...t, status: "accepted" }));
    const [, sent] = vi.mocked(planOntology).mock.calls[0];
    expect(JSON.parse(sent.document ?? "").terms).toEqual([
      { kind: "entity_type", name: "service", status: "accepted", description: "A unit." },
      { kind: "entity_type", name: "microservice", status: "accepted", parent_type: "service" },
    ]);
    expect(sent).toMatchObject({ format: "json", only: KEYS, keepSource: true });
    expect(vi.mocked(applyOntology).mock.calls[0]).toEqual([scope, sent, PLAN.expect]);
  });

  it("sends nothing for a plan with a refused row", async () => {
    exported();
    const refusal = { reason: "parent_type_pending", field: "parent_type", text: "Not applied: accept service first." };
    vi.mocked(planOntology).mockResolvedValue({
      ...PLAN,
      rows: [{ ...KEYS[1], action: "refused", sha256: SHA, refusal }],
    });
    const err = await applyTerms(scope, KEYS.slice(1), (t) => t).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(TermsRefused);
    expect(applyOntology).not.toHaveBeenCalled();
    expect(termsFailure(err, "billing")).toBe("Not applied: accept service first.");
  });

  it("sends a lease-busy apply once more", async () => {
    exported();
    vi.mocked(planOntology).mockResolvedValue(PLAN);
    vi.mocked(applyOntology)
      .mockRejectedValueOnce(new ApiError({ status: 503, code: "OVERLOADED", detail: {} }))
      .mockResolvedValueOnce({ ...PLAN, applied: { written: 2, skipped: [] } });
    await applyTerms(scope, KEYS, (t) => t);
    expect(applyOntology).toHaveBeenCalledTimes(2);
  });

  it("sends an apply refused for another reason once", async () => {
    exported();
    vi.mocked(planOntology).mockResolvedValue(PLAN);
    const rollout = new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete" } });
    vi.mocked(applyOntology).mockRejectedValueOnce(rollout);
    expect(await applyTerms(scope, KEYS, (t) => t).catch((e: unknown) => e)).toBe(rollout);
    expect(applyOntology).toHaveBeenCalledTimes(1);
    expect(termsFailure(rollout, "billing")).toBeNull();
  });
});

describe("termsFailure", () => {
  it("words each failure an in-memory apply meets, and leaves the others to toastError", () => {
    const moved = { ...KEYS[0], action: "conflict", cause: "changed_since_preview", sha256: SHA };
    const refused = new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } });
    expect(termsFailure(refused, "billing")).toBe(
      "service changed after this list was read; try again on the updated row.",
    );
    const limited = new ApiError({ status: 429, code: "RATE_LIMITED", detail: { retry_after_s: 4 } });
    expect(termsFailure(limited, "billing")).toBe(
      "Too many vocabulary changes in billing right now; try again in 4 s. Nothing was changed.",
    );
    expect(fileBusySeconds(new ApiError({ status: 503, detail: { reason: "parse_busy", retry_after_s: 2 } }))).toBe(2);
    expect(termsFailure(new ApiError({ status: 503, code: "OVERLOADED", detail: {} }), "billing")).toBe(
      "Another change to billing's vocabulary is being saved; try again shortly. Nothing was changed.",
    );
    const full = new ApiError({ status: 422, detail: { reason: "ontology_entries_max", count: 5000 } });
    expect(termsFailure(full, "billing")).toBe(
      "billing holds 5,000 live terms, the limit; retire terms first, or ask an operator to raise the limit.",
    );
    expect(termsFailure(new ApiError({ status: 500 }), "billing")).toBeNull();
  });
});

describe("entriesMax", () => {
  it("words a write past the live terms, and leaves a file's count of new code refs to the server", () => {
    const full = new ApiError({ status: 422, detail: { reason: "ontology_entries_max", count: 5000, limit: 5000 } });
    expect(entriesMax(full, "billing")).toBe(
      "billing holds 5,000 live terms, the limit; retire terms first, or ask an operator to raise the limit.",
    );
    const refs = new ApiError({
      status: 422,
      detail: { reason: "ontology_entries_max", field: "code_refs", count: 6000, limit: 5000 },
    });
    expect(entriesMax(refs, "billing")).toBeNull();
    expect(termsFailure(refs, "billing")).toBeNull();
    expect(entriesMax(new ApiError({ status: 422, detail: { reason: "alias_taken" } }), "billing")).toBeNull();
  });
});
