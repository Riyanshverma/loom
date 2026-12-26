/**
 * The notice of a starter's pending terms: one per starter, the namespace's own pending
 * terms alone counted, Accept all after a confirm listing them, one apply that sends
 * `keep_source` and each term still pending as accepted, the outcome handed to the page with
 * the count written, each button named by its starter, and a viewer's Accept all unavailable.
 */
import { cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { applyOntology, exportOntology, type OntologyEntry, type PlanRow, planOntology } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { axeViolations } from "../../test/axe";
import { BulkAcceptNotice, pendingByStarter } from "./BulkAcceptNotice";

vi.mock("../../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/structure")>()),
  exportOntology: vi.fn(),
  planOntology: vi.fn(),
  applyOntology: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const scope = { org: "acme", namespace: "billing" };
const SHA = "a".repeat(64);
const ENGINEERING = "starter:engineering@1";

const entry = (name: string, extra: Partial<OntologyEntry> = {}): OntologyEntry =>
  ({
    kind: "entity_type",
    name,
    status: "pending",
    origin: "namespace",
    source: ENGINEERING,
    ...extra,
  }) as OntologyEntry;
const ENTRIES = [
  entry("team"),
  entry("incident"),
  entry("service", { status: "accepted" }),
  entry("deal", { source: "file:acme/shop:ontology.yaml" }),
  entry("caused_by", { kind: "relation_verb", origin: "seed" }),
];

function show(applyReason: string | null = null, entries: OntologyEntry[] = ENTRIES) {
  const onAccepted = vi.fn();
  const onFailed = vi.fn();
  const view = render(
    <BulkAcceptNotice
      scope={scope}
      entries={entries}
      applyReason={applyReason}
      onAccepted={onAccepted}
      onFailed={onFailed}
    />,
  );
  return { onAccepted, onFailed, view };
}

/** The export holds `exported`; the plan changes each term and the apply writes `written`. */
function serves(exported: Record<string, unknown>[], written: number) {
  vi.mocked(exportOntology).mockResolvedValue({
    document: JSON.stringify({ format: "loom-ontology/1", terms: exported }),
    format: "json",
    terms: exported.length,
    partial: { code_refs_hidden: 0, unreadable: [] },
  });
  const rows: PlanRow[] = ["team", "incident"].map((name) => ({
    kind: "entity_type",
    name,
    action: "change",
    sha256: SHA,
  }));
  const plan = {
    rows,
    totals: {},
    plan_sha256: SHA,
    expect: rows.map(({ kind, name, sha256 }) => ({ kind, name, sha256 })),
  };
  vi.mocked(planOntology).mockResolvedValue(plan);
  vi.mocked(applyOntology).mockResolvedValue({ ...plan, applied: { written, skipped: [], starter: "engineering@1" } });
  return plan;
}

/** The statuses of the terms the apply sent, by name. */
function sentStatuses(): Record<string, unknown> {
  const sent = vi.mocked(applyOntology).mock.calls[0][1];
  const terms = JSON.parse(sent.document ?? "").terms as { name: string; status?: string }[];
  return Object.fromEntries(terms.map((t) => [t.name, t.status]));
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("BulkAcceptNotice", () => {
  it("counts the namespace's own pending terms from each starter", () => {
    const by = pendingByStarter([...ENTRIES, entry("account", { source: "starter:customer@1" })]);
    expect([...by].map(([starter, terms]) => [starter, terms.map((t) => t.name)])).toEqual([
      ["engineering@1", ["team", "incident"]],
      ["customer@1", ["account"]],
    ]);
  });

  it("accepts them all in one apply that keeps each term's source", async () => {
    const terms = ["team", "incident"].map((name) => ({ kind: "entity_type", name, status: "pending" }));
    const plan = serves([...terms, { kind: "entity_type", name: "service" }], 2);
    const { onAccepted, view } = show();
    expect(screen.getByText("2 terms from engineering@1 are pending.")).toBeInTheDocument();
    expect(await axeViolations(view.container)).toEqual([]);
    await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Accept 2 terms from engineering@1?",
      message: "team and incident are accepted in one change; extraction uses them within a minute.",
      confirmLabel: "Accept all 2 terms from engineering@1",
    });
    await waitFor(() => expect(onAccepted).toHaveBeenCalledWith("Accepted 2 terms from engineering@1."));
    const [, sent, expected] = vi.mocked(applyOntology).mock.calls[0];
    expect(sent.keepSource).toBe(true);
    expect(sent.only).toEqual([
      { kind: "entity_type", name: "team" },
      { kind: "entity_type", name: "incident" },
    ]);
    expect(sentStatuses()).toEqual({ team: "accepted", incident: "accepted" });
    expect(expected).toEqual(plan.expect);
  });

  // Fails when Accept all writes every listed term accepted, which undoes another admin's
  // reject made after the list was read (the export holds it retired), or counts the stale
  // notice's terms in the toast.
  it("leaves a term no longer pending as it stands and counts the terms written", async () => {
    serves(
      [
        { kind: "entity_type", name: "team", status: "pending" },
        { kind: "entity_type", name: "incident", status: "retired" },
      ],
      1,
    );
    const { onAccepted } = show();
    await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
    await waitFor(() => expect(onAccepted).toHaveBeenCalledWith("Accepted 1 term from engineering@1."));
    expect(sentStatuses()).toEqual({ team: "accepted", incident: "retired" });
  });

  // An export leaves `status` out of an accepted term.
  it("says nothing was accepted when no listed term is still pending", async () => {
    serves(
      [
        { kind: "entity_type", name: "team" },
        { kind: "entity_type", name: "incident", status: "retired" },
      ],
      0,
    );
    const { onAccepted } = show();
    await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
    await waitFor(() =>
      expect(onAccepted).toHaveBeenCalledWith(
        "Nothing to accept: no term from engineering@1 is still pending in billing.",
      ),
    );
    expect(sentStatuses()).toEqual({ team: undefined, incident: "retired" });
  });

  // Fails when the one-term button reads "Accept it", which names neither notice.
  it("names the starter on the button of a notice with one term", async () => {
    show(null, [entry("team"), entry("account", { source: "starter:customer@1" })]);
    expect(screen.getByText("1 term from engineering@1 is pending.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Accept 1 term from customer@1" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Accept 1 term from engineering@1" }));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Accept 1 term from engineering@1?",
      message: "team is accepted; extraction uses it within a minute.",
      confirmLabel: "Accept 1 term from engineering@1",
    });
  });

  // Fails when two notices with the same count each have a button named "Accept all 2".
  it("names the starter on the button of a notice with several terms", async () => {
    const customer = { source: "starter:customer@1" };
    show(null, [entry("team"), entry("incident"), entry("account", customer), entry("ticket", customer)]);
    expect(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from customer@1" }));
    expect(vi.mocked(confirmAction).mock.calls[0][0].title).toBe("Accept 2 terms from customer@1?");
  });

  it("hands a failure to the page with its starter", async () => {
    vi.mocked(exportOntology).mockRejectedValue(new Error("down"));
    const { onFailed, onAccepted } = show();
    await userEvent.click(screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" }));
    await waitFor(() => expect(onFailed).toHaveBeenCalledWith(expect.any(Error), "engineering@1"));
    expect(onAccepted).not.toHaveBeenCalled();
  });

  it("makes a viewer's Accept all unavailable with the role reason", async () => {
    show("Needs admin on billing. An admin of it can grant that.");
    const accept = screen.getByRole("button", { name: "Accept all 2 terms from engineering@1" });
    expect(accept).toHaveAttribute("aria-disabled", "true");
    expect(accept).toHaveAccessibleDescription("Needs admin on billing. An admin of it can grant that.");
    await userEvent.click(accept);
    expect(confirmAction).not.toHaveBeenCalled();
  });
});
