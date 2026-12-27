import { act, cleanup, render, screen, waitFor, within } from "../../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  MyNamespaceEntry,
  NamespaceWorklist,
  WhoAmI,
  WorklistEntry,
  WorklistItem,
  WorklistKind,
  WorklistNotListed,
} from "../../../api";
import type { CorrectionRow } from "../../../api/corrections";
import { ApiError } from "../../../lib/errors";
import { resetNamespaceRoleCache } from "../../../lib/namespaceRole";
import { useStore } from "../../../lib/state";
import { axeViolations } from "../../../test/axe";
import { InsightsHarness, resetInsights } from "../../../test/insights";
import { useChat, type Turn } from "../chatStore";
import { cardLine, readCard } from "./cardStore";
import { storedCard, type TurnCard } from "./types";

// The worklist starter's card: `namespace.worklist` for the current org and namespace with
// the op's defaults. One section per kind that holds a waiting row, each row with its
// writer and how often its key was served; a conflict or stale row opens the memory
// drawer under its writer's identity, a proposal opens its address in the Review queue.
// A waiting thing that is not a memory row is an entry, drawn by its label, state and age;
// a kind the answer did not read for the caller is one line with no number. Where the
// answer lists the correction kind, the card's read also reads the newest correction and
// keeps it with the card. The card settles nothing.

const kind = (name: string, total: number, over: Partial<WorklistKind> = {}): WorklistKind => ({
  kind: name,
  total,
  truncated: false,
  reason: `Why a ${name} row waits.`,
  settle_op: "conflicts.resolve",
  settle_role: "admin",
  ...over,
});

// A version no other number of the fixture contains.
const VERSION = 4242424242;

const item = (over: Partial<WorklistItem>): WorklistItem => ({
  kind: "conflict",
  memory_key: "deploy/window",
  memory_id: "c1",
  version: VERSION,
  agent: "sre-agent",
  user_id: "-",
  session_id: "-",
  source_class: "direct",
  sensitivity: "normal",
  updated_at: "2026-09-18T08:00:00",
  served_count: 12,
  served_agents: 3,
  last_served_at: "2026-09-19T07:00:00",
  used_count: 0,
  harm_count: 0,
  verified_by: "",
  verified_at: null,
  ...over,
});

// A revision no other number of the fixture contains.
const REVISION = 5151515151;

/** A waiting thing that is not a memory row, of a kind the card has no name for. */
const entry = (over: Partial<WorklistEntry> = {}): WorklistEntry => ({
  kind: "audit_note",
  target_kind: "document",
  target_key: "docs/runbook.md",
  agent: "-",
  ref: "r-1",
  revision: REVISION,
  state: "needs_evidence",
  label: "Runbook is out of date",
  waiting_since: "2026-09-12T08:00:00",
  ...over,
});

/** An item under stewardship whose review waits, as the `review` kind lists it. */
const review = (key: string, over: Partial<WorklistEntry> = {}): WorklistEntry =>
  entry({
    kind: "review",
    target_kind: "memory",
    target_key: key,
    agent: "docs",
    ref: "",
    revision: null,
    state: "overdue",
    label: key,
    ...over,
  });

/** A name whose definitions disagree, as the `definition_dispute` kind lists it: its
 *  address is its first name and its label every name. */
const dispute = (name: string, names: string[] = [name], over: Partial<WorklistEntry> = {}): WorklistEntry =>
  entry({
    kind: "definition_dispute",
    target_kind: "definition",
    target_key: name,
    agent: "-",
    ref: "",
    revision: null,
    state: "suspected",
    label: names.join(", "),
    ...over,
  });

/** A skill's open draft, as the `skill_draft` kind lists it. */
const draft = (name: string, revision: number): WorklistEntry =>
  entry({
    kind: "skill_draft",
    target_kind: "skill",
    target_key: name,
    agent: "-",
    ref: name,
    revision,
    state: "draft",
    label: name,
  });

/** A regression suite whose draft cases wait, as the `suite_draft` kind lists it: named
 *  by the suite, with how many of its drafts wait as the label. */
const suiteDrafts = (suite: string, label: string): WorklistEntry =>
  entry({
    kind: "suite_draft",
    target_kind: "suite",
    target_key: suite,
    agent: "-",
    ref: suite,
    revision: null,
    state: "pending",
    label,
  });

/** An entity kind with open entity suggestions, as the `entity_suggestion` kind lists it. */
const entityKind = (name: string, open: number): WorklistEntry =>
  entry({
    kind: "entity_suggestion",
    target_kind: "entity_kind",
    target_key: name,
    agent: "-",
    ref: "",
    revision: null,
    state: "open",
    label: name,
    open_count: open,
  });

const SUITE_DRAFTS = (total: number) =>
  kind("suite_draft", total, { settle_op: "knowledge.suites.publish", settle_role: "admin", listing_role: "admin" });

/** A channel waiting for its notice, as the `channel_pending_notice` kind lists it: its
 *  target is the Slack source, its ref the channel's id, its label the channel's name. */
const waitingChannel = (source: string, id: string, name: string): WorklistEntry =>
  entry({
    kind: "channel_pending_notice",
    target_kind: "channel",
    target_key: source,
    agent: "-",
    ref: id,
    revision: null,
    state: "pending_notice",
    label: `#${name}`,
  });

/** An answer the curator drafted, as the `curator_draft` kind lists it: its ref is the
 *  candidate, its label the draft's key, and it carries no text. */
const drafted = (key: string, candidate: string): WorklistEntry =>
  entry({
    kind: "curator_draft",
    target_kind: "memory",
    target_key: key,
    agent: "curator",
    ref: candidate,
    revision: null,
    state: "pending",
    label: key,
  });

/** A fact whose cited document changed or is gone, as the `evidence_changed` kind lists it. */
const cited = (id: string, state: string | undefined, over: Partial<WorklistItem> = {}): WorklistItem =>
  item({ kind: "evidence_changed", memory_id: id, memory_key: `refunds/${id}`, agent: "docs-agent", state, ...over });

const CHANGED_KIND = { settle_op: "memory.update_by_id", settle_role: "writer" };

/** An open problem report, as the `report` kind lists it: its label is the report's
 *  kind as the wire spells it, and it names a target only when the answer serves one. */
const report = (ref: string, over: Partial<WorklistEntry> = {}): WorklistEntry =>
  entry({
    kind: "report",
    target_kind: "memory",
    target_key: "policy/refunds",
    agent: "-",
    ref,
    revision: null,
    state: "open",
    label: "incorrect",
    ...over,
  });

/** A correction that waits, as the `correction` kind lists it: named by its id, with a
 *  label only for a plan applied in part. */
const correction = (ref: string, over: Partial<WorklistEntry> = {}): WorklistEntry =>
  entry({
    kind: "correction",
    target_kind: "correction",
    target_key: ref,
    agent: "-",
    ref,
    revision: null,
    state: "interrupted",
    label: "",
    ...over,
  });

const CORRECTIONS = (total: number) =>
  kind("correction", total, { settle_op: "knowledge.corrections.apply", listing_role: "writer" });

/** The newest correction as `knowledge.corrections.list` serves it. */
const listed = (over: Partial<CorrectionRow> = {}): CorrectionRow => ({
  correction_id: "cor-00000000000000000009-01",
  state: "closed",
  result: "awaiting_review",
  plan_state: "partly_applied",
  plan_items: 3,
  applied_items: 1,
  opened_by: "human:ada",
  attempt: 1,
  cost_usd: 0.12,
  interrupted: false,
  opened_at: "2026-09-18T08:00:00",
  updated_at: "2026-09-19T07:00:00",
  ...over,
});

const lastLine = (card: HTMLElement) => card.querySelector("[data-last-correction]");

const withheld = (name: string): WorklistNotListed => ({ kind: name, cause: "role", listing_role: "admin", code: "" });
const unread = (name: string): WorklistNotListed => ({
  kind: name,
  cause: "unavailable",
  listing_role: "viewer",
  code: "OVERLOADED",
});

// The answer of a server that sends no entry and names no kind it did not list.
const WORKLIST: NamespaceWorklist = {
  org: "dev",
  namespace: "team-alerts",
  computed_at: "2026-09-19T08:00:00",
  window_days: 30,
  kinds: [
    kind("conflict", 12, { truncated: true, reason: "The row contradicts another live row." }),
    kind("proposal", 1, { reason: "The row was written as a proposal.", settle_op: "memory.proposal_decide" }),
    kind("stale_verification", 0, { reason: "The verification went stale.", settle_op: "memory.verify" }),
  ],
  items: [
    // Two live copies of one key, written by two identities.
    item({ memory_id: "c1", agent: "sre-agent", used_count: 4, harm_count: 1 }),
    item({ memory_id: "c2", agent: "release-bot", user_id: "ada" }),
    item({
      kind: "proposal",
      memory_id: "p1",
      memory_key: "oncall/rota",
      agent: "curator",
      served_count: 0,
      served_agents: 0,
      last_served_at: null,
    }),
  ],
  served_recorded: true,
  served_covers: "The served count holds retrieval reads by a named agent or consumer.",
};

vi.mock("../../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../api")>();
  return {
    ...actual,
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => false,
    namespaceWorklist: vi.fn(async () => WORKLIST),
    // The read the memory drawer's "Served revisions" section makes.
    getRevisionRuns: vi.fn(),
  };
});
vi.mock("../../../api/corrections", () => ({ listCorrections: vi.fn(async () => ({ items: [] })) }));
// A question's text, which the worklist entry does not carry.
vi.mock("../../../api/tasks", () => ({
  listTasks: vi.fn(async () => ({ tasks: [], truncated: false, ignoredArgs: [] })),
}));
import { getRevisionRuns, listMine, namespaceWorklist } from "../../../api";
import { listCorrections } from "../../../api/corrections";
import { listTasks } from "../../../api/tasks";
import { invalidateShared } from "../../../lib/sharedReads";
import { ServedRevisions } from "../../../flows/ServedRevisions";

const GRADED_COVERS =
  "A grade is its run's: a failed run that was served this key does not show the key caused the failure.";

// The answer of a server that reads the stewards and the runs: one conflict, served to
// seven runs stored in the namespace, with nobody named as its steward.
const evidenced = (over: Partial<WorklistItem> = {}): WorklistItem =>
  item({
    used_count: 4,
    harm_count: 1,
    steward: "",
    responsible: "",
    steward_problem: "",
    runs: 7,
    runs_examined: 7,
    runs_readable: 7,
    grades: { pass: 3, fail: 2, ungraded: 2 },
    runs_sampled: false,
    ...over,
  });

const evidence = (over: Partial<WorklistItem> = {}, answer: Partial<NamespaceWorklist> = {}): NamespaceWorklist => ({
  ...WORKLIST,
  kinds: [kind("conflict", 1)],
  items: [evidenced(over)],
  served_total: 240,
  runs_evidence: "recorded",
  graded_covers: GRADED_COVERS,
  fallback_steward: "",
  fallback_problem: "",
  ...answer,
});

/** The text of each line under a row's key. */
const linesOf = (row: HTMLElement) => [...row.querySelectorAll("p")].map((p) => p.textContent ?? "");
const stewardOf = (row: HTMLElement) => row.querySelector("[data-steward]")?.textContent ?? null;
const UNREAD = { runs: null, runs_examined: null, runs_readable: null, grades: null, runs_sampled: null };

const row = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team-alerts"],
};

const STARTER = "What waits for a decision here?";
const ADMIN_LINE = "A namespace admin resolves conflicts and decides proposals in the Review queue.";
// A line the card no longer draws: every Review queue kind of the worklist has a section.
const NOT_LISTED_HERE = /not listed here/;
const ABSENT = "The worklist is not available on this deployment yet.";

/** Choose the worklist starter; the card, once its read landed. */
async function openWorklist(answer: NamespaceWorklist = WORKLIST) {
  vi.mocked(namespaceWorklist).mockResolvedValueOnce(answer);
  render(<InsightsHarness />);
  await userEvent.click(await screen.findByRole("button", { name: STARTER }));
  const card = await screen.findByTestId("assistant-card");
  await within(card).findByTestId("assistant-card-provenance");
  return card;
}

/** A kind's section of the card, by its heading. */
const section = (card: HTMLElement, heading: string) =>
  within(card).getByRole("heading", { name: heading }).closest("section") as HTMLElement;

const rowsOf = (card: HTMLElement, heading: string) => within(section(card, heading)).getAllByRole("listitem");

/** The line under a kind's rows that says how many of it show; null for a kind shown whole. */
const cutLine = (card: HTMLElement, heading: string) =>
  section(card, heading).querySelector<HTMLElement>("[data-cut] [role=status]");

/** The card's block of notes, by its lead-in; null for an answer that carries none. */
const MISSING = "Part of this answer is missing:";
const notesOf = (root: HTMLElement) => within(root).queryByText(MISSING)?.closest<HTMLElement>("[role=status]") ?? null;

const UNREAD_NOTE = "namespace.worklist: kind_unavailable (review)";
const RUNS_NOTE = "namespace.worklist: runs_unavailable";
const DISPUTES_NOTE = "memory.definitions.disputes: reports_unread (TimeoutError)";

/** `n` conflicts, each under its own key, from the `from`th. */
const conflicts = (n: number, from = 0, over: Partial<WorklistItem> = {}): WorklistItem[] =>
  Array.from({ length: n }, (_, i) =>
    item({ memory_id: `c${from + i}`, memory_key: `deploy/window-${from + i}`, ...over }),
  );

/** The card's first answer for a kind that holds more than it lists: ten conflicts of
 *  `total`, and the one proposal. */
const cut = (total = 12, over: Partial<NamespaceWorklist> = {}): NamespaceWorklist => ({
  ...WORKLIST,
  kinds: [
    kind("conflict", total, { truncated: true, reason: "The row contradicts another live row." }),
    WORKLIST.kinds[1],
  ],
  items: [...conflicts(10), WORKLIST.items[2]],
  ...over,
});

/** The answer to List all: every kind is counted, and only the conflicts are listed. */
const whole = (
  items: WorklistItem[],
  kindOver: Partial<WorklistKind> = {},
  over: Partial<NamespaceWorklist> = {},
): NamespaceWorklist => ({
  ...WORKLIST,
  kinds: [
    kind("conflict", items.length, { reason: "The row contradicts another live row.", ...kindOver }),
    WORKLIST.kinds[1],
  ],
  items,
  ...over,
});

/** The keys of a kind's rows, in the order drawn. */
const keysOf = (card: HTMLElement, heading: string) =>
  rowsOf(card, heading).map((li) => li.querySelector(".font-mono")?.textContent);

const listAll = (card: HTMLElement, name = "List all: Conflicts") =>
  within(section(card, "Conflicts")).getByRole("button", { name });

/** A stored conversation whose one turn is a worklist card read with `data`. */
function restore(data: NamespaceWorklist) {
  const stored = storedCard({ op: "namespace.worklist", args: {}, data, readAt: 1 });
  expect(stored.data).toEqual(data);
  const turn: Turn = { id: "w1", question: STARTER, answer: "", state: "card", card: stored, at: 1 };
  useChat.setState({ id: "c1", namespace: "team-alerts", turns: [turn] });
}

const NARROWED = "Your token is limited to one user or session; the worklist needs a token for the whole namespace.";
const ROLE_LOADING = "Your role on this namespace is still loading.";

// A signed-in token with these claims; the page reads its scope from them, unverified.
const b64 = (o: object) => btoa(JSON.stringify(o)).replace(/=+$/, "");
const token = (claims: object) => `${b64({ alg: "HS256" })}.${b64({ sub: "ada", ...claims })}.sig`;

describe("Assistant: the worklist card", () => {
  beforeEach(() => {
    resetInsights();
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    invalidateShared();
    useStore.setState({
      authed: true,
      whoami: person,
      myNamespaces: [row("team-alerts", "admin")],
      identity: { org: "dev", namespace: "team-alerts", agent: "loom-ui" },
      view: "memories",
      inspectedMemoryKey: null,
      inspectedAgent: "",
      inspectedOwner: null,
    });
  });
  afterEach(() => {
    cleanup();
    resetInsights();
    localStorage.clear();
    useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
  });

  it("lists each kind with its reason and its count", async () => {
    const card = await openWorklist();
    // The read carries the panel's org and namespace and the op's defaults: no window, no
    // limit and no kinds.
    expect(vi.mocked(namespaceWorklist).mock.calls[0][0]).toEqual({ org: "dev", namespace: "team-alerts" });
    expect(vi.mocked(namespaceWorklist).mock.calls[0][1]).not.toHaveProperty("limit");
    expect(vi.mocked(namespaceWorklist).mock.calls[0][1]).not.toHaveProperty("kinds");
    expect(within(card).getByRole("heading", { name: "Worklist" })).toBeInTheDocument();

    // A kind with waiting rows is a section, in the answer's order; an empty one is not drawn.
    const headings = within(card)
      .getAllByRole("heading", { level: 4 })
      .map((h) => h.textContent);
    expect(headings).toEqual(["Conflicts", "Proposals"]);
    expect(within(card).queryByRole("heading", { name: "Stale verifications" })).toBeNull();

    // More rows wait than are listed: the heading counts all of them, and the line under
    // the rows says how many show, beside the control that reads the rest.
    const conflicts = section(card, "Conflicts");
    expect(conflicts).toHaveTextContent("12 conflicts");
    expect(cutLine(card, "Conflicts")).toHaveTextContent(/^Showing 2 of 12$/);
    expect(within(conflicts).getByRole("button", { name: "List all: Conflicts" })).toHaveTextContent(/^List all$/);
    expect(conflicts).toHaveTextContent("The row contradicts another live row.");
    expect(rowsOf(card, "Conflicts")).toHaveLength(2);
    const proposals = section(card, "Proposals");
    expect(proposals).toHaveTextContent("1 proposals");
    expect(proposals).not.toHaveTextContent(/listed|Showing/);
    expect(within(proposals).queryByRole("button", { name: /^List all/ })).toBeNull();
    expect(proposals).toHaveTextContent("The row was written as a proposal.");

    // A served key says how often and by how many; an unserved one says so.
    const [first] = rowsOf(card, "Conflicts");
    expect(first).toHaveTextContent("Served 12× to 3 agents in the last 30 days");
    expect(first).toHaveTextContent("used 4×, harm 1× (this row, all time)");
    expect(first).toHaveTextContent("last written");
    const [proposal] = rowsOf(card, "Proposals");
    expect(proposal).toHaveTextContent("No agent read in the last 30 days");
    expect(proposal).not.toHaveTextContent("this row, all time");

    expect(card).not.toHaveTextContent(NOT_LISTED_HERE);
    // The live region's line counts every waiting row, listed or not.
    expect(cardLine("namespace.worklist", WORKLIST)).toBe("Worklist: 13 waiting.");
    // The card settles nothing.
    expect(within(card).queryByRole("button", { name: /resolve|accept|reject|verify/i })).toBeNull();
    expect(await axeViolations(card)).toEqual([]);
  });

  it("shows a kind's reason as the server words it", async () => {
    // A sentence the card holds no copy of: who may settle a kind is the server's to say.
    const reason =
      "Both rows stay marked until the pair is settled. An admin of the namespace settles it; in an agent's own namespace that agent settles it too.";
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [kind("conflict", 2, { reason }), ...WORKLIST.kinds.slice(1)],
    });
    const conflicts = section(card, "Conflicts");
    expect(within(conflicts).getByText(reason)).toBeInTheDocument();
    expect(conflicts).not.toHaveTextContent("The row contradicts another live row.");
  });

  it("a conflict row opens the drawer under the writer's identity", async () => {
    const card = await openWorklist();
    const [first, second] = rowsOf(card, "Conflicts");
    await userEvent.click(within(second).getByRole("button", { name: "Open memory deploy/window" }));
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "deploy/window",
      inspectedAgent: "release-bot",
      inspectedOwner: { user_id: "ada", session_id: "-" },
    });
    // The shared copy is named as such, not left to the caller's own user and session.
    await userEvent.click(within(first).getByRole("button", { name: "Open memory deploy/window" }));
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "deploy/window",
      inspectedAgent: "sre-agent",
      inspectedOwner: { user_id: "-", session_id: "-" },
    });
  });

  it("a proposal row links to the proposal's address in the Review queue", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist();
    const [proposal] = rowsOf(card, "Proposals");
    expect(within(proposal).queryByRole("button", { name: "Open memory oncall/rota" })).toBeNull();
    await userEvent.click(
      within(proposal).getByRole("button", { name: "Open proposal oncall/rota in the Review queue" }),
    );
    expect(navigate).toHaveBeenCalledWith("admin:review_queue", { query: { tab: "proposals", key: "oncall/rota" } });
    expect(useStore.getState().inspectedMemoryKey).toBeNull();
  });

  it("copies of a key are told apart by their writer", async () => {
    const card = await openWorklist();
    const [first, second] = rowsOf(card, "Conflicts");
    expect(first).toHaveTextContent("deploy/window");
    expect(second).toHaveTextContent("deploy/window");
    expect(first).toHaveTextContent("sre-agent");
    expect(first).not.toHaveTextContent("release-bot");
    expect(first).not.toHaveTextContent("ada");
    expect(second).toHaveTextContent("release-bot");
    // A row filed under a user names it beside the agent.
    expect(second).toHaveTextContent("ada");
    expect(second).not.toHaveTextContent("sre-agent");
    // The copies of a key share its count.
    for (const copy of [first, second]) expect(copy).toHaveTextContent("Served 12× to 3 agents in the last 30 days");
  });

  it("a stale row names who verified it", async () => {
    // One conflicted row with a stale verification is an item under both kinds.
    const stale = { memory_id: "s1", memory_key: "runbook/failover", verified_by: "human:ada" };
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [kind("conflict", 1), kind("proposal", 0), kind("stale_verification", 1)],
      items: [
        item({ ...stale, verified_at: "2026-09-10T08:00:00" }),
        item({ ...stale, kind: "stale_verification", verified_at: "2026-09-10T08:00:00" }),
      ],
    });
    const [row] = rowsOf(card, "Stale verifications");
    expect(row).toHaveTextContent("verified by human:ada");
    expect(within(row).getAllByRole("time")).toHaveLength(2);
    expect(within(row).getByRole("button", { name: "Open memory runbook/failover" })).toBeInTheDocument();
    expect(section(card, "Conflicts")).not.toHaveTextContent("verified by");
  });

  it("a kind the card does not know renders by its words with no link", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("needs_owner", 1, { reason: "The row has no owner." })],
      items: [...WORKLIST.items, item({ kind: "needs_owner", memory_id: "n1", memory_key: "orphan/key" })],
    });
    const unknown = section(card, "Needs owner");
    expect(unknown).toHaveTextContent("The row has no owner.");
    expect(unknown).toHaveTextContent("orphan/key");
    expect(within(unknown).queryByRole("button")).toBeNull();
    // The kinds it knows keep their links.
    expect(within(section(card, "Conflicts")).getAllByRole("button", { name: /^Open memory/ })).toHaveLength(2);
  });

  it("says no read is recorded when served_recorded is false", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      served_recorded: false,
      items: WORKLIST.items.map((i) => ({ ...i, served_count: 0, served_agents: 0, last_served_at: null })),
    });
    expect(card).toHaveTextContent(
      "No agent read is recorded in this namespace in the last 30 days; the order is by last write.",
    );
    // A count the namespace does not record is not a row's own zero.
    for (const li of within(card).getAllByRole("listitem")) {
      expect(li).not.toHaveTextContent("No agent read in the last");
      expect(li).not.toHaveTextContent("Served");
    }
  });

  it("says nothing waits when every kind is empty", async () => {
    const empty = { ...WORKLIST, kinds: WORKLIST.kinds.map((k) => ({ ...k, total: 0, truncated: false })), items: [] };
    const card = await openWorklist(empty);
    expect(within(card).getByRole("status")).toHaveTextContent("Nothing waits for a decision in this namespace.");
    expect(within(card).queryAllByRole("heading", { level: 4 })).toHaveLength(0);
    expect(within(card).queryAllByRole("listitem")).toHaveLength(0);
    expect(card).not.toHaveTextContent(NOT_LISTED_HERE);
    expect(cardLine("namespace.worklist", empty)).toBe("Worklist: nothing waiting.");
  });

  it("shows the admin link only to a namespace admin on a linked card", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist();
    expect(card).not.toHaveTextContent(ADMIN_LINE);
    await userEvent.click(within(card).getByRole("button", { name: "Open in Review queue" }));
    expect(navigate).toHaveBeenCalledWith("admin:review_queue", { query: { tab: "conflicts" } });

    // The header moved to another namespace: the page it would open is not this card's.
    act(() => useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } }));
    expect(within(card).queryByRole("button", { name: "Open in Review queue" })).toBeNull();
    expect(within(card).queryByRole("button", { name: /^Open (memory|proposal)/ })).toBeNull();
    expect(section(card, "Conflicts")).toHaveTextContent("deploy/window");
    expect(section(card, "Proposals")).toHaveTextContent("oncall/rota");
    cleanup();
    resetInsights();

    // A viewer reads who settles the rows, and gets no link to the admin's page.
    useStore.setState({
      myNamespaces: [row("team-alerts", "viewer")],
      identity: { org: "dev", namespace: "team-alerts", agent: "loom-ui" },
    });
    resetNamespaceRoleCache();
    const viewers = await openWorklist();
    expect(viewers).toHaveTextContent(ADMIN_LINE);
    expect(within(viewers).queryByRole("button", { name: "Open in Review queue" })).toBeNull();
  });

  it("marks a high-sensitivity row and never prints the version", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      items: WORKLIST.items.map((i) => (i.memory_id === "c2" ? { ...i, sensitivity: "high" } : i)),
    });
    const [first, second] = rowsOf(card, "Conflicts");
    expect(second).toHaveTextContent("high sensitivity");
    expect(first).not.toHaveTextContent("high sensitivity");
    expect(card).not.toHaveTextContent(String(VERSION));
  });

  it("a narrowed token is told why and no request is sent", async () => {
    localStorage.setItem("loom_token_v1", token({ read_user_id: "ada" }));
    render(<InsightsHarness />);
    const starter = await screen.findByRole("button", { name: STARTER });
    expect(starter).toHaveAttribute("aria-disabled", "true");
    expect(starter).toHaveAccessibleDescription(
      "Your token is limited to one user or session; the worklist needs a token for the whole namespace.",
    );
    await userEvent.click(starter);
    expect(screen.queryByTestId("assistant-card")).toBeNull();
    expect(namespaceWorklist).not.toHaveBeenCalled();
  });

  it("says the worklist is not available when the server lacks the op", async () => {
    vi.mocked(namespaceWorklist).mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    render(<InsightsHarness />);
    await userEvent.click(await screen.findByRole("button", { name: STARTER }));
    const line = await screen.findByTestId("assistant-card-refused");
    expect(line).toHaveTextContent("The worklist is not available on this deployment yet.");
    // A stated result, not a failure: muted, no alert, and nothing to read again.
    expect(line).not.toHaveAttribute("role");
    const card = screen.getByTestId("assistant-card");
    expect(within(card).queryByRole("button", { name: "Read again" })).toBeNull();
    expect(namespaceWorklist).toHaveBeenCalledTimes(1);
    // The stored copy keeps the line and not the state: a later visit, which may find the
    // op served, offers the read again.
    const shown = useChat.getState().turns[0].card as TurnCard;
    expect(shown.absent).toBe(true);
    expect(storedCard(shown)).toMatchObject({ error: line.textContent, failed: false });
    expect(storedCard(shown)).not.toHaveProperty("absent");
  });

  it("hands the focus to the card's heading when a read again finds the op absent", async () => {
    // A conversation opened again: its stored card keeps the line and offers the read.
    const stored = storedCard({ op: "namespace.worklist", args: {}, error: ABSENT, failed: false, absent: true });
    const turn: Turn = { id: "w1", question: STARTER, answer: "", state: "card", card: stored, at: 1 };
    useChat.setState({ id: "c1", namespace: "team-alerts", turns: [turn] });
    vi.mocked(namespaceWorklist).mockRejectedValueOnce(new ApiError({ status: 404, code: "UNKNOWN_OP" }));
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    expect(within(card).getByTestId("assistant-card-refused")).toHaveTextContent(ABSENT);
    const again = within(card).getByRole("button", { name: "Read again" });
    await waitFor(() => expect(again).not.toHaveAttribute("aria-disabled"));
    await userEvent.click(again);
    // The server still lacks the op: the pressed button leaves with the answer.
    await waitFor(() => expect(within(card).queryByRole("button", { name: "Read again" })).toBeNull());
    expect(namespaceWorklist).toHaveBeenCalledTimes(1);
    expect(within(card).getByTestId("assistant-card-refused")).toHaveTextContent(ABSENT);
    expect(within(card).getByRole("heading", { name: "Worklist" })).toHaveFocus();
  });

  it("leaves the focus where it is when the op is found absent with the focus elsewhere", async () => {
    const stored = storedCard({ op: "namespace.worklist", args: {}, error: ABSENT, failed: false, absent: true });
    const turn: Turn = { id: "w1", question: STARTER, answer: "", state: "card", card: stored, at: 1 };
    useChat.setState({ id: "c1", namespace: "team-alerts", turns: [turn] });
    // The read is held until the person has moved on.
    let refuse: (e: unknown) => void = () => {};
    vi.mocked(namespaceWorklist).mockImplementationOnce(() => new Promise((_, reject) => (refuse = reject)));
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    const again = within(card).getByRole("button", { name: "Read again" });
    await waitFor(() => expect(again).not.toHaveAttribute("aria-disabled"));
    await userEvent.click(again);
    const starter = screen.getByRole("button", { name: STARTER });
    act(() => starter.focus());
    await act(async () => refuse(new ApiError({ status: 404, code: "UNKNOWN_OP" })));
    await waitFor(() => expect(within(card).queryByRole("button", { name: "Read again" })).toBeNull());
    expect(starter).toHaveFocus();
  });

  it("a failed read says so in the card, which offers another read", async () => {
    vi.mocked(namespaceWorklist).mockRejectedValueOnce(new Error("upstream timed out"));
    render(<InsightsHarness />);
    await userEvent.click(await screen.findByRole("button", { name: STARTER }));
    const line = await screen.findByTestId("assistant-card-refused");
    expect(line).toHaveTextContent("Couldn't read the worklist");
    expect(line).toHaveAttribute("role", "alert");
    await userEvent.click(screen.getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(namespaceWorklist).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("heading", { name: "Conflicts" })).toBeInTheDocument();
  });

  it("renders an entry with its label, state and age", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("audit_note", 2, { reason: "A report waits for an admin." })],
      entries: [entry(), entry({ ref: "r-2", label: "glossary/sla", target_key: "glossary/sla", agent: "docs-bot" })],
    });
    // A kind the card has no name for shows by its words, after the kinds of memory rows.
    const report = section(card, "Audit note");
    expect(report).toHaveTextContent("A report waits for an admin.");
    expect(report).toHaveTextContent("2 audit note");
    const [first, second] = rowsOf(card, "Audit note");
    expect(first).toHaveTextContent("Runbook is out of date");
    expect(first).toHaveTextContent("docs/runbook.md");
    // The state in words, then since when it waits.
    expect(first).toHaveTextContent("Needs evidence · waiting since");
    expect(within(first).getByRole("time")).toHaveAttribute("datetime", "2026-09-12T08:00:00.000Z");
    // No count, no value and no revision number; a target with no agent names none.
    expect(first).not.toHaveTextContent(String(REVISION));
    expect(first).not.toHaveTextContent(/Served|No agent read|last written/);
    expect(first.textContent).not.toMatch(/(^|\s)-(\s|$)/);
    // A label that is the key shows it once, and the agent beside it.
    expect(second.textContent?.match(/glossary\/sla/g)).toHaveLength(1);
    expect(second).toHaveTextContent("docs-bot");
    // A kind the card does not know opens nothing.
    expect(within(report).queryByRole("button")).toBeNull();
    expect(cardLine("namespace.worklist", { ...WORKLIST, kinds: [...WORKLIST.kinds, kind("audit_note", 2)] })).toBe(
      "Worklist: 15 waiting.",
    );
    expect(await axeViolations(card)).toEqual([]);
  });

  it("gives every entry a key of its own", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    // A memory and a document that share a key, an agent and a state.
    const same = { target_key: "glossary/sla", label: "glossary/sla", ref: "", agent: "-" };
    // One row resting on two changed upstreams, and on one of them by two relations.
    const rests = { kind: "upstream_changed", target_kind: "memory", target_key: "decisions/db", ref: "m-1" };
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("audit_note", 2), kind("upstream_changed", 3)],
      entries: [
        entry({ ...same, target_kind: "memory" }),
        entry({ ...same, target_kind: "document" }),
        entry({ ...rests, upstream: { key: "assumption/pg", relation: "depends_on" } }),
        entry({ ...rests, upstream: { key: "assumption/pg", relation: "derived_from" } }),
        entry({ ...rests, upstream: { key: "assumption/cache", relation: "depends_on" } }),
      ],
    });
    expect(rowsOf(card, "Audit note")).toHaveLength(2);
    expect(rowsOf(card, "Upstream changes")).toHaveLength(3);
    // Each opens the Upstream changes tab on its upstream.
    expect(
      within(card).getAllByRole("button", { name: "Open the changes to assumption/pg in the Review queue" }),
    ).toHaveLength(2);
    const duplicates = errors.mock.calls.filter((call) => call.map(String).join(" ").includes("same key"));
    errors.mockRestore();
    expect(duplicates).toEqual([]);
  });

  it("names a kind not shown to the role with no count", async () => {
    const answer = { ...WORKLIST, not_listed: [withheld("audit_note"), withheld("review")] };
    const card = await openWorklist(answer);
    const line = within(card).getByText("Audit note: not shown to your role (needs admin).");
    // Nothing says whether anything of the kind waits: no digit follows its name.
    expect(line.textContent).not.toMatch(/\d/);
    // A kind the card knows is named by its label.
    expect(within(card).getByText("Reviews: not shown to your role (needs admin).")).toBeInTheDocument();
    // A line under the sections, not a section with a blank count.
    expect(within(card).queryByRole("heading", { name: /^(Audit note|Reviews)$/ })).toBeNull();
    expect(section(card, "Proposals").compareDocumentPosition(line) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(cardLine("namespace.worklist", answer)).toBe("Worklist: 13 waiting; some kinds are not shown to your role.");
  });

  it("says a kind could not be read", async () => {
    const answer = { ...WORKLIST, not_listed: [unread("review")] };
    const card = await openWorklist(answer);
    const line = within(card).getByText("Reviews: could not be read.");
    expect(line.textContent).not.toMatch(/\d/);
    // The retry is the card's own: the line adds no control.
    expect(within(line).queryByRole("button")).toBeNull();
    expect(cardLine("namespace.worklist", answer)).toBe("Worklist: 13 waiting; some kinds could not be read.");
    // Both causes are said, the role first.
    expect(
      cardLine("namespace.worklist", { ...WORKLIST, not_listed: [unread("review"), withheld("audit_note")] }),
    ).toBe("Worklist: 13 waiting; some kinds are not shown to your role; some kinds could not be read.");
  });

  it.each([
    [
      "not shown to the role",
      withheld("audit_note"),
      "Audit note: not shown to your role (needs admin).",
      "; some kinds are not shown to your role.",
    ],
    ["unreadable", unread("audit_note"), "Audit note: could not be read.", "; some kinds could not be read."],
  ])("never says nothing waits while a kind is %s", async (_cause, missing, said, tail) => {
    const empty = {
      ...WORKLIST,
      kinds: WORKLIST.kinds.map((k) => ({ ...k, total: 0, truncated: false })),
      items: [],
      not_listed: [missing],
    };
    const card = await openWorklist(empty);
    const status = within(card).getByRole("status");
    expect(status).toHaveTextContent("Nothing waits in the kinds you can list.");
    expect(card).not.toHaveTextContent("Nothing waits for a decision in this namespace.");
    // The kind is named under the empty state.
    const line = within(card).getByText(said);
    expect(status.compareDocumentPosition(line) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(cardLine("namespace.worklist", empty)).toBe(`Worklist: nothing waiting in the kinds you can list${tail}`);
  });

  it("says at least for a capped kind", async () => {
    const capped = kind("audit_note", 40, { capped: true });
    const answer = { ...WORKLIST, kinds: [...WORKLIST.kinds, capped], entries: [entry()] };
    const card = await openWorklist(answer);
    // The read stopped at a cap: the total is a floor, and is not said as a count.
    expect(section(card, "Audit note")).toHaveTextContent("at least 40");
    expect(section(card, "Audit note")).not.toHaveTextContent("40 audit note");
    expect(cardLine("namespace.worklist", answer)).toBe("Worklist: at least 53 waiting.");
    cleanup();
    resetInsights();
    const cut = await openWorklist({
      ...answer,
      kinds: [...WORKLIST.kinds, { ...capped, truncated: true }],
      entries: [entry(), entry({ ref: "r-2" })],
    });
    expect(cutLine(cut, "Audit note")).toHaveTextContent(/^Showing 2 of at least 40$/);
    expect(section(cut, "Audit note")).not.toHaveTextContent("40 audit note");
  });

  it("shows five rows of a kind and the rest on request", async () => {
    const reviews = Array.from({ length: 8 }, (_, n) => review(`glossary/term-${n}`));
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("review", 8, { reason: "The review needs a person." })],
      entries: reviews,
    });
    expect(rowsOf(card, "Reviews")).toHaveLength(5);
    // A kind with five rows or fewer offers nothing more.
    expect(within(section(card, "Conflicts")).queryByRole("button", { name: /^Show the other/ })).toBeNull();
    await userEvent.click(within(section(card, "Reviews")).getByRole("button", { name: "Show the other 3 listed" }));
    const rows = rowsOf(card, "Reviews");
    expect(rows.map((r) => within(r).getByRole("button").textContent)).toEqual(reviews.map((r) => r.label));
    expect(within(card).queryByRole("button", { name: /^Show the other/ })).toBeNull();
    // The pressed button left: the focus is on the first row the press added.
    expect(within(rows[5]).getByRole("button", { name: "Open glossary/term-5 in the Review queue" })).toHaveFocus();
    // The rows were in the answer: nothing was read again.
    expect(namespaceWorklist).toHaveBeenCalledTimes(1);
  });

  it("moves the focus to a row that holds no link", async () => {
    const reports = Array.from({ length: 7 }, (_, n) => entry({ ref: `r-${n}`, label: `Report ${n}` }));
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("audit_note", 7)],
      entries: reports,
    });
    await userEvent.click(within(section(card, "Audit note")).getByRole("button", { name: "Show the other 2 listed" }));
    const rows = rowsOf(card, "Audit note");
    expect(rows).toHaveLength(7);
    expect(rows[5]).toHaveFocus();
  });

  it("renders an older server's answer as before", async () => {
    // No `entries`, no `not_listed`, no `listing_role` and no `capped`.
    for (const absent of ["entries", "not_listed", "unknown_kinds"]) expect(WORKLIST).not.toHaveProperty(absent);
    const card = await openWorklist();
    const headings = within(card)
      .getAllByRole("heading", { level: 4 })
      .map((h) => h.textContent);
    expect(headings).toEqual(["Conflicts", "Proposals"]);
    expect(cutLine(card, "Conflicts")).toHaveTextContent(/^Showing 2 of 12$/);
    expect(section(card, "Proposals")).toHaveTextContent("1 proposals");
    expect(rowsOf(card, "Conflicts")[0]).toHaveTextContent("Served 12× to 3 agents in the last 30 days");
    expect(card).not.toHaveTextContent(NOT_LISTED_HERE);
    expect(card).not.toHaveTextContent(
      /not shown to your role|could not be read|at least|Show the other|waiting since/,
    );
    expect(cardLine("namespace.worklist", WORKLIST)).toBe("Worklist: 13 waiting.");
    cleanup();
    resetInsights();
    // A field that is not a list is drawn as an answer without it.
    const broken = { ...WORKLIST, entries: null, not_listed: "report" } as unknown as NamespaceWorklist;
    const same = await openWorklist(broken);
    expect(
      within(same)
        .getAllByRole("heading", { level: 4 })
        .map((h) => h.textContent),
    ).toEqual(headings);
    expect(same).not.toHaveTextContent(/not shown to your role|could not be read/);
    expect(cardLine("namespace.worklist", broken)).toBe("Worklist: 13 waiting.");
  });

  it("an entry's link is text while the card's links are off", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("review", 1)],
      entries: [review("glossary/sla")],
    });
    const [row] = rowsOf(card, "Reviews");
    expect(within(row).getByRole("button", { name: "Open glossary/sla in the Review queue" })).toBeInTheDocument();
    // The header moved to another namespace: the tab it would open is not this card's.
    act(() => useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } }));
    expect(within(row).queryByRole("button")).toBeNull();
    expect(row).toHaveTextContent("glossary/sla");
    expect(row).toHaveTextContent("Overdue · waiting since");
  });

  it("keeps the listed kinds when one kind is unavailable", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [
        kind("conflict", 2),
        kind("stale_verification", 1),
        kind("proposal", 1, { settle_op: "memory.proposal_decide" }),
      ],
      items: [
        ...WORKLIST.items,
        item({ kind: "stale_verification", memory_id: "s1", memory_key: "runbook/failover", verified_by: "human:ada" }),
      ],
      entries: [],
      not_listed: [unread("review")],
    });
    // Every kind that was read keeps its section and its rows.
    expect(rowsOf(card, "Conflicts")).toHaveLength(2);
    expect(rowsOf(card, "Stale verifications")).toHaveLength(1);
    expect(rowsOf(card, "Proposals")).toHaveLength(1);
    expect(within(card).getByText("Reviews: could not be read.")).toBeInTheDocument();
    // One unread kind is not a failed card.
    expect(within(card).queryByTestId("assistant-card-refused")).toBeNull();
    expect(within(card).queryByRole("alert")).toBeNull();
    expect(card).not.toHaveTextContent(NOT_LISTED_HERE);
  });

  it("opens a review at its item on the Stewardship tab", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("review", 2, { settle_op: "stewardship.review", settle_role: "writer" })],
      entries: [
        review("glossary/sla", { state: "never_reviewed" }),
        review("runbooks/failover.md", { target_kind: "document", agent: "-", state: "out_of_date" }),
      ],
    });
    const [memory, doc] = rowsOf(card, "Reviews");
    // The states read as the Stewardship tab words them.
    expect(memory).toHaveTextContent("No review recorded · waiting since");
    expect(doc).toHaveTextContent("Changed since review · waiting since");
    expect(memory).toHaveTextContent("docs");
    await userEvent.click(within(memory).getByRole("button", { name: "Open glossary/sla in the Review queue" }));
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", {
      query: { tab: "stewardship", target_kind: "memory", target_key: "glossary/sla", target_agent: "docs" },
    });
    await userEvent.click(within(doc).getByRole("button", { name: "Open runbooks/failover.md in the Review queue" }));
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", {
      query: { tab: "stewardship", target_kind: "document", target_key: "runbooks/failover.md", target_agent: "-" },
    });
    expect(useStore.getState().inspectedMemoryKey).toBeNull();
    expect(await axeViolations(card)).toEqual([]);
  });

  it("opens a possibly stale section's document in the Library at its callout", async () => {
    const openDocument = vi.fn();
    useStore.setState({ openDocument });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [
        ...WORKLIST.kinds,
        kind("stale_section", 2, { settle_op: "knowledge.update_metadata", settle_role: "writer" }),
      ],
      entries: [
        entry({
          kind: "stale_section",
          target_kind: "document",
          target_key: "docs/setup.md",
          agent: "-",
          ref: "m-cfg",
          revision: null,
          state: "missing",
          label: "Setup > Config",
        }),
        entry({
          kind: "stale_section",
          target_kind: "document",
          target_key: "docs/run.md",
          agent: "-",
          ref: "m-doc",
          revision: null,
          state: "changed",
          label: "(whole document)",
        }),
      ],
    });
    const [config, whole] = rowsOf(card, "Possibly stale sections");
    expect(config).toHaveTextContent("docs/setup.md");
    expect(config).toHaveTextContent("Missing · waiting since");
    expect(whole).toHaveTextContent("Changed · waiting since");
    await userEvent.click(
      within(config).getByRole("button", { name: "Open Setup > Config of docs/setup.md in Documents" }),
    );
    expect(openDocument).toHaveBeenCalledExactlyOnceWith("docs/setup.md", { mark: "m-cfg" });
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when a possibly stale term opens Structure without its row, or the arrival takes
  // the focus to the page heading in place of the row.
  it("opens a possibly stale term in Settings → Structure at its row", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [
        ...WORKLIST.kinds,
        kind("stale_term", 2, { settle_op: "namespace.confirm_ontology", settle_role: "admin" }),
      ],
      entries: [
        entry({
          kind: "stale_term",
          target_kind: "ontology",
          target_key: "entity_type/Customer",
          ref: "entity_type/Customer",
          revision: null,
          state: "missing",
          label: "Customer",
        }),
        entry({
          kind: "stale_term",
          target_kind: "ontology",
          target_key: "relation_verb/works_at",
          ref: "relation_verb/works_at",
          revision: null,
          state: "renamed",
          label: "works_at",
        }),
      ],
    });
    const [customer, worksAt] = rowsOf(card, "Possibly stale terms");
    expect(customer).toHaveTextContent("Missing · waiting since");
    expect(worksAt).toHaveTextContent("Renamed · waiting since");
    await userEvent.click(within(customer).getByRole("button", { name: "Open Customer in Structure" }));
    expect(navigate).toHaveBeenLastCalledWith("setup", {
      query: { tab: "structure", term: "entity_type/Customer", filter: "stale" },
      arriveFocus: "term:entity_type/Customer",
    });
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when a misleading memory opens Clean up without its row, or the arrival takes the
  // focus to the page heading in place of the row.
  it("opens a misleading memory in Memories → Clean up at its row", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [
        ...WORKLIST.kinds,
        kind("misleading_memory", 1, { settle_op: "memory.update_by_id", settle_role: "writer" }),
      ],
      entries: [
        entry({
          kind: "misleading_memory",
          target_kind: "memory",
          target_key: "db/port",
          agent: "claude",
          ref: "id-1",
          revision: null,
          state: "open",
          label: "db/port",
        }),
      ],
    });
    const [row] = rowsOf(card, "Misleading memories");
    expect(row).toHaveTextContent("waiting since");
    await userEvent.click(within(row).getByRole("button", { name: "Open db/port in Clean up" }));
    expect(navigate).toHaveBeenLastCalledWith("clean-up", {
      query: { clean_up_key: "db/port", clean_up_id: "id-1" },
      arriveFocus: "clean-up:misleading:id-1",
    });
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when a disputed name opens nothing, opens the tab unfiltered, or its link is
  // named as any other entry's.
  it("opens a dispute at its name on the Definitions tab", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("definition_dispute", 1, { settle_op: "memory.update_by_id" })],
      entries: [dispute("active user", ["active user", "au"])],
    });
    const [row] = rowsOf(card, "Disputed definitions");
    // The label is every name; the address is the first, which the row shows once.
    expect(row).toHaveTextContent("active user, au");
    expect(row.textContent?.match(/active user/g)).toHaveLength(1);
    await userEvent.click(
      within(row).getByRole("button", { name: "Open the definitions of active user, au in the Review queue" }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", {
      query: { tab: "definitions", term: "active user" },
    });
    // The header moved to another namespace: the name is text.
    act(() => useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } }));
    expect(within(row).queryByRole("button")).toBeNull();
    expect(row).toHaveTextContent("active user, au");
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when a state reads as its wire word where the Definitions tab has words for it.
  it("shows a dispute's state in words", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("definition_dispute", 3)],
      entries: [
        dispute("arr"),
        dispute("churn", ["churn"], { state: "confirmed" }),
        dispute("mrr", ["mrr"], { state: "under_appeal" }),
      ],
    });
    const [suspected, confirmed, later] = rowsOf(card, "Disputed definitions");
    expect(suspected).toHaveTextContent("Needs review · waiting since");
    expect(confirmed).toHaveTextContent("Disagreement confirmed · waiting since");
    // A state a later server answers shows as its own word.
    expect(later).toHaveTextContent("Under appeal · waiting since");
    // A name that is the whole label shows once, and a dispute has no agent.
    expect(suspected.textContent?.match(/arr/g)).toHaveLength(1);
    expect(suspected.textContent).not.toMatch(/(^|\s)-(\s|$)/);
  });

  it("no longer says definitions are not listed", async () => {
    const card = await openWorklist();
    expect(card).not.toHaveTextContent(/definitions are decided/);
  });

  // Fails when a learning, a duplicate or a meeting or chat decision shows a wire word,
  // opens nothing or opens another tab than the one that lists it, or when the card still
  // says a kind is decided in the Review queue and not listed.
  it("names learnings, duplicates and meeting and chat decisions and opens their tabs", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [
        ...WORKLIST.kinds,
        kind("discussion_decision", 2, { settle_op: "decision.review", settle_role: "writer" }),
        kind("duplicate", 1, { settle_op: "memory.dedup_resolve", listing_role: "admin" }),
        kind("learning", 2, { settle_op: "learnings.review" }),
      ],
      items: [...WORKLIST.items, item({ kind: "duplicate", memory_id: "d1", memory_key: "deploy/window-2" })],
      entries: [
        entry({
          kind: "discussion_decision",
          target_kind: "memory",
          target_key: "decisions/freeze",
          agent: "loom-decisions",
          ref: "m-1",
          revision: null,
          state: "meeting",
          label: "decisions/freeze",
        }),
        entry({
          kind: "discussion_decision",
          target_kind: "memory",
          target_key: "decisions/oncall",
          agent: "loom-decisions",
          ref: "m-2",
          revision: null,
          state: "chat",
          label: "decisions/oncall",
        }),
        entry({
          kind: "learning",
          target_kind: "memory",
          target_key: "rules/review",
          agent: "bot",
          ref: "cand-9",
          revision: null,
          state: "memory_supporters",
          label: "rules/review",
        }),
        entry({
          kind: "learning",
          target_kind: "memory",
          target_key: "rules/later",
          agent: "bot",
          ref: "cand-10",
          revision: null,
          state: "later_seeder",
          label: "rules/later",
        }),
      ],
    });
    expect(card).not.toHaveTextContent(NOT_LISTED_HERE);

    const [meeting, chat] = rowsOf(card, "Meeting and chat decisions");
    expect(meeting).toHaveTextContent("From a meeting · waiting since");
    expect(chat).toHaveTextContent("From a Slack conversation · waiting since");
    await userEvent.click(
      within(chat).getByRole("button", { name: "Open the decision decisions/oncall in the Review queue" }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", {
      query: { tab: "meetings_chat", key: "decisions/oncall" },
    });

    const [duplicate] = rowsOf(card, "Duplicates");
    await userEvent.click(
      within(duplicate).getByRole("button", { name: "Open the duplicate deploy/window-2 in the Review queue" }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", { query: { tab: "duplicates" } });

    const [supported, later] = rowsOf(card, "Learnings");
    // The producer in the Learnings tab's words; one a later server names shows its name.
    expect(supported).toHaveTextContent("Backed by several writers · waiting since");
    expect(supported).not.toHaveTextContent("memory_supporters");
    expect(later).toHaveTextContent("later_seeder · waiting since");
    await userEvent.click(
      within(supported).getByRole("button", { name: "Open the learning rules/review in the Review queue" }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", { query: { tab: "learnings" } });
    expect(await axeViolations(card)).toEqual([]);

    // A role below the kinds' is told so, by each section's label.
    cleanup();
    resetInsights();
    const withheldCard = await openWorklist({
      ...WORKLIST,
      not_listed: [withheld("curator_draft"), withheld("duplicate")],
    });
    expect(
      within(withheldCard).getByText("Drafted answers: not shown to your role (needs admin)."),
    ).toBeInTheDocument();
    expect(within(withheldCard).getByText("Duplicates: not shown to your role (needs admin).")).toBeInTheDocument();
  });

  // Fails when a drafted answer opens nothing, the Learnings tab without its candidate, or
  // another candidate, when its state reads as the wire's word, or when the row shows more
  // than the draft's key.
  it("opens a drafted answer at its candidate", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("curator_draft", 2, { settle_op: "learnings.review", listing_role: "admin" })],
      entries: [drafted("faq/refund-window", "cand-1"), drafted("faq/vpn-setup", "cand-2")],
    });
    const [first, second] = rowsOf(card, "Drafted answers");
    expect(first).toHaveTextContent("Waiting for review · waiting since");
    expect(first).not.toHaveTextContent(/pending/i);
    // The key is the label and the address: it shows once.
    expect(first.textContent?.match(/faq\/refund-window/g)).toHaveLength(1);
    await userEvent.click(
      within(second).getByRole("button", { name: "Open the drafted answer faq/vpn-setup in the Review queue" }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", {
      query: { tab: "learnings", candidate: "cand-2" },
    });
    await userEvent.click(
      within(first).getByRole("button", { name: "Open the drafted answer faq/refund-window in the Review queue" }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", {
      query: { tab: "learnings", candidate: "cand-1" },
    });
    expect(useStore.getState().inspectedMemoryKey).toBeNull();
    expect(await axeViolations(card)).toEqual([]);
    // The header moved to another namespace: the key is text.
    act(() => useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } }));
    expect(within(first).queryByRole("button")).toBeNull();
    expect(first).toHaveTextContent("faq/refund-window");
  });

  // Fails when a proposed operation opens anything but the Definitions tab, where it is
  // approved, or its state reads as the wire's word.
  it("opens a proposed operation on the Definitions tab", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("live_operation", 1, { settle_op: "learnings.review", listing_role: "admin" })],
      entries: [
        entry({
          kind: "live_operation",
          target_kind: "live_source",
          target_key: "orders",
          agent: "-",
          ref: "cand-9",
          revision: null,
          state: "pending",
          label: "orders/proven_0a1b2c3d4e5f",
        }),
      ],
    });
    const [row] = rowsOf(card, "Proposed operations");
    expect(row).toHaveTextContent("Waiting for review · waiting since");
    expect(row).not.toHaveTextContent(/pending/i);
    await userEvent.click(
      within(row).getByRole("button", {
        name: "Open the proposed operation orders/proven_0a1b2c3d4e5f in the Review queue",
      }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", { query: { tab: "definitions" } });
  });

  // Fails when a state reads as its wire word, does not start the line of the row's own
  // facts, or shows on a row that carries none.
  it("shows the state of changed evidence in words", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("evidence_changed", 4, CHANGED_KIND)],
      items: [
        ...WORKLIST.items,
        cited("changed", "source_changed", { used_count: 2 }),
        cited("gone", "source_gone"),
        cited("later", "source_moved"),
        cited("older", undefined),
      ],
    });
    const [changed, gone, later, older] = rowsOf(card, "Evidence changed").map(linesOf);
    expect(changed).toHaveLength(1);
    expect(changed[0]).toMatch(/^Source changed · Served 12× to 3 agents in the last 30 days · used 2×, harm 0× /);
    expect(gone[0]).toMatch(/^Source gone · Served 12× /);
    // A state a later server answers shows as its own words.
    expect(later[0]).toMatch(/^Source moved · Served 12× /);
    // An answer without the field, as a server a release behind sends, shows no state.
    expect(older[0]).toMatch(/^Served 12× /);
    // A row of another kind carries no state.
    expect(linesOf(rowsOf(card, "Conflicts")[0])[0]).toMatch(/^Served 12× /);
    expect(card).not.toHaveTextContent(/source_(changed|gone|moved)/);
    cleanup();
    resetInsights();
    // Where the window's numbers have a line of their own, the state starts the row's.
    const lined = await openWorklist(
      evidence(
        { kind: "evidence_changed", state: "source_gone" },
        { kinds: [kind("evidence_changed", 1, CHANGED_KIND)] },
      ),
    );
    const lines = linesOf(rowsOf(lined, "Evidence changed")[0]);
    expect(lines.filter((line) => line.includes("Source gone"))).toEqual([
      expect.stringMatching(/^Source gone · used 4×, harm 1× \(this row, all time\) · last written /),
    ]);
    expect(lines.find((line) => line.startsWith("Served"))).not.toMatch(/Source gone/);
  });

  // Fails when a changed-evidence row opens nothing, the Review queue, or a copy of the
  // key under another writer.
  it("a changed-evidence row opens the drawer under the writer's identity", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("evidence_changed", 2, CHANGED_KIND)],
      items: [
        ...WORKLIST.items,
        cited("a", "source_changed", { memory_key: "refunds/window" }),
        cited("b", "source_gone", { memory_key: "refunds/window", agent: "billing-bot" }),
      ],
    });
    const [, second] = rowsOf(card, "Evidence changed");
    await userEvent.click(within(second).getByRole("button", { name: "Open memory refunds/window" }));
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "refunds/window",
      inspectedAgent: "billing-bot",
      inspectedOwner: { user_id: "-", session_id: "-" },
    });
    expect(navigate).not.toHaveBeenCalled();
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when a draft opens the Review queue, another namespace's skill, the skill's
  // served revision, or an address other than the one the queue's Skills tab opens.
  it("opens a skill draft at its revision", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("skill_draft", 1, { settle_op: "skill.decide", listing_role: "writer" })],
      entries: [draft("deploy-notes", 3)],
    });
    const [row] = rowsOf(card, "Skill drafts");
    await userEvent.click(
      within(row).getByRole("button", { name: "Open the draft of deploy-notes on its Changes tab" }),
    );
    // The namespace is the one the worklist was read in.
    expect(navigate).toHaveBeenLastCalledWith("skills", {
      query: { skill: "team-alerts/deploy-notes", revision: "3", tab: "changes" },
    });
    act(() => useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } }));
    expect(within(row).queryByRole("button")).toBeNull();
    expect(row).toHaveTextContent("deploy-notes");
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails if a document draft opens anywhere but its review over its document in the Library.
  it("opens a document draft in the Library's review", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [
        ...WORKLIST.kinds,
        kind("document_draft", 1, { settle_op: "knowledge.draft_decide", listing_role: "writer" }),
      ],
      entries: [
        entry({
          kind: "document_draft",
          target_kind: "document",
          target_key: "runbooks/deploy.md",
          agent: "-",
          ref: "d1",
          revision: 4,
          state: "open",
          label: "runbooks/deploy.md",
        }),
      ],
    });
    const [row] = rowsOf(card, "Document drafts");
    await userEvent.click(
      within(row).getByRole("button", { name: "Review the draft of runbooks/deploy.md in Documents" }),
    );
    expect(navigate).toHaveBeenLastCalledWith("knowledge", { query: { doc: "runbooks/deploy.md", draft: "d1" } });
  });

  // Fails when the row leaves out the revision an admin decides, or words a draft as
  // anything but the Skills page does.
  it("names a skill draft by its skill and revision", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("skill_draft", 2, { listing_role: "writer" })],
      entries: [draft("deploy-notes", 3), draft("rollback-notes", 1)],
    });
    const [first, second] = rowsOf(card, "Skill drafts");
    expect(first).toHaveTextContent("revision 3 · Draft · waiting since");
    expect(second).toHaveTextContent("revision 1 · Draft · waiting since");
    // The name is the label, the key and the ref: it shows once.
    expect(first.textContent?.match(/deploy-notes/g)).toHaveLength(1);
    // A viewer is told the kind is not shown to the role, by its label.
    cleanup();
    resetInsights();
    const withheldCard = await openWorklist({
      ...WORKLIST,
      not_listed: [{ kind: "skill_draft", cause: "role", listing_role: "writer", code: "" }],
    });
    expect(within(withheldCard).getByText("Skill drafts: not shown to your role (needs writer).")).toBeInTheDocument();
  });

  // Fails when an entity kind's row opens anything but the Entity suggestions tab, or
  // leaves out how many of its suggestions are open.
  it("opens an entity kind's suggestions in the Review queue", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [
        ...WORKLIST.kinds,
        kind("entity_suggestion", 1, { settle_op: "entity.decide", settle_role: "admin", listing_role: "admin" }),
      ],
      entries: [entityKind("person", 4)],
    });
    const [row] = rowsOf(card, "Entity suggestions");
    expect(row).toHaveTextContent("4 open · Waiting for a namespace admin · waiting since");
    await userEvent.click(within(row).getByRole("button", { name: "Open the entity suggestions in the Review queue" }));
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", { query: { tab: "entity_suggestions" } });
  });

  // Fails when a suite's row opens another page, another suite or an address that keeps
  // a key of the page it left, when the row repeats the suite's name, or when it leaves
  // out how many drafts wait.
  it("opens a suite with draft cases on Regression suites", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, SUITE_DRAFTS(2)],
      entries: [suiteDrafts("billing", "3 draft cases"), suiteDrafts("shipping", "1 draft case")],
    });
    expect(within(card).getByRole("heading", { name: /Draft suite cases/ })).toBeInTheDocument();
    const [first, second] = rowsOf(card, "Draft suite cases");
    expect(first).toHaveTextContent("Waiting for review · 3 draft cases · waiting since");
    expect(second).toHaveTextContent("Waiting for review · 1 draft case · waiting since");
    // The name is the link's text, the key and the ref: it shows once.
    expect(first.textContent?.match(/billing/g)).toHaveLength(1);
    const link = within(first).getByRole("button", { name: "Open the suite billing on Regression suites" });
    expect(link).toHaveTextContent("billing");
    await userEvent.click(link);
    // The suite alone: the page opens the suite of the namespace the worklist was read in.
    expect(navigate).toHaveBeenLastCalledWith("admin:suites", { query: { suite: "billing" } });
    expect(await axeViolations(card)).toEqual([]);
    // A card that draws no links names the suite as text and opens nothing.
    navigate.mockClear();
    act(() => useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } }));
    expect(within(first).queryByRole("button")).toBeNull();
    expect(first).toHaveTextContent("billing");
    expect(navigate).not.toHaveBeenCalled();
  });

  // Fails when an extractor audit opens anything but the Link audits tab with its source
  // and extractor picked, shows its state as the wire word, or a reference of another form
  // links anywhere.
  it("opens an extractor audit on the Link audits tab", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const due = (ref: string, state: string) =>
      entry({
        kind: "extractor_audit_due",
        target_kind: "extractor",
        target_key: ref,
        agent: "-",
        ref,
        revision: 2,
        state,
        label: "tickets: error_codes v2: 73 more correct labels to promote",
      });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [
        ...WORKLIST.kinds,
        kind("extractor_audit_due", 2, { settle_op: "knowledge.links.audit", listing_role: "admin" }),
      ],
      entries: [due("tickets/error_codes@2", "too_few_labels"), due("tickets", "below_floor")],
    });
    const [first, odd] = rowsOf(card, "Extractor audits");
    expect(first).toHaveTextContent("tickets: error_codes v2: 73 more correct labels to promote");
    expect(first).toHaveTextContent("Too few labels · waiting since");
    await userEvent.click(
      within(first).getByRole("button", { name: "Audit error_codes of tickets in the Review queue" }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", {
      query: { tab: "link_audits", audit_source: "tickets", audit_extractor: "error_codes" },
    });
    expect(odd).toHaveTextContent("Below the precision floor");
    expect(within(odd).queryByRole("button")).toBeNull();
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when a waiting channel opens anything but Document sources, or its row leaves
  // out the source that waits.
  it("opens Document sources for a channel waiting for its notice", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [
        ...WORKLIST.kinds,
        kind("channel_pending_notice", 1, {
          settle_op: "knowledge.source.update",
          settle_role: "admin",
          listing_role: "admin",
        }),
      ],
      entries: [
        waitingChannel("eng-slack", "C0000ENG1", "eng-api"),
        { ...waitingChannel("eng-slack", "C0000ENG2", "eng-web"), state: "mining_pending_notice" },
      ],
    });
    const [row, unmined] = rowsOf(card, "Channels waiting for their notice");
    expect(row).toHaveTextContent("Waiting for its notice");
    expect(row).toHaveTextContent("source eng-slack");
    // A read channel that waits for the notice naming mining says so.
    expect(unmined).toHaveTextContent("Waiting for the mining notice");
    await userEvent.click(
      within(row).getByRole("button", { name: "Open Document sources to confirm #eng-api of eng-slack" }),
    );
    expect(navigate).toHaveBeenLastCalledWith("knowledge", { query: { sources: "open" } });
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when a caller below admin, or a failed read, is shown a count or a suite, or
  // when the kind is named by its wire word.
  it.each([
    ["role", "Draft suite cases: not shown to your role (needs admin)."],
    ["unavailable", "Draft suite cases: could not be read."],
  ] as const)("says the suite drafts were not listed by %s", async (cause, line) => {
    const card = await openWorklist({
      ...WORKLIST,
      not_listed: [
        { kind: "suite_draft", cause, listing_role: "admin", code: cause === "role" ? "" : "BACKEND_UNAVAILABLE" },
      ],
    });
    expect(within(card).getByText(line)).toBeInTheDocument();
    expect(within(card).queryByRole("heading", { name: /Draft suite cases/ })).toBeNull();
    expect(card).not.toHaveTextContent("Suite draft");
  });

  // Fails when a report opens another tab, another report, or an address the Reports tab
  // does not read, and when a link's name leaves out its visible text, the report's kind.
  it("opens a report on the Reports tab", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("report", 2, { settle_op: "knowledge.reports.update", listing_role: "admin" })],
      entries: [report("r-41"), report("r-42", { label: "missing", target_kind: "report", target_key: "" })],
    });
    const [about, bare] = rowsOf(card, "Reports");
    await userEvent.click(
      within(about).getByRole("button", {
        name: "Open the incorrect report about policy/refunds in the Review queue",
      }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", { query: { tab: "reports", report: "r-41" } });
    // A report that names no target is opened by its kind alone.
    await userEvent.click(within(bare).getByRole("button", { name: "Open the missing report in the Review queue" }));
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", { query: { tab: "reports", report: "r-42" } });
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when an answer report opens another tab or view, drops its answer, or shows the
  // wire word of its label, and when a link's name leaves out its visible text.
  it("opens an answer report on the Reports tab's Answers view", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const run = `assistant-${"a".repeat(32)}`;
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [
        ...WORKLIST.kinds,
        kind("answer_report", 1, { settle_op: "assistant.feedback.close", listing_role: "admin" }),
      ],
      entries: [
        entry({
          kind: "answer_report",
          target_kind: "answer",
          target_key: run,
          agent: "-",
          ref: "ada@example.com",
          revision: null,
          state: "open",
          label: "partly_correct",
        }),
      ],
    });
    const [row] = rowsOf(card, "Answer reports");
    expect(row).not.toHaveTextContent("partly_correct");
    await userEvent.click(
      within(row).getByRole("button", {
        name: "Open the partly correct label on this answer in the Review queue",
      }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", {
      query: { tab: "reports", reports_view: "answers", answer_run: run },
    });
    expect(row).toHaveTextContent(run);
    expect(await axeViolations(card)).toEqual([]);
  });

  const asked = (ref: string, inbox = "questions-team"): WorklistEntry =>
    entry({
      kind: "question",
      target_kind: "task",
      target_key: ref,
      agent: "agent-1",
      ref,
      revision: null,
      state: "for_anyone",
      label: inbox,
    });
  const withQuestions = (...entries: WorklistEntry[]): NamespaceWorklist => ({
    ...WORKLIST,
    kinds: [
      ...WORKLIST.kinds,
      kind("question", entries.length, { settle_op: "question.answer", listing_role: "viewer" }),
    ],
    entries,
  });

  // Fails when a question's row shows its inbox and task id in place of its text, its
  // link's name leaves out the text it shows, the section reads the text per row, or a
  // question asked since the shared read keeps its inbox as its name.
  it("names an open question by its text, with its inbox after its state", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const TASK = "b198b144-dfe6-4e0c-a793-8f989da0f547";
    const OTHER = "0c3d9e51-7a2b-4f61-9d0e-3b5a8c1f2e47";
    const NEW = "5e1f0a77-2c4d-4b8e-9a6f-7d3c2b1a0e99";
    const QUESTION = "Should I bump the pool size to 40 for the new replica count?";
    const LATER = "Can the nightly run move to 02:00?";
    type Rows = Awaited<ReturnType<typeof listTasks>>["tasks"];
    const open = [
      { task_id: TASK, title: QUESTION },
      { task_id: OTHER, title: "Which region takes the failover?" },
    ] as Rows;
    // The first read was made before NEW was asked; the read past the cache holds it.
    vi.mocked(listTasks)
      .mockResolvedValueOnce({ tasks: open, truncated: false, ignoredArgs: [] })
      .mockResolvedValue({
        tasks: [...open, { task_id: NEW, title: LATER }] as Rows,
        truncated: false,
        ignoredArgs: [],
      });
    const card = await openWorklist(withQuestions(asked(TASK), asked(OTHER), asked(NEW), asked("gone-task")));
    const [named, , later, unread] = rowsOf(card, "Questions");
    await within(named).findByText(QUESTION);
    await within(later).findByText(LATER);
    // One read for the inbox's four rows, the open questions for the caller as the worklist
    // lists them, and one more past the cache for the questions it missed.
    expect(vi.mocked(listTasks)).toHaveBeenCalledTimes(2);
    for (const [scope, opts] of vi.mocked(listTasks).mock.calls) {
      expect(scope).toEqual({ org: "dev", namespace: "team-alerts" });
      expect(opts).toEqual({
        inbox: "questions-team",
        kinds: ["question"],
        statuses: ["triage", "todo", "in_progress", "blocked", "deferred"],
        forMe: true,
        limit: 100,
        fields: ["task_id", "title"],
      });
    }
    expect(linesOf(named)[0]).toMatch(/^For anyone · questions-team · waiting since/);
    expect(named).not.toHaveTextContent(TASK);
    await userEvent.click(
      within(named).getByRole("button", { name: `Open the question in questions-team on Tasks: ${QUESTION}` }),
    );
    expect(navigate).toHaveBeenLastCalledWith("tasks", { query: { inbox: "questions-team", task: TASK } });
    // A task no read finds keeps the inbox as its name, never its id.
    expect(
      within(unread).getByRole("button", { name: "Open the question in questions-team on Tasks" }),
    ).toHaveTextContent("questions-team");
    expect(unread).not.toHaveTextContent("gone-task");
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when a read that fails takes the card down or names a row by its task id.
  it("names a question by its inbox when its text cannot be read", async () => {
    const TASK = "b198b144-dfe6-4e0c-a793-8f989da0f547";
    vi.mocked(listTasks).mockRejectedValue(new Error("down"));
    const card = await openWorklist(withQuestions(asked(TASK)));
    await waitFor(() => expect(vi.mocked(listTasks)).toHaveBeenCalledTimes(1));
    const [row] = rowsOf(card, "Questions");
    expect(within(row).getByRole("button", { name: "Open the question in questions-team on Tasks" })).toHaveTextContent(
      "questions-team",
    );
    expect(row).not.toHaveTextContent(TASK);
  });

  // Fails when a row shows the wire word of a report's kind or state, leaves out the key
  // the entry names, or shows a key the entry does not name.
  it("shows a report's kind and state in words", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, kind("report", 5, { listing_role: "admin" })],
      entries: [
        report("r-1"),
        report("r-2", { label: "outdated", state: "taken", target_kind: "document", target_key: "" }),
        report("r-3", { label: "missing", state: "needs_evidence", target_kind: "report", target_key: "" }),
        // A kind and a state a later server answers show as their own words.
        report("r-4", { label: "disputed", state: "escalated" }),
        // A key that is part of the kind's wire word.
        report("r-5", { label: "outdated", target_key: "date" }),
      ],
    });
    const [incorrect, outdated, missing, later, partOfWord] = rowsOf(card, "Reports");
    // A report's label is its kind, never its key: the key shows whatever it is spelled.
    expect(partOfWord.querySelector(".font-mono")?.textContent).toBe("date");
    expect(incorrect.querySelector(".font-mono")?.textContent).toBe("policy/refunds");
    expect(within(incorrect).getByRole("button")).toHaveTextContent(/^Incorrect$/);
    expect(incorrect).toHaveTextContent("policy/refunds");
    expect(incorrect).toHaveTextContent("Open · waiting since");
    expect(within(outdated).getByRole("button")).toHaveTextContent(/^Outdated$/);
    expect(outdated).toHaveTextContent("Taken · waiting since");
    // An entry that names no key shows none.
    expect(outdated).not.toHaveTextContent(/policy|docs\//);
    expect(within(missing).getByRole("button")).toHaveTextContent(/^Missing$/);
    expect(missing).toHaveTextContent("Needs evidence · waiting since");
    expect(later).toHaveTextContent("disputed");
    expect(later).toHaveTextContent("escalated · waiting since");
    // No revision number and no agent: a report has neither.
    expect(incorrect).not.toHaveTextContent(/revision/);
    expect(incorrect.textContent).not.toMatch(/(^|\s)-(\s|$)/);
    // A role below admin is told the kind is not shown, by its label and with no count.
    cleanup();
    resetInsights();
    const withheldCard = await openWorklist({ ...WORKLIST, not_listed: [withheld("report")] });
    const line = within(withheldCard).getByText("Reports: not shown to your role (needs admin).");
    expect(line.textContent).not.toMatch(/\d/);
    expect(within(withheldCard).queryByRole("heading", { name: "Reports" })).toBeNull();
  });

  // Fails when the served count, the namespace's reads, the runs and the grades are not
  // on one line, or the used and harm totals share it.
  it("shows the window's numbers and the row's totals on two lines", async () => {
    const card = await openWorklist(evidence());
    const lines = linesOf(rowsOf(card, "Conflicts")[0]);
    const windowed = lines.filter((line) => line.startsWith("Served"));
    expect(windowed).toEqual([
      "Served 12× to 3 agents, of the namespace's 240 reads in the last 30 days · " +
        "7 runs: 3 passed, 2 failed, 2 ungraded of 7 readable here",
    ]);
    const own = lines.filter((line) => line.includes("used"));
    expect(own).toHaveLength(1);
    expect(own[0]).toMatch(/^used 4×, harm 1× \(this row, all time\) · last written /);
    expect(windowed[0]).not.toMatch(/used|harm|last written/);
    cleanup();
    resetInsights();
    // One agent, one run; a key no agent read still says how its runs were graded.
    const single = await openWorklist(
      evidence({
        served_agents: 1,
        runs: 1,
        runs_examined: 1,
        runs_readable: 1,
        grades: { pass: 1, fail: 0, ungraded: 0 },
      }),
    );
    expect(rowsOf(single, "Conflicts")[0]).toHaveTextContent(
      "Served 12× to 1 agent, of the namespace's 240 reads in the last 30 days · 1 run: 1 passed, 0 failed, 0 ungraded of 1 readable here",
    );
    cleanup();
    resetInsights();
    const unread = await openWorklist(evidence({ served_count: 0, served_agents: 0 }));
    expect(rowsOf(unread, "Conflicts")[0]).toHaveTextContent("No agent read in the last 30 days · 7 runs: 3 passed");
  });

  // Fails when "of K readable here" is missing, or the sentence on stored runs is missing
  // when K differs from the examined.
  it("shows the readable runs under the grades", async () => {
    const card = await openWorklist(
      evidence({ runs: 3, runs_examined: 3, runs_readable: 2, grades: { pass: 1, fail: 1, ungraded: 0 } }),
    );
    expect(rowsOf(card, "Conflicts")[0]).toHaveTextContent(
      "3 runs: 1 passed, 1 failed, 0 ungraded of 2 readable here · 2 of 3 examined runs are stored in this namespace",
    );
    cleanup();
    resetInsights();
    const whole = await openWorklist(evidence());
    expect(rowsOf(whole, "Conflicts")[0]).toHaveTextContent("of 7 readable here");
    expect(rowsOf(whole, "Conflicts")[0]).not.toHaveTextContent("examined");
  });

  // Fails when a sampled key does not say how many of its runs were examined, or a key
  // examined whole says so.
  it("says how many runs were examined when they were sampled", async () => {
    const card = await openWorklist(
      evidence({
        runs: 61,
        runs_examined: 50,
        runs_readable: 50,
        grades: { pass: 30, fail: 15, ungraded: 5 },
        runs_sampled: true,
      }),
    );
    expect(rowsOf(card, "Conflicts")[0]).toHaveTextContent(
      "61 runs: 30 passed, 15 failed, 5 ungraded of 50 readable here (newest 50 examined)",
    );
    expect(rowsOf(card, "Conflicts")[0]).not.toHaveTextContent("stored in this namespace");
  });

  // Fails on a 0 where the server answered null.
  it("says not recorded for a null", async () => {
    const card = await openWorklist(evidence(UNREAD, { runs_evidence: "not_recorded" }));
    const [row] = rowsOf(card, "Conflicts");
    expect(row).toHaveTextContent(
      "Served 12× to 3 agents, of the namespace's 240 reads in the last 30 days · runs: not recorded",
    );
    expect(row).not.toHaveTextContent(/no run|\b0 (runs|passed|failed|ungraded)|readable/);
    expect(within(row).queryByRole("button", { name: /^Runs / })).toBeNull();
  });

  it("says not available when the run evidence could not be read", async () => {
    const card = await openWorklist(evidence(UNREAD, { runs_evidence: "unavailable" }));
    const [row] = rowsOf(card, "Conflicts");
    expect(row).toHaveTextContent("in the last 30 days · runs: not available");
    expect(row).not.toHaveTextContent(/no run|\b0 (runs|passed|failed|ungraded)|readable/);
    cleanup();
    resetInsights();
    // A recorded answer whose row holds a null shows no run number at all.
    const odd = await openWorklist(evidence(UNREAD));
    expect(rowsOf(odd, "Conflicts")[0]).not.toHaveTextContent(/run/);
  });

  it("says no run for a key no run was served", async () => {
    const card = await openWorklist(
      evidence({ runs: 0, runs_examined: 0, runs_readable: 0, grades: { pass: 0, fail: 0, ungraded: 0 } }),
    );
    const [row] = rowsOf(card, "Conflicts");
    expect(row).toHaveTextContent("in the last 30 days · no run");
    expect(row).not.toHaveTextContent(/passed|readable/);
  });

  // Fails when the problem's words or "falls to" is missing.
  it("names the steward and who it falls to", async () => {
    const card = await openWorklist(
      evidence(
        { steward: "ana@example.com", responsible: "bo@example.com", steward_problem: "steward_no_grant" },
        { fallback_steward: "bo@example.com" },
      ),
    );
    expect(stewardOf(rowsOf(card, "Conflicts")[0])).toBe(
      "Steward ana@example.com · Steward has no writer grant · falls to bo@example.com",
    );
    cleanup();
    resetInsights();
    // A group is named as a grant shows it; with nobody to fall to, nobody can act.
    const stuck = await openWorklist(
      evidence({ steward: "group:docs", responsible: "", steward_problem: "group_inactive" }),
    );
    expect(stewardOf(rowsOf(stuck, "Conflicts")[0])).toBe("Steward group docs · Group inactive · nobody can act");
    cleanup();
    resetInsights();
    const able = await openWorklist(evidence({ steward: "ana@example.com", responsible: "ana@example.com" }));
    expect(stewardOf(rowsOf(able, "Conflicts")[0])).toBe("Steward ana@example.com");
  });

  it("names the fallback steward", async () => {
    const card = await openWorklist(evidence({}, { fallback_steward: "bo@example.com" }));
    expect(stewardOf(rowsOf(card, "Conflicts")[0])).toBe("No steward; the namespace's fallback is bo@example.com");
    cleanup();
    resetInsights();
    // A fallback that cannot act is not offered.
    for (const answer of [
      { fallback_steward: "bo@example.com", fallback_problem: "steward_no_grant" },
      { fallback_steward: "" },
      { fallback_steward: null, fallback_problem: null },
    ]) {
      const none = await openWorklist(evidence({}, answer));
      expect(stewardOf(rowsOf(none, "Conflicts")[0])).toBe("No steward");
      cleanup();
      resetInsights();
    }
  });

  it("says the steward is not available for a null", async () => {
    const card = await openWorklist(
      evidence(
        { steward: null, responsible: null, steward_problem: null },
        { fallback_steward: null, fallback_problem: null },
      ),
    );
    expect(stewardOf(rowsOf(card, "Conflicts")[0])).toBe("Steward: not available");
  });

  it("shows the steward of an entry whose target is a memory or a document", async () => {
    const named = { steward: "ana@example.com", responsible: "ana@example.com", steward_problem: "" };
    const card = await openWorklist(
      evidence(
        {},
        {
          kinds: [kind("conflict", 1), kind("definition_dispute", 1), kind("review", 2), kind("audit_note", 1)],
          entries: [
            dispute("arr", ["arr"], { steward: "", responsible: "", steward_problem: "" }),
            review("glossary/sla", named),
            review("glossary/slo", { steward: null, responsible: null, steward_problem: null }),
            entry({ steward: "", responsible: "", steward_problem: "" }),
          ],
        },
      ),
    );
    const [sla, slo] = rowsOf(card, "Reviews");
    expect(stewardOf(sla)).toBe("Steward ana@example.com");
    expect(stewardOf(slo)).toBe("Steward: not available");
    // A document with no steward says so; a definition is no target of stewardship.
    expect(stewardOf(rowsOf(card, "Audit note")[0])).toBe("No steward");
    expect(stewardOf(rowsOf(card, "Disputed definitions")[0])).toBeNull();
    // An entry carries no count.
    expect(sla).not.toHaveTextContent(/Served|runs/);
  });

  // Fails when the link calls `inspect` without the row's agent, user or session, leaves
  // the drawer's section unset, or shows on an unlinked card or for a row with no run.
  it("opens the served revisions of an item", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const answer = evidence(
      {},
      {
        kinds: [kind("conflict", 3), kind("proposal", 1)],
        items: [
          evidenced({ memory_id: "c1" }),
          evidenced({ memory_id: "c2", agent: "release-bot", user_id: "ada", session_id: "s-9" }),
          evidenced({ memory_id: "c3", memory_key: "backup/schedule", runs: 0, runs_examined: 0, runs_readable: 0 }),
          evidenced({ kind: "proposal", memory_id: "p1", memory_key: "oncall/rota", agent: "curator" }),
        ],
      },
    );
    const card = await openWorklist(answer);
    const [, copy, unserved] = rowsOf(card, "Conflicts");
    expect(within(unserved).queryByRole("button", { name: /^Runs / })).toBeNull();
    await userEvent.click(within(copy).getByRole("button", { name: "Runs deploy/window was served to" }));
    expect(useStore.getState()).toMatchObject({
      inspectedMemoryKey: "deploy/window",
      inspectedAgent: "release-bot",
      inspectedOwner: { user_id: "ada", session_id: "s-9" },
      inspectedSection: "served",
    });
    // A proposal's runs open the drawer too, and its key still opens the Review queue.
    const [proposal] = rowsOf(card, "Proposals");
    await userEvent.click(within(proposal).getByRole("button", { name: "Runs oncall/rota was served to" }));
    expect(useStore.getState()).toMatchObject({ inspectedMemoryKey: "oncall/rota", inspectedAgent: "curator" });
    await userEvent.click(
      within(proposal).getByRole("button", { name: "Open proposal oncall/rota in the Review queue" }),
    );
    expect(navigate).toHaveBeenCalledWith("admin:review_queue", { query: { tab: "proposals", key: "oncall/rota" } });
    // The header moved to another namespace: the drawer it would open is not this card's.
    act(() => useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } }));
    expect(within(card).queryByRole("button", { name: /^Runs / })).toBeNull();
    expect(copy).toHaveTextContent("7 runs: 3 passed");
  });

  it("shows the legend with the server's sentences", async () => {
    const card = await openWorklist(evidence());
    const legend = card.querySelector("[data-legend]") as HTMLElement;
    expect(linesOf(legend)).toEqual([
      `Served counts reads that returned the key. ${WORKLIST.served_covers}`,
      "Runs counts the runs those reads belonged to; passed, failed and ungraded are the grades of the runs " +
        `stored in this namespace. ${GRADED_COVERS}`,
      "Used and harm are what agents reported about the row itself, over all time.",
    ]);
    cleanup();
    resetInsights();
    // Nothing waits: no number to explain.
    const empty = await openWorklist(evidence({}, { kinds: [kind("conflict", 0)], items: [] }));
    expect(empty.querySelector("[data-legend]")).toBeNull();
  });

  // Fails when an answer of a server a release behind gains a steward line, a runs part, a
  // Runs link or a second line of numbers, or a legend line prints a missing sentence.
  it("renders an answer without evidence fields as before", async () => {
    for (const absent of ["served_total", "runs_evidence", "graded_covers", "fallback_steward"])
      expect(WORKLIST).not.toHaveProperty(absent);
    const card = await openWorklist();
    const [first] = rowsOf(card, "Conflicts");
    const lines = linesOf(first);
    expect(lines).toHaveLength(1);
    expect(lines[0]).toMatch(
      /^Served 12× to 3 agents in the last 30 days · used 4×, harm 1× \(this row, all time\) · last written /,
    );
    expect(stewardOf(first)).toBeNull();
    expect(first).not.toHaveTextContent(/run|Steward|of the namespace's/);
    expect(within(card).queryByRole("button", { name: /^Runs / })).toBeNull();
    const legend = linesOf(card.querySelector("[data-legend]") as HTMLElement);
    expect(legend[1].trim()).toBe(
      "Runs counts the runs those reads belonged to; passed, failed and ungraded are the grades of the runs " +
        "stored in this namespace.",
    );
    expect(legend.join(" ")).not.toMatch(/undefined|null/);
  });

  // Fails when the row does not navigate to the Review queue with `tab: "corrections"` and
  // the id, or when the row shows its id twice.
  it("opens the correction's record", async () => {
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, CORRECTIONS(1)],
      entries: [correction("cor-00000000000000000001-01")],
    });
    const [row] = rowsOf(card, "Corrections");
    await userEvent.click(
      within(row).getByRole("button", { name: "Open the correction cor-00000000000000000001-01 in the Review queue" }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", {
      query: { tab: "corrections", correction: "cor-00000000000000000001-01" },
    });
    expect(row.textContent?.split("cor-00000000000000000001-01")).toHaveLength(2);
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when a row shows a wire word of a correction's state, leaves out a partly
  // applied plan's counts, or shows a label where the entry holds none.
  it("shows a correction's state in the Corrections tab's words", async () => {
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, CORRECTIONS(4)],
      entries: [
        correction("cor-1"),
        correction("cor-2", { state: "awaiting_review" }),
        correction("cor-3", { state: "partly_applied", label: "2 of 5 plan items applied" }),
        // A state a later server answers shows as its own word.
        correction("cor-4", { state: "on_hold" }),
      ],
    });
    const [stopped, awaiting, partly, later] = rowsOf(card, "Corrections");
    expect(within(stopped).getByRole("button")).toHaveTextContent(/^cor-1$/);
    expect(linesOf(stopped)).toEqual([expect.stringMatching(/^Interrupted · waiting since /)]);
    expect(linesOf(awaiting)).toEqual([expect.stringMatching(/^Awaiting review · waiting since /)]);
    expect(linesOf(partly)).toEqual([
      expect.stringMatching(/^Needs follow-up · 2 of 5 plan items applied · waiting since /),
    ]);
    expect(linesOf(later)).toEqual([expect.stringMatching(/^on_hold · waiting since /)]);
    // No revision number, no agent and no steward: a correction has none.
    expect(stopped).not.toHaveTextContent(/revision|Steward/);
    expect(section(card, "Corrections")).toHaveTextContent("4 corrections");
  });

  // Fails when the list is called for an answer whose `not_listed` holds the kind, or for
  // an answer without the kind, or is not called with a limit of one for an answer that
  // lists the kind.
  it("shows the last correction only when the kind is listed", async () => {
    const hidden = await openWorklist({
      ...WORKLIST,
      not_listed: [{ kind: "correction", cause: "role", listing_role: "writer", code: "" }],
    });
    expect(within(hidden).getByText("Corrections: not shown to your role (needs writer).")).toBeInTheDocument();
    expect(lastLine(hidden)).toBeNull();
    cleanup();
    resetInsights();
    // An older server's answer holds no such kind.
    const older = await openWorklist();
    expect(lastLine(older)).toBeNull();
    expect(listCorrections).not.toHaveBeenCalled();
    cleanup();
    resetInsights();

    const navigate = vi.fn();
    useStore.setState({ navigate });
    vi.mocked(listCorrections).mockResolvedValueOnce({ items: [listed()] });
    const card = await openWorklist({ ...WORKLIST, kinds: [...WORKLIST.kinds, CORRECTIONS(0)] });
    expect(listCorrections).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listCorrections).mock.calls[0][0]).toEqual({ org: "dev", namespace: "team-alerts" });
    expect(vi.mocked(listCorrections).mock.calls[0][1]).toMatchObject({ ask: {}, limit: 1 });
    // Nothing of the kind waits: no section, and the line stands under the sections.
    expect(within(card).queryByRole("heading", { name: "Corrections" })).toBeNull();
    const line = lastLine(card) as HTMLElement;
    expect(line.textContent).toMatch(/^Last correction: Partly published · 1 of 3 published · \$0\.1200 · changed /);
    // The link's name holds its visible text, the outcome.
    await userEvent.click(
      within(line).getByRole("button", {
        name: "Partly published: open the correction cor-00000000000000000009-01 in the Review queue",
      }),
    );
    expect(navigate).toHaveBeenLastCalledWith("admin:review_queue", {
      query: { tab: "corrections", correction: "cor-00000000000000000009-01" },
    });
    // The card keeps the row with the worklist's answer.
    const kept = useChat.getState().turns[0].card as TurnCard;
    expect(kept.data).toMatchObject({ last_correction: listed() });
    expect(await axeViolations(card)).toEqual([]);
    cleanup();
    resetInsights();

    // An interrupted correction, with nothing published and no cost.
    vi.mocked(listCorrections).mockResolvedValueOnce({
      items: [listed({ state: "open", result: "", plan_state: "", applied_items: 0, cost_usd: 0, interrupted: true })],
    });
    const stopped = await openWorklist({ ...WORKLIST, kinds: [...WORKLIST.kinds, CORRECTIONS(1)] });
    expect(lastLine(stopped)?.textContent).toMatch(/^Last correction: Interrupted · changed /);
  });

  // Fails when an empty list shows no line, or shows a correction.
  it("says no correction has run", async () => {
    const empty = {
      ...WORKLIST,
      kinds: [...WORKLIST.kinds.map((k) => ({ ...k, total: 0 })), CORRECTIONS(0)],
      items: [],
    };
    const card = await openWorklist(empty);
    expect(within(card).getByRole("status")).toHaveTextContent("Nothing waits for a decision in this namespace.");
    expect(lastLine(card)).toHaveTextContent(/^No correction has run\.$/);
    expect(within(card).queryByRole("heading", { name: "Corrections" })).toBeNull();
    expect((useChat.getState().turns[0].card as TurnCard).data).toMatchObject({ last_correction: null });
  });

  // Fails when a caller who is not an admin of the namespace, whose list holds their own
  // corrections only, reads the words for the namespace's.
  it("says your last correction to a caller who is not an admin", async () => {
    useStore.setState({ myNamespaces: [row("team-alerts", "writer")] });
    resetNamespaceRoleCache();
    vi.mocked(listCorrections).mockResolvedValueOnce({
      items: [listed({ result: "no_correction_needed", plan_state: "", applied_items: 0, cost_usd: 0 })],
    });
    const card = await openWorklist({ ...WORKLIST, kinds: [...WORKLIST.kinds, CORRECTIONS(0)] });
    expect(lastLine(card)?.textContent).toMatch(/^Your last correction: No correction needed · changed /);
    cleanup();
    resetInsights();
    const none = await openWorklist({ ...WORKLIST, kinds: [...WORKLIST.kinds, CORRECTIONS(0)] });
    expect(lastLine(none)).toHaveTextContent(/^You have opened no correction\.$/);
  });

  // Fails when a second request is sent for a stored card, or when the stored card does
  // not show the correction it was read with.
  it("a restored card shows the last correction it was read with", async () => {
    const data = { ...WORKLIST, kinds: [...WORKLIST.kinds, CORRECTIONS(0)], last_correction: listed() };
    const stored = storedCard({ op: "namespace.worklist", args: {}, data, readAt: 1 });
    expect(stored.data).toEqual(data);
    const turn: Turn = { id: "w1", question: STARTER, answer: "", state: "card", card: stored, at: 1 };
    useChat.setState({ id: "c1", namespace: "team-alerts", turns: [turn] });
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    expect(lastLine(card)?.textContent).toMatch(/^Last correction: Partly published · 1 of 3 published/);
    expect(section(card, "Conflicts")).toBeInTheDocument();
    expect(namespaceWorklist).not.toHaveBeenCalled();
    expect(listCorrections).not.toHaveBeenCalled();
  });

  // Fails when a failed read of the newest correction fails the card, hides a section, or
  // shows a correction.
  it("keeps the list when the last correction cannot be read", async () => {
    vi.mocked(listCorrections).mockRejectedValueOnce(new Error("upstream timed out"));
    const card = await openWorklist({
      ...WORKLIST,
      kinds: [...WORKLIST.kinds, CORRECTIONS(1)],
      entries: [correction("cor-1")],
    });
    expect(lastLine(card)).toHaveTextContent(/^Last correction: could not be read\.$/);
    expect(rowsOf(card, "Conflicts")).toHaveLength(2);
    expect(rowsOf(card, "Corrections")).toHaveLength(1);
    expect(within(card).queryByTestId("assistant-card-refused")).toBeNull();
    expect(within(card).queryByRole("alert")).toBeNull();
  });

  // The card is given a reason in place of its read while the newest correction is still
  // being read. Fails when the stopped read lands on the card: the reason is gone and the
  // card says the last correction could not be read.
  it("a read stopped while the last correction is read changes nothing", async () => {
    const turn: Turn = {
      id: "w1",
      question: STARTER,
      answer: "",
      state: "card",
      card: { op: "namespace.worklist", args: {} },
      at: 1,
    };
    useChat.setState({ id: "c1", namespace: "team-alerts", turns: [turn] });
    vi.mocked(namespaceWorklist).mockResolvedValueOnce({ ...WORKLIST, kinds: [...WORKLIST.kinds, CORRECTIONS(1)] });
    // The second request ends as a stopped request does: it rejects when its signal aborts.
    vi.mocked(listCorrections).mockImplementationOnce(
      (_scope, opts) =>
        new Promise((_, reject) =>
          opts.signal?.addEventListener("abort", () => reject(new DOMException("stopped", "AbortError"))),
        ),
    );
    readCard("w1", null);
    await waitFor(() => expect(listCorrections).toHaveBeenCalledTimes(1));
    const reason = "Your token is limited to one user or session; the worklist needs a token for the whole namespace.";
    readCard("w1", reason);
    await act(async () => {
      await new Promise((landed) => setTimeout(landed, 0));
    });
    const card = useChat.getState().turns[0].card as TurnCard;
    expect(card.error).toBe(reason);
    expect(card.data).toBeUndefined();
    expect(card.busy).toBe(false);
  });

  // Fails when a note of the answer is not drawn, is reworded, sits under a section, or
  // when a stored card reads again to show it.
  it("shows the answer's notes under the heading", async () => {
    const answer = { ...WORKLIST, degraded: [RUNS_NOTE, DISPUTES_NOTE] };
    const card = await openWorklist(answer);
    const notes = notesOf(card) as HTMLElement;
    expect(
      within(notes)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([RUNS_NOTE, DISPUTES_NOTE]);
    // Under the card's heading, above the first section.
    const heading = within(card).getByRole("heading", { name: "Worklist" });
    expect(heading.compareDocumentPosition(notes) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(notes.compareDocumentPosition(section(card, "Conflicts")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(await axeViolations(card)).toEqual([]);
    cleanup();
    resetInsights();
    vi.clearAllMocks();

    // A card restored from a stored turn shows the notes it was read with, and reads nothing.
    restore(answer);
    render(<InsightsHarness />);
    const restored = await screen.findByTestId("assistant-card");
    expect(within(notesOf(restored) as HTMLElement).getByText(DISPUTES_NOTE)).toBeInTheDocument();
    expect(namespaceWorklist).not.toHaveBeenCalled();
    cleanup();
    resetInsights();

    // An answer without the key draws no block.
    const whole = await openWorklist();
    expect(notesOf(whole)).toBeNull();
    expect(whole).not.toHaveTextContent(MISSING);
  });

  // Fails when a kind whose read failed shows as an empty list, or offers List all.
  it("a kind that could not be read is never an empty list", async () => {
    const answer = {
      ...WORKLIST,
      kinds: WORKLIST.kinds.map((k) => ({ ...k, total: 0, truncated: false })),
      items: [],
      not_listed: [unread("review")],
      degraded: [UNREAD_NOTE],
    };
    const card = await openWorklist(answer);
    expect(within(notesOf(card) as HTMLElement).getByText(UNREAD_NOTE)).toBeInTheDocument();
    expect(within(card).getByText("Nothing waits in the kinds you can list.")).toHaveAttribute("role", "status");
    expect(within(card).getByText("Reviews: could not be read.")).toBeInTheDocument();
    expect(card).not.toHaveTextContent("Nothing waits for a decision in this namespace.");
    expect(within(card).queryByRole("heading", { name: "Reviews" })).toBeNull();
    expect(within(card).queryByRole("button", { name: /^(List all|Retry)/ })).toBeNull();
    // The unread kind already says so: the live line is the one for an answer without notes.
    expect(cardLine("namespace.worklist", answer)).toBe(
      "Worklist: nothing waiting in the kinds you can list; some kinds could not be read.",
    );
  });

  // Fails when an answer that lists nothing and carries a note reads as an empty namespace.
  it("says nothing waits in what was read when a note stands alone", async () => {
    const answer = {
      ...WORKLIST,
      kinds: WORKLIST.kinds.map((k) => ({ ...k, total: 0, truncated: false })),
      items: [],
      degraded: [DISPUTES_NOTE],
    };
    const card = await openWorklist(answer);
    expect(within(notesOf(card) as HTMLElement).getByText(DISPUTES_NOTE)).toBeInTheDocument();
    expect(within(card).getByText("Nothing waits in what was read.")).toHaveAttribute("role", "status");
    expect(card).not.toHaveTextContent("Nothing waits for a decision in this namespace.");
    expect(cardLine("namespace.worklist", answer)).toBe("Worklist: nothing waiting; part of the answer is missing.");
  });

  // Fails when the live line of an answer with a note is the line of a complete one, or
  // says twice that something is missing.
  it("the live line says part of the answer is missing once", () => {
    expect(cardLine("namespace.worklist", { ...WORKLIST, degraded: [RUNS_NOTE, DISPUTES_NOTE] })).toBe(
      "Worklist: 13 waiting; part of the answer is missing.",
    );
    // With a kind that could not be read the line is the one that names the cause.
    expect(
      cardLine("namespace.worklist", { ...WORKLIST, not_listed: [unread("review")], degraded: [UNREAD_NOTE] }),
    ).toBe("Worklist: 13 waiting; some kinds could not be read.");
    expect(
      cardLine("namespace.worklist", { ...WORKLIST, not_listed: [withheld("review")], degraded: [RUNS_NOTE] }),
    ).toBe("Worklist: 13 waiting; some kinds are not shown to your role; part of the answer is missing.");
    // An empty list of notes, or a field that is not a list, is an answer without notes.
    expect(cardLine("namespace.worklist", { ...WORKLIST, degraded: [] })).toBe("Worklist: 13 waiting.");
    expect(cardLine("namespace.worklist", { ...WORKLIST, degraded: "runs" })).toBe("Worklist: 13 waiting.");
  });

  // Fails when the press reads another scope, another kind or the default limit, sends
  // twice, drops the focus, keeps a row of the first answer, or stores the long list.
  it("List all reads the kind again and replaces its rows", async () => {
    const first = cut();
    const card = await openWorklist(first);
    expect(keysOf(card, "Conflicts")).toEqual(conflicts(5).map((c) => c.memory_key));
    expect(cutLine(card, "Conflicts")).toHaveTextContent(/^Showing 5 of 12$/);
    // List all is the one control that reaches the rest.
    expect(within(section(card, "Conflicts")).queryByRole("button", { name: /^Show the other/ })).toBeNull();
    const proposals = section(card, "Proposals").textContent;

    let land: (answer: NamespaceWorklist) => void = () => {};
    vi.mocked(namespaceWorklist).mockImplementationOnce(() => new Promise((resolve) => (land = resolve)));
    const button = listAll(card);
    await userEvent.click(button);
    expect(namespaceWorklist).toHaveBeenCalledTimes(2);
    const [scope, opts] = vi.mocked(namespaceWorklist).mock.calls[1];
    expect(scope).toEqual({ org: "dev", namespace: "team-alerts" });
    expect(opts).toEqual({ kinds: ["conflict"], limit: 100, signal: expect.any(AbortSignal) });
    // While the read is held the button is busy, keeps the focus and takes no second press.
    expect(button).toHaveAttribute("aria-busy", "true");
    expect(button).toHaveFocus();
    await userEvent.click(button);
    expect(namespaceWorklist).toHaveBeenCalledTimes(2);
    expect(rowsOf(card, "Conflicts")).toHaveLength(5);

    // The answer's own order: the two rows the card had not read come sixth and seventh.
    const twelve = [...conflicts(5), ...conflicts(2, 10), ...conflicts(5, 5)];
    await act(async () => land(whole(twelve)));
    expect(keysOf(card, "Conflicts")).toEqual(twelve.map((c) => c.memory_key));
    expect(cutLine(card, "Conflicts")).toBeNull();
    expect(
      within(section(card, "Conflicts")).queryByRole("button", { name: /^(List all|Retry|Show the other)/ }),
    ).toBeNull();
    expect(section(card, "Conflicts")).toHaveTextContent("12 conflicts");
    // The pressed button left: the focus is on the first row the read added.
    expect(
      within(rowsOf(card, "Conflicts")[5]).getByRole("button", { name: "Open memory deploy/window-10" }),
    ).toHaveFocus();
    // The other sections and the card's stored answer are the first read's.
    expect(section(card, "Proposals").textContent).toBe(proposals);
    expect((useChat.getState().turns[0].card as TurnCard).data).toEqual(first);
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when a row of the second answer is drawn with a field of the first, or when a
  // note the card already shows is said again.
  it("rows of the second read use the second answer", async () => {
    const recorded = { served_total: 240, runs_evidence: "recorded", graded_covers: GRADED_COVERS };
    const first = cut(12, {
      ...recorded,
      items: [...conflicts(10, 0, { runs: 0 }), WORKLIST.items[2]],
      degraded: [DISPUTES_NOTE],
    });
    const card = await openWorklist(first);
    expect(rowsOf(card, "Conflicts")[0]).toHaveTextContent("no run");
    vi.mocked(namespaceWorklist).mockResolvedValueOnce(
      whole(
        conflicts(12, 0, UNREAD),
        {},
        { ...recorded, runs_evidence: "unavailable", window_days: 7, degraded: [DISPUTES_NOTE, RUNS_NOTE] },
      ),
    );
    await userEvent.click(listAll(card));
    // The section holds a list of notes too: its rows are the items of the list it names.
    const listed = () =>
      within(within(section(card, "Conflicts")).getByRole("list", { name: "Conflicts" })).getAllByRole("listitem");
    await waitFor(() => expect(listed()).toHaveLength(12));
    for (const li of listed()) {
      expect(li).toHaveTextContent("runs: not available");
      expect(li).toHaveTextContent("in the last 7 days");
    }
    // The section says what its own answer left out, under its reason and above its rows.
    const notes = notesOf(section(card, "Conflicts")) as HTMLElement;
    expect(
      within(notes)
        .getAllByRole("listitem")
        .map((li) => li.textContent),
    ).toEqual([RUNS_NOTE]);
    expect(notes.compareDocumentPosition(listed()[0]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(card).getAllByText(DISPUTES_NOTE)).toHaveLength(1);
    // The other section keeps the first answer's window.
    expect(rowsOf(card, "Proposals")[0]).toHaveTextContent("No agent read in the last 30 days");
  });

  // Fails when a kind listed at the op's largest limit still offers a read that cannot
  // reach the rest, or reads as listed whole. A kind whose read stopped at a scan cap says
  // its total as a floor.
  it.each([
    ["", false, "250"],
    [", as a floor for a capped kind", true, "at least 250"],
  ])(
    "says when a hundred are listed and more wait%s",
    async (_form, capped, total) => {
      const card = await openWorklist(cut(250));
      expect(cutLine(card, "Conflicts")).toHaveTextContent(/^Showing 5 of 250$/);
      vi.mocked(namespaceWorklist).mockResolvedValueOnce(
        whole(conflicts(100), { total: 250, truncated: true, capped }),
      );
      await userEvent.click(listAll(card));
      // A hundred rows are counted by their attribute: a query by role computes every node's.
      const rows = () => section(card, "Conflicts").querySelectorAll<HTMLElement>("li[data-row]");
      await waitFor(() => expect(rows()).toHaveLength(100));
      expect(cutLine(card, "Conflicts")?.textContent).toBe(
        `Showing the first 100 of ${total}. Settle these to list the rest.`,
      );
      expect(section(card, "Conflicts").querySelector("[data-cut] button")).toBeNull();
      if (capped) expect(section(card, "Conflicts")).toHaveTextContent("at least 250");
      else expect(section(card, "Conflicts")).toHaveTextContent("250 conflicts");
      // The button left with the focus on it: the first row the read added takes it.
      expect(rows()[5]).toContainElement(document.activeElement as HTMLElement);
      expect(document.activeElement).toHaveAttribute("aria-label", "Open memory deploy/window-5");
      // A hundred rows take jsdom longer to draw than the default allows on a busy runner.
    },
    20_000,
  );

  // Fails when a failed read empties the section, replaces a row, hides the rows the card
  // read, drops the focus, or leaves no way to try again.
  it.each<[string, () => Promise<NamespaceWorklist>]>([
    ["is rejected", () => Promise.reject(new ApiError({ status: 404, code: "UNKNOWN_OP" }))],
    [
      "names the kind as not read",
      async () => ({ ...whole([]), kinds: [WORKLIST.kinds[1]], not_listed: [unread("conflict")] }),
    ],
    ["holds no entry of the kind", async () => ({ ...whole(conflicts(12)), kinds: [WORKLIST.kinds[1]] })],
  ])("a failed List all keeps the rows and offers Retry: the read %s", async (_how, answered) => {
    const card = await openWorklist(cut());
    vi.mocked(namespaceWorklist).mockImplementationOnce(answered);
    await userEvent.click(listAll(card));
    const retry = await within(section(card, "Conflicts")).findByRole("button", { name: "Retry: Conflicts" });
    expect(retry).toHaveTextContent(/^Retry$/);
    // Nothing else reaches rows six to ten: every row the card read is drawn.
    expect(keysOf(card, "Conflicts")).toEqual(conflicts(10).map((c) => c.memory_key));
    expect(cutLine(card, "Conflicts")).toHaveTextContent(/^Showing 10 of 12\. The rest could not be read\.$/);
    expect(section(card, "Conflicts")).toHaveTextContent("12 conflicts");
    // The button never left, so it keeps the focus.
    expect(retry).toHaveFocus();
    expect(within(card).queryByRole("alert")).toBeNull();

    // Retry sends the same request, and its answer replaces the rows.
    vi.mocked(namespaceWorklist).mockResolvedValueOnce(whole(conflicts(12)));
    await userEvent.click(retry);
    await waitFor(() => expect(rowsOf(card, "Conflicts")).toHaveLength(12));
    const calls = vi.mocked(namespaceWorklist).mock.calls;
    expect(calls).toHaveLength(3);
    expect(calls[2][0]).toEqual(calls[1][0]);
    expect(calls[2][1]).toEqual({ kinds: ["conflict"], limit: 100, signal: expect.any(AbortSignal) });
    expect(cutLine(card, "Conflicts")).toBeNull();
    expect(within(section(card, "Conflicts")).queryByRole("button", { name: /^(List all|Retry)/ })).toBeNull();
    expect(
      within(rowsOf(card, "Conflicts")[10]).getByRole("button", { name: "Open memory deploy/window-10" }),
    ).toHaveFocus();
  });

  // Fails when a person who cannot read the rest sees five of the ten rows the card holds,
  // loses the control, or is not told why it does nothing.
  it("a blocked read shows every row read and List all with its reason", async () => {
    localStorage.setItem("loom_token_v1", token({ read_user_id: "ada" }));
    restore(cut());
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    await waitFor(() => expect(rowsOf(card, "Conflicts")).toHaveLength(10));
    expect(cutLine(card, "Conflicts")).toHaveTextContent(/^Showing 10 of 12$/);
    const button = listAll(card);
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(NARROWED);
    await userEvent.click(button);
    expect(namespaceWorklist).not.toHaveBeenCalled();
    expect(rowsOf(card, "Conflicts")).toHaveLength(10);
    expect(await axeViolations(card)).toEqual([]);
  });

  // Fails when a card restored at page load draws every row while the role is read and
  // folds back to five when it lands.
  it("while the role loads the fold stays", async () => {
    let answer: (rows: MyNamespaceEntry[]) => void = () => {};
    vi.mocked(listMine).mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    useStore.setState({ myNamespaces: null });
    restore(cut());
    render(<InsightsHarness />);
    const card = await screen.findByTestId("assistant-card");
    const button = listAll(card);
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(ROLE_LOADING);
    expect(rowsOf(card, "Conflicts")).toHaveLength(5);
    expect(cutLine(card, "Conflicts")).toHaveTextContent(/^Showing 5 of 12$/);

    await act(async () => answer([row("team-alerts", "admin")]));
    await waitFor(() => expect(button).not.toHaveAttribute("aria-disabled"));
    expect(rowsOf(card, "Conflicts")).toHaveLength(5);
    expect(cutLine(card, "Conflicts")).toHaveTextContent(/^Showing 5 of 12$/);
  });

  // Fails when an answer that lands after the card was read again draws its rows over
  // the new read's, or when the stopped request is left running.
  it("a List all in flight when the card is read again draws nothing", async () => {
    const card = await openWorklist(cut());
    let land: (answer: NamespaceWorklist) => void = () => {};
    vi.mocked(namespaceWorklist).mockImplementationOnce(() => new Promise((resolve) => (land = resolve)));
    await userEvent.click(listAll(card));
    expect(namespaceWorklist).toHaveBeenCalledTimes(2);
    const signal = vi.mocked(namespaceWorklist).mock.calls[1][1]?.signal as AbortSignal;
    expect(signal.aborted).toBe(false);

    vi.mocked(namespaceWorklist).mockResolvedValueOnce(cut());
    await userEvent.click(within(card).getByRole("button", { name: "Read again" }));
    await waitFor(() => expect(namespaceWorklist).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(listAll(card)).not.toHaveAttribute("aria-busy"));
    expect(signal.aborted).toBe(true);
    await act(async () => land(whole(conflicts(12))));
    expect(rowsOf(card, "Conflicts")).toHaveLength(5);
    expect(cutLine(card, "Conflicts")).toHaveTextContent(/^Showing 5 of 12$/);
    expect(listAll(card)).not.toHaveAttribute("aria-busy");
  });

  // The drawer's read rejects after the link is used. Fails when the card's rows are gone
  // or the card shows an error of its own.
  it("keeps the list when the runs section fails to load", async () => {
    vi.mocked(getRevisionRuns).mockRejectedValue(
      new ApiError({ status: 500, code: "INTERNAL", message: "the runs are away" }),
    );
    const card = await openWorklist(evidence());
    const before = rowsOf(card, "Conflicts").map((row) => row.textContent);
    await userEvent.click(within(card).getByRole("button", { name: "Runs deploy/window was served to" }));
    const opened = useStore.getState();
    expect(opened.inspectedSection).toBe("served");
    // The section the drawer unfolds, reading under the row's identity.
    render(<ServedRevisions namespace="team-alerts" kind="memory" itemKey={opened.inspectedMemoryKey ?? ""} />);
    await waitFor(() => expect(getRevisionRuns).toHaveBeenCalled());
    await screen.findByRole("alert");
    expect(rowsOf(card, "Conflicts").map((row) => row.textContent)).toEqual(before);
    expect(within(card).queryByRole("alert")).toBeNull();
    expect(within(card).queryByRole("button", { name: "Read again" })).not.toBeNull();
    expect(card).not.toHaveTextContent(/Couldn't|could not be read/);
  });
});
