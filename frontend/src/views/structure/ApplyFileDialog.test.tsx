/**
 * Settings → Structure → More → Apply file: the file planned as uploaded, the review
 * table's rows and chips, a conflict's cause line, a conflict's choice and a change's Keep
 * Loom's sent with Apply,
 * the primary held back by conflicts and refused rows, Skip refused, the first-types and
 * types warnings leaving refused rows out, a document fault shown at its line in the file
 * or the earlier version that holds it, a busy plan
 * tried once more, a lease-busy apply sent once more, Prune cleared by Create only, a term
 * changed after the preview applied with Loom's digest of it now, an earlier version in
 * another format refused or dropped when the file changes format, a term refused only when
 * applied shown to be skipped, the sentence for a file that changes nothing, a viewer's
 * preview, and the status line's sentence.
 */
import { cleanup, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { applyOntology, type OntologyPlan, type PlanRow, planOntology } from "../../api/structure";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { ApplyFileDialog } from "./ApplyFileDialog";
import { appliedWords, planSummary } from "./ReviewTable";

vi.mock("../../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/structure")>()),
  planOntology: vi.fn(),
  applyOntology: vi.fn(),
}));
vi.mock("../../lib/wait", () => ({ wait: vi.fn(() => Promise.resolve()) }));

const scope = { org: "acme", namespace: "billing" };
const DOCUMENT = "format: loom-ontology/1\nterms:\n  - kind: entity_type\n    name: invoice\n";
const SHA = "a".repeat(64);

const row = (name: string, action: PlanRow["action"], extra: Partial<PlanRow> = {}): PlanRow => ({
  kind: "entity_type",
  name,
  action,
  sha256: SHA,
  ...extra,
});
const ADD = row("invoice", "add", { consequence: "Extraction offers it within a minute.", type_delta: 1 });
const CHANGE = row("customer", "change", {
  consequence: "Applies the file's usage notes.",
  by: "ann",
  at: "2026-05-01T12:00:00Z",
  fields: [{ field: "usage_notes", loom: null, file: "Excludes test accounts." }],
});
const CONFLICT = row("deal", "conflict", {
  cause: "changed_in_loom",
  by: "ann",
  at: "2026-05-01T12:00:00Z",
  consequence: "Choose Loom's or the file's description.",
  fields: [{ field: "description", base: "A", loom: "B", file: "C", conflict: true }],
});
const REFUSED = row("incident", "refused", {
  refusal: { reason: "alias_taken", field: "aliases", text: "Not applied: its alias outage is taken." },
});
const SAME = row("owns", "same");

function plan(rows: PlanRow[], extra: Partial<OntologyPlan> = {}): OntologyPlan {
  return {
    rows,
    totals: {},
    plan_sha256: SHA,
    expect: rows.filter((r) => r.action !== "same").map((r) => ({ kind: r.kind, name: r.name, sha256: r.sha256 })),
    types_accepted: 3,
    offered_per_input: 20,
    ...extra,
  };
}

function show(applyReason: string | null = null) {
  const onApplied = vi.fn();
  const onClose = vi.fn();
  const view = render(
    <ApplyFileDialog scope={scope} applyReason={applyReason} onApplied={onApplied} onClose={onClose} />,
  );
  return { onApplied, onClose, view };
}

async function upload(name = "ontology.yaml", text = DOCUMENT) {
  const input = screen.getByLabelText("loom-ontology/1 file", { selector: "input" });
  await userEvent.upload(input, new File([text], name));
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ApplyFileDialog", () => {
  it("plans the uploaded file and lists the rows an apply changes, with the plan's counts", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD, CHANGE, SAME]));
    const { view } = show();
    await upload();
    await screen.findByRole("table");
    expect(vi.mocked(planOntology).mock.calls[0]).toEqual([
      scope,
      { document: DOCUMENT, format: "yaml", base: undefined, mode: "create_update", prune: false, retarget: false },
    ]);
    expect(screen.getByRole("status", { name: "" }).textContent).toContain("Add 1 · Change 1 · Refused 0 · 1 same");
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows.map((r) => r.getAttribute("data-row"))).toEqual(["entity_type/invoice", "entity_type/customer"]);
    expect(within(rows[1]).getByText(/Loom: none/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply 2 changes" })).toBeInTheDocument();
    expect(await axeViolations(view.container)).toEqual([]);
  });

  it("sends a JSON file as JSON and says nothing changes when every term matches", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([SAME]));
    show();
    await upload("ontology.json", "{}");
    await screen.findByText("Nothing to change: every term in the file matches billing.");
    expect(vi.mocked(planOntology).mock.calls[0][1].format).toBe("json");
    expect(screen.queryByRole("button", { name: /^Apply/ })).toBeNull();
  });

  // Fails if terms only Loom holds keep the table, empty under its default filter, in place
  // of the sentence that says the file changes nothing.
  it("says nothing changes when every term in the file matches and Loom holds others", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([SAME, row("legacy", "untouched"), row("old", "untouched")]));
    show();
    await upload();
    expect(await screen.findByText("Nothing to change: every term in the file matches billing.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Apply/ })).toBeNull();
  });

  it("holds Apply back until each conflict is resolved, then sends the choice and the plan's expect", async () => {
    const p = plan([CONFLICT, CHANGE]);
    vi.mocked(planOntology).mockResolvedValue(p);
    vi.mocked(applyOntology).mockResolvedValue({ ...p, applied: { written: 2, skipped: [] } });
    const { onApplied, onClose } = show();
    await upload();
    const apply = await screen.findByRole("button", { name: "Apply 2 changes" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(apply);
    expect(applyOntology).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "1 conflict to resolve: show it" }));
    const group = screen.getByRole("radiogroup", { name: "deal: description" });
    expect(group).toHaveAccessibleDescription("Applies to every listed field.");
    await userEvent.click(within(group).getByRole("radio", { name: "Use the file's" }));
    await userEvent.click(apply);
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const [, sent, expect_] = vi.mocked(applyOntology).mock.calls[0];
    expect(sent.takeFile).toEqual([{ kind: "entity_type", name: "deal" }]);
    expect(sent.keepLoom).toEqual([]);
    expect(sent.onRefusal).toBe("stop");
    expect(expect_).toEqual(p.expect);
    expect(onApplied).toHaveBeenCalledWith("Applied 2 changes.");
  });

  it("names a conflict's fields and, for a term with no author, someone as who changed it", async () => {
    const fields = [
      { field: "description", base: "A", loom: "B", file: "C", conflict: true },
      { field: "aliases", base: [], loom: ["x"], file: ["y"], conflict: true },
      { field: "usage_notes", loom: "n", file: "m" },
    ];
    const conflict = row("deal", "conflict", { cause: "changed_in_loom", at: "2026-05-01T12:00:00Z", fields });
    vi.mocked(planOntology).mockResolvedValue(plan([conflict]));
    show();
    await upload();
    expect(
      await screen.findByText(/^description and aliases changed in Loom by someone .+, and this file changes it too$/),
    ).toBeInTheDocument();
    expect(screen.getByRole("radiogroup", { name: "deal: description and aliases" })).toBeInTheDocument();
  });

  it("keeps Loom's values of a change with no base when asked", async () => {
    const p = plan([CHANGE, ADD]);
    vi.mocked(planOntology).mockResolvedValue(p);
    vi.mocked(applyOntology).mockResolvedValue({ ...p, applied: { written: 1, skipped: [] } });
    const { onClose } = show();
    await upload();
    expect(await screen.findByText(/Last changed in Loom by ann/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("checkbox", { name: "Keep Loom's customer" }));
    await userEvent.click(screen.getByRole("button", { name: "Apply 1 change" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(vi.mocked(applyOntology).mock.calls[0][1].keepLoom).toEqual([{ kind: "entity_type", name: "customer" }]);
  });

  it("skips refused terms only when asked, and says which", async () => {
    const p = plan([REFUSED, ADD]);
    vi.mocked(planOntology).mockResolvedValue(p);
    const skipped = { kind: "entity_type" as const, name: "incident" };
    vi.mocked(applyOntology).mockResolvedValue({ ...p, applied: { written: 1, skipped: [skipped] } });
    const { onApplied } = show();
    await upload();
    expect(await screen.findByRole("button", { name: "1 refused: show it" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Apply 1 change" })).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(screen.getByRole("button", { name: "Skip refused and apply" }));
    await waitFor(() => expect(onApplied).toHaveBeenCalledWith("Applied 1; skipped 1 refused: incident."));
    expect(vi.mocked(applyOntology).mock.calls[0][1].onRefusal).toBe("skip");
  });

  it("shows the first-types line and warns when accepted types pass what extraction offers", async () => {
    const types = Array.from({ length: 18 }, (_, i) => row(`t${i}`, "add", { type_delta: 1 }));
    vi.mocked(planOntology).mockResolvedValue(
      plan(types, { types_accepted: 3, first_types: "billing has no entity types yet." }),
    );
    show();
    await upload();
    expect(await screen.findByText("billing has no entity types yet.")).toBeInTheDocument();
    expect(
      screen.getByText(
        "After this, billing accepts 21 types; extraction offers 20 per input, those the input names first.",
      ),
    ).toBeInTheDocument();
  });

  it("leaves a refused new type out of the first-types line and the types count", async () => {
    const refusedType = { ...REFUSED, type_delta: 1 };
    const types = Array.from({ length: 17 }, (_, i) => row(`t${i}`, "add", { type_delta: 1 }));
    vi.mocked(planOntology).mockResolvedValue(plan([refusedType], { types_accepted: 0, first_types: "First." }));
    show();
    await upload();
    await screen.findByRole("table");
    expect(screen.queryByText("First.")).toBeNull();
    cleanup();
    vi.mocked(planOntology).mockResolvedValue(plan([...types, refusedType], { types_accepted: 3 }));
    show();
    await upload();
    await screen.findByRole("table");
    // 3 + 17 is what extraction offers: the refused 21st is never written
    expect(screen.queryByText(/After this, billing accepts/)).toBeNull();
  });

  it("shows a document fault at its line in the uploaded text", async () => {
    const text = "format: loom-ontology/1\nterms:\n  - kind: entity_type\n    name: true\n";
    vi.mocked(planOntology).mockRejectedValue(
      new ApiError({
        status: 422,
        message: "Not applied: line 4: name must be a name, got a boolean",
        detail: { reason: "document_invalid", line: 4 },
      }),
    );
    show();
    await upload("ontology.yaml", text);
    expect(await screen.findByText("Not applied: line 4: name must be a name, got a boolean")).toBeInTheDocument();
    const lines = screen.getByRole("list", { name: "ontology.yaml" });
    const marked = within(lines)
      .getAllByRole("listitem")
      .find((li) => li.getAttribute("aria-current") === "location");
    expect(marked?.id).toBe("source-line-4");
    expect(marked?.textContent).toContain("name: true");
  });

  it("shows a fault in the earlier version at its line in that version's text", async () => {
    const base = "format: loom-ontology/1\nterms:\n  - kind: entity_type\n    colour: red\n";
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          message: "Not applied: the base, line 4: colour is not a key of a term",
          detail: { reason: "document_invalid", line: 4, document: "base" },
        }),
      );
    show();
    await upload();
    await screen.findByRole("table");
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(input, new File([base], "base.yaml"));
    expect(await screen.findByText("Not applied: the base, line 4: colour is not a key of a term")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "ontology.yaml" })).toBeNull();
    const marked = within(screen.getByRole("list", { name: "base.yaml" }))
      .getAllByRole("listitem")
      .find((li) => li.getAttribute("aria-current") === "location");
    expect(marked?.textContent).toContain("colour: red");
  });

  it("drops the earlier version when the file is picked again in the other format", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    show();
    await upload();
    await screen.findByRole("table");
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(input, new File([DOCUMENT], "base.yaml"));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("button", { name: "Compared with base.yaml" })).toBeInTheDocument();
    await upload("ontology.yml", DOCUMENT);
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    expect(vi.mocked(planOntology).mock.calls[2][1]).toMatchObject({ format: "yaml", base: DOCUMENT });
    await upload("ontology.json", "{}");
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(4));
    expect(vi.mocked(planOntology).mock.calls[3][1]).toMatchObject({ format: "json", base: undefined });
    expect(screen.getByRole("button", { name: "Compare with an earlier version of the file" })).toBeInTheDocument();
  });

  it("tries a busy plan once more after the server's wait, then says so", async () => {
    const busy = new ApiError({ status: 429, code: "RATE_LIMITED", detail: { retry_after_s: 3 } });
    vi.mocked(planOntology)
      .mockRejectedValueOnce(busy)
      .mockResolvedValueOnce(plan([ADD]));
    show();
    await upload();
    await screen.findByRole("table");
    expect(planOntology).toHaveBeenCalledTimes(2);
    cleanup();
    vi.mocked(planOntology).mockReset().mockRejectedValue(busy);
    show();
    await upload();
    expect(await screen.findByText("Too many file checks in billing right now; try again in 3 s")).toBeInTheDocument();
    expect(planOntology).toHaveBeenCalledTimes(2);
  });

  it("sends a lease-busy apply once more after 1 s, then says another save holds the vocabulary", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    const busy = new ApiError({ status: 503, code: "OVERLOADED", detail: {} });
    vi.mocked(applyOntology).mockRejectedValue(busy);
    show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 1 change" }));
    expect(
      await screen.findByText(
        "Another change to billing's vocabulary is being saved; try again shortly. Nothing was changed.",
      ),
    ).toBeInTheDocument();
    expect(applyOntology).toHaveBeenCalledTimes(2);
  });

  it("clears Prune when Mode turns to create only, which never retires a term", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    show();
    await upload();
    await screen.findByRole("table");
    const prune = screen.getByRole("checkbox", { name: "Also retire terms not in the file" });
    await userEvent.click(prune);
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
    await userEvent.click(screen.getByRole("radio", { name: "Create only: never change a term Loom holds" }));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    expect(vi.mocked(planOntology).mock.calls[2][1]).toMatchObject({ mode: "create_only", prune: false });
    expect(prune).not.toBeChecked();
  });

  it("re-renders the rows of a term changed after the preview and focuses its conflict", async () => {
    const p = plan([CHANGE]);
    vi.mocked(planOntology).mockResolvedValue(p);
    const moved = { ...CHANGE, action: "conflict" as const, cause: "changed_since_preview" };
    vi.mocked(applyOntology).mockRejectedValue(
      new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }),
    );
    show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 1 change" }));
    expect(await screen.findByText(/1 term changed in Loom after this preview/)).toBeInTheDocument();
    expect(screen.getByText(/Changed in Loom by ann .*, after this preview/)).toBeInTheDocument();
    expect(screen.getByRole("radiogroup", { name: "customer: usage_notes" })).toBeInTheDocument();
  });

  it("drops the moved terms' sentence once a new plan or a new apply replaces the refused one", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([CHANGE]));
    const moved = { ...CHANGE, action: "conflict" as const, cause: "changed_since_preview" };
    vi.mocked(applyOntology)
      .mockRejectedValueOnce(new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }))
      .mockRejectedValueOnce(new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }))
      .mockRejectedValueOnce(new ApiError({ status: 500, detail: {} }));
    show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 1 change" }));
    expect(await screen.findByText(/1 term changed in Loom after this preview/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("radio", { name: "Create only: never change a term Loom holds" }));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(2));
    expect(screen.queryByText(/changed in Loom after this preview/)).not.toBeInTheDocument();
    // refused again, then an apply that fails another way says nothing of moved terms
    await userEvent.click(screen.getByRole("radio", { name: "Create and update" }));
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    await userEvent.click(await screen.findByRole("button", { name: "Apply 1 change" }));
    expect(await screen.findByText(/1 term changed in Loom after this preview/)).toBeInTheDocument();
    await userEvent.click(
      within(screen.getByRole("radiogroup", { name: "customer: usage_notes" })).getByRole("radio", {
        name: "Use the file's",
      }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Apply 1 change" }));
    await waitFor(() => expect(applyOntology).toHaveBeenCalledTimes(3));
    expect(screen.queryByText(/changed in Loom after this preview/)).not.toBeInTheDocument();
  });

  it("keeps every row through a refusal and applies a moved term as chosen, with Loom's digest of it now", async () => {
    const p = plan([CHANGE, ADD]);
    vi.mocked(planOntology).mockResolvedValue(p);
    const now = "b".repeat(64);
    const moved = { ...CHANGE, action: "conflict" as const, cause: "changed_since_preview", sha256: now };
    vi.mocked(applyOntology)
      .mockRejectedValueOnce(new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }))
      .mockResolvedValueOnce({ ...p, applied: { written: 2, skipped: [] } });
    const { onClose } = show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 2 changes" }));
    const group = await screen.findByRole("radiogroup", { name: "customer: usage_notes" });
    // invoice, which the refusal did not name, is still written
    const apply = screen.getByRole("button", { name: "Apply 2 changes" });
    expect(apply).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(within(group).getByRole("radio", { name: "Use the file's" }));
    await userEvent.click(apply);
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    const [, sent, expected] = vi.mocked(applyOntology).mock.calls[1];
    expect(sent.takeFile).toEqual([{ kind: "entity_type", name: "customer" }]);
    expect(expected).toEqual([
      { kind: "entity_type", name: "invoice", sha256: SHA },
      { kind: "entity_type", name: "customer", sha256: now },
    ]);
  });

  // Fails if an apply refused for a term the preview passed shows the server's words and
  // leaves the preview's rows, so Apply meets the same refusal again.
  it("puts a term refused only when applied into the table, to be shown or skipped", async () => {
    const p = plan([ADD, CHANGE]);
    vi.mocked(planOntology).mockResolvedValue(p);
    const refused = row("invoice", "refused", {
      refusal: { reason: "alias_taken", field: "aliases", text: "Not applied: its alias bill is taken." },
    });
    vi.mocked(applyOntology)
      .mockRejectedValueOnce(new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [refused] } }))
      .mockResolvedValueOnce({ ...p, applied: { written: 1, skipped: [{ kind: "entity_type", name: "invoice" }] } });
    const { onClose } = show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "Apply 2 changes" }));
    await userEvent.click(await screen.findByRole("button", { name: "1 refused: show it" }));
    expect(screen.getByText("Not applied: its alias bill is taken.")).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "" }).textContent).toContain("Change 1 · Refused 1");
    expect(screen.queryByText(/changed in Loom after this preview/)).toBeNull();
    expect(screen.queryByText("Could not apply the file.")).toBeNull();
    expect(screen.getByRole("button", { name: "Apply 1 change" })).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(screen.getByRole("button", { name: "Skip refused and apply" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(vi.mocked(applyOntology).mock.calls[1][1].onRefusal).toBe("skip");
  });

  it("asks again for a conflict chosen before its term changed in Loom", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([CONFLICT]));
    const moved = { ...CONFLICT, cause: "changed_since_preview", sha256: "b".repeat(64) };
    vi.mocked(applyOntology).mockRejectedValue(
      new ApiError({ status: 422, detail: { reason: "plan_refused", rows: [moved] } }),
    );
    show();
    await upload();
    await userEvent.click(await screen.findByRole("button", { name: "1 conflict to resolve: show it" }));
    const file = screen.getByRole("radio", { name: "Use the file's" });
    await userEvent.click(file);
    await userEvent.click(screen.getByRole("button", { name: "Apply 1 change" }));
    expect(await screen.findByText(/1 term changed in Loom after this preview/)).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Use the file's" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Apply 1 change" })).toHaveAttribute("aria-disabled", "true");
  });

  it("refuses an earlier version past 2 MiB in its own words, before another plan", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    show();
    await upload();
    await screen.findByRole("table");
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    await userEvent.upload(input, new File(["#".repeat(2 * 1024 * 1024 + 1)], "base.yaml"));
    expect(
      await screen.findByText(
        "base.yaml is 2.1 MiB; the limit is 2 MiB. Pick an earlier version that holds only the terms the file holds.",
      ),
    ).toBeInTheDocument();
    expect(planOntology).toHaveBeenCalledTimes(1);
  });

  it("refuses an earlier version in another format than the file, before any plan", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    show();
    await upload();
    await screen.findByRole("table");
    const input = screen.getByLabelText("Compare with an earlier version of the file", { selector: "input" });
    expect(input).toHaveAttribute("accept", ".yaml,.yml,application/yaml,text/yaml");
    // a picker that lists every file still lets one of the other format through
    await userEvent.setup({ applyAccept: false }).upload(input, new File(["{}"], "base.json"));
    expect(
      await screen.findByText("base.json is JSON, and the file is YAML: pick the earlier version in YAML."),
    ).toBeInTheDocument();
    expect(planOntology).toHaveBeenCalledTimes(1);
  });

  it("refuses a file past 2 MiB before any plan, its size rounded up", async () => {
    show();
    await upload("ontology.yaml", "#".repeat(2 * 1024 * 1024 + 1));
    // one byte past the limit never reads as the limit
    expect(
      await screen.findByText(
        "ontology.yaml is 2.1 MiB; the limit is 2 MiB. Split it into parts and apply each without retiring terms not in the file, or each with its own earlier version.",
      ),
    ).toBeInTheDocument();
    expect(planOntology).not.toHaveBeenCalled();
  });

  it("lets a viewer preview, with Apply unavailable and why", async () => {
    vi.mocked(planOntology).mockResolvedValue(plan([ADD]));
    show("Needs admin on billing. An admin of it can grant that.");
    await upload();
    const apply = await screen.findByRole("button", { name: "Apply 1 change" });
    await userEvent.click(apply);
    expect(applyOntology).not.toHaveBeenCalled();
  });

  it("asks before a prune retires terms, and unticks it on cancel", async () => {
    vi.mocked(planOntology)
      .mockResolvedValueOnce(plan([ADD]))
      .mockResolvedValueOnce(plan([ADD, row("deal", "retire")]))
      .mockResolvedValueOnce(plan([ADD]));
    const confirm = vi.spyOn(await import("../../components/ConfirmDialog"), "confirmAction").mockResolvedValue(false);
    show();
    await upload();
    await screen.findByRole("table");
    await userEvent.click(screen.getByRole("checkbox", { name: "Also retire terms not in the file" }));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    expect(confirm.mock.calls[0][0].title).toBe("Retire 1 term not in the file?");
    expect(confirm.mock.calls[0][0].message).toContain("With no earlier version to compare with");
    await waitFor(() => expect(planOntology).toHaveBeenCalledTimes(3));
    expect(vi.mocked(planOntology).mock.calls[1][1].prune).toBe(true);
    expect(vi.mocked(planOntology).mock.calls[2][1].prune).toBe(false);
  });
});

describe("planSummary and appliedWords", () => {
  it("count every action and say what an apply changed", () => {
    expect(planSummary(plan([REFUSED, ADD, SAME, SAME]))).toBe("Add 1 · Refused 1 · 2 same");
    const notes = { field: "usage_notes", result: "x" };
    expect(
      appliedWords({ rows: [ADD, { ...CHANGE, fields: [notes] }], applied: { written: 2, skipped: [] } }, "billing"),
    ).toBe(
      "Applied 2 changes. Extraction uses the new terms within a minute; 1 term with usage notes reaches agents in new sessions.",
    );
    expect(appliedWords({ rows: [SAME], applied: { written: 0, skipped: [] } }, "billing")).toBe(
      "Nothing to change: every term in the file matches billing.",
    );
    const pending = { ...ADD, fields: [{ field: "status", result: "pending" }] };
    expect(appliedWords({ rows: [pending], applied: { written: 1, skipped: [] } }, "billing")).toBe(
      "Applied 1 change.",
    );
  });
});
