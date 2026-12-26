/**
 * Settings → Structure → a term's dialog: a save sends the stored description, cardinality
 * and status with the fields the person changed, a refusal shows on its field in words built
 * from its detail, a code ref field suggests without judging, Add term refuses a name
 * already used, and the line an agent reads is rendered from the form as it stands.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  RELATION_DEFAULTS,
  listOntologyNames,
  ontologyVerbs,
  previewOntologyEntry,
  refFiles,
  refSymbols,
  registerOntologyTerm,
  setInherited,
  type EntitySpec,
  type OntologyEntry,
  type OntologyRef,
  type TryPreview,
  type VocabularyDelivery,
} from "../api/structure";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { ROLLOUT_LINE } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { NotAppliedError } from "../lib/notApplied";
import { axeViolations } from "../test/axe";
import { codeRepoFixture } from "../test/codeRepos";
import { must } from "../test/must";
import { TermDialog } from "./TermDialog";

vi.mock("../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api/structure")>()),
  registerOntologyTerm: vi.fn(),
  listOntologyNames: vi.fn(),
  previewOntologyEntry: vi.fn(),
  refFiles: vi.fn(),
  refSymbols: vi.fn(),
  setInherited: vi.fn(),
  ontologyVerbs: vi.fn(),
}));
vi.mock("../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/sharedReads")>()),
  sharedCodeRepos: vi.fn(async () => [
    { ...codeRepoFixture, org: "acme", namespace: "code-app", primary_namespace: "code-app", readable: true },
  ]),
}));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));

const scope = { org: "acme", namespace: "team" };

/** A listed term with every field at its default. */
function term(kind: OntologyEntry["kind"], name: string, extra: Partial<OntologyEntry> = {}): OntologyEntry {
  return {
    kind,
    name,
    status: "accepted",
    description: "",
    cardinality: "",
    created_by: "ana@acme.com",
    updated_at: "2026-11-02T10:00:00Z",
    aliases: [],
    usage_notes: "",
    code_refs: [],
    code_refs_declared: [],
    code_refs_hidden: 0,
    code_refs_unread: false,
    transitive: false,
    rejected: false,
    reserved: false,
    shadowed: false,
    ...extra,
  };
}

const seedFixes = term("relation_verb", "fixes", {
  ...RELATION_DEFAULTS,
  description: "A change that fixes an issue.",
  origin: "seed",
  inverse: "fixed_by",
  from_types: ["item"],
  to_types: ["item"],
  created_by: "",
  updated_at: "1970-01-01T00:00:00Z",
  sha256: "absent",
  memory_facts: false,
});

/** Opens the select named `label` and picks `option` from its list. */
async function choose(label: string, option: string) {
  await userEvent.click(screen.getByLabelText(label));
  const list = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
  await userEvent.click(within(list).getByText(option));
}

function open(
  entry: OntologyEntry | null,
  entries: OntologyEntry[] = [],
  delivery: VocabularyDelivery | null = null,
  verb: string | null = null,
) {
  const props = { onClose: vi.fn(), onSaved: vi.fn(), onOpenOther: vi.fn(), onSubtypes: vi.fn() };
  render(<TermDialog scope={scope} entry={entry} entries={entries} delivery={delivery} verb={verb} {...props} />);
  return props;
}

/** Code ref field `n`: its suggestion list carries the same name. */
const refField = (n: number) => screen.getByRole("combobox", { name: `Code ref ${n}` });
const save = () => userEvent.click(screen.getByRole("button", { name: "Save" }));
/** The changes the one save sent. */
const sent = () => vi.mocked(registerOntologyTerm).mock.calls[0][2];
const refused = (detail: Record<string, unknown>) =>
  new ApiError({ status: 422, code: "VALIDATION_ERROR", message: "refused", detail });

/** A line the server rendered for a term, delivered and with no code refs unless given. */
const line = (extra: Partial<TryPreview> = {}): { preview: TryPreview; budget_tokens: number } => ({
  preview: {
    line: "- Customer (entity type): A paying account.",
    tokens: 12,
    code: "none",
    file_line: "",
    file_tokens: 0,
    delivered: true,
    why: "",
    code_only: false,
    code_refs: [],
    code_refs_declared: [],
    ...extra,
  },
  budget_tokens: 250,
});

beforeEach(() => {
  vi.mocked(registerOntologyTerm).mockResolvedValue({ registered: true });
  vi.mocked(listOntologyNames).mockResolvedValue([]);
  vi.mocked(previewOntologyEntry).mockResolvedValue(line());
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("TermDialog", () => {
  it("adds an entity type with what agents see, the focus on its name first", async () => {
    const { onClose, onSaved } = open(null);
    expect(screen.getByRole("dialog", { name: "Add term" })).toBeInTheDocument();
    expect(screen.getByLabelText("Name")).toHaveFocus();
    expect(screen.getByLabelText("Kind")).toHaveTextContent("Entity type");
    expect(
      screen.getByText(
        "Other names for this type, separated by commas; delivery, extraction and filters accept them. At most 16.",
      ),
    ).toBeInTheDocument();
    // An entity type has no graph rules.
    expect(screen.queryByRole("heading", { name: "Graph rules" })).toBeNull();
    await userEvent.type(screen.getByLabelText("Name"), "Customer");
    await userEvent.type(screen.getByLabelText("Description"), "A paying account.");
    await userEvent.type(screen.getByLabelText("Usage notes"), "Revenue is in cents.");
    await userEvent.type(screen.getByLabelText("Aliases"), "client, account holder,");
    await save();
    await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
    // Added only while no term has the name.
    expect(vi.mocked(registerOntologyTerm).mock.calls[0][1]).toMatchObject({
      kind: "entity_type",
      name: "Customer",
      sha256: "absent",
    });
    expect(sent()).toEqual({
      description: "A paying account.",
      cardinality: "",
      status: "accepted",
      usage_notes: "Revenue is in cents.",
      aliases: ["client", "account holder"],
    });
    expect(toast).toHaveBeenCalledWith("Saved Customer.", "ok");
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("sends every field of a new relation", async () => {
    open(null);
    await choose("Kind", "Relation");
    expect(screen.getByRole("heading", { name: "Graph rules" })).toBeInTheDocument();
    expect(
      screen.getByText("Upstream spellings stored under this name, separated by commas. At most 16."),
    ).toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Name"), "depends_on");
    await userEvent.type(screen.getByLabelText("Inverse"), "needed_by");
    await userEvent.type(screen.getByLabelText("From types"), "item:change");
    await userEvent.type(screen.getByLabelText("To types"), "item:change, item:issue");
    await choose("Direction from", "item:change");
    await choose("Direction to", "item:issue");
    await choose("Authority", "Always a lead");
    await choose("Cardinality", "Many");
    await userEvent.click(screen.getByRole("checkbox", { name: "Transitive" }));
    expect(screen.getByRole("checkbox", { name: "Transitive" })).toHaveAccessibleDescription(
      "A depends_on B and B depends_on C imply A depends_on C",
    );
    await userEvent.type(screen.getByLabelText("Aliases"), "requires");
    await userEvent.click(screen.getByRole("button", { name: "Add attribute" }));
    await userEvent.type(screen.getByLabelText("Attribute 1 name"), "reason");
    await choose("Attribute 1 type", "enum");
    await userEvent.type(screen.getByLabelText("Attribute 1 values"), "build, runtime");
    await userEvent.click(screen.getByRole("checkbox", { name: "Required" }));
    await save();
    await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
    expect(vi.mocked(registerOntologyTerm).mock.calls[0][1]).toMatchObject({
      kind: "relation_verb",
      name: "depends_on",
    });
    expect(sent()).toEqual({
      description: "",
      cardinality: "many",
      status: "accepted",
      transitive: true,
      inverse: "needed_by",
      direction: "item:change->item:issue",
      authority_class: "lead",
      from_types: ["item:change"],
      to_types: ["item:change", "item:issue"],
      attributes: [{ name: "reason", type: "enum", enum: ["build", "runtime"], required: true }],
      aliases: ["requires"],
    });
  });

  it("offers an attribute no aliases and no graph rules", async () => {
    open(term("attribute", "employer", { cardinality: "one" }));
    expect(screen.getByRole("dialog", { name: "Attribute employer" })).toBeInTheDocument();
    expect(screen.queryByLabelText("Aliases")).toBeNull();
    expect(screen.queryByRole("heading", { name: "Graph rules" })).toBeNull();
    expect(screen.queryByLabelText("Kind")).toBeNull();
    // The name of a term is fixed once registered.
    expect(screen.queryByLabelText("Name")).toBeNull();
  });

  it("counts the description, marks what agents read past 160, and refuses one past 4000", async () => {
    open(term("entity_type", "Customer"));
    const description = screen.getByLabelText("Description");
    expect(description).toHaveFocus();
    expect(description).toHaveAccessibleDescription(
      "Agents read the first 160 characters; put operational detail in Usage notes. 0 / 4000",
    );
    fireEvent.change(description, { target: { value: "a".repeat(161) } });
    expect(screen.getByText("161 / 4000 · agents read 160")).toBeInTheDocument();
    fireEvent.change(description, { target: { value: "a".repeat(4001) } });
    expect(description).toHaveAccessibleDescription(
      expect.stringContaining("At most 4000 characters; this one has 4001."),
    );
    const button = screen.getByRole("button", { name: "Save" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    await save();
    expect(registerOntologyTerm).not.toHaveBeenCalled();
  });

  it("sends back a stored description past 4000 that the person left as it was", async () => {
    open(term("entity_type", "Customer", { description: "a".repeat(4100) }));
    await userEvent.type(screen.getByLabelText("Usage notes"), "x");
    await save();
    await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
    expect(sent()).toMatchObject({ description: "a".repeat(4100), usage_notes: "x" });
  });

  // Fails if the counter speaks at every keystroke, or never.
  it("announces the notes counter only at 50 left, 10 left and the limit", async () => {
    open(term("entity_type", "Customer"));
    const notes = screen.getByLabelText("Usage notes");
    const region = must(
      screen.getByRole("dialog").querySelector('.sr-only[aria-live="polite"]'),
      "the notes counter's live region",
    );
    const said = async (n: number, words: string) => {
      fireEvent.change(notes, { target: { value: "a".repeat(n) } });
      expect(screen.getByText(`${n} / 300`)).toBeInTheDocument();
      await waitFor(() => expect(region).toHaveTextContent(words));
    };
    await said(200, "");
    await act(() => new Promise((r) => setTimeout(r, 600)));
    expect(region).toHaveTextContent("");
    await said(250, "50 characters left");
    await said(290, "10 characters left");
    await said(300, "At the limit");
  });

  it("sends every alias when one is added to an entity type with stored aliases", async () => {
    open(term("entity_type", "Customer", { aliases: ["client"], description: "A paying account." }));
    const aliases = screen.getByLabelText("Aliases");
    expect(aliases).toHaveValue("client");
    await userEvent.type(aliases, ", buyer");
    await save();
    await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
    expect(sent()).toEqual({
      description: "A paying account.",
      cardinality: "",
      status: "accepted",
      aliases: ["client", "buyer"],
    });
  });

  // The refusal names no alias, as an older server's does: the sent alias at its index is named.
  it("names the alias another term holds, on the Aliases field, and refuses more than 16 before a save", async () => {
    vi.mocked(registerOntologyTerm).mockRejectedValueOnce(
      refused({ reason: "alias_taken", field: "aliases[1]", other: "Vendor", other_kind: "entity_type" }),
    );
    const vendor = term("entity_type", "Vendor", { aliases: ["supplier"] });
    const { onClose } = open(term("entity_type", "Customer"), [vendor]);
    const aliases = screen.getByLabelText("Aliases");
    await userEvent.type(aliases, "client, Supplier");
    await save();
    await waitFor(() =>
      expect(aliases).toHaveAccessibleDescription(
        expect.stringContaining("Supplier is already an alias of entity type Vendor."),
      ),
    );
    expect(onClose).not.toHaveBeenCalled();
    vi.mocked(registerOntologyTerm).mockClear();
    fireEvent.change(aliases, { target: { value: Array.from({ length: 17 }, (_, i) => `a${i}`).join(", ") } });
    await save();
    expect(aliases).toHaveAccessibleDescription(expect.stringContaining("At most 16 aliases."));
    expect(aliases).toHaveFocus();
    expect(registerOntologyTerm).not.toHaveBeenCalled();
  });

  // Fails if a refusal on a field leaves the focus on Save, where nothing reads its words.
  it.each([
    [
      "Aliases",
      () => screen.getByLabelText("Aliases"),
      { reason: "alias_taken", field: "aliases[0]", other: "Vendor", other_kind: "entity_type" },
      "Supplier is already an alias of entity type Vendor.",
    ],
    [
      "Description",
      () => screen.getByLabelText("Description"),
      { reason: "description_too_long", count: 4001 },
      "At most 4000 characters; this one has 4001.",
    ],
    [
      "Code ref 1",
      () => refField(1),
      { reason: "ref_path_missing", index: 1, repo: "acme/app", path: "src/f0.py", head: "3f2a9c1e0b7d" },
      "src/f0.py is not in acme/app at 3f2a9c1e0b7d.",
    ],
    [
      "Add code ref",
      () => screen.getByRole("button", { name: "Add code ref" }),
      { reason: "code_refs_max", count: 9, hidden: 0 },
      "At most 8 code refs.",
    ],
  ])("moves the focus to %s, described by the words, when the server refuses it", async (_, control, detail, words) => {
    vi.mocked(registerOntologyTerm).mockRejectedValueOnce(refused(detail));
    const vendor = term("entity_type", "Vendor", { aliases: ["supplier"] });
    open(
      term("entity_type", "Customer", {
        code_refs: ["acme/app:src/f0.py"],
        code_refs_declared: ["0a1b2c3d4e:src/f0.py"],
      }),
      [vendor],
    );
    await userEvent.type(screen.getByLabelText("Aliases"), "Supplier");
    await save();
    await waitFor(() => expect(control()).toHaveFocus());
    expect(control()).toHaveAccessibleDescription(expect.stringContaining(words));
  });

  it("says an older server cannot store an entity type's aliases", async () => {
    vi.mocked(registerOntologyTerm).mockRejectedValueOnce(refused({ reason: "relation_fields_on_kind" }));
    open(term("entity_type", "Customer"));
    await userEvent.type(screen.getByLabelText("Aliases"), "client");
    await save();
    await waitFor(() =>
      expect(screen.getByLabelText("Aliases")).toHaveAccessibleDescription(
        expect.stringContaining("This server cannot store an entity type's aliases yet; try again after the upgrade."),
      ),
    );
  });

  // Fails if the server's words, which name the setting an operator raises, reach the dialog.
  it("says a save past the namespace's live terms in the dashboard's words", async () => {
    vi.mocked(registerOntologyTerm).mockRejectedValueOnce(
      refused({ reason: "ontology_entries_max", count: 5000, limit: 5000 }),
    );
    const { onClose } = open(null);
    await userEvent.type(screen.getByLabelText("Name"), "Invoice");
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "team holds 5,000 live terms, the limit; retire terms first, or ask an operator to raise the limit.",
    );
    expect(screen.getByRole("alert")).not.toHaveTextContent("namespace_ontology_entries_max");
    expect(onClose).not.toHaveBeenCalled();
  });

  it("keeps a pending term pending when its notes change, and sends a status picked", async () => {
    open(term("relation_verb", "works_at", { status: "pending", cardinality: "one" }));
    expect(screen.getByLabelText("Status")).toHaveTextContent("Pending");
    await userEvent.type(screen.getByLabelText("Usage notes"), "From HR.");
    await save();
    await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
    expect(sent()).toEqual({ description: "", cardinality: "one", status: "pending", usage_notes: "From HR." });
    cleanup();
    vi.mocked(registerOntologyTerm).mockClear();
    open(term("relation_verb", "works_at", { status: "pending", cardinality: "one" }));
    await choose("Status", "Accepted");
    await save();
    await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
    expect(sent()).toEqual({ description: "", cardinality: "one", status: "accepted" });
  });

  it.each([
    [false, "Retired"],
    [true, "Rejected"],
  ])("keeps a tombstoned term tombstoned when its notes change (rejected: %s)", async (rejected, word) => {
    open(term("entity_type", "Old", { status: "tombstoned", rejected }));
    expect(screen.getByLabelText("Status")).toHaveTextContent(word);
    await userEvent.type(screen.getByLabelText("Usage notes"), "Gone.");
    await save();
    await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
    expect(sent()).toMatchObject({ status: "tombstoned", usage_notes: "Gone." });
  });

  it("keeps the dialog open and reads the list again when the server ignored a field", async () => {
    vi.mocked(registerOntologyTerm).mockRejectedValueOnce(
      new NotAppliedError("namespace.register_ontology", ["usage_notes", "code_refs"], {
        labels: { usage_notes: "Usage notes", code_refs: "Code refs" },
      }),
    );
    const { onClose, onSaved } = open(term("entity_type", "Customer"));
    await userEvent.type(screen.getByLabelText("Usage notes"), "x");
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Not applied by this server: Usage notes and Code refs. Try again after the upgrade.",
    );
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
  });

  // Fails if the name check holds the term a partial save of a new term stored against its
  // own name, which leaves the retry the not-applied line asks for unavailable.
  it("saves a new term again after the server ignored a field, its own name not taken", async () => {
    vi.mocked(registerOntologyTerm).mockRejectedValueOnce(
      new NotAppliedError("namespace.register_ontology", ["usage_notes"], { labels: { usage_notes: "Usage notes" } }),
    );
    const props = { onClose: vi.fn(), onSaved: vi.fn(), onOpenOther: vi.fn(), onSubtypes: vi.fn() };
    const { rerender } = render(<TermDialog scope={scope} entry={null} entries={[]} {...props} />);
    const name = screen.getByLabelText("Name");
    await userEvent.type(name, "Customer");
    await userEvent.type(screen.getByLabelText("Usage notes"), "Revenue is in cents.");
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent("Not applied by this server: Usage notes.");
    // The list read again and the server's fold now both hold the term that save stored.
    const stored = term("entity_type", "Customer");
    vi.mocked(listOntologyNames).mockResolvedValue([stored]);
    rerender(<TermDialog scope={scope} entry={null} entries={[stored]} {...props} />);
    const asked = vi.mocked(listOntologyNames).mock.calls.length;
    await userEvent.type(name, "s{Backspace}");
    await waitFor(() => expect(vi.mocked(listOntologyNames).mock.calls.length).toBeGreaterThan(asked));
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(name).toHaveAccessibleDescription("");
    expect(screen.queryByRole("button", { name: "Open Customer" })).toBeNull();
    expect(screen.getByRole("button", { name: "Save" })).not.toHaveAttribute("aria-disabled");
    await save();
    await waitFor(() => expect(props.onClose).toHaveBeenCalledTimes(1));
    const [, again, changes] = vi.mocked(registerOntologyTerm).mock.calls[1];
    expect(again).toMatchObject({ kind: "entity_type", name: "Customer" });
    expect(changes).toMatchObject({ usage_notes: "Revenue is in cents." });
  });

  it("words an unfinished upgrade as the upgrade's line and sends once", async () => {
    vi.mocked(registerOntologyTerm).mockRejectedValueOnce(
      new ApiError({
        status: 503,
        code: "OVERLOADED",
        message: "Not every replica runs this version yet.",
        detail: { reason: "rollout_incomplete", retry_after_s: 30, retryable: true, category: "capacity" },
      }),
    );
    open(term("entity_type", "Customer"));
    await save();
    expect(await screen.findByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
    expect(registerOntologyTerm).toHaveBeenCalledTimes(1);
  });

  describe("a term changed after the dialog opened", () => {
    const opened = term("entity_type", "Customer", { description: "A paying account.", sha256: "a".repeat(64) });
    const now = { ...opened, description: "Pays monthly.", usage_notes: "Excludes tests.", sha256: "b".repeat(64) };
    const moved = () =>
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: "Customer changed since it was read",
        detail: {
          reason: "ontology_entry_moved",
          current_sha256: "b".repeat(64),
          changed_by: "ann@acme.com",
          changed_at: new Date(Date.now() - 12 * 60_000 - 5_000).toISOString(),
        },
      });

    // Fails if a save lands over a change made since the dialog opened, or if the form is
    // lost when it is refused.
    it("says who changed it and what, and saves over it with the digest it holds now", async () => {
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(moved());
      let read: (found: OntologyEntry[]) => void = () => undefined;
      vi.mocked(listOntologyNames).mockReturnValueOnce(
        new Promise((resolve) => {
          read = resolve;
        }),
      );
      const { onClose } = open(opened);
      await userEvent.type(screen.getByLabelText("Usage notes"), "Mine.");
      await save();
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "ann@acme.com changed this term 12m ago, after you opened it.",
      );
      expect(screen.getByText("Checking what changed…")).toBeInTheDocument();
      expect(vi.mocked(registerOntologyTerm).mock.calls[0][1]).toMatchObject({ sha256: "a".repeat(64) });
      expect(listOntologyNames).toHaveBeenCalledWith(scope, ["Customer"]);
      act(() => read([now]));
      const table = await screen.findByRole("table", { name: "What changed in Customer" });
      expect(
        within(table)
          .getAllByRole("row")
          .map((r) => r.textContent),
      ).toEqual(["FieldBeforeNow", "DescriptionA paying account.Pays monthly.", "Usage notesNoneExcludes tests."]);
      expect(screen.getByLabelText("Usage notes")).toHaveValue("Mine.");
      expect(await axeViolations(screen.getByRole("dialog", { name: "Entity type Customer" }))).toEqual([]);
      await userEvent.click(screen.getByRole("button", { name: "Save mine over it" }));
      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
      const [, over, changes] = vi.mocked(registerOntologyTerm).mock.calls[1];
      expect(over).toMatchObject({ sha256: "b".repeat(64) });
      expect(changes).toMatchObject({ usage_notes: "Mine." });
    });

    // Fails if a save of a seed relation hidden after the dialog opened sends the status the
    // dialog never showed: the server refuses that as a show, not as a change since the
    // dialog opened.
    it("saves a seed relation without its status, so a hide made since it opened reads as a change", async () => {
      const seed = { ...seedFixes, sha256: "a".repeat(64) };
      const hidden = { ...seed, status: "tombstoned" as const, hidden: true, sha256: "b".repeat(64) };
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(moved());
      vi.mocked(listOntologyNames).mockResolvedValueOnce([hidden]);
      const { onClose } = open(seed);
      const description = screen.getByLabelText("Description");
      await userEvent.clear(description);
      await userEvent.type(description, "Ours.");
      await waitFor(() =>
        expect(vi.mocked(previewOntologyEntry).mock.lastCall?.[1]).toMatchObject({ description: "Ours." }),
      );
      expect(vi.mocked(previewOntologyEntry).mock.lastCall?.[1]).not.toHaveProperty("status");
      await save();
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "ann@acme.com changed this term 12m ago, after you opened it.",
      );
      const [, key, changes] = vi.mocked(registerOntologyTerm).mock.calls[0];
      expect(key).toMatchObject({ origin: "seed", sha256: "a".repeat(64) });
      expect(changes).not.toHaveProperty("status");
      const table = await screen.findByRole("table", { name: "What changed in fixes" });
      expect(
        within(table)
          .getAllByRole("row")
          .map((r) => r.textContent),
      ).toEqual(["FieldBeforeNow", "StatusAcceptedHidden"]);
      await userEvent.click(screen.getByRole("button", { name: "Save mine over it" }));
      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
      const [, over, again] = vi.mocked(registerOntologyTerm).mock.calls[1];
      expect(over).toMatchObject({ sha256: "b".repeat(64) });
      expect(again).toMatchObject({ description: "Ours." });
      expect(again).not.toHaveProperty("status");
    });

    // Fails if a save a server a release behind answered without comparing the digest reads
    // as a plain save: it may have landed over a change made since the dialog opened.
    it("says when the server that answered did not check whether the term changed", async () => {
      vi.mocked(registerOntologyTerm).mockResolvedValueOnce({ registered: true, ignored_args: ["if_match_sha256"] });
      const { onClose } = open(opened);
      await userEvent.type(screen.getByLabelText("Usage notes"), "Mine.");
      await save();
      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
      expect(vi.mocked(registerOntologyTerm).mock.calls[0][1]).toMatchObject({ sha256: "a".repeat(64) });
      expect(toast).toHaveBeenCalledExactlyOnceWith(
        "Saved. The server that answered is older and did not check whether the term changed since you opened it.",
        "info",
      );
    });

    // Fails if a save the server answered `written: false` (the term already stood so, as
    // after the retry of a save that landed) reads as a save that stored something.
    it("says nothing changed when the term already stood as saved", async () => {
      vi.mocked(registerOntologyTerm).mockResolvedValueOnce({ registered: true, written: false });
      const { onClose } = open(opened);
      await userEvent.type(screen.getByLabelText("Usage notes"), "Mine.");
      await save();
      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
      expect(toast).toHaveBeenCalledExactlyOnceWith("Customer is already stored this way; nothing changed.", "info");
    });

    // Fails if a change the digest covers but the table leaves out (refs the reader cannot
    // read, an entity kind) shows the notice with no word of what changed, or if a change
    // to a field the dialog shows (the parent type) is said to be to one it does not.
    const spec: EntitySpec = {
      key_pattern: "[a-z]+",
      names: [],
      match_keys: [],
      context: [],
      identity_attributes: [],
      tie_rule: { context: null, window_s: 0 },
      suggest_min_score: 0.8,
      person: false,
    };
    it.each<[string, Partial<OntologyEntry>, string[]]>([
      ["refs the reader cannot read", { code_refs_hidden: 1 }, ["Code refsNone+1 in repositories you cannot read"]],
      ["the parent type", { parent_type: "service" }, ["Parent typeNoneservice"]],
      ["the entity kind", { entity: spec }, []],
    ])("says what changed when the change is to %s", async (_what, change, changed) => {
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(moved());
      vi.mocked(listOntologyNames).mockResolvedValueOnce([{ ...opened, ...change, sha256: "b".repeat(64) }]);
      open(opened);
      await save();
      const unshown = "The change is to fields this dialog does not show, such as the entity kind.";
      if (changed.length) {
        const table = await screen.findByRole("table", { name: "What changed in Customer" });
        expect(
          within(table)
            .getAllByRole("row")
            .map((r) => r.textContent),
        ).toEqual(["FieldBeforeNow", ...changed]);
        expect(screen.queryByText(unshown)).toBeNull();
      } else {
        expect(await screen.findByText(unshown)).toBeInTheDocument();
        expect(screen.queryByRole("table")).toBeNull();
      }
    });

    it("reloads the term as read, and reads it again when that read failed", async () => {
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(moved());
      vi.mocked(listOntologyNames).mockRejectedValueOnce(new Error("down")).mockResolvedValueOnce([now]);
      const { onOpenOther } = open(opened);
      await save();
      expect(await screen.findByText("Couldn't read the term as it is now.")).toBeInTheDocument();
      expect(screen.getByRole("alert")).toHaveTextContent("ann@acme.com changed this term 12m ago");
      expect(screen.queryByRole("table")).toBeNull();
      expect(screen.getByRole("button", { name: "Save mine over it" })).toBeInTheDocument();
      await userEvent.click(screen.getByRole("button", { name: "Reload" }));
      await screen.findByRole("table", { name: "What changed in Customer" });
      expect(onOpenOther).not.toHaveBeenCalled();
      await userEvent.click(screen.getByRole("button", { name: "Reload" }));
      expect(onOpenOther).toHaveBeenCalledWith(now);
    });
  });

  describe("code refs", () => {
    const withRefs = (n: number, hidden = 0) =>
      term("entity_type", "Customer", {
        code_refs: Array.from({ length: n }, (_, i) => `acme/app:src/f${i}.py`),
        code_refs_declared: Array.from({ length: n }, (_, i) => `0a1b2c3d4e:src/f${i}.py`),
        code_refs_hidden: hidden,
      });

    it("sends a kept ref in its id form and a new one as typed", async () => {
      open(withRefs(1));
      expect(refField(1)).toHaveValue("acme/app:src/f0.py");
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      expect(refField(2)).toHaveFocus();
      await userEvent.type(refField(2), "acme/app:src/billing.py#Invoice");
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
      expect(sent()).toMatchObject({ code_refs: ["0a1b2c3d4e:src/f0.py", "acme/app:src/billing.py#Invoice"] });
    });

    it("sends no refs when they are left as stored", async () => {
      open(withRefs(2));
      await userEvent.type(screen.getByLabelText("Usage notes"), "x");
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
      expect(sent()).not.toHaveProperty("code_refs");
    });

    it("moves the focus to the next ref, else the one before, else Add code ref, as refs are removed", async () => {
      open(withRefs(2));
      await userEvent.click(screen.getByRole("button", { name: "Remove code ref 1" }));
      expect(refField(1)).toHaveValue("acme/app:src/f1.py");
      expect(refField(1)).toHaveFocus();
      await userEvent.click(screen.getByRole("button", { name: "Remove code ref 1" }));
      expect(screen.getByRole("button", { name: "Add code ref" })).toHaveFocus();
    });

    it("asks for a blank ref to be written or removed, before a save", async () => {
      open(term("entity_type", "Customer"));
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      await save();
      expect(refField(1)).toHaveAccessibleDescription("Write <repo>:<path>#<Symbol>, or remove this ref.");
      expect(refField(1)).toHaveFocus();
      expect(registerOntologyTerm).not.toHaveBeenCalled();
    });

    it.each([
      [{ reason: "ref_syntax", detail: "colon_in_path" }, "A path cannot hold ':'. Write <repo>:<path>#<Symbol>."],
      [
        { reason: "ref_repository_required", path: "src/a.py", readable: ["acme/app", "acme/web"] },
        "Name the repository: <owner/name>:src/a.py. You can read: acme/app, acme/web.",
      ],
      [
        { reason: "ref_repository_unknown", repo: "acme/gone" },
        "No repository acme/gone that you can read. Add it on the Repositories page, or ask an admin of its code namespace for viewer.",
      ],
      [
        {
          reason: "ref_repository_ambiguous",
          repo: "acme/app",
          n: 2,
          candidates: [
            { id: "repo:0a1b2c3d4e", remote: "github.com/acme/app" },
            { id: "repo:9f8e7d6c5b", remote: "gitlab.com/acme/app" },
          ],
        },
        "acme/app names 2 repositories you can read. Write one by id: repo:0a1b2c3d4e (github.com/acme/app), repo:9f8e7d6c5b (gitlab.com/acme/app).",
      ],
      [
        { reason: "ref_not_indexed", repo: "acme/app" },
        "acme/app is not indexed yet. It can be referenced once its first index finishes.",
      ],
      [
        { reason: "ref_path_missing", repo: "acme/app", path: "src/x.py", head: "3f2a9c1e0b7d" },
        "src/x.py is not in acme/app at 3f2a9c1e0b7d.",
      ],
      [
        { reason: "ref_symbol_missing", path: "src/x.py", symbol: "Foo", names: ["Bar", "Baz"] },
        "No Foo in src/x.py. It defines Bar, Baz.",
      ],
      [
        { reason: "ref_symbol_missing", repo: "acme/app", path: "src/x.py", symbol: "Foo", names: [] },
        "No Foo in src/x.py. The index holds no symbol in it; refer to the file alone: acme/app:src/x.py.",
      ],
      [
        { reason: "ref_symbol_ambiguous", symbol: "run", n: 2, names: ["A.run", "B.run"] },
        "run names 2 symbols here (A.run, B.run). Write the qualified name.",
      ],
    ])("words the refusal %o on the ref it names", async (detail, words) => {
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(refused({ ...detail, index: 2, text: "t" }));
      open(withRefs(1));
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      await userEvent.type(refField(2), "acme/app:src/x.py");
      await save();
      await waitFor(() => expect(refField(2)).toHaveAccessibleDescription(words));
      expect(refField(1)).not.toHaveAccessibleDescription(words);
    });

    it.each([
      [0, "At most 8 code refs."],
      [2, "At most 8 code refs; 2 more are in repositories you cannot read."],
    ])("says how many refs a term holds when the server refuses more (%i hidden)", async (hidden, words) => {
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(refused({ reason: "code_refs_max", count: 9, hidden }));
      open(withRefs(1));
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      await userEvent.type(refField(2), "acme/app:src/x.py");
      await save();
      expect(await screen.findByText(words)).toBeInTheDocument();
    });

    it.each([
      [8, 0, "At most 8 code refs."],
      [6, 2, "At most 8 code refs; 2 more are in repositories you cannot read."],
    ])("makes Add code ref unavailable at 8 refs (%i readable, %i hidden)", async (n, hidden, reason) => {
      open(withRefs(n, hidden));
      const add = screen.getByRole("button", { name: "Add code ref" });
      expect(add).toHaveAttribute("aria-disabled", "true");
      expect(add).toHaveAccessibleDescription(reason);
      await userEvent.click(screen.getByRole("button", { name: "Remove code ref 1" }));
      expect(screen.getByRole("button", { name: "Add code ref" })).not.toHaveAttribute("aria-disabled");
    });

    // Fails if the dialog offers ref fields for a term whose refs the listing could not all read.
    it("offers no ref change for a term a degraded listing hid refs of, and saves the rest", async () => {
      open({ ...withRefs(1, 2), code_refs_unread: true });
      expect(screen.getByText(/Code refs can't be changed now/)).toBeInTheDocument();
      expect(screen.queryByRole("combobox", { name: "Code ref 1" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Add code ref" })).not.toBeInTheDocument();
      await userEvent.type(screen.getByLabelText("Usage notes"), "Billing owns it.");
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
      expect(sent()).toMatchObject({ usage_notes: "Billing owns it." });
      expect(sent()).not.toHaveProperty("code_refs");
    });

    /** `withRefs(n)` whose ref `i` (from 0) is in `state`, the others current. */
    const flagged = (n: number, i: number, state: Partial<OntologyRef>) => {
      const e = withRefs(n);
      const refs = e.code_refs.map(
        (shown, j): OntologyRef => ({
          ref: shown,
          declared: e.code_refs_declared[j],
          state: "current",
          now: "",
          change: "",
          commit: "3f2a9c1e0b7d55aa11bb22cc33dd44ee55ff6677",
          signature_before: "",
          signature_now: "",
          members_before: [],
          members_now: [],
          confirmed_by: "",
          confirmed_at: null,
          confirmed_note: "",
          ...(j === i ? state : {}),
        }),
      );
      return { ...e, refs, possibly_stale: true };
    };

    it("says on a changed ref's field that a save keeps its flag, until the ref is typed over", async () => {
      open(flagged(2, 0, { state: "changed", change: "signature" }));
      const words = "Changed · signature change. Saving keeps this flag; after saving, use Still accurate to clear it.";
      expect(refField(1)).toHaveAccessibleDescription(words);
      expect(refField(2)).not.toHaveAccessibleDescription(words);
      await userEvent.type(refField(1), "x");
      expect(screen.queryByText(words)).toBeNull();
    });

    it("moves a renamed ref to where its code is now, sent in its id form, the focus kept on its field", async () => {
      open(flagged(1, 0, { state: "renamed", now: "acme/app:src/bill.py#Bill" }));
      expect(refField(1)).toHaveAccessibleDescription("Renamed: its code is now acme/app:src/bill.py#Bill.");
      await userEvent.click(screen.getByRole("button", { name: "Use new location for code ref 1" }));
      expect(refField(1)).toHaveValue("acme/app:src/bill.py#Bill");
      expect(refField(1)).toHaveFocus();
      expect(screen.queryByRole("button", { name: "Use new location for code ref 1" })).toBeNull();
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
      expect(sent()).toMatchObject({ code_refs: ["0a1b2c3d4e:src/bill.py#Bill"] });
    });

    // Fails if a save is let through that the server refuses for the removed code: the
    // person is told which ref to fix before saving.
    it("holds Save while a ref's code was removed, until that ref is removed", async () => {
      open(flagged(2, 1, { state: "missing" }));
      const words = "Remove or replace code ref 2; its code was removed.";
      expect(refField(2)).toHaveAccessibleDescription(words);
      const button = screen.getByRole("button", { name: "Save" });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(words);
      await save();
      expect(registerOntologyTerm).not.toHaveBeenCalled();
      await userEvent.click(screen.getByRole("button", { name: "Remove code ref 2" }));
      expect(screen.getByRole("button", { name: "Save" })).not.toHaveAttribute("aria-disabled");
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
      expect(sent()).toMatchObject({ code_refs: ["0a1b2c3d4e:src/f0.py"] });
    });

    it("saves a term with a removed ref's code when its refs could not all be read, since none can change", async () => {
      open({ ...flagged(2, 1, { state: "missing" }), code_refs_unread: true });
      await userEvent.type(screen.getByLabelText("Usage notes"), "x");
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
    });

    it("says a save that leaves the term possibly stale how to clear it, and hands the term back", async () => {
      const stored = flagged(1, 0, { state: "changed", change: "members" });
      vi.mocked(registerOntologyTerm).mockResolvedValueOnce({ registered: true, entry: stored });
      const { onSaved } = open(stored);
      await userEvent.type(screen.getByLabelText("Usage notes"), "x");
      await save();
      await waitFor(() => expect(onSaved).toHaveBeenCalledExactlyOnceWith(stored));
      expect(toast).toHaveBeenCalledWith("Saved Customer. Still possibly stale: confirm it with Still accurate.", "ok");
    });

    it("suggests a repository, a path and a symbol, picked with the arrows and Enter", async () => {
      vi.mocked(refFiles).mockResolvedValue(["src/a.py", "src/b.py"]);
      vi.mocked(refSymbols).mockResolvedValue(["Run", "Reset", "Billing.run"]);
      const { onClose } = open(term("entity_type", "Customer"));
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      const field = screen.getByRole("combobox", { name: "Code ref 1" });
      await userEvent.type(field, "acme");
      const repo = await screen.findByRole("option", { name: "acme/app:" });
      expect(field).toHaveAttribute("aria-expanded", "true");
      expect(field).toHaveAttribute("aria-activedescendant", repo.id);
      await userEvent.keyboard("{Enter}");
      expect(field).toHaveValue("acme/app:");
      expect(field).toHaveAttribute("aria-expanded", "false");

      await userEvent.type(field, "src/");
      await screen.findByRole("option", { name: "acme/app:src/b.py" });
      expect(refFiles).toHaveBeenLastCalledWith("acme", "code-app", "src/", expect.anything());
      await userEvent.keyboard("{ArrowDown}");
      expect(field).toHaveAttribute(
        "aria-activedescendant",
        screen.getByRole("option", { name: "acme/app:src/b.py" }).id,
      );
      await userEvent.keyboard("{ArrowUp}{ArrowDown}{Enter}");
      expect(field).toHaveValue("acme/app:src/b.py");

      await userEvent.type(field, "#r");
      await screen.findByRole("option", { name: "acme/app:src/b.py#Billing.run" });
      expect(refSymbols).toHaveBeenCalledWith("acme", "code-app", "src/b.py");
      // Escape closes the list and leaves the dialog open; a second Escape closes the dialog.
      await userEvent.keyboard("{Escape}");
      expect(screen.queryByRole("option")).toBeNull();
      expect(onClose).not.toHaveBeenCalled();
      await userEvent.keyboard("{Escape}");
      expect(onClose).toHaveBeenCalledTimes(1);
    });

    it("drops an answer older than the newest lookup", async () => {
      let answerOld: (paths: string[]) => void = () => undefined;
      vi.mocked(refFiles)
        .mockImplementationOnce(() => new Promise((resolve) => (answerOld = resolve)))
        .mockResolvedValueOnce(["src/new.py"]);
      open(term("entity_type", "Customer"));
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      const field = screen.getByRole("combobox", { name: "Code ref 1" });
      await userEvent.type(field, "acme/app:s");
      await waitFor(() => expect(refFiles).toHaveBeenCalledTimes(1));
      await userEvent.type(field, "r");
      await screen.findByRole("option", { name: "acme/app:src/new.py" });
      await act(async () => answerOld(["src/old.py"]));
      expect(screen.queryByRole("option", { name: "acme/app:src/old.py" })).toBeNull();
      expect(screen.getByRole("option", { name: "acme/app:src/new.py" })).toBeInTheDocument();
    });

    // Fails if a lookup that finds nothing, or fails, marks the ref wrong: only the save checks.
    it("never marks a ref from a lookup", async () => {
      vi.mocked(refFiles).mockRejectedValue(new Error("down"));
      open(term("entity_type", "Customer"));
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      const field = screen.getByRole("combobox", { name: "Code ref 1" });
      await userEvent.type(field, "acme/app:src/nothing.py");
      await waitFor(() => expect(refFiles).toHaveBeenCalled());
      await userEvent.tab();
      expect(field).not.toHaveAttribute("aria-invalid", "true");
      expect(field).toHaveAccessibleDescription("");
    });
  });

  describe("a new term's name", () => {
    it("refuses the exact name of a listed term of the kind, at any status, with a way to open it", async () => {
      const retired = term("entity_type", "customer", { status: "tombstoned" });
      const { onOpenOther } = open(null, [retired]);
      const name = screen.getByLabelText("Name");
      await userEvent.type(name, "customer");
      expect(name).toHaveAccessibleDescription("customer is already an entity type (Retired).");
      const save = screen.getByRole("button", { name: "Save" });
      expect(save).toHaveAttribute("aria-disabled", "true");
      expect(save).toHaveAccessibleDescription("Change the name, or open customer.");
      await userEvent.click(screen.getByRole("button", { name: "Open customer" }));
      expect(onOpenOther).toHaveBeenCalledWith(retired);
      await userEvent.type(name, "s");
      expect(screen.queryByRole("button", { name: "Open customer" })).toBeNull();
    });

    it("refuses a name the server folds as another term's name or alias, of any kind", async () => {
      vi.mocked(listOntologyNames).mockImplementation(async (_scope, [name]) =>
        name === "Customers"
          ? [term("entity_type", "customer")]
          : name === "Supplier"
            ? [term("entity_type", "Vendor", { aliases: ["supplier"], status: "pending" })]
            : [],
      );
      open(null);
      await choose("Kind", "Attribute");
      const name = screen.getByLabelText("Name");
      await userEvent.type(name, "Customers");
      await waitFor(() =>
        expect(name).toHaveAccessibleDescription(
          "Customers matches the same words as entity type customer (Accepted).",
        ),
      );
      expect(listOntologyNames).toHaveBeenLastCalledWith(scope, ["Customers"], expect.anything());
      await userEvent.clear(name);
      await userEvent.type(name, "Supplier");
      await waitFor(() =>
        expect(name).toHaveAccessibleDescription("Supplier is an alias of entity type Vendor (Pending)."),
      );
      expect(screen.getByRole("button", { name: "Open Vendor" })).toBeInTheDocument();
    });

    it.each([
      ["fails", () => Promise.reject(new Error("down"))],
      ["is not applied", () => Promise.reject(new NotAppliedError("namespace.list_ontology", ["names"]))],
    ])("says nothing of the name when the check %s", async (_, answer) => {
      vi.mocked(listOntologyNames).mockImplementation(answer);
      open(null);
      await userEvent.type(screen.getByLabelText("Name"), "Customers");
      await waitFor(() => expect(listOntologyNames).toHaveBeenCalled());
      await act(() => new Promise((r) => setTimeout(r, 50)));
      expect(screen.getByLabelText("Name")).toHaveAccessibleDescription("");
      expect(screen.getByRole("button", { name: "Save" })).not.toHaveAttribute("aria-disabled");
    });

    // Fails if a new relation is not compared with the spellings of a seed relation the
    // namespace never stored, which the register's `relation_alias_conflict` refuses, or if
    // that comparison refuses an entity type, or a relation with no relation field, which
    // registers as a memory verb.
    it("refuses a new relation's name that a listed relation spells, once a relation field is set", async () => {
      const seedReferences = term("relation_verb", "references", {
        ...RELATION_DEFAULTS,
        origin: "seed",
        inverse: "referenced_by",
        aliases: ["related_to"],
      });
      const { onOpenOther } = open(null, [seedReferences, seedFixes]);
      const name = screen.getByLabelText("Name");
      const saveButton = screen.getByRole("button", { name: "Save" });
      await userEvent.type(name, "related_to");
      expect(name).toHaveAccessibleDescription("");
      await choose("Kind", "Relation");
      expect(name).toHaveAccessibleDescription("");
      expect(saveButton).not.toHaveAttribute("aria-disabled");
      await userEvent.type(screen.getByLabelText("Inverse"), "relates_from");
      expect(name).toHaveAccessibleDescription("related_to is an alias of relation references (Accepted).");
      expect(saveButton).toHaveAttribute("aria-disabled", "true");
      expect(saveButton).toHaveAccessibleDescription(
        "Change the name, or hide references in team from its row menu if team does not use it.",
      );
      await userEvent.click(screen.getByRole("button", { name: "Open references" }));
      expect(onOpenOther).toHaveBeenCalledWith(seedReferences);
      await userEvent.clear(name);
      await userEvent.type(name, "fixed_by");
      expect(name).toHaveAccessibleDescription("fixed_by is the inverse of relation fixes (Accepted).");
      await userEvent.clear(name);
      await userEvent.type(name, "depends_on");
      expect(name).toHaveAccessibleDescription("");
      expect(saveButton).not.toHaveAttribute("aria-disabled");
    });

    it("shows the server's refusal of the name on the name", async () => {
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(
        refused({ reason: "name_taken", field: "name", other: "customer", other_kind: "entity_type" }),
      );
      open(null);
      await userEvent.type(screen.getByLabelText("Name"), "Customers");
      await save();
      await waitFor(() =>
        expect(screen.getByLabelText("Name")).toHaveAccessibleDescription(
          "Customers matches the same words as entity type customer (Accepted).",
        ),
      );
      expect(screen.getByLabelText("Name")).toHaveFocus();
    });
  });

  describe("relations", () => {
    it("says a changed field makes the namespace's copy of a seed relation, and sends that field", async () => {
      open(seedFixes);
      const dialog = screen.getByRole("dialog", { name: "Relation fixes" });
      expect(dialog).toHaveTextContent("makes a copy for team; team then uses the copy's fields");
      // Register keeps a seed term's status: it is hidden from its row.
      expect(within(dialog).queryByLabelText("Status")).toBeNull();
      expect(dialog).toHaveTextContent("From the seed; hide it in team from the row menu.");
      expect(within(dialog).getByLabelText("Inverse")).toHaveValue("fixed_by");
      // A seed relation already follows the seed.
      expect(within(dialog).queryByRole("button", { name: "Follow the seed" })).toBeNull();
      await userEvent.type(within(dialog).getByLabelText("Aliases"), "resolves");
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
      // No status: the register keeps the stored one.
      expect(sent()).toStrictEqual({
        description: "A change that fixes an issue.",
        cardinality: "",
        aliases: ["resolves"],
      });
      expect(vi.mocked(registerOntologyTerm).mock.calls[0][1]).toMatchObject({ origin: "seed" });
    });

    it("sends no relation field for a description edit, so an entry that follows the seed keeps following it", async () => {
      open({ ...seedFixes, origin: "namespace" });
      const description = screen.getByLabelText("Description");
      await userEvent.clear(description);
      await userEvent.type(description, "Ours.");
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
      expect(sent()).toEqual({ description: "Ours.", cardinality: "", status: "accepted" });
    });

    /** The server's refusal of the seed alias `references` serves, beside an entity type `RelatedTo`. */
    const relatedToTaken = {
      reason: "alias_taken",
      field: "aliases[0]",
      alias: "related_to",
      other: "RelatedTo",
      other_kind: "entity_type",
    };

    // Fails if the refusal of an alias the save did not send is read as one of the name: the
    // server compares the aliases a seed relation serves when the namespace first stores it.
    it("puts the server's refusal of a served alias the save did not send on Aliases", async () => {
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(refused(relatedToTaken));
      const references = term("relation_verb", "references", {
        ...RELATION_DEFAULTS,
        origin: "seed",
        inverse: "referenced_by",
        from_types: ["item"],
        aliases: ["related_to"],
      });
      open(references, [term("entity_type", "RelatedTo")]);
      const description = screen.getByLabelText("Description");
      await userEvent.type(description, "Ours.");
      await save();
      const aliases = screen.getByLabelText("Aliases");
      await waitFor(() => expect(aliases).toHaveFocus());
      expect(sent()).not.toHaveProperty("aliases");
      expect(aliases).toHaveAccessibleDescription(
        expect.stringContaining("related_to matches the same words as entity type RelatedTo."),
      );
    });

    /** The namespace's copy of the seed `fixes`: its own inverse, authority and alias. */
    const fixesCopy = {
      ...seedFixes,
      copy_of: "seed" as const,
      inverse: "fixed_in",
      authority_class: "strong" as const,
      aliases: ["resolves"],
      cardinality: "one",
      sha256: "c".repeat(64),
    };

    // Fails if Follow the seed registers the fields at their defaults, which a register reads
    // as an edit, or changes memory-facts use.
    it("follows the seed again through the follow action, over the copy as opened", async () => {
      vi.mocked(setInherited).mockResolvedValueOnce({
        entry: { ...seedFixes, sha256: "d".repeat(64) },
        previous: fixesCopy,
        written: true,
        consequence: "",
        folds: [],
      });
      const { onClose, onSaved } = open(fixesCopy);
      await userEvent.click(screen.getByRole("button", { name: "Follow the seed" }));
      expect(confirmAction).toHaveBeenCalledWith(
        expect.objectContaining({
          confirmLabel: "Follow the seed",
          message: expect.stringContaining("Memory-facts use does not change."),
        }),
      );
      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
      expect(setInherited).toHaveBeenCalledExactlyOnceWith(
        scope,
        expect.objectContaining({ name: "fixes", sha256: "c".repeat(64) }),
        "follow",
      );
      expect(registerOntologyTerm).not.toHaveBeenCalled();
      expect(toast).toHaveBeenCalledWith("fixes follows the seed again in team.", "ok");
      expect(onSaved).toHaveBeenCalledWith(expect.objectContaining({ sha256: "d".repeat(64) }));
    });

    it("says the refusal of Follow the seed in the dialog, which stays open", async () => {
      vi.mocked(setInherited).mockRejectedValueOnce(refused({ reason: "relation_spelling_taken", field: "name" }));
      const { onClose } = open(fixesCopy);
      await userEvent.click(screen.getByRole("button", { name: "Follow the seed" }));
      expect(await screen.findByRole("alert")).toHaveTextContent("refused");
      expect(onClose).not.toHaveBeenCalled();
    });

    it("offers Follow the seed only on an accepted copy", () => {
      open({ ...fixesCopy, status: "pending" });
      expect(screen.queryByRole("button", { name: "Follow the seed" })).toBeNull();
      expect(screen.getByLabelText("Status")).toBeInTheDocument();
    });

    it("offers no follow-the-seed for a namespace relation of its own name", () => {
      open({ ...seedFixes, name: "replaces", origin: "namespace" });
      expect(screen.queryByRole("button", { name: "Follow the seed" })).toBeNull();
    });

    // Fails if a seed term the namespace hid still holds the name, which the register no
    // longer counts.
    it("counts no seed relation hidden here in a new name's check", async () => {
      const hidden = { ...seedFixes, name: "blocks", status: "tombstoned" as const, hidden: true };
      vi.mocked(listOntologyNames).mockResolvedValue([hidden]);
      open(null, [hidden]);
      await userEvent.type(screen.getByLabelText("Name"), "Block");
      await waitFor(() => expect(listOntologyNames).toHaveBeenCalled());
      await act(() => new Promise((r) => setTimeout(r, 50)));
      expect(screen.getByLabelText("Name")).toHaveAccessibleDescription("");
      expect(screen.getByRole("button", { name: "Save" })).not.toHaveAttribute("aria-disabled");
    });

    it("names the hide for a seed relation that holds a new name", async () => {
      vi.mocked(listOntologyNames).mockResolvedValue([{ ...seedFixes, name: "blocks" }]);
      open(null);
      await userEvent.type(screen.getByLabelText("Name"), "Block");
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Save" })).toHaveAccessibleDescription(
          "Change the name, or hide blocks in team from its row menu if team does not use it.",
        ),
      );
    });

    // Fails if a decision relation holding a new name is offered with a hide, which the
    // server refuses for it.
    it("names no hide for a decision relation that holds a new name", async () => {
      vi.mocked(listOntologyNames).mockResolvedValue([{ ...seedFixes, name: "supersedes", reserved: true }]);
      open(null);
      await userEvent.type(screen.getByLabelText("Name"), "Supersedes");
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Save" })).toHaveAccessibleDescription(
          "Change the name: supersedes is one of Loom's decision relations.",
        ),
      );
    });
  });

  describe("a relation for a verb facts store", () => {
    it("opens as a relation with the stored verb, and says when the typed name is stored otherwise", async () => {
      vi.mocked(ontologyVerbs).mockImplementation(async (_scope, { storedFormOf = [] }) => ({
        verbs: [],
        truncated: false,
        stored_forms: Object.fromEntries(storedFormOf.map((n) => [n, n === "managed_by" ? "manag_by" : "own"])),
      }));
      open(null, [], null, "manag_by");
      const dialog = screen.getByRole("dialog", { name: "Add term" });
      expect(dialog).toHaveTextContent("Facts store this verb as manag_by; write it as people say it.");
      expect(within(dialog).getByLabelText("Kind")).toHaveTextContent("Relation");
      await userEvent.type(screen.getByLabelText("Name"), "owns");
      expect(
        await screen.findByText(
          "Stored as own, not manag_by; facts stored as manag_by would stay outside the vocabulary.",
        ),
      ).toBeInTheDocument();
      await userEvent.clear(screen.getByLabelText("Name"));
      await userEvent.type(screen.getByLabelText("Name"), "managed_by");
      await waitFor(() =>
        expect(ontologyVerbs).toHaveBeenLastCalledWith(scope, { storedFormOf: ["managed_by"] }, expect.anything()),
      );
      await waitFor(() => expect(screen.queryByText(/^Stored as /)).toBeNull());
      // The check reads nothing: saving stays available either way.
      expect(screen.getByRole("button", { name: "Save" })).not.toHaveAttribute("aria-disabled");
    });
  });

  describe("the line an agent reads", () => {
    /** Longer than the dialog's wait before it renders the line again. */
    const PAST_WAIT = { timeout: 2000 };
    const customer = term("entity_type", "Customer", { description: "A paying account." });
    const shown = () => screen.getByText("- Customer (entity type): A paying account.");
    const pause = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
    /** The entry the last preview sent. */
    const asked = () => must(vi.mocked(previewOntologyEntry).mock.lastCall, "a preview")[1];

    it("renders the line from the form under its own heading, with its tokens against the block", async () => {
      open(customer);
      expect(screen.getByRole("heading", { name: "The line an agent reads", level: 3 })).toBeInTheDocument();
      // No heading of the dialog reads as a one-word variant of "What agents see".
      const headings = screen.getAllByRole("heading").map((h) => h.textContent ?? "");
      expect(headings.filter((h) => h.startsWith("What the agent"))).toEqual([]);
      expect(screen.getByText("Rendering…")).toBeInTheDocument();
      expect(previewOntologyEntry).not.toHaveBeenCalled();
      await waitFor(() => expect(shown()).toBeInTheDocument(), PAST_WAIT);
      expect(shown().tagName).toBe("PRE");
      expect(previewOntologyEntry).toHaveBeenCalledExactlyOnceWith(
        scope,
        { kind: "entity_type", name: "Customer", status: "accepted", description: "A paying account." },
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      );
      expect(screen.getByText("12 of the 250 tokens a prompt's block holds")).toBeInTheDocument();
      expect(screen.queryByText("When an agent opens one of its files")).toBeNull();
      expect(screen.queryByText(/^Not delivered to agents/)).toBeNull();
    });

    it("says to write a name first, and asks nothing before one", async () => {
      open(null);
      expect(screen.getByText("Write a name to see the line.")).toBeInTheDocument();
      await pause(700);
      expect(previewOntologyEntry).not.toHaveBeenCalled();
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Customer" } });
      await waitFor(() => expect(previewOntologyEntry).toHaveBeenCalledTimes(1), PAST_WAIT);
      expect(asked()).toEqual({ kind: "entity_type", name: "Customer", status: "accepted", description: "" });
    });

    it("waits for the form to settle, and keeps the last line marked Updating… while the next renders", async () => {
      open(customer);
      await waitFor(() => expect(shown()).toBeInTheDocument(), PAST_WAIT);
      let answer: (v: Awaited<ReturnType<typeof previewOntologyEntry>>) => void = () => {};
      vi.mocked(previewOntologyEntry).mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
      fireEvent.change(screen.getByLabelText("Usage notes"), { target: { value: "Revenue" } });
      fireEvent.change(screen.getByLabelText("Usage notes"), { target: { value: "Revenue is in cents." } });
      expect(screen.getByText("Updating…")).toBeInTheDocument();
      expect(shown()).toBeInTheDocument();
      expect(previewOntologyEntry).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(previewOntologyEntry).toHaveBeenCalledTimes(2), PAST_WAIT);
      expect(asked()).toMatchObject({ name: "Customer", usage_notes: "Revenue is in cents." });
      act(() => answer(line({ line: "- Customer (entity type): A paying account. Revenue is in cents." })));
      expect(await screen.findByText("- Customer (entity type): A paying account. Revenue is in cents.")).toBeVisible();
      expect(screen.queryByText("Updating…")).toBeNull();
    });

    it("puts the server's check of a new ref on its field and keeps the last good line", async () => {
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) => {
        if ((entry.code_refs ?? []).length < 2) return line();
        throw refused({
          reason: "ref_path_missing",
          index: 2,
          repo: "acme/app",
          path: "src/x.py",
          head: "3f2a9c1e0b7d",
        });
      });
      open({ ...customer, code_refs: ["acme/app:src/f0.py"], code_refs_declared: ["0a1b2c3d4e:src/f0.py"] });
      await waitFor(() => expect(shown()).toBeInTheDocument(), PAST_WAIT);
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      fireEvent.change(refField(2), { target: { value: "acme/app:src/x.py" } });
      const words = "src/x.py is not in acme/app at 3f2a9c1e0b7d.";
      await waitFor(() => expect(refField(2)).toHaveAccessibleDescription(words), PAST_WAIT);
      expect(asked().code_refs).toEqual(["0a1b2c3d4e:src/f0.py", "acme/app:src/x.py"]);
      expect(refField(1)).not.toHaveAccessibleDescription(words);
      expect(screen.getByText("Fix code ref 2 to update this.")).toBeInTheDocument();
      expect(shown()).toBeInTheDocument();
      expect(screen.queryByText("Updating…")).toBeNull();
      expect(screen.getByText(`Code ref 2: ${words}`)).toHaveAttribute("aria-live", "polite");
    });

    it("says to fix a ref refused before any line, in place of Rendering…", async () => {
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) => {
        if (!entry.code_refs) return line();
        throw refused({
          reason: "ref_path_missing",
          index: 1,
          repo: "acme/app",
          path: "src/x.py",
          head: "3f2a9c1e0b7d",
        });
      });
      open(null);
      // The name and the ref in one go: the first line asked carries the ref.
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Customer" } });
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      fireEvent.change(refField(1), { target: { value: "acme/app:src/x.py" } });
      const words = "src/x.py is not in acme/app at 3f2a9c1e0b7d.";
      await waitFor(() => expect(refField(1)).toHaveAccessibleDescription(words), PAST_WAIT);
      expect(previewOntologyEntry).toHaveBeenCalledTimes(1);
      expect(screen.getByText("Fix code ref 1 to update this.")).toBeInTheDocument();
      expect(screen.queryByText("Rendering…")).toBeNull();
      expect(screen.getByText(`Code ref 1: ${words}`)).toHaveAttribute("aria-live", "polite");
    });

    it("keeps a ref's refusal on its field, said once, while another field is edited", async () => {
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) => {
        if (!entry.code_refs) return line();
        throw refused({
          reason: "ref_path_missing",
          index: 1,
          repo: "acme/app",
          path: "src/x.py",
          head: "3f2a9c1e0b7d",
        });
      });
      open(customer);
      await waitFor(() => expect(shown()).toBeInTheDocument(), PAST_WAIT);
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      fireEvent.change(refField(1), { target: { value: "acme/app:src/x.py" } });
      const words = "src/x.py is not in acme/app at 3f2a9c1e0b7d.";
      const region = await screen.findByText(`Code ref 1: ${words}`, {}, PAST_WAIT);
      const changes: MutationRecord[] = [];
      const watch = new MutationObserver((records) => changes.push(...records));
      watch.observe(region, { childList: true, characterData: true, subtree: true });
      fireEvent.change(screen.getByLabelText("Description"), {
        target: { value: "A paying account, billed monthly." },
      });
      expect(refField(1)).toHaveAccessibleDescription(words);
      expect(screen.getByText("Updating…")).toBeInTheDocument();
      await waitFor(() => expect(previewOntologyEntry).toHaveBeenCalledTimes(3), PAST_WAIT);
      await waitFor(() => expect(screen.queryByText("Updating…")).toBeNull());
      expect(asked().description).toBe("A paying account, billed monthly.");
      expect(refField(1)).toHaveAccessibleDescription(words);
      expect(region).toHaveTextContent(`Code ref 1: ${words}`);
      watch.disconnect();
      expect(changes).toEqual([]);
    });

    it("puts the server's check of an alias on Aliases, with no failure line", async () => {
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) => {
        if (!entry.aliases) return line();
        throw refused({ reason: "alias_taken", field: "aliases[0]", other: "Client", other_kind: "entity_type" });
      });
      open(customer, [term("entity_type", "Client")]);
      await waitFor(() => expect(shown()).toBeInTheDocument(), PAST_WAIT);
      fireEvent.change(screen.getByLabelText("Aliases"), { target: { value: "client" } });
      const words = "client is already the name of entity type Client.";
      await waitFor(
        () => expect(screen.getByLabelText("Aliases")).toHaveAccessibleDescription(expect.stringContaining(words)),
        PAST_WAIT,
      );
      expect(screen.getByText("Fix aliases to update this.")).toBeInTheDocument();
      expect(screen.getByText(`Aliases: ${words}`)).toHaveAttribute("aria-live", "polite");
      expect(screen.queryByText(/^Couldn't render the preview/)).toBeNull();
      expect(shown()).toBeInTheDocument();
    });

    // Fails if a taken name renders the line of the term that holds it, which the server
    // merges the form over.
    it.each([
      ["the exact name of a listed term", "Customer"],
      ["a name the server folds as another's", "Customers"],
    ])("asks no line of %s, and says to fix the name", async (_what, typed) => {
      const held = term("entity_type", "Customer", { usage_notes: "Revenue is in cents." });
      vi.mocked(listOntologyNames).mockResolvedValue([held]);
      open(null, [held]);
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: typed } });
      expect(await screen.findByText("Fix name to update this.")).toBeInTheDocument();
      await pause(700);
      expect(previewOntologyEntry).not.toHaveBeenCalled();
      expect(screen.queryByText("Write a name to see the line.")).toBeNull();
    });

    it("puts the server's refusal of a name the dialog could not check on the Name field", async () => {
      vi.mocked(listOntologyNames).mockRejectedValue(new Error("down"));
      vi.mocked(previewOntologyEntry).mockRejectedValue(
        refused({ reason: "name_taken", field: "name", other: "customer", other_kind: "entity_type" }),
      );
      open(null);
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Customers" } });
      await waitFor(() => expect(previewOntologyEntry).toHaveBeenCalledTimes(1), PAST_WAIT);
      expect(await screen.findByText("Fix name to update this.")).toBeInTheDocument();
      expect(screen.getByLabelText("Name")).toHaveAccessibleDescription(
        "Customers matches the same words as entity type customer (Accepted).",
      );
      expect(screen.queryByText(/^Couldn't render the preview/)).toBeNull();
    });

    it.each([
      ["follows", "Saves team's own fields; team keeps following the seed."],
      ["copies", "Makes a copy for team."],
    ] as const)(
      "says beside Save what a save does to a seed relation when the line answers %s",
      async (effect, words) => {
        vi.mocked(previewOntologyEntry).mockResolvedValue({ ...line(), layer_effect: effect });
        open(seedFixes);
        const saveButton = screen.getByRole("button", { name: "Save" });
        await waitFor(() => expect(saveButton).toHaveAccessibleDescription(words), PAST_WAIT);
      },
    );

    it("says nothing beside Save of an own term, or while the line has not answered", async () => {
      vi.mocked(previewOntologyEntry).mockResolvedValue({ ...line(), layer_effect: "copies" });
      open(customer);
      await waitFor(() => expect(shown()).toBeInTheDocument(), PAST_WAIT);
      expect(screen.getByRole("button", { name: "Save" })).toHaveAccessibleDescription("");
    });

    // Fails if an older server's refusal of the cardinality key stays a failure of the line,
    // or if the line it then answers, which does not count the changed cardinality, is said.
    it("asks again without the cardinality a server a release behind refuses, and says no effect", async () => {
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) => {
        if ("cardinality" in entry)
          throw new ApiError({
            status: 422,
            code: "VALIDATION_FAILED",
            message: "Input validation failed",
            detail: { errors: [{ loc: ["entry", "cardinality"], msg: "Extra inputs are not permitted" }] },
          });
        return { ...line(), layer_effect: "follows" };
      });
      open(seedFixes);
      const saveButton = screen.getByRole("button", { name: "Save" });
      await waitFor(() => expect(saveButton).toHaveAccessibleDescription(/keeps following/), PAST_WAIT);
      await choose("Cardinality", "One");
      await waitFor(() => expect(asked()).not.toHaveProperty("cardinality"), PAST_WAIT);
      await waitFor(() => expect(shown()).toBeInTheDocument(), PAST_WAIT);
      expect(saveButton).toHaveAccessibleDescription("");
      expect(screen.queryByText(/^Couldn't render the preview/)).toBeNull();
    });

    // In an edit the name is fixed: the server checks it only as Status accepts the term.
    it("puts a refusal of the name on Status in an edit, for the line and for a save", async () => {
      const name = refused({ reason: "name_taken", field: "name", other: "client", other_kind: "entity_type" });
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) => {
        if (entry.status === "accepted") throw name;
        return line();
      });
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(name);
      open({ ...customer, status: "pending" });
      await waitFor(() => expect(shown()).toBeInTheDocument(), PAST_WAIT);
      await choose("Status", "Accepted");
      const status = screen.getByLabelText("Status");
      const words = "Customer matches the same words as entity type client (Accepted).";
      await waitFor(() => expect(status).toHaveAccessibleDescription(words), PAST_WAIT);
      expect(screen.getByText("Fix status to update this.")).toBeInTheDocument();
      expect(screen.getByText(`Status: ${words}`)).toHaveAttribute("aria-live", "polite");
      expect(screen.queryByText(/^Couldn't render the preview/)).toBeNull();
      await save();
      await waitFor(() => expect(status).toHaveFocus());
      expect(status).toHaveAccessibleDescription(words);
      expect(screen.queryByRole("alert")).toBeNull();
    });

    // The wire bounds the aliases with no reason: the line's refusal is the save's own words.
    it("says on Aliases that the line's request holds too many, as a save does", async () => {
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) => {
        if ((entry.aliases ?? []).length <= 16) return line();
        throw new ApiError({
          status: 422,
          code: "VALIDATION_ERROR",
          message: "entry.aliases: List should have at most 16 items after validation, not 17",
        });
      });
      open(customer);
      await waitFor(() => expect(shown()).toBeInTheDocument(), PAST_WAIT);
      const aliases = screen.getByLabelText("Aliases");
      fireEvent.change(aliases, { target: { value: Array.from({ length: 17 }, (_, i) => `a${i}`).join(", ") } });
      await waitFor(
        () => expect(aliases).toHaveAccessibleDescription(expect.stringContaining("At most 16 aliases.")),
        PAST_WAIT,
      );
      expect(screen.getByText("Fix aliases to update this.")).toBeInTheDocument();
      expect(screen.queryByText(/^Couldn't render the preview/)).toBeNull();
    });

    it("asks the line of the fields a save sends that make it", async () => {
      open(term("relation_verb", "owns", { description: "Holds." }));
      await waitFor(() => expect(previewOntologyEntry).toHaveBeenCalledTimes(1), PAST_WAIT);
      fireEvent.change(screen.getByLabelText("Usage notes"), { target: { value: "Ownership." } });
      fireEvent.change(screen.getByLabelText("Aliases"), { target: { value: "has" } });
      await userEvent.click(screen.getByRole("checkbox", { name: "Transitive" }));
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      fireEvent.change(refField(1), { target: { value: "acme/app:src/own.py" } });
      await waitFor(() => expect(asked().code_refs).toEqual(["acme/app:src/own.py"]), PAST_WAIT);
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
      const { kind: _kind, name: _name, ...line } = asked();
      expect(line).toEqual({
        description: "Holds.",
        status: "accepted",
        usage_notes: "Ownership.",
        code_refs: ["acme/app:src/own.py"],
        aliases: ["has"],
        transitive: true,
      });
      expect(sent()).toMatchObject(line);
    });

    // Fails if the line is asked of the fields that make it alone: a relation with every field
    // at its default follows the seed and serves the seed's aliases, which the line then
    // never checked, and only the save was refused.
    it("asks the line of a relation's changed fields, so a seed alias they make it serve shows on Aliases before a save", async () => {
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) => {
        if (entry.inverse !== "") return line();
        throw refused({
          reason: "alias_taken",
          field: "aliases[0]",
          alias: "related_to",
          other: "RelatedTo",
          other_kind: "entity_type",
        });
      });
      const references = term("relation_verb", "references", {
        ...RELATION_DEFAULTS,
        inverse: "cites",
        origin: "namespace",
      });
      open(references, [term("entity_type", "RelatedTo")]);
      await waitFor(() => expect(previewOntologyEntry).toHaveBeenCalledTimes(1), PAST_WAIT);
      expect(asked()).not.toHaveProperty("inverse");
      fireEvent.change(screen.getByLabelText("Inverse"), { target: { value: "" } });
      const aliases = screen.getByLabelText("Aliases");
      await waitFor(
        () =>
          expect(aliases).toHaveAccessibleDescription(
            expect.stringContaining("related_to matches the same words as entity type RelatedTo."),
          ),
        PAST_WAIT,
      );
      expect(asked()).toEqual({
        kind: "relation_verb",
        name: "references",
        description: "",
        status: "accepted",
        inverse: "",
      });
      expect(screen.getByText("Fix aliases to update this.")).toBeInTheDocument();
      expect(registerOntologyTerm).not.toHaveBeenCalled();
    });

    it("leaves a ref field not written yet out of the line", async () => {
      open({ ...customer, code_refs: ["acme/app:src/f0.py"], code_refs_declared: ["0a1b2c3d4e:src/f0.py"] });
      await waitFor(() => expect(previewOntologyEntry).toHaveBeenCalledTimes(1), PAST_WAIT);
      await userEvent.click(screen.getByRole("button", { name: "Add code ref" }));
      await pause(700);
      expect(previewOntologyEntry).toHaveBeenCalledTimes(1);
      expect(asked().code_refs).toBeUndefined();
    });

    // Fails if the line is asked of them: the wire refuses both with no reason, and the line
    // would show that failure until the attribute has a name or the type is written out.
    it("asks no line while an attribute has no name or an endpoint type is being typed", async () => {
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) => {
        const types = [...(entry.from_types ?? []), ...(entry.to_types ?? [])];
        if ((entry.attributes ?? []).every((a) => a.name) && types.every((v) => v.length >= 4)) return line();
        throw new ApiError({ status: 422, code: "VALIDATION_ERROR", message: "entry.attributes.0.name: too short" });
      });
      open(term("relation_verb", "owns", { ...RELATION_DEFAULTS, inverse: "owned_by", from_types: ["item"] }));
      await waitFor(() => expect(previewOntologyEntry).toHaveBeenCalledTimes(1), PAST_WAIT);
      await userEvent.click(screen.getByRole("button", { name: "Add attribute" }));
      fireEvent.change(screen.getByLabelText("From types"), { target: { value: "item, ite" } });
      await pause(700);
      fireEvent.change(screen.getByLabelText("Attribute 1 name"), { target: { value: "role" } });
      await pause(700);
      expect(previewOntologyEntry).toHaveBeenCalledTimes(1);
      expect(shown()).toBeInTheDocument();
      expect(screen.queryByText("Updating…")).toBeNull();
      fireEvent.change(screen.getByLabelText("From types"), { target: { value: "item, item:pr" } });
      await waitFor(() => expect(previewOntologyEntry).toHaveBeenCalledTimes(2), PAST_WAIT);
      expect(asked()).toMatchObject({
        from_types: ["item", "item:pr"],
        attributes: [{ name: "role", type: "keyword" }],
      });
      expect(screen.queryByText(/^Couldn't render the preview/)).toBeNull();
    });

    // Fails if the line is asked of the endpoint types written out so far: `from_types: []`
    // makes the relation follow the seed, so the line refused the seed's alias, which neither
    // the stored term nor a save of the form serves.
    it("shows no refusal for a partly typed endpoint type that a save would not give", async () => {
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) => {
        if (entry.from_types === undefined || entry.from_types.length > 0) return line();
        throw refused({
          reason: "alias_taken",
          field: "aliases[0]",
          alias: "related_to",
          other: "RelatedTo",
          other_kind: "entity_type",
        });
      });
      const references = term("relation_verb", "references", {
        ...RELATION_DEFAULTS,
        from_types: ["entity"],
        origin: "namespace",
      });
      open(references, [term("entity_type", "RelatedTo")]);
      await waitFor(() => expect(previewOntologyEntry).toHaveBeenCalledTimes(1), PAST_WAIT);
      const fromTypes = screen.getByLabelText("From types");
      fireEvent.change(fromTypes, { target: { value: "i" } });
      await pause(700);
      expect(screen.getByLabelText("Aliases")).not.toHaveAccessibleDescription(expect.stringContaining("related_to"));
      expect(previewOntologyEntry).toHaveBeenCalledTimes(1);
      fireEvent.change(fromTypes, { target: { value: "item" } });
      await waitFor(() => expect(previewOntologyEntry).toHaveBeenCalledTimes(2), PAST_WAIT);
      expect(asked().from_types).toEqual(["item"]);
      fireEvent.change(fromTypes, { target: { value: "i" } });
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
      expect(sent()).toMatchObject({ from_types: ["i"] });
    });

    it("hides the line on a server without it, and says any other failure", async () => {
      vi.mocked(previewOntologyEntry).mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
      open(customer);
      await waitFor(
        () => expect(screen.queryByRole("heading", { name: "The line an agent reads" })).toBeNull(),
        PAST_WAIT,
      );
      fireEvent.change(screen.getByLabelText("Usage notes"), { target: { value: "x" } });
      await pause(700);
      expect(previewOntologyEntry).toHaveBeenCalledTimes(1);
      cleanup();
      vi.mocked(previewOntologyEntry).mockRejectedValueOnce(
        new ApiError({
          status: 503,
          code: "BACKEND_UNAVAILABLE",
          message: "The vocabulary could not be read.",
          detail: { reason: "vocabulary_unread", category: "dependency", retryable: true, retry_after_s: 10 },
        }),
      );
      open(customer);
      // One lead-in: the line's own, with the server's words and when to try again after it.
      expect(
        await screen.findByText(
          "Couldn't render the preview: The vocabulary could not be read. Try again in 10 s.",
          {},
          PAST_WAIT,
        ),
      ).toBeInTheDocument();
    });

    it.each([
      [
        "a term with no code refs",
        term("entity_type", "order"),
        [],
        "order is a common word: agents get this line when a prompt writes it as code (`order`, Order mid-sentence, order.id). To match it in plain prose, add an alias of two or more words.",
      ],
      [
        "a term with code refs",
        term("entity_type", "order"),
        ["acme/app:src/order.py"],
        "order is a common word: agents get this line when a prompt writes it as code (`order`, Order mid-sentence, order.id) or the agent opens one of its files. To match it in plain prose, add an alias of two or more words.",
      ],
      [
        "an attribute",
        term("attribute", "order"),
        [],
        "order is a common word: agents get this line when a prompt writes it as code (`order`, Order mid-sentence, order.id). To match it in plain prose, register it as an attribute named in two or more words.",
      ],
    ])("says only code names a common word, for %s", async (_what, entry, refs, words) => {
      vi.mocked(previewOntologyEntry).mockResolvedValue(
        line({ code_only: true, code_refs: refs, code: refs.length ? "full" : "none" }),
      );
      open(entry);
      expect(await screen.findByText(words, {}, PAST_WAIT)).toBeInTheDocument();
    });

    it("drops the common-word sentence once Aliases holds a name of two words", async () => {
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) =>
        line({ code_only: !(entry.aliases ?? []).some((a) => a.includes(" ")) }),
      );
      open(term("entity_type", "order"));
      expect(await screen.findByText(/^order is a common word: /, {}, PAST_WAIT)).toBeInTheDocument();
      fireEvent.change(screen.getByLabelText("Aliases"), { target: { value: "purchase order" } });
      await waitFor(() => expect(screen.queryByText(/^order is a common word: /)).toBeNull(), PAST_WAIT);
      expect(asked().aliases).toEqual(["purchase order"]);
    });

    it("says why agents would not be told it, and what they read of refs that do not fit", async () => {
      vi.mocked(previewOntologyEntry).mockResolvedValue(
        line({
          delivered: false,
          why: "pending",
          code: "count",
          code_refs: ["acme/app:src/a.py", "acme/app:src/b.py", "acme/app:src/c.py"],
          file_line: "- Customer (entity type): A paying account. Code: 3 refs",
        }),
      );
      open({ ...customer, status: "pending" });
      expect(
        await screen.findByText("Not delivered to agents: it is pending; accept it.", {}, PAST_WAIT),
      ).toBeVisible();
      expect(asked().status).toBe("pending");
      expect(screen.getByText("Its code refs do not fit; agents read 'Code: 3 refs' and look them up.")).toBeVisible();
      const file = screen.getByRole("figure", { name: "When an agent opens one of its files" });
      expect(file).toHaveTextContent("- Customer (entity type): A paying account. Code: 3 refs");
    });

    // Fails if a line too long for a prompt's block reads as a term no agent is told, against
    // the row and the save's toast, while a file of the term still delivers its file line.
    it.each<[string, Partial<TryPreview>, string, boolean]>([
      [
        "no code refs",
        {},
        "A prompt that names it does not deliver it: its line is longer than a prompt's block holds.",
        false,
      ],
      [
        "code refs",
        { file_tokens: 40 },
        "A prompt that names it does not deliver it: its line is longer than a prompt's block holds. An agent opening one of its files still gets the line above.",
        false,
      ],
      [
        "code refs and a file line over a file's limit",
        { file_tokens: 201 },
        "A prompt that names it does not deliver it: its line is longer than a prompt's block holds.",
        true,
      ],
    ])(
      "says a prompt does not deliver a line too long for its block, for a term with %s",
      async (what, extra, words, long) => {
        const refs = what === "no code refs" ? {} : { code: "full" as const, code_refs: ["acme/app:src/a.py"] };
        vi.mocked(previewOntologyEntry).mockResolvedValue(
          line({
            delivered: false,
            why: "over_budget",
            file_line: "- Customer (entity type): A paying account.",
            ...refs,
            ...extra,
          }),
        );
        open(customer);
        expect(await screen.findByText(words, {}, PAST_WAIT)).toBeVisible();
        expect(screen.queryByText(/^Not delivered to agents/)).toBeNull();
        const fileLong =
          "An agent opening one of its files is not told it: this line is over the 200-token limit of a file's line.";
        if (long)
          expect(screen.getByRole("figure", { name: "When an agent opens one of its files" })).toHaveTextContent(
            fileLong,
          );
        else expect(screen.queryByText(fileLong)).toBeNull();
      },
    );

    // A save's answer checks no delivery limit: an accepted term with notes or refs that it
    // says is not delivered is so because delivery is off.
    it.each<[string, Partial<OntologyEntry>, string]>([
      ["delivered", { delivered: true }, "Saved Customer. Reaches new sessions within a minute."],
      [
        "pending",
        { delivered: false, status: "pending" },
        "Saved Customer. Not delivered to agents: it is pending; accept it.",
      ],
      ["empty", { delivered: false }, "Saved Customer. Not delivered to agents: it has no usage notes or code refs."],
      [
        "off, with notes",
        { delivered: false, usage_notes: "x" },
        "Saved Customer. Not delivered to agents: delivery is off on this server.",
      ],
      [
        "off, with code refs",
        { delivered: false, code_refs: ["acme/app:src/a.py"], code_refs_declared: ["0a1b2c3d4e:src/a.py"] },
        "Saved Customer. Not delivered to agents: delivery is off on this server.",
      ],
      ["served before delivery", {}, "Saved Customer."],
    ])("says on save whether agents are told the term (%s)", async (_what, stored, words) => {
      vi.mocked(registerOntologyTerm).mockResolvedValueOnce({ registered: true, entry: { ...customer, ...stored } });
      open(customer);
      await userEvent.type(screen.getByLabelText("Usage notes"), "x");
      await save();
      await waitFor(() => expect(toast).toHaveBeenCalledWith(words, "ok"));
    });

    // The list's delivered rows tell a term past the delivery limit, which the answer does not.
    const told = (kind: OntologyEntry["kind"], name: string) => term(kind, name, { usage_notes: "x", delivered: true });
    const past = "Saved Customer. Not delivered to agents: it is past the delivery limit.";
    const reaches = "Saved Customer. Reaches new sessions within a minute.";
    it.each<[string, OntologyEntry[], number, string]>([
      ["after the last delivered term", [told("entity_type", "Account")], 1, past],
      ["before the last delivered term", [told("entity_type", "Dealer"), told("entity_type", "Account")], 1, reaches],
      ["of a kind before the last delivered term's", [told("relation_verb", "acts")], 1, reaches],
      ["with no term past the limit", [told("entity_type", "Account")], 0, reaches],
    ])("says on save a term %s is past the limit only while some are", async (_what, listed, capped, words) => {
      vi.mocked(registerOntologyTerm).mockResolvedValueOnce({
        registered: true,
        entry: { ...customer, usage_notes: "x", delivered: true },
      });
      open(customer, listed, { enabled: true, deliverable: listed.length + capped, capped });
      await userEvent.type(screen.getByLabelText("Usage notes"), "x");
      await save();
      await waitFor(() => expect(toast).toHaveBeenCalledWith(words, "ok"));
    });
  });

  describe("the parent type", () => {
    const PAST_WAIT = { timeout: 2000 };
    const service = term("entity_type", "service");
    const microservice = term("entity_type", "microservice", { parent_type: "service" });
    const worker = term("entity_type", "worker", { parent_type: "microservice" });
    const draft = term("entity_type", "draft", { status: "pending" });
    const listed = [worker, microservice, service, draft, term("relation_verb", "owns")];

    it("offers the accepted types in tree order, never the type or one below it, and sends a pick", async () => {
      const { onClose } = open(microservice, [...listed, term("entity_type", "host")]);
      expect(screen.getByLabelText("Parent type")).toHaveTextContent("service");
      await userEvent.click(screen.getByLabelText("Parent type"));
      const list = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
      const offered = list.textContent ?? "";
      expect(offered.indexOf("None (a top-level type)")).toBeLessThan(offered.indexOf("service"));
      expect(offered.indexOf("service")).toBeLessThan(offered.indexOf("host"));
      for (const left of ["microservice", "worker, a kind of microservice", "draft", "owns"])
        expect(within(list).queryByText(left)).toBeNull();
      await userEvent.click(within(list).getByText("host"));
      await save();
      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
      expect(sent()).toEqual({ description: "", cardinality: "", status: "accepted", parent_type: "host" });
    });

    it("names a subtype with its parent type, sends none for a top-level pick and nothing unchanged", async () => {
      open(term("entity_type", "lambda"), listed);
      await userEvent.click(screen.getByLabelText("Parent type"));
      const list = (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
      expect(within(list).getByText("worker, a kind of microservice")).toBeInTheDocument();
      await userEvent.keyboard("{Escape}");
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
      expect(sent()).not.toHaveProperty("parent_type");
      cleanup();
      vi.mocked(registerOntologyTerm).mockClear();
      open(microservice, listed);
      await choose("Parent type", "None (a top-level type)");
      await save();
      await waitFor(() => expect(registerOntologyTerm).toHaveBeenCalledTimes(1));
      expect(sent()).toMatchObject({ parent_type: "" });
    });

    it("offers a type named as the none choice's value, and sends its name", async () => {
      const { onClose } = open(term("entity_type", "lambda"), [...listed, term("entity_type", "-")]);
      await choose("Parent type", "-");
      expect(screen.getByLabelText("Parent type")).toHaveTextContent("-");
      await save();
      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
      expect(sent()).toMatchObject({ parent_type: "-" });
    });

    it("says when no other accepted type can be picked", () => {
      open(service, [service, draft]);
      expect(screen.getByLabelText("Parent type")).toHaveAccessibleDescription(
        "No other accepted entity type to pick.",
      );
      cleanup();
      open(null, listed);
      expect(screen.queryByText("No other accepted entity type to pick.")).toBeNull();
    });

    it("puts the server's refusal of the parent type on its field, and of a move to pending on Status", async () => {
      const words = "Not registered: lambda > worker would put 4 parent types above lambda; a type has at most 3.";
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "VALIDATION_FAILED",
          message: words,
          detail: { reason: "parent_type_depth", field: "parent_type", chain: ["lambda", "worker"] },
        }),
      );
      open(term("entity_type", "lambda"), listed);
      await choose("Parent type", "worker, a kind of microservice");
      await save();
      await waitFor(() =>
        expect(screen.getByLabelText("Parent type")).toHaveAccessibleDescription(expect.stringContaining(words)),
      );
      // the server's sentence alone, with no lead-in of the dashboard's own
      expect(screen.getByText(words)).toBeInTheDocument();
      cleanup();
      const children =
        "Not registered: service is the parent type of microservice; choose another parent type for it first, or move it to pending too.";
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "VALIDATION_FAILED",
          message: children,
          detail: { reason: "type_has_children", field: "status", children: ["microservice"] },
        }),
      );
      open(service, listed);
      await choose("Status", "Pending");
      await save();
      await waitFor(() =>
        expect(screen.getByLabelText("Status")).toHaveAccessibleDescription(expect.stringContaining(children)),
      );
      expect(screen.getByText(children)).toBeInTheDocument();
    });

    it("asks what becomes of the subtypes of a type set to Retired, saving nothing", async () => {
      const { onSubtypes, onClose } = open(service, listed);
      await choose("Status", "Retired");
      await save();
      expect(onSubtypes).toHaveBeenCalledWith(service, ["microservice"]);
      expect(onClose).toHaveBeenCalled();
      expect(registerOntologyTerm).not.toHaveBeenCalled();
      cleanup();
      // a list read before the subtype was added: the server's refusal names it
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "VALIDATION_FAILED",
          message: "Not registered: service is the parent type of microservice.",
          detail: { reason: "type_has_children", field: "status", children: ["microservice"] },
        }),
      );
      const stale = open(service, [service, draft]);
      await choose("Status", "Retired");
      await save();
      await waitFor(() => expect(stale.onSubtypes).toHaveBeenCalledWith(service, ["microservice"]));
      expect(stale.onClose).toHaveBeenCalled();
    });

    it("says the save kept everything but the parent type on a server a release behind", async () => {
      vi.mocked(registerOntologyTerm).mockRejectedValueOnce(
        new NotAppliedError("namespace.register_ontology", ["parent_type"], { labels: { parent_type: "Parent type" } }),
      );
      const { onClose, onSaved } = open(term("entity_type", "lambda"), listed);
      await choose("Parent type", "service");
      await save();
      await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
      expect(toast).toHaveBeenCalledWith(
        "Saved without the parent type: this server does not support parent types yet; try again after its upgrade.",
        "info",
      );
      expect(onSaved).toHaveBeenCalledTimes(1);
    });

    // Fails if an older server's refusal of the parent_type key stays a failure of the line.
    it("asks the line again without the parent type a server a release behind refuses", async () => {
      vi.mocked(previewOntologyEntry).mockImplementation(async (_scope, entry) => {
        if ("parent_type" in entry)
          throw new ApiError({
            status: 422,
            code: "VALIDATION_FAILED",
            message: "Input validation failed",
            detail: { errors: [{ loc: ["body", "entry", "parent_type"], msg: "Extra inputs are not permitted" }] },
          });
        return line();
      });
      open(term("entity_type", "lambda"), listed);
      await choose("Parent type", "service");
      const calls = () => vi.mocked(previewOntologyEntry).mock.calls.map((c) => c[1]);
      await waitFor(() => expect(calls().some((entry) => "parent_type" in entry)).toBe(true), PAST_WAIT);
      await waitFor(() => expect(calls().at(-1)).not.toHaveProperty("parent_type"), PAST_WAIT);
      await waitFor(() => expect(screen.getByText("- Customer (entity type): A paying account.")).toBeInTheDocument());
      expect(screen.queryByText(/^Couldn't render the preview/)).toBeNull();
    });
  });

  it("has no axe violations, adding a term or editing a relation with refs and an attribute", async () => {
    open(null);
    expect(await axeViolations(screen.getByRole("dialog", { name: "Add term" }))).toEqual([]);
    cleanup();
    open({
      ...seedFixes,
      origin: "namespace",
      code_refs: ["acme/app:src/fix.py#Fix"],
      code_refs_declared: ["0a1b2c3d4e:src/fix.py#Fix"],
      attributes: [{ name: "reason", type: "enum", enum: ["manual"], required: false }],
    });
    const dialog = screen.getByRole("dialog", { name: "Relation fixes" });
    expect(within(dialog).getByLabelText("Attribute 1 values")).toHaveValue("manual");
    expect(await axeViolations(dialog)).toEqual([]);
  });
});
