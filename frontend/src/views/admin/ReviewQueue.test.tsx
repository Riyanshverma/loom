import { act, cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type {
  AllowlistRow,
  AutoResolvedRow,
  ConflictRow,
  LearningEntry,
  MemoryProposal,
  MyNamespaceEntry,
  ReviewCounts,
  SkillRow,
  WhoAmI,
} from "../../api";
import { resetNamespaceRoleCache } from "../../lib/namespaceRole";
import { readReviewCounts, reviewDecided, useStore } from "../../lib/state";
import { invalidateShared, resetReviewWork, sharedHealth } from "../../lib/sharedReads";
import { axeViolations } from "../../test/axe";
import { must } from "../../test/must";
import { reviewDecision, type ReviewResult } from "../../api/decisionReview";
import { listReviewQueue, type ReviewQueuePage } from "../../api/reviewQueue";
import { queueRow } from "../../test/reviewQueue";
import { decidedLine, onlyAnswerReports, OTHER_KINDS, ReviewQueue, useConflictDecisions } from "./ReviewQueue";
import { useFactResolves } from "./CuratorDraftReview";
import { ApiError } from "../../lib/errors";
import { SENSITIVE_READ_BY_KEY } from "../../lib/format";
import { resolveFailureWords } from "../../lib/reportReasons";

// The review queue is keyed to the namespace in the header: a reload after a decision
// must not paint the previous namespace's rows, and switching namespace must not leave
// the viewer on a sub-tab the new namespace hides.

vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    listConflicts: vi.fn(),
    acceptResolverSuggestions: vi.fn(async () => ({ results: [], requested: 0, resolved: 0, stale: 0, failed: 0 })),
    countReview: vi.fn(async () => ({ total: 0 })),
    resolveConflict: vi.fn(async () => ({ resolved: true, affected_memory_ids: [] })),
    listAllowlist: vi.fn(),
    removeAllowlist: vi.fn(async () => ({ removed: true })),
    listLearnings: vi.fn(),
    reviewLearning: vi.fn(),
    listAutoResolved: vi.fn(),
    autoResolvedNow: vi.fn(async (_id, rows) => rows),
    listUnsuperseded: vi.fn(),
    restoreMemory: vi.fn(),
    clearMemoryExpiry: vi.fn(),
    getMemoryById: vi.fn(),
    isSingleUser: vi.fn(() => false),
    listProposals: vi.fn(async () => ({ proposals: [], total: 0 })),
    proposeRevision: vi.fn(),
    listAuditLog: vi.fn(async () => ({ rows: [] })),
    listMemoryDuplicates: vi.fn(async () => ({ clusters: [] })),
    listDocumentDuplicates: vi.fn(async () => ({ doc_clusters: [] })),
    listMemoryAgents: vi.fn(async () => []),
    listMine: vi.fn(async () => []),
    // The Stewardship tab's reminder line reads the namespace's row: none is found, so it
    // draws nothing.
    getNamespace: vi.fn(async () => null),
    // The Skills tab's read, which no other tab makes.
    listSkillDrafts: vi.fn(async () => ({ skills: [], total: 0, next_cursor: "" })),
    // The Other tab's read.
    namespaceWorklist: vi.fn(),
  };
});
// The Meetings and chat tab's count and list: nothing waits unless a test says so.
const EMPTY_QUEUE: ReviewQueuePage = { rows: [], total: 0, participant_items: 0, older_total: 0, next_cursor: "" };
vi.mock("../../api/reviewQueue", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/reviewQueue")>()),
  listReviewQueue: vi.fn(async () => EMPTY_QUEUE),
}));
// A review made on the Meetings and chat tab.
vi.mock("../../api/decisionReview", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/decisionReview")>()),
  reviewDecision: vi.fn(),
}));
// The worklist's counts, which the tabs and the sidebar's badge read: a test that counts
// says so. Unread, every queue shows with no count.
vi.mock("../../api/reviewWork", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/reviewWork")>()),
  readReviewWork: vi.fn(async () => {
    throw new Error("not counted");
  }),
}));
// The pending suggestions, which the page's worklist count leaves out: none wait unless a
// test says so.
vi.mock("../../api/suggestionCount", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/suggestionCount")>()),
  countSuggestions: vi.fn(async () => ({ links: 0, entities: 0 })),
}));
// The Suggestions tab's lists, which no other tab reads: none listed.
vi.mock("../../api/suggestions", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/suggestions")>()),
  listSuggestions: vi.fn(async () => ({ suggestions: [], next_cursor: "", hidden: 0, paused_reason: "" })),
  decideSuggestions: vi.fn(),
}));
vi.mock("../../api/changeRequests", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/changeRequests")>()),
  listChangeRequests: vi.fn(async () => ({ cards: [], total: 0, next_cursor: "" })),
}));
// The Upstream changes tab's list, which no other tab reads.
vi.mock("../../api/upstream", () => ({
  listUpstreamChanges: vi.fn(async () => ({
    entries: [],
    total: 0,
    groups: 0,
    capped: false,
    unknownKind: false,
    failed: null,
  })),
  linkEdge: vi.fn(),
  countDependents: vi.fn(async () => 0),
}));
// The Labelled outputs tab's reads, which no other tab makes: nothing is listed.
vi.mock("../../api/labels", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/labels")>()),
  labelledList: vi.fn(async (_scope: unknown, view: string) => ({
    view,
    namespaces: [],
    rows: [],
    counts: [],
    declared: [],
    external: [],
    next_cursor: null,
  })),
  labelledWaiting: vi.fn(async () => []),
}));
// The Stewardship tab's read, which no other tab makes.
vi.mock("../../api/stewardship", () => ({
  listStewardship: vi.fn(async () => ({ items: [], counts: { total: 0 } })),
  getStewardship: vi.fn(),
  assignStewardship: vi.fn(),
  reviewStewardship: vi.fn(),
}));
// The Schema checks tab's read, which no other tab makes: no check is attached.
vi.mock("../../api/schemaChecks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/schemaChecks")>()),
  listSchemaChecks: vi.fn(async () => ({ items: [], counts: { total: 0 } })),
}));
vi.mock("../../api/corrections", async (original) => ({
  ...(await original<typeof import("../../api/corrections")>()),
  listCorrections: vi.fn(async () => ({ items: [], next_cursor: "" })),
}));
// The Reports tab's reads, which no other tab makes: no report is filed, and none is found.
vi.mock("../../api/reports", async (original) => ({
  ...(await original<typeof import("../../api/reports")>()),
  listReports: vi.fn(async () => ({ reports: [] })),
  getReport: vi.fn(async () => ({ found: false })),
  updateReport: vi.fn(),
}));
// The Reports tab's Answers view reads the labelled answers: none.
vi.mock("../../api/answerFeedback", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/answerFeedback")>()),
  listAnswerFeedback: vi.fn(async () => ({ items: [], next_cursor: "" })),
}));
// The Definitions tab's reads, which no other tab makes.
vi.mock("../../api/definitions", () => ({
  listDefinitions: vi.fn(async () => ({ count: 0, ceiling: 500, definitions: [] })),
  listDefinitionDisputes: vi.fn(async () => ({
    disputes: [],
    compared: 2,
    skipped: 0,
    capped: false,
    unread_names: [],
  })),
  allowBoth: vi.fn(),
  confirmDisagreement: vi.fn(),
}));
// The Curator tab's read, which no other tab makes, beside how many findings it asks for:
// the module's own constant, and nothing else of it.
vi.mock("../../api/curator", async (importOriginal) => ({
  CURATOR_FINDINGS_MAX: (await importOriginal<typeof import("../../api/curator")>()).CURATOR_FINDINGS_MAX,
  curatorStatus: vi.fn(async () => ({})),
}));
const confirmAction = vi.hoisted(() => vi.fn(async (_options: { signal?: AbortSignal }) => true));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction }));
// A proposal's review reads its suite checks: no suite covers the key.
vi.mock("../../api/suiteResults", () => ({ readSuiteResults: vi.fn(async () => ({ covered: false })) }));
const toast = vi.hoisted(() => vi.fn());
const toastError = vi.hoisted(() => vi.fn());
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast,
  toastError,
}));
// The Link audits tab's panel, which LinkAudits.test.tsx tests: here, where it is drawn.
vi.mock("./LinkAudits", () => ({ LinkAuditsPanel: () => <p>The extractors to audit</p> }));
// The restate flags the queue reads (restates.test.ts reads them through audit.list):
// none unless a test gives some.
vi.mock("./restates", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./restates")>();
  return { ...actual, useRestates: vi.fn(() => actual.NO_RESTATES) };
});
import { NO_RESTATES, RESTATES_EVENT, restatesFrom, useRestates } from "./restates";
import { readReviewWork, REVIEW_KINDS, type ReviewWork } from "../../api/reviewWork";
import { listUpstreamChanges } from "../../api/upstream";
import { labelledList } from "../../api/labels";
import { listChangeRequests } from "../../api/changeRequests";
import * as upstream from "../../lib/upstream";
import { countSuggestions } from "../../api/suggestionCount";
import { listSuggestions } from "../../api/suggestions";
import { listStewardship } from "../../api/stewardship";
import { listSchemaChecks } from "../../api/schemaChecks";
import { getReport, listReports, updateReport, type ReportDetail } from "../../api/reports";
import { curatorStatus, type CuratorDraft } from "../../api/curator";
import { listDefinitionDisputes, listDefinitions } from "../../api/definitions";
// Loaded here, so the tab's lazy import of its panel resolves from the module cache.
import "./Definitions";
import {
  acceptResolverSuggestions,
  countReview,
  getMemoryById,
  isSingleUser,
  listAllowlist,
  listAuditLog,
  listAutoResolved,
  autoResolvedNow,
  listConflicts,
  listLearnings,
  listMemoryDuplicates,
  listDocumentDuplicates,
  listProposals,
  listSkillDrafts,
  listUnsuperseded,
  namespaceWorklist,
  proposeRevision,
  removeAllowlist,
  resolveConflict,
  clearMemoryExpiry,
  restoreMemory,
  reviewLearning,
} from "../../api";

const ORG = "dev";
const WAIT = { timeout: 5000 };
const QUEUE = "/admin/review_queue";
const address = () => window.location.pathname + window.location.search;
const selected = (name: RegExp) => expect(screen.getByRole("tab", { name })).toHaveAttribute("aria-selected", "true");
/** Opens a tab of `groupName`, picking that group first when the other one is shown. */
async function openIn(groupName: "To decide" | "Browse", name: RegExp) {
  const group = await screen.findByRole("button", { name: groupName }, WAIT);
  if (group.getAttribute("aria-pressed") !== "true") await userEvent.click(group);
  await userEvent.click(await screen.findByRole("tab", { name }, WAIT));
}
const openBrowse = (name: RegExp) => openIn("Browse", name);
const openDecide = (name: RegExp) => openIn("To decide", name);
async function openExceptions() {
  if (!screen.queryByRole("button", { name: "Exceptions" })) await openDecide(/Conflicts/);
  await userEvent.click(await screen.findByRole("button", { name: "Exceptions" }));
}

const conflict = (key: string): ConflictRow => ({
  memory_id: `id-${key}`,
  memory_key: key,
  memory_type: "semantic",
  value: `value of ${key}`,
  version: 1,
  pinned: false,
  created_at: "2026-09-20T00:00:00Z",
  conflict_with: ["peer-000000000000"],
  content_sha256: "",
});

// Keep adjacent nanoseconds distinct even when they fit in the same JavaScript number.
const asserted = (tick: number, effective = tick, dated_day = "") => ({
  asserted_ns: String(1770000000000000000n + BigInt(tick)),
  effective_ns: String(1770000000000000000n + BigInt(effective)),
  dated_day,
});

/** Two conflicted rows that name each other, `a` the newer. */
const pairOf = (a: string, b: string, version: number): ConflictRow[] => [
  { ...conflict(a), claim_order: asserted(2), version: version + 1, conflict_with: [`id-${b}`] },
  { ...conflict(b), claim_order: asserted(1), version, conflict_with: [`id-${a}`] },
];

const proposal: MemoryProposal = {
  memory_key: "deploy_window",
  memory_id: "m1",
  content_sha256: "a".repeat(64),
  agent: "a",
  value_preview: "Tuesdays",
  sensitivity: "",
  created_at: "2000-01-01 00:00:00",
  graded_passes: 1,
  graded_fails: 0,
  ready: "",
};
const learning = (key: string): LearningEntry => ({
  candidate_id: `c-${key}`,
  memory_key: key,
  memory_type: "semantic",
  proposed_value: "v",
  supporter_count: 2,
  confidence_avg: 0.9,
  supporters: [],
  rationale: "",
  status: "pending",
  proposed_at: "2026-09-20T00:00:00Z",
  decided_at: null,
  decided_by: "",
  decision_reason: "",
});

const exception = (a: string, b: string): AllowlistRow => ({
  memory_key_a: a,
  memory_key_b: b,
  allowed_at: "2026-09-20T00:00:00Z",
  allowed_by: "op@x",
  reason: "",
});

const retired = (key: string, extra: Partial<AutoResolvedRow> = {}): AutoResolvedRow => ({
  memory_id: `id-${key}`,
  memory_key: key,
  agent: "claude",
  user_id: "u1",
  session_id: "s1",
  superseded_by: `id-${key}-new`,
  reason: "conflict_resolver",
  ts: "2026-10-01T10:00:00Z",
  // Served now: whether a record's Undo shows as Restored turns on the record.
  current: { status: "active", superseded_by: "" },
  ...extra,
});

const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: ORG,
  roles: ["USER"],
  namespaces: ["ns-a", "ns-b"],
};

const member = (namespace: string, role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

/** `role`: the viewer's role on ns-a and ns-b; unset, the role is unknown. */
function seed(namespace: string, role?: MyNamespaceEntry["role"]) {
  act(() => {
    useStore.setState({
      identity: { org: ORG, namespace, agent: "loom-ui" },
      whoami: role ? person : null,
      myNamespaces: role ? [member("ns-a", role), member("ns-b", role)] : null,
    });
  });
}

const page = (rows: AutoResolvedRow[], next_cursor: string | null = null) => ({ rows, next_cursor });
/** A worklist answer: every kind the queue counts, at `some`'s count or 0, settled by `settleRole`. */
const counted = (some: Record<string, number>, settleRole = "admin"): ReviewWork => ({
  counts: Object.fromEntries(REVIEW_KINDS.map((k) => [k, { n: some[k] ?? 0, capped: false, settleRole }])),
  hidden: [],
  unknown: [],
});
const tabNames = () => screen.getAllByRole("tab").map((t) => t.textContent);

describe("ReviewQueue", () => {
  beforeEach(() => {
    useStore.setState({ reviewWork: {} });
    useConflictDecisions.setState({}, true);
    resetReviewWork();
    window.history.replaceState(null, "", QUEUE);
    vi.mocked(listConflicts).mockReset();
    vi.mocked(namespaceWorklist).mockClear();
    vi.mocked(countReview).mockReset();
    vi.mocked(countReview).mockResolvedValue({ total: 0 });
    vi.mocked(listAuditLog).mockReset();
    vi.mocked(listAuditLog).mockResolvedValue({ rows: [] });
    vi.mocked(acceptResolverSuggestions).mockReset();
    // A test that resolves counts its own resolves.
    vi.mocked(resolveConflict).mockReset();
    confirmAction.mockReset();
    confirmAction.mockResolvedValue(true);
    vi.mocked(listAllowlist).mockReset();
    vi.mocked(listLearnings).mockReset();
    vi.mocked(listProposals).mockReset();
    // A test that opens Duplicates as an admin reads them; the next one starts from none.
    vi.mocked(listMemoryDuplicates).mockClear();
    vi.mocked(listDocumentDuplicates).mockClear();
    // The Meetings and chat tab reads its count when it opens: a test counts its own reads.
    vi.mocked(listReviewQueue).mockClear();
    vi.mocked(listAllowlist).mockResolvedValue({ rows: [] });
    vi.mocked(listLearnings).mockResolvedValue({ rows: [] });
    vi.mocked(listAutoResolved).mockReset();
    vi.mocked(listUnsuperseded).mockReset();
    vi.mocked(restoreMemory).mockReset();
    vi.mocked(listAutoResolved).mockResolvedValue(page([]));
    resetNamespaceRoleCache();
    invalidateShared();
    vi.mocked(listUnsuperseded).mockResolvedValue(new Map());
    vi.mocked(proposeRevision).mockReset();
    vi.mocked(proposeRevision).mockResolvedValue({ found: true, suggestions: [] });
    vi.mocked(getMemoryById).mockReset();
    vi.mocked(getMemoryById).mockResolvedValue({
      found: false,
      memory_id: "",
      namespace: "",
      memory_key: "",
      value: null,
      version: null,
      pinned: false,
      created_at: null,
    });
    vi.mocked(readReviewWork).mockReset();
    vi.mocked(readReviewWork).mockRejectedValue(new Error("not counted"));
    vi.mocked(countSuggestions).mockReset();
    vi.mocked(countSuggestions).mockResolvedValue({ links: 0, entities: 0 });
    vi.mocked(listSuggestions).mockClear();
    vi.mocked(listChangeRequests).mockClear();
  });

  it.each(["bot", ""])("opens the exact hint memory for writer %j, user and session", async (agent) => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: pairOf("hint:one", "hint:two", 2), next_before_version: null });
    vi.mocked(getMemoryById).mockResolvedValue({
      found: true,
      memory_id: "id-hint:two",
      memory_key: "hint:two",
      namespace: "ns-a",
      agent,
      user_id: "user",
      session_id: "session",
      pinned: false,
      created_at: null,
      version: 1,
      value: "full",
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Open memory hint:two" }));
    expect(getMemoryById).toHaveBeenCalledWith(ORG, "id-hint:two", expect.objectContaining({ omit_high_value: true }));
    await waitFor(() =>
      expect(useStore.getState()).toMatchObject({
        inspectedMemoryKey: "hint:two",
        inspectedAgent: agent,
        inspectedScope: { exact: true, memoryId: "id-hint:two", namespace: "ns-a" },
        inspectedOwner: { user_id: "user", session_id: "session" },
      }),
    );
    useStore.getState().inspect(null);
  });

  it.each(["d", "a", "b"])(
    "keeps the last memory opened (%s) when an earlier related link answers late",
    async (last) => {
      vi.mocked(listConflicts).mockResolvedValue({
        rows: [
          { ...conflict("a"), conflict_with: ["id-b", "id-c", "id-d"] },
          ...["b", "c", "d"].map((key) => ({ ...conflict(key), conflict_with: ["id-a"] })),
        ],
        next_before_version: null,
      });
      const memory = (key: string) => ({
        ...conflict(key),
        found: true,
        namespace: "ns-a",
        agent: "bot",
        user_id: "user",
        session_id: "session",
      });
      let finish: () => void = () => {};
      vi.mocked(getMemoryById)
        .mockImplementationOnce(() => new Promise((done) => (finish = () => done(memory("c")))))
        .mockResolvedValueOnce(memory(last));
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByText("Other memories named by A (2)", {}, WAIT));
      await user.click(await screen.findByRole("button", { name: "Open memory c" }, WAIT));
      const earlier = vi.mocked(getMemoryById).mock.calls.at(-1)?.[2]?.signal;
      await user.click(screen.getByRole("button", { name: "Open memory " + last }));
      expect(useStore.getState().inspectedMemoryKey).toBe(last);
      await act(async () => finish());
      expect(useStore.getState().inspectedMemoryKey).toBe(last);
      expect(earlier?.aborted).toBe(true);
      useStore.getState().inspect(null);
    },
  );

  it("explains how to find an ambiguous memory without opening a different one", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: pairOf("hint:one", "hint:two", 2), next_before_version: null });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Open memory hint:two" }));
    await waitFor(
      () => expect(toast).toHaveBeenCalledWith(expect.stringMatching(/ID.*Memories.*hint:two.*namespace/), "error"),
      WAIT,
    );
    expect(useStore.getState().inspectedMemoryKey).toBeFalsy();
  });

  it("continues arrow navigation from the comparison without taking keys from its controls", async () => {
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [...pairOf("first", "second", 30), ...pairOf("third", "fourth", 20)],
      next_before_version: null,
    });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    const first = await screen.findByRole("button", { name: "first and second" });
    const last = await screen.findByRole("button", { name: "third and fourth" });
    await user.click(first);
    expect(screen.getByRole("region", { name: "Compare memories" })).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(last).toHaveFocus();
    await user.keyboard("{Enter}{ArrowUp}");
    expect(first).toHaveFocus();
    const key = await screen.findByRole("button", { name: "Open memory third" });
    key.focus();
    await user.keyboard("{ArrowDown}");
    expect(key).toHaveFocus();
  });

  it("cancels the missing peer read when leaving the Conflicts tab", async () => {
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: pairOf("a", "b", 30), next_before_version: 30 })
      .mockImplementationOnce(() => new Promise(() => {}));
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }));
    const signal = vi.mocked(listConflicts).mock.calls[1][1]?.signal;
    await user.click(screen.getByRole("tab", { name: /Duplicates/ }));
    expect(signal?.aborted).toBe(true);
    expect(listAuditLog).not.toHaveBeenCalled();
  });

  it("allows another suggestion check after the missing peer read times out", async () => {
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: pairOf("a", "b", 30), next_before_version: 30 })
      .mockImplementationOnce(
        (_scope, opts) =>
          new Promise((_resolve, reject) => {
            opts?.signal?.addEventListener("abort", () => reject(new Error("Read timed out")));
          }),
      )
      .mockResolvedValue({ rows: pairOf("c", "d", 20), next_before_version: null });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    const ask = () => screen.findByRole("button", { name: "Show resolver suggestions" });
    const button = await ask();
    const deadline = new AbortController();
    // The browser can supply a deadline without supporting AbortSignal.any.
    vi.stubGlobal("AbortSignal", { timeout: () => deadline.signal });
    try {
      await user.click(button);
    } finally {
      vi.unstubAllGlobals();
    }
    act(() => deadline.abort());
    await user.click(await ask());
    expect(await screen.findByText(/no saved comparisons for these pairs/)).toBeVisible();
    expect(listConflicts).toHaveBeenCalledTimes(3);
    expect(listAuditLog).toHaveBeenCalledTimes(1);
  });

  it("retries the failed history read without adding another page of conflicts", async () => {
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: pairOf("a", "b", 30), next_before_version: 30 })
      .mockResolvedValueOnce({ rows: pairOf("c", "d", 20), next_before_version: 20 })
      .mockResolvedValue({ rows: pairOf("e", "f", 10), next_before_version: null });
    vi.mocked(listAuditLog)
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue({ rows: [], next_cursor: null });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    const ask = () => screen.findByRole("button", { name: "Show resolver suggestions" });
    await user.click(await ask());
    await user.click(await ask());
    expect(await screen.findByText(/no saved comparisons for these pairs/)).toBeVisible();
    expect(listConflicts).toHaveBeenCalledTimes(2);
    expect(listAuditLog).toHaveBeenCalledTimes(2);
  });

  it("reads the missing peer and finds older judgements for just the loaded conflicts", async () => {
    const [a, b] = pairOf("a", "b", 10);
    const cursor = "1780000000000000050";
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({
        rows: [{ ...a, version: Number(cursor), content_sha256: "a" }],
        next_before_version: Number(cursor),
        next_version_cursor: cursor,
      })
      .mockResolvedValueOnce({
        rows: [{ ...b, version: Number("1780000000000000049"), content_sha256: "b" }],
        next_before_version: null,
      });
    vi.mocked(listAuditLog)
      .mockResolvedValueOnce({ rows: [], next_cursor: "older" })
      .mockResolvedValueOnce({
        rows: [
          {
            ts: "2026-09-21T00:00:00Z",
            event_type: "memory.conflict_resolver",
            actor: "process:loom",
            request_id: "",
            row_hash: "new",
            subject: JSON.stringify({
              memory_id: a.memory_id,
              content_sha256: "a",
              pairs: [
                {
                  peer_id: b.memory_id,
                  memory_sha256: "a",
                  peer_sha256: "b",
                  action: "flag",
                  verdict: "update",
                  confidence: 0.95,
                  same_entity: true,
                  same_attribute: true,
                },
              ],
            }),
          },
        ],
        next_cursor: null,
      });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await screen.findByRole("table", { name: "Conflicts" }, WAIT);
    // The resolver's audit rows are read when asked for, not on every visit.
    expect(listAuditLog).not.toHaveBeenCalled();
    await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
    expect(await screen.findByText("Resolver update suggestions")).toBeVisible();
    expect(listConflicts).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ before_version: cursor }));
    expect(vi.mocked(listAuditLog).mock.calls[0][1]).toMatchObject({ resolver_memory_ids: [a.memory_id, b.memory_id] });
    await waitFor(() => expect(listAuditLog).toHaveBeenCalledTimes(2), WAIT);
    expect(vi.mocked(listAuditLog).mock.calls[1][1]).toMatchObject({ cursor: "older", limit: 500 });
    await waitFor(
      () => expect(screen.queryByRole("button", { name: "Load older suggestions" })).not.toBeInTheDocument(),
      WAIT,
    );
  });

  it.each([
    [null, /No recorded comparison was found for this pair/],
    [{ action: "clear", verdict: "related" }, /last comparison found no update/],
    [
      { memory_sha256: undefined, peer_sha256: undefined, same_entity: undefined, same_attribute: undefined },
      /cannot verify both versions/,
    ],
    [{ peer_sha256: "old text" }, /changed since the comparison/],
    [{ same_attribute: false }, /updates the same fact/],
    [{ confidence: null }, /flagged this update for individual review/],
  ] as const)("explains why a pair needs review (%o)", async (variation, message) => {
    const rows = pairOf("first", "second", 10).map((r) => ({ ...r, content_sha256: r.memory_key }));
    vi.mocked(listConflicts).mockResolvedValue({ rows, next_before_version: null });
    const comparison = {
      ts: rows[0].created_at,
      event_type: "memory.conflict_resolver",
      actor: "process:loom",
      request_id: "",
      row_hash: "comparison",
      subject: JSON.stringify({
        memory_id: "id-first",
        content_sha256: "first",
        pairs: [
          {
            peer_id: "id-second",
            action: "flag",
            verdict: "update",
            memory_sha256: "first",
            peer_sha256: "second",
            same_entity: true,
            same_attribute: true,
            confidence: 0.98,
            ...variation,
          },
        ],
      }),
    };
    vi.mocked(listAuditLog).mockResolvedValue({ rows: variation ? [comparison] : [], next_cursor: null });
    vi.mocked(proposeRevision).mockResolvedValue({ found: true, suggestions: [] });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Show resolver suggestions" }));
    expect(await screen.findByText(message)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Load older suggestions" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Accept selected" })).toBeNull();
    expect(resolveConflict).not.toHaveBeenCalled();
  });

  it("explains a contradiction and gives a separate rule-based suggestion without settling it", async () => {
    const rows = pairOf("first", "second", 10).map((r) => ({ ...r, content_sha256: r.memory_key }));
    vi.mocked(listConflicts).mockResolvedValue({ rows, next_before_version: null });
    vi.mocked(listAuditLog).mockResolvedValue({
      rows: [
        {
          ts: rows[0].created_at,
          event_type: "memory.conflict_resolver",
          actor: "process:loom",
          request_id: "",
          row_hash: "hash",
          subject: JSON.stringify({
            memory_id: "id-first",
            content_sha256: "first",
            pairs: [
              {
                peer_id: "id-second",
                action: "flag",
                verdict: "contradiction",
                memory_sha256: "first",
                peer_sha256: "second",
              },
            ],
          }),
        },
      ],
    });
    vi.mocked(proposeRevision).mockResolvedValue({
      found: true,
      suggestions: [{ decision: "allow", rationale: "Different keys can both hold." }],
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Show resolver suggestions" }));
    const guidance = await screen.findByText("Can these claims coexist?");
    expect(proposeRevision).toHaveBeenCalledWith(expect.anything(), "id-first", "id-second");
    expect(guidance.parentElement).toHaveTextContent("Choose Allow both only if both claims can hold.");
    expect(screen.getByText(/The resolver found a contradiction/)).toBeVisible();
    expect(screen.queryByText(/Different keys can both hold/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Accept selected" })).toBeNull();
    expect(resolveConflict).not.toHaveBeenCalled();
  });

  it("clears the automatic decision hint when more conflicts reset suggestions", async () => {
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: pairOf("a", "b", 30), next_before_version: 30 })
      .mockResolvedValueOnce({ rows: pairOf("c", "d", 20), next_before_version: 20 })
      .mockResolvedValueOnce({ rows: pairOf("e", "f", 10), next_before_version: null });
    vi.mocked(listAuditLog).mockResolvedValue({ rows: [], next_cursor: null });
    vi.mocked(proposeRevision).mockResolvedValue({
      found: true,
      suggestions: [{ decision: "allow", rationale: "Different keys can both hold." }],
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Show resolver suggestions" }));
    expect(await screen.findByText("Can these claims coexist?")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByRole("button", { name: "Show resolver suggestions" })).toBeVisible();
    expect(screen.queryByText("Can these claims coexist?")).toBeNull();
  });

  it("stops when a server repeats a cursor and explains the incomplete search", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: pairOf("a", "b", 10), next_before_version: null });
    vi.mocked(listAuditLog).mockResolvedValue({ rows: [], next_cursor: "same" });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Show resolver suggestions" }));
    expect(await screen.findByText(/could not check the full resolver history/i)).toBeVisible();
    expect(listAuditLog).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("button", { name: "Load older suggestions" })).toBeNull();
  });

  it("ignores an older audit page returned after a same-namespace reload", async () => {
    let finishOld: (page: { rows: []; next_cursor: string | null }) => void = () => {};
    vi.mocked(listConflicts).mockResolvedValue({ rows: pairOf("a", "b", 10), next_before_version: null });
    vi.mocked(resolveConflict).mockResolvedValueOnce({ resolved: false, affected_memory_ids: [] });
    vi.mocked(listAuditLog)
      .mockResolvedValueOnce({ rows: [], next_cursor: "old" })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishOld = resolve;
          }),
      )
      .mockResolvedValueOnce({ rows: [], next_cursor: "fresh" })
      .mockResolvedValueOnce({ rows: [], next_cursor: null });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
    await waitFor(() => expect(listAuditLog).toHaveBeenCalledTimes(2), WAIT);
    await user.click(screen.getByRole("button", { name: /Keep A/ }));
    await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
    await waitFor(() => expect(listAuditLog).toHaveBeenCalledTimes(4), WAIT);
    await act(async () => finishOld({ rows: [], next_cursor: "stale" }));
    await waitFor(() => expect(listAuditLog).toHaveBeenCalledTimes(4), WAIT);
    expect(vi.mocked(listAuditLog).mock.calls[3][1]).toMatchObject({ cursor: "fresh" });
  });

  function twoResolverSuggestions() {
    const hashA = "a".repeat(64);
    const hashB = "b".repeat(64);
    const hashC = "d".repeat(64);
    const hashD = "e".repeat(64);
    const page: Awaited<ReturnType<typeof listConflicts>> = {
      rows: [
        {
          ...conflict("a"),
          memory_id: "a",
          claim_order: asserted(2),
          conflict_with: ["b"],
          content_sha256: hashA,
          value: "new",
          capture_origin: "codex",
        },
        {
          ...conflict("b"),
          memory_id: "b",
          claim_order: asserted(1),
          conflict_with: ["a"],
          content_sha256: hashB,
          value: "old",
          capture_origin: "codex",
        },
        {
          ...conflict("c"),
          memory_id: "c",
          claim_order: asserted(2),
          conflict_with: ["b", "d"],
          content_sha256: hashC,
          value: "newer",
          capture_origin: "claude-code",
        },
        {
          ...conflict("d"),
          memory_id: "d",
          claim_order: asserted(1),
          conflict_with: ["c"],
          content_sha256: hashD,
          value: "older",
          capture_origin: "claude-code",
        },
      ],
      next_before_version: null,
    };
    vi.mocked(listConflicts).mockResolvedValue(page);
    vi.mocked(listAuditLog).mockResolvedValue({
      rows: [
        {
          ts: "2026-09-20T00:00:00Z",
          event_type: "memory.conflict_resolver",
          actor: "process:loom",
          request_id: "",
          row_hash: "c".repeat(64),
          subject: JSON.stringify({
            memory_id: "a",
            content_sha256: hashA,
            pairs: [
              {
                peer_id: "b",
                peer_sha256: hashB,
                memory_sha256: hashA,
                action: "flag",
                verdict: "update",
                confidence: 0.99,
                same_entity: true,
                same_attribute: true,
              },
            ],
          }),
        },
        {
          ts: "2026-09-20T00:00:00Z",
          event_type: "memory.conflict_resolver",
          actor: "process:loom",
          request_id: "",
          row_hash: "f".repeat(64),
          subject: JSON.stringify({
            memory_id: "c",
            content_sha256: hashC,
            pairs: [
              {
                peer_id: "d",
                peer_sha256: hashD,
                memory_sha256: hashC,
                action: "flag",
                verdict: "update",
                confidence: 0.98,
                same_entity: true,
                same_attribute: true,
              },
            ],
          }),
        },
      ],
    });
    return { hashA, hashB, hashC, hashD, rows: page.rows };
  }

  it.each([
    [asserted(1), asserted(2), /suggested replacement is older/],
    [asserted(2, 0), asserted(1), /suggested replacement is older/],
    [asserted(2), asserted(2), /dates do not establish/],
    [asserted(2, 2, "2026-01-01"), asserted(1, 1, "2026-01-01"), /same effective date/],
    [{ ...asserted(2), restored: { b: asserted(3).asserted_ns } }, asserted(1), /reviewer reversed/],
    [asserted(2), { ...asserted(1), restored: { a: asserted(3).asserted_ns } }, /reviewer reversed/],
    [undefined, asserted(2), /could not confirm when/],
    [asserted(2), { ...asserted(1), asserted_ns: "1.5" }, /could not confirm when/],
  ] as const)("keeps an update for individual review if the order fails (%o vs %o)", async (a, b, why) => {
    const { rows } = twoResolverSuggestions();
    rows[0].claim_order = a;
    rows[1].claim_order = b;
    vi.mocked(listConflicts).mockResolvedValue({ rows: rows.slice(0, 2), next_before_version: null });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
    expect(await screen.findByText(why, {}, WAIT)).toBeVisible();
    if (a?.dated_day) expect(screen.getAllByText("2026-01-01")).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Accept selected" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Load older suggestions" })).toBeNull();
    expect(screen.getByRole("button", { name: "Keep A" })).toBeVisible();
  });

  it("breaks equal effective times with the original assertion, ignoring metadata edits", async () => {
    const { rows } = twoResolverSuggestions();
    rows[0].claim_order = asserted(2, 0);
    rows[1].claim_order = { ...asserted(1, 0), restored: { a: asserted(2).asserted_ns } };
    rows[1].version = rows[0].version + 1;
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
    expect(await screen.findByRole("checkbox", { name: /Keep a and retire b/ }, WAIT)).toBeVisible();
    expect(screen.getAllByText(/Value recorded/).length).toBeGreaterThanOrEqual(2);
  });

  it.each([false, true])(
    "counts only the remaining visible checks after a manual decision (second selected: %s)",
    async (both) => {
      const { hashC, hashD } = twoResolverSuggestions();
      vi.mocked(resolveConflict).mockResolvedValue({ resolved: true, affected_memory_ids: ["a", "b"], total: 1 });
      vi.mocked(acceptResolverSuggestions).mockResolvedValue({
        requested: 1,
        resolved: 1,
        stale: 0,
        failed: 0,
        results: [{ memory_id: "c", peer_id: "d", status: "resolved" }],
      });
      seed("ns-a", "admin");
      render(<ReviewQueue />);
      const user = userEvent.setup();
      await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
      await user.click(await screen.findByRole("checkbox", { name: /Keep a and retire b/ }, WAIT));
      if (both) await user.click(screen.getByRole("checkbox", { name: /Keep c and retire d/ }));
      await user.click(screen.getByRole("button", { name: "Keep A" }));
      await waitFor(() => expect(screen.queryByRole("checkbox", { name: /Keep a and retire b/ })).toBeNull(), WAIT);
      expect(screen.getByText(both ? "1 selected" : "0 selected")).toBeVisible();
      const accept = screen.getByRole("button", { name: "Accept selected" });
      if (both) {
        expect(accept).toBeEnabled();
        await user.click(accept);
        expect(acceptResolverSuggestions).toHaveBeenCalledWith(expect.anything(), [
          { memory_id: "c", peer_id: "d", memory_sha256: hashC, peer_sha256: hashD },
        ]);
      } else {
        expect(accept).toBeDisabled();
        expect(screen.getByRole("button", { name: "Clear selection" })).toBeDisabled();
        expect(acceptResolverSuggestions).not.toHaveBeenCalled();
      }
    },
  );

  it.each([
    ["namespaces", "both"],
    ["namespaces", "first"],
    ["namespaces", "second"],
    ["Exceptions", "both"],
    ["Exceptions", "first"],
    ["Exceptions", "second"],
  ])(
    "keeps bulk confirmation only for an unchanged selection after switching to %s and back (%s checked)",
    async (route, checked) => {
      const { hashC, hashD } = twoResolverSuggestions();
      // Another replica's fresh count can still include the decided pair.
      vi.mocked(countReview).mockResolvedValue({ total: 4, open_conflicts: 2 });
      let finish: () => void = () => {};
      vi.mocked(resolveConflict).mockImplementationOnce(
        () =>
          new Promise((done) => {
            finish = () => done({ resolved: true, affected_memory_ids: ["a", "b"], total: 1 });
          }),
      );
      vi.mocked(acceptResolverSuggestions).mockResolvedValue({
        requested: 1,
        resolved: 1,
        stale: 0,
        failed: 0,
        results: [{ memory_id: "c", peer_id: "d", status: "resolved" }],
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByRole("button", { name: "Keep A" }, WAIT));
      if (route === "Exceptions") {
        await user.click(screen.getByRole("button", { name: "Exceptions" }));
        await user.click(screen.getByRole("button", { name: "Open conflicts" }));
      } else {
        seed("ns-b", "admin");
        await waitFor(() => expect(listConflicts).toHaveBeenCalledTimes(2), WAIT);
        seed("ns-a", "admin");
      }
      await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
      await screen.findByText("Resolver update suggestions", {}, WAIT);
      if (checked !== "second") await user.click(screen.getByRole("checkbox", { name: /Keep a and retire b/ }));
      if (checked !== "first") await user.click(screen.getByRole("checkbox", { name: /Keep c and retire d/ }));
      let confirm: (answer: boolean) => void = () => {};
      confirmAction.mockImplementationOnce(() => new Promise<boolean>((done) => (confirm = done)));
      const accept = () => screen.getByRole("button", { name: "Accept selected" });
      await user.click(accept());
      const signal = confirmAction.mock.calls[0][0].signal;
      await act(async () => finish());
      expect(screen.getByText("1 of 1 loaded")).toBeVisible();
      expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();
      expect(screen.getByText(checked === "first" ? "0 selected" : "1 selected")).toBeVisible();
      await act(async () => confirm(true));
      if (checked !== "second") {
        expect(acceptResolverSuggestions).not.toHaveBeenCalled();
        expect(signal?.aborted).toBe(true);
        if (checked === "first") {
          expect(accept()).toBeDisabled();
          return;
        }
        await user.click(accept());
      }
      expect(acceptResolverSuggestions).toHaveBeenCalledTimes(1);
      expect(acceptResolverSuggestions).toHaveBeenCalledWith({ org: ORG, namespace: "ns-a" }, [
        { memory_id: "c", peer_id: "d", memory_sha256: hashC, peer_sha256: hashD },
      ]);
    },
  );

  it.each([0, 1, 2])(
    "checks a bulk count for a lagging replica or newly arrived pairs (%i arrivals)",
    async (arrivals) => {
      const { rows } = twoResolverSuggestions();
      const added = Array.from({ length: arrivals }, (_, i) => pairOf(`new-${i}`, `peer-${i}`, 30 - i * 2)).flat();
      const count = Math.max(2, arrivals + 1);
      vi.mocked(countReview)
        .mockResolvedValueOnce({ total: 4, open_conflicts: 2 })
        .mockResolvedValue({ total: count * 2, open_conflicts: count });
      vi.mocked(acceptResolverSuggestions).mockResolvedValue({
        requested: 1,
        resolved: 1,
        stale: 0,
        failed: 0,
        results: [{ memory_id: "a", peer_id: "b", status: "resolved" }],
      });
      seed("ns-a", "admin");
      render(<ReviewQueue />);
      const user = userEvent.setup();
      await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
      await user.click(await screen.findByRole("checkbox", { name: /Keep a and retire b/ }, WAIT));
      if (arrivals) {
        vi.mocked(listConflicts).mockResolvedValue({
          rows: [...added, ...rows.slice(2)],
          next_before_version: null,
        });
      }
      await user.click(screen.getByRole("button", { name: "Accept selected" }));
      expect(countReview).toHaveBeenCalledTimes(2);
      if (arrivals) {
        expect(screen.getByText(`1 of ${count} loaded`)).toBeVisible();
        await user.click(screen.getByRole("button", { name: "Refresh conflicts" }));
        expect(await screen.findByRole("button", { name: "new-0 and peer-0" }, WAIT)).toBeVisible();
        expect(screen.getByText(`${count} of ${count} loaded`)).toBeVisible();
        expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();
        expect(acceptResolverSuggestions).toHaveBeenCalledTimes(1);
        return;
      }
      expect(screen.getByText("1 of 1 loaded")).toBeVisible();
      expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();
    },
  );

  it.each(["lagging replica", "failed page"])(
    "keeps the remaining work and resolver status after bulk decisions with a %s",
    async (scenario) => {
      const { rows } = twoResolverSuggestions();
      vi.mocked(listConflicts).mockResolvedValue({
        rows: [...rows, ...pairOf("e", "f", 4)],
        next_before_version: null,
      });
      const one = { plugin_captured: 1, caller_written: 0, agent_written: 0, unknown: 0 };
      vi.mocked(countReview).mockResolvedValue({
        total: 6,
        open_conflicts: 3,
        backlog: { pending_judgement: one, resolver_judged: one, cosine_only: one },
      });
      seed("ns-a", "admin");
      render(<ReviewQueue />);
      const user = userEvent.setup();
      await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
      for (const [memory_id, peer_id, remaining] of [
        ["a", "b", 2],
        ["c", "d", 1],
      ] as const) {
        await user.click(
          await screen.findByRole("checkbox", { name: new RegExp(`Keep ${memory_id} and retire ${peer_id}`) }, WAIT),
        );
        vi.mocked(acceptResolverSuggestions).mockResolvedValueOnce({
          requested: 1,
          resolved: 1,
          stale: 0,
          failed: 0,
          results: [{ memory_id, peer_id, status: "resolved" }],
        });
        if (scenario === "failed page") vi.mocked(listConflicts).mockRejectedValueOnce(new Error("offline"));
        await user.click(screen.getByRole("button", { name: "Accept selected" }));
        expect(screen.getByText(`${remaining} of ${remaining} loaded`)).toBeVisible();
        expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();
        expect(screen.getByText("Resolver status and memory sources")).toBeVisible();
      }
      expect(acceptResolverSuggestions).toHaveBeenCalledTimes(2);
    },
  );

  it("keeps checked pairs on the second suggestion page when a first-page decision lands", async () => {
    const pairs = Array.from({ length: 102 }, (_, i) =>
      pairOf(`new-${i}`, `old-${i}`, 500 - 2 * i).map((row) => ({ ...row, content_sha256: row.memory_key })),
    );
    const rows = pairs.flat();
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: pairs[0], next_before_version: null })
      .mockResolvedValueOnce({ rows: rows.slice(0, 50), next_before_version: 450 })
      .mockResolvedValue({ rows: rows.slice(50), next_before_version: null });
    vi.mocked(listAuditLog).mockResolvedValue({
      rows: pairs.map(([a, b]) => ({
        ts: a.created_at,
        event_type: "memory.conflict_resolver",
        actor: "process:loom",
        request_id: "",
        row_hash: a.memory_id,
        subject: JSON.stringify({
          memory_id: a.memory_id,
          content_sha256: a.content_sha256,
          pairs: [
            {
              peer_id: b.memory_id,
              memory_sha256: a.content_sha256,
              peer_sha256: b.content_sha256,
              action: "flag",
              verdict: "update",
              same_entity: true,
              same_attribute: true,
              confidence: 0.99,
            },
          ],
        }),
      })),
      next_cursor: null,
    });
    vi.mocked(countReview).mockResolvedValue({ total: 202, open_conflicts: 101 });
    let finish: () => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(
      () =>
        new Promise((done) => {
          finish = () =>
            done({
              resolved: true,
              affected_memory_ids: pairs[0].map((r) => r.memory_id),
              total: 202,
              open_conflicts: 101,
            });
        }),
    );
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await user.click(await screen.findByRole("button", { name: "Keep A" }, WAIT));
    await user.click(screen.getByRole("button", { name: "Exceptions" }));
    await user.click(screen.getByRole("button", { name: "Open conflicts" }));
    await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
    fireEvent.click(await screen.findByText("Next suggestions", {}, WAIT));
    fireEvent.click(screen.getByText("Select this page"));
    let confirm: (answer: boolean) => void = () => {};
    confirmAction.mockImplementationOnce(() => new Promise<boolean>((done) => (confirm = done)));
    fireEvent.click(screen.getByText("Accept selected"));
    const signal = confirmAction.mock.calls[0][0].signal;
    await act(async () => finish());
    expect(signal?.aborted).toBe(false);
    expect(screen.getByText("2 selected")).toBeVisible();
    expect(screen.getAllByRole("checkbox", { checked: true })).toHaveLength(2);
    await act(async () => confirm(false));
    fireEvent.click(screen.getByText("Previous suggestions"));
    expect(screen.getByText("0 selected")).toBeVisible();
    expect(screen.getAllByRole("checkbox")).toHaveLength(99);
    fireEvent.click(screen.getByText("Next suggestions"));
    expect(screen.getAllByRole("checkbox")).toHaveLength(2);
    expect(acceptResolverSuggestions).not.toHaveBeenCalled();
  }, 20000);

  it.each([false, true])(
    "keeps a settled version off a pending page after returning from Exceptions (newer version %s)",
    async (newer) => {
      twoResolverSuggestions();
      const settled = pairOf("later", "old", 6);
      const [first, second] = pairOf("c", "d", 20).map((r, i) => ({
        ...r,
        memory_id: i ? "d" : "c",
        conflict_with: [i ? "c" : "d"],
        content_sha256: (i ? "e" : "d").repeat(64),
      }));
      let page: () => void = () => {};
      vi.mocked(listConflicts)
        .mockResolvedValueOnce({ rows: settled, next_before_version: null })
        .mockResolvedValueOnce({ rows: [first], next_before_version: 21 })
        .mockResolvedValueOnce({ rows: [second], next_before_version: 20 })
        .mockImplementationOnce(
          () =>
            new Promise((done) => {
              page = () => done({ rows: newer ? pairOf("later", "old", 9) : settled, next_before_version: null });
            }),
        );
      let finish: () => void = () => {};
      vi.mocked(resolveConflict).mockImplementationOnce(
        () =>
          new Promise((done) => {
            finish = () =>
              done({
                resolved: true,
                affected_memory_ids: settled.map((r) => r.memory_id),
                total: 2,
                open_conflicts: 1,
              });
          }),
      );
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByRole("button", { name: "Keep A" }, WAIT));
      await user.click(screen.getByRole("button", { name: "Exceptions" }));
      await user.click(screen.getByRole("button", { name: "Open conflicts" }));
      await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
      await user.click(await screen.findByRole("button", { name: "Select this page" }, WAIT));
      await user.click(screen.getByRole("button", { name: "Load more" }));
      await act(async () => finish());
      await act(async () => page());
      expect(!!screen.queryByRole("button", { name: "later and old" })).toBe(newer);
      expect(screen.getByRole("button", { name: "c and d" })).toBeVisible();
      expect(listConflicts).toHaveBeenCalledTimes(4);
    },
  );

  it("offers refresh for a missing flagged memory even when the pair count matches", async () => {
    const pair = pairOf("a", "b", 10);
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: pair.slice(0, 1), next_before_version: null })
      .mockResolvedValue({ rows: pair, next_before_version: null });
    vi.mocked(countReview).mockResolvedValue({ total: 2, open_conflicts: 1 });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await screen.findByText("value of a", {}, WAIT);
    expect(screen.queryByText("1 of 1 loaded")).toBeNull();
    expect(screen.getByText("Flagged memories · 1 of 2 loaded")).toBeVisible();
    expect(screen.getByText(/Use Refresh conflicts to check for the other side/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Refresh conflicts" }));
    expect(await screen.findByRole("button", { name: "a and b" }, WAIT)).toBeVisible();
    expect(vi.mocked(listConflicts).mock.calls.map(([, opts]) => !!opts?.fresh)).toEqual([false, true]);
    expect(screen.getByText("1 of 1 loaded")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();
    expect(screen.getByRole("button", { name: "Keep A" })).toBeEnabled();
    expect(resolveConflict).not.toHaveBeenCalled();
  });

  it("accepts selected current resolver suggestions and reports partial outcomes", async () => {
    const { hashA, hashB, hashC, hashD } = twoResolverSuggestions();
    vi.mocked(acceptResolverSuggestions).mockResolvedValue({
      requested: 2,
      resolved: 1,
      stale: 1,
      failed: 0,
      results: [
        { memory_id: "a", peer_id: "b", status: "resolved" },
        { memory_id: "c", peer_id: "d", status: "stale", reason: "Memory revision changed" },
      ],
    });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(
      <main id="main">
        <ReviewQueue />
      </main>,
    );
    await waitFor(() => expect(listConflicts).toHaveBeenCalled(), WAIT);
    await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
    await screen.findByText("Resolver update suggestions", {}, WAIT);
    const change = screen
      .getByRole("checkbox", { name: "Select update · Resolver confidence 99.0% Keep a and retire b" })
      .closest("li")!;
    expect(within(change).getByText("Keep")).toBeVisible();
    expect(within(change).getByText("Retire")).toBeVisible();
    expect(within(change).getByRole("button", { name: "Open memory a" })).toBeVisible();
    expect(within(change).getByRole("button", { name: "Open memory b" })).toBeVisible();
    // An inspection from the comparison supersedes a slow lookup from the bulk list.
    let finish: () => void = () => {};
    const memory = (key: string) => ({
      ...conflict(key),
      found: true,
      memory_id: key,
      namespace: "ns-a",
      agent: "bot",
    });
    vi.mocked(getMemoryById)
      .mockImplementationOnce(() => new Promise((done) => (finish = () => done(memory("a")))))
      .mockResolvedValueOnce(memory("b"));
    await user.click(within(change).getByRole("button", { name: "Open memory a" }));
    const compare = screen.getByRole("region", { name: "Compare memories" });
    await user.click(within(compare).getByRole("button", { name: "Open memory b" }));
    await act(async () => finish());
    expect(useStore.getState().inspectedMemoryKey).toBe("b");
    useStore.getState().inspect(null);
    expect(screen.queryByRole("button", { name: "Next suggestions" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Previous suggestions" })).toBeNull();
    const table = screen.getByRole("table", { name: "Conflicts" });
    // b names a back, so the two are one conflict; c names b, which does not name it back,
    // and d, which does.
    expect(
      within(table)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["a and b", "c and d"]);
    await user.click(within(table).getByRole("button", { name: "c and d" }));
    await user.click(within(table).getByRole("button", { name: "a and b" }));
    await user.type(screen.getByRole("textbox", { name: "Reason for the decision" }), "draft for a");
    await user.click(screen.getByRole("button", { name: "Select this page" }));
    await user.click(screen.getByRole("button", { name: "Accept selected" }));
    await waitFor(() => expect(acceptResolverSuggestions).toHaveBeenCalledTimes(1), WAIT);
    expect(acceptResolverSuggestions).toHaveBeenCalledWith({ org: ORG, namespace: "ns-a" }, [
      { memory_id: "a", peer_id: "b", memory_sha256: hashA, peer_sha256: hashB },
      { memory_id: "c", peer_id: "d", memory_sha256: hashC, peer_sha256: hashD },
    ]);
    expect(await screen.findByText("Kept a and retired b.")).toBeVisible();
    expect(screen.getByText("Skipped c and d. Memory revision changed")).toBeVisible();
    expect(screen.getByRole("button", { name: "Refresh conflicts" })).toBeEnabled();
    // The stale pair would answer stale again: it is no longer offered.
    expect(screen.queryByText("Resolver update suggestions")).not.toBeInTheDocument();
    expect(await screen.findByText("newer", { exact: true })).toBeInTheDocument();
    expect(within(table).getByRole("button", { name: "c and d" })).toHaveAttribute("aria-current", "true");
    expect(within(table).queryByRole("button", { name: "a and b" })).not.toBeInTheDocument();
    // C is paired with D. Only the two explicit link clicks above needed a lookup.
    expect(screen.getByText("older", { exact: true })).toBeInTheDocument();
    expect(vi.mocked(getMemoryById).mock.calls.map(([, id]) => id)).toEqual(["a", "b"]);
    expect(screen.getByRole("textbox", { name: "Reason for the decision" })).toHaveValue("");
    expect(listConflicts).toHaveBeenCalledTimes(1);
    screen.getByRole("button", { name: "Refresh conflicts" }).focus();
    await user.keyboard("{Enter}");
    expect(screen.getByRole("heading", { level: 1 })).toHaveFocus();
    await waitFor(() => expect(listConflicts).toHaveBeenCalledTimes(2), WAIT);
  }, 20000);

  it("distinguishes same-key memories without including a withheld value", async () => {
    const rows = pairOf("first", "second", 5).map((r) => ({
      ...r,
      memory_key: "style",
      sensitivity: "high",
      value: null,
    }));
    vi.mocked(listConflicts).mockResolvedValue({ rows, next_before_version: null });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    expect(
      await screen.findByRole("button", { name: "style (ID id-first) and style (ID id-second)" }, WAIT),
    ).toBeVisible();
  });

  it("distinguishes identical keys in the confirmation and result after swapping the pair", async () => {
    const rows = pairOf("first", "second", 5).map((r, i) => ({
      ...r,
      memory_key: "style",
      value: i === 0 ? "tabs" : "spaces",
    }));
    vi.mocked(listConflicts).mockResolvedValue({ rows, next_before_version: null });
    vi.mocked(resolveConflict).mockResolvedValue({ resolved: true, affected_memory_ids: ["id-first", "id-second"] });
    toast.mockClear();
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await user.click(await screen.findByRole("button", { name: "Swap A and B" }, WAIT));
    confirmAction.mockResolvedValueOnce(false);
    await user.click(screen.getByRole("button", { name: "Drop A" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Delete style “spaces”?",
        message: expect.stringMatching(/^style “tabs” stays\./),
      }),
    );
    expect(resolveConflict).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Keep A" }));
    expect(toast).toHaveBeenCalledWith("Kept style “spaces”; style “tabs” retired", "ok");
  });

  it.each(["ordered", "tied", "tied across pages"] as const)(
    "handles pair verdicts and review counts when %s",
    async (order) => {
      const hashA = "a".repeat(64);
      const hashB = "b".repeat(64);
      let finishOldCount: (result: ReviewCounts) => void = () => {};
      vi.mocked(countReview)
        .mockImplementationOnce(() => new Promise<ReviewCounts>((resolve) => (finishOldCount = resolve)))
        .mockResolvedValue({ total: 1 });
      vi.mocked(listConflicts).mockResolvedValue({
        rows: [
          {
            ...conflict("style"),
            memory_id: "a",
            claim_order: asserted(1),
            value: "tabs",
            conflict_with: ["b"],
            content_sha256: hashA,
          },
          {
            ...conflict("style"),
            memory_id: "b",
            claim_order: asserted(2),
            value: "spaces",
            conflict_with: ["a"],
            content_sha256: hashB,
          },
          { ...conflict("c"), memory_id: "c", conflict_with: [], content_sha256: "c".repeat(64) },
        ],
        next_before_version: null,
      });
      const auditEvent = (
        memoryId: string,
        peerId: string,
        memorySha: string,
        peerSha: string,
        rowHash: string,
        ts = "2026-09-20T00:00:00Z",
      ) => ({
        ts,
        event_type: "memory.conflict_resolver",
        actor: "process:loom",
        request_id: "",
        row_hash: rowHash,
        subject: JSON.stringify({
          memory_id: memoryId,
          content_sha256: memorySha,
          pairs: [
            {
              peer_id: peerId,
              peer_sha256: peerSha,
              memory_sha256: memorySha,
              action: "flag",
              verdict: "update",
              confidence: 0.99,
              same_entity: true,
              same_attribute: true,
            },
          ],
        }),
      });
      const first = auditEvent("b", "a", hashB, hashA, "d".repeat(64));
      const reverse = auditEvent(
        "a",
        "b",
        hashA,
        hashB,
        "c".repeat(64),
        order === "ordered" ? "2026-09-19T00:00:00Z" : first.ts,
      );
      if (order === "tied across pages") {
        vi.mocked(listAuditLog)
          .mockResolvedValueOnce({ rows: [first], next_cursor: "same-time" })
          .mockResolvedValueOnce({ rows: [reverse], next_cursor: null });
      } else {
        vi.mocked(listAuditLog).mockResolvedValue({ rows: [first, reverse] });
      }
      vi.mocked(acceptResolverSuggestions).mockResolvedValue({
        requested: 1,
        resolved: 1,
        stale: 0,
        failed: 0,
        results: [{ memory_id: "b", peer_id: "a", status: "resolved" }],
      });
      seed("ns-a", "admin");
      const previousGeneration = useStore.getState().reviewDecisions;
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
      if (order !== "ordered") {
        await screen.findByRole("table", { name: "Conflicts" }, WAIT);
        if (order === "tied across pages") {
          await waitFor(() => expect(listAuditLog).toHaveBeenCalledTimes(2), WAIT);
          expect(screen.queryByRole("button", { name: "Load older suggestions" })).toBeNull();
        }
        expect(screen.queryByRole("button", { name: "Accept selected" })).not.toBeInTheDocument();
        expect(acceptResolverSuggestions).not.toHaveBeenCalled();
        expect(useStore.getState().reviewDecisions).toBe(previousGeneration);
        await act(async () => finishOldCount({ total: 3 }));
        return;
      }
      await screen.findByText("Resolver update suggestions", {}, WAIT);
      expect(screen.getAllByRole("checkbox")).toHaveLength(1);
      expect(screen.getByRole("checkbox", { name: /Keep style “spaces” and retire style “tabs”/ })).toBeVisible();
      await user.click(screen.getByRole("button", { name: "Select this page" }));
      await user.click(screen.getByRole("button", { name: "Accept selected" }));
      await waitFor(
        () =>
          expect(acceptResolverSuggestions).toHaveBeenCalledWith({ org: ORG, namespace: "ns-a" }, [
            { memory_id: "b", peer_id: "a", memory_sha256: hashB, peer_sha256: hashA },
          ]),
        WAIT,
      );
      await waitFor(() => expect(screen.getByText("1 of 1 loaded")).toBeInTheDocument(), WAIT);
      expect(screen.getByText("Kept style “spaces” and retired style “tabs”.")).toBeVisible();
      expect(useStore.getState().reviewDecisions).toBe(previousGeneration + 1);
      expect(countReview).toHaveBeenCalledTimes(2);
      expect(countReview).toHaveBeenLastCalledWith({ org: ORG, namespace: "ns-a" }, { fresh: true });

      // This request began before acceptance and may include the retired pair. It must not
      // overwrite the fresh post-decision count.
      await act(async () => finishOldCount({ total: 3 }));
      expect(screen.getByText("1 of 1 loaded")).toBeInTheDocument();
    },
  );

  it.each(["new conflict", "earlier reference", "third memory"] as const)(
    "removes both rows in an accepted pair before a delayed count (%s)",
    async (scenario) => {
      const [a, b] = pairOf("first", "second", 10).map((r, i) => ({
        ...r,
        content_sha256: (i ? "b" : "a").repeat(64),
      }));
      const c = { ...conflict("arrived"), conflict_with: [a.memory_id] };
      if (scenario === "third memory") a.conflict_with.push(c.memory_id);
      if (scenario === "earlier reference") a.conflict_with.push("settled");
      const remaining = scenario === "earlier reference" ? [] : [c];
      vi.mocked(listConflicts)
        .mockResolvedValueOnce({ rows: scenario === "third memory" ? [a, b, c] : [a, b], next_before_version: null })
        .mockResolvedValue({ rows: remaining, next_before_version: null });
      let count: (r: ReviewCounts) => void = () => {};
      vi.mocked(countReview)
        .mockResolvedValueOnce({ total: 2, open_conflicts: 1 })
        .mockImplementationOnce(() => new Promise<ReviewCounts>((resolve) => (count = resolve)));
      vi.mocked(listAuditLog).mockResolvedValue({
        rows: [
          {
            ts: a.created_at,
            event_type: "memory.conflict_resolver",
            actor: "process:loom",
            request_id: "",
            row_hash: "c".repeat(64),
            subject: JSON.stringify({
              memory_id: a.memory_id,
              content_sha256: a.content_sha256,
              pairs: [
                {
                  peer_id: b.memory_id,
                  peer_sha256: b.content_sha256,
                  memory_sha256: a.content_sha256,
                  action: "flag",
                  verdict: "update",
                  confidence: 0.99,
                  same_entity: true,
                  same_attribute: true,
                },
              ],
            }),
          },
        ],
      });
      vi.mocked(acceptResolverSuggestions).mockResolvedValue({
        requested: 1,
        resolved: 1,
        stale: 0,
        failed: 0,
        results: [{ memory_id: a.memory_id, peer_id: b.memory_id, status: "resolved" }],
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
      await user.click(await screen.findByRole("button", { name: "Select this page" }, WAIT));
      await user.click(screen.getByRole("button", { name: "Accept selected" }));
      await screen.findByText("Kept first and retired second.", {}, WAIT);
      await waitFor(() => expect(countReview).toHaveBeenCalledTimes(2), WAIT);
      if (remaining.length) expect(screen.queryByText("No conflicts")).toBeNull();
      await act(async () => count({ total: remaining.length, open_conflicts: remaining.length }));
      if (remaining.length) {
        expect(screen.getByText("value of arrived")).toBeVisible();
        expect(screen.queryByRole("button", { name: "Swap A and B" })).toBeNull();
      } else {
        expect(screen.getByText("No conflicts")).toBeVisible();
      }
      expect(screen.getByText("Kept first and retired second.")).toBeVisible();
      expect(listConflicts).toHaveBeenCalledTimes(scenario === "third memory" ? 1 : 2);
    },
  );

  it.each(["switch", "unmount"])("cancels the bulk confirmation on %s", async (leave) => {
    const hashA = "a".repeat(64);
    const hashB = "b".repeat(64);
    vi.mocked(listConflicts).mockImplementation(async (id) => ({
      rows: [
        {
          ...conflict(`${id.namespace}/a`),
          memory_id: "a",
          claim_order: asserted(2),
          conflict_with: ["b"],
          content_sha256: hashA,
        },
        {
          ...conflict(`${id.namespace}/b`),
          memory_id: "b",
          claim_order: asserted(1),
          conflict_with: ["a"],
          content_sha256: hashB,
        },
      ],
      next_before_version: null,
    }));
    vi.mocked(listAuditLog).mockResolvedValue({
      rows: [
        {
          ts: "2026-09-20T00:00:00Z",
          event_type: "memory.conflict_resolver",
          actor: "process:loom",
          request_id: "",
          row_hash: "c".repeat(64),
          subject: JSON.stringify({
            memory_id: "a",
            content_sha256: hashA,
            pairs: [
              {
                peer_id: "b",
                peer_sha256: hashB,
                memory_sha256: hashA,
                action: "flag",
                verdict: "update",
                confidence: 0.99,
                same_entity: true,
                same_attribute: true,
              },
            ],
          }),
        },
      ],
    });
    let finishConfirm: (yes: boolean) => void = () => {};
    confirmAction.mockImplementationOnce(() => new Promise<boolean>((resolve) => (finishConfirm = resolve)));
    seed("ns-a", "admin");
    const user = userEvent.setup();
    const view = render(<ReviewQueue />);
    await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
    await screen.findByText("Resolver update suggestions", {}, WAIT);
    await user.click(screen.getByRole("button", { name: "Select this page" }));
    await user.click(screen.getByRole("button", { name: "Accept selected" }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalled(), WAIT);

    const signal = confirmAction.mock.calls.at(-1)?.[0].signal;
    if (leave === "unmount") view.unmount();
    else {
      seed("ns-b", "admin");
      await waitFor(
        () => expect(listConflicts).toHaveBeenCalledWith({ org: ORG, namespace: "ns-b" }, expect.anything()),
        WAIT,
      );
    }
    await act(async () => finishConfirm(true));
    expect(acceptResolverSuggestions).not.toHaveBeenCalled();
    expect(signal?.aborted).toBe(true);
  });

  it.each(["namespaces", "to Exceptions"])(
    "drops a bulk result that lands after switching %s and refreshes counts",
    async (where) => {
      const hashA = "a".repeat(64);
      const hashB = "b".repeat(64);
      vi.mocked(listConflicts).mockImplementation(async (id) => ({
        rows: [
          {
            ...conflict(`${id.namespace}/a`),
            memory_id: "a",
            claim_order: asserted(2),
            conflict_with: ["b"],
            content_sha256: hashA,
          },
          {
            ...conflict(`${id.namespace}/b`),
            memory_id: "b",
            claim_order: asserted(1),
            conflict_with: ["a"],
            content_sha256: hashB,
          },
        ],
        next_before_version: null,
      }));
      vi.mocked(listAuditLog).mockResolvedValue({
        rows: [
          {
            ts: "2026-09-20T00:00:00Z",
            event_type: "memory.conflict_resolver",
            actor: "process:loom",
            request_id: "",
            row_hash: "c".repeat(64),
            subject: JSON.stringify({
              memory_id: "a",
              content_sha256: hashA,
              pairs: [
                {
                  peer_id: "b",
                  peer_sha256: hashB,
                  memory_sha256: hashA,
                  action: "flag",
                  verdict: "update",
                  confidence: 0.99,
                  same_entity: true,
                  same_attribute: true,
                },
              ],
            }),
          },
        ],
      });
      type BulkResponse = Awaited<ReturnType<typeof acceptResolverSuggestions>>;
      let finishRequest: (result: BulkResponse) => void = () => {};
      vi.mocked(acceptResolverSuggestions).mockImplementationOnce(
        () => new Promise<BulkResponse>((resolve) => (finishRequest = resolve)),
      );
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
      await screen.findByText("Resolver update suggestions", {}, WAIT);
      await user.click(screen.getByRole("button", { name: "Select this page" }));
      await user.click(screen.getByRole("button", { name: "Accept selected" }));
      await waitFor(
        () =>
          expect(acceptResolverSuggestions).toHaveBeenCalledWith({ org: ORG, namespace: "ns-a" }, expect.any(Array)),
        WAIT,
      );

      if (where === "namespaces") {
        seed("ns-b", "admin");
        await waitFor(
          () => expect(listConflicts).toHaveBeenCalledWith({ org: ORG, namespace: "ns-b" }, expect.anything()),
          WAIT,
        );
        await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
        await user.click(await screen.findByRole("button", { name: "Select this page" }, WAIT));
        expect(screen.getByRole("button", { name: "Accept selected" })).toBeEnabled();
      } else {
        await user.click(screen.getByRole("button", { name: "Exceptions" }));
        await screen.findByText("No allowed exceptions", {}, WAIT);
      }
      const generation = useStore.getState().reviewDecisions;
      toast.mockClear();
      await act(async () =>
        finishRequest({
          requested: 1,
          resolved: 1,
          stale: 0,
          failed: 0,
          results: [{ memory_id: "a", peer_id: "b", status: "resolved" }],
        }),
      );
      expect(screen.queryByText(/Kept .* and retired /)).toBeNull();
      expect(toast).not.toHaveBeenCalled();
      expect(useStore.getState().reviewDecisions).toBe(generation + 1);
      if (where === "namespaces") {
        expect(await screen.findByRole("button", { name: "ns-b/a and ns-b/b" }, WAIT)).toBeVisible();
        expect(screen.getByRole("button", { name: "Accept selected" })).toBeEnabled();
      } else expect(screen.getByRole("button", { name: "Exceptions", pressed: true })).toBeVisible();
    },
  );
  it.each(["both rows", "one row"])("keeps a draft when newer arrivals push %s past the page", async (shift) => {
    const first = pairOf("first", "second", 2000);
    const preceding = Array.from({ length: 24 }, (_, i) => pairOf("left" + i, "right" + i, 1500 - i * 2)).flat();
    const last = pairOf("target", "peer", 4);
    const arrived = shift === "both rows" ? pairOf("new", "new peer", 1700) : [conflict("new")];
    const cursor = "1780000000000000050";
    const current = [...arrived, ...preceding, ...last];
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: first, next_before_version: null })
      .mockResolvedValueOnce({ rows: [...preceding, ...last], next_before_version: 4 })
      .mockResolvedValueOnce({
        rows: current.slice(0, 50),
        next_before_version: Number(cursor),
        next_version_cursor: cursor,
      })
      .mockResolvedValue({ rows: current.slice(50), next_before_version: 4 });
    let finish: () => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(
      () =>
        new Promise((r) => {
          finish = () => r({ resolved: true, affected_memory_ids: ["id-first", "id-second"], total: 25 });
        }),
    );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Allow both" }, WAIT));
    await user.click(screen.getByRole("button", { name: "Exceptions" }));
    await user.click(screen.getByRole("button", { name: "Open conflicts" }));
    await user.click(await screen.findByText("target and peer", {}, WAIT));
    const field = () => screen.getByRole("textbox", { name: "Reason for the decision" });
    await user.type(field(), "for the same policy");
    await act(async () => finish());
    expect(listConflicts).toHaveBeenCalledTimes(4);
    expect(listConflicts).toHaveBeenLastCalledWith(
      expect.anything(),
      expect.objectContaining({ before_version: cursor }),
    );
    expect(screen.getByText("value of target")).toBeVisible();
    expect(field()).toHaveValue("for the same policy");
    expect(field()).toHaveFocus();
  });

  it("preserves a draft past the first 500 rows when an earlier panel finishes", async () => {
    const first = pairOf("first", "second", 2000);
    const rest = Array.from({ length: 250 }, (_, i) => pairOf("left" + i, "right" + i, 1500 - i * 2)).flat();
    const last = pairOf("target", "peer", 4);
    const cursor = "1780000000000000050";
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: first, next_before_version: null })
      .mockResolvedValueOnce({ rows: [...first, ...rest.slice(0, 48)], next_before_version: 10 })
      .mockResolvedValueOnce({ rows: [...rest.slice(48), ...last], next_before_version: null })
      .mockResolvedValueOnce({
        rows: rest,
        next_before_version: Number(cursor),
        next_version_cursor: cursor,
      })
      .mockResolvedValue({ rows: last, next_before_version: null });
    vi.mocked(listAuditLog).mockResolvedValue({ rows: [], next_cursor: null });
    let finish: () => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(
      () =>
        new Promise((r) => {
          finish = () => r({ resolved: true, affected_memory_ids: ["id-first", "id-second"], total: 251 });
        }),
    );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Allow both" }, WAIT));
    await user.click(screen.getByRole("button", { name: "Exceptions" }));
    await user.click(screen.getByRole("button", { name: "Open conflicts" }));
    await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
    await user.click(await screen.findByText("target and peer", {}, WAIT));
    const field = () => screen.getByRole("textbox", { name: "Reason for the decision" });
    await user.type(field(), "same pair");
    await act(async () => finish());
    expect(listConflicts).toHaveBeenLastCalledWith(
      expect.anything(),
      expect.objectContaining({ before_version: cursor }),
    );
    await screen.findByText("value of target", {}, WAIT);
    expect(field()).toHaveValue("same pair");
  });

  it.each(["exact then rounded", "rounded then exact", "new exact revision", "changed links"])(
    "checks settled rows across builds (%s)",
    async (mode) => {
      const exact = (offset: bigint) =>
        pairOf("a", "b", 1).map((row, i) => {
          const version_text = String(1800000000000000010n - BigInt(i) + offset);
          return { ...row, version_text, version: Number(version_text) };
        });
      const rounded = exact(0n).map(({ version_text: _, ...row }) => row);
      const initial = mode === "rounded then exact" ? rounded : exact(0n);
      const changed = mode === "new exact revision" || mode === "changed links";
      const repeated =
        mode === "exact then rounded"
          ? rounded
          : mode === "changed links"
            ? pairOf("a", "c", rounded[0].version)
            : exact(changed ? 1n : 0n);
      const other = pairOf("d", "e", 8);
      vi.mocked(listConflicts)
        .mockResolvedValueOnce({ rows: [...initial, ...other], next_before_version: null })
        .mockResolvedValue({ rows: [...repeated, ...other], next_before_version: null });
      vi.mocked(resolveConflict).mockResolvedValueOnce({
        resolved: true,
        affected_memory_ids: ["id-a", "id-b"],
        affected_versions:
          mode === "rounded then exact"
            ? undefined
            : Object.fromEntries(exact(0n).map((r) => [r.memory_id, r.version_text])),
        total: 2,
        open_conflicts: 1,
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByRole("button", { name: "Allow both" }, WAIT));
      await user.click(screen.getByRole("button", { name: "Exceptions" }));
      await user.click(screen.getByRole("button", { name: "Open conflicts" }));
      const queue = within(await screen.findByRole("table", { name: "Conflicts" }, WAIT));
      expect(queue.getByRole("button", { name: "d and e" })).toBeVisible();
      expect(queue.getAllByRole("row")).toHaveLength(changed ? 3 : 2);
      if (changed)
        expect(queue.getByRole("button", { name: mode === "changed links" ? "a and c" : "a and b" })).toBeVisible();
    },
  );

  it.each([false, true])("recalls both decisions on return from Exceptions (removal %s)", async (remove) => {
    const pairs = [pairOf("a", "b", 8), pairOf("c", "d", 6), pairOf("e", "f", 4)];
    const rows = pairs.flat().map((r) => ({ ...r, version_text: String(r.version) }));
    vi.mocked(listConflicts).mockResolvedValue({ rows, next_before_version: null });
    vi.mocked(listAllowlist).mockResolvedValueOnce({ rows: [exception("a", "b")] });
    for (const [i, pair] of pairs.slice(0, 2).entries()) {
      vi.mocked(resolveConflict).mockResolvedValueOnce({
        resolved: true,
        affected_memory_ids: pair.map((r) => r.memory_id),
        affected_versions: Object.fromEntries(pair.map((r) => [r.memory_id, String(r.version)])),
        total: 4 - 2 * i,
        open_conflicts: 2 - i,
      });
    }
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await user.click(await screen.findByRole("button", { name: "Allow both" }, WAIT));
    await user.click(await screen.findByRole("button", { name: "Allow both" }, WAIT));
    await screen.findByText("value of e", {}, WAIT);
    await user.click(screen.getByRole("button", { name: "Exceptions" }));
    if (remove) {
      await user.click(await screen.findByRole("button", { name: /Remove exception/ }, WAIT));
      await screen.findByText("No allowed exceptions", {}, WAIT);
    }
    await user.click(screen.getByRole("button", { name: "Open conflicts" }));
    const queue = within(await screen.findByRole("table", { name: "Conflicts" }, WAIT));
    expect(queue.getByRole("button", { name: "e and f" })).toBeVisible();
    expect(queue.getAllByRole("row")).toHaveLength(2);
    expect(vi.mocked(listConflicts).mock.calls.map(([, opts]) => !!opts?.fresh)).toEqual([false, true]);
    expect(resolveConflict).toHaveBeenCalledTimes(2);
  });

  it("rereads a reopened conflict panel when a submitted decision finishes", async () => {
    const pair = pairOf("first", "second", 8);
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: pair, next_before_version: null })
      .mockResolvedValueOnce({ rows: pair, next_before_version: null })
      .mockResolvedValue({ rows: [], next_before_version: null });
    let finish: () => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(
      () =>
        new Promise((r) => {
          finish = () => r({ resolved: true, affected_memory_ids: ["id-first", "id-second"], total: 0 });
        }),
    );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Allow both" }, WAIT));
    await user.click(screen.getByRole("button", { name: "Exceptions" }));
    await screen.findByText("No allowed exceptions", {}, WAIT);
    await user.click(screen.getByRole("button", { name: "Open conflicts" }));
    await screen.findByRole("button", { name: "Allow both" }, WAIT);
    toast.mockClear();
    await act(async () => finish());
    expect(await screen.findByText("No conflicts", {}, WAIT)).toBeVisible();
    expect(toast).not.toHaveBeenCalled();
    expect(resolveConflict).toHaveBeenCalledTimes(1);
  });

  it("updates the visible exceptions and tab count when an Allow both request finishes after navigation", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: pairOf("first", "second", 8), next_before_version: null });
    vi.mocked(readReviewWork)
      .mockResolvedValueOnce(counted({ conflict: 1 }))
      .mockResolvedValue(counted({}));
    vi.mocked(listAllowlist)
      .mockResolvedValueOnce({ rows: [] })
      .mockResolvedValue({ rows: [exception("first", "second")] });
    let finish: () => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(
      () =>
        new Promise((r) => {
          finish = () => r({ resolved: true, affected_memory_ids: ["id-first", "id-second"], total: 0 });
        }),
    );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Allow both" }, WAIT));
    await user.click(screen.getByRole("button", { name: "Exceptions" }));
    await screen.findByText("No allowed exceptions", {}, WAIT);
    toast.mockClear();
    await act(async () => finish());
    expect(screen.getByRole("tab", { name: /Conflicts/ }).textContent).toBe("Conflicts");
    expect(await screen.findByRole("table", { name: "Allowed exceptions" }, WAIT)).toHaveTextContent("first");
    expect(toast).not.toHaveBeenCalled();
  });
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, myNamespaces: null });
  });

  // Fails when an empty queue keeps its tab, a queue where items wait does not say how
  // many, the page opens on a tab where nothing waits, or its own pick writes the address.
  it.each([
    [2, 1, "Reports3", "Reports (2)"],
    [0, 2, "Reports2", "Corrections (2)"],
    [null, 2, "Reports2+", "Corrections (2)"],
    [0, null, "Reports", "Corrections"],
    [2, null, "Reports2+", "Reports (2)"],
    [null, 0, "Reports", "Reports"],
    [null, null, "Reports", "Reports"],
  ] as const)(
    "groups %s reports and %s corrections and opens the waiting view",
    async (report, correction, label, open) => {
      const work = counted({ report: report ?? 0, correction: correction ?? 0 });
      for (const [kind, count] of Object.entries({ report, correction })) {
        if (count === null) {
          delete work.counts[kind];
          work.unknown.push(kind);
        }
      }
      vi.mocked(readReviewWork).mockResolvedValue(work);
      seed("ns-a", "admin");
      render(<ReviewQueue />);
      await waitFor(() => selected(/Reports/), WAIT);
      expect(tabNames()).toEqual([label]);
      const missing = [report === null && "Reports", correction === null && "Corrections"].filter(Boolean);
      if (missing.length)
        expect(screen.getByText(/Counts unavailable for/)).toHaveTextContent(
          `Counts unavailable for ${missing.join(", ")}.`,
        );
      else expect(screen.queryByText(/Counts unavailable for/)).toBeNull();
      expect(screen.getByRole("button", { name: open, pressed: true })).toBeVisible();
      if (!open.startsWith("Corrections")) {
        await userEvent.click(screen.getByRole("button", { name: /^Corrections/ }));
      }
      expect(await screen.findByRole("button", { name: "Open Reports" }, WAIT)).toBeVisible();
      await userEvent.click(screen.getByRole("button", { name: /^Reports( |$)/ }));
      expect(await screen.findByText("No open reports", {}, WAIT)).toBeVisible();
      expect(address()).toBe(`${QUEUE}?tab=reports`);
    },
  );

  it("keeps a direct Reports link when only the correction count fails", async () => {
    const work = counted({});
    delete work.counts.correction;
    work.unknown = ["correction"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    window.history.replaceState(null, "", `${QUEUE}?tab=reports`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    expect(await screen.findByText("No open reports", {}, WAIT)).toBeVisible();
    expect(await screen.findByText(/The correction count is unavailable/)).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Corrections" }));
    expect(await screen.findByText("No corrections", {}, WAIT)).toBeVisible();
    expect(screen.queryByText(/The correction count is unavailable/)).toBeNull();
  });

  it("opens on the first queue where something waits, counts each, and hides the empty ones", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listProposals).mockResolvedValue({ proposals: [], total: 0 });
    const work = counted({ proposal: 2, document_draft: 1234, discussion_decision: 3, stale_section: 1 });
    work.counts.document_draft.capped = true;
    vi.mocked(readReviewWork).mockResolvedValue(work);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => selected(/Proposals/), WAIT);
    expect(tabNames()).toEqual(["Proposals2", "Document drafts1,234+", "Meetings and chat3", "Other1"]);
    expect(address()).toBe(QUEUE);
    expect(screen.getByRole("button", { name: "To decide" })).toHaveAttribute("aria-pressed", "true");
    // Back to an address that names no tab leaves the open tab as it is.
    act(() => void window.dispatchEvent(new PopStateEvent("popstate")));
    selected(/Proposals/);
    expect(address()).toBe(QUEUE);
  });

  it("explains which queues the member can count without asking for a restricted list", async () => {
    const work = counted({});
    work.hidden = ["report", "duplicate", "correction"];
    vi.mocked(listReports).mockClear();
    vi.mocked(readReviewWork).mockResolvedValue(work);
    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    expect(
      await screen.findByText("No decisions are waiting in the queues you can see in ns-a.", {}, WAIT),
    ).toBeVisible();
    await userEvent.click(screen.getByText("Find a queue by task"));
    const tasks = within(await screen.findByRole("navigation", { name: "Review tasks" }));
    expect(tasks.getByText("Reports").parentElement).toHaveTextContent(
      "You can see your own reports. Writers file reports. Admins investigate.",
    );
    expect(tasks.getByText("Proposals").parentElement).toHaveTextContent(
      "You can read proposals. Admins decide for the team.",
    );
    expect(tasks.getByText("Owners & review dates").parentElement).toHaveTextContent("Admins set the schedule");
    expect(tasks.getByText("Schema checks").parentElement).toHaveTextContent("Writers can run checks");
    expect(tasks.getByText("Duplicates").parentElement).toHaveTextContent("Needs admin access");
    expect(tasks.getByText("Curator").parentElement).toHaveTextContent("Needs admin access");
    expect(tasks.getByText("Corrections").parentElement).toHaveTextContent("Needs writer access");
    expect(tasks.getByText("Skills").parentElement).toHaveTextContent("Needs writer access");
    expect(listReports).not.toHaveBeenCalled();
    const duplicates = tasks.getByRole("button", { name: "Compare copies of the same information" });
    expect(duplicates).toHaveAccessibleDescription("Duplicates Needs admin access");
    await userEvent.click(tasks.getByText("Duplicates"));
    await waitFor(() => selected(/Duplicates/), WAIT);
    expect(screen.queryByRole("navigation", { name: "Review tasks" })).toBeNull();
    expect(screen.getByText("Needs admin on ns-a. An admin of it can grant that.")).toBeVisible();
  });

  it("does not promise filing access when the server decides the writer role", async () => {
    const work = counted({});
    work.hidden = ["report", "duplicate"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    seed("ns-a", "viewer");
    act(() => useStore.setState({ whoami: { ...person, roles: ["WRITER"], namespaces: ["*"] } }));
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByText("Find a queue by task", {}, WAIT));
    const tasks = within(await screen.findByRole("navigation", { name: "Review tasks" }));
    expect(tasks.getByText("Reports").parentElement).toHaveTextContent(
      "The server decides this token's access to ns-a",
    );
    expect(tasks.getByText("Reports").parentElement).not.toHaveTextContent("You can file");
  });

  it("explains what a writer can decide while keeping the shared lists open", async () => {
    const work = counted({});
    work.hidden = ["report", "duplicate"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await screen.findByText("No decisions are waiting in the queues you can see in ns-a.", {}, WAIT);
    await userEvent.click(screen.getByText("Find a queue by task"));
    const tasks = within(await screen.findByRole("navigation", { name: "Review tasks" }));
    expect(tasks.getByText("Proposals").parentElement).toHaveTextContent("In your personal namespace");
    expect(tasks.getByText("Reports").parentElement).toHaveTextContent(
      "You can file and view your own reports. Admins investigate.",
    );
    expect(tasks.getByText("Owners & review dates").parentElement).toHaveTextContent("Admins set the schedule");
  });

  it.each(["skills", "document_drafts"])("keeps a linked %s list without telling a viewer to check it", async (tab) => {
    window.history.replaceState(null, "", `${QUEUE}?tab=${tab}`);
    const work = counted({});
    for (const k of ["skill_draft", "document_draft", "conflict"]) delete work.counts[k];
    work.unknown = ["skill_draft", "document_draft", "conflict"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    expect(await screen.findByText("Needs writer on ns-a. An admin of it can grant that.", {}, WAIT)).toBeVisible();
    await waitFor(
      () => expect(tabNames()).toEqual(["Conflicts", tab === "skills" ? "Skills" : "Document drafts"]),
      WAIT,
    );
    expect(screen.getByText(/Counts unavailable for/)).toHaveTextContent("Counts unavailable for Conflicts.");
  });

  it("keeps a viewer out of uncounted skill and document drafts on first load", async () => {
    const work = counted({});
    for (const k of ["skill_draft", "document_draft"]) delete work.counts[k];
    work.unknown = ["skill_draft", "document_draft"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    expect(
      await screen.findByText("No decisions are waiting in the queues you can see in ns-a.", {}, WAIT),
    ).toBeVisible();
    expect(screen.queryByText(/Counts unavailable for/)).toBeNull();
    expect(screen.queryByRole("tab")).toBeNull();
  });

  it("distinguishes a missing count from a queue outside the role and clears the notice on recovery", async () => {
    const work = counted({ conflict: 2 });
    work.hidden = ["duplicate"];
    delete work.counts.proposal;
    work.unknown = ["proposal"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    expect(
      await screen.findByText("Counts unavailable for Proposals. Open the list to check for work.", {}, WAIT),
    ).toBeVisible();
    expect(screen.getByRole("tab", { name: /Conflicts/ })).toHaveTextContent("2");
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 2 }));
    invalidateShared("review_work:");
    await act(async () => {
      await readReviewCounts({ org: ORG, namespace: "ns-a" });
    });
    await waitFor(() => expect(screen.queryByText(/Counts unavailable for/)).toBeNull(), WAIT);
  });

  it.each(["failed", "unknown", "waiting"])(
    "reopens a decision list after an empty queue refreshes as %s",
    async (outcome) => {
      vi.mocked(readReviewWork).mockResolvedValue(counted({}));
      vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
      seed("ns-a", "admin");
      render(
        <main id="main">
          <ReviewQueue />
        </main>,
      );
      expect(await screen.findByText("Nothing waits for a decision in ns-a.", {}, WAIT)).toBeVisible();

      const keepsFocus = outcome === "unknown";
      const target = keepsFocus
        ? screen.getByRole("button", { name: "Browse" })
        : within(screen.getByRole("navigation", { name: "Browse the review queue" })).getByRole("button", {
            name: "Owners & review dates",
          });
      target.focus();
      expect(target).toHaveFocus();

      const updated = counted({ conflict: 1 });
      if (outcome === "unknown") {
        delete updated.counts.conflict;
        updated.unknown = ["conflict"];
      }
      if (outcome === "failed") vi.mocked(readReviewWork).mockRejectedValue(new Error("not counted"));
      else vi.mocked(readReviewWork).mockResolvedValue(updated);
      invalidateShared("review_work:");
      await act(async () => {
        await readReviewCounts({ org: ORG, namespace: "ns-a" }).catch(() => {});
      });
      await waitFor(() => selected(/Conflicts/), WAIT);
      expect(screen.queryByText("Nothing waits for a decision in ns-a.")).toBeNull();
      expect(await screen.findByText("value of city", {}, WAIT)).toBeVisible();
      expect(keepsFocus ? target : screen.getByRole("heading", { level: 1 })).toHaveFocus();
      expect(address()).toBe(QUEUE);
    },
  );

  it("stays on the shortcuts if a refresh loses just an unreadable correction count", async () => {
    const work = counted({});
    work.hidden = ["report", "duplicate", "correction"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    vi.mocked(listReports).mockClear();
    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    const shortcuts = await screen.findByRole("navigation", { name: "Browse the review queue" }, WAIT);
    const updated = counted({});
    updated.hidden = ["report", "duplicate"];
    delete updated.counts.correction;
    updated.unknown = ["correction"];
    vi.mocked(readReviewWork).mockResolvedValue(updated);
    invalidateShared("review_work:");
    await act(async () => {
      await readReviewCounts({ org: ORG, namespace: "ns-a" });
    });
    expect(shortcuts).toBeVisible();
    expect(screen.queryByText(/Counts unavailable for/)).toBeNull();
    expect(listReports).not.toHaveBeenCalled();
  });

  it("names a missing correction count when the team report total is hidden", async () => {
    const work = counted({});
    work.hidden = ["report"];
    delete work.counts.correction;
    work.unknown = ["correction"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    expect(
      await screen.findByText("Counts unavailable for Corrections. Open the list to check for work.", {}, WAIT),
    ).toBeVisible();
    expect(await screen.findByRole("button", { name: "Corrections", pressed: true }, WAIT)).toBeVisible();
  });

  it("keeps the lists open when the namespace counts fail", async () => {
    vi.mocked(readReviewWork).mockRejectedValue(new Error("not counted"));
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    expect(
      await screen.findByText("Queue counts are unavailable. Open a list to check for work.", {}, WAIT),
    ).toBeVisible();
    expect(await screen.findByText("value of city", {}, WAIT)).toBeVisible();
  });

  // Fails when a page where nothing waits shows an empty tab, says nothing, or loses Browse.
  // Fails if a queue that holds more than what waits (Duplicates' repairs, the Definitions
  // list, the Reports and Corrections history, the decisions marked wrong, every
  // extractor's audit) is lost while nothing waits in it.
  it("says when nothing waits, and Browse still lists what a person reads", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    expect(await screen.findByText("Nothing waits for a decision in ns-a.", {}, WAIT)).toBeVisible();
    expect(screen.queryByRole("tab")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Browse" }));
    expect(tabNames()).toEqual([
      "Auto-resolved",
      "Owners & review dates",
      "Schema checks",
      "Curator",
      "Conflicts",
      "Duplicates",
      "Definitions",
      "Reports",
      "Link audits",
      // An admin reaches the targets it answers for from its own Review queue.
      "Labelled outputs",
    ]);
    selected(/Auto-resolved/);
    expect(address()).toBe(`${QUEUE}?tab=auto`);
    await userEvent.click(screen.getByRole("tab", { name: "Reports" }));
    selected(/Reports/);
    expect(address()).toBe(`${QUEUE}?tab=reports`);
    expect(screen.getByRole("button", { name: "Browse" })).toHaveAttribute("aria-pressed", "true");
  });

  // Fails when a link to a queue that holds nothing lands elsewhere, or leaves its tab out
  // of the strip's view.
  it("opens the queue a link names though it is empty, scrolled into the strip's view", async () => {
    const scrolled = vi.fn();
    Element.prototype.scrollIntoView = scrolled;
    onTestFinished(() => {
      Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 1 }));
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    window.history.replaceState(null, "", `${QUEUE}?tab=upstream`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1", "Upstream changes"]), WAIT);
    selected(/Upstream changes/);
    await waitFor(() => expect(scrolled.mock.contexts).toContain(screen.getByRole("tab", { name: /Upstream/ })), WAIT);
    // Another pick drops it: nothing waits in it.
    await userEvent.click(screen.getByRole("tab", { name: /Conflicts/ }));
    expect(tabNames()).toEqual(["Conflicts1"]);
  });

  // Fails when a role shown none of a queue's kinds gets its tab, or a role that reads a
  // queue it cannot settle is not told who does.
  it("leaves out what the role is not shown, and says who decides what it cannot", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    const work = counted({ conflict: 2, definition_dispute: 1, duplicate: 4 });
    work.counts.definition_dispute.settleRole = "writer";
    work.hidden = ["duplicate"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts2", "Definitions1"]), WAIT);
    const line = screen.getByText("An admin of ns-a decides these.");
    expect(line).toBeVisible();
    expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-describedby", line.id);
    await userEvent.click(screen.getByRole("tab", { name: /Definitions/ }));
    expect(screen.queryByText(/decides these/)).toBeNull();
    expect(screen.getByRole("tabpanel")).not.toHaveAttribute("aria-describedby");
  });

  // Fails when a waiting extractor audit gets no Link audits tab or count, or a writer the
  // address sends there gets the panel rather than the role it needs.
  it("counts extractor audits on Link audits, which needs admin", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({ extractor_audit_due: 2 }));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Link audits2"]), WAIT);
    selected(/Link audits/);
    expect(await screen.findByText("The extractors to audit", {}, WAIT)).toBeVisible();
    cleanup();
    invalidateShared();
    vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    window.history.replaceState(null, "", `${QUEUE}?tab=link_audits`);
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    expect(await screen.findByText("Needs admin on ns-a. An admin of it can grant that.", {}, WAIT)).toBeVisible();
    expect(screen.queryByText("The extractors to audit")).toBeNull();
  });

  // Fails when a proposed live operation is counted on Learnings, where it is not listed,
  // or not on Definitions, whose Proposed operations section shows it.
  it("counts proposed operations on Definitions beside the disputes, not on Learnings", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({ definition_dispute: 1, live_operation: 2, learning: 3 }));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Definitions3", "Learnings3"]), WAIT);
  });

  // Fails if a writer, who decides the proposals of its own captured sessions, is told an
  // admin decides all of them.
  it("names who decides the rest of a queue the role decides some of", async () => {
    vi.mocked(listProposals).mockResolvedValue({ proposals: [], total: 0 });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ proposal: 2 }));
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Proposals2"]), WAIT);
    expect(screen.getByText("An admin of ns-a decides the rest.")).toBeVisible();
  });

  // Fails if a namespace switch keeps the previous namespace's tab when nothing waits in it
  // here, or opens a queue where nothing waits at all.
  it("opens the first queue of the namespace switched to, or says nothing waits there", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listProposals).mockResolvedValue({ proposals: [], total: 0 });
    const waiting: Record<string, ReviewWork> = {
      "ns-a": counted({ conflict: 1 }),
      "ns-b": counted({ proposal: 2 }),
    };
    vi.mocked(readReviewWork).mockImplementation(async (id) => waiting[id.namespace]);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => selected(/Conflicts/), WAIT);
    seed("ns-b", "admin");
    await waitFor(() => expect(tabNames()).toEqual(["Proposals2"]), WAIT);
    selected(/Proposals/);
    // Back on ns-a, where the last decision was taken since.
    waiting["ns-a"] = counted({});
    invalidateShared();
    seed("ns-a", "admin");
    expect(await screen.findByText("Nothing waits for a decision in ns-a.", {}, WAIT)).toBeVisible();
    expect(screen.queryByRole("tab")).toBeNull();
  });

  it.each(["viewer", "writer", "admin"] as const)(
    "explains the whole namespace requirement to a narrowed %s",
    async (role) => {
      vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
      vi.mocked(listReports).mockClear();
      seed("ns-a", role);
      act(() =>
        useStore.setState({ whoami: { ...person, read_scope: role === "admin" ? "own_session" : "own_user" } }),
      );
      render(<ReviewQueue />);
      await userEvent.click(await screen.findByText("Find a queue by task", {}, WAIT));
      const tasks = within(await screen.findByRole("navigation", { name: "Review tasks" }));
      for (const label of [
        "Reports",
        "Corrections",
        "Owners & review dates",
        "Schema checks",
        "Curator",
        "Definitions",
        "Exceptions",
        "Skills",
      ]) {
        expect(tasks.getByText(label).parentElement).toHaveTextContent(
          "Needs a token that can read the whole namespace.",
        );
      }
      expect(tasks.getByText("Proposals").parentElement).toHaveTextContent(
        "Decisions need a token that can read the whole namespace.",
      );
      expect(tasks.queryByText(/You can file|You can see your own reports/)).toBeNull();
      await userEvent.click(tasks.getByText("Reports"));
      expect(await screen.findByText("Needs a token that can read the whole namespace.", {}, WAIT)).toBeVisible();
      expect(screen.queryByText(/Open Corrections to check the list/)).toBeNull();
      expect(listReports).not.toHaveBeenCalled();
    },
  );

  // Fails if a token narrowed below the namespace, which the worklist refuses, is asked for
  // the counts, or loses a queue for it, whether the proxy or the browser holds the token.
  it.each(["proxy", "browser"])("asks no count for a token narrowed below the namespace (%s)", async (holder) => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    seed("ns-a", "admin");
    if (holder === "proxy") act(() => useStore.setState({ whoami: { ...person, read_scope: "own_user" } }));
    else {
      localStorage.setItem(
        "loom_token_v1",
        `h.${btoa(JSON.stringify({ read_scope: "own_user", read_user_id: "u1" }))}.s`,
      );
      onTestFinished(() => localStorage.removeItem("loom_token_v1"));
    }
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toHaveLength(14), WAIT);
    expect(tabNames().join()).not.toMatch(/\d/);
    expect(
      screen.getByText("This token can read only part of the namespace. Queue counts are unavailable."),
    ).toBeVisible();
    expect(readReviewWork).not.toHaveBeenCalled();
    expect(countSuggestions).not.toHaveBeenCalled();
    expect(tabNames()).toContain("Suggestions");
    expect(tabNames()).toContain("Entity suggestions");
  });

  it.each([
    ["code", "stewardship", 2, true],
    ["code", "proposals", 0, false],
    ["qa", "proposals", 0, true],
    ["qa", "conflicts", 0, false],
  ] as const)(
    "a %s namespace replaces a memory link to %s on open and on Back (%i labelled, hint %s)",
    async (kind, tab, labelled, declassifies) => {
      const namespace = kind === "code" ? "code-forms" : "qa-forms";
      window.history.replaceState(null, "", `${QUEUE}?namespace=${namespace}&tab=${tab}`);
      act(() =>
        useStore.setState({
          identity: { org: ORG, namespace, agent: "loom-ui" },
          whoami: { ...person, declassifies },
          myNamespaces: [{ ...member(namespace, "viewer"), kind }],
          adminBadges: { overCap: false, newAgents: 0, labelled },
        }),
      );
      onTestFinished(() => useStore.setState({ adminBadges: null }));
      vi.mocked(labelledList).mockClear();
      render(<ReviewQueue />);
      await waitFor(() => selected(/Labelled outputs/), WAIT);
      await waitFor(() => expect(labelledList).toHaveBeenCalled(), WAIT);
      expect(tabNames()).toHaveLength(1);
      expect(new URLSearchParams(window.location.search).get("tab")).toBe("labelled");
      window.history.replaceState(null, "", `${QUEUE}?namespace=${namespace}&tab=duplicates`);
      act(() => void window.dispatchEvent(new PopStateEvent("popstate")));
      await waitFor(() => selected(/Labelled outputs/), WAIT);
      expect(tabNames()).toHaveLength(1);
      expect(new URLSearchParams(window.location.search).get("tab")).toBe("labelled");
      expect(readReviewWork).not.toHaveBeenCalled();
      expect(listDocumentDuplicates).not.toHaveBeenCalled();
    },
  );

  it.each(["labelled", "upstream", "entity_suggestions", "meetings_chat", "learnings", "other"])(
    "a narrowed link to %s explains the scope before mounting the reader",
    async (tab) => {
      window.history.replaceState(null, "", `${QUEUE}?tab=${tab}`);
      seed("ns-a", "admin");
      act(() => useStore.setState({ whoami: { ...person, read_scope: "own_user" } }));
      render(<ReviewQueue />);
      expect(await screen.findByText("Needs a token that can read the whole namespace.", {}, WAIT)).toBeVisible();
      expect(readReviewWork).not.toHaveBeenCalled();
      expect(listReviewQueue).not.toHaveBeenCalled();
    },
  );

  it("a narrowed duplicate view still lists the documents", async () => {
    window.history.replaceState(null, "", `${QUEUE}?tab=duplicates`);
    seed("ns-a", "admin");
    act(() => useStore.setState({ whoami: { ...person, read_scope: "own_session" } }));
    render(<ReviewQueue />);
    await waitFor(() => expect(listDocumentDuplicates).toHaveBeenCalled(), WAIT);
    expect(listMemoryDuplicates).not.toHaveBeenCalled();
    expect(screen.getByText(/Checking duplicate memories needs/)).toBeVisible();
  });

  it("a narrowed retirement list skips audit and never offers an enabled Undo", async () => {
    window.history.replaceState(null, "", `${QUEUE}?tab=auto`);
    seed("ns-a", "admin");
    act(() => useStore.setState({ whoami: { ...person, read_scope: "own_user", read_user_pinned: true } }));
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("user_city")]));
    render(<ReviewQueue />);
    const action = await screen.findByRole("button", { name: "Undo retirement of user_city" }, WAIT);
    expect(action).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(action);
    expect(restoreMemory).not.toHaveBeenCalled();
    expect(listUnsuperseded).not.toHaveBeenCalled();
    expect(screen.queryByText("Checking…")).toBeNull();
  });

  // Fails if a collection, which holds no memory, offers a memory queue or reads the
  // worklist's counts, or if a caller with labelled outputs to review does not land on them.
  it.each(["conflicts", "auto", "proposals", "suggestions"])(
    "keeps %s discoverable when the account needs a user or session ID",
    async (tab) => {
      window.history.replaceState(null, "", `${QUEUE}?tab=${tab}`);
      for (const [read_scope, read_user_pinned] of [
        ["own_session", true],
        ["own_session", false],
        ["own_user", false],
      ] as const) {
        seed("ns-a", "admin");
        act(() => useStore.setState({ whoami: { ...person, read_scope, read_user_pinned } }));
        const mounted = render(<ReviewQueue />);
        const note = await screen.findByText(/token for one specific user/i, {}, WAIT);
        const selected = screen.getByRole("tab", { selected: true });
        const panel = screen.getByRole("tabpanel");
        expect(selected).toHaveAttribute("aria-controls", panel.id);
        expect(panel).toBeVisible();
        expect(panel).toContainElement(note);
        expect(listConflicts).not.toHaveBeenCalled();
        expect(listAutoResolved).not.toHaveBeenCalled();
        expect(listProposals).not.toHaveBeenCalled();
        expect(listSuggestions).not.toHaveBeenCalled();
        expect(listChangeRequests).not.toHaveBeenCalled();
        mounted.unmount();
      }
    },
  );

  it.each([true, false])(
    "counts dependents for a populated conflict only with namespace access (pinned %s)",
    async (pinned) => {
      window.history.replaceState(null, "", `${QUEUE}?tab=conflicts`);
      seed("ns-a", "admin");
      if (pinned)
        act(() => useStore.setState({ whoami: { ...person, read_scope: "own_user", read_user_pinned: true } }));
      const count = vi.spyOn(upstream, "countRestingOn").mockResolvedValue(null);
      onTestFinished(() => {
        count.mockRestore();
      });
      vi.mocked(listConflicts).mockResolvedValue({ rows: pairOf("a", "b", 10), next_before_version: null });
      render(<ReviewQueue />);
      expect(await screen.findByRole("region", { name: "Compare memories" }, WAIT)).toBeVisible();
      if (pinned) {
        expect(count).not.toHaveBeenCalled();
        expect(listAuditLog).not.toHaveBeenCalled();
      } else await waitFor(() => expect(count).toHaveBeenCalled(), WAIT);
    },
  );

  it("checks a code namespace's explicit labelled link even with a missing access hint", async () => {
    window.history.replaceState(null, "", `${QUEUE}?namespace=code-forms&tab=labelled`);
    act(() =>
      useStore.setState({
        identity: { org: ORG, namespace: "code-forms", agent: "loom-ui" },
        whoami: { ...person, declassifies: false },
        myNamespaces: [{ ...member("code-forms", "viewer"), kind: "code" }],
      }),
    );
    vi.mocked(labelledList).mockClear();
    render(<ReviewQueue />);
    await waitFor(() => selected(/Labelled outputs/), WAIT);
    await waitFor(() => expect(labelledList).toHaveBeenCalled(), WAIT);
    expect(listConflicts).not.toHaveBeenCalled();
  });

  it("opens a tracker namespace on Labelled outputs for a caller who declassifies, with no memory tab", async () => {
    act(() =>
      useStore.setState({
        identity: { org: ORG, namespace: "qa-forms", agent: "loom-ui" },
        whoami: { ...person, declassifies: true },
        myNamespaces: [{ ...member("qa-forms", "viewer"), kind: "qa" }],
        adminBadges: { overCap: false, newAgents: 0, labelled: 2 },
      }),
    );
    onTestFinished(() => useStore.setState({ adminBadges: null }));
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Labelled outputs2"]), WAIT);
    selected(/Labelled outputs/);
    expect(screen.queryByText("Find a queue by task")).toBeNull();
    expect(screen.queryByRole("button", { name: "Browse" })).toBeNull();
    expect(screen.queryByText(/Counts unavailable for/)).toBeNull();
    expect(readReviewWork).not.toHaveBeenCalled();
    expect(countSuggestions).not.toHaveBeenCalled();
  });

  // Fails if a memory namespace where only labelled outputs wait does not open on them.
  it("opens on Labelled outputs when they are the only count above zero", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    seed("ns-a", "writer");
    act(() =>
      useStore.setState({
        whoami: { ...person, declassifies: true },
        adminBadges: { overCap: false, newAgents: 0, labelled: 3 },
      }),
    );
    onTestFinished(() => useStore.setState({ adminBadges: null }));
    render(<ReviewQueue />);
    await waitFor(() => selected(/Labelled outputs/), WAIT);
    expect(tabNames()).toEqual(["Labelled outputs3"]);
    expect(screen.queryByText(/Counts unavailable for/)).toBeNull();
  });

  // Fails if the tab is offered to a caller who neither reviews labelled outputs nor
  // administers the namespace.
  it("offers no Labelled outputs to a writer without labelled outputs to review", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    expect(
      await screen.findByText("No decisions are waiting in the queues you can see in ns-a.", {}, WAIT),
    ).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Browse" }));
    expect(tabNames()).not.toContain("Labelled outputs");
  });

  // Fails if a writer, whose Definitions panel lists the names whose definitions differ,
  // loses that tab while nothing waits in it.
  it("keeps Definitions under Browse for a writer while nothing waits in it", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    expect(
      await screen.findByText("No decisions are waiting in the queues you can see in ns-a.", {}, WAIT),
    ).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Browse" }));
    expect(tabNames()).toContain("Definitions");
    expect(tabNames()).not.toContain("Duplicates");
  });

  // Fails if the tabs keep the count this page read while the sidebar's badge reads a newer
  // one: the two draw the same answer.
  it("draws the counts the sidebar read last", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 1 }));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1"]), WAIT);
    invalidateShared();
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 1, proposal: 4 }));
    await act(async () => {
      await readReviewCounts({ org: ORG, namespace: "ns-a" });
    });
    expect(tabNames()).toEqual(["Conflicts1", "Proposals4"]);
  });

  // Fails if a role refused a queue's list opens on it, or is offered it, while a server a
  // release behind does not count its kind.
  it("offers a viewer no Duplicates whose count is not known", async () => {
    const work = counted({});
    delete work.counts.duplicate;
    work.unknown = ["duplicate"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    expect(
      await screen.findByText("No decisions are waiting in the queues you can see in ns-a.", {}, WAIT),
    ).toBeVisible();
    expect(screen.queryByRole("tab", { name: /Duplicates/ })).toBeNull();
  });

  // Fails if a viewer, who decides no proposal, is told an admin decides "the rest".
  it("tells a role that decides none of a queue who decides all of it", async () => {
    vi.mocked(listProposals).mockResolvedValue({ proposals: [], total: 0 });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ proposal: 2 }));
    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Proposals2"]), WAIT);
    expect(screen.getByText("An admin of ns-a decides these.")).toBeVisible();
  });

  // Fails if a queue that holds more than what waits shows under To decide while its count
  // is read and then jumps, if the first count's placement is said as a move, if deciding
  // the last of it moves the page to Browse, or if a later move is not said.
  it("keeps Reports under Browse while counting, under To decide after its last decision, and says when a later count moves it", async () => {
    let count: (w: ReviewWork) => void = () => {};
    vi.mocked(readReviewWork).mockReturnValueOnce(new Promise((r) => (count = r)));
    window.history.replaceState(null, "", `${QUEUE}?tab=reports`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => selected(/Reports/), WAIT);
    expect(screen.getByRole("button", { name: "Browse" })).toHaveAttribute("aria-pressed", "true");
    await act(async () => count(counted({ report: 1, conflict: 2 })));
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts2", "Reports1"]), WAIT);
    expect(screen.queryByText(/it is under/)).toBeNull();
    // The last report decided while conflicts still wait: Reports stays open under To
    // decide, with no count, and nothing moved.
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 2 }));
    act(() => reviewDecided());
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts2", "Reports"]), WAIT);
    selected(/Reports/);
    expect(screen.getByRole("button", { name: "To decide" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByText(/it is under/)).toBeNull();
    // Another tab opened regroups it: Reports is under Browse again.
    await userEvent.click(screen.getByRole("tab", { name: /Conflicts/ }));
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts2"]), WAIT);
    await openIn("Browse", /Reports/);
    // A count cut short before it found any moves it, as a queue that may hold some.
    const cut = counted({ conflict: 2 });
    cut.counts.report = { n: 0, capped: true, settleRole: "admin" };
    vi.mocked(readReviewWork).mockResolvedValue(cut);
    act(() => reviewDecided());
    expect(
      await screen.findByText("Reports may have something to decide: it is under To decide.", {}, WAIT),
    ).toBeInTheDocument();
    // Nothing waited in it while open, so a count of 0 moves it back, and that is said.
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 2 }));
    act(() => reviewDecided());
    await screen.findByText("Nothing waits in Reports: it is under Browse.", {}, WAIT);
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 2, report: 1 }));
    act(() => reviewDecided());
    expect(
      await screen.findByText("Reports has something to decide: it is under To decide.", {}, WAIT),
    ).toBeInTheDocument();
  });

  // Fails if answer reports leave the Reports tab's count, or a first count that finds
  // answer reports alone does not open Reports on its Answers view, or opens it there when
  // a knowledge report waits too.
  it("counts answer reports on Reports, and opens its Answers view when they alone wait", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({ answer_report: 2 }));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Reports2"]), WAIT);
    selected(/Reports/);
    const views = await screen.findByRole("group", { name: "Reports view" }, WAIT);
    expect(within(views).getByRole("button", { name: "Answers (2 waiting)" })).toHaveAttribute("aria-pressed", "true");
    expect(await screen.findByText("No answer reports wait.", {}, WAIT)).toBeInTheDocument();
    expect(window.location.search).not.toContain("view=");
    cleanup();
    resetReviewWork();
    useStore.setState({ reviewWork: {} });
    window.history.replaceState(null, "", QUEUE);
    vi.mocked(readReviewWork).mockResolvedValue(counted({ answer_report: 2, report: 1 }));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Reports3"]), WAIT);
    const listed = await screen.findByRole("group", { name: "Reports view" }, WAIT);
    expect(within(listed).getByRole("button", { name: "List" })).toHaveAttribute("aria-pressed", "true");
  });

  // Fails if Reports opens on its Answers view while a knowledge report may wait: its count
  // failed, is unknown to the server, or is a floor of 0.
  it("takes answer reports as alone only beside an exact count of no knowledge report", () => {
    const answers = counted({ answer_report: 2 });
    expect(onlyAnswerReports(answers)).toBe(true);
    expect(onlyAnswerReports(counted({ answer_report: 2, report: 1 }))).toBe(false);
    expect(onlyAnswerReports(counted({}))).toBe(false);
    const { report: _unknown, ...rest } = answers.counts;
    expect(onlyAnswerReports({ ...answers, counts: rest, unknown: ["report"] })).toBe(false);
    const floor = { ...answers.counts.report, capped: true };
    expect(onlyAnswerReports({ ...answers, counts: { ...answers.counts, report: floor } })).toBe(false);
    expect(onlyAnswerReports("failed")).toBe(false);
  });

  // Fails if a namespace switch keeps the Answers view the first count opened in the
  // namespace left, while the next one's counts are read or once they say knowledge reports
  // wait there too.
  it("opens the next namespace's Reports on its list after a switch from Answers", async () => {
    const waiting: Record<string, ReviewWork> = {
      "ns-a": counted({ answer_report: 2 }),
      "ns-b": counted({ answer_report: 1, report: 1 }),
    };
    vi.mocked(readReviewWork).mockImplementation(async (id) => waiting[id.namespace]);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const answers = await screen.findByRole("group", { name: "Reports view" }, WAIT);
    await waitFor(
      () => expect(within(answers).getByRole("button", { name: /^Answers/ })).toHaveAttribute("aria-pressed", "true"),
      WAIT,
    );
    seed("ns-b", "admin");
    await waitFor(() => expect(tabNames()).toEqual(["Reports2"]), WAIT);
    const list = await screen.findByRole("group", { name: "Reports view" }, WAIT);
    expect(within(list).getByRole("button", { name: "List" })).toHaveAttribute("aria-pressed", "true");
  });

  // Fails if a namespace switch says the open tab moved while the new namespace is counted.
  it("says nothing of a move while a namespace switch is counted", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork).mockResolvedValueOnce(counted({ report: 1 }));
    window.history.replaceState(null, "", `${QUEUE}?tab=reports`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Reports1"]), WAIT);
    let count: (w: ReviewWork) => void = () => {};
    vi.mocked(readReviewWork).mockReturnValueOnce(new Promise((r) => (count = r)));
    seed("ns-b", "admin");
    await waitFor(
      () => expect(screen.getByRole("button", { name: "Browse" })).toHaveAttribute("aria-pressed", "true"),
      WAIT,
    );
    expect(screen.queryByText(/it is under/)).toBeNull();
    await act(async () => count(counted({ conflict: 1 })));
    await waitFor(() => selected(/Conflicts/), WAIT);
    expect(screen.queryByText(/it is under/)).toBeNull();
  });

  // Fails if a decision on another tab reads again whether a decision was marked wrong, or a
  // review on Meetings and chat does not: only that review marks or reopens one.
  it("asks again for a decision marked wrong only after a Meetings and chat review", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(resolveConflict).mockResolvedValueOnce({ resolved: true, affected_memory_ids: [], total: 0 });
    vi.mocked(listReviewQueue).mockResolvedValue({ ...EMPTY_QUEUE, rows: [queueRow()], total: 1 });
    vi.mocked(reviewDecision).mockResolvedValue({ changed: true, actor: "human:ana@acme.com" } as ReviewResult);
    onTestFinished(() => {
      vi.mocked(listReviewQueue).mockImplementation(async () => EMPTY_QUEUE);
    });
    vi.mocked(readReviewWork)
      .mockResolvedValueOnce(counted({ conflict: 1 }))
      .mockResolvedValue(counted({}));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    // The page's own read; the tab's lists and its re-read of a reviewed row ask more.
    const markedReads = () =>
      vi.mocked(listReviewQueue).mock.calls.filter(([, f]) => f.markedWrong && f.limit === 1 && !f.memoryKey).length;
    await waitFor(() => expect(markedReads()).toBe(1), WAIT);
    await userEvent.click(await screen.findByRole("button", { name: /Keep A/ }, WAIT));
    await waitFor(() => expect(readReviewWork).toHaveBeenCalledTimes(2), WAIT);
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts"]), WAIT);
    expect(markedReads()).toBe(1);
    await openBrowse(/Meetings and chat/);
    await userEvent.click(await screen.findByRole("button", { name: "Confirm" }, WAIT));
    await waitFor(() => expect(markedReads()).toBe(2), WAIT);
  }, 20_000);

  // Fails if Meetings and chat is under Browse with no decision marked wrong, or opens there
  // on the empty Waiting list rather than on the marked ones.
  it.each(["tab", "shortcut"])("opens Meetings and chat on decisions marked wrong from the Browse %s", async (from) => {
    vi.mocked(listReviewQueue).mockImplementation(async (_id, f) =>
      f.markedWrong ? { ...EMPTY_QUEUE, rows: [queueRow()], total: 1 } : EMPTY_QUEUE,
    );
    onTestFinished(() => {
      vi.mocked(listReviewQueue).mockImplementation(async () => EMPTY_QUEUE);
    });
    vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    await screen.findByText("No decisions are waiting in the queues you can see in ns-a.", {}, WAIT);
    if (from === "tab") await openBrowse(/Meetings and chat/);
    else await userEvent.click(await screen.findByRole("button", { name: "Meetings and chat" }, WAIT));
    await waitFor(
      () => expect(screen.getByRole("button", { name: "Marked wrong" })).toHaveAttribute("aria-pressed", "true"),
      WAIT,
    );
  });

  // Fails when a count that could not be read hides a queue, or draws a number for it: a
  // server a release behind names the kinds it does not know.
  it("shows every queue whose count is not known, with no count", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    seed("ns-a", "admin");
    const first = render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toHaveLength(14), WAIT);
    expect(tabNames().join()).not.toMatch(/\d/);
    first.unmount();
    invalidateShared();
    const work = counted({ conflict: 1 });
    for (const k of ["discussion_decision", "duplicate", "learning"]) delete work.counts[k];
    work.unknown = ["discussion_decision", "duplicate", "learning"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    render(<ReviewQueue />);
    await waitFor(
      () => expect(tabNames()).toEqual(["Conflicts1", "Duplicates", "Meetings and chat", "Learnings"]),
      WAIT,
    );
  });

  // Fails when a count cut short before it found anything (a floor of 0) hides its queue
  // and the page says nothing waits: the upstream walk stops at its time slice.
  it("shows a queue whose count is a floor of 0, with no count", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    const work = counted({});
    work.counts.upstream_changed = { n: 0, capped: true, settleRole: "writer" };
    vi.mocked(readReviewWork).mockResolvedValue(work);
    // The tab's own list walks with the same budget, so it comes back empty and cut short.
    const empty = { entries: [], total: 0, groups: 0, capped: false, unknownKind: false, failed: null };
    vi.mocked(listUpstreamChanges).mockResolvedValue({ ...empty, capped: true });
    onTestFinished(() => {
      vi.mocked(listUpstreamChanges).mockImplementation(async () => empty);
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Upstream changes"]), WAIT);
    expect(screen.queryByText(/Nothing waits for a decision/)).toBeNull();
    expect(
      await screen.findByText("The read was cut short before it found any changed upstream.", {}, WAIT),
    ).toBeVisible();
    expect(screen.queryByText("Nothing here rests on a change any more")).toBeNull();
  });

  // Fails when the tab counts one of its two kinds alone, or hides while only memories that
  // name something of a replaced decision wait.
  it("counts the changed upstreams and the replaced decisions in one tab", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ upstream_changed: 2, names_replaced: 3 }));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Upstream changes5"]), WAIT);
    cleanup();
    resetReviewWork();
    useStore.setState({ reviewWork: {} });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ names_replaced: 3 }));
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Upstream changes3"]), WAIT);
  });

  // Fails if the Suggestions tab shows while none wait, hides while some do, or does not
  // count them; the page's worklist count leaves them out, so the page counts them in a
  // worklist read of their own.
  it("shows Suggestions with their count while some wait, after Proposals", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listProposals).mockResolvedValue({ proposals: [], total: 0 });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 1 }));
    seed("ns-a", "admin");
    const first = render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1"]), WAIT);
    expect(countSuggestions).toHaveBeenCalledWith(
      expect.objectContaining({ org: ORG, namespace: "ns-a" }),
      false,
      true,
    );
    first.unmount();
    invalidateShared();
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 1, proposal: 2 }));
    vi.mocked(countSuggestions).mockResolvedValue({ links: 3, entities: 0 });
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1", "Proposals2", "Suggestions3"]), WAIT);
  });

  // Fails if a suggestions count that could not be read, or that the worklist answered
  // without (a kind it could not count), hides the tab, or draws a number.
  it.each([
    ["could not be read", () => vi.mocked(countSuggestions).mockRejectedValue(new Error("boom"))],
    ["was not answered", () => vi.mocked(countSuggestions).mockResolvedValue({ links: null, entities: 0 })],
  ])("offers Suggestions with no count when their count %s", async (_case, answer) => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 1 }));
    answer();
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    // A failed read leaves both counts unknown. A reply may omit just the links.
    const expected =
      _case === "could not be read"
        ? ["Conflicts1", "Suggestions", "Entity suggestions"]
        : ["Conflicts1", "Suggestions"];
    await waitFor(() => expect(tabNames()).toEqual(expected), WAIT);
  });

  // Fails if the open entity suggestions are not counted for a namespace admin, or if a role below admin is shown the tab or asks for the count.
  it("shows Entity suggestions with their count to a namespace admin alone", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 1 }));
    vi.mocked(countSuggestions).mockResolvedValue({ links: 0, entities: 4 });
    seed("ns-a", "admin");
    const first = render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1", "Entity suggestions4"]), WAIT);
    expect(countSuggestions).toHaveBeenCalledWith(expect.objectContaining({ namespace: "ns-a" }), false, true);
    first.unmount();
    invalidateShared();
    vi.mocked(countSuggestions).mockClear();
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1"]), WAIT);
    expect(countSuggestions).toHaveBeenCalledWith(expect.objectContaining({ namespace: "ns-a" }), false, false);
  });

  it("explains scoped link decisions to a writer pinned to one user", async () => {
    window.history.replaceState(null, "", `${QUEUE}?tab=suggestions`);
    seed("ns-a", "writer");
    act(() => useStore.setState({ whoami: { ...person, read_scope: "own_user", read_user_pinned: true } }));
    render(<ReviewQueue />);
    await waitFor(() => expect(listSuggestions).toHaveBeenCalled(), WAIT);
    expect(screen.getByRole("tabpanel")).toHaveTextContent(/accepting a link needs access to the whole namespace/i);
  });

  // Fails if Suggestions alone, where nothing else waits, does not open, or the page says
  // nothing waits.
  it("opens on Suggestions when only suggestions wait", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    vi.mocked(countSuggestions).mockResolvedValue({ links: 2, entities: 0 });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => selected(/Suggestions/), WAIT);
    expect(tabNames()).toEqual(["Suggestions2"]);
    expect(screen.queryByText(/Nothing waits for a decision/)).toBeNull();
    await waitFor(() => expect(listSuggestions).toHaveBeenCalled(), WAIT);
  });

  // Fails if the changes agents ask for do not count on the tab, or do not open it for the
  // writer who decides them.
  it("opens on Suggestions for a writer when a change an agent asks for waits", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({ change_request: 1 }, "writer"));
    vi.mocked(countSuggestions).mockResolvedValue({ links: 2, entities: 0 });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await waitFor(() => selected(/Suggestions/), WAIT);
    expect(tabNames()).toEqual(["Suggestions3"]);
    expect(screen.queryByText(/decides these/)).toBeNull();
  });

  it.each(["links", "requests", "capped", "hidden", "both"])(
    "explains missing Suggestions counts once while keeping a known lower bound for %s",
    async (missing) => {
      const work = counted({ change_request: 1 }, "writer");
      if (missing === "requests" || missing === "both") delete work.counts.change_request;
      if (missing === "capped") work.counts.change_request.capped = true;
      if (missing === "hidden") work.hidden = ["change_request"];
      vi.mocked(readReviewWork).mockResolvedValue(work);
      const links = missing === "links" || missing === "both" ? null : missing === "capped" ? 0 : 1;
      vi.mocked(countSuggestions).mockResolvedValue({ links, entities: 0 });
      seed("ns-a", "writer");
      render(<ReviewQueue />);
      await waitFor(() => selected(/Suggestions/), WAIT);
      const suffix = missing === "both" ? "" : missing === "hidden" ? "1" : "1+";
      expect(tabNames()).toEqual([`Suggestions${suffix}`]);
      if (missing === "hidden" || missing === "capped") {
        expect(screen.queryByText(/Counts unavailable for/)).toBeNull();
      } else {
        const list = missing === "both" ? "" : missing === "links" ? " (links and kinds)" : " (change requests)";
        expect(screen.getByText(/Counts unavailable for/)).toHaveTextContent(
          `Counts unavailable for Suggestions${list}. Open the list to check for work.`,
        );
      }
    },
  );

  // Fails if a link to Suggestions lands elsewhere while none wait.
  it("opens Suggestions from a link though none wait", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 1 }));
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    window.history.replaceState(null, "", `${QUEUE}?tab=suggestions`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1", "Suggestions"]), WAIT);
    selected(/Suggestions/);
  });

  // Fails if the tab leaves after the last decision in it while it is open, or the count
  // after a decision is read from a replica that may not hold it.
  it("keeps Suggestions open after the last decision, and counts again fresh", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 1 }));
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(countSuggestions).mockResolvedValue({ links: 1, entities: 0 });
    window.history.replaceState(null, "", `${QUEUE}?tab=suggestions`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1", "Suggestions1"]), WAIT);
    selected(/Suggestions/);
    vi.mocked(countSuggestions).mockResolvedValue({ links: 0, entities: 0 });
    act(() => reviewDecided());
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1", "Suggestions"]), WAIT);
    selected(/Suggestions/);
    expect(vi.mocked(countSuggestions).mock.calls.map((c) => c[1])).toEqual([false, true]);
  });

  // Fails if the suggestions count stays at the page load's while the other tabs' counts move
  // with the sidebar's next worklist read: suggestions made since then never show the tab.
  it("counts the suggestions again with the sidebar's next worklist read", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 1 }));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1"]), WAIT);
    expect(countSuggestions).toHaveBeenCalledTimes(1);
    invalidateShared();
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 1 }));
    vi.mocked(countSuggestions).mockResolvedValue({ links: 3, entities: 0 });
    await act(async () => {
      await readReviewCounts({ org: ORG, namespace: "ns-a" });
    });
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1", "Suggestions3"]), WAIT);
    expect(vi.mocked(countSuggestions).mock.calls.map((c) => c[1])).toEqual([false, false]);
  });

  // Fails if a viewer, who decides no suggestion, is not told who does.
  it("tells a viewer a writer decides the suggestions", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    vi.mocked(countSuggestions).mockResolvedValue({ links: 2, entities: 0 });
    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Suggestions2"]), WAIT);
    expect(screen.getByText("A writer of ns-a decides these.")).toBeVisible();
  });

  // Fails when a count cut short before it found any opens a panel that says nothing waits:
  // the evidence check of a large namespace stops at its scan cap.
  it("names on Other a kind whose count was cut short before it found any", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    const work = counted({});
    work.counts.evidence_changed = { n: 0, capped: true, settleRole: "writer" };
    vi.mocked(readReviewWork).mockResolvedValue(work);
    vi.mocked(namespaceWorklist).mockResolvedValue({
      org: ORG,
      namespace: "ns-a",
      computed_at: "2026-09-19T08:00:00",
      window_days: 30,
      kinds: [
        {
          kind: "evidence_changed",
          total: 0,
          capped: true,
          truncated: false,
          reason: "The document a fact cites changed or is gone.",
          settle_op: "memory.update_by_id",
          settle_role: "writer",
        },
      ],
      items: [],
      entries: [],
      served_recorded: true,
      served_covers: "",
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Other"]), WAIT);
    selected(/Other/);
    expect(
      await screen.findByText("Evidence changed: the count was cut short before it found any.", {}, WAIT),
    ).toBeVisible();
    expect(screen.queryByText("Nothing else waits for a decision.")).toBeNull();
  });

  // Fails when Other says nothing else waits under a note that part of its answer is missing.
  it("says on Other that nothing waits in what was read when a kind went unread", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ review: 1 }, "writer"));
    vi.mocked(namespaceWorklist).mockResolvedValue({
      org: ORG,
      namespace: "ns-a",
      computed_at: "2026-09-19T08:00:00",
      window_days: 30,
      kinds: [],
      items: [],
      entries: [],
      degraded: ["review: unavailable"],
      served_recorded: true,
      served_covers: "",
    });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await waitFor(() => selected(/Other/), WAIT);
    expect(await screen.findByText("Nothing waits in what was read.", {}, WAIT)).toBeVisible();
    expect(screen.queryByText("Nothing else waits for a decision.")).toBeNull();
  });

  // Fails when a queue whose count is not known opens ahead of a later one where something
  // is counted.
  it("opens on the first queue where something is counted, ahead of one whose count is not known", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    const work = counted({ report: 1 });
    delete work.counts.duplicate;
    work.unknown = ["duplicate"];
    vi.mocked(readReviewWork).mockResolvedValue(work);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Duplicates", "Reports1"]), WAIT);
    selected(/Reports/);
  });

  it("counts the possibly stale terms on Other", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ stale_term: 2 }));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Other2"]), WAIT);
  });

  // Fails when a kind with no tab of its own waits unseen, or its rows do not say why they
  // wait and open where they are settled.
  it("lists what waits with no tab of its own under Other, each row opening where it is settled", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ review: 1 }, "writer"));
    vi.mocked(namespaceWorklist).mockResolvedValue({
      org: ORG,
      namespace: "ns-a",
      computed_at: "2026-09-19T08:00:00",
      window_days: 30,
      kinds: [
        {
          kind: "review",
          total: 1,
          truncated: false,
          reason: "The steward's review of the item is overdue.",
          settle_op: "stewardship.review",
          settle_role: "writer",
        },
      ],
      items: [],
      entries: [
        {
          kind: "review",
          target_kind: "memory",
          target_key: "refund_window",
          agent: "docs",
          ref: "",
          revision: null,
          state: "overdue",
          label: "refund_window",
          waiting_since: "2026-09-12T08:00:00",
        },
      ],
      served_recorded: true,
      served_covers: "",
    });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await waitFor(() => selected(/Other/), WAIT);
    expect(await screen.findByText("The steward's review of the item is overdue.", {}, WAIT)).toBeVisible();
    expect(vi.mocked(namespaceWorklist).mock.calls[0][1]).toMatchObject({ kinds: OTHER_KINDS, limit: 20 });
    await userEvent.click(screen.getByRole("button", { name: "Open refund_window in the Review queue" }));
    await waitFor(() => selected(/Owners & review dates/), WAIT);
  });

  // Fails when the Review queue stops counting the Slack channels that wait for their
  // notice, or Other stops listing them with the way to Document sources.
  it("counts the channels waiting for their notice on Other and opens Document sources for one", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork).mockResolvedValue(counted({ channel_pending_notice: 2 }));
    vi.mocked(namespaceWorklist).mockResolvedValue({
      org: ORG,
      namespace: "ns-a",
      computed_at: "2026-12-01T08:00:00",
      window_days: 30,
      kinds: [
        {
          kind: "channel_pending_notice",
          total: 2,
          truncated: false,
          reason: "The source's app joined a channel its follow item matches.",
          settle_op: "knowledge.source.update",
          settle_role: "admin",
        },
      ],
      items: [],
      entries: ["eng-api", "eng-web"].map((name, i) => ({
        kind: "channel_pending_notice",
        target_kind: "channel",
        target_key: "eng-slack",
        agent: "-",
        ref: `C0000ENG${i + 1}`,
        revision: null,
        state: "pending_notice",
        label: `#${name}`,
        waiting_since: "2026-11-28T08:00:00",
      })),
      served_recorded: true,
      served_covers: "",
    });
    const navigate = vi.fn();
    const shown = useStore.getState().navigate;
    useStore.setState({ navigate });
    onTestFinished(() => useStore.setState({ navigate: shown }));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(tabNames()).toEqual(["Other2"]), WAIT);
    selected(/Other/);
    const open = await screen.findByRole(
      "button",
      { name: "Open Document sources to confirm #eng-api of eng-slack" },
      WAIT,
    );
    expect(vi.mocked(namespaceWorklist).mock.calls[0]?.[1]?.kinds).toContain("channel_pending_notice");
    await userEvent.click(open);
    expect(navigate).toHaveBeenLastCalledWith("knowledge", { query: { sources: "open" } });
  });

  // Fails when the count stays as it was before a decision on the tab, or a tab emptied by
  // that decision is taken away while it is open.
  it("counts again after a decision on a tab, and keeps the tab it emptied", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listReviewQueue).mockResolvedValue({ ...EMPTY_QUEUE, rows: [queueRow()], total: 1 });
    vi.mocked(reviewDecision).mockResolvedValue({ changed: true, actor: "human:ana@acme.com" } as ReviewResult);
    vi.mocked(readReviewWork)
      .mockResolvedValueOnce(counted({ discussion_decision: 1, conflict: 2 }))
      .mockResolvedValue(counted({ conflict: 2 }));
    onTestFinished(() => {
      vi.mocked(listReviewQueue).mockImplementation(async () => EMPTY_QUEUE);
    });
    window.history.replaceState(null, "", `${QUEUE}?tab=meetings_chat`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const tab = () => screen.getByRole("tab", { name: /Meetings and chat/ });
    await waitFor(() => expect(tab().textContent).toBe("Meetings and chat1"), WAIT);
    await userEvent.click(await screen.findByRole("button", { name: "Confirm" }, WAIT));
    await waitFor(() => expect(tab().textContent).toBe("Meetings and chat"), WAIT);
    expect(readReviewWork).toHaveBeenCalledTimes(2);
    expect(tab()).toHaveAttribute("aria-selected", "true");
  }, 20_000);

  it("keeps Conflicts when a resolve overtakes the first count", async () => {
    let first: (r: ReviewCounts) => void = () => {};
    vi.mocked(countReview).mockImplementationOnce(() => new Promise<ReviewCounts>((r) => (first = r)));
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(listProposals).mockResolvedValue({ proposals: [], total: 0 });
    vi.mocked(resolveConflict).mockResolvedValueOnce({ resolved: true, affected_memory_ids: [], total: 0 });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(resolveConflict).toHaveBeenCalled(), WAIT);
    // The count read before the resolve says no conflict and two proposals.
    await act(async () => first({ total: 0, proposals: 2 }));
    expect(screen.getByRole("tab", { name: /Conflicts/ })).toHaveAttribute("aria-selected", "true");
  });

  // Fails when the card prints the counts' internal names, or when it says nothing of what
  // it counts: memories, where every other count on the page is of conflicts.
  it("words the memories in conflict by where they stand, in plain words", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(countReview).mockResolvedValue({
      total: 3,
      backlog: {
        pending_judgement: { plugin_captured: 2, caller_written: 1, agent_written: 3, unknown: 0 },
        resolver_judged: { plugin_captured: 0, caller_written: 0, agent_written: 0, unknown: 1 },
        cosine_only: { plugin_captured: 0, caller_written: 0, agent_written: 0, unknown: 0 },
      },
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const summary = await screen.findByText("Resolver status and memory sources", {}, WAIT);
    expect(summary.closest("details")).not.toHaveAttribute("open");
    await userEvent.click(summary);
    // Fails when an agent's or a service's write is counted as from an unknown source.
    expect(
      screen.getByText(
        "2 captured in coding sessions · 1 written by a person · 3 written by an agent or service · 0 from an unknown source",
      ),
    ).toBeVisible();
    expect(screen.getByText("Flagged by similarity alone")).toBeVisible();
    expect(
      screen.getByText(
        "These totals count memories. A memory can appear in several conflicts. Comparing it with one memory doesn't cover its other pairs.",
      ),
    ).toBeVisible();
    expect(screen.queryByText(/caller-written|Cosine-only|backlog/i)).toBeNull();
  });

  // Fails when the card says memories wait for a resolver that is not running.
  it.each([
    ["job_model_key_missing:conflict_resolver_model", "The resolver is off because its model has no key."],
    ["conflict_resolver_off", "The resolver is off."],
    ["job_model_key_missing:memory_extract_verify_models", ""],
    ["", ""], // health does not answer
  ])("keeps the resolver warning visible with the counts closed: %s", async (code, label) => {
    const one = { plugin_captured: 1, caller_written: 0, agent_written: 0, unknown: 0 };
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(countReview).mockResolvedValue({
      total: 1,
      backlog: { pending_judgement: one, resolver_judged: one, cosine_only: one },
    });
    const problems = [{ code, severity: "warn", message: "It does not run.", fix: "Set the key." }];
    invalidateShared("health");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ problems }), { status: code ? 200 : 500 })),
    );
    onTestFinished(() => {
      vi.unstubAllGlobals();
      invalidateShared("health");
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const summary = await screen.findByText("Resolver status and memory sources", {}, WAIT);
    await act(async () => void (await sharedHealth()));
    expect(summary.closest("details")).not.toHaveAttribute("open");
    if (label) expect(await screen.findByText(`${label} Review new conflicts individually.`)).toBeVisible();
    else expect(screen.queryByText(/^The resolver is off/)).toBeNull();
    await userEvent.click(summary);
    const card = screen.getByRole("region", { name: "Waiting for the resolver" });
    expect(within(card).getByRole("heading", { name: "Waiting for the resolver" })).toBeVisible();
  });

  it("explains a stopped resolver even when the count has no source breakdown", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("policy")], next_before_version: null });
    vi.mocked(countReview).mockResolvedValue({ total: 1 });
    const problems = [{ code: "conflict_resolver_off", severity: "warn", message: "It is off.", fix: "Turn it on." }];
    invalidateShared("health");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ problems }))),
    );
    onTestFinished(() => {
      vi.unstubAllGlobals();
      invalidateShared("health");
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of policy", {}, WAIT);
    await act(async () => void (await sharedHealth()));
    expect(screen.getByText("The resolver is off. Review new conflicts individually.")).toBeVisible();
    expect(screen.queryByText("Resolver status and memory sources")).toBeNull();
  });

  // Fails when the label outlives the fix, when a first read that failed is never made again,
  // or when a later one that fails takes the label back.
  it("follows what health says of the resolver each minute, and keeps it through a failed read", async () => {
    vi.useFakeTimers();
    const one = { plugin_captured: 1, caller_written: 0, agent_written: 0, unknown: 0 };
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(countReview).mockResolvedValue({
      total: 1,
      backlog: { pending_judgement: one, resolver_judged: one, cosine_only: one },
    });
    const off = { code: "conflict_resolver_off", severity: "warn", message: "It is off.", fix: "Turn it on." };
    let problems: readonly unknown[] | null = null; // null: health does not answer
    invalidateShared("health");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ problems }), { status: problems ? 200 : 500 })),
    );
    onTestFinished(() => {
      vi.useRealTimers();
      vi.unstubAllGlobals();
      invalidateShared("health");
    });
    const stopped = () => screen.queryByText(/^The resolver is off/) !== null;
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await act(async () => void (await vi.advanceTimersByTimeAsync(0)));
    expect(stopped()).toBe(false);
    for (const [next, expected] of [
      [[off], true],
      [null, true],
      [[], false],
    ] as const) {
      problems = next;
      await act(async () => void (await vi.advanceTimersByTimeAsync(60_000)));
      expect(stopped()).toBe(expected);
    }
  });

  // Fails when a server one build behind, which sends no `agent_written` and counts those
  // memories as unknown, gets a line that says none was written by an agent or service.
  it("leaves the agent or service count out for a server that sends none", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    const older = { plugin_captured: 0, caller_written: 1, unknown: 2 };
    vi.mocked(countReview).mockResolvedValue({
      total: 3,
      backlog: { pending_judgement: older, resolver_judged: older, cosine_only: older },
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByText("Resolver status and memory sources", {}, WAIT));
    expect(
      screen.getAllByText("0 captured in coding sessions · 1 written by a person · 2 from an unknown source"),
    ).toHaveLength(3);
    expect(screen.queryByText(/agent or service/)).toBeNull();
  });

  // Fails when a card of nine zeros is drawn over "No conflicts".
  it("draws no backlog card when every count in it is zero", async () => {
    const none = { plugin_captured: 0, caller_written: 0, agent_written: 0, unknown: 0 };
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(countReview).mockResolvedValue({
      total: 0,
      backlog: { pending_judgement: none, resolver_judged: none, cosine_only: none },
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("No conflicts", {}, WAIT);
    await waitFor(() => expect(countReview).toHaveBeenCalled(), WAIT);
    expect(screen.queryByText(/conflicted rows|by where they stand/)).toBeNull();
    expect(screen.queryByText(/captured/)).toBeNull();
  });

  // Fails when the empty queue says a conflict needs the same key: the check compares what
  // memories say, so two keys that differ can conflict.
  it("says what a conflict is when none waits, keys that differ included", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("No conflicts", {}, WAIT);
    expect(screen.queryByText(/same key/)).toBeNull();
    expect(screen.getByText(/Their keys can differ/)).toBeInTheDocument();
  });

  // Fails when the queue counts rows: two rows that name each other are one conflict, so
  // three pairs read "1 of 3", list three lines, and a decision takes one off, not two.
  it("counts and lists the conflicts in pairs", async () => {
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [...pairOf("p/a1", "p/b1", 50), ...pairOf("p/a2", "p/b2", 30), ...pairOf("p/a3", "p/b3", 10)],
      next_before_version: null,
    });
    vi.mocked(countReview).mockResolvedValue({ total: 6, open_conflicts: 3 });
    onTestFinished(() => {
      vi.mocked(countReview).mockImplementation(async () => ({ total: 0 }));
    });
    vi.mocked(resolveConflict).mockResolvedValueOnce({
      resolved: true,
      affected_memory_ids: ["id-p/b1"],
      total: 4,
      open_conflicts: 2,
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText(/Conflict 1 of 3 ·/, {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    expect(
      within(table)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["p/a1 and p/b1", "p/a2 and p/b2", "p/a3 and p/b3"]);
    expect(screen.getByText("3 of 3 loaded")).toBeInTheDocument();
    // Side B is the row the pair names.
    expect(screen.getByText("value of p/b1")).toBeInTheDocument();
    await userEvent.click(within(table).getByRole("button", { name: "p/a2 and p/b2" }));
    expect(screen.getByText(/Conflict 2 of 3 ·/)).toBeInTheDocument();
    await userEvent.click(within(table).getByRole("button", { name: "p/a1 and p/b1" }));
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    await screen.findByText(/Conflict 1 of 2 ·/, {}, WAIT);
    expect(within(table).getAllByRole("button")).toHaveLength(2);
    expect(screen.getByText("2 of 2 loaded")).toBeInTheDocument();
  });

  // Fails when a side or the queue prints a version number, or reads a time from it: flagging
  // a row writes it a new version, so its version's time is when it was flagged.
  it("shows when each side was written, never a version number or its time", async () => {
    const version = Date.parse("2026-12-15T10:00:00Z") * 1_000_000;
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [{ ...conflict("deploy.region"), version, created_at: "2026-12-01T08:00:00Z" }],
      next_before_version: null,
    });
    seed("ns-a", "admin");
    const { container } = render(<ReviewQueue />);
    await screen.findByText("value of deploy.region", {}, WAIT);
    expect(screen.queryByText(new RegExp(`v${String(version).slice(0, 6)}`))).toBeNull();
    expect(container.querySelectorAll('time[datetime="2026-12-01T08:00:00.000Z"]').length).toBe(2);
    expect(container.querySelector('time[datetime="2026-12-15T10:00:00.000Z"]')).toBeNull();
  });

  it("only promises exceptions for pairs with different keys when allowing several memories", async () => {
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [
        { ...conflict("style"), version: 30, conflict_with: ["same", "id-style_v2"] },
        { ...conflict("style"), memory_id: "same", version: 20, conflict_with: ["id-style"] },
        { ...conflict("style_v2"), version: 10, conflict_with: ["id-style"] },
      ],
      next_before_version: null,
    });
    vi.mocked(resolveConflict).mockReset();
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    confirmAction.mockResolvedValueOnce(false);
    await user.click(await screen.findByRole("button", { name: "Allow all" }, WAIT));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message: expect.stringMatching(/different, nonempty keys.*any text.*already settled.*proposals still on trial/),
      }),
    );
    expect(resolveConflict).not.toHaveBeenCalled();
  });

  it("loads the other memory links only on demand and focuses the last page", async () => {
    const others = Array.from({ length: 51 }, (_, i) => `peer-${i}`);
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [
        { ...conflict("style"), version: 30, conflict_with: ["id-other", ...others] },
        { ...conflict("other"), version: 20, conflict_with: ["id-style"] },
      ],
      next_before_version: null,
    });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    const summary = await screen.findByText("Other memories named by A (51)", {}, WAIT);
    const region = within(summary.closest("details")!);
    expect(region.queryAllByRole("button", { hidden: true })).toHaveLength(0);
    await user.click(summary);
    const more = await region.findByRole("button", { name: "Show 1 more" }, WAIT);
    expect(region.getAllByRole("listitem")).toHaveLength(50);
    const peer = (i: number) => region.getByRole("button", { name: `Open Related memory peer-${i}…` });
    await user.tab();
    expect(peer(0)).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(peer(1)).toHaveFocus();
    await user.keyboard("{End}");
    expect(peer(49)).toHaveFocus();
    await user.keyboard("{Home}");
    expect(peer(0)).toHaveFocus();
    await user.tab();
    expect(more).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(region.getAllByRole("listitem")).toHaveLength(51);
    await waitFor(() => expect(peer(50)).toHaveFocus());
    await user.keyboard("{ArrowUp}");
    expect(peer(49)).toHaveFocus();
    await user.tab();
    expect(summary.closest("details")).not.toContainElement(document.activeElement as HTMLElement);
  });

  // Fails when a decision on a memory in two conflicts takes both off with nothing said: the
  // queue names the other conflict first, and both lines go.
  it("says a decision settles every conflict of its memory, and takes each line off", async () => {
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [
        { ...conflict("t/a"), version: 30, conflict_with: ["id-t/b", "id-t/c"] },
        { ...conflict("t/b"), version: 20, conflict_with: ["id-t/a"] },
        { ...conflict("t/c"), version: 10, conflict_with: ["id-t/a"] },
      ],
      next_before_version: null,
    });
    vi.mocked(resolveConflict)
      .mockReset()
      .mockResolvedValue({ resolved: true, affected_memory_ids: ["id-t/b", "id-t/c"], total: 0, open_conflicts: 0 });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await screen.findByText("value of t/b", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    expect(
      within(table)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["t/a and t/b", "t/a and t/c"]);
    expect(screen.getByText(/This decision applies to all open conflicts involving A/)).toBeVisible();
    await user.click(screen.getByText("Other memories named by A (1)"));
    expect(await screen.findByRole("button", { name: "Open memory t/c" }, WAIT)).toBeVisible();
    confirmAction.mockResolvedValueOnce(false);
    await user.click(screen.getByRole("button", { name: "Keep A in all conflicts" }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({ message: expect.stringContaining("retires every memory still flagged") }),
    );
    expect(resolveConflict).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Allow all" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(resolveConflict).toHaveBeenCalledTimes(1), WAIT);
    expect(vi.mocked(resolveConflict).mock.calls[0]).toEqual([expect.anything(), "id-t/a", "revise", {}]);
    expect(await screen.findByText("No conflicts", {}, WAIT)).toBeInTheDocument();
  });

  // Fails when Load more keeps the selection by position: a new row that pairs with a row
  // listed earlier adds a line above the selected one.
  it("keeps the selected conflict when Load more adds a line above it", async () => {
    vi.mocked(listConflicts).mockImplementation(async (_id, opts) =>
      opts?.before_version
        ? { rows: [{ ...conflict("l/y"), version: 5, conflict_with: ["id-l/x"] }], next_before_version: null }
        : {
            rows: [
              { ...conflict("l/x"), version: 30, conflict_with: ["id-l/w", "id-l/y"] },
              { ...conflict("l/w"), version: 20, conflict_with: ["id-l/x"] },
              { ...conflict("l/z"), version: 10 },
            ],
            next_before_version: 7,
          },
    );
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await screen.findByText("value of l/w", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    await user.click(within(table).getByRole("button", { name: "l/z" }));
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await within(table).findByRole("button", { name: "l/x and l/y" }, WAIT);
    expect(within(table).getByRole("button", { name: "l/z" })).toHaveAttribute("aria-current", "true");
  });

  // Fails when only the memory listed first of a pair can be kept: Swap A and B makes the
  // other one side A, the memory a decision is about.
  it("keeps either memory of a pair after Swap A and B", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: pairOf("w/a", "w/b", 50), next_before_version: null });
    vi.mocked(resolveConflict)
      .mockReset()
      .mockResolvedValue({ resolved: true, affected_memory_ids: ["id-w/a"] });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await screen.findByText("value of w/b", {}, WAIT);
    await user.click(screen.getByRole("button", { name: "Swap A and B" }));
    expect(screen.getByText("A · this memory").parentElement?.textContent).toContain("w/b");
    await user.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(resolveConflict).toHaveBeenCalledTimes(1), WAIT);
    expect(vi.mocked(resolveConflict).mock.calls[0]).toEqual([
      expect.anything(),
      "id-w/b",
      "revise",
      { peer_id: "id-w/a" },
    ]);
  });

  // Fails when a decision moves the selection back up: the next line still listed is next,
  // even when an earlier line shares one of its memories.
  it("moves on to the next conflict after a decision, not to an earlier one", async () => {
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [
        { ...conflict("n/y"), version: 40, conflict_with: ["id-n/c"] },
        ...pairOf("n/s1", "n/s2", 30),
        { ...conflict("n/c"), version: 20, conflict_with: ["id-n/y", "id-n/d"] },
        { ...conflict("n/d"), version: 10, conflict_with: ["id-n/c"] },
      ],
      next_before_version: null,
    });
    vi.mocked(resolveConflict)
      .mockReset()
      .mockResolvedValue({ resolved: true, affected_memory_ids: ["id-n/s2"] });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await screen.findByText("value of n/c", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    await user.click(within(table).getByRole("button", { name: "n/s1 and n/s2" }));
    await user.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(within(table).queryByRole("button", { name: "n/s1 and n/s2" })).toBeNull(), WAIT);
    expect(within(table).getByRole("button", { name: "n/c and n/d" })).toHaveAttribute("aria-current", "true");
  });

  // Fails when the selection is lost when a selected memory's partner loads: its line is the
  // same conflict under a new name.
  it("keeps the selected memory's line when Load more brings its partner", async () => {
    vi.mocked(listConflicts).mockImplementation(async (_id, opts) =>
      opts?.before_version
        ? { rows: [{ ...conflict("m/b"), version: 5, conflict_with: ["id-m/a"] }], next_before_version: null }
        : {
            rows: [...pairOf("m/p", "m/q", 30), { ...conflict("m/a"), version: 10, conflict_with: ["id-m/b"] }],
            next_before_version: 7,
          },
    );
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await screen.findByText("value of m/q", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    await user.click(within(table).getByRole("button", { name: "m/a" }));
    await user.click(screen.getByRole("button", { name: "Load more" }));
    const line = await within(table).findByRole("button", { name: "m/a and m/b" }, WAIT);
    expect(line).toHaveAttribute("aria-current", "true");
  });

  it("explains the loaded pairs even when one memory has several peers", async () => {
    const names = ["no-history", "no-change", "unknown", "different", "changed"];
    const rows = [
      { ...conflict("main"), conflict_with: names.map((n) => `id-${n}`), content_sha256: "main" },
      ...names.map((n) => ({ ...conflict(n), content_sha256: n, conflict_with: ["id-main"] })),
      conflict("alone"),
    ];
    vi.mocked(listConflicts).mockResolvedValue({ rows, next_before_version: null });
    vi.mocked(listAuditLog).mockResolvedValue({
      rows: [
        {
          ts: rows[0].created_at,
          event_type: "memory.conflict_resolver",
          actor: "process:loom",
          request_id: "",
          row_hash: "latest",
          subject: JSON.stringify({
            memory_id: "id-main",
            content_sha256: "main",
            pairs: [
              { peer_id: "id-no-change", action: "clear" },
              { peer_id: "id-unknown", action: "flag" },
              { peer_id: "id-changed", action: "flag", memory_sha256: "main", peer_sha256: "old" },
              {
                peer_id: "id-different",
                action: "flag",
                memory_sha256: "main",
                peer_sha256: "different",
                verdict: "contradiction",
              },
              { peer_id: "id-closed", action: "clear" },
            ],
          }),
        },
      ],
      next_cursor: null,
    });
    vi.mocked(proposeRevision).mockResolvedValue({ found: true, suggestions: [] });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
    const note = await screen.findByText(/5 pairs checked/, {}, WAIT);
    expect(note).toHaveTextContent("1 without a saved comparison");
    expect(note).toHaveTextContent("1 with no update to apply");
    expect(note).toHaveTextContent("2 with changed or unverified versions");
    expect(note).toHaveTextContent("1 needing an individual decision");
    expect(screen.queryByRole("button", { name: "Load older suggestions" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Show resolver suggestions" })).toBeNull();
  });

  // Fails when "Show resolver suggestions" goes away and nothing takes its place.
  it("says when there are no verified updates to review in bulk", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("a")], next_before_version: null });
    vi.mocked(listAuditLog).mockResolvedValueOnce({ rows: [], next_cursor: null });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await user.click(await screen.findByRole("button", { name: "Show resolver suggestions" }, WAIT));
    expect(await screen.findByText("No verified updates to review in bulk.", {}, WAIT)).toBeVisible();
  });

  it("stays on Conflicts while a conflict is open, whatever else waits", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(countReview).mockResolvedValue({ total: 1, proposals: 2 });
    onTestFinished(() => {
      vi.mocked(countReview).mockImplementation(async () => ({ total: 0 }));
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    await waitFor(() => expect(countReview).toHaveBeenCalled(), WAIT);
    expect(screen.getByRole("tab", { name: /Conflicts/ })).toHaveAttribute("aria-selected", "true");
  });

  // The address carries the open tab, so a link, a reload and Back reopen it.
  it("a tab in the address opens that tab, and the first count does not move it", async () => {
    let first: (r: ReviewCounts) => void = () => {};
    vi.mocked(countReview).mockImplementationOnce(() => new Promise<ReviewCounts>((r) => (first = r)));
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    window.history.replaceState(null, "", `${QUEUE}?tab=conflicts`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("No conflicts", {}, WAIT);
    // The count that moves a page asked for no tab to Proposals.
    await act(async () => first({ total: 0, proposals: 2 }));
    selected(/Conflicts/);
    // Back to an entry that names another tab opens it.
    window.history.replaceState(null, "", `${QUEUE}?tab=duplicates`);
    act(() => void window.dispatchEvent(new PopStateEvent("popstate")));
    await waitFor(() => selected(/Duplicates/), WAIT);
    cleanup();
    // A reload of that address opens the tab at once.
    render(<ReviewQueue />);
    selected(/Duplicates/);
  });

  it("a picked tab is written to the address, Conflicts included", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listProposals).mockResolvedValue({ proposals: [], total: 0 });
    seed("ns-a", "admin");
    const length = window.history.length;
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("tab", { name: /Proposals/ }, WAIT));
    expect(address()).toBe(`${QUEUE}?tab=proposals`);
    await userEvent.click(screen.getByRole("tab", { name: /Conflicts/ }));
    expect(address()).toBe(`${QUEUE}?tab=conflicts`);
    // A pick writes to the entry it is on: Back leaves the page.
    expect(window.history.length).toBe(length);
  });

  it("a key in the address opens Proposals", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listProposals).mockResolvedValue({ proposals: [proposal], total: 1 });
    vi.mocked(getMemoryById).mockResolvedValue({
      found: true,
      memory_id: proposal.memory_id,
      namespace: "ns-a",
      memory_key: proposal.memory_key,
      content_sha256: proposal.content_sha256,
      value: "Deploys run on Tuesdays",
      version: 1,
      pinned: false,
      created_at: null,
    });
    window.history.replaceState(null, "", `${QUEUE}?key=deploy_window`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    selected(/Proposals/);
    const dialog = await screen.findByRole("dialog", { name: "Review proposal" }, WAIT);
    expect(await within(dialog).findByText("Deploys run on Tuesdays", {}, WAIT)).toBeInTheDocument();
    expect(address()).toBe(`${QUEUE}?key=deploy_window`);
  });

  it("opens the Learnings tab the address asks for, with why it is empty when it finds none", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    window.history.replaceState(null, "", `${QUEUE}?tab=learnings`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    expect(await screen.findByText("No pending learnings", {}, WAIT)).toBeVisible();
    selected(/Learnings/);
    expect(address()).toBe(`${QUEUE}?tab=learnings`);
  });

  it("a tab of another page in the address is dropped", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    window.history.replaceState(null, "", `${QUEUE}?tab=memory`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("No conflicts", {}, WAIT);
    selected(/Conflicts/);
    expect(address()).toBe(QUEUE);
  });

  it("leaving Proposals drops the key", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listProposals).mockResolvedValue({ proposals: [], total: 0 });
    window.history.replaceState(null, "", `${QUEUE}?tab=proposals&key=gone_key`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("No pending proposal has this key.", {}, WAIT);
    await userEvent.click(screen.getByRole("tab", { name: /Duplicates/ }));
    expect(address()).toBe(`${QUEUE}?tab=duplicates`);
  });

  it("a namespace switch drops the tab from the address", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    window.history.replaceState(null, "", `${QUEUE}?tab=duplicates`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    // The mount keeps the tab the address asked for.
    await waitFor(() => selected(/Duplicates/), WAIT);
    expect(address()).toBe(`${QUEUE}?tab=duplicates`);
    seed("ns-b", "admin");
    await waitFor(() => selected(/Conflicts/), WAIT);
    expect(address()).toBe(QUEUE);
  });

  // Fails if a queue whose count is not known is offered to a role known to be refused it.
  it("offers Duplicates of unknown count to an admin or an unknown role, Proposals to a reader; none read for an unknown role", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    seed("ns-a");
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    expect(screen.getByRole("tab", { name: /Duplicates/ })).toBeInTheDocument();
    // Proposals stay for an unknown role too, saying why, with nothing read.
    await userEvent.click(screen.getByRole("tab", { name: /Proposals/ }));
    expect(await screen.findByText("Your role on this namespace is still loading.", {}, WAIT)).toBeVisible();
    expect(listProposals).not.toHaveBeenCalled();
    cleanup();
    // The next visit asks for no tab: the pick above stays in the address otherwise.
    window.history.replaceState(null, "", QUEUE);

    seed("ns-a", "writer");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    // Proposals are offered to a reader and read only when the tab opens; Duplicates, which
    // a writer cannot read, is not offered.
    expect(await screen.findByRole("tab", { name: /Proposals/ }, WAIT)).toBeInTheDocument();
    expect(listProposals).not.toHaveBeenCalled();
    expect(screen.queryByRole("tab", { name: /Duplicates/ })).toBeNull();
    cleanup();
    // An address that names it opens it, saying what it needs.
    window.history.replaceState(null, "", `${QUEUE}?tab=duplicates`);
    render(<ReviewQueue />);
    expect(await screen.findByText("Needs admin on ns-a. An admin of it can grant that.", {}, WAIT)).toBeVisible();
    expect(listMemoryDuplicates).not.toHaveBeenCalled();
    expect(listDocumentDuplicates).not.toHaveBeenCalled();
    cleanup();
    window.history.replaceState(null, "", QUEUE);

    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await user.click(await screen.findByRole("tab", { name: /Duplicates/ }, WAIT));
    await waitFor(() => expect(listMemoryDuplicates).toHaveBeenCalled(), WAIT);
  });

  it("keeps the open Duplicates tab when its access goes, and says what it needs", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await user.click(await screen.findByRole("tab", { name: /Duplicates/ }, WAIT));
    expect(screen.getByRole("tab", { name: /Duplicates/ })).toHaveAttribute("aria-selected", "true");
    act(() => {
      useStore.setState({ myNamespaces: [member("ns-a", "writer"), member("ns-b", "writer")] });
    });
    resetNamespaceRoleCache();
    expect(await screen.findByText("Needs admin on ns-a. An admin of it can grant that.", {}, WAIT)).toBeVisible();
    expect(screen.getByRole("tab", { name: /Duplicates/ })).toHaveAttribute("aria-selected", "true");
  });

  // Fails when the page reads the register on mount, for another namespace, or for a role
  // the server would refuse.
  it("the Stewardship tab reads only when opened", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(listStewardship).mockClear();
    // An unknown role sees the tab and why it shows nothing, and nothing is read.
    seed("ns-a");
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    await openBrowse(/Owners & review dates/);
    expect(await screen.findByText("Your role on this namespace is still loading.", {}, WAIT)).toBeVisible();
    expect(listStewardship).not.toHaveBeenCalled();
    cleanup();
    // The next visit asks for no tab: the pick above stays in the address otherwise.
    window.history.replaceState(null, "", QUEUE);

    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    expect(listStewardship).not.toHaveBeenCalled();
    await openBrowse(/Owners & review dates/);
    expect(await screen.findByText("No review owners yet", {}, WAIT)).toBeVisible();
    expect(listStewardship).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listStewardship).mock.calls[0][0]).toEqual({ org: ORG, namespace: "ns-a" });
    // The tab is in the address, so a reload opens it.
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("stewardship");
  });

  // Fails when the address a writer's nav entry opens lands on Conflicts, or the tab it
  // names reads nothing until it is clicked.
  it("the tab comes from the address", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listStewardship).mockClear();
    window.history.replaceState(null, "", `${QUEUE}?tab=stewardship`);
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    expect(await screen.findByText("No review owners yet", {}, WAIT)).toBeVisible();
    selected(/Owners & review dates/);
    expect(listStewardship).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listStewardship).mock.calls[0][0]).toEqual({ org: ORG, namespace: "ns-a" });
    // The address keeps the tab, so a reload opens it again.
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("stewardship");
  });

  // Fails when a role misses the tab, the list is read on mount, on another tab, for another namespace or for a role not known yet.
  it("the Schema checks tab reads only when opened", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    for (const role of ["viewer", "writer", "admin", undefined] as const) {
      vi.mocked(listSchemaChecks).mockClear();
      // Each visit asks for no tab: the pick of the one before stays in the address otherwise.
      window.history.replaceState(null, "", QUEUE);
      seed("ns-a", role);
      render(<ReviewQueue />);
      await screen.findByText("value of city", {}, WAIT);
      await openBrowse(/Owners & review dates/);
      expect(listSchemaChecks).not.toHaveBeenCalled();
      await openBrowse(/Schema checks/);
      if (role) {
        expect(await screen.findByText("No schema check is attached in this namespace.", {}, WAIT)).toBeVisible();
        expect(vi.mocked(listSchemaChecks).mock.calls.map(([id]) => id)).toEqual([{ org: ORG, namespace: "ns-a" }]);
      } else {
        expect(await screen.findByText("Your role on this namespace is still loading.", {}, WAIT)).toBeVisible();
        expect(listSchemaChecks).not.toHaveBeenCalled();
      }
      // The tab is in the address, so a reload opens it.
      expect(address()).toBe(`${QUEUE}?tab=schema_checks`);
      cleanup();
    }
  });

  // Fails when a link to the tab lands on Conflicts, reads nothing until it is clicked, or
  // loses the states it is filtered to.
  it("the Schema checks tab opens from the address", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listSchemaChecks).mockClear();
    const linked = `${QUEUE}?tab=schema_checks&check_state=drift%2Cunable`;
    window.history.replaceState(null, "", linked);
    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    expect(await screen.findByText("No schema check is attached in this namespace.", {}, WAIT)).toBeVisible();
    selected(/Schema checks/);
    expect(listSchemaChecks).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listSchemaChecks).mock.calls[0][0]).toEqual({ org: ORG, namespace: "ns-a" });
    expect(vi.mocked(listSchemaChecks).mock.calls[0][1]).toMatchObject({ states: ["drift", "unable"] });
    // The address keeps the tab and its filter, so a reload opens both again.
    expect(address()).toBe(linked);
  });

  // Fails when the states the checks were filtered to stay in the address of another tab
  // (a later return would filter again), or ride into another namespace's queue.
  it("leaving the tab drops check_state", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listSchemaChecks).mockClear();
    const linked = `${QUEUE}?tab=schema_checks&check_state=drift`;
    window.history.replaceState(null, "", linked);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(listSchemaChecks).toHaveBeenCalledTimes(1), WAIT);
    selected(/Schema checks/);
    await userEvent.click(screen.getByRole("button", { name: "To decide" }));
    expect(address()).toBe(`${QUEUE}?tab=conflicts`);
    await openBrowse(/Schema checks/);
    expect(address()).toBe(`${QUEUE}?tab=schema_checks`);
    await waitFor(() => expect(vi.mocked(listSchemaChecks).mock.lastCall?.[1]).toMatchObject({ states: [] }), WAIT);
    // A namespace switch starts from Conflicts, with no filter left for the tab.
    window.history.replaceState(null, "", linked);
    seed("ns-b", "admin");
    await waitFor(() => selected(/Conflicts/), WAIT);
    expect(address()).toBe(QUEUE);
  });

  // Fails when the one-upstream view's key outlives its tab or its namespace.
  it("drops the upstream shown alone with its tab", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    window.history.replaceState(null, "", `${QUEUE}?tab=upstream&upstream=assumption%2Fpg`);
    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    await waitFor(() =>
      expect(listUpstreamChanges).toHaveBeenCalledWith(
        { org: ORG, namespace: "ns-a" },
        expect.objectContaining({ upstreamKey: "assumption/pg" }),
      ),
    );
    await userEvent.click(screen.getByRole("tab", { name: /Conflicts/ }));
    expect(address()).toBe(`${QUEUE}?tab=conflicts`);
  });

  // Fails when a role misses the tab, or anything is read for it before it opens or for a
  // role not known yet.
  it("shows the Reports tab", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    const user = userEvent.setup();
    for (const role of ["viewer", "writer", "admin", undefined] as const) {
      vi.mocked(listReports).mockClear();
      vi.mocked(getReport).mockClear();
      // Each visit asks for no tab: the pick of the one before stays in the address otherwise.
      window.history.replaceState(null, "", QUEUE);
      seed("ns-a", role);
      render(<ReviewQueue />);
      await screen.findByText("value of city", {}, WAIT);
      expect(listReports).not.toHaveBeenCalled();
      await user.click(screen.getByRole("tab", { name: /Reports/ }));
      if (role) {
        expect(await screen.findByText("No open reports", {}, WAIT)).toBeVisible();
        expect(vi.mocked(listReports).mock.calls.map(([id]) => id)).toEqual([{ org: ORG, namespace: "ns-a" }]);
      } else {
        expect(await screen.findByText("Your role on this namespace is still loading.", {}, WAIT)).toBeVisible();
        expect(listReports).not.toHaveBeenCalled();
      }
      // The tab is in the address, so a reload opens it.
      expect(address()).toBe(`${QUEUE}?tab=reports`);
      expect(getReport).not.toHaveBeenCalled();
      cleanup();
    }
  });

  // Fails when a report stays in the address of a tab that opens none.
  it("clears the report when the tab is left", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    window.history.replaceState(null, "", `${QUEUE}?tab=reports&report=rep-1`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("This report does not exist, or it is not yours.", {}, WAIT);
    selected(/Reports/);
    expect(address()).toBe(`${QUEUE}?tab=reports&report=rep-1`);
    await userEvent.click(screen.getByRole("tab", { name: /Duplicates/ }));
    expect(address()).toBe(`${QUEUE}?tab=duplicates`);
  });

  // Fails when a pick of Reports from Proposals, or back, drops the item both tabs read, or
  // a tab that reads no item keeps it.
  it("keeps the key between Proposals and Reports and drops it elsewhere", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listProposals).mockResolvedValue({ proposals: [], total: 0 });
    vi.mocked(listReports).mockClear();
    window.history.replaceState(null, "", `${QUEUE}?tab=proposals&key=refund_window`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("No pending proposal has this key.", {}, WAIT);
    await userEvent.click(screen.getByRole("tab", { name: /Reports/ }));
    expect(address()).toBe(`${QUEUE}?tab=reports&key=refund_window`);
    // The Reports tab lists the reports about that item.
    await waitFor(() => expect(listReports).toHaveBeenCalledTimes(1), WAIT);
    expect(vi.mocked(listReports).mock.calls[0][1]).toMatchObject({ targetKey: "refund_window" });
    await userEvent.click(screen.getByRole("tab", { name: /Proposals/ }));
    expect(address()).toBe(`${QUEUE}?tab=proposals&key=refund_window`);
    await userEvent.click(screen.getByRole("tab", { name: /Reports/ }));
    await userEvent.click(screen.getByRole("tab", { name: /Duplicates/ }));
    expect(address()).toBe(`${QUEUE}?tab=duplicates`);
  });

  // Fails when the item a link marked on the Stewardship tab stays in the address of
  // another tab, so a later return to the tab marks it again.
  it("drops the item the Stewardship tab marks when the tab is left", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listStewardship).mockClear();
    const item = "target_kind=memory&target_key=refund_window&target_agent=docs";
    window.history.replaceState(null, "", `${QUEUE}?tab=stewardship&${item}`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(listStewardship).toHaveBeenCalledTimes(1), WAIT);
    selected(/Owners & review dates/);
    // The keys are the page's: the address keeps them while the tab is open.
    expect(address()).toBe(`${QUEUE}?tab=stewardship&${item}`);
    await userEvent.click(screen.getByRole("button", { name: "To decide" }));
    expect(address()).toBe(`${QUEUE}?tab=conflicts`);
    await openBrowse(/Owners & review dates/);
    expect(address()).toBe(`${QUEUE}?tab=stewardship`);
  });

  // Fails when the name a link filtered the Definitions tab to is not read, stays in the
  // address of another tab (a later return would filter again), or outlives its Clear.
  it("drops term when another tab opens", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listDefinitionDisputes).mockClear();
    const named = `${QUEUE}?tab=definitions&term=active+user`;
    window.history.replaceState(null, "", named);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(1), WAIT);
    selected(/Definitions/);
    expect(vi.mocked(listDefinitionDisputes).mock.calls[0][1]).toMatchObject({ term: "active user" });
    // The key is the page's: the address keeps it while the tab is open.
    expect(address()).toBe(named);
    await userEvent.click(screen.getByRole("tab", { name: /Duplicates/ }));
    expect(address()).toBe(`${QUEUE}?tab=duplicates`);
    await userEvent.click(screen.getByRole("tab", { name: /Definitions/ }));
    expect(address()).toBe(`${QUEUE}?tab=definitions`);
    // The tab reads every name again, and shows no filter.
    await waitFor(
      () => expect(vi.mocked(listDefinitionDisputes).mock.lastCall?.[1]).toMatchObject({ term: null }),
      WAIT,
    );
    expect(screen.queryByRole("button", { name: "Clear the name filter" })).toBeNull();
  });

  // Fails when Clear leaves the name in the address (a reload would filter again), or the
  // tab stays filtered after it.
  it("the name filter's Clear drops term from the address and reads every name", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listDefinitionDisputes).mockClear();
    window.history.replaceState(null, "", `${QUEUE}?tab=definitions&term=active+user`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Clear the name filter" }, WAIT));
    expect(address()).toBe(`${QUEUE}?tab=definitions`);
    await waitFor(() => expect(listDefinitionDisputes).toHaveBeenCalledTimes(2), WAIT);
    expect(vi.mocked(listDefinitionDisputes).mock.calls[1][1]).toMatchObject({ term: null });
    expect(screen.queryByRole("button", { name: "Clear the name filter" })).toBeNull();
  });

  it("shows Definitions to every role, its list read for an admin and its differing names for a reader", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(listDefinitions).mockClear();
    vi.mocked(listDefinitionDisputes).mockClear();
    const none = "No name has definitions that differ, among 2 compared.";
    const user = userEvent.setup();
    seed("ns-a");
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    // An unknown role sees the tab and, once, why it shows nothing.
    await user.click(screen.getByRole("tab", { name: /Definitions/ }));
    expect(await screen.findByText("Your role on this namespace is still loading.", {}, WAIT)).toBeVisible();
    expect(listDefinitions).not.toHaveBeenCalled();
    expect(listDefinitionDisputes).not.toHaveBeenCalled();
    cleanup();
    // The next visit asks for no tab: the pick above stays in the address otherwise.
    window.history.replaceState(null, "", QUEUE);

    // A reader below admin reads the names that differ, and sees what the list needs.
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    expect(listDefinitionDisputes).not.toHaveBeenCalled();
    await user.click(screen.getByRole("tab", { name: /Definitions/ }));
    expect(await screen.findByText(none, {}, WAIT)).toBeVisible();
    expect(await screen.findByText("Needs admin on ns-a. An admin of it can grant that.", {}, WAIT)).toBeVisible();
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listDefinitionDisputes).mock.calls[0][0]).toEqual({ org: ORG, namespace: "ns-a" });
    expect(listDefinitions).not.toHaveBeenCalled();
    cleanup();
    window.history.replaceState(null, "", QUEUE);
    vi.mocked(listDefinitionDisputes).mockClear();

    seed("ns-a", "admin");
    render(<ReviewQueue />);
    // Read when the tab opens, not with the page.
    await screen.findByText("value of city", {}, WAIT);
    expect(listDefinitions).not.toHaveBeenCalled();
    expect(listDefinitionDisputes).not.toHaveBeenCalled();
    await user.click(screen.getByRole("tab", { name: /Definitions/ }));
    expect(await screen.findByText("No shared definitions", {}, WAIT)).toBeInTheDocument();
    expect(await screen.findByText(none, {}, WAIT)).toBeVisible();
    expect(listDefinitions).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listDefinitions).mock.calls[0][0]).toEqual({ org: ORG, namespace: "ns-a" });
    expect(listDefinitionDisputes).toHaveBeenCalledTimes(1);
  });

  it("opens the Curator tab from its address", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listProposals).mockResolvedValue({ proposals: [], total: 0 });
    vi.mocked(curatorStatus).mockClear();
    vi.mocked(curatorStatus).mockResolvedValue({
      proposals: { pending: 2, oldest_days: 3, filed_7d: 2, decided_7d: 0 },
    });
    onTestFinished(() => {
      vi.mocked(curatorStatus).mockImplementation(async () => ({}));
    });
    window.history.replaceState(null, "", `${QUEUE}?tab=curator`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    selected(/Curator/);
    expect(screen.getByRole("button", { name: "Browse" })).toHaveAttribute("aria-pressed", "true");
    // Read when the tab opens, for the namespace on screen.
    await userEvent.click(await screen.findByRole("button", { name: "Proposals (2)" }));
    expect(await screen.findByRole("region", { name: "Proposals" }, WAIT)).toBeInTheDocument();
    expect(curatorStatus).toHaveBeenCalledTimes(1);
    expect(vi.mocked(curatorStatus).mock.calls[0][0]).toEqual({ org: ORG, namespace: "ns-a" });
    // Its proposals card leads to the Proposals tab.
    await userEvent.click(screen.getByRole("button", { name: "Open Proposals" }));
    await waitFor(() => selected(/Proposals/), WAIT);
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("proposals");
  });

  // Fails when a role that cannot read the report gets a tab that only refuses, or a link
  // to it lands elsewhere with nothing said.
  it("shows Curator to an admin, read when it opens", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(curatorStatus).mockClear();
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Browse" }));
    expect(screen.queryByRole("tab", { name: /Curator/ })).toBeNull();
    cleanup();
    // A link still opens it, with what it needs.
    window.history.replaceState(null, "", `${QUEUE}?tab=curator`);
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    expect(await screen.findByText("Needs admin on ns-a. An admin of it can grant that.", {}, WAIT)).toBeVisible();
    expect(curatorStatus).not.toHaveBeenCalled();
    cleanup();
    // The next visit asks for no tab: the pick above stays in the address otherwise.
    window.history.replaceState(null, "", QUEUE);

    seed("ns-a", "admin");
    render(<ReviewQueue />);
    // Read when the tab opens, not with the page.
    await screen.findByText("value of city", {}, WAIT);
    expect(curatorStatus).not.toHaveBeenCalled();
    await openBrowse(/Curator/);
    await waitFor(() => expect(curatorStatus).toHaveBeenCalledTimes(1), WAIT);
  });

  it("explains both peer review and when an author can publish a skill", async () => {
    window.history.replaceState(null, "", `${QUEUE}?tab=skills`);
    vi.mocked(readReviewWork).mockResolvedValue(counted({ skill_draft: 1 }));
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    expect(
      await screen.findByText(
        /You can approve another writer.*publish your own draft after an admin approves/i,
        {},
        WAIT,
      ),
    ).toBeVisible();
    expect(screen.queryByText("An admin of ns-a decides these.")).toBeNull();
  });

  /** A skill of ns-a whose draft waits, as an administrator of the namespace lists it. */
  const waiting = (name: string): SkillRow => ({
    namespace: "ns-a",
    name,
    kind: "team",
    description: "",
    state: "published",
    published_revision: 1,
    latest_revision: 2,
    open_draft: { revision: 2, content_sha256: "d".repeat(64), author: "human:bob", saved_at: "2026-01-02 03:04:05" },
  });

  // Fails if `?tab=skills` opens another tab, if the tab sits anywhere but right after
  // Proposals, or if the drafts are read with the page instead of when the tab opens.
  it("opens the Skills tab from its address", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listSkillDrafts).mockClear();
    vi.mocked(listSkillDrafts).mockResolvedValue({ skills: [waiting("deploy-notes")], total: 1, next_cursor: "" });
    onTestFinished(() => {
      vi.mocked(listSkillDrafts).mockImplementation(async () => ({ skills: [], total: 0, next_cursor: "" }));
    });
    window.history.replaceState(null, "", `${QUEUE}?tab=skills`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    selected(/Skills/);
    const tabs = screen.getAllByRole("tab").map((t) => t.textContent);
    expect(tabs.indexOf("Skills")).toBe(tabs.indexOf("Proposals") + 1);
    // Read when the tab opens, for the namespace on screen.
    expect(await screen.findByRole("link", { name: "deploy-notes" }, WAIT)).toBeInTheDocument();
    expect(listSkillDrafts).toHaveBeenCalledTimes(1);
    expect(vi.mocked(listSkillDrafts).mock.calls[0][0]).toEqual({ org: ORG, namespace: "ns-a" });
    cleanup();

    // A visit that asks for no tab reads no draft until the tab is picked.
    window.history.replaceState(null, "", QUEUE);
    vi.mocked(listSkillDrafts).mockClear();
    render(<ReviewQueue />);
    await screen.findByText("No conflicts", {}, WAIT);
    expect(listSkillDrafts).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("tab", { name: /Skills/ }));
    await waitFor(() => expect(listSkillDrafts).toHaveBeenCalledTimes(1), WAIT);
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("skills");
  });

  it("offers no suggestion on a sensitive conflict", async () => {
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [{ ...conflict("vault"), sensitivity: "high" }],
      next_before_version: null,
    });
    seed("ns-a");
    render(<ReviewQueue />);
    await screen.findByText("Sensitive: read it by key in Memories", {}, WAIT);
    expect(screen.queryByRole("button", { name: "Suggest a decision" })).toBeNull();
  });

  it("says a conflict settled meanwhile is no longer open", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(proposeRevision).mockResolvedValue({ found: false, suggestions: [] });
    seed("ns-a");
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Suggest a decision" }));
    expect(await screen.findByText("This conflict is no longer open.")).toBeInTheDocument();
  });

  it("shows no proposal of the namespace left after a switch", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(listProposals).mockResolvedValueOnce({ proposals: [proposal], total: 1 });
    seed("ns-a", "writer");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await user.click(await screen.findByRole("tab", { name: /Proposals/ }, WAIT));
    expect(await screen.findByText("Tuesdays")).toBeInTheDocument();
    seed("ns-b", "writer");
    // At once: the keyed panel starts empty, before any read or tab reset lands.
    expect(screen.queryByText("Tuesdays")).toBeNull();
    // Then let the switch settle: the page is back on Conflicts.
    await waitFor(
      () => expect(screen.getByRole("tab", { name: /Conflicts/ })).toHaveAttribute("aria-selected", "true"),
      WAIT,
    );
  });

  it("reads proposals each time the tab opens", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(listProposals).mockResolvedValueOnce({ proposals: [proposal], total: 1 });
    seed("ns-a", "writer");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await user.click(await screen.findByRole("tab", { name: /Proposals/ }, WAIT));
    expect(await screen.findByText("Tuesdays")).toBeInTheDocument();
    expect(listProposals).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("tab", { name: /Conflicts/ }));
    await user.click(screen.getByRole("tab", { name: /Proposals/ }));
    // A writer outside its own namespace opens on every proposal, as the tab counts them.
    expect(await screen.findByText("No proposals")).toBeInTheDocument();
    expect(listProposals).toHaveBeenCalledTimes(2);
  });

  it.each(["before", "after"])("discards a suggestion answered %s a change of peer", async (when) => {
    const [a, b] = pairOf("a", "b", 8);
    const [, c] = pairOf("a", "c", 5);
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [{ ...a, conflict_with: [b.memory_id, c.memory_id] }, b, c],
      next_before_version: null,
    });
    let answer: () => void = () => {};
    vi.mocked(proposeRevision).mockImplementationOnce(
      () =>
        new Promise((done) => {
          answer = () => done({ found: true, suggestions: [{ decision: "contract", rationale: "B is pinned." }] });
        }),
    );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Suggest a decision" }, WAIT));
    if (when === "before") {
      await act(async () => answer());
      expect(screen.getByText(/B is pinned/)).toBeVisible();
    }
    await user.click(screen.getByRole("button", { name: "a and c" }));
    if (when === "after") await act(async () => answer());
    expect(screen.getByText("value of c")).toBeVisible();
    expect(screen.queryByText(/B is pinned/)).toBeNull();
    expect(screen.getByRole("button", { name: "Suggest a decision" })).toBeEnabled();
  });

  it("suggests a decision over every peer, in the words of the buttons", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(proposeRevision).mockResolvedValue({
      found: true,
      suggestions: [{ decision: "contract", rationale: "a peer is pinned" }],
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Suggest a decision" }));
    expect(await within(await screen.findByRole("status")).findByText("Drop A")).toBeInTheDocument();
    expect(screen.getByText(/a peer is pinned/)).toBeInTheDocument();
    // The reasons name this memory, A, in their own words: no note on what "target" means.
    expect(screen.queryByText(/Target/)).toBeNull();
    expect(vi.mocked(proposeRevision).mock.calls[0][2]).toBeUndefined();
    // The link that was pressed is gone: the answer holds the focus.
    expect(screen.getByRole("status")).toHaveFocus();
    expect(resolveConflict).not.toHaveBeenCalled();
  });

  it("shows a high conflict as sensitive, not as an empty value", async () => {
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [{ ...conflict("vault"), value: null, sensitivity: "high" }],
      next_before_version: null,
    });
    seed("ns-a");
    render(<ReviewQueue />);
    expect(await screen.findByText("Sensitive: read it by key in Memories", {}, WAIT)).toBeTruthy();
  });

  it("drops a post-decision reload that lands after a namespace switch", async () => {
    let finishStale: (v: { rows: ConflictRow[]; next_before_version: null }) => void = () => {};
    vi.mocked(listConflicts).mockImplementation(async (id) => {
      if (id.namespace === "ns-b") return { rows: [conflict("b/key")], next_before_version: null };
      // ns-a: the first read shows one conflict with more past it; the reload after
      // deciding it hangs.
      if (vi.mocked(listConflicts).mock.calls.filter(([c]) => c.namespace === "ns-a").length === 1) {
        return { rows: [conflict("a/key")], next_before_version: 7 };
      }
      return new Promise((resolve) => {
        finishStale = resolve;
      });
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/key", {}, WAIT);

    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(resolveConflict).toHaveBeenCalled(), WAIT);
    await waitFor(
      () => expect(vi.mocked(listConflicts).mock.calls.filter(([c]) => c.namespace === "ns-a").length).toBe(2),
      WAIT,
    );

    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    await act(async () => {
      finishStale({ rows: [conflict("a/stale")], next_before_version: null });
    });
    expect(screen.queryByText("value of a/stale")).toBeNull();
    expect(screen.getByText("value of b/key")).toBeTruthy();
  });

  it("a decision answered after a namespace switch leaves the new namespace's queue alone", async () => {
    const sameKey = pairOf("a/key", "a/other", 3).map((r) => ({ ...r, memory_key: "a/key" }));
    vi.mocked(listConflicts).mockImplementation(async (id) =>
      id.namespace === "ns-b"
        ? { rows: [conflict("b/key")], next_before_version: null }
        : { rows: [...sameKey, conflict("a/next")], next_before_version: null },
    );
    // Each namespace has its own count: a stale decision would take one off B's.
    vi.mocked(countReview).mockImplementation(async (id: { namespace: string }) => ({
      total: id.namespace === "ns-b" ? 5 : 3,
      open_conflicts: id.namespace === "ns-b" ? 5 : 2,
    }));
    onTestFinished(() => {
      vi.mocked(countReview).mockImplementation(async () => ({ total: 0 }));
    });
    let answer: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/key", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    await screen.findByText(/Conflict 1 of 5/, {}, WAIT);
    // A's decision is still out, but B's queue is free to decide.
    expect(screen.getByRole("button", { name: /Keep A/ })).toBeEnabled();
    toast.mockClear();
    await act(async () => answer({ resolved: true, affected_memory_ids: ["id-a/key", "id-a/other"] }));
    expect(toast).not.toHaveBeenCalled();
    expect(screen.getByText("value of b/key")).toBeTruthy();
    expect(screen.queryByText("value of a/next")).toBeNull();
    expect(screen.getByText(/Conflict 1 of 5/)).toBeInTheDocument();
  });

  it("opens the original side A after swapping the same pair in another namespace", async () => {
    const source = pairOf("first", "second", 7);
    vi.mocked(listConflicts).mockImplementation(async (id) => ({
      rows: id.namespace === "ns-b" ? source.map((r) => ({ ...r, value: "copy of " + r.memory_key })) : source,
      next_before_version: null,
    }));
    vi.mocked(resolveConflict).mockResolvedValue({
      resolved: true,
      affected_memory_ids: source.map((r) => r.memory_id),
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Swap A and B" }, WAIT));
    expect(screen.getByText("A · this memory").parentElement).toHaveTextContent("value of second");
    seed("ns-b", "admin");
    await screen.findByText("copy of first", {}, WAIT);
    await user.click(screen.getByRole("button", { name: "Keep A" }));
    expect(resolveConflict).toHaveBeenCalledWith(expect.objectContaining({ namespace: "ns-b" }), "id-first", "revise", {
      peer_id: "id-second",
    });
  });

  it("keeps a restored namespace's conflicts when the source answers with the same memory ids", async () => {
    const source = pairOf("first", "second", 7);
    const copy = source.map((r) => ({ ...r, version: r.version + 1, value: "copy of " + r.memory_key }));
    vi.mocked(listConflicts).mockImplementation(async (id) => ({
      rows: id.namespace === "ns-b" ? copy : source,
      next_before_version: null,
    }));
    let resolve: (v: { resolved: boolean; affected_memory_ids: string[]; total: number }) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((done) => (resolve = done)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Keep A" }, WAIT));
    seed("ns-b", "admin");
    await screen.findByText("copy of first", {}, WAIT);
    await act(async () => resolve({ resolved: true, affected_memory_ids: source.map((r) => r.memory_id), total: 0 }));
    expect(screen.getByText("copy of first")).toBeVisible();
    expect(screen.getByText("copy of second")).toBeVisible();
    seed("ns-a", "admin");
    await screen.findByText("No conflicts", {}, WAIT);
    seed("ns-b", "admin");
    expect(await screen.findByText("copy of first", {}, WAIT)).toBeVisible();
    expect(screen.getByText("copy of second")).toBeVisible();
  });

  it("an answer from the namespace left frees none of the new queue's controls while its own decision is out", async () => {
    vi.mocked(listConflicts).mockImplementation(async (id) =>
      id.namespace === "ns-b"
        ? { rows: [conflict("b/key")], next_before_version: null }
        : { rows: [conflict("a/key")], next_before_version: null },
    );
    let answerA: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    const sent = vi.mocked(resolveConflict).mock.calls.length;
    vi.mocked(resolveConflict)
      .mockImplementationOnce(() => new Promise((r) => (answerA = r)))
      .mockImplementationOnce(() => new Promise(() => {}));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/key", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Drop A/ }));
    expect(screen.getByRole("button", { name: /Keep A/ })).toBeDisabled();
    await act(async () => answerA({ resolved: true, affected_memory_ids: [] }));
    // B's decision is still out: its buttons stay held, so it cannot be sent twice.
    expect(screen.getByRole("button", { name: /Keep A/ })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    expect(vi.mocked(resolveConflict).mock.calls.length - sent).toBe(2);
  });

  it("an answer from an earlier visit to this namespace frees none of its controls after a switch away and back", async () => {
    vi.mocked(listConflicts).mockImplementation(async (id) =>
      id.namespace === "ns-b"
        ? { rows: [conflict("b/key")], next_before_version: null }
        : { rows: [conflict("a/x"), conflict("a/y")], next_before_version: null },
    );
    let answerFirst: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    vi.mocked(resolveConflict)
      .mockImplementationOnce(() => new Promise((r) => (answerFirst = r)))
      .mockImplementationOnce(() => new Promise(() => {}));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    seed("ns-a", "admin");
    await screen.findByText("value of a/x", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Drop A/ }));
    expect(screen.getByRole("button", { name: /Keep A/ })).toBeDisabled();
    await act(async () => answerFirst({ resolved: true, affected_memory_ids: [] }));
    expect(screen.getByRole("button", { name: /Keep A/ })).toBeDisabled();
  });

  it("a conflict decided on an earlier visit leaves the queue read again on the return", async () => {
    vi.mocked(listConflicts).mockImplementation(async (id) =>
      id.namespace === "ns-b"
        ? { rows: [conflict("b/key")], next_before_version: null }
        : { rows: [conflict("a/x"), conflict("a/y")], next_before_version: null },
    );
    let answerFirst: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (answerFirst = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    seed("ns-a", "admin");
    // The queue read again still lists a/x: its decision has not answered yet.
    await screen.findByText("value of a/x", {}, WAIT);
    await act(async () => answerFirst({ resolved: true, affected_memory_ids: [] }));
    const table = screen.getByRole("table", { name: "Conflicts" });
    await waitFor(() => expect(within(table).queryByRole("button", { name: "a/x" })).toBeNull(), WAIT);
    expect(within(table).getByRole("button", { name: "a/y" })).toBeInTheDocument();
  });

  it("a decision from an earlier visit leaves the conflict open now where it is", async () => {
    vi.mocked(listConflicts).mockImplementation(async (id) =>
      id.namespace === "ns-b"
        ? { rows: [conflict("b/key")], next_before_version: null }
        : { rows: [conflict("a/x"), conflict("a/y"), conflict("a/z")], next_before_version: null },
    );
    let answerFirst: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (answerFirst = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    seed("ns-a", "admin");
    await screen.findByText("value of a/x", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    await userEvent.click(within(table).getByRole("button", { name: "a/y" }));
    expect(screen.getByText("value of a/y")).toBeInTheDocument();
    await act(async () => answerFirst({ resolved: true, affected_memory_ids: [] }));
    await waitFor(() => expect(within(table).queryByRole("button", { name: "a/x" })).toBeNull(), WAIT);
    expect(within(table).getByRole("button", { name: "a/y" })).toHaveAttribute("aria-current", "true");
    expect(screen.getByText("value of a/y")).toBeInTheDocument();
  });

  it.each(["absent", "visible", "changed", "focus moved"])(
    "retains a draft only for the same comparison when a late reply names a peer now %s",
    async (state) => {
      let reads = 0;
      let release: () => void = () => {};
      const pending = new Promise<void>((done) => (release = done));
      vi.mocked(listConflicts).mockImplementation(async (id) => {
        if (id.namespace === "ns-b") return { rows: [conflict("other")], next_before_version: null };
        if (++reads === 1) return { rows: pairOf("a", "b", 8).slice(0, 1), next_before_version: 9 };
        if (state === "focus moved" && reads > 2) await pending;
        const selected = pairOf("d", "e", state === "changed" && reads > 2 ? 10 : 4);
        const extra = state === "absent" ? [] : pairOf("b", "c", 7);
        return { rows: [conflict("other-row"), ...extra, ...selected], next_before_version: null };
      });
      let answer: () => void = () => {};
      vi.mocked(resolveConflict).mockImplementationOnce(
        () =>
          new Promise((done) => {
            answer = () => done({ resolved: true, affected_memory_ids: ["id-a", "id-b"] });
          }),
      );
      seed("ns-a", "admin");
      render(<ReviewQueue />);
      const user = userEvent.setup();
      await user.click(await screen.findByRole("button", { name: "Allow all" }, WAIT));
      seed("ns-b", "admin");
      await screen.findByText("value of other", {}, WAIT);
      seed("ns-a", "admin");
      await user.click(await screen.findByRole("button", { name: "d and e" }, WAIT));
      const reason = () => screen.getByRole("textbox", { name: "Reason for the decision" });
      await user.type(reason(), "only for these versions");
      (reason() as HTMLTextAreaElement).setSelectionRange(5, 8, "backward");
      await act(async () => answer());
      const exceptions = screen.getByRole("button", { name: "Exceptions" });
      if (state === "focus moved") {
        exceptions.focus();
        await act(async () => release());
      }
      const draft = await screen.findByRole("button", { name: "d and e" }, WAIT);
      if (state !== "changed") expect(draft).toHaveAttribute("aria-current", "true");
      expect(reason()).toHaveValue(state === "changed" ? "" : "only for these versions");
      if (state === "focus moved") expect(exceptions).toHaveFocus();
      else if (state === "changed") expect(screen.getByRole("region", { name: "Compare memories" })).toHaveFocus();
      else {
        expect(reason()).toHaveFocus();
        expect(reason()).toMatchObject({ selectionStart: 5, selectionEnd: 8, selectionDirection: "backward" });
      }
      if (state === "absent") expect(reads).toBe(2);
    },
  );

  it.each(["a", "d"])("only sends the reason for %s when a late answer moves the selection", async (selected) => {
    vi.mocked(listConflicts).mockImplementation(async (id) => ({
      rows: id.namespace === "ns-b" ? [conflict("other")] : [...pairOf("a", "b", 8), ...pairOf("d", "e", 4)],
      next_before_version: null,
    }));
    let finish: () => void = () => {};
    vi.mocked(resolveConflict)
      .mockResolvedValue({ resolved: true, affected_memory_ids: ["id-d", "id-e"], total: 0 })
      .mockImplementationOnce(
        () =>
          new Promise((done) => {
            finish = () => done({ resolved: true, affected_memory_ids: ["id-a", "id-b"], total: 1 });
          }),
      );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Keep A" }, WAIT));
    seed("ns-b", "admin");
    await screen.findByText("value of other", {}, WAIT);
    seed("ns-a", "admin");
    await screen.findByText("value of a", {}, WAIT);
    if (selected === "d") await user.click(screen.getByRole("button", { name: "d and e" }));
    const field = () => screen.getByRole("textbox", { name: "Reason for the decision" });
    await user.type(field(), "draft for " + selected);
    await act(async () => finish());
    await screen.findByText("value of d", {}, WAIT);
    expect(field()).toHaveValue(selected === "d" ? "draft for d" : "");
    await user.click(screen.getByRole("button", { name: "Keep A" }));
    expect(resolveConflict).toHaveBeenLastCalledWith(expect.anything(), "id-d", "revise", {
      peer_id: "id-e",
      ...(selected === "d" && { reason: "draft for d" }),
    });
  });

  it("dismisses a delete when a delayed decision removes the comparison", async () => {
    vi.mocked(listConflicts).mockImplementation(async (id) => ({
      rows: id.namespace === "ns-b" ? [conflict("other")] : [...pairOf("a", "b", 8), ...pairOf("d", "e", 4)],
      next_before_version: null,
    }));
    let finish: () => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(
      () =>
        new Promise((done) => {
          finish = () => done({ resolved: true, affected_memory_ids: ["id-a", "id-b"], total: 1 });
        }),
    );
    let confirm: (yes: boolean) => void = () => {};
    confirmAction.mockImplementationOnce(() => new Promise<boolean>((r) => (confirm = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Keep A" }, WAIT));
    seed("ns-b", "admin");
    await screen.findByText("value of other", {}, WAIT);
    seed("ns-a", "admin");
    await user.click(await screen.findByRole("button", { name: "Drop A" }, WAIT));
    const signal = confirmAction.mock.calls[0][0].signal;
    await act(async () => finish());
    await screen.findByText("value of d", {}, WAIT);
    await act(async () => confirm(true));
    expect(resolveConflict).toHaveBeenCalledTimes(1);
    expect(signal?.aborted).toBe(true);
  });

  it("dismisses an all-conflicts confirmation when the next page proves a pair", async () => {
    const [a, b] = pairOf("a", "b", 30);
    let load: () => void = () => {};
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: [a], next_before_version: 31 })
      .mockImplementationOnce(
        () =>
          new Promise((done) => {
            load = () => done({ rows: [b], next_before_version: null });
          }),
      );
    let confirm: (yes: boolean) => void = () => {};
    confirmAction.mockImplementationOnce(() => new Promise<boolean>((r) => (confirm = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Load more" }, WAIT));
    await user.click(screen.getByRole("button", { name: "Keep A in all conflicts" }));
    const signal = confirmAction.mock.calls[0][0].signal;
    await act(async () => load());
    await screen.findByRole("button", { name: "Keep A" }, WAIT);
    await act(async () => confirm(true));
    expect(resolveConflict).not.toHaveBeenCalled();
    expect(signal?.aborted).toBe(true);
  });

  it("keeps the reason with its target and the scope that was on screen", async () => {
    const pair = pairOf("a", "b", 8);
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: [pair[0]], next_before_version: 9 })
      .mockResolvedValueOnce({ rows: [pair[1]], next_before_version: null });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    const field = () => screen.getByRole("textbox", { name: "Reason for the decision" });
    await screen.findByText("value of a", {}, WAIT);
    await user.type(field(), "all peers");
    await user.click(screen.getByRole("button", { name: "Load more" }));
    const swap = await screen.findByRole("button", { name: "Swap A and B" }, WAIT);
    expect(field()).toHaveValue("");
    await user.type(field(), "keep a over b");
    await user.click(swap);
    expect(field()).toHaveValue("");
  });

  it("refreshes the tab count when the peer loads before a decision answers", async () => {
    const pair = pairOf("a", "b", 8);
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: [pair[0]], next_before_version: 9 })
      .mockResolvedValueOnce({ rows: [pair[1]], next_before_version: null })
      .mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(readReviewWork)
      .mockResolvedValueOnce(counted({ conflict: 1 }))
      .mockResolvedValue(counted({}));
    let answer: () => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(
      () =>
        new Promise((done) => {
          answer = () => done({ resolved: true, affected_memory_ids: ["id-a", "id-b"], total: 0 });
        }),
    );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    const tab = () => screen.getByRole("tab", { name: /Conflicts/ });
    await waitFor(() => expect(tab().textContent).toBe("Conflicts1"), WAIT);
    await user.click(screen.getByRole("button", { name: "Allow all" }));
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("button", { name: "a and b" }, WAIT);
    await act(async () => answer());
    expect(await screen.findByText("No conflicts", {}, WAIT)).toBeVisible();
    expect(tab().textContent).toBe("Conflicts");
    expect(readReviewWork).toHaveBeenCalledTimes(2);
  });

  it("a conflict decided while the queue is read again stays out of the read's answer", async () => {
    let reread: (v: { rows: ConflictRow[]; next_before_version: null }) => void = () => {};
    let aReads = 0;
    vi.mocked(listConflicts).mockImplementation(async (id) => {
      if (id.namespace === "ns-b") return { rows: [conflict("b/key")], next_before_version: null };
      aReads += 1;
      if (aReads === 1) return { rows: [conflict("a/x"), conflict("a/y")], next_before_version: null };
      return new Promise((r) => (reread = r));
    });
    let answerFirst: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (answerFirst = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    seed("ns-a", "admin");
    await waitFor(() => expect(aReads).toBe(2), WAIT);
    await act(async () => answerFirst({ resolved: true, affected_memory_ids: [] }));
    // The server read its queue before the decision was visible: it still lists a/x.
    await act(async () => reread({ rows: [conflict("a/x"), conflict("a/y")], next_before_version: null }));
    const table = await screen.findByRole("table", { name: "Conflicts" });
    await waitFor(() => expect(within(table).getByRole("button", { name: "a/y" })).toBeInTheDocument(), WAIT);
    expect(within(table).queryByRole("button", { name: "a/x" })).toBeNull();
  });

  it.each([
    ["visible", "a"],
    ["reading", "a"],
    ["visible", "b"],
    ["reading", "b"],
  ])(
    "keeps a newer pair when an earlier visit answers while the queue is %s and the new pair includes %s",
    async (stage, member) => {
      // A was on screen. B was still on the next page for the wider decision.
      const scoped = member === "a";
      let visits = 0;
      let finish: () => void = () => {};
      const pending = new Promise<void>((r) => (finish = r));
      vi.mocked(listConflicts).mockImplementation(async (id) => {
        if (id.namespace === "ns-b") return { rows: [conflict("other")], next_before_version: null };
        if (++visits === 1) {
          const pair = pairOf("a", "b", 1);
          return { rows: scoped ? pair : pair.slice(0, 1), next_before_version: scoped ? null : 2 };
        }
        if (stage === "reading" && visits === 2) await pending;
        return { rows: pairOf(member, "c", 3), next_before_version: null };
      });
      let answer: () => void = () => {};
      vi.mocked(resolveConflict).mockImplementationOnce(
        () =>
          new Promise((r) => {
            answer = () => r({ resolved: true, affected_memory_ids: ["id-a", "id-b"], total: 0 });
          }),
      );
      seed("ns-a", "admin");
      render(<ReviewQueue />);
      await userEvent.click(await screen.findByRole("button", { name: scoped ? "Keep A" : "Allow all" }, WAIT));
      seed("ns-b", "admin");
      await screen.findByText("value of other", {}, WAIT);
      seed("ns-a", "admin");
      await waitFor(() => expect(visits).toBe(2), WAIT);
      if (stage === "visible") await screen.findByText("value of c", {}, WAIT);
      await act(async () => answer());
      await act(async () => finish());
      expect(await screen.findByRole("button", { name: `${member} and c` }, WAIT)).toBeVisible();
      seed("ns-b", "admin");
      await screen.findByText("value of other", {}, WAIT);
      seed("ns-a", "admin");
      expect(await screen.findByRole("button", { name: `${member} and c` }, WAIT)).toBeVisible();
    },
  );

  it("offers a decided conflict again once a later write flags it at a newer version", async () => {
    let reads = 0;
    vi.mocked(listConflicts).mockImplementation(async () => {
      reads += 1;
      return reads === 1
        ? { rows: [conflict("a/x"), conflict("a/y")], next_before_version: null }
        : { rows: [{ ...conflict("a/x"), version: 2 }, conflict("a/y")], next_before_version: null };
    });
    vi.mocked(resolveConflict).mockResolvedValueOnce({ resolved: true, affected_memory_ids: [] });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    const table = screen.getByRole("table", { name: "Conflicts" });
    await waitFor(() => expect(within(table).queryByRole("button", { name: "a/x" })).toBeNull(), WAIT);
    // A switch away and back reads the queue again: a/x is back at v2, a new conflict.
    seed("ns-b", "admin");
    seed("ns-a", "admin");
    await waitFor(
      () =>
        expect(
          within(screen.getByRole("table", { name: "Conflicts" })).getByRole("button", { name: "a/x" }),
        ).toBeInTheDocument(),
      WAIT,
    );
  });

  it.each(["pair cleared", "unrelated validation"])("handles a refused Allow both (%s)", async (cause) => {
    const cleared = cause === "pair cleared";
    const pair = pairOf("a", "b", 3);
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: pair, next_before_version: null })
      .mockResolvedValue({ rows: [], next_before_version: null });
    const failure = new ApiError({
      status: 422,
      code: "VALIDATION_FAILED",
      message: cleared
        ? "memory_id names no live namespace-wide definition: a row of type definition under a definition/ key"
        : "the two memory keys are longer than the allowlist can index",
    });
    vi.mocked(resolveConflict).mockRejectedValueOnce(failure);
    toast.mockClear();
    toastError.mockClear();
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Allow both" }, WAIT));
    expect(resolveConflict).toHaveBeenCalledExactlyOnceWith(expect.anything(), "id-a", "allow", { peer_id: "id-b" });
    if (cleared) {
      await waitFor(() => expect(listConflicts).toHaveBeenCalledTimes(2), WAIT);
      expect(vi.mocked(listConflicts).mock.calls[1][1]).toMatchObject({ fresh: true });
      expect(await screen.findByText("No conflicts", {}, WAIT)).toBeVisible();
      expect(screen.queryByRole("button", { name: "Allow both" })).toBeNull();
      expect(toast).toHaveBeenCalledWith(expect.stringMatching(/could not be resolved/), "error");
      expect(toastError).not.toHaveBeenCalled();
    } else {
      expect(toastError).toHaveBeenCalledWith("Couldn't resolve the conflict", failure);
      expect(listConflicts).toHaveBeenCalledTimes(1);
      expect(screen.getByRole("button", { name: "Allow both" })).toBeEnabled();
    }
    expect(toast).not.toHaveBeenCalledWith(expect.anything(), "ok");
  });

  it("a resolve that resolves nothing keeps the row and reads the queue again", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("a/x")], next_before_version: null });
    vi.mocked(resolveConflict).mockResolvedValueOnce({ resolved: false, affected_memory_ids: [] });
    toast.mockClear();
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    const before = vi.mocked(listConflicts).mock.calls.length;
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(vi.mocked(listConflicts).mock.calls.length).toBeGreaterThan(before), WAIT);
    expect(screen.getByText("value of a/x")).toBeInTheDocument();
    // Said as not resolved, never as "Resolved".
    expect(toast).toHaveBeenCalledWith(expect.stringMatching(/could not be resolved/), "error");
    expect(toast).not.toHaveBeenCalledWith(expect.anything(), "ok");
  });

  it.each(["Allow all", "Keep A in all conflicts", "Drop A"])(
    "cancels the manual confirmation for %s on unmount",
    async (action) => {
      vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("a")], next_before_version: null });
      let finish: (yes: boolean) => void = () => {};
      confirmAction.mockImplementationOnce(() => new Promise<boolean>((r) => (finish = r)));
      vi.mocked(resolveConflict).mockReset();
      seed("ns-a", "admin");
      const view = render(<ReviewQueue />);
      await userEvent.click(await screen.findByRole("button", { name: action }, WAIT));
      const signal = confirmAction.mock.calls.at(-1)?.[0].signal;
      view.unmount();
      await act(async () => finish(true));
      expect(resolveConflict).not.toHaveBeenCalled();
      expect(signal?.aborted).toBe(true);
    },
  );

  it("Drop A deletes memory A only once the person confirms, naming the memory that stays", async () => {
    vi.mocked(listConflicts).mockResolvedValue({
      rows: pairOf("cache.ttl", "cache.ttl.v2", 1),
      next_before_version: null,
    });
    vi.mocked(resolveConflict).mockResolvedValue({
      resolved: true,
      affected_memory_ids: ["id-cache.ttl", "id-cache.ttl.v2"],
    });
    toast.mockClear();
    confirmAction.mockResolvedValueOnce(false);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of cache.ttl", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Drop A/ }));
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Delete cache.ttl?",
      message:
        "cache.ttl.v2 stays. Memories → Recently deleted can restore cache.ttl for 14 days. It comes back active, unless a memory then in conflict still names it.",
      confirmLabel: "Delete",
      danger: true,
      signal: expect.any(AbortSignal),
    });
    // Cancelled: nothing is sent.
    expect(resolveConflict).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: /Drop A/ }));
    await waitFor(
      () =>
        expect(resolveConflict).toHaveBeenCalledWith(expect.anything(), "id-cache.ttl", "contract", {
          peer_id: "id-cache.ttl.v2",
        }),
      WAIT,
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Deleted cache.ttl; cache.ttl.v2 stays", "ok"), WAIT);
  });

  it("names side B as its card read it by id, when the queue does not list it", async () => {
    // `conflict` names a peer no row of the page is.
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("a/x")], next_before_version: null });
    vi.mocked(resolveConflict).mockResolvedValue({
      resolved: true,
      affected_memory_ids: ["id-a/x", "peer-000000000000"],
    });
    vi.mocked(getMemoryById).mockResolvedValue({
      found: true,
      memory_id: "peer-000000000000",
      namespace: "ns-a",
      memory_key: "a/far",
      value: "the far value",
      version: 2,
      pinned: false,
      created_at: "2026-11-01T10:00:00Z",
    });
    toast.mockClear();
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("the far value", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Drop A/ }));
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message: expect.stringMatching(
          /^Memories .* restore a\/x for 14 days\. It comes back active, unless a memory then in conflict still names it\./,
        ),
      }),
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Deleted a/x; a/far stays", "ok"), WAIT);
  });

  // Fails when the key read for one conflict's side B names the memory that stays in the
  // next conflict's confirm, or when a side B is read more than once.
  it("names no memory that stays when the next conflict's side B reads nothing", async () => {
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [
        { ...conflict("a/x"), version: 2, conflict_with: ["peer-readable"] },
        { ...conflict("a/y"), conflict_with: ["peer-gone"] },
      ],
      next_before_version: null,
    });
    vi.mocked(resolveConflict)
      .mockResolvedValueOnce({ resolved: true, affected_memory_ids: ["peer-readable", "id-a/x"] })
      .mockResolvedValueOnce({ resolved: true, affected_memory_ids: ["id-a/y", "peer-gone"] });
    vi.mocked(getMemoryById).mockImplementation(async (_org, id) =>
      id === "peer-readable"
        ? {
            found: true,
            memory_id: id,
            namespace: "ns-a",
            memory_key: "a/far",
            value: "the far value",
            version: 2,
            pinned: false,
            created_at: "2026-11-01T10:00:00Z",
          }
        : {
            found: false,
            memory_id: "",
            namespace: "",
            memory_key: "",
            value: null,
            version: null,
            pinned: false,
            created_at: null,
          },
    );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("the far value", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    await screen.findByText("value of a/y", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Drop A/ }));
    expect(confirmAction).toHaveBeenLastCalledWith(
      expect.objectContaining({ message: expect.stringMatching(/^Memories → Recently deleted can restore a\/y /) }),
    );
    const reads = vi.mocked(getMemoryById).mock.calls.map(([, id]) => id);
    expect(reads.filter((id) => id === "peer-readable")).toHaveLength(1);
    expect(reads.filter((id) => id === "peer-gone")).toHaveLength(1);
  });

  it("a decision's notice counts the memories it wrote, and says 'the other memory' for one it cannot name", () => {
    expect(decidedLine("revise", "a", "b", 1)).toBe("Kept a; b retired");
    expect(decidedLine("revise", "a", "b", 2)).toBe("Kept a; 2 memories retired");
    expect(decidedLine("revise", "a", undefined, 1)).toBe("Kept a; the other memory retired");
    // A resolve that wrote no peer retired none.
    expect(decidedLine("revise", "a", "b", 0)).toBe("Kept a");
    expect(decidedLine("contract", "a", "b", 1)).toBe("Deleted a; b stays");
    expect(decidedLine("contract", "a", "b", 3)).toBe("Deleted a; 3 memories stay");
    expect(decidedLine("contract", "a", undefined, 1)).toBe("Deleted a; the other memory stays");
    // A replacement in the history may already be gone.
    expect(decidedLine("contract", "note", "successor", 0)).toBe("Deleted note");
    expect(decidedLine("allow", "a", "b", 1)).toBe("a and b both stand");
    expect(decidedLine("allow", "a", "b", 2)).toBe("a and 2 memories stand");
    expect(decidedLine("allow", "a", undefined, 1)).toBe("a and the other memory both stand");
    expect(decidedLine("allow", "note", "successor", 0)).toBe("Kept note");
  });

  it("confirms the full scope until the next page proves the two rows flag each other", async () => {
    const [a, b] = pairOf("a", "b", 30);
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: [a], next_before_version: 31 })
      .mockResolvedValueOnce({ rows: [b], next_before_version: null });
    vi.mocked(getMemoryById).mockResolvedValue({
      found: true,
      memory_id: b.memory_id,
      namespace: "ns-a",
      memory_key: b.memory_key,
      value: "read by id",
      version: 30,
      pinned: false,
      created_at: b.created_at,
    });
    vi.mocked(proposeRevision).mockResolvedValue({
      found: true,
      suggestions: [{ decision: "revise", rationale: "A is pinned." }],
    });
    vi.mocked(resolveConflict).mockResolvedValue({ resolved: true, affected_memory_ids: [a.memory_id, b.memory_id] });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await screen.findByText("read by id", {}, WAIT);
    expect(screen.getByText(/Load more to check whether B also flags A/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Suggest a decision" }));
    expect(await screen.findByText(/A is pinned/)).toBeVisible();
    expect(vi.mocked(proposeRevision).mock.calls[0][2]).toBeUndefined();
    for (const name of ["Keep A in all conflicts", "Allow all", "Drop A"]) {
      confirmAction.mockResolvedValueOnce(false);
      await user.click(screen.getByRole("button", { name }));
      expect(confirmAction).toHaveBeenLastCalledWith(
        expect.objectContaining({ message: expect.stringMatching(/all open conflicts|every memory still flagged/) }),
      );
    }
    expect(resolveConflict).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Check next page" }));
    await screen.findByText("value of b", {}, WAIT);
    expect(screen.getByRole("region", { name: "Compare memories" })).toHaveFocus();
    expect(screen.queryByRole("button", { name: "Check next page" })).toBeNull();
    expect(screen.queryByText(/A is pinned/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Suggest a decision" }));
    expect(proposeRevision).toHaveBeenLastCalledWith(expect.anything(), a.memory_id, b.memory_id);
    await user.click(screen.getByRole("button", { name: "Keep A" }));
    expect(resolveConflict).toHaveBeenCalledWith(expect.anything(), a.memory_id, "revise", { peer_id: b.memory_id });
    expect(confirmAction).toHaveBeenCalledTimes(3);
  });

  it("requires a full decision even while the other memory is still loading", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("a")], next_before_version: null });
    vi.mocked(getMemoryById).mockImplementationOnce(() => new Promise(() => {}));
    confirmAction.mockResolvedValueOnce(false);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ confirmLabel: "Keep A in all conflicts" }));
    expect(resolveConflict).not.toHaveBeenCalled();
  });

  it.each([1, null])(
    "keeps the decision to the pair on screen and finds the next conflict with a resolve count of %s",
    async (count) => {
      vi.mocked(countReview).mockResolvedValue({ total: 1, open_conflicts: 1 });
      vi.mocked(listConflicts)
        .mockResolvedValueOnce({ rows: pairOf("a", "b", 3), next_before_version: null })
        .mockResolvedValue({ rows: [{ ...conflict("c"), conflict_with: ["id-a"] }], next_before_version: null });
      vi.mocked(resolveConflict).mockResolvedValue({
        resolved: true,
        affected_memory_ids: ["id-b", "id-a"],
        open_conflicts: count,
        total: count,
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await screen.findByText("value of a", {}, WAIT);
      await user.type(screen.getByRole("textbox", { name: "Reason for the decision" }), "recent policy");
      await user.click(screen.getByRole("button", { name: "Keep A" }));
      expect(resolveConflict).toHaveBeenCalledWith(expect.anything(), "id-a", "revise", {
        peer_id: "id-b",
        reason: "recent policy",
      });
      expect(listConflicts).toHaveBeenCalledTimes(2);
      expect(await screen.findByText("value of c", {}, WAIT)).toBeVisible();
    },
  );

  it.each([
    ["Allow all", "Kept a"],
    ["Drop A", "Deleted a"],
  ])("reports only the changed memory when %s affects no peer", async (action, notice) => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("a")], next_before_version: null });
    vi.mocked(getMemoryById).mockResolvedValue({
      found: true,
      memory_id: "peer-000000000000",
      namespace: "ns-a",
      memory_key: "retired",
      value: "a former claim",
      version: 3,
      pinned: false,
      created_at: "2026-11-01T10:00:00Z",
    });
    vi.mocked(resolveConflict).mockResolvedValue({ resolved: true, affected_memory_ids: ["id-a"], total: 0 });
    toast.mockClear();
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("a former claim", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: action }));
    expect(confirmAction).not.toHaveBeenCalledWith(
      expect.objectContaining({
        message: expect.stringMatching(/retired stays|other memories stay|keeps a and the other memories/),
      }),
    );
    expect(toast).toHaveBeenCalledWith(notice, "ok");
  });

  it("never calls the first settled reference the memory that was retired", async () => {
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [{ ...conflict("a"), conflict_with: ["settled", "open"] }],
      next_before_version: null,
    });
    vi.mocked(getMemoryById).mockResolvedValue({
      found: true,
      memory_id: "settled",
      namespace: "ns-a",
      memory_key: "earlier",
      value: "already settled",
      version: 2,
      pinned: false,
      created_at: "2026-11-01T10:00:00Z",
    });
    vi.mocked(resolveConflict).mockResolvedValue({ resolved: true, affected_memory_ids: ["open", "id-a"] });
    toast.mockClear();
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("already settled", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Keep A in all conflicts" }));
    expect(toast).toHaveBeenCalledWith("Kept a; the other memory retired", "ok");
  });

  it("Keep A and Allow both send at once, and each notice says what the decision did", async () => {
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [...pairOf("region", "region.v2", 3), ...pairOf("window", "window.v2", 1)],
      next_before_version: null,
    });
    vi.mocked(resolveConflict)
      .mockResolvedValueOnce({ resolved: true, affected_memory_ids: ["id-region.v2", "id-region"] })
      .mockResolvedValueOnce({ resolved: true, affected_memory_ids: ["id-window", "id-window.v2"] });
    toast.mockClear();
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of region", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Kept region; region.v2 retired", "ok"), WAIT);
    await screen.findByText("value of window", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Allow both/ }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("window and window.v2 both stand", "ok"), WAIT);
    expect(resolveConflict).toHaveBeenNthCalledWith(1, expect.anything(), "id-region", "revise", {
      peer_id: "id-region.v2",
    });
    expect(resolveConflict).toHaveBeenNthCalledWith(2, expect.anything(), "id-window", "allow", {
      peer_id: "id-window.v2",
    });
    // Neither takes a memory out of service for good: neither asks first.
    expect(confirmAction).not.toHaveBeenCalled();
  });

  it("a resolve takes the peers it wrote out of the queue too, and off the count", async () => {
    vi.mocked(countReview).mockResolvedValue({ total: 3 });
    onTestFinished(() => {
      vi.mocked(countReview).mockImplementation(async () => ({ total: 0 }));
    });
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [conflict("a/x"), conflict("a/peer"), conflict("a/z")],
      next_before_version: null,
    });
    vi.mocked(resolveConflict).mockResolvedValueOnce({ resolved: true, affected_memory_ids: ["id-a/peer"] });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    await screen.findByText(/Conflict 1 of 3/, {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Allow all/ }));
    const table = screen.getByRole("table", { name: "Conflicts" });
    await waitFor(() => expect(within(table).queryByRole("button", { name: "a/peer" })).toBeNull(), WAIT);
    expect(within(table).queryByRole("button", { name: "a/x" })).toBeNull();
    expect(screen.getByText("value of a/z")).toBeInTheDocument();
    expect(screen.getByText(/Conflict 1 of 1/)).toBeInTheDocument();
  });

  it("an earlier visit's decision that empties a page with more past it reads the queue again", async () => {
    let aReads = 0;
    vi.mocked(listConflicts).mockImplementation(async (id) => {
      if (id.namespace === "ns-b") return { rows: [conflict("b/key")], next_before_version: null };
      aReads += 1;
      return aReads <= 2
        ? { rows: [conflict("a/x")], next_before_version: 7 }
        : { rows: [conflict("a/next")], next_before_version: null };
    });
    let answerFirst: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (answerFirst = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    seed("ns-a", "admin");
    await screen.findByText("value of a/x", {}, WAIT);
    await act(async () => answerFirst({ resolved: true, affected_memory_ids: [] }));
    expect(await screen.findByText("value of a/next", {}, WAIT)).toBeInTheDocument();
  });

  it("a decision made after an earlier visit's answer moved the queue opens the conflict that follows it", async () => {
    vi.mocked(countReview).mockResolvedValue({ total: 6 });
    onTestFinished(() => {
      vi.mocked(countReview).mockImplementation(async () => ({ total: 0 }));
    });
    vi.mocked(listConflicts).mockImplementation(async (id) =>
      id.namespace === "ns-b"
        ? { rows: [conflict("b/key")], next_before_version: null }
        : {
            rows: ["a/x", "a/x2", "a/y", "a/z", "a/w", "a/v"].map((k) => conflict(k)),
            next_before_version: null,
          },
    );
    let answerFirst: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    let answerSecond: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    vi.mocked(resolveConflict)
      .mockImplementationOnce(() => new Promise((r) => (answerFirst = r)))
      .mockImplementationOnce(() => new Promise((r) => (answerSecond = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    seed("ns-a", "admin");
    await screen.findByText("value of a/x", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    await userEvent.click(within(table).getByRole("button", { name: "a/z" }));
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    await act(async () => answerFirst({ resolved: true, affected_memory_ids: ["id-a/x2"] }));
    await act(async () => answerSecond({ resolved: true, affected_memory_ids: [] }));
    // a/z leaves; a/w, the one after it, is open: none is skipped.
    await waitFor(() => expect(screen.getByText("value of a/w")).toBeInTheDocument(), WAIT);
    // Both answers came off the count: three are left.
    expect(screen.getByText(/of 3 · resolve in order/)).toBeInTheDocument();
  });

  it("an earlier visit's answer takes its rows off the count read with them", async () => {
    vi.mocked(countReview).mockResolvedValue({ total: 3 });
    onTestFinished(() => {
      vi.mocked(countReview).mockImplementation(async () => ({ total: 0 }));
    });
    vi.mocked(listConflicts).mockImplementation(async (id) =>
      id.namespace === "ns-b"
        ? { rows: [conflict("b/key")], next_before_version: null }
        : { rows: [conflict("a/x"), conflict("a/y"), conflict("a/z")], next_before_version: null },
    );
    let answerFirst: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (answerFirst = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText(/Conflict 1 of 3/, {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    seed("ns-a", "admin");
    await screen.findByText(/Conflict 1 of 3/, {}, WAIT);
    await act(async () => answerFirst({ resolved: true, affected_memory_ids: [] }));
    await screen.findByText(/Conflict 1 of 2/, {}, WAIT);
  });

  it.each(["Load more", "Show resolver suggestions"])(
    "keeps a newly flagged pair on a later page when an earlier decision finishes during %s",
    async (button) => {
      const cursor = "1780000000000000050";
      let reads = 0;
      let pages = 0;
      let release: () => void = () => {};
      const pending = new Promise<void>((r) => (release = r));
      vi.mocked(listConflicts).mockImplementation(async (id, opts) => {
        if (id.namespace === "ns-b") return { rows: [conflict("other")], next_before_version: null };
        if (opts?.before_version) {
          expect(opts.before_version).toBe(cursor);
          if (++pages === 1) await pending;
          const [b, c] = pairOf("b", "c", 8);
          return { rows: [{ ...b, conflict_with: ["id-a", "id-c"] }, c], next_before_version: null };
        }
        return {
          rows: ++reads === 1 ? pairOf("a", "b", 1).slice(0, 1) : pairOf("d", "e", 12),
          next_before_version: Number(cursor),
          next_version_cursor: cursor,
        };
      });
      vi.mocked(listAuditLog).mockResolvedValue({ rows: [], next_cursor: null });
      let finish: () => void = () => {};
      vi.mocked(resolveConflict).mockImplementationOnce(
        () =>
          new Promise((r) => {
            finish = () => r({ resolved: true, affected_memory_ids: ["id-a", "id-b"], total: 0 });
          }),
      );
      seed("ns-a", "admin");
      render(<ReviewQueue />);
      const user = userEvent.setup();
      await user.click(await screen.findByRole("button", { name: "Allow all" }, WAIT));
      seed("ns-b", "admin");
      await screen.findByText("value of other", {}, WAIT);
      seed("ns-a", "admin");
      await screen.findByText("value of d", {}, WAIT);
      await user.type(screen.getByRole("textbox", { name: "Reason for the decision" }), "only d and e");
      await user.click(screen.getByRole("button", { name: button }));
      expect(pages).toBe(1);
      await act(async () => finish());
      await act(async () => release());
      expect(screen.getByRole("button", { name: "b and c" })).toBeVisible();
      expect(screen.getByRole("textbox", { name: "Reason for the decision" })).toHaveValue("only d and e");
      expect(reads).toBe(2);
      expect(pages).toBe(2);
    },
  );

  it.each(["stale", "earlier reference", "new partner now", "new partner later"])(
    "checks an off-screen peer returned twice during a decision (%s)",
    async (scenario) => {
      const [a, b] = pairOf("a", "b", 4);
      const rest = pairOf("d", "e", 10);
      const [fresh, c] = pairOf("b", "c", 2);
      fresh.conflict_with.unshift(a.memory_id);
      const repeated = scenario === "stale" ? b : fresh;
      let release: () => void = () => {};
      const wait = new Promise<void>((r) => (release = r));
      let pages = 0;
      vi.mocked(listConflicts).mockImplementation(async (_scope, opts) => {
        if (!opts?.before_version)
          return { rows: scenario === "earlier reference" ? [a, ...rest, c] : [a, ...rest], next_before_version: 5 };
        if (opts.before_version === 2) return { rows: [c], next_before_version: null };
        if (++pages === 1) await wait;
        return {
          rows: scenario === "new partner now" ? [repeated, c] : [repeated],
          next_before_version: scenario === "new partner later" ? 2 : null,
        };
      });
      const count = scenario === "stale" ? 1 : 2;
      vi.mocked(resolveConflict).mockResolvedValueOnce({
        resolved: true,
        affected_memory_ids: [a.memory_id, b.memory_id],
        total: scenario === "earlier reference" ? 3 : count * 2,
        open_conflicts: count,
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByRole("button", { name: "Load more" }, WAIT));
      await user.click(screen.getByRole("button", { name: "Allow all" }));
      await screen.findByText("value of d", {}, WAIT);
      await act(async () => release());
      expect(pages).toBe(2);
      const table = within(screen.getByRole("table", { name: "Conflicts" }));
      expect(table.queryByRole("button", { name: "b" })).toBeNull();
      expect(table.getByRole("button", { name: "d and e" })).toHaveAttribute("aria-current", "true");
      if (scenario === "new partner later") await user.click(screen.getByRole("button", { name: "Load more" }));
      if (scenario === "earlier reference") {
        expect(table.getByRole("button", { name: "c" })).toBeVisible();
        expect(table.getAllByRole("row")).toHaveLength(3);
        expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();
      } else if (scenario === "stale") {
        expect(table.getAllByRole("row")).toHaveLength(2);
        expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();
      } else {
        expect(table.getByRole("button", { name: "b and c" })).toBeVisible();
      }
      expect(resolveConflict).toHaveBeenCalledTimes(1);
    },
  );

  it.each(["only the settled peer", "new pair", "new pair on two pages"])(
    "checks an off-screen peer in an automatic refill (%s)",
    async (scenario) => {
      const [a, b] = pairOf("a", "b", 4);
      const [newB, c] = pairOf("b", "c", 12);
      const settled = scenario === "only the settled peer";
      const split = scenario === "new pair on two pages";
      vi.mocked(listConflicts)
        .mockResolvedValueOnce({ rows: [a], next_before_version: 5 })
        .mockResolvedValueOnce({
          rows: settled ? [b] : split ? [newB] : [newB, c],
          next_before_version: split ? 13 : null,
        })
        .mockResolvedValue({ rows: [c], next_before_version: null });
      vi.mocked(resolveConflict).mockResolvedValueOnce({
        resolved: true,
        affected_memory_ids: [a.memory_id, b.memory_id],
        total: settled ? 0 : 2,
        open_conflicts: settled ? 0 : 1,
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByRole("button", { name: "Allow all" }, WAIT));
      if (split) await user.click(await screen.findByRole("button", { name: "Load more" }, WAIT));
      if (settled) expect(await screen.findByText("No conflicts", {}, WAIT)).toBeVisible();
      else expect(await screen.findByRole("button", { name: "b and c" }, WAIT)).toBeVisible();
      expect(listConflicts).toHaveBeenCalledTimes(split ? 3 : 2);
      expect(screen.queryByRole("button", { name: "b" })).toBeNull();
      expect(resolveConflict).toHaveBeenCalledTimes(1);
    },
  );

  it.each([
    [false, false],
    [true, false],
    [false, true],
    [true, true],
  ])(
    "checks the version of an earlier reference after returning from Exceptions (newer %s, finished away %s)",
    async (newer, finishedAway) => {
      const [a, b] = pairOf("a", "b", 4);
      const [c] = pairOf("c", "b", 3);
      b.conflict_with.push(c.memory_id);
      const first = { rows: [a, c], next_before_version: 4 };
      vi.mocked(listConflicts).mockResolvedValueOnce(first);
      if (!finishedAway) vi.mocked(listConflicts).mockResolvedValueOnce(first);
      vi.mocked(listConflicts).mockResolvedValue({
        rows: [newer ? { ...c, version: 12 } : c, b],
        next_before_version: null,
      });
      let finish: () => void = () => {};
      vi.mocked(resolveConflict).mockImplementationOnce(
        () =>
          new Promise((done) => {
            finish = () =>
              done({ resolved: true, affected_memory_ids: [a.memory_id, b.memory_id], total: 1, open_conflicts: 1 });
          }),
      );
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByRole("button", { name: "Allow all" }, WAIT));
      await user.click(screen.getByRole("button", { name: "Exceptions" }));
      if (finishedAway) await act(async () => finish());
      await user.click(screen.getByRole("button", { name: "Open conflicts" }));
      if (!finishedAway) {
        await screen.findByText("value of a", {}, WAIT);
        await act(async () => finish());
      }
      const table = within(await screen.findByRole("table", { name: "Conflicts" }, WAIT));
      expect(table.getByRole("button", { name: newer ? "c and b" : "c" })).toBeVisible();
      expect(table.getAllByRole("row")).toHaveLength(2);
      expect(vi.mocked(listConflicts).mock.calls.at(-1)?.[1]).toMatchObject({ fresh: true });
      expect(listConflicts).toHaveBeenCalledTimes(finishedAway ? 2 : 3);
      expect(resolveConflict).toHaveBeenCalledTimes(1);
    },
  );

  it.each(["same page", "next page", "refill", "split refill", "new version on a split refill"])(
    "checks for a new pair between two off-screen peers on the %s",
    async (scenario) => {
      const a = { ...conflict("a"), conflict_with: ["id-b", "id-c"] };
      const [b, c] = pairOf("b", "c", 8);
      const newer = scenario === "new version on a split refill";
      const refill = scenario === "refill" || scenario === "split refill" || newer;
      const split = scenario === "next page" || scenario === "split refill" || newer;
      let counted: () => void = () => {};
      if (scenario === "split refill") {
        vi.mocked(countReview)
          .mockResolvedValueOnce({ total: 3, open_conflicts: 2 })
          .mockImplementationOnce(
            () =>
              new Promise((done) => {
                counted = () => done({ total: 2, open_conflicts: 1 });
              }),
          );
      }
      const first = { rows: refill ? [a] : [a, ...pairOf("d", "e", 20)], next_before_version: 12 };
      vi.mocked(listConflicts)
        .mockResolvedValueOnce(first)
        .mockResolvedValueOnce({ rows: split ? [b] : [b, c], next_before_version: split ? 9 : null })
        .mockResolvedValue({ rows: [c], next_before_version: null });
      vi.mocked(resolveConflict).mockResolvedValueOnce({
        resolved: true,
        affected_memory_ids: [a.memory_id, b.memory_id, c.memory_id],
        affected_versions: newer ? { [a.memory_id]: "1", [b.memory_id]: "3", [c.memory_id]: "2" } : undefined,
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByRole("button", { name: "Allow all" }, WAIT));
      if (!refill) await user.click(screen.getByRole("button", { name: "Load more" }));
      if (split) {
        await act(async () => counted());
        expect(listConflicts).toHaveBeenCalledTimes(2);
        if (newer) expect(screen.getByRole("button", { name: "b" })).toBeVisible();
        else expect(screen.queryByRole("button", { name: "b" })).toBeNull();
        await user.click(screen.getByRole("button", { name: "Load more" }));
      }
      expect(screen.getByRole("button", { name: "b and c" })).toBeVisible();
      expect(resolveConflict).toHaveBeenCalledTimes(1);
      for (const [, opts] of vi.mocked(listConflicts).mock.calls.slice(1)) expect(opts).toMatchObject({ fresh: true });
    },
  );

  it.each(["after the decision", "after a failed retry"])(
    "keeps a settled off-screen peer out when loading %s",
    async (timing) => {
      const [a, b] = pairOf("a", "b", 4);
      const first = { rows: [a, ...pairOf("d", "e", 10)], next_before_version: 5 };
      const stale = { rows: [b], next_before_version: null };
      let release: () => void = () => {};
      vi.mocked(listConflicts).mockResolvedValueOnce(first);
      if (timing === "after a failed retry") {
        vi.mocked(listConflicts)
          .mockImplementationOnce(() => new Promise((done) => (release = () => done(stale))))
          .mockRejectedValueOnce(new Error("offline"));
      }
      vi.mocked(listConflicts).mockResolvedValue(stale);
      vi.mocked(resolveConflict).mockResolvedValueOnce({
        resolved: true,
        affected_memory_ids: [a.memory_id, b.memory_id],
        total: 2,
        open_conflicts: 1,
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      const more = () => screen.getByRole("button", { name: "Load more" });
      await screen.findByText("value of a", {}, WAIT);
      if (timing === "after a failed retry") await user.click(more());
      await user.click(screen.getByRole("button", { name: "Allow all" }));
      await screen.findByText("value of d", {}, WAIT);
      await act(async () => release());
      await user.click(more());
      const table = within(screen.getByRole("table", { name: "Conflicts" }));
      expect(table.queryByRole("button", { name: "b" })).toBeNull();
      expect(table.getByRole("button", { name: "d and e" })).toBeVisible();
      expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    },
  );

  it("rechecks another decided peer when a page fills the first peer's place", async () => {
    let release: () => void = () => {};
    const waiting = new Promise<void>((done) => (release = done));
    let pages = 0;
    vi.mocked(listConflicts).mockImplementation(async (_id, opts) => {
      if (!opts?.before_version)
        return { rows: [{ ...conflict("a"), conflict_with: ["id-b", "id-c"] }, conflict("d")], next_before_version: 7 };
      if (++pages === 1) await waiting;
      const shifted = pages === 1 ? "b" : pages === 2 ? "c" : "older";
      return { rows: [conflict(shifted)], next_before_version: null };
    });
    vi.mocked(resolveConflict).mockResolvedValueOnce({ resolved: true, affected_memory_ids: ["id-a", "id-b", "id-c"] });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Load more" }, WAIT));
    await user.click(screen.getByRole("button", { name: "Allow all" }));
    await screen.findByText("value of d", {}, WAIT);
    await act(async () => release());
    const table = within(screen.getByRole("table", { name: "Conflicts" }));
    expect(table.queryByRole("button", { name: "c" })).toBeNull();
    expect(table.getByRole("button", { name: "older" })).toBeVisible();
    expect(pages).toBe(3);
  });

  it("a Load more out while a resolve writes an off-screen peer leaves that peer out", async () => {
    let older: (v: { rows: ConflictRow[]; next_before_version: null }) => void = () => {};
    let pages = 0;
    vi.mocked(listConflicts).mockImplementation(async (_id, opts) => {
      if (!opts?.before_version) return { rows: [conflict("a/x"), conflict("a/y")], next_before_version: 7 };
      if (++pages === 1) return new Promise((r) => (older = r));
      return { rows: [conflict("a/old")], next_before_version: null };
    });
    vi.mocked(resolveConflict).mockResolvedValueOnce({ resolved: true, affected_memory_ids: ["id-a/peer"] });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await userEvent.click(screen.getByRole("button", { name: /Allow all/ }));
    const table = screen.getByRole("table", { name: "Conflicts" });
    await waitFor(() => expect(within(table).queryByRole("button", { name: "a/x" })).toBeNull(), WAIT);
    // The page was read before the resolve wrote: it still lists the peer.
    await act(async () => older({ rows: [conflict("a/peer"), conflict("a/old")], next_before_version: null }));
    await waitFor(() => expect(within(table).getByRole("button", { name: "a/old" })).toBeInTheDocument(), WAIT);
    expect(within(table).queryByRole("button", { name: "a/peer" })).toBeNull();
    expect(pages).toBe(2);
  });

  it("deciding the last loaded conflict keeps the one before it open through a Load more", async () => {
    vi.mocked(listConflicts).mockImplementation(async (_id, opts) =>
      opts?.before_version
        ? { rows: [conflict("k/three")], next_before_version: null }
        : { rows: [conflict("k/one"), conflict("k/two")], next_before_version: 7 },
    );
    vi.mocked(resolveConflict).mockResolvedValueOnce({ resolved: true, affected_memory_ids: [] });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of k/one", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    await userEvent.click(within(table).getByRole("button", { name: "k/two" }));
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(within(table).queryByRole("button", { name: "k/two" })).toBeNull(), WAIT);
    expect(screen.getByText("value of k/one")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(within(table).getByRole("button", { name: "k/three" })).toBeInTheDocument(), WAIT);
    // The open conflict is still k/one: the page that joined did not move it.
    expect(within(table).getByRole("button", { name: "k/one" })).toHaveAttribute("aria-current", "true");
  });

  describe("a row that restates a replaced value", () => {
    const SUCCESSOR = "s-0000000000000000";
    const OTHER = "x-0000000000000000";
    // Epoch-nanosecond versions, as the server writes them: a later write's lands at + 1.
    const FLAG_VERSION = 1765000000000000000;
    const restater = (conflictWith: string[]): ConflictRow => ({
      ...conflict("deploy_schedule_note"),
      version: FLAG_VERSION,
      content_sha256: "a".repeat(64),
      conflict_with: conflictWith,
    });
    const flagged = (wasConflicted: boolean, conflictWith: string[]) =>
      restatesFrom([
        {
          ts: "2026-11-01T10:00:00Z",
          event_type: RESTATES_EVENT,
          actor: "process:loom",
          request_id: "rq",
          subject: JSON.stringify({
            memory_id: SUCCESSOR,
            memory_key: "staging_deploy_day",
            count: 1,
            flagged: [
              {
                memory_id: "id-deploy_schedule_note",
                value_sha256: "a".repeat(64),
                version: FLAG_VERSION,
                conflict_with: conflictWith,
                was_conflicted: wasConflicted,
              },
            ],
            already: [],
          }),
        },
      ]);

    afterEach(() => {
      vi.mocked(useRestates).mockReturnValue(NO_RESTATES);
    });

    it.each([
      "refill",
      "refresh",
      "later page",
      "settled version",
      "newer number",
      "rounded tie",
      "unknown version",
      "refill with more",
      "middle page",
    ])("checks an off-screen peer's one-sided flag on %s", async (stage) => {
      const a = { ...conflict("a"), conflict_with: ["id-deploy_schedule_note"] };
      const prior = String(FLAG_VERSION);
      const later = String(BigInt(prior) + 1n);
      const unavailable = ["settled version", "rounded tie", "unknown version"].includes(stage);
      const b = restater([a.memory_id, SUCCESSOR]);
      if (stage === "newer number" || stage === "unknown version") b.version += 1_000_000_000;
      else if (stage !== "rounded tie") b.version_text = stage === "settled version" ? prior : later;
      expect(Number(later)).toBe(Number(prior));
      const more = stage === "refill with more" || stage === "middle page";
      const remaining = stage === "later page" || stage === "middle page" ? pairOf("d", "e", 4) : [];
      vi.mocked(listConflicts).mockResolvedValueOnce({ rows: [a, ...remaining], next_before_version: 5 });
      if (stage === "refresh")
        vi.mocked(listConflicts).mockResolvedValueOnce({
          rows: [{ ...b, version_text: prior }],
          next_before_version: null,
        });
      vi.mocked(listConflicts).mockResolvedValue({ rows: [b], next_before_version: more ? 3 : null });
      vi.mocked(resolveConflict).mockResolvedValueOnce({
        resolved: true,
        affected_memory_ids: [a.memory_id, b.memory_id],
        affected_versions: stage === "unknown version" ? undefined : { [a.memory_id]: "1", [b.memory_id]: prior },
        total: unavailable ? 0 : remaining.length + (more ? 3 : 1),
        open_conflicts: unavailable ? 0 : remaining.length / 2 + (more ? 2 : 1),
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      const allow = await screen.findByRole("button", { name: "Allow all" }, WAIT);
      vi.mocked(useRestates).mockReturnValue(flagged(false, b.conflict_with));
      await user.click(allow);
      if (unavailable) {
        expect(await screen.findByText("No conflicts", {}, WAIT)).toBeVisible();
        expect(screen.queryByRole("button", { name: "Keep this restatement" })).toBeNull();
        return;
      }
      if (stage === "refresh") await user.click(await screen.findByRole("button", { name: "Refresh conflicts" }, WAIT));
      if (remaining.length) {
        await user.click(screen.getByRole("button", { name: "Load more" }));
        await user.click(await screen.findByRole("button", { name: b.memory_key }, WAIT));
      }
      expect(await screen.findByRole("button", { name: "Keep this restatement" }, WAIT)).toBeVisible();
      expect(screen.getByRole("button", { name: "Remove this restatement" })).toBeVisible();
      if (more) {
        expect(screen.getByRole("button", { name: "Load more" })).toBeVisible();
        expect(listConflicts).toHaveBeenCalledTimes(2);
      }
      expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();
      expect(resolveConflict).toHaveBeenCalledTimes(1);
    });

    it("keeps the known version of an off-screen peer across a reply without versions", async () => {
      const b = { ...restater(["id-a", "id-c", SUCCESSOR]), version_text: String(BigInt(FLAG_VERSION) + 4n) };
      const first = ["a", "c"].map((key) => ({ ...conflict(key), conflict_with: [b.memory_id] }));
      vi.mocked(listConflicts)
        .mockResolvedValueOnce({ rows: first, next_before_version: 9 })
        .mockResolvedValue({ rows: [b], next_before_version: null });
      vi.mocked(resolveConflict)
        .mockResolvedValueOnce({
          resolved: true,
          affected_memory_ids: ["id-a", b.memory_id],
          affected_versions: { "id-a": "1", [b.memory_id]: String(FLAG_VERSION) },
          total: 1,
          open_conflicts: 1,
        })
        .mockResolvedValueOnce({
          resolved: true,
          affected_memory_ids: ["id-c", b.memory_id],
          total: 1,
          open_conflicts: 1,
        });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await user.click(await screen.findByRole("button", { name: "Allow all" }, WAIT));
      await screen.findByText("value of c", {}, WAIT);
      vi.mocked(useRestates).mockReturnValue(flagged(false, b.conflict_with));
      await user.click(screen.getByRole("button", { name: "Allow all" }));
      await waitFor(() => expect(listConflicts).toHaveBeenCalledTimes(2), WAIT);
      expect(screen.getByRole("button", { name: "Keep this restatement" })).toBeVisible();
      expect(screen.getByRole("button", { name: "Remove this restatement" })).toBeVisible();
      expect(resolveConflict).toHaveBeenCalledTimes(2);
    });

    it("never promises a missing replacement will remain active when keeping a restatement", async () => {
      vi.mocked(listConflicts).mockResolvedValue({ rows: [restater([SUCCESSOR])], next_before_version: null });
      vi.mocked(useRestates).mockReturnValue(flagged(false, [SUCCESSOR]));
      vi.mocked(resolveConflict).mockResolvedValue({
        resolved: true,
        affected_memory_ids: ["id-deploy_schedule_note"],
      });
      confirmAction.mockResolvedValueOnce(false);
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      const both = await screen.findByRole("button", { name: "Keep this restatement" }, WAIT);
      await user.click(both);
      expect(confirmAction).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Keep this restatement?",
          confirmLabel: "Keep this restatement",
          signal: expect.any(AbortSignal),
          message: expect.stringMatching(/deploy_schedule_note.*staging_deploy_day.*any text under these keys/),
        }),
      );
      expect(confirmAction).not.toHaveBeenCalledWith(
        expect.objectContaining({
          message: expect.stringMatching(/all open conflicts|proposals still on trial|and the newer value|both stand/),
        }),
      );
      expect(resolveConflict).not.toHaveBeenCalled();
      await user.click(both);
      expect(resolveConflict).toHaveBeenCalledWith(expect.anything(), "id-deploy_schedule_note", "allow", {});
      await waitFor(() => expect(toast).toHaveBeenCalledWith("Kept deploy_schedule_note", "ok"), WAIT);
    });

    it("a restating row names the replaced key and offers only allow and contract, sent with no peer_id", async () => {
      vi.mocked(listConflicts).mockResolvedValue({ rows: [restater([SUCCESSOR])], next_before_version: null });
      vi.mocked(useRestates).mockReturnValue(flagged(false, [SUCCESSOR]));
      vi.mocked(resolveConflict).mockReset().mockResolvedValue({ resolved: true, affected_memory_ids: [] });
      vi.mocked(getMemoryById).mockResolvedValue({
        found: true,
        memory_id: SUCCESSOR,
        namespace: "ns-a",
        memory_key: "staging_deploy_day",
        value: "Staging deploys now go out on Tuesday mornings",
        version: 9,
        pinned: false,
        created_at: "2026-11-01T10:00:00Z",
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      const line = await screen.findByText(/This memory restates the replaced value of/, {}, WAIT);
      expect(within(line).getByText("staging_deploy_day")).toBeInTheDocument();
      expect(await screen.findByText("B · the value that replaced it", {}, WAIT)).toBeInTheDocument();
      expect(await screen.findByText("Staging deploys now go out on Tuesday mornings", {}, WAIT)).toBeInTheDocument();
      expect(vi.mocked(getMemoryById).mock.calls.at(-1)?.[1]).toBe(SUCCESSOR);
      for (const name of [/Allow both/, /Drop A/, /Keep A/, /Suggest a decision/]) {
        expect(screen.queryByRole("button", { name })).toBeNull();
      }
      await user.click(screen.getByRole("button", { name: "Remove this restatement" }));
      // The history cannot prove the replacement still exists.
      expect(confirmAction).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Delete deploy_schedule_note?",
          message: expect.stringMatching(/^Memories → Recently deleted.*flagged against A since.*active/),
        }),
      );
      expect(confirmAction).not.toHaveBeenCalledWith(
        expect.objectContaining({ message: expect.stringMatching(/all open conflicts/) }),
      );
      await waitFor(() => expect(resolveConflict).toHaveBeenCalledTimes(1), WAIT);
      expect(vi.mocked(resolveConflict).mock.calls[0]).toEqual([
        expect.anything(),
        "id-deploy_schedule_note",
        "contract",
        {},
      ]);
      await waitFor(() => expect(toast).toHaveBeenCalledWith("Deleted deploy_schedule_note", "ok"), WAIT);
      expect(screen.queryByRole("button", { name: "Keep this restatement" })).toBeNull();
    });

    it("asks before allowing a restatement that still names an earlier peer", async () => {
      vi.mocked(listConflicts).mockResolvedValue({
        rows: [restater([OTHER, SUCCESSOR])],
        next_before_version: null,
      });
      vi.mocked(useRestates).mockReturnValue(flagged(false, [OTHER, SUCCESSOR]));
      vi.mocked(resolveConflict).mockReset();
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      expect(await screen.findByText(/Keeping this restatement can also create exceptions/, {}, WAIT)).toBeVisible();
      await user.click(screen.getByText("Other memories named by A (1)"));
      expect(await screen.findByRole("button", { name: /Open Related memory x-0000/ }, WAIT)).toBeVisible();
      expect(screen.queryByText(/Keeping A retires/)).toBeNull();
      confirmAction.mockResolvedValueOnce(false);
      await user.click(screen.getByRole("button", { name: "Keep this restatement" }));
      expect(confirmAction).toHaveBeenCalledWith(
        expect.objectContaining({ message: expect.stringContaining("already settled") }),
      );
      expect(resolveConflict).not.toHaveBeenCalled();
    });

    it("a restater flagged against another memory too keeps the three decisions and shows the note", async () => {
      vi.mocked(listConflicts).mockResolvedValue({
        rows: [restater([OTHER, SUCCESSOR])],
        next_before_version: null,
      });
      vi.mocked(useRestates).mockReturnValue(flagged(true, [OTHER, SUCCESSOR]));
      seed("ns-a", "admin");
      render(<ReviewQueue />);
      const line = await screen.findByText(/This memory also restates the replaced value of/, {}, WAIT);
      expect(line).toHaveTextContent("Deciding it here clears that flag too.");
      expect(screen.getByText("B · conflicting peer")).toBeInTheDocument();
      expect(screen.getByText("Other memories named by A (1)")).toBeInTheDocument();
      for (const name of [/Allow all/, /Drop A/, /Keep A in all conflicts/]) {
        expect(screen.getByRole("button", { name })).toBeInTheDocument();
      }
      expect(screen.queryByRole("button", { name: "Keep this restatement" })).toBeNull();
      expect(screen.getByRole("button", { name: "Suggest a decision" })).toBeInTheDocument();
    });

    it("a restater flagged again by a later write shows that write as side B, not the replacing row", async () => {
      // Flagged against OTHER at the restate flag's version + 1, which a JSON number does not
      // tell from the flag's; it names the replacing row first.
      vi.mocked(listConflicts).mockResolvedValue({
        rows: [{ ...restater([SUCCESSOR, OTHER]), version: FLAG_VERSION + 1 }],
        next_before_version: null,
      });
      vi.mocked(useRestates).mockReturnValue(flagged(false, [SUCCESSOR]));
      vi.mocked(getMemoryById).mockImplementation(async (_org, id) => ({
        found: true,
        memory_id: id,
        namespace: "ns-a",
        memory_key: id === OTHER ? "later_write" : "staging_deploy_day",
        value: `value of ${id}`,
        version: 3,
        pinned: false,
        created_at: "2026-11-01T10:00:00Z",
      }));
      seed("ns-a", "admin");
      render(<ReviewQueue />);
      await screen.findByText(/This memory also restates the replaced value of/, {}, WAIT);
      expect(await screen.findByText("later_write", {}, WAIT)).toBeInTheDocument();
      expect(screen.getByText("B · conflicting peer")).toBeInTheDocument();
      expect(getMemoryById).not.toHaveBeenCalledWith(ORG, SUCCESSOR, expect.anything());
    });

    it.each([
      ["names only the replacing row", [SUCCESSOR]],
      ["names a peer in scope too", [OTHER, SUCCESSOR]],
    ])("a restater whose conflict_with the read scope cut %s: no side B and no decision", async (_, served) => {
      // A peer outside the scope is cut from conflict_with; it may be a later flag, which
      // a decision would write unseen.
      vi.mocked(listConflicts).mockResolvedValue({
        rows: [{ ...restater(served), conflict_with_hidden: true }],
        next_before_version: null,
      });
      vi.mocked(useRestates).mockReturnValue(flagged(false, served));
      vi.mocked(resolveConflict).mockClear();
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      const line = await screen.findByText(/This memory also restates the replaced value of/, {}, WAIT);
      expect(line).toHaveTextContent("It names a memory outside your read scope.");
      const peer = screen.getByText("B · a memory outside your read scope").parentElement as HTMLElement;
      expect(peer.textContent).not.toContain("Peer:");
      const why =
        "It names a memory outside your read scope, which a decision may change. Decide it with a token that reads the whole namespace.";
      for (const name of [/Allow both/, /Drop A/, /Keep A/]) {
        const button = screen.getByRole("button", { name });
        expect(button).toHaveAttribute("aria-disabled", "true");
        expect(button).toHaveAccessibleDescription(why);
        await user.click(button);
      }
      expect(resolveConflict).not.toHaveBeenCalled();
      expect(getMemoryById).not.toHaveBeenCalled();
    });

    it("a note row shows as side B the peer flagged against it, not a settled one it names first", async () => {
      // R named the row it superseded (RETIRED) and SUCCESSOR when flagged; a later write W
      // flagged it two-sided since. The resolve writes W alone, so side B is W.
      const RETIRED = "o-0000000000000000";
      const later = { ...conflict("later_write"), conflict_with: ["id-deploy_schedule_note"] };
      vi.mocked(listConflicts).mockResolvedValue({
        rows: [restater([RETIRED, SUCCESSOR, later.memory_id]), later],
        next_before_version: null,
      });
      vi.mocked(useRestates).mockReturnValue(flagged(false, [RETIRED, SUCCESSOR]));
      seed("ns-a", "admin");
      render(<ReviewQueue />);
      await screen.findByText(/This memory also restates the replaced value of/, {}, WAIT);
      const peer = screen.getByText("B · conflicting peer").parentElement as HTMLElement;
      expect(peer.textContent).toContain("later_write");
      expect(peer.textContent).toContain("value of later_write");
      expect(getMemoryById).not.toHaveBeenCalled();
    });
  });

  it("clears the decision reason and advances after resolving a middle conflict", async () => {
    vi.mocked(listConflicts).mockImplementation(async (_id, opts) =>
      opts?.before_version
        ? { rows: [conflict("k/three"), conflict("k/four")], next_before_version: null }
        : { rows: [conflict("k/one"), conflict("k/two")], next_before_version: 7 },
    );
    vi.mocked(resolveConflict).mockReset().mockResolvedValue({ resolved: true, affected_memory_ids: [] });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await screen.findByText("value of k/one", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await user.click(await within(table).findByRole("button", { name: "k/three" }, WAIT));
    const reason = screen.getByRole("textbox", { name: "Reason for the decision" });
    await user.type(reason, "same entity, current value is correct");
    await user.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(within(table).queryByRole("button", { name: "k/three" })).toBeNull(), WAIT);
    expect(within(table).getByRole("button", { name: "k/four" })).toHaveAttribute("aria-current", "true");
    expect(screen.getByRole("textbox", { name: "Reason for the decision" })).toHaveValue("");
    await user.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(resolveConflict).toHaveBeenCalledTimes(2), WAIT);
    expect(vi.mocked(resolveConflict).mock.calls[1]).toEqual([expect.anything(), "id-k/four", "revise", {}]);
    expect(listConflicts).toHaveBeenCalledTimes(2);
  });

  it("peers a resolve wrote while the queue is read again stay out of that read", async () => {
    let reread: (v: { rows: ConflictRow[]; next_before_version: null }) => void = () => {};
    let aReads = 0;
    vi.mocked(listConflicts).mockImplementation(async (id) => {
      if (id.namespace === "ns-b") return { rows: [conflict("b/key")], next_before_version: null };
      aReads += 1;
      if (aReads === 1) return { rows: [conflict("a/x"), conflict("a/y")], next_before_version: null };
      if (aReads === 3) return { rows: [conflict("a/y")], next_before_version: null };
      return new Promise((r) => (reread = r));
    });
    let answerFirst: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (answerFirst = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Allow all/ }));
    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    seed("ns-a", "admin");
    await waitFor(() => expect(aReads).toBe(2), WAIT);
    await act(async () => answerFirst({ resolved: true, affected_memory_ids: ["id-a/peer"] }));
    // Read before the resolve wrote: it lists the decided row and its peer.
    await act(async () =>
      reread({ rows: [conflict("a/x"), conflict("a/peer"), conflict("a/y")], next_before_version: null }),
    );
    const table = await screen.findByRole("table", { name: "Conflicts" });
    await waitFor(() => expect(within(table).getByRole("button", { name: "a/y" })).toBeInTheDocument(), WAIT);
    expect(within(table).queryByRole("button", { name: "a/peer" })).toBeNull();
    expect(within(table).queryByRole("button", { name: "a/x" })).toBeNull();
  });

  it("a count read before a decision wrote, answering after it, leaves that decision off", async () => {
    let countA: (r: ReviewCounts) => void = () => {};
    let aCounts = 0;
    vi.mocked(countReview).mockImplementation(async (id: { namespace: string }) => {
      if (id.namespace === "ns-b") return { total: 1 };
      aCounts += 1;
      return aCounts === 1 ? { total: 3 } : new Promise<ReviewCounts>((r) => (countA = r));
    });
    onTestFinished(() => {
      vi.mocked(countReview).mockImplementation(async () => ({ total: 0 }));
    });
    vi.mocked(listConflicts).mockImplementation(async (id) =>
      id.namespace === "ns-b"
        ? { rows: [conflict("b/key")], next_before_version: null }
        : { rows: [conflict("a/x"), conflict("a/y"), conflict("a/z")], next_before_version: null },
    );
    let answerFirst: (v: { resolved: boolean; affected_memory_ids: string[] }) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (answerFirst = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText(/Conflict 1 of 3/, {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    seed("ns-b", "admin");
    await screen.findByText("value of b/key", {}, WAIT);
    seed("ns-a", "admin");
    await screen.findByText("value of a/x", {}, WAIT);
    await waitFor(() => expect(aCounts).toBe(2), WAIT);
    await act(async () => answerFirst({ resolved: true, affected_memory_ids: [] }));
    // The count was read before the resolve wrote: it still says 3.
    await act(async () => countA({ total: 3 }));
    await screen.findByText(/Conflict 1 of 2/, {}, WAIT);
  });

  it("takes the count a resolve answers with, and asks for counts fresh", async () => {
    vi.mocked(countReview).mockResolvedValue({ total: 10, open_conflicts: 9 });
    onTestFinished(() => {
      vi.mocked(countReview).mockImplementation(async () => ({ total: 0 }));
    });
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("a/x"), conflict("a/y")], next_before_version: 7 });
    vi.mocked(resolveConflict).mockResolvedValueOnce({
      resolved: true,
      affected_memory_ids: [],
      total: 7,
      open_conflicts: 6,
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText(/Conflict 1 of 9/, {}, WAIT);
    expect(vi.mocked(countReview).mock.calls.at(-1)?.[1]).toMatchObject({ fresh: true });
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    // The resolve's own count, not 9 minus one.
    await screen.findByText(/Conflict 1 of 6/, {}, WAIT);
  });

  it("keeps the current count and draft when a past visit answers for a pair off this page", async () => {
    let reads = 0;
    vi.mocked(listConflicts).mockImplementation(async (id) => {
      if (id.namespace === "ns-b") return { rows: [conflict("other")], next_before_version: null };
      const rows = ++reads === 1 ? pairOf("a", "b", 8).slice(0, 1) : pairOf("d", "e", 12);
      return { rows, next_before_version: 9 };
    });
    vi.mocked(countReview).mockResolvedValue({ total: 6, open_conflicts: 5 });
    onTestFinished(() => {
      vi.mocked(countReview).mockImplementation(async () => ({ total: 0 }));
    });
    let finish: () => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(
      () =>
        new Promise((r) => {
          finish = () => r({ resolved: true, affected_memory_ids: ["id-a", "id-b"], open_conflicts: 0, total: 0 });
        }),
    );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Allow all" }, WAIT));
    seed("ns-b", "admin");
    await screen.findByText("value of other", {}, WAIT);
    seed("ns-a", "admin");
    await screen.findByText("value of d", {}, WAIT);
    const field = () => screen.getByRole("textbox", { name: "Reason for the decision" });
    await user.type(field(), "only for this pair");
    expect(screen.getByText(/Conflict 1 of 5/)).toBeVisible();
    await act(async () => finish());
    expect(screen.getByText(/Conflict 1 of 5/)).toBeVisible();
    expect(field()).toHaveValue("only for this pair");
    expect(reads).toBe(2);
  });

  it("drops a count read still out when a resolve answers with its own count", async () => {
    let lateCount: (r: ReviewCounts) => void = () => {};
    let aCounts = 0;
    vi.mocked(countReview).mockImplementation(async () => {
      aCounts += 1;
      if (aCounts === 2) return new Promise<ReviewCounts>((r) => (lateCount = r));
      return { total: aCounts === 1 ? 5 : 3, open_conflicts: aCounts === 1 ? 5 : 3 };
    });
    onTestFinished(() => {
      vi.mocked(countReview).mockImplementation(async () => ({ total: 0 }));
    });
    let reads = 0;
    vi.mocked(listConflicts).mockImplementation(async () => {
      reads += 1;
      return { rows: [conflict(`a/x${reads}`), conflict("a/y")], next_before_version: 7 };
    });
    let answer: (v: { resolved: boolean; affected_memory_ids: string[]; total: number }) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText(/Conflict 1 of 5/, {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    // A switch away and back reads the count again; that read is still out.
    seed("ns-b", "admin");
    seed("ns-a", "admin");
    await waitFor(() => expect(aCounts).toBeGreaterThanOrEqual(2), WAIT);
    await act(async () => answer({ resolved: true, affected_memory_ids: [], total: 4 }));
    await screen.findByText(/of 3 · resolve in order/, {}, WAIT);
    await act(async () => lateCount({ total: 5, open_conflicts: 5 }));
    expect(screen.getByText(/of 3 · resolve in order/)).toBeInTheDocument();
  });

  it("ignores a resolve's count for a namespace no longer on screen", async () => {
    vi.mocked(countReview).mockImplementation(async (id: { namespace: string }) => ({
      total: id.namespace === "ns-b" ? 4 : 2,
      open_conflicts: id.namespace === "ns-b" ? 4 : 2,
    }));
    onTestFinished(() => {
      vi.mocked(countReview).mockImplementation(async () => ({ total: 0 }));
    });
    vi.mocked(listConflicts).mockImplementation(async (id) =>
      id.namespace === "ns-b"
        ? { rows: [conflict("b/key")], next_before_version: 7 }
        : { rows: [conflict("a/x"), conflict("a/y")], next_before_version: null },
    );
    let answer: (v: { resolved: boolean; affected_memory_ids: string[]; total: number }) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/x", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    seed("ns-b", "admin");
    await screen.findByText(/Conflict 1 of 4/, {}, WAIT);
    await act(async () => answer({ resolved: true, affected_memory_ids: [], total: 1 }));
    expect(screen.getByText(/Conflict 1 of 4/)).toBeInTheDocument();
  });

  it("a Load more answered after a namespace switch adds nothing to the new namespace's queue", async () => {
    let older: (v: { rows: ConflictRow[]; next_before_version: null }) => void = () => {};
    vi.mocked(listConflicts).mockImplementation(async (id, opts) => {
      if (id.namespace === "ns-b") return { rows: [conflict("b/key")], next_before_version: null };
      if (opts?.before_version) return new Promise((r) => (older = r));
      return { rows: [conflict("a/key")], next_before_version: 7 };
    });
    seed("ns-a");
    render(<ReviewQueue />);
    await screen.findByText("value of a/key", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    seed("ns-b");
    await screen.findByText("value of b/key", {}, WAIT);
    await act(async () => older({ rows: [conflict("a/older")], next_before_version: null }));
    const table = screen.getByRole("table", { name: "Conflicts" });
    expect(within(table).queryByRole("button", { name: "a/older" })).toBeNull();
    // Nor does the old queue's focus hand-off move focus into the new one.
    expect(within(table).getByRole("button", { name: "b/key" })).not.toHaveFocus();
  });

  it("reads Learnings when its tab opens, and afresh when it opens again", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listLearnings).mockResolvedValue({ rows: [learning("a/learned")] });
    seed("ns-a");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("tab", { name: /Learnings/ }, WAIT));
    await screen.findByText("a/learned", {}, WAIT);
    expect(listLearnings).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("tab", { name: /Conflicts/ }));
    await userEvent.click(screen.getByRole("tab", { name: /Learnings/ }));
    await waitFor(() => expect(listLearnings).toHaveBeenCalledTimes(2), WAIT);
  });

  it("leaves an operation proposed from proven queries out of Learnings: the Definitions tab reviews it", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    const proposed = { ...learning("live_operation/src-1/0a1b2c3d4e5f"), source_kind: "live_operation" };
    vi.mocked(listLearnings).mockResolvedValue({ rows: [learning("a/learned"), proposed] });
    seed("ns-a");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("tab", { name: /Learnings/ }, WAIT));
    await screen.findByText("a/learned", {}, WAIT);
    expect(screen.queryByText("live_operation/src-1/0a1b2c3d4e5f")).toBeNull();
  });

  // Fails when the count is decided from the rows left after the proposed operations are
  // dropped: a full read of 50 with 3 of them would read as every learning.
  it("says a full read holds the newest learnings when proposed operations were left out of it", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    const proposed = (n: number) => ({ ...learning(`live_operation/src-1/${n}`), source_kind: "live_operation" });
    const read = [...Array.from({ length: 47 }, (_, n) => learning(`k/${n}`)), ...[1, 2, 3].map(proposed)];
    vi.mocked(listLearnings).mockResolvedValue({ rows: read });
    seed("ns-a");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("tab", { name: /Learnings/ }, WAIT));
    expect(await screen.findByText("the newest 47 learnings", {}, WAIT)).toBeVisible();
  });

  it.each(["query_history", "knowledge_gap"])(
    "definition draft inspector exposes all content before promotion (%s)",
    async (source_kind) => {
      const body = "Count only completed orders. ".repeat(20) + "Do not count refunded orders.";
      // The stored shapes: a gap rests on its id; query history on the source's log record.
      const gap = source_kind === "knowledge_gap";
      const evidence = gap
        ? { gap_id: "gap-orders" }
        : {
            sql: "SELECT count() FROM shop.orders WHERE status = ?",
            lists_from: "query_log",
            tables_capped: false,
            columns_capped: true,
            tables: ["shop.orders", "shop.refunds"],
            columns: ["shop.orders.status", "shop.orders.total", "shop.refunds.order_id"],
          };
      const value = { term: "Completed orders", aliases: ["Finished orders"], body, rests_on: evidence };
      const rationale = `A model wrote the term, aliases and body. It did not write the evidence they rest on. ${
        gap
          ? ""
          : "The SQL, tables and columns come from the source's query log, for the latest run of this query. A list is cut at its limit: the source read more than it names. "
      }Requires admin review.`;
      vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
      vi.mocked(listLearnings).mockResolvedValue({
        rows: [
          {
            ...learning("definition/orders"),
            memory_type: "definition",
            source_kind,
            proposed_value: value,
            rationale,
          },
        ],
      });
      vi.mocked(reviewLearning).mockClear();
      vi.mocked(reviewLearning).mockResolvedValue({
        candidate_id: "c-definition/orders",
        new_status: "promoted",
        promoted_to_shared: true,
        decided_at: learning("definition/orders").proposed_at,
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      const { container } = render(<ReviewQueue />);
      await user.click(await screen.findByRole("tab", { name: /Learnings/ }, WAIT));
      const expand = screen.getByRole("button", { name: "Review full definition" });
      expect(expand).toHaveAttribute("aria-expanded", "false");
      // Who wrote what, and what made the draft, read on the collapsed row.
      expect(screen.getByText(rationale)).toBeVisible();
      expect(screen.getByText(gap ? "Drafted from a knowledge gap" : "Drafted from query history")).toBeVisible();
      expect(screen.queryByText(source_kind)).toBeNull();
      await user.click(expand);
      expect(screen.getByRole("button", { name: "Hide full definition" })).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByText((_, element) => element?.textContent === JSON.stringify(value, null, 2))).toBeVisible();
      expect(
        screen.getByText(
          "Promote publishes this entire definition, including all evidence, to everyone who can read this namespace.",
        ),
      ).toBeVisible();
      expect(await axeViolations(container)).toEqual([]);
      await user.click(screen.getByRole("button", { name: "Hide full definition" }));
      expect(screen.queryByText(/Do not count refunded orders/)).toBeNull();
      await user.click(screen.getByRole("button", { name: "Review full definition" }));
      await user.click(screen.getByRole("button", { name: /^Promote$/ }));
      await waitFor(
        () =>
          expect(reviewLearning).toHaveBeenCalledWith(
            { org: ORG, namespace: "ns-a" },
            "c-definition/orders",
            "promote",
            "",
          ),
        WAIT,
      );
    },
  );

  it("shows a bot's rule with its agent, its users, sessions and writers, and what promoting it does", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listLearnings).mockResolvedValue({
      rows: [
        {
          ...learning("assistant_rule_refunds"),
          source_kind: "assistant_turn",
          agent: "support-bot",
          supporter_count: 2,
          supporter_sessions: 3,
          supporter_writers: 1,
        },
        // Filed with no agent ("-"): it applies namespace-wide, and says so.
        { ...learning("assistant_rule_any"), source_kind: "assistant_turn", agent: "-", supporter_count: 1 },
        // A server a release behind sends no agent and no user count: no agent line.
        { ...learning("assistant_rule_old"), source_kind: "assistant_turn", supporter_count: 1 },
      ],
    });
    seed("ns-a");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("tab", { name: /Learnings/ }, WAIT));
    await screen.findByText("assistant_rule_refunds", {}, WAIT);
    expect(screen.getByText(/2 users, 3 sessions, 1 writer/)).toBeTruthy();
    expect(screen.getAllByText(/A bot's rule about itself/)).toHaveLength(3);
    expect(screen.getByText(/agent support-bot/)).toBeTruthy();
    expect(screen.getAllByText(/1 supporter ·/)).toHaveLength(2);
    expect(screen.getAllByText(/every agent in this namespace/)).toHaveLength(1);
    // The rows that name an agent ("-" included) say which agents Promote reaches; the old one does not.
    expect(screen.getAllByText(/Promote publishes this rule to the namespace's knowledge/)).toHaveLength(2);
    expect(
      screen.getByText(
        "Promote publishes this rule to the namespace's knowledge for support-bot, for every user; reads across every agent and knowledge searches also find it.",
      ),
    ).toBeTruthy();
    expect(screen.getByText(/knowledge for every agent and every user\./)).toBeTruthy();
  });

  it("says a bot rule's text went with a user erasure and its decision stands", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listLearnings).mockResolvedValueOnce({ rows: [learning("k/pending")] });
    vi.mocked(listLearnings).mockResolvedValue({
      rows: [
        {
          ...learning("assistant_rule_refunds"),
          source_kind: "assistant_turn",
          agent: "support-bot",
          status: "rejected",
          proposed_value: null,
        },
      ],
    });
    seed("ns-a");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("tab", { name: /Learnings/ }, WAIT));
    await userEvent.click(await screen.findByRole("button", { name: "Rejected or rewritten" }, WAIT));
    expect(await screen.findByText("Rule removed by a user erasure; the decision stands.", {}, WAIT)).toBeTruthy();
  });

  it("says what a learning is when the queue is empty", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listLearnings).mockResolvedValueOnce({ rows: [learning("k/pending")] });
    vi.mocked(listLearnings).mockResolvedValue({ rows: [] });
    seed("ns-a");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("tab", { name: /Learnings/ }, WAIT));
    await userEvent.click(await screen.findByRole("button", { name: "Rejected or rewritten" }, WAIT));
    expect(await screen.findByText("No rejected learnings", {}, WAIT)).toBeTruthy();
    expect(screen.getByText(/Nothing is promoted without a review/)).toBeTruthy();
  });

  // Fails when a switch keeps the queue it left though nothing waits in it in the new
  // namespace, or opens on a queue where nothing waits.
  it("opens the new namespace's first queue on a switch, without the queue it left", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("b/city")], next_before_version: null });
    vi.mocked(listLearnings).mockImplementation(async (id) => ({
      rows: id.namespace === "ns-a" ? [learning("a/learned")] : [],
    }));
    vi.mocked(readReviewWork).mockImplementation(async (id) =>
      counted(id.namespace === "ns-a" ? { learning: 1 } : { conflict: 1 }),
    );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("a/learned", {}, WAIT);
    selected(/Learnings/);
    seed("ns-b", "admin");
    await screen.findByText("value of b/city", {}, WAIT);
    expect(tabNames()).toEqual(["Conflicts1"]);
    selected(/Conflicts/);
  });

  // Fails if a link's tab waits for the counts, or the counts landing late read its rows again.
  it("shows the conflicts a link names before the counts answer, and reads them once", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("a/key")], next_before_version: null });
    let count: (w: ReviewWork) => void = () => {};
    vi.mocked(readReviewWork).mockReturnValue(new Promise((r) => (count = r)));
    window.history.replaceState(null, "", `${QUEUE}?tab=conflicts`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of a/key", {}, WAIT);
    await act(async () => count(counted({ conflict: 1, learning: 1 })));
    await waitFor(() => expect(tabNames()).toEqual(["Conflicts1", "Learnings1"]), WAIT);
    expect(screen.getByRole("tabpanel", { name: /Conflicts/ })).toHaveTextContent("value of a/key");
    expect(vi.mocked(listConflicts)).toHaveBeenCalledTimes(1);
  });

  it("shows the peer's own key and value, not the conflict's", async () => {
    const a = { ...conflict("lesson_a"), conflict_with: ["id-lesson_b"] };
    // The peer is conflicted too, so the queue already holds it: no read by id.
    const b = { ...conflict("lesson_b"), conflict_with: ["id-lesson_a"] };
    vi.mocked(listConflicts).mockResolvedValue({ rows: [a, b], next_before_version: null });
    seed("ns-a");
    render(<ReviewQueue />);
    const peer = (await screen.findByText("B · conflicting peer", {}, WAIT)).parentElement as HTMLElement;
    const self = screen.getByText("A · this memory").parentElement as HTMLElement;
    expect(self.textContent).toContain("lesson_a");
    expect(self.textContent).toContain("value of lesson_a");
    expect(peer.textContent).toContain("lesson_b");
    expect(peer.textContent).toContain("value of lesson_b");
    expect(peer.textContent).not.toContain("lesson_a");
    expect(getMemoryById).not.toHaveBeenCalled();
  });

  it("reads a peer the queue does not hold by its id", async () => {
    const a = { ...conflict("lesson_a"), conflict_with: ["id-elsewhere"] };
    vi.mocked(listConflicts).mockResolvedValue({ rows: [a], next_before_version: null });
    vi.mocked(getMemoryById).mockResolvedValue({
      found: true,
      memory_id: "id-elsewhere",
      namespace: "ns-a",
      memory_key: "lesson_other",
      value: "the other value",
      version: 3,
      pinned: false,
      created_at: "2026-09-21T00:00:00Z",
    });
    seed("ns-a");
    render(<ReviewQueue />);
    const peer = (await screen.findByText("B · conflicting peer", {}, WAIT)).parentElement as HTMLElement;
    await waitFor(() => expect(peer.textContent).toContain("the other value"), WAIT);
    expect(peer.textContent).toContain("lesson_other");
    expect(peer.textContent).not.toContain("lesson_a");
    expect(getMemoryById).toHaveBeenCalledWith(ORG, "id-elsewhere", expect.objectContaining({ omit_high_value: true }));
  });

  it("shows a high peer the queue holds as read by key, without reading it by id", async () => {
    const peer = { ...conflict("vault"), value: null, sensitivity: "high", conflict_with: ["id-lesson_a"] };
    const a = { ...conflict("lesson_a"), conflict_with: ["id-vault"] };
    vi.mocked(listConflicts).mockResolvedValue({ rows: [a, peer], next_before_version: null });
    seed("ns-a");
    render(<ReviewQueue />);
    const side = (await screen.findByText("B · conflicting peer", {}, WAIT)).parentElement as HTMLElement;
    await waitFor(() => expect(side.textContent).toContain(SENSITIVE_READ_BY_KEY), WAIT);
    expect(getMemoryById).not.toHaveBeenCalled();
  });

  it("shows a high peer read by its id as read by key, not its value", async () => {
    const a = { ...conflict("lesson_a"), conflict_with: ["id-elsewhere"] };
    vi.mocked(listConflicts).mockResolvedValue({ rows: [a], next_before_version: null });
    vi.mocked(getMemoryById).mockResolvedValue({
      found: true,
      memory_id: "id-elsewhere",
      namespace: "ns-a",
      memory_key: "vault_code",
      value: "the code is 4417",
      version: 3,
      pinned: false,
      created_at: "2026-09-21T00:00:00Z",
      sensitivity: "high",
    });
    seed("ns-a");
    render(<ReviewQueue />);
    const side = (await screen.findByText("B · conflicting peer", {}, WAIT)).parentElement as HTMLElement;
    await waitFor(() => expect(side.textContent).toContain(SENSITIVE_READ_BY_KEY), WAIT);
    expect(side.textContent).not.toContain("4417");
  });

  it("names a peer that reads nothing by its id only", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("lesson_a")], next_before_version: null });
    seed("ns-a");
    render(<ReviewQueue />);
    const peer = (await screen.findByText("B · conflicting peer", {}, WAIT)).parentElement as HTMLElement;
    await waitFor(() => expect(getMemoryById).toHaveBeenCalled(), WAIT);
    expect(peer.textContent).toContain("peer-0000000");
    expect(peer.textContent).not.toContain("lesson_a");
  });

  it("names the icon-only remove button on an exception", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAllowlist).mockResolvedValue({ rows: [exception("k/a", "k/b")] });
    seed("ns-a");
    render(<ReviewQueue />);
    await openExceptions();
    expect(await screen.findByRole("button", { name: "Remove exception k/a and k/b" }, WAIT)).toBeTruthy();
    // The pair reads "k/a and k/b", not a spoken arrow glyph.
    const table = screen.getByRole("table", { name: "Allowed exceptions" });
    expect(within(table).getAllByRole("row")[1]).toHaveTextContent("k/a and k/b");
    expect(table).not.toHaveTextContent("↔");
  });

  it("shows which exceptions apply to any text", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAllowlist).mockResolvedValue({
      rows: [
        { ...exception("k/bound", "k/z"), bound: true },
        { ...exception("k/by-key", "k/z"), bound: false },
        exception("k/older-server", "k/z"), // a server that sends no `bound`
      ],
    });
    seed("ns-a");
    render(<ReviewQueue />);
    await openExceptions();
    const table = await screen.findByRole("table", { name: "Allowed exceptions" }, WAIT);
    await within(table).findByText("k/bound", {}, WAIT);
    expect(within(table).getByRole("columnheader", { name: "Applies to" })).toBeTruthy();
    const [, bound, byKey, older] = within(table).getAllByRole("row");
    expect(bound).toHaveTextContent("Only the text it was allowed for");
    expect(byKey).toHaveTextContent("Any text");
    expect(older).toHaveTextContent("Any text");
    expect(byKey).not.toHaveTextContent("Only the text");
    expect(
      screen.getByText(
        "An exception for any text stays until it is removed. Removing an exception makes the next write of either memory be checked again.",
      ),
    ).toBeTruthy();
  });

  it("keeps every decision in view below admin, unavailable with why, and sends none", async () => {
    vi.mocked(resolveConflict).mockClear();
    vi.mocked(reviewLearning).mockClear();
    vi.mocked(removeAllowlist).mockClear();
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(listLearnings).mockResolvedValue({ rows: [learning("k/pending")] });
    vi.mocked(listAllowlist).mockResolvedValue({ rows: [exception("k/a", "k/b")] });
    seed("ns-a", "writer");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    const needs = "Needs admin on ns-a. An admin of it can grant that.";
    for (const name of [/Allow all/, /Drop A/, /Keep A/]) {
      const button = screen.getByRole("button", { name });
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(needs);
      await user.click(button);
    }
    expect(resolveConflict).not.toHaveBeenCalled();

    await user.click(screen.getByRole("tab", { name: /Learnings/ }));
    for (const name of ["Reject", "Promote"]) {
      const button = await screen.findByRole("button", { name }, WAIT);
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).toHaveAccessibleDescription(needs);
      await user.click(button);
    }
    expect(reviewLearning).not.toHaveBeenCalled();

    await openExceptions();
    const remove = await screen.findByRole("button", { name: "Remove exception k/a and k/b" }, WAIT);
    expect(remove).toHaveAttribute("aria-disabled", "true");
    await user.click(remove);
    expect(removeAllowlist).not.toHaveBeenCalled();
  });

  it("sends an admin's decisions", async () => {
    vi.mocked(resolveConflict).mockClear();
    vi.mocked(removeAllowlist).mockClear();
    vi.mocked(reviewLearning).mockClear();
    vi.mocked(reviewLearning).mockResolvedValue({
      candidate_id: "c",
      new_status: "promoted",
      promoted_to_shared: true,
    } as Awaited<ReturnType<typeof reviewLearning>>);
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("city")], next_before_version: null });
    vi.mocked(listAllowlist).mockResolvedValue({ rows: [exception("k/a", "k/b")] });
    vi.mocked(listLearnings).mockResolvedValue({ rows: [learning("k/pending"), learning("k/other")] });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await screen.findByText("value of city", {}, WAIT);
    await user.click(screen.getByRole("button", { name: /Allow all/ }));
    await waitFor(() => expect(resolveConflict).toHaveBeenCalled(), WAIT);
    await openExceptions();
    await user.click(await screen.findByRole("button", { name: "Remove exception k/a and k/b" }, WAIT));
    await waitFor(() => expect(removeAllowlist).toHaveBeenCalled(), WAIT);
    await openDecide(/Learnings/);
    await user.click((await screen.findAllByRole("button", { name: "Reject" }, WAIT))[0]);
    await waitFor(
      () => expect(reviewLearning).toHaveBeenCalledWith(expect.anything(), expect.anything(), "reject", ""),
      WAIT,
    );
    await user.click((await screen.findAllByRole("button", { name: "Promote" }, WAIT))[0]);
    await waitFor(
      () => expect(reviewLearning).toHaveBeenCalledWith(expect.anything(), expect.anything(), "promote", ""),
      WAIT,
    );
  });
  it("keeps the exceptions on screen, marked busy, while the reload after a removal reads", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAllowlist).mockResolvedValueOnce({ rows: [exception("k/a", "k/b"), exception("k/c", "k/d")] });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await openExceptions();
    const remove = await screen.findByRole("button", { name: "Remove exception k/a and k/b" }, WAIT);
    let answer: (v: { rows: AllowlistRow[] }) => void = () => undefined;
    vi.mocked(listAllowlist).mockReturnValueOnce(new Promise((r) => (answer = r)));
    await userEvent.click(remove);
    await waitFor(() => expect(vi.mocked(listAllowlist)).toHaveBeenCalledTimes(2), WAIT);
    expect(screen.getByText("k/c")).toBeInTheDocument();
    expect(screen.getByTestId("allowlist")).toHaveAttribute("aria-busy", "true");
    await act(async () => answer({ rows: [exception("k/c", "k/d")] }));
    expect(screen.getByTestId("allowlist")).not.toHaveAttribute("aria-busy");
    expect(screen.queryByText("k/a")).toBeNull();
  });

  it("says nothing was retired when the tab's read finds none", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(page([]));
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    expect(await screen.findByText("Nothing retired automatically", {}, WAIT)).toBeTruthy();
    expect(screen.queryByRole("table", { name: "Auto-resolved memories" })).toBeNull();
  });

  function showRetirement(waitForOld?: Promise<void>) {
    window.history.replaceState(null, "", `${QUEUE}?tab=auto`);
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("hint:old", { superseded_by_key: "hint:new" })]));
    vi.mocked(getMemoryById).mockImplementation(async (_org, id) => {
      if (id === "id-hint:old") await waitForOld;
      return {
        found: true,
        memory_id: id,
        memory_key: id === "id-hint:old" ? "hint:old" : "hint:new",
        namespace: "ns-a",
        agent: "owner",
        user_id: "user",
        session_id: "session",
        value: null,
        version: 1,
        pinned: false,
        created_at: null,
      };
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
  }

  it.each(["another tab", "the replacement"])("ignores a delayed retirement lookup after choosing %s", async (next) => {
    let release!: () => void;
    showRetirement(
      new Promise<void>((resolve) => {
        release = resolve;
      }),
    );
    await userEvent.click(await screen.findByRole("button", { name: "Open retired memory hint:old" }));
    const signal = vi.mocked(getMemoryById).mock.calls[0][2]?.signal;
    if (next === "another tab") await openExceptions();
    else await userEvent.click(screen.getByRole("button", { name: "Open replacement memory hint:new" }));
    await act(async () => release());
    expect(useStore.getState().inspectedMemoryKey).toBe(next === "another tab" ? null : "hint:new");
    expect(signal?.aborted).toBe(true);
    useStore.getState().inspect(null);
  });

  it("opens the retired memory and its replacement by id without undoing anything", async () => {
    showRetirement();
    for (const [key, id, kind] of [
      ["hint:old", "id-hint:old", "retired"],
      ["hint:new", "id-hint:old-new", "replacement"],
    ]) {
      await userEvent.click(await screen.findByRole("button", { name: `Open ${kind} memory ${key}` }));
      expect(getMemoryById).toHaveBeenLastCalledWith(ORG, id, expect.objectContaining({ omit_high_value: true }));
      expect(useStore.getState()).toMatchObject({
        inspectedMemoryKey: key,
        inspectedOwner: { user_id: "user", session_id: "session" },
        inspectedScope: { namespace: "ns-a", exact: true, memoryId: id },
      });
      useStore.getState().inspect(null);
    }
    expect(restoreMemory).not.toHaveBeenCalled();
  });

  it("lists what Loom retired on its own, why and behind what, with an Undo", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(
      page([
        retired("user_city", {
          superseded_by_key: "user_city_current",
          label: "contradiction",
        }),
        retired("user_job", {
          reason: "value_update",
          superseded_by: "abc123",
          ts: "2026-09-30T10:00:00Z",
          unconfirmed: true,
        }),
        retired("test_runner", { reason: "kept_in_review", superseded_by_key: "test_runner" }),
      ]),
    );
    vi.mocked(restoreMemory).mockResolvedValue({ restored: true, from_status: "superseded" });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);

    expect(await screen.findByText("user_city", {}, WAIT)).toBeTruthy();
    expect(screen.getByText("Replaced by a later statement of the same attribute")).toBeTruthy();
    expect(screen.getByText("user_city_current")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Open retired memory test_runner" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Open replacement memory test_runner" })).toBeVisible();
    expect(screen.getByText("Replaced by an updated value")).toBeTruthy();
    // A keep in review is named, not read as a retirement Loom chose.
    expect(screen.getByText("Replaced by a session memory kept in review")).toBeTruthy();
    expect(screen.queryByText("Retired automatically")).toBeNull();
    // No key for the row it retired behind: its id.
    expect(screen.getByText("abc123")).toBeTruthy();
    // A retirement the re-read could not confirm says so.
    expect(screen.getAllByText(/may not have taken effect/)).toHaveLength(1);
    // Restores are read back to the oldest retirement on show, not further.
    await waitFor(
      () =>
        expect(listUnsuperseded).toHaveBeenCalledWith(
          { org: ORG, namespace: "ns-a" },
          expect.objectContaining({ since: "2026-09-30T10:00:00Z" }),
        ),
      WAIT,
    );

    await userEvent.click(await screen.findByRole("button", { name: "Undo retirement of user_city" }, WAIT));
    await waitFor(() =>
      expect(restoreMemory).toHaveBeenCalledWith({ org: ORG, namespace: "ns-a", agent: "claude" }, "user_city", {
        user_id: "u1",
        session_id: "s1",
        if_superseded_by: "id-user_city-new",
      }),
    );
    expect(await screen.findByText("Restored", {}, WAIT)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Undo retirement of user_city" })).toBeNull();
    expect(screen.getByRole("button", { name: "Undo retirement of user_job" })).toBeTruthy();
  });

  it("shows a retirement already undone as Restored, unless it was retired again since", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(
      page([retired("undone"), retired("again", { ts: "2026-10-03T10:00:00Z" })]),
    );
    vi.mocked(listUnsuperseded).mockResolvedValue(
      new Map([
        ["id-undone", "2026-10-02T10:00:00Z"],
        ["id-again", "2026-10-02T10:00:00Z"],
      ]),
    );
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    expect(await screen.findByText("Restored", {}, WAIT)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Undo retirement of undone" })).toBeNull();
    expect(screen.getByRole("button", { name: "Undo retirement of again" })).toBeTruthy();
  });

  it("offers Undo for a row an Undo record names but that is still retired behind that memory", async () => {
    // The record was written and its restore failed.
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(
      page([
        retired("orphan", { current: { status: "superseded", superseded_by: "id-orphan-new" } }),
        retired("moved", { current: { status: "superseded", superseded_by: "id-elsewhere" } }),
      ]),
    );
    vi.mocked(listUnsuperseded).mockResolvedValue(
      new Map([
        ["id-orphan", "2026-10-02T10:00:00Z"],
        ["id-moved", "2026-10-02T10:00:00Z"],
      ]),
    );
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    expect(await screen.findByRole("button", { name: "Undo retirement of orphan" }, WAIT)).toBeTruthy();
    // Retired behind another memory since: this retirement is undone.
    expect(screen.queryByRole("button", { name: "Undo retirement of moved" })).toBeNull();
    expect(screen.getAllByText("Restored")).toHaveLength(1);
  });

  it("offers Undo for a row whose state could not be read, whatever its records say", async () => {
    // A repeat Undo of a restored row answers restored, so offering it is harmless.
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("unknown", { current: undefined })]));
    vi.mocked(listUnsuperseded).mockResolvedValue(new Map([["id-unknown", "2026-10-02T10:00:00Z"]]));
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    expect(await screen.findByRole("button", { name: "Undo retirement of unknown" }, WAIT)).toBeTruthy();
    expect(screen.queryByText("Restored")).toBeNull();
  });

  it("orders audit times by instant, not by their text", async () => {
    // A whole second is sent without a fraction, and "." sorts before "Z".
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(
      page([
        retired("later", { ts: "2026-10-01T12:00:00.500000Z" }),
        retired("undone", { ts: "2026-10-01T12:00:00Z" }),
      ]),
    );
    vi.mocked(listUnsuperseded).mockResolvedValue(new Map([["id-undone", "2026-10-01T12:00:00.400000Z"]]));
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    expect(await screen.findByText("Restored", {}, WAIT)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Undo retirement of undone" })).toBeNull();
    expect(vi.mocked(listUnsuperseded).mock.calls[0][1]).toMatchObject({ since: "2026-10-01T12:00:00Z" });
  });

  it("keeps each record of one memory apart", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(
      page([
        retired("user_city", { superseded_by: "id-third", ts: "2026-10-05T10:00:00Z" }),
        retired("user_city", { superseded_by: "id-second", ts: "2026-10-03T10:00:00Z" }),
        retired("user_city", { superseded_by: "id-first" }),
      ]),
    );
    // Restored once, between the first and second retirement.
    vi.mocked(listUnsuperseded).mockResolvedValue(new Map([["id-user_city", "2026-10-02T10:00:00Z"]]));
    vi.mocked(restoreMemory).mockImplementation(async (_id, _key, opts) =>
      opts?.if_superseded_by === "id-third"
        ? { restored: true, from_status: "superseded" }
        : { restored: false, from_status: "" },
    );
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    const undos = await screen.findAllByRole("button", { name: "Undo retirement of user_city" }, WAIT);
    expect(undos).toHaveLength(2);
    expect(screen.getAllByText("Restored")).toHaveLength(1);

    await userEvent.click(undos[0]);
    await waitFor(() => expect(screen.getAllByText("Restored")).toHaveLength(2), WAIT);
    expect(restoreMemory).toHaveBeenLastCalledWith(
      expect.anything(),
      "user_city",
      expect.objectContaining({ if_superseded_by: "id-third" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Undo retirement of user_city" }));
    expect(await screen.findByText("Changed since", {}, WAIT)).toBeTruthy();
    expect(restoreMemory).toHaveBeenLastCalledWith(
      expect.anything(),
      "user_city",
      expect.objectContaining({ if_superseded_by: "id-second" }),
    );
    expect(screen.getAllByText("Restored")).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Undo retirement of user_city" })).toBeNull();
  });

  it("offers no Undo before the restores are read", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("user_city")]));
    let finish: (m: Map<string, string>) => void = () => {};
    vi.mocked(listUnsuperseded).mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    await screen.findByText("user_city", {}, WAIT);
    expect(screen.queryByRole("button", { name: /Undo retirement/ })).toBeNull();
    await act(async () => {
      finish(new Map());
    });
    expect(await screen.findByRole("button", { name: "Undo retirement of user_city" }, WAIT)).toBeTruthy();
  });

  it("says a row is no longer retired when the restore finds nothing to undo", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("user_city")]));
    vi.mocked(restoreMemory).mockResolvedValue({ restored: false, from_status: "" });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    await userEvent.click(await screen.findByRole("button", { name: "Undo retirement of user_city" }, WAIT));
    expect(await screen.findByText("Changed since", {}, WAIT)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Undo retirement of user_city" })).toBeNull();
  });

  it("keeps the Undo after a refused restore", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("user_city")]));
    vi.mocked(restoreMemory).mockRejectedValue(
      new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "writer role required" }),
    );
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    const undo = await screen.findByRole("button", { name: "Undo retirement of user_city" }, WAIT);
    await userEvent.click(undo);
    await waitFor(() => expect(restoreMemory).toHaveBeenCalledTimes(1), WAIT);
    await waitFor(() => expect(undo).not.toBeDisabled(), WAIT);
    expect(screen.queryByText("Restored")).toBeNull();
    expect(screen.queryByText("Changed since")).toBeNull();
  });

  // Fails when the Undo clears the expiry of the memory that replaced the row under its key.
  it("restores a replaced row that is past its expiry too", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(
      page([
        retired("user_city", {
          reason: "same_key_newest_wins",
          current: { status: "superseded", superseded_by: "id-user_city-new", expired: true },
        }),
      ]),
    );
    vi.mocked(clearMemoryExpiry).mockReset().mockResolvedValue({ touched: true });
    vi.mocked(restoreMemory).mockReset().mockResolvedValue({ restored: true, from_status: "superseded" });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    await userEvent.click(await screen.findByRole("button", { name: "Undo retirement of user_city" }, WAIT));
    expect(await screen.findByText("Restored", {}, WAIT)).toBeTruthy();
    expect(screen.getByText("Expired")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Open retired memory user_city" })).toBeNull();
    expect(clearMemoryExpiry).not.toHaveBeenCalled();
    expect(vi.mocked(restoreMemory).mock.calls[0][2]).toMatchObject({ if_superseded_by: "id-user_city-new" });

    // A drawer write refreshes status before the audit history necessarily shows the restore.
    vi.mocked(autoResolvedNow).mockResolvedValueOnce([
      retired("user_city", {
        reason: "same_key_newest_wins",
        current: { status: "active", superseded_by: "", expired: true },
      }),
    ]);
    act(() => useStore.getState().bumpMemoriesVersion());
    await waitFor(() => expect(listUnsuperseded).toHaveBeenCalledTimes(2));
    expect(screen.getByText("Restored")).toBeVisible();
    expect(screen.getByText("Expired")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Undo retirement of user_city" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Open retired memory user_city" })).toBeNull();
  });

  it("removes Undo when a drawer refresh finds a later delete or a different retirement", async () => {
    window.history.replaceState(null, "", `${QUEUE}?tab=auto`);
    const first = retired("first", { superseded_by_key: "replacement" });
    const second = retired("second");
    vi.mocked(listAutoResolved).mockResolvedValue(page([first, second]));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByRole("button", { name: "Undo retirement of first" });
    screen.getByRole("button", { name: "Open retired memory first" }).focus();
    vi.mocked(autoResolvedNow).mockResolvedValueOnce([
      { ...first, current: { status: "deleted", superseded_by: "" } },
      { ...second, current: { status: "superseded", superseded_by: "another" } },
    ]);
    act(() => useStore.getState().bumpMemoriesVersion());
    expect(await screen.findByText("Deleted")).toBeVisible();
    expect(screen.getAllByText("Changed since")).toHaveLength(2);
    expect(screen.queryByRole("button", { name: /Undo retirement/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Open replacement memory replacement" })).toHaveFocus();
  });

  it("offers Undo only for a record that names the row it retired behind", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(
      page([retired("user_city"), retired("user_job", { superseded_by: "" })]),
    );
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    await screen.findByRole("button", { name: "Undo retirement of user_city" }, WAIT);
    expect(screen.getAllByRole("button", { name: /Undo retirement/ })).toHaveLength(1);
    expect(screen.queryByText("Changed since")).toBeNull();
  });

  describe("a memory the automatic clean-up expired", () => {
    const WRITER = { org: ORG, namespace: "ns-a", agent: "claude" };
    const SESSION = { user_id: "u1", session_id: "s1" };
    const daysAgo = (n: number) => new Date(Date.now() - n * 24 * 60 * 60 * 1000).toISOString();
    const cleaned = (key: string, current: AutoResolvedRow["current"], ts = daysAgo(1)) =>
      retired(key, {
        superseded_by: "",
        reason: "clean_up_misleading",
        detail: `Misled 3 times, never used (${key})`,
        ts,
        current,
      });
    const expired = { status: "active", superseded_by: "", expired: true, as_cleaned_up: true };
    const deleted = { status: "deleted", superseded_by: "", as_cleaned_up: true };
    const since = { as_cleaned_up: false };
    const show = async (...rows: AutoResolvedRow[]) => {
      vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
      vi.mocked(listAutoResolved).mockResolvedValue(page(rows));
      vi.mocked(restoreMemory).mockReset().mockResolvedValue({ restored: true, from_status: "tombstoned" });
      vi.mocked(clearMemoryExpiry).mockReset().mockResolvedValue({ touched: true });
      seed("ns-a", "writer");
      render(<ReviewQueue />);
      await openBrowse(/Auto-resolved/);
      await screen.findByText(rows[0].memory_key, {}, WAIT);
    };
    const undo = (key: string) => screen.queryByRole("button", { name: `Undo retirement of ${key}` });

    it("says what was reported, that nothing replaced it, and where it stands now", async () => {
      await show(
        cleaned("swept", deleted),
        cleaned("waiting", expired),
        cleaned("back", { status: "active", superseded_by: "" }),
        cleaned("late", deleted, daysAgo(14)),
        cleaned("replaced", { status: "superseded", superseded_by: "id-other" }),
        cleaned("unread", undefined),
      );
      expect(screen.getByText("Misled 3 times, never used (swept)")).toBeTruthy();
      expect(screen.getAllByText("Nothing replaced it")).toHaveLength(6);
      expect(screen.queryByRole("button", { name: /Open retired memory (swept|waiting|late)/ })).toBeNull();
      expect(screen.getAllByText("Deleted")).toHaveLength(2);
      expect(screen.getByText("Expired")).toBeVisible();
      expect(undo("swept")).toBeTruthy();
      expect(undo("waiting")).toBeTruthy();
      expect(screen.getAllByRole("button", { name: /Undo retirement/ })).toHaveLength(2);
      expect(screen.getAllByText("Restored")).toHaveLength(1);
      expect(screen.getByText("Can no longer be restored")).toBeTruthy();
      expect(screen.getByText("Changed since")).toBeTruthy();
    });

    it("moves through cleanup rows even when Undo is their only action", async () => {
      await show(cleaned("swept", deleted), cleaned("waiting", expired));
      const first = undo("swept")!;
      const second = undo("waiting")!;
      first.focus();
      expect(second.tabIndex).toBe(-1);
      await userEvent.keyboard("{ArrowDown}");
      expect(second).toHaveFocus();
      expect(first.tabIndex).toBe(-1);
      expect(restoreMemory).not.toHaveBeenCalled();
      expect(clearMemoryExpiry).not.toHaveBeenCalled();
    });

    it("keeps keyboard navigation on the second row when Undo gives it a memory link", async () => {
      await show(cleaned("first", expired), cleaned("middle", expired), cleaned("last", expired));
      undo("first")!.focus();
      await userEvent.keyboard("{ArrowDown}");
      expect(undo("middle")).toHaveFocus();
      await userEvent.keyboard("{Enter}");
      const link = await screen.findByRole("button", { name: "Open retired memory middle" });
      expect(link).toHaveFocus();
      expect(link.tabIndex).toBe(0);
      await userEvent.keyboard("{ArrowDown}");
      expect(undo("last")).toHaveFocus();
    });

    it("keeps a replacement's status and link consistent with its own retirement", async () => {
      await show(
        retired("first", { superseded_by: "id-swept", superseded_by_key: "swept", replacement: deleted }),
        retired("second", { superseded_by: "id-expired", superseded_by_key: "expired", replacement: expired }),
        cleaned("swept", deleted),
      );
      expect(screen.getAllByText("Deleted")).toHaveLength(2);
      expect(screen.getByText("Expired")).toBeVisible();
      expect(screen.queryByRole("button", { name: /Open replacement memory/ })).toBeNull();
      await userEvent.click(undo("swept")!);
      expect(await screen.findByRole("button", { name: "Open replacement memory swept" })).toBeVisible();
      expect(screen.getByRole("button", { name: "Open retired memory swept" })).toBeVisible();
    });

    it("offers no Undo of an expiry or a delete that came after one, or that may have", async () => {
      await show(
        cleaned("expired_again", { ...expired, ...since }),
        cleaned("deleted_again", { ...deleted, ...since }),
        cleaned("unread", { ...expired, as_cleaned_up: undefined }),
      );
      expect(screen.getAllByText("Changed since")).toHaveLength(2);
      expect(screen.queryByRole("button", { name: /Undo retirement/ })).toBeNull();
    });

    it.each<[string, AutoResolvedRow, string, string]>([
      [
        "expired anew",
        cleaned("waiting", { ...expired, ...since }),
        "Changed since",
        "waiting changed since; nothing undone",
      ],
      ["was brought back", cleaned("waiting", { status: "active", superseded_by: "" }), "Restored", "Restored waiting"],
      [
        "passed its 14 days",
        cleaned("waiting", deleted, daysAgo(14)),
        "Can no longer be restored",
        "waiting can no longer be restored",
      ],
    ])("undoes nothing of one that %s after the page was read", async (_, now, shown, announced) => {
      await show(cleaned("waiting", expired));
      vi.mocked(autoResolvedNow).mockResolvedValueOnce([now]);
      await userEvent.click(undo("waiting")!);
      expect(await screen.findByText(shown, {}, WAIT)).toBeTruthy();
      expect(screen.getByText(announced)).toHaveAttribute("aria-live");
      expect(clearMemoryExpiry).not.toHaveBeenCalled();
      expect(restoreMemory).not.toHaveBeenCalled();
    });

    it("clears the expiry of one the sweep has not deleted", async () => {
      await show(cleaned("waiting", expired));
      await userEvent.click(undo("waiting")!);
      expect(await screen.findByText("Restored", {}, WAIT)).toBeTruthy();
      expect(screen.getByRole("button", { name: "Open retired memory waiting" })).toBeVisible();
      expect(clearMemoryExpiry).toHaveBeenCalledWith(WRITER, "waiting", SESSION);
      expect(restoreMemory).not.toHaveBeenCalled();
    });

    it("restores one the sweep deleted, before the page was read or since", async () => {
      await show(cleaned("swept", deleted), cleaned("waiting", expired));
      vi.mocked(clearMemoryExpiry).mockResolvedValue({ touched: false });
      await userEvent.click(undo("swept")!);
      await waitFor(() => expect(screen.getAllByText("Restored")).toHaveLength(1), WAIT);
      expect(clearMemoryExpiry).not.toHaveBeenCalled();
      expect(restoreMemory).toHaveBeenLastCalledWith(WRITER, "swept", SESSION);
      await userEvent.click(undo("waiting")!);
      await waitFor(() => expect(screen.getAllByText("Restored")).toHaveLength(2), WAIT);
      expect(restoreMemory).toHaveBeenLastCalledWith(WRITER, "waiting", SESSION);
    });
  });

  it("shows a viewer each retirement's Undo unavailable, with the role it needs", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("user_city")]));
    seed("ns-a", "viewer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    await screen.findByText("user_city", {}, WAIT);
    await waitFor(() => expect(listUnsuperseded).toHaveBeenCalled(), WAIT);
    const undo = await screen.findByRole("button", { name: /Undo retirement/ }, WAIT);
    expect(undo).toHaveAttribute("aria-disabled", "true");
    expect(undo).toHaveAccessibleDescription("Needs writer on ns-a. An admin of it can grant that.");
    await userEvent.click(undo);
    expect(restoreMemory).not.toHaveBeenCalled();
  });

  it("refreshes deletions and restores from the drawer without losing older pages", async () => {
    window.history.replaceState(null, "", `${QUEUE}?tab=auto`);
    const first = retired("first", {
      superseded_by_key: "next",
      current: { status: "superseded", superseded_by: "id-first-new" },
    });
    const older = retired("older", { ts: "2026-09-01T10:00:00Z" });
    vi.mocked(listAutoResolved)
      .mockResolvedValueOnce(page([first], "page2"))
      .mockResolvedValueOnce(page([older], "page3"));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await screen.findByRole("button", { name: "Undo retirement of older" });
    expect(screen.getByRole("button", { name: "Open replacement memory next" })).toBeVisible();
    vi.mocked(autoResolvedNow).mockResolvedValueOnce([
      {
        ...first,
        current: { status: "active", superseded_by: "" },
        replacement: { status: "deleted", superseded_by: "" },
      },
      older,
    ]);
    vi.mocked(listUnsuperseded).mockResolvedValue(new Map([[first.memory_id, "2026-10-03T10:00:00Z"]]));
    act(() => useStore.getState().bumpMemoriesVersion());
    expect(await screen.findByText("Deleted")).toBeVisible();
    expect(await screen.findByText("Restored")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Open replacement memory next" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Undo retirement of first" })).toBeNull();
    expect(screen.getByRole("button", { name: "Open retired memory older" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Load more" })).toBeVisible();
    expect(listAutoResolved).toHaveBeenCalledTimes(2);
  });

  it("moves between retirement rows and tabs through only the selected row's actions", async () => {
    window.history.replaceState(null, "", `${QUEUE}?tab=auto`);
    vi.mocked(listAutoResolved).mockResolvedValue(
      page([
        retired("first", { superseded_by_key: "first-new" }),
        retired("second", { superseded_by_key: "second-new" }),
        retired("removed", { superseded_by_key: "still-here", current: { status: "deleted", superseded_by: "" } }),
      ]),
    );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const first = await screen.findByRole("button", { name: "Open retired memory first" });
    const second = screen.getByRole("button", { name: "Open retired memory second" });
    const replacement = screen.getByRole("button", { name: "Open replacement memory second-new" });
    const undo = await screen.findByRole("button", { name: "Undo retirement of second" });
    first.focus();
    for (const other of [second, replacement, undo]) expect(other.tabIndex).toBe(-1);
    await userEvent.keyboard("{ArrowDown}");
    expect(second).toHaveFocus();
    await userEvent.tab();
    expect(replacement).toHaveFocus();
    await userEvent.tab();
    expect(undo).toHaveFocus();
    await userEvent.keyboard("{ArrowDown}");
    expect(screen.getByRole("button", { name: "Open replacement memory still-here" })).toHaveFocus();
    await userEvent.keyboard("{Home}");
    expect(first).toHaveFocus();
    await openExceptions();
    await screen.findByText("No allowed exceptions");
    expect(fireEvent.keyDown(document.body, { key: "ArrowDown" })).toBe(true);
  });

  it("pages older retirements with Load more", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockImplementation(async (_id, opts) =>
      opts?.cursor === "c1" ? page([retired("older", { ts: "2026-09-01T10:00:00Z" })]) : page([retired("newer")], "c1"),
    );
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }, WAIT));
    expect(await screen.findByText("older", {}, WAIT)).toBeTruthy();
    expect(screen.getByText("newer")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    await waitFor(
      () =>
        expect(listUnsuperseded).toHaveBeenLastCalledWith(
          { org: ORG, namespace: "ns-a" },
          expect.objectContaining({ since: "2026-09-01T10:00:00Z" }),
        ),
      WAIT,
    );
  });

  it("loads one older page however often Load more is pressed, and keeps what it knows meanwhile", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    let finishPage: (p: ReturnType<typeof page>) => void = () => {};
    vi.mocked(listAutoResolved).mockImplementation((_id, opts) =>
      opts?.cursor
        ? new Promise((resolve) => {
            finishPage = resolve;
          })
        : Promise.resolve(page([retired("newer")], "c1")),
    );
    let finishOlderRestores: (m: Map<string, string>) => void = () => {};
    vi.mocked(listUnsuperseded).mockImplementation((_id, opts) =>
      opts.since === "2026-09-01T10:00:00Z"
        ? new Promise((resolve) => {
            finishOlderRestores = resolve;
          })
        : Promise.resolve(new Map()),
    );
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    await screen.findByRole("button", { name: "Undo retirement of newer" }, WAIT);
    const more = screen.getByRole("button", { name: "Load more" });
    await userEvent.click(more);
    await userEvent.click(more);
    expect(vi.mocked(listAutoResolved).mock.calls.filter(([, o]) => o?.cursor === "c1")).toHaveLength(1);
    await act(async () => {
      finishPage(page([retired("older", { ts: "2026-09-01T10:00:00Z" })]));
    });
    expect(await screen.findByText("older", {}, WAIT)).toBeTruthy();
    // The newer row's Undo stays while the older stretch's restores are read; the older
    // row waits for them.
    expect(screen.getByRole("button", { name: "Undo retirement of newer" })).toBeTruthy();
    expect(screen.getByText("Checking…")).toBeTruthy();
    expect(screen.getByText("Nothing older within 30 days.")).toBeTruthy();
    await act(async () => {
      finishOlderRestores(new Map([["id-older", "2026-09-02T10:00:00Z"]]));
    });
    expect(await screen.findByText("Restored", {}, WAIT)).toBeTruthy();
    expect(screen.queryByText("Checking…")).toBeNull();
  });

  it("drops an older page that lands after a namespace switch", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    let finishPage: (p: ReturnType<typeof page>) => void = () => {};
    vi.mocked(listAutoResolved).mockImplementation((id, opts) => {
      if (opts?.cursor)
        return new Promise((resolve) => {
          finishPage = resolve;
        });
      return Promise.resolve(page([retired(`${id.namespace}-row`)], "c1"));
    });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }, WAIT));
    seed("ns-b", "writer");
    await act(async () => {
      finishPage(page([retired("a-stale")]));
    });
    await openBrowse(/Auto-resolved/);
    expect(await screen.findByText("ns-b-row", {}, WAIT)).toBeTruthy();
    expect(screen.queryByText("a-stale")).toBeNull();
    expect(screen.queryByText("ns-a-row")).toBeNull();
  });

  it("keeps an Undo's outcome across a tab switch", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("user_city")]));
    vi.mocked(restoreMemory).mockResolvedValue({ restored: false, from_status: "" });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    await userEvent.click(await screen.findByRole("button", { name: "Undo retirement of user_city" }, WAIT));
    await screen.findByText("Changed since", {}, WAIT);
    await openDecide(/Conflicts/);
    await openBrowse(/Auto-resolved/);
    expect(screen.getByText("Changed since")).toBeTruthy();
    expect(listAutoResolved).toHaveBeenCalledTimes(1);
  });

  // The route budget: loading the page reads nothing for the tab; its rows are read when it
  // is opened.
  it("reads the Auto-resolved rows only when the tab opens", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("user_city")]));
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await screen.findByText("No conflicts", {}, WAIT);
    expect(listAutoResolved).not.toHaveBeenCalled();
    await openBrowse(/Auto-resolved/);
    expect(await screen.findByText("user_city", {}, WAIT)).toBeTruthy();
    expect(listAutoResolved).toHaveBeenCalledTimes(1);
  });

  it("does not read the audit log while the role is unknown", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("user_city")]));
    seed("ns-a");
    render(<ReviewQueue />);
    await screen.findByText("No conflicts", {}, WAIT);
    // No tab flashes while the role loads, and nothing is read for it.
    expect(listAutoResolved).not.toHaveBeenCalled();
    expect(screen.queryByRole("tab", { name: /Auto-resolved/ })).toBeNull();
  });

  // Fails when a role known not to read the tab gets it in Browse, where it would only
  // refuse, or a link to it lands elsewhere with nothing said.
  it("leaves the Auto-resolved tab out for a role known not to read it, and a link says what it needs", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    const known = () =>
      act(() => {
        useStore.setState({
          identity: { org: ORG, namespace: "ns-a", agent: "loom-ui" },
          whoami: person,
          myNamespaces: [member("ns-b", "admin")],
        });
      });
    known();
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Browse" }, WAIT));
    expect(screen.queryByRole("tab", { name: /Auto-resolved/ })).toBeNull();
    cleanup();
    window.history.replaceState(null, "", `${QUEUE}?tab=auto`);
    known();
    render(<ReviewQueue />);
    expect(await screen.findByText(/^Needs viewer on ns-a\./, {}, WAIT)).toBeVisible();
    expect(listAutoResolved).not.toHaveBeenCalled();
  });

  it("says on the Auto-resolved tab a link opens that the role could not be read, and reads nothing", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    const api = await import("../../api");
    vi.mocked(api.listMine).mockRejectedValueOnce(new Error("down"));
    resetNamespaceRoleCache();
    window.history.replaceState(null, "", `${QUEUE}?tab=auto`);
    act(() => {
      useStore.setState({
        identity: { org: ORG, namespace: "ns-a", agent: "loom-ui" },
        whoami: person,
        myNamespaces: null,
      });
    });
    render(<ReviewQueue />);
    expect(await screen.findByText("Couldn't check your access to ns-a.", {}, WAIT)).toBeVisible();
    expect(listAutoResolved).not.toHaveBeenCalled();
  });

  // Fails when a link to the tab lands elsewhere with nothing said: the tab opens and its
  // panel says why it is empty.
  it("opens the Auto-resolved tab a link asks for, with why it is empty", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    window.history.replaceState(null, "", `${QUEUE}?tab=auto`);
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    expect(await screen.findByText("Nothing retired automatically", {}, WAIT)).toBeVisible();
    selected(/Auto-resolved/);
    expect(address()).toBe(`${QUEUE}?tab=auto`);
  });

  it("takes an empty exception list back to the conflict that can create one", async () => {
    window.history.replaceState(null, "", `${QUEUE}?tab=exceptions`);
    seed("ns-a", "admin");
    vi.mocked(listConflicts).mockResolvedValue({ rows: pairOf("a", "b", 30), next_before_version: null });
    render(
      <main id="main">
        <ReviewQueue />
      </main>,
    );
    await screen.findByText("No allowed exceptions");
    const open = screen.getByRole("button", { name: "Open conflicts" });
    open.focus();
    await userEvent.keyboard("{Enter}");
    expect(open).toHaveFocus();
    expect(await screen.findByRole("button", { name: "a and b" })).toBeVisible();
    selected(/Conflicts/);
    expect(address()).toContain("tab=conflicts");
  });

  it("offers setup and history from an empty queue", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const browse = within(await screen.findByRole("navigation", { name: "Browse the review queue" }));
    for (const name of ["Conflicts", "Definitions", "Reports", "Owners & review dates", "Curator"]) {
      expect(browse.getByRole("button", { name })).toBeVisible();
    }
    await userEvent.click(browse.getByRole("button", { name: "Schema checks" }));
    selected(/Schema checks/);
    expect(address()).toBe(`${QUEUE}?tab=schema_checks`);
  });

  it("keeps Conflicts and its exceptions accessible when no decision waits", async () => {
    vi.mocked(readReviewWork).mockResolvedValue(counted({}));
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("Nothing waits for a decision in ns-a.");
    await openBrowse(/Conflicts/);
    expect(await screen.findByText("No conflicts")).toBeVisible();
    expect(listAllowlist).not.toHaveBeenCalled();
    await openExceptions();
    expect(await screen.findByText("No allowed exceptions")).toBeVisible();
    selected(/Conflicts/);
    expect(screen.queryByRole("tab", { name: "Exceptions" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Open conflicts" }));
    expect(await screen.findByText("No conflicts")).toBeVisible();
    expect(address()).toBe(`${QUEUE}?tab=conflicts`);
  });

  it("opens an Exceptions link inside Conflicts and explains the empty list", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    window.history.replaceState(null, "", `${QUEUE}?tab=exceptions`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    expect(await screen.findByText("No allowed exceptions", {}, WAIT)).toBeVisible();
    selected(/Conflicts/);
    expect(screen.getByRole("button", { name: "Exceptions", pressed: true })).toBeVisible();
    expect(address()).toBe(`${QUEUE}?tab=exceptions`);
  });

  // Fails when a failed read of the tab's list reads as an empty tab: the panel says what
  // failed.
  it.each([
    ["exceptions", /Conflicts/, "Couldn't load allowed exceptions"],
    ["learnings", /Learnings/, "Couldn't load learnings"],
  ] as const)("opens the %s tab a link asks for when its list fails, with what failed", async (tab, name, words) => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    const list = tab === "exceptions" ? vi.mocked(listAllowlist) : vi.mocked(listLearnings);
    list.mockRejectedValue(new Error("refused"));
    window.history.replaceState(null, "", `${QUEUE}?tab=${tab}`);
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    expect(await screen.findByText(words, {}, WAIT)).toBeInTheDocument();
    selected(name);
    expect(screen.queryByText(/No allowed exceptions|No pending learnings/)).toBeNull();
  });
  it("announces an Undo's outcome in one live region for the panel", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("user_city"), retired("user_job")]));
    vi.mocked(restoreMemory).mockResolvedValue({ restored: false, from_status: "" });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    await screen.findByRole("button", { name: "Undo retirement of user_city" }, WAIT);
    const panel = screen.getByRole("tabpanel", { name: /Auto-resolved/ });
    // Rows changing (the restores read, a page loaded) announce nothing.
    expect(panel.querySelectorAll("[aria-live]")).toHaveLength(1);
    expect(panel.querySelectorAll('[role="status"]')).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", { name: "Undo retirement of user_city" }));
    await screen.findByText("Changed since", {}, WAIT);
    expect(panel.querySelector("[aria-live]")?.textContent).toBe("user_city changed since; nothing undone");
    expect(await axeViolations(panel)).toEqual([]);
  });

  it("re-announces a second Undo of the same key", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    // Two retirements of one key, from two sessions.
    vi.mocked(listAutoResolved).mockResolvedValue(
      page([retired("user_city"), retired("user_city", { memory_id: "id-user_city-2", session_id: "s2" })]),
    );
    vi.mocked(restoreMemory).mockResolvedValue({ restored: true, from_status: "superseded" });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    const [first, second] = await screen.findAllByRole("button", { name: "Undo retirement of user_city" }, WAIT);
    const live = () => screen.getByRole("tabpanel", { name: /Auto-resolved/ }).querySelector("[aria-live]");
    await userEvent.click(first);
    await waitFor(() => expect(live()?.textContent?.trim()).toBe("Restored user_city"));
    const once = live()?.textContent;
    await userEvent.click(second);
    await waitFor(() =>
      expect(screen.queryAllByRole("button", { name: "Undo retirement of user_city" })).toHaveLength(0),
    );
    // A live region repeats nothing when its text does not change.
    expect(live()?.textContent?.trim()).toBe("Restored user_city");
    expect(live()?.textContent).not.toBe(once);
  });

  it("offers a retry, not an empty list, when the Auto-resolved tab's own read fails", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    let fail = true;
    vi.mocked(listAutoResolved).mockImplementation(async () => {
      if (fail) throw new Error("boom");
      return page([retired("user_city")]);
    });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    const retry = await screen.findByRole("button", { name: "Retry" }, WAIT);
    expect(screen.getByText("Couldn't load retired memories")).toBeTruthy();
    expect(screen.getByText("boom")).toBeTruthy();
    expect(screen.queryByText("Nothing older within 30 days.")).toBeNull();
    fail = false;
    await userEvent.click(retry);
    expect(await screen.findByText("user_city", {}, WAIT)).toBeTruthy();
  });

  it("says why the Auto-resolved tab shows nothing when the role is no longer known", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(page([retired("user_city")]));
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    await screen.findByText("user_city", {}, WAIT);
    seed("ns-a");
    expect(await screen.findByText("Your role on this namespace is still loading.", {}, WAIT)).toBeVisible();
    expect(screen.queryByText("user_city")).toBeNull();
  });

  it("keeps apart two records of one memory at one time behind different rows", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAutoResolved).mockResolvedValue(
      page([retired("user_city", { superseded_by: "id-a" }), retired("user_city", { superseded_by: "id-b" })]),
    );
    vi.mocked(restoreMemory).mockResolvedValue({ restored: true, from_status: "superseded" });
    seed("ns-a", "writer");
    render(<ReviewQueue />);
    await openBrowse(/Auto-resolved/);
    const undos = await screen.findAllByRole("button", { name: "Undo retirement of user_city" }, WAIT);
    expect(undos).toHaveLength(2);
    await userEvent.click(undos[0]);
    await screen.findByText("Restored", {}, WAIT);
    expect(screen.getAllByText("Restored")).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Undo retirement of user_city" })).toHaveLength(1);
  });

  it("is operable from the keyboard: tabs, status filter and the decision buttons", async () => {
    const user = userEvent.setup();
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [conflict("k/one"), conflict("k/two")],
      next_before_version: null,
    });
    vi.mocked(listLearnings).mockImplementation(async (_id, status) => ({
      rows: status === "pending" ? [learning("k/pending")] : [learning("k/promoted")],
    }));
    vi.mocked(readReviewWork).mockResolvedValue(counted({ conflict: 2, discussion_decision: 1, learning: 1 }));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of k/one", {}, WAIT);

    // The conflict's reason field and buttons are reached with Tab and pressed with Enter.
    const reason = screen.getByRole("textbox", { name: "Reason for the decision" });
    reason.focus();
    await user.keyboard("dup");
    // The suggestion comes before the decisions; the footer reads secondary first, primary
    // last: Skip, Allow all, Drop A, Keep A.
    for (const name of [/Suggest a decision/, /Skip/, /Allow all/, /Drop A/, /Keep A/]) {
      await user.tab();
      expect(document.activeElement).toBe(screen.getByRole("button", { name }));
    }
    await user.keyboard("{Enter}");
    await waitFor(
      () => expect(resolveConflict).toHaveBeenCalledWith(expect.anything(), "id-k/one", "revise", { reason: "dup" }),
      WAIT,
    );
    await screen.findByText("value of k/two", {}, WAIT);

    // Arrow keys move between the queues that hold something.
    const conflictsTab = screen.getByRole("tab", { name: /Conflicts/ });
    conflictsTab.focus();
    await user.keyboard("{ArrowRight}");
    expect(document.activeElement).toBe(screen.getByRole("tab", { name: /Meetings and chat/ }));
    await user.keyboard("{ArrowRight}");
    const learningsTab = screen.getByRole("tab", { name: /Learnings/ });
    expect(document.activeElement).toBe(learningsTab);
    await waitFor(() => expect(learningsTab.getAttribute("aria-selected")).toBe("true"), WAIT);
    await screen.findByText("k/pending", {}, WAIT);

    // The status filter is a group of toggle buttons pressed with Space.
    const promoted = screen.getByRole("button", { name: "Promoted" });
    promoted.focus();
    await user.keyboard(" ");
    await screen.findByText("k/promoted", {}, WAIT);
    expect(promoted.getAttribute("aria-pressed")).toBe("true");
  });

  it("does not count the old namespace's total over the new one's queue", async () => {
    vi.mocked(countReview).mockImplementation(async (id: { namespace: string }) =>
      id.namespace === "ns-a" ? { total: 120 } : new Promise<ReviewCounts>(() => {}),
    );
    vi.mocked(listConflicts).mockImplementation(async (id: { namespace: string }) =>
      id.namespace === "ns-a"
        ? { rows: [conflict("a/one"), conflict("a/two")], next_before_version: 7 }
        : { rows: [conflict("b/one")], next_before_version: null },
    );
    seed("ns-a");
    render(<ReviewQueue />);
    expect(await screen.findByText("Flagged memories · 2 of 120 loaded", {}, WAIT)).toBeInTheDocument();
    seed("ns-b");
    await screen.findByText("value of b/one", {}, WAIT);
    expect(screen.queryByText(/of 120/)).toBeNull();
  });

  it("lists the queue in a table, says how many of the total it holds, and loads more", async () => {
    vi.mocked(countReview).mockResolvedValue({ total: 3 });
    vi.mocked(listConflicts).mockImplementation(async (_id, opts) =>
      opts?.before_version
        ? { rows: [conflict("k/three")], next_before_version: null }
        : { rows: [conflict("k/one"), conflict("k/two")], next_before_version: 7 },
    );
    seed("ns-a");
    render(<ReviewQueue />);
    await screen.findByText("value of k/one", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    expect(within(table).getAllByRole("row")).toHaveLength(3);
    expect(await screen.findByText("Flagged memories · 2 of 3 loaded", {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(within(table).getAllByRole("row")).toHaveLength(4), WAIT);
    expect(vi.mocked(listConflicts).mock.calls.at(-1)?.[1]?.before_version).toBe(7);
    expect(screen.getByText("3 of 3 loaded")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    // The last page took the button that held the focus: it goes to the first conflict added.
    expect(within(table).getByRole("button", { name: "k/three" })).toHaveFocus();

    // A row of the queue opens that conflict for a decision.
    await userEvent.click(within(table).getByRole("button", { name: "k/three" }));
    expect(screen.getByText("value of k/three")).toBeInTheDocument();
  });

  it("takes a decided conflict out of the queue", async () => {
    vi.mocked(countReview).mockResolvedValue({ total: 2 });
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [conflict("k/one"), conflict("k/two")],
      next_before_version: null,
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of k/one", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    const table = screen.getByRole("table", { name: "Conflicts" });
    await waitFor(() => expect(within(table).queryByRole("button", { name: "k/one" })).toBeNull(), WAIT);
    expect(within(table).getByRole("button", { name: "k/two" })).toBeInTheDocument();
    expect(screen.getByText("1 of 1 loaded")).toBeInTheDocument();
  });

  it("keeps a conflict decided while Load more reads out of the queue", async () => {
    vi.mocked(countReview).mockResolvedValue({ total: 3 });
    let answer: (v: { rows: ConflictRow[]; next_before_version: null }) => void = () => {};
    vi.mocked(listConflicts).mockImplementation(async (_id, opts) =>
      opts?.before_version
        ? new Promise((r) => (answer = r))
        : { rows: [conflict("k/one"), conflict("k/two")], next_before_version: 7 },
    );
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of k/one", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(within(table).queryByRole("button", { name: "k/one" })).toBeNull(), WAIT);
    await act(async () => answer({ rows: [conflict("k/three")], next_before_version: null }));
    await waitFor(() => expect(within(table).getByRole("button", { name: "k/three" })).toBeInTheDocument(), WAIT);
    expect(within(table).queryByRole("button", { name: "k/one" })).toBeNull();
    expect(within(table).getByRole("button", { name: "k/two" })).toBeInTheDocument();
  });

  it("keeps the page Load more added while a decision was out", async () => {
    vi.mocked(countReview).mockResolvedValue({ total: 3 });
    vi.mocked(listConflicts).mockImplementation(async (_id, opts) =>
      opts?.before_version
        ? { rows: [conflict("k/three")], next_before_version: null }
        : { rows: [conflict("k/one"), conflict("k/two")], next_before_version: 7 },
    );
    let decided: (v: never) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (decided = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of k/one", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    await userEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(within(table).getByRole("button", { name: "k/three" })).toBeInTheDocument(), WAIT);
    await act(async () => decided({ resolved: true, affected_memory_ids: [] } as never));
    await waitFor(() => expect(within(table).queryByRole("button", { name: "k/one" })).toBeNull(), WAIT);
    expect(within(table).getByRole("button", { name: "k/two" })).toBeInTheDocument();
    expect(within(table).getByRole("button", { name: "k/three" })).toBeInTheDocument();
  });

  it("deciding the last loaded conflict while more wait shows the queue loading, not 'No conflicts'", async () => {
    vi.mocked(countReview).mockResolvedValue({ total: 3 });
    let reads = 0;
    vi.mocked(listConflicts).mockImplementation(async () => {
      reads += 1;
      if (reads === 1) return { rows: [conflict("k/one")], next_before_version: 7 };
      return new Promise(() => {});
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of k/one", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    await waitFor(() => expect(reads).toBe(2), WAIT);
    expect(screen.queryByText("No conflicts")).toBeNull();
    expect(screen.getByLabelText("Loading conflicts")).toBeInTheDocument();
  });

  it.each(["server", "local decision"])("keeps older work reachable after the %s emptied a page", async (cause) => {
    const cursor = "1780000000000000051";
    const pair = pairOf("a", "b", 9);
    if (cause === "local decision") {
      vi.mocked(listConflicts).mockResolvedValueOnce({ rows: pair, next_before_version: null });
      vi.mocked(resolveConflict).mockResolvedValueOnce({
        resolved: true,
        affected_memory_ids: pair.map((row) => row.memory_id),
        total: 2,
      });
    }
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({
        rows: cause === "server" ? [] : pair,
        next_version_cursor: cursor,
        next_before_version: Number(cursor),
      })
      .mockResolvedValue({ rows: [conflict("older"), conflict("last")], next_before_version: null });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    if (cause === "local decision") await user.click(await screen.findByRole("button", { name: "Keep A" }, WAIT));
    await waitFor(() => expect(listConflicts).toHaveBeenCalledTimes(cause === "server" ? 1 : 2), WAIT);
    expect(screen.queryByText("No conflicts")).toBeNull();
    await user.click(await screen.findByRole("button", { name: "Load more" }, WAIT));
    expect(listConflicts).toHaveBeenLastCalledWith(
      expect.anything(),
      expect.objectContaining({ before_version: cursor }),
    );
    expect(await screen.findByText("value of older", {}, WAIT)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it.each(["first page", "last page", "after a decision", "after a decision without a count"])(
    "does not offer refresh for two memories in one fully loaded pair (%s)",
    async (stage) => {
      const pair = pairOf("d", "e", 4);
      const decide = stage.startsWith("after");
      vi.mocked(countReview).mockResolvedValue({ total: decide ? 4 : 2 });
      vi.mocked(listConflicts)
        .mockResolvedValueOnce(
          stage === "last page"
            ? { rows: pair.slice(0, 1), next_before_version: 8 }
            : { rows: decide ? [...pairOf("a", "b", 8), ...pair] : pair, next_before_version: null },
        )
        .mockResolvedValue({ rows: pair.slice(1), next_before_version: null });
      vi.mocked(resolveConflict).mockResolvedValue({
        resolved: true,
        affected_memory_ids: ["id-a", "id-b"],
        total: stage === "after a decision" ? 2 : null,
      });
      seed("ns-a", "admin");
      const user = userEvent.setup();
      render(<ReviewQueue />);
      await screen.findByRole("table", { name: "Conflicts" }, WAIT);
      if (stage === "last page") await user.click(screen.getByRole("button", { name: "Load more" }));
      if (decide) await user.click(screen.getByRole("button", { name: "Keep A" }));
      await screen.findByRole("button", { name: "d and e" }, WAIT);
      expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();
      expect(screen.getByText("1 of 1 loaded")).toBeInTheDocument();
      expect(screen.getByText(/Conflict 1 of 1 ·/)).toBeInTheDocument();
    },
  );

  it("offers a refresh when a new conflict arrives beyond the last page and another pair remains", async () => {
    const remaining = pairOf("d", "e", 4);
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: [...pairOf("a", "b", 8), ...remaining], next_before_version: null })
      .mockResolvedValue({ rows: [...pairOf("c", "a", 14), ...remaining], next_before_version: null });
    vi.mocked(countReview).mockResolvedValue({ total: 4, open_conflicts: 2 });
    vi.mocked(resolveConflict).mockResolvedValue({
      resolved: true,
      affected_memory_ids: ["id-a", "id-b"],
      open_conflicts: 2,
      total: 4,
    });
    seed("ns-a", "admin");
    const user = userEvent.setup();
    render(<ReviewQueue />);
    await user.click(await screen.findByRole("button", { name: "Keep A" }, WAIT));
    await screen.findByText("1 of 2 loaded", {}, WAIT);
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    const reason = () => screen.getByRole("textbox", { name: "Reason for the decision" });
    await user.type(reason(), "for this comparison");
    await user.click(screen.getByRole("button", { name: "Refresh conflicts" }));
    const added = await screen.findByRole("button", { name: "c and a" }, WAIT);
    expect(screen.getByRole("button", { name: "d and e" })).toHaveAttribute("aria-current", "true");
    expect(reason()).toHaveValue("for this comparison");
    expect(screen.getByText("2 of 2 loaded")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();
    await user.click(added);
    expect(screen.getByText("value of c")).toBeVisible();
    expect(reason()).toHaveValue("");
    expect(resolveConflict).toHaveBeenCalledTimes(1);
    expect(listConflicts).toHaveBeenCalledTimes(2);
  });

  it("offers refresh when a refill only returns the pair just settled and another pair was counted", async () => {
    const pair = pairOf("a", "b", 8);
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: pair, next_before_version: null })
      .mockResolvedValueOnce({ rows: pair, next_before_version: null })
      .mockResolvedValue({ rows: pairOf("new", "other", 15), next_before_version: null });
    vi.mocked(countReview).mockResolvedValue({ total: 2, open_conflicts: 1 });
    vi.mocked(resolveConflict).mockResolvedValue({
      resolved: true,
      affected_memory_ids: pair.map((r) => r.memory_id),
      total: 2,
      open_conflicts: 1,
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Keep A" }, WAIT));
    expect(listConflicts).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("No conflicts")).toBeNull();
    expect(screen.queryByRole("button", { name: "Keep A" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Refresh conflicts" }));
    expect(await screen.findByRole("button", { name: "new and other" }, WAIT)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Refresh conflicts" })).toBeNull();
    expect(resolveConflict).toHaveBeenCalledTimes(1);
  });

  it("waits for the conflict counted after the last page before announcing an empty queue", async () => {
    let finish: (v: { rows: ConflictRow[]; next_before_version: null }) => void = () => {};
    vi.mocked(listConflicts)
      .mockResolvedValueOnce({ rows: pairOf("a", "b", 5), next_before_version: null })
      .mockImplementationOnce(() => new Promise((resolve) => (finish = resolve)));
    vi.mocked(resolveConflict).mockResolvedValue({
      resolved: true,
      affected_memory_ids: ["id-a", "id-b"],
      open_conflicts: 1,
      total: 1,
    });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await userEvent.click(await screen.findByRole("button", { name: "Keep A" }, WAIT));
    await waitFor(() => expect(listConflicts).toHaveBeenCalledTimes(2), WAIT);
    expect(screen.queryByText("No conflicts")).toBeNull();
    expect(screen.getByLabelText("Loading conflicts")).toBeInTheDocument();
    // Someone else resolved the last one before the read. The list wins over the older count.
    await act(async () => finish({ rows: [], next_before_version: null }));
    expect(await screen.findByText("No conflicts", {}, WAIT)).toBeVisible();
    expect(listConflicts).toHaveBeenCalledTimes(2);
  });

  it("drops the backlog card after deciding the only conflict, once the count says zero", async () => {
    vi.mocked(countReview)
      .mockResolvedValueOnce({ total: 1 })
      .mockResolvedValue({
        total: 0,
        backlog: {
          pending_judgement: { plugin_captured: 0, caller_written: 0, unknown: 0 },
          resolver_judged: { plugin_captured: 0, caller_written: 0, unknown: 0 },
          cosine_only: { plugin_captured: 0, caller_written: 0, unknown: 0 },
        },
      });
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("k/one")], next_before_version: null });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of k/one", {}, WAIT);
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    expect(await screen.findByText("No conflicts", {}, WAIT)).toBeInTheDocument();
    await waitFor(() => expect(countReview).toHaveBeenCalledTimes(2), WAIT);
    expect(screen.queryByText(/captured/)).toBeNull();
  });

  it("holds the queue's picks and the reason while a decision is out", async () => {
    vi.mocked(countReview).mockResolvedValue({ total: 2 });
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [conflict("k/one"), conflict("k/two")],
      next_before_version: null,
    });
    let decided: (v: never) => void = () => {};
    vi.mocked(resolveConflict).mockImplementationOnce(() => new Promise((r) => (decided = r)));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await screen.findByText("value of k/one", {}, WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    await userEvent.click(screen.getByRole("button", { name: /Keep A/ }));
    expect(within(table).getByRole("button", { name: "k/two" })).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByLabelText("Reason for the decision")).toBeDisabled();
    await act(async () => decided({ resolved: true, affected_memory_ids: [] } as never));
    await waitFor(
      () => expect(within(table).getByRole("button", { name: "k/two" })).not.toHaveAttribute("aria-disabled"),
      WAIT,
    );
  });

  it("counts the queue under its heading and shows each conflict's time as a list time", async () => {
    vi.mocked(countReview).mockResolvedValue({ total: 4 });
    vi.mocked(listConflicts).mockResolvedValue({
      rows: [conflict("k/one"), conflict("k/two")],
      next_before_version: 7,
    });
    seed("ns-a");
    render(<ReviewQueue />);
    await screen.findByText("value of k/one", {}, WAIT);
    const heading = screen.getByRole("heading", { name: "Queue", level: 2 });
    await waitFor(() => expect(heading.parentElement).toHaveTextContent("2 of 4 loaded"), WAIT);
    const table = screen.getByRole("table", { name: "Conflicts" });
    expect(within(table).getAllByText("Sep 20")[0].tagName).toBe("TIME");
  });

  it("says a failed read failed, with Retry, never 'No conflicts'", async () => {
    vi.mocked(listConflicts).mockRejectedValueOnce(new ApiError({ status: 503, message: "down", requestId: "rq-5" }));
    seed("ns-a");
    render(<ReviewQueue />);
    expect(await screen.findByText("Couldn't load conflicts", {}, WAIT)).toBeInTheDocument();
    expect(screen.getByText(/rq-5/)).toBeInTheDocument();
    expect(screen.queryByText("No conflicts")).toBeNull();
    vi.mocked(listConflicts).mockResolvedValue({ rows: [conflict("k/one")], next_before_version: null });
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("value of k/one", {}, WAIT)).toBeInTheDocument();
  });

  it("says a failed exceptions read failed, with Retry", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAllowlist)
      .mockResolvedValueOnce({ rows: [exception("k/a", "k/b")] })
      .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await openExceptions();
    await userEvent.click(await screen.findByRole("button", { name: /Remove exception/ }, WAIT));
    expect(await screen.findByText("Couldn't load allowed exceptions", {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByText("No allowed exceptions")).toBeNull();
  });

  it.each(["unchanged", "replaced", "gone", "confirmed during refresh", "already removing"])(
    "keeps removal with its exception when another decision refreshes the list (%s)",
    async (state) => {
      const original = exception("k/a", "k/b");
      const latest = state === "replaced" ? { ...original, reason: "Different policy" } : { ...original };
      vi.mocked(listConflicts).mockResolvedValue({ rows: pairOf("first", "second", 8), next_before_version: null });
      let finish: () => void = () => {};
      vi.mocked(resolveConflict).mockImplementationOnce(
        () =>
          new Promise((done) => {
            finish = () => done({ resolved: true, affected_memory_ids: ["id-first", "id-second"], total: 0 });
          }),
      );
      let refresh: () => void = () => {};
      vi.mocked(listAllowlist)
        .mockResolvedValueOnce({ rows: [original] })
        .mockImplementationOnce(
          () =>
            new Promise((done) => {
              refresh = () => done({ rows: [exception("first", "second"), ...(state === "gone" ? [] : [latest])] });
            }),
        );
      let confirm: (answer: boolean) => void = () => {};
      confirmAction.mockImplementationOnce(() => new Promise<boolean>((done) => (confirm = done)));
      let removed: () => void = () => {};
      vi.mocked(removeAllowlist)
        .mockClear()
        .mockImplementationOnce(() => new Promise((done) => (removed = () => done({ removed: true }))));
      seed("ns-a", "admin");
      render(<ReviewQueue />);
      const user = userEvent.setup();
      await user.click(await screen.findByRole("button", { name: "Allow both" }, WAIT));
      await user.click(screen.getByRole("button", { name: "Exceptions" }));
      const button = "Remove exception k/a and k/b";
      await user.click(await screen.findByRole("button", { name: button }, WAIT));
      const signal = confirmAction.mock.calls[0][0].signal;
      if (state === "already removing") await act(async () => confirm(true));
      await act(async () => finish());
      expect(listAllowlist).toHaveBeenCalledTimes(2);
      if (state === "confirmed during refresh") {
        await act(async () => confirm(true));
        expect(removeAllowlist).not.toHaveBeenCalled();
      }
      await act(async () => refresh());
      await screen.findByRole("button", { name: "Remove exception first and second" }, WAIT);
      const stale = state === "replaced" || state === "gone";
      expect(signal?.aborted).toBe(stale);
      if (state === "already removing")
        expect(screen.getByRole("button", { name: button })).toHaveAttribute("aria-disabled", "true");
      await act(async () => confirm(true));
      expect(removeAllowlist).toHaveBeenCalledTimes(stale ? 0 : 1);
      if (!stale) await act(async () => removed());
      vi.mocked(removeAllowlist).mockReset();
    },
  );

  it.each(["unmount", "switch", "open conflicts"])(
    "cancels exception removal on %s before confirmation",
    async (leave) => {
      vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
      vi.mocked(listAllowlist).mockResolvedValue({ rows: [exception("k/a", "k/b")] });
      vi.mocked(removeAllowlist).mockClear();
      let confirm: (answer: boolean) => void = () => {};
      confirmAction.mockImplementationOnce(() => new Promise<boolean>((done) => (confirm = done)));
      seed("ns-a", "admin");
      const view = render(<ReviewQueue />);
      await openExceptions();
      await userEvent.click(await screen.findByRole("button", { name: /Remove exception/ }, WAIT));
      const signal = confirmAction.mock.calls.at(-1)?.[0].signal;
      if (leave === "unmount") view.unmount();
      else if (leave === "switch") seed("ns-b", "admin");
      else await userEvent.click(screen.getByRole("button", { name: "Open conflicts" }));
      await act(async () => confirm(true));
      expect(removeAllowlist).not.toHaveBeenCalled();
      expect(signal?.aborted).toBe(true);
    },
  );

  it("refreshes counts without a late removal message after leaving Exceptions", async () => {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAllowlist).mockResolvedValue({ rows: [exception("k/a", "k/b")] });
    let finish: () => void = () => {};
    vi.mocked(removeAllowlist)
      .mockClear()
      .mockImplementationOnce(() => new Promise((done) => (finish = () => done({ removed: true }))));
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await openExceptions();
    const button = await screen.findByRole("button", { name: /Remove exception/ }, WAIT);
    await userEvent.click(button);
    expect(removeAllowlist).toHaveBeenCalledTimes(1);
    expect(button).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(button);
    expect(removeAllowlist).toHaveBeenCalledTimes(1);
    seed("ns-b", "admin");
    const generation = useStore.getState().reviewDecisions;
    toast.mockClear();
    await act(async () => finish());
    expect(toast).not.toHaveBeenCalled();
    expect(useStore.getState().reviewDecisions).toBe(generation + 1);
  });

  it("words the Exceptions view for memories and definitions alike", async () => {
    vi.mocked(confirmAction).mockClear();
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listAllowlist).mockResolvedValueOnce({ rows: [exception("k/a", "k/b")] });
    seed("ns-a", "admin");
    render(<ReviewQueue />);
    await openExceptions();
    await userEvent.click(await screen.findByRole("button", { name: /Remove exception/ }, WAIT));
    expect(await screen.findByText("No allowed exceptions", {}, WAIT)).toBeInTheDocument();
    const explanation = screen.getByText(/Allow both for conflicting memories or definitions/);
    expect(explanation).toHaveTextContent("Only pairs with two different, nonempty keys appear here.");
    expect(explanation).toHaveTextContent(
      "If the memories share a key, the decision settles the conflict without saving an exception.",
    );
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Remove this exception?",
        message:
          "This removes the exception for k/a and k/b. Memories are checked again on their next write. Conflicting definitions need review again immediately.",
      }),
    );
  });

  // The first read waits 300 ms before its loader shows, like every loader
  // (ui/LoadingSkeleton), under the header row already in place.
  it("draws the queue's first read as the table's header over a skeleton", async () => {
    vi.mocked(listConflicts).mockReturnValue(new Promise(() => {}));
    seed("ns-a");
    render(<ReviewQueue />);
    const queue = await screen.findByRole("table", { name: "Conflicts" }, WAIT);
    expect(within(queue).queryByText("Loading data")).toBeNull();
    expect(within(queue).getByRole("status", { name: "Loading conflicts" })).toBeInTheDocument();
  });
});

// A curator's drafted answer in the Learnings tab: the list row and the curator's report
// are two reads of one candidate, and the review is drawn from both.
describe("ReviewQueue: a curator draft in Learnings", () => {
  const SHA = "d".repeat(64);
  const QUESTION = "what is the refund window for annual plans";
  const ANSWER = "An annual plan is refunded within thirty days of purchase.";
  // A passage that holds markup and a link: it is text, and is shown as written.
  const PASSAGE =
    'Plans: <b>annual</b> plans are refunded within thirty days. See <a href="https://example.com">terms</a>.';
  const QUOTED = "<b>annual</b> plans are refunded within thirty days";
  const start = PASSAGE.indexOf(QUOTED);

  const entry = (over: Partial<LearningEntry> = {}): LearningEntry => ({
    ...learning("curator/gap/3f9a1c20b7d4"),
    candidate_id: "candidate-1",
    proposed_value: ANSWER,
    supporter_count: 0,
    source_kind: "curator_draft",
    content_sha256: SHA,
    ...over,
  });
  const drafted = (over: Partial<CuratorDraft> = {}): CuratorDraft => ({
    candidate_id: "candidate-1",
    memory_key: "curator/gap/3f9a1c20b7d4",
    content_sha256: SHA,
    question: QUESTION,
    question_state: "current",
    source_uri: "kb://refunds.md",
    revision: 3,
    source_actor: "human:dana",
    source_class: "human",
    source_ingested_at: "2026-09-19T08:00:00.000Z",
    run_id: "cur-1799999940",
    evidence: { verdict: "found", reason: "", passage: PASSAGE, quote_spans: [[start, start + QUOTED.length]] },
    ...over,
  });

  /** The Learnings tab of an admin, over one pending draft and the report's entry for it. */
  async function open(draft: CuratorDraft | null, row: LearningEntry = entry(), role: "admin" | "writer" = "admin") {
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    vi.mocked(listLearnings).mockResolvedValue({ rows: [row] });
    vi.mocked(curatorStatus).mockResolvedValue(
      draft ? { drafts: { open: 1, cap: 20, items: [draft], unavailable: "" } } : {},
    );
    vi.mocked(reviewLearning).mockResolvedValue({
      candidate_id: "candidate-1",
      new_status: "promoted",
      promoted_to_shared: true,
    } as Awaited<ReturnType<typeof reviewLearning>>);
    seed("ns-a", role);
    // No review is open in the address a render before this one left.
    window.history.replaceState(null, "", QUEUE);
    // A person, as a server that states it answers `whoami`.
    act(() => useStore.setState({ whoami: { ...person, is_service_account: false } }));
    const user = userEvent.setup();
    // In <main>, as App draws the page: a button that leaves hands the focus to its h1 there.
    const view = render(
      <main id="main">
        <ReviewQueue />
      </main>,
    );
    await user.click(await screen.findByRole("tab", { name: /Learnings/ }, WAIT));
    return { user, ...view };
  }
  const opener = () => screen.findByRole("button", { name: "curator/gap/3f9a1c20b7d4" }, WAIT);

  beforeEach(() => {
    useStore.setState({ reviewWork: {} });
    resetReviewWork();
    window.history.replaceState(null, "", QUEUE);
    // The tests switch between the draft, its open report and a pending conflict.
    vi.mocked(readReviewWork)
      .mockReset()
      .mockResolvedValue(counted({ conflict: 1, learning: 1, report: 1 }));
    vi.mocked(countSuggestions).mockReset().mockResolvedValue({ links: 0, entities: 0 });
    for (const mock of [listConflicts, listLearnings, listAutoResolved, curatorStatus, reviewLearning])
      vi.mocked(mock).mockReset();
    vi.mocked(confirmAction).mockClear();
    // A toast another describe's test raised is not this one's.
    toast.mockClear();
    toastError.mockClear();
    vi.mocked(listAllowlist).mockResolvedValue({ rows: [] });
    vi.mocked(listAutoResolved).mockResolvedValue(page([]));
    resetNamespaceRoleCache();
    invalidateShared();
  });
  afterEach(() => {
    cleanup();
    vi.mocked(curatorStatus).mockReset();
    vi.mocked(curatorStatus).mockResolvedValue({});
    vi.mocked(getReport).mockReset();
    vi.mocked(getReport).mockResolvedValue({ found: false });
    vi.mocked(updateReport).mockReset();
    toast.mockClear();
    toastError.mockClear();
  }, 20_000);

  // Fails when the draft is drawn as an ordinary candidate, when its key opens nothing,
  // when the report is asked for more than the drafts in the list, or when a server without
  // the section loses the row.
  it("labels a curator draft and keeps its key as the opener", async () => {
    const { user, container } = await open(drafted());
    const key = await opener();
    expect(key).toHaveAttribute("aria-expanded", "false");
    const row = must(key.parentElement?.parentElement?.parentElement, "the draft's row");
    expect(within(row).getByText("Curator draft")).toBeInTheDocument();
    // The question is one line under the key; the answer and the passage wait for the review.
    expect(within(row).getByText(QUESTION)).toBeInTheDocument();
    expect(screen.queryByText(ANSWER)).toBeNull();
    expect(screen.queryByText("Quote found in the document")).toBeNull();
    // One read of the report, for the `drafts` section and the drafts in the list alone.
    expect(curatorStatus).toHaveBeenCalledTimes(1);
    expect(vi.mocked(curatorStatus).mock.calls[0][1]).toMatchObject({
      sections: ["drafts"],
      candidateIds: ["candidate-1"],
    });

    await user.click(key);
    expect(key).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByText(ANSWER, {}, WAIT)).toBeInTheDocument();
    expect(screen.getByText("kb://refunds.md")).toBeInTheDocument();
    expect(screen.getByText(/Revision 3 · written by human:dana \(human\)/)).toBeInTheDocument();
    expect(new URLSearchParams(window.location.search).get("candidate")).toBe("candidate-1");
    expect(await axeViolations(container)).toEqual([]);
    await user.click(key);
    expect(screen.queryByText(ANSWER)).toBeNull();
    expect(new URLSearchParams(window.location.search).get("candidate")).toBeNull();

    // The address that names the candidate opens its review.
    cleanup();
    vi.mocked(listConflicts).mockResolvedValue({ rows: [], next_before_version: null });
    window.history.replaceState(null, "", `${QUEUE}?tab=learnings&candidate=candidate-1`);
    render(<ReviewQueue />);
    await waitFor(() => {
      expect(screen.getByText(ANSWER)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "curator/gap/3f9a1c20b7d4" })).toHaveAttribute("aria-expanded", "true");
    }, WAIT);

    // A server without the section: the draft is an ordinary private candidate.
    cleanup();
    await open(null);
    expect(await screen.findByText("Drafted by the curator from a shared document", {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByText("Curator draft")).toBeNull();
    expect(screen.queryByRole("button", { name: "curator/gap/3f9a1c20b7d4" })).toBeNull();
  }, 20_000);

  // Fails when a draft whose report was not read offers a Promote that sends no hash, which
  // the server refuses.
  it("offers no acceptance of a draft whose evidence was not read", async () => {
    const { user } = await open(null);
    const promote = await screen.findByRole("button", { name: "Promote" }, WAIT);
    expect(promote).toHaveAttribute("aria-disabled", "true");
    expect(promote).toHaveAccessibleDescription(
      "The evidence of this curator draft has not been read, so it cannot be accepted here.",
    );
    await user.click(promote);
    expect(reviewLearning).not.toHaveBeenCalled();
    // A rejection sends no hash, so it stays.
    expect(screen.getByRole("button", { name: "Reject" })).not.toHaveAttribute("aria-disabled");
  }, 20_000);

  // Fails when the quote is not the marked text, when the passage's markup is drawn as
  // elements or its link can be followed, or when a question that is no longer kept shows
  // stale text.
  it("marks the quoted span in the passage as plain text", async () => {
    const { user } = await open(drafted());
    await user.click(await opener());
    const heading = await screen.findByText("Quote found in the document", {}, WAIT);
    const passage = must(heading.parentElement?.querySelector("p"), "the passage");
    expect(passage.textContent).toBe(PASSAGE);
    const marks = [...passage.querySelectorAll("mark")];
    expect(marks.map((m) => m.textContent)).toEqual([QUOTED]);
    // The markup is text: no element of the passage's own, and no link to follow.
    expect(passage.querySelector("b, a")).toBeNull();
    expect(screen.queryByRole("link", { name: "terms" })).toBeNull();

    // Spans count code points: a passage with a character outside the basic plane.
    cleanup();
    const wide = "𝒜 plan is refunded within thirty days.";
    await open(drafted({ evidence: { verdict: "found", passage: wide, quote_spans: [[2, 6]] } }));
    await userEvent.click(await opener());
    await screen.findByText("Quote found in the document", {}, WAIT);
    expect(must(document.querySelector("mark"), "the marked quote").textContent).toBe("plan");

    cleanup();
    await open(drafted({ question: null, question_state: "expired" }));
    await userEvent.click(await opener());
    expect((await screen.findAllByText("The question is no longer kept", {}, WAIT)).length).toBe(2);
    expect(screen.queryByText(QUESTION)).toBeNull();
  }, 20_000);

  // Fails when Accept sends a hash while the report read other text, when the reason is not
  // the control's description, when agreeing hashes do not send the list's hash, or when a
  // service account may accept.
  it("makes accept unavailable with the reason when the hashes differ", async () => {
    const { user } = await open(drafted({ content_sha256: "e".repeat(64) }));
    await user.click(await opener());
    const accept = await screen.findByRole("button", { name: "Accept" }, WAIT);
    expect(accept).toHaveAttribute("aria-disabled", "true");
    expect(accept).toHaveAccessibleDescription(
      "The draft changed since its evidence was read. Close and open it again.",
    );
    await user.click(accept);
    expect(reviewLearning).not.toHaveBeenCalled();
    // Closing it reads the list and the report again.
    const reads = vi.mocked(listLearnings).mock.calls.length;
    vi.mocked(curatorStatus).mockResolvedValue({
      drafts: { open: 1, cap: 20, items: [drafted()], unavailable: "" },
    });
    await user.click(await opener());
    await waitFor(() => expect(vi.mocked(listLearnings).mock.calls.length).toBeGreaterThan(reads), WAIT);
    await user.click(await opener());
    await waitFor(
      () => expect(screen.getByRole("button", { name: "Accept" })).not.toHaveAttribute("aria-disabled"),
      WAIT,
    );
    await user.click(screen.getByRole("button", { name: "Accept" }));
    await waitFor(
      () =>
        expect(reviewLearning).toHaveBeenCalledWith({ org: ORG, namespace: "ns-a" }, "candidate-1", "promote", "", SHA),
      WAIT,
    );

    // A service account administers the namespace and is no person.
    cleanup();
    vi.mocked(reviewLearning).mockClear();
    await open(drafted());
    act(() => useStore.setState({ whoami: { ...person, is_service_account: true } }));
    await userEvent.click(await opener());
    const refused = await screen.findByRole("button", { name: "Accept" }, WAIT);
    expect(refused).toHaveAttribute("aria-disabled", "true");
    expect(refused).toHaveAccessibleDescription("A human administrator must review the draft.");
    await userEvent.click(refused);
    expect(reviewLearning).not.toHaveBeenCalled();
  }, 20_000);

  // Fails when the single user of a local server, whose whoami carries no subject, is
  // refused a draft the server lets them decide.
  it("lets the single user of a local server accept a draft", async () => {
    vi.mocked(isSingleUser).mockReturnValue(true);
    onTestFinished(() => {
      vi.mocked(isSingleUser).mockReturnValue(false);
    });
    const { user } = await open(drafted());
    act(() => useStore.setState({ whoami: { authenticated: false } }));
    await user.click(await opener());
    const accept = await screen.findByRole("button", { name: "Accept" }, WAIT);
    expect(accept).not.toHaveAttribute("aria-disabled");
    await user.click(accept);
    await waitFor(
      () =>
        expect(reviewLearning).toHaveBeenCalledWith({ org: ORG, namespace: "ns-a" }, "candidate-1", "promote", "", SHA),
      WAIT,
    );
  }, 20_000);

  // Fails when a draft is rejected with no reason, when the field's hint does not say one is
  // needed, when a second dialog asks for it, or when the reason is not sent.
  it("needs a reason to reject a draft", async () => {
    const { user } = await open(drafted());
    await user.click(await opener());
    const reject = await screen.findByRole("button", { name: "Reject" }, WAIT);
    expect(reject).toHaveAttribute("aria-disabled", "true");
    expect(reject).toHaveAccessibleDescription("Give a reason for rejecting a curator draft.");
    await user.click(reject);
    expect(reviewLearning).not.toHaveBeenCalled();
    const field = screen.getByRole("textbox", { name: "Reason for the decision" });
    expect(field).toHaveAccessibleDescription("Required to reject a curator draft. Recorded in the audit trail.");
    expect(screen.getByText("A rejection cannot be undone.")).toBeInTheDocument();

    await user.type(field, "The handbook is out of date.");
    const ready = screen.getByRole("button", { name: "Reject" });
    expect(ready).not.toHaveAttribute("aria-disabled");
    await user.click(ready);
    await waitFor(
      () =>
        expect(reviewLearning).toHaveBeenCalledWith(
          { org: ORG, namespace: "ns-a" },
          "candidate-1",
          "reject",
          "The handbook is out of date.",
        ),
      WAIT,
    );
    expect(confirmAction).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
  }, 20_000);

  // Fails when a draft whose quote is gone still shows a passage or no advice, when a
  // changed document is not warned about, or when a check that could not run reads as safe.
  it("suggests rejecting when the evidence is gone", async () => {
    const gone = "The quoted text is no longer in the document this draft cites. Reject the draft.";
    for (const evidence of [
      { verdict: "not_in_cited_revision", reason: "" },
      { verdict: "unchecked", reason: "missing" },
    ]) {
      const { container } = await open(drafted({ evidence, source_actor: "", source_ingested_at: null }));
      await userEvent.click(await opener());
      // The lead-in is strong text in the alert, not a heading inside the list's row.
      const lead = await screen.findByText("The evidence is gone.", {}, WAIT);
      expect(lead.tagName).toBe("STRONG");
      expect(screen.getByText(gone)).toBeInTheDocument();
      expect(within(must(lead.closest<HTMLElement>('[role="status"]'), "the alert")).queryByRole("heading")).toBeNull();
      expect(screen.queryByText("Quote found in the document")).toBeNull();
      expect(document.querySelector("mark")).toBeNull();
      if (evidence.reason === "missing") expect(await axeViolations(container)).toEqual([]);
      cleanup();
    }

    await open(drafted({ evidence: { verdict: "unchecked", reason: "superseded" } }));
    await userEvent.click(await opener());
    const changed = await screen.findByText("The document changed since the draft.", {}, WAIT);
    expect(
      within(must(changed.closest<HTMLElement>('[role="status"]'), "the alert")).queryByRole("heading"),
    ).toBeNull();
    expect(screen.queryByText("The evidence is gone.")).toBeNull();
    cleanup();

    // Any other reason is said in the server's word, and the review says it was not checked.
    await open(drafted({ evidence: { verdict: "unchecked", reason: "too_large" } }));
    await userEvent.click(await opener());
    const unchecked = await screen.findByText("The evidence could not be checked.", {}, WAIT);
    const alert = must(unchecked.closest<HTMLElement>('[role="status"]'), "the alert");
    expect(within(alert).queryByRole("heading")).toBeNull();
    expect(within(alert).getByText("Reason: too_large")).toBeInTheDocument();
  }, 30_000);

  // A draft that answers a missing-knowledge report: its candidate names the report, and the
  // curator's entry for it holds no question.
  const REPORT_ID = "rep-7c1d";
  // A report's words with markup and a link in them: they are text, shown as written.
  const PROBLEM = 'Nothing says how long a <b>refund</b> takes. See <a href="https://example.com">here</a>.';
  const answering = () => entry({ source_resource_id: `report:${REPORT_ID}` });
  const reportDraft = () => drafted({ question: null, question_state: "current", report_id: REPORT_ID });
  const filed = (over: Partial<ReportDetail> = {}) => ({
    found: true,
    report: {
      report_id: REPORT_ID,
      version: 1,
      kind: "missing" as const,
      state: "taken" as const,
      reporter: "human:rin",
      created_at: "2026-09-18T08:00:00.000Z",
      updated_at: "2026-09-18T09:00:00.000Z",
      problem: PROBLEM,
      ...over,
    },
  });

  // Fails when a report's draft shows "The question is no longer kept", when the report's
  // words are drawn as markup, when the report is read before the review opens or for
  // another namespace, or when Accept is offered before the words are on screen.
  it("shows the report a draft answers", async () => {
    let answer: (value: Awaited<ReturnType<typeof getReport>>) => void = () => {};
    vi.mocked(getReport).mockReset();
    vi.mocked(getReport).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const { user, container } = await open(reportDraft(), answering());
    const key = await opener();
    expect(getReport).not.toHaveBeenCalled();
    expect(screen.queryByText("The question is no longer kept")).toBeNull();

    await user.click(key);
    await waitFor(() => expect(getReport).toHaveBeenCalledTimes(1), WAIT);
    expect(vi.mocked(getReport).mock.calls[0].slice(0, 2)).toEqual([{ org: ORG, namespace: "ns-a" }, REPORT_ID]);
    // While the report is read its words are not on screen, so nothing is accepted.
    const accept = await screen.findByRole("button", { name: "Accept" }, WAIT);
    expect(accept).toHaveAttribute("aria-disabled", "true");
    expect(accept).toHaveAccessibleDescription("The report this draft answers has not been read.");
    await user.click(accept);
    expect(reviewLearning).not.toHaveBeenCalled();

    await act(async () => answer(filed()));
    const words = await screen.findByText(PROBLEM, {}, WAIT);
    expect(words.querySelector("b, a")).toBeNull();
    expect(screen.queryByRole("link", { name: "here" })).toBeNull();
    expect(screen.getByText("Answers a report")).toBeInTheDocument();
    expect(screen.getByText("Reported by human:rin")).toBeInTheDocument();
    expect(screen.getByText("Taken")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open the report" })).toHaveAttribute(
      "href",
      expect.stringContaining(`tab=reports&report=${REPORT_ID}`),
    );
    expect(screen.queryByText("The question is no longer kept")).toBeNull();
    expect(screen.queryByText("Question")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
    // With the words on screen Accept sends the hash the list served.
    await waitFor(
      () => expect(screen.getByRole("button", { name: "Accept" })).not.toHaveAttribute("aria-disabled"),
      WAIT,
    );
    await user.click(screen.getByRole("button", { name: "Accept" }));
    await waitFor(() => expect(reviewLearning).toHaveBeenCalledTimes(1), WAIT);
    expect(vi.mocked(reviewLearning).mock.calls[0].slice(1)).toEqual(["candidate-1", "promote", "", SHA]);
  }, 30_000);

  // Fails when Accept is offered for a draft whose report the server no longer holds, when
  // the review shows a question's words for it, or when Reject is taken away with it.
  it("says the report is gone", async () => {
    vi.mocked(getReport).mockReset();
    vi.mocked(getReport).mockResolvedValue({ found: false });
    const { user } = await open(reportDraft(), answering());
    await user.click(await opener());
    // The block says it in the report's place; Accept's reason says it again.
    const block = must((await screen.findByText("Answers a report", {}, WAIT)).parentElement, "the report's block");
    expect(await within(block).findByText("The report is gone", {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByText("The question is no longer kept")).toBeNull();
    expect(screen.queryByRole("link", { name: "Open the report" })).toBeNull();
    const accept = screen.getByRole("button", { name: "Accept" });
    expect(accept).toHaveAttribute("aria-disabled", "true");
    expect(accept).toHaveAccessibleDescription("The report is gone");
    await user.click(accept);
    expect(reviewLearning).not.toHaveBeenCalled();
    // A rejection needs no report: with a reason it is sent.
    await user.type(screen.getByLabelText("Reason for the decision"), "the report was withdrawn");
    await user.click(screen.getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(reviewLearning).toHaveBeenCalledTimes(1), WAIT);
    expect(vi.mocked(reviewLearning).mock.calls[0].slice(1, 3)).toEqual(["candidate-1", "reject"]);
  }, 30_000);

  // Fails when a failed read of the report offers Accept, shows no Retry, or when a Retry
  // that answers does not show the report.
  it("keeps Accept unavailable when the report could not be read", async () => {
    vi.mocked(getReport).mockReset();
    vi.mocked(getReport)
      .mockRejectedValueOnce(new ApiError({ status: 503, message: "down" }))
      .mockResolvedValue(filed());
    const { user } = await open(reportDraft(), answering());
    await user.click(await opener());
    const retry = await screen.findByRole("button", { name: "Retry" }, WAIT);
    expect(screen.getByText(/Couldn't load the report/)).toBeInTheDocument();
    expect(screen.queryByText(PROBLEM)).toBeNull();
    const accept = screen.getByRole("button", { name: "Accept" });
    expect(accept).toHaveAttribute("aria-disabled", "true");
    expect(accept).toHaveAccessibleDescription("The report this draft answers has not been read.");
    await user.click(accept);
    expect(reviewLearning).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeInTheDocument();

    await user.click(retry);
    expect(await screen.findByText(PROBLEM, {}, WAIT)).toBeInTheDocument();
    expect(getReport).toHaveBeenCalledTimes(2);
    await waitFor(
      () => expect(screen.getByRole("button", { name: "Accept" })).not.toHaveAttribute("aria-disabled"),
      WAIT,
    );
  }, 30_000);

  // Accepting a draft that answers a report offers to resolve the report with the accepted
  // fact: a second call, sent by the page once the review is written.
  const TICK = "Resolve the report with this fact";
  const RESOLVED_LINE = "The draft is accepted and the report is resolved.";
  const STILL_OPEN = "The draft is accepted. The report is still open:";
  const SCOPE = { org: ORG, namespace: "ns-a" };
  // The draft as `learnings.list` serves it: under the curator's agent.
  const served = () => entry({ source_resource_id: `report:${REPORT_ID}`, agent: "loom-curator" });
  const written = (version: number) => ({ report_id: REPORT_ID, state: "resolved" as const, version });
  /** The resolve a draft's acceptance sends for the report read at `version`. */
  const reference = (version: number) => [
    SCOPE,
    REPORT_ID,
    {
      action: "resolve",
      resolution_kind: "memory",
      resolution_key: "curator/gap/3f9a1c20b7d4",
      resolution_agent: "loom-curator",
      expected_version: version,
    },
  ];
  const refusal = (status: number, code: string, message: string, detail: Record<string, unknown> = {}) =>
    new ApiError({ status, code, message, detail: { code, message, ...detail } });
  const conflict409 = () => refusal(409, "PRECONDITION_FAILED", "the report is at another version");

  /** The review of a draft that answers a report read as `report`, with Accept ready. The
   *  list read after a decision holds no pending draft. */
  async function reviewing(report: Partial<ReportDetail> = { state: "open", version: 4 }) {
    vi.mocked(getReport).mockReset();
    vi.mocked(getReport).mockResolvedValue(filed(report));
    const view = await open(reportDraft(), served());
    await view.user.click(await opener());
    await screen.findByText(PROBLEM, {}, WAIT);
    await waitFor(
      () => expect(screen.getByRole("button", { name: "Accept" })).not.toHaveAttribute("aria-disabled"),
      WAIT,
    );
    vi.mocked(listLearnings).mockResolvedValue({ rows: [] });
    return view;
  }
  const accept = () => screen.getByRole("button", { name: "Accept" });
  const notice = () => screen.findByRole("alert", {}, WAIT);

  // Fails when the reference is not the draft's key and agent, when `expected_version` is not
  // the version the review read, when a `resolution_revision` is sent, when the resolve goes
  // before the review, or when a review that fails still sends one.
  it("resolves the report after it accepts the draft", async () => {
    vi.mocked(updateReport).mockResolvedValue(written(5));
    const { user, container } = await reviewing();
    vi.mocked(reviewLearning).mockResolvedValue({
      candidate_id: "candidate-1",
      new_status: "promoted",
      promoted_to_shared: true,
      decided_at: "2026-09-20T00:00:00Z",
      report_id: REPORT_ID,
    });
    expect(screen.getByRole("checkbox", { name: TICK })).toBeChecked();
    expect(await axeViolations(container)).toEqual([]);

    await user.click(accept());
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(1), WAIT);
    expect(vi.mocked(reviewLearning).mock.calls).toEqual([[SCOPE, "candidate-1", "promote", "", SHA]]);
    // The whole body: the reference, the version read and no revision.
    expect(vi.mocked(updateReport).mock.calls[0]).toEqual(reference(4));
    expect(vi.mocked(reviewLearning).mock.invocationCallOrder[0]).toBeLessThan(
      vi.mocked(updateReport).mock.invocationCallOrder[0],
    );
    await waitFor(() => expect(toast).toHaveBeenCalledWith(RESOLVED_LINE, "ok"), WAIT);
    expect(toast).not.toHaveBeenCalledWith("Promoted", "ok");
    // The list is read again and the review closes with it.
    await waitFor(() => expect(screen.queryByRole("button", { name: "Accept" })).toBeNull(), WAIT);
    expect(screen.queryByRole("alert")).toBeNull();

    // A review that fails is shown as failed, and nothing else is sent.
    cleanup();
    vi.mocked(updateReport).mockClear();
    toast.mockClear();
    const again = await reviewing();
    vi.mocked(reviewLearning).mockReset();
    vi.mocked(reviewLearning).mockRejectedValue(conflict409());
    await again.user.click(accept());
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1), WAIT);
    expect(toastError.mock.calls[0][0]).toBe("Failed");
    expect(updateReport).not.toHaveBeenCalled();
    // The draft is not decided: Accept takes another press.
    await waitFor(() => expect(accept()).not.toHaveAttribute("aria-disabled"), WAIT);
    expect(toast).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).toBeNull();
  }, 30_000);

  // Fails when a second call is sent with the tick off.
  it("accepts without resolving when the tick is off", async () => {
    const { user } = await reviewing({ state: "taken", version: 2 });
    const tick = screen.getByRole("checkbox", { name: TICK });
    await user.click(tick);
    expect(tick).not.toBeChecked();
    await user.click(accept());
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Promoted", "ok"), WAIT);
    expect(reviewLearning).toHaveBeenCalledTimes(1);
    expect(updateReport).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).toBeNull();
  }, 30_000);

  // Fails when a report its maintainer asked about, a closed report or one that is gone gets
  // the tick, or when accepting beside such a report sends a resolve.
  it("offers no tick for a report that is not open", async () => {
    for (const state of ["needs_evidence", "resolved"] as const) {
      const { user } = await reviewing({ state, version: 3 });
      expect(screen.queryByRole("checkbox", { name: TICK })).toBeNull();
      await user.click(accept());
      await waitFor(() => expect(toast).toHaveBeenCalledWith("Promoted", "ok"), WAIT);
      expect(updateReport).not.toHaveBeenCalled();
      cleanup();
      toast.mockClear();
    }

    vi.mocked(getReport).mockReset();
    vi.mocked(getReport).mockResolvedValue({ found: false });
    const { user } = await open(reportDraft(), served());
    await user.click(await opener());
    const block = must((await screen.findByText("Answers a report", {}, WAIT)).parentElement, "the report's block");
    await within(block).findByText("The report is gone", {}, WAIT);
    expect(screen.queryByRole("checkbox", { name: TICK })).toBeNull();
  }, 40_000);

  // The answer of a server one release behind names no report. Fails when the second call
  // is skipped, or names another report than the one the reviewed draft names.
  it("resolves when the review's answer names no report", async () => {
    vi.mocked(updateReport).mockResolvedValue(written(5));
    const { user } = await reviewing();
    // `open` answers the review with no `report_id`.
    await user.click(accept());
    await waitFor(() => expect(toast).toHaveBeenCalledWith(RESOLVED_LINE, "ok"), WAIT);
    expect(vi.mocked(updateReport).mock.calls).toEqual([reference(4)]);
  }, 30_000);

  // Fails when a try after a version conflict sends the version the review read, when it
  // sends anything for a report that is no longer open, when a resolved try leaves the
  // notice of the failure, or when a "Try again" that leaves drops the focus to the page.
  it("reads the report again before it tries again", async () => {
    vi.mocked(updateReport).mockRejectedValueOnce(conflict409()).mockResolvedValue(written(7));
    const { user } = await reviewing();
    await user.click(accept());
    const alert = await notice();
    expect(alert).toHaveTextContent(`${STILL_OPEN} The report changed since it was read.`);
    expect(vi.mocked(updateReport).mock.calls).toEqual([reference(4)]);
    // The review reads its report again and closes with the list: the next read is the try's.
    await waitFor(() => expect(screen.queryByRole("button", { name: "Accept" })).toBeNull(), WAIT);

    // Another maintainer took the report since: the try names the version it reads now.
    vi.mocked(getReport).mockClear();
    vi.mocked(getReport).mockResolvedValue(filed({ state: "taken", version: 6 }));
    await user.click(within(alert).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(2), WAIT);
    expect(vi.mocked(getReport).mock.calls.map((call) => call.slice(0, 2))).toEqual([[SCOPE, REPORT_ID]]);
    expect(vi.mocked(updateReport).mock.calls[1]).toEqual(reference(6));
    expect(await screen.findByText(RESOLVED_LINE, {}, WAIT)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    // The button pressed left with the notice of the failure: the page's heading has the focus.
    expect(screen.getByRole("heading", { level: 1 })).toHaveFocus();

    // The report was closed since: the try sends nothing and the notice says the state.
    cleanup();
    vi.mocked(updateReport).mockReset();
    vi.mocked(updateReport).mockRejectedValue(conflict409());
    const closed = await reviewing();
    await closed.user.click(accept());
    const stale = await notice();
    vi.mocked(getReport).mockResolvedValue(filed({ state: "dismissed", version: 9 }));
    await closed.user.click(within(stale).getByRole("button", { name: "Try again" }));
    await waitFor(
      () => expect(stale).toHaveTextContent("The draft is accepted. The report's state is Dismissed."),
      WAIT,
    );
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(within(stale).queryByRole("button", { name: "Try again" })).toBeNull();
    expect(within(stale).getByRole("link", { name: "Open the report" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1 })).toHaveFocus();
  }, 40_000);

  // Fails when the notice of a resolve that failed leaves with the Learnings tab: its own
  // link opens Reports, and back on Learnings there would be no "Try again". Fails when a
  // try that ends while the tab is open again drops the focus of its button to the page.
  it("keeps the notice while another tab is open", async () => {
    vi.mocked(updateReport).mockRejectedValue(conflict409());
    const { user } = await reviewing();
    await user.click(accept());
    const alert = await notice();
    // The Reports tab opens no report over its list.
    vi.mocked(getReport).mockResolvedValue({ found: false });
    await user.click(within(alert).getByRole("link", { name: "Open the report" }));
    await waitFor(() => selected(/Reports/), WAIT);
    expect(new URLSearchParams(window.location.search).get("report")).toBe(REPORT_ID);
    expect(screen.queryByText(STILL_OPEN, { exact: false })).toBeNull();

    await user.click(screen.getByRole("tab", { name: /Learnings/ }));
    const back = await screen.findByText(STILL_OPEN, { exact: false }, WAIT);
    expect(back).toHaveTextContent(`${STILL_OPEN} The report changed since it was read.`);
    // The try the notice offers still resolves the report, at the version it reads.
    vi.mocked(getReport).mockResolvedValue(filed({ state: "open", version: 4 }));
    vi.mocked(updateReport).mockResolvedValue(written(5));
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText(RESOLVED_LINE, {}, WAIT)).toBeInTheDocument();
    expect(vi.mocked(updateReport).mock.calls).toEqual([reference(4), reference(4)]);

    // A resolve that fails while another tab is open leaves its notice too.
    cleanup();
    let refuse: (why: unknown) => void = () => {};
    vi.mocked(updateReport).mockReset();
    vi.mocked(updateReport).mockReturnValue(new Promise((_done, fail) => (refuse = fail)));
    const away = await reviewing();
    await away.user.click(accept());
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(1), WAIT);
    await away.user.click(screen.getByRole("tab", { name: /Conflicts/ }));
    await act(async () => refuse(conflict409()));
    await away.user.click(screen.getByRole("tab", { name: /Learnings/ }));
    expect(await notice()).toHaveTextContent(`${STILL_OPEN} The report changed since it was read.`);
    expect(toastError).not.toHaveBeenCalled();

    // A try that ends after the tab was left and opened again takes away the button drawn
    // there: the focus it holds goes to the page's heading.
    let read: (value: Awaited<ReturnType<typeof getReport>>) => void = () => {};
    vi.mocked(getReport).mockReset();
    vi.mocked(getReport).mockReturnValue(new Promise((done) => (read = done)));
    await away.user.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(getReport).toHaveBeenCalledTimes(1), WAIT);
    await away.user.click(screen.getByRole("tab", { name: /Conflicts/ }));
    await away.user.click(screen.getByRole("tab", { name: /Learnings/ }));
    const drawnAgain = await screen.findByRole("button", { name: "Try again" }, WAIT);
    act(() => drawnAgain.focus());
    expect(drawnAgain).toHaveFocus();
    await act(async () => read({ found: false }));
    expect(await notice()).toHaveTextContent(`${STILL_OPEN} The report is gone.`);
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(screen.getByRole("heading", { level: 1 })).toHaveFocus();
  }, 40_000);

  // Fails when a notice that changes moves under the notices filed after it.
  it("keeps each notice in its place while a try runs", async () => {
    vi.mocked(updateReport).mockRejectedValue(conflict409());
    let send: ReturnType<typeof useFactResolves>["send"] = async () => false;
    function Notices() {
      const resolves = useFactResolves(ORG, "ns-a");
      send = resolves.send;
      return <div>{resolves.notices}</div>;
    }
    render(<Notices />);
    for (const reportId of ["rep-1", "rep-2"])
      await act(async () => void (await send({ reportId, version: 1, key: "k", agent: "loom-curator" })));
    const order = () =>
      screen
        .getAllByRole("link", { name: "Open the report" })
        .map((link) => new URLSearchParams(link.getAttribute("href")?.split("?")[1]).get("report"));
    expect(order()).toEqual(["rep-1", "rep-2"]);

    // The read of the try stays out: the first notice is busy, in its place.
    let read: (value: Awaited<ReturnType<typeof getReport>>) => void = () => {};
    vi.mocked(getReport).mockReset();
    vi.mocked(getReport).mockReturnValue(new Promise((done) => (read = done)));
    const tries = () =>
      screen.getAllByRole("button", { name: "Try again" }).map((button) => button.getAttribute("aria-disabled"));
    await userEvent.click(screen.getAllByRole("button", { name: "Try again" })[0]);
    await waitFor(() => expect(tries()).toContain("true"), WAIT);
    expect(order()).toEqual(["rep-1", "rep-2"]);
    expect(tries()).toEqual(["true", null]);
    // And once the try has ended.
    await act(async () => read({ found: false }));
    await screen.findByText("The report is gone.", { exact: false }, WAIT);
    expect(order()).toEqual(["rep-1", "rep-2"]);
  }, 30_000);

  // Chaos: the server refuses the resolve. Fails when the acceptance is shown as failed, when
  // the refusal is hidden, when the reason is not the words of the server's reason code,
  // when a refusal with no known code hides the server's message, or when "Try again" does
  // not repeat the call.
  it("says the report is still open when the resolve is refused", async () => {
    vi.mocked(updateReport)
      .mockRejectedValueOnce(
        refusal(422, "VALIDATION_FAILED", "the newest revision is not accepted", { reason: "not_accepted" }),
      )
      .mockRejectedValueOnce(
        refusal(422, "VALIDATION_FAILED", "the fact is held by a review", { reason: "a_later_rule" }),
      )
      .mockResolvedValue(written(5));
    const { user, container } = await reviewing();
    const reads = vi.mocked(listLearnings).mock.calls.length;
    await user.click(accept());
    const alert = await notice();
    expect(alert).toHaveTextContent(`${STILL_OPEN} The newest revision is not accepted yet.`);
    // The acceptance stands: no failure is said of it, and the list is read again.
    expect(toastError).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    await waitFor(() => expect(vi.mocked(listLearnings).mock.calls.length).toBeGreaterThan(reads), WAIT);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Accept" })).toBeNull(), WAIT);
    expect(within(alert).getByRole("link", { name: "Open the report" })).toHaveAttribute(
      "href",
      expect.stringContaining(`tab=reports&report=${REPORT_ID}`),
    );
    expect(await axeViolations(container)).toEqual([]);

    // A code this build has no words for reads as the server's message.
    vi.mocked(getReport).mockResolvedValue(filed({ state: "open", version: 4 }));
    await user.click(within(alert).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(alert).toHaveTextContent(`${STILL_OPEN} the fact is held by a review.`), WAIT);
    expect(updateReport).toHaveBeenCalledTimes(2);
    // A try that leaves its button in the notice leaves the focus on it.
    expect(within(alert).getByRole("button", { name: "Try again" })).toHaveFocus();

    await user.click(within(alert).getByRole("button", { name: "Try again" }));
    expect(await screen.findByText(RESOLVED_LINE, {}, WAIT)).toBeInTheDocument();
    expect(vi.mocked(updateReport).mock.calls).toEqual([reference(4), reference(4), reference(4)]);
    // The notice leaves when it is dismissed.
    await user.click(screen.getByRole("button", { name: /dismiss|close/i }));
    expect(screen.queryByText(RESOLVED_LINE)).toBeNull();
  }, 40_000);

  // Chaos: the server says to retry later. Fails when the acceptance is shown as failed, when
  // the notice drops the server's retry line or offers no "Try again", or when a report that
  // is gone at the next try still offers one.
  it("says the report is still open on a retry-later answer", async () => {
    const busy = refusal(503, "OVERLOADED", "not every replica stores a report's reference; retry after the rollout", {
      category: "capacity",
      retryable: true,
      retry_after_s: 30,
    });
    vi.mocked(updateReport).mockRejectedValue(busy);
    const { user } = await reviewing();
    await user.click(accept());
    const alert = await notice();
    // The words the resolve dialog shows for the same answer.
    expect(alert).toHaveTextContent(`${STILL_OPEN} ${resolveFailureWords(busy, "reference")}`);
    expect(alert).toHaveTextContent("retry after the rollout");
    expect(toastError).not.toHaveBeenCalled();
    expect(within(alert).getByRole("button", { name: "Try again" })).toBeInTheDocument();

    vi.mocked(getReport).mockResolvedValue({ found: false });
    await user.click(within(alert).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(alert).toHaveTextContent(`${STILL_OPEN} The report is gone.`), WAIT);
    expect(within(alert).queryByRole("button", { name: "Try again" })).toBeNull();
    expect(updateReport).toHaveBeenCalledTimes(1);
  }, 30_000);

  // Stress: Accept is pressed again while each call is on its way. Fails when a press sends a
  // second review or a second resolve, or when Accept is available before both have ended.
  it("sends one review and one resolve when Accept is pressed twice", async () => {
    type Reviewed = Awaited<ReturnType<typeof reviewLearning>>;
    let reviewed: (value: Reviewed) => void = () => {};
    let resolved: (value: ReturnType<typeof written>) => void = () => {};
    vi.mocked(updateReport).mockReturnValue(new Promise((done) => (resolved = done)));
    const { user } = await reviewing();
    vi.mocked(reviewLearning).mockReset();
    vi.mocked(reviewLearning).mockReturnValue(new Promise((done) => (reviewed = done)));

    await user.dblClick(accept());
    await waitFor(() => expect(accept()).toHaveAttribute("aria-disabled", "true"), WAIT);
    expect(accept()).toHaveAccessibleDescription("Wait for the change that is being made.");
    await user.click(accept());
    expect(reviewLearning).toHaveBeenCalledTimes(1);
    expect(updateReport).not.toHaveBeenCalled();

    await act(async () => reviewed({ candidate_id: "candidate-1", new_status: "promoted" } as Reviewed));
    await waitFor(() => expect(updateReport).toHaveBeenCalledTimes(1), WAIT);
    // The review is written and the resolve is on its way: Accept still sends nothing.
    expect(accept()).toHaveAttribute("aria-disabled", "true");
    await user.dblClick(accept());
    await act(async () => resolved(written(5)));
    await waitFor(() => expect(toast).toHaveBeenCalledWith(RESOLVED_LINE, "ok"), WAIT);
    expect(reviewLearning).toHaveBeenCalledTimes(1);
    expect(updateReport).toHaveBeenCalledTimes(1);
  }, 30_000);

  // Both calls have ended and the accepted draft is still listed, while the list is read
  // again. Fails when a press there sends a second review or a second resolve, whose version
  // is the one read before the first and would read as a report that is still open; fails
  // when a list read that still holds the draft leaves its decisions unavailable, or offers
  // to resolve again the report the first resolve closed.
  it("sends nothing more until the list is read again", async () => {
    vi.mocked(updateReport).mockResolvedValue(written(5));
    const { user } = await reviewing();
    let listed: (value: { rows: LearningEntry[] }) => void = () => {};
    vi.mocked(listLearnings).mockReturnValue(new Promise((done) => (listed = done)));
    // What the report reads as once the resolve is written.
    vi.mocked(getReport).mockResolvedValue(filed({ state: "resolved", version: 5 }));

    await user.click(accept());
    await waitFor(() => expect(toast).toHaveBeenCalledWith(RESOLVED_LINE, "ok"), WAIT);
    expect(accept()).toHaveAttribute("aria-disabled", "true");
    // The review reads its report again, then waits for the list.
    expect(await screen.findByText("Resolved", {}, WAIT)).toBeInTheDocument();
    expect(accept()).toHaveAccessibleDescription("Wait for the change that is being made.");
    await user.click(accept());
    expect(reviewLearning).toHaveBeenCalledTimes(1);
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).toBeNull();

    // A read behind the write still lists the draft: its review takes a decision again,
    // beside the report as it is now. A resolved report gets no tick and no second resolve.
    await act(async () => listed({ rows: [served()] }));
    await waitFor(() => expect(accept()).not.toHaveAttribute("aria-disabled"), WAIT);
    expect(screen.queryByRole("checkbox", { name: TICK })).toBeNull();
    await user.click(accept());
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Promoted", "ok"), WAIT);
    expect(reviewLearning).toHaveBeenCalledTimes(2);
    expect(updateReport).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).toBeNull();
  }, 30_000);

  // A reviewer's own words for the draft, with markup in them: they are text.
  const OWN = "An annual plan is refunded within <b>thirty</b> days of purchase, on request.";
  const SAME = "Change the text, or accept the draft as it is.";
  const save = () => screen.getByRole("button", { name: "Save rewrite" });
  const ownText = () => screen.getByRole("textbox", { name: "Your text" });
  const rewrittenAnswer = () =>
    ({
      candidate_id: "candidate-1",
      new_status: "rejected",
      decision: "rewritten",
      memory_id: "mem-1",
      promoted_to_shared: false,
      decided_at: "2026-09-20T00:00:00Z",
    }) as Awaited<ReturnType<typeof reviewLearning>>;
  /** The open rewrite field of a review, holding `OWN`. */
  async function rewriting(user: ReturnType<typeof userEvent.setup>) {
    await user.click(await screen.findByRole("button", { name: "Rewrite" }, WAIT));
    await user.clear(ownText());
    await user.type(ownText(), OWN);
  }

  // Fails when the field is not filled with the draft's text, when Save rewrite sends no
  // text, another hash than the list's or the reason typed for a rejection, when Cancel
  // sends anything, when the toast is not "Rewritten", or when the list is not read again.
  it("rewrites a draft and closes it", async () => {
    const { user, container } = await open(drafted());
    await user.click(await opener());
    await user.type(screen.getByRole("textbox", { name: "Reason for the decision" }), "wrong words");
    await user.click(await screen.findByRole("button", { name: "Rewrite" }, WAIT));
    expect(ownText()).toHaveValue(ANSWER);
    expect(ownText()).toHaveAccessibleDescription(
      "Saved as your own fact, citing the draft's document. The draft is closed and its wording is not served.",
    );
    expect(await axeViolations(container)).toEqual([]);
    // The field takes the place of Accept, Reject and Rewrite; Cancel brings them back.
    expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("textbox", { name: "Your text" })).toBeNull();
    expect(screen.getByRole("button", { name: "Accept" })).toBeInTheDocument();
    expect(reviewLearning).not.toHaveBeenCalled();

    await rewriting(user);
    expect(save()).not.toHaveAttribute("aria-disabled");
    vi.mocked(reviewLearning).mockResolvedValue(rewrittenAnswer());
    vi.mocked(listLearnings).mockResolvedValue({ rows: [] });
    const reads = vi.mocked(listLearnings).mock.calls.length;
    await user.click(save());
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Rewritten", "ok"), WAIT);
    // The whole call: no reason, the hash the list served, and the text as typed.
    expect(vi.mocked(reviewLearning).mock.calls).toEqual([[SCOPE, "candidate-1", "rewrite", "", SHA, OWN]]);
    expect(updateReport).not.toHaveBeenCalled();
    await waitFor(() => expect(vi.mocked(listLearnings).mock.calls.length).toBeGreaterThan(reads), WAIT);
    // The list holds no pending draft now: the review closes with it.
    await waitFor(() => expect(screen.queryByRole("button", { name: "Rewrite" })).toBeNull(), WAIT);
    expect(screen.queryByRole("textbox", { name: "Your text" })).toBeNull();
  }, 30_000);

  // Fails when a rewritten draft reads "Rejected", when a plain rejection reads "Rewritten"
  // or offers a fact, when the fact is opened under another id or scope than the row's, or
  // when a fact that is gone opens the drawer or says nothing.
  it("shows a rewritten draft as rewritten, with its fact", async () => {
    const decided = { status: "rejected" as const, decided_at: "2026-09-21T00:00:00Z", decided_by: "human:dana" };
    const rewritten = entry({
      ...decided,
      decision: "rewritten",
      memory_id: "mem-1",
      decision_reason: "rewritten:mem-1",
    });
    const rejected = entry({
      ...decided,
      candidate_id: "candidate-2",
      memory_key: "curator/gap/aaaa00000000",
      decision: "rejected",
      decision_reason: "out of date",
    });
    const { user } = await open(null);
    vi.mocked(listLearnings).mockResolvedValue({ rows: [rewritten, rejected] });
    await user.click(screen.getByRole("button", { name: "Rejected or rewritten" }));
    // A decided row: its key sits in the row's heading line.
    const row = (key: string) => must(screen.getByText(key).parentElement?.parentElement, `the row of ${key}`);
    await screen.findByText("curator/gap/aaaa00000000", {}, WAIT);
    const first = row("curator/gap/3f9a1c20b7d4");
    const second = row("curator/gap/aaaa00000000");
    expect(within(first).getByText(/^Rewritten/)).toHaveTextContent(/by human:dana/);
    expect(within(first).queryByText(/^Rejected/)).toBeNull();
    expect(within(second).getByText(/^Rejected/)).toHaveTextContent(/by human:dana/);
    expect(within(second).queryByRole("button", { name: "Open the fact" })).toBeNull();

    const fact = {
      found: true,
      memory_id: "mem-1",
      namespace: "ns-a",
      memory_key: "curator/gap/3f9a1c20b7d4",
      agent: "loom-curator",
      user_id: "-",
      session_id: "-",
      value: null,
      version: 1,
      pinned: false,
      created_at: null,
    };
    vi.mocked(getMemoryById).mockReset();
    vi.mocked(getMemoryById).mockResolvedValue(fact);
    onTestFinished(() => {
      act(() => useStore.getState().inspect(null));
    });
    const openFact = within(first).getByRole("button", { name: "Open the fact" });
    await user.click(openFact);
    await waitFor(() => expect(useStore.getState().inspectedMemoryKey).toBe("curator/gap/3f9a1c20b7d4"), WAIT);
    expect(useStore.getState().inspectedAgent).toBe("loom-curator");
    expect(vi.mocked(getMemoryById).mock.calls[0].slice(0, 2)).toEqual([ORG, "mem-1"]);
    expect(screen.queryByText("The fact is no longer stored.")).toBeNull();

    // The fact was deleted, or is served from another namespace now.
    for (const gone of [
      { ...fact, found: false },
      { ...fact, namespace: "ns-b" },
    ]) {
      act(() => useStore.getState().inspect(null));
      vi.mocked(getMemoryById).mockResolvedValue(gone);
      await user.click(openFact);
      expect(await within(first).findByText("The fact is no longer stored.", {}, WAIT)).toBeInTheDocument();
      expect(useStore.getState().inspectedMemoryKey).toBeNull();
      vi.mocked(getMemoryById).mockResolvedValue(fact);
      await user.click(openFact);
      await waitFor(() => expect(within(first).queryByText("The fact is no longer stored.")).toBeNull(), WAIT);
    }
  }, 30_000);

  // Fails when Save rewrite sends the draft's own text, a blank text or one the server
  // refuses for its length, when a caller who cannot accept may save, or when a draft whose
  // evidence was read for other text is rewritten.
  it("makes save unavailable for the draft's own text and for a caller who cannot accept", async () => {
    const { user } = await open(drafted());
    await user.click(await opener());
    await user.click(await screen.findByRole("button", { name: "Rewrite" }, WAIT));
    expect(save()).toHaveAttribute("aria-disabled", "true");
    expect(save()).toHaveAccessibleDescription(SAME);
    await user.click(save());
    // The draft's text with space around it is still the draft's.
    await user.type(ownText(), "  ");
    expect(save()).toHaveAccessibleDescription(SAME);
    await user.clear(ownText());
    expect(save()).toHaveAccessibleDescription("Write the fact's text.");
    await user.click(save());
    await user.click(ownText());
    await user.paste("a".repeat(2001));
    expect(save()).toHaveAccessibleDescription("The text is 2,001 characters; the most is 2,000.");
    await user.click(save());
    expect(reviewLearning).not.toHaveBeenCalled();
    await user.clear(ownText());
    await user.type(ownText(), OWN);
    expect(save()).not.toHaveAttribute("aria-disabled");

    // A service account administers the namespace and is no person.
    act(() => useStore.setState({ whoami: { ...person, is_service_account: true } }));
    expect(save()).toHaveAttribute("aria-disabled", "true");
    expect(save()).toHaveAccessibleDescription("A human administrator must review the draft.");
    await user.click(save());
    expect(reviewLearning).not.toHaveBeenCalled();

    // The report read other text than the list: no hash names what the reviewer read.
    cleanup();
    const other = await open(drafted({ content_sha256: "e".repeat(64) }));
    await other.user.click(await opener());
    await rewriting(other.user);
    expect(save()).toHaveAccessibleDescription(
      "The draft changed since its evidence was read. Close and open it again.",
    );
    await other.user.click(save());
    expect(reviewLearning).not.toHaveBeenCalled();
  }, 40_000);

  // Fails when a refused rewrite loses the reviewer's text, closes the field, says nothing,
  // or leaves Save rewrite unavailable.
  it("keeps the text when the server refuses", async () => {
    const { user } = await open(drafted());
    await user.click(await opener());
    await rewriting(user);
    const words = "a row of this namespace already states this text, so no fact was written; reject the draft";
    vi.mocked(reviewLearning).mockReset();
    vi.mocked(reviewLearning).mockRejectedValue(refusal(409, "PRECONDITION_FAILED", words));
    await user.click(save());
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1), WAIT);
    // The server's words are what the toast is given.
    expect(toastError.mock.calls[0][0]).toBe("Failed");
    expect((toastError.mock.calls[0][1] as ApiError).message).toBe(words);
    expect(toast).not.toHaveBeenCalled();
    expect(ownText()).toHaveValue(OWN);
    await waitFor(() => expect(save()).not.toHaveAttribute("aria-disabled"), WAIT);
    // The draft is not decided: the next press sends the same text again.
    vi.mocked(reviewLearning).mockResolvedValue(rewrittenAnswer());
    await user.click(save());
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Rewritten", "ok"), WAIT);
    expect(vi.mocked(reviewLearning).mock.calls.map((call) => call[5])).toEqual([OWN, OWN]);
  }, 30_000);

  // A rewrite of a draft that answers a report resolves the report with the reviewer's fact,
  // by the tick and the call an acceptance uses. Fails when the resolve is not sent, names
  // another fact, goes before the review, or when its notice says the draft was accepted.
  it("resolves the report after it saves a rewrite", async () => {
    vi.mocked(updateReport).mockResolvedValue(written(5));
    const { user } = await reviewing();
    await rewriting(user);
    expect(screen.getByRole("checkbox", { name: TICK })).toBeChecked();
    vi.mocked(reviewLearning).mockResolvedValue({ ...rewrittenAnswer(), report_id: REPORT_ID });
    await user.click(save());
    await waitFor(
      () => expect(toast).toHaveBeenCalledWith("The draft is rewritten and the report is resolved.", "ok"),
      WAIT,
    );
    expect(vi.mocked(reviewLearning).mock.calls).toEqual([[SCOPE, "candidate-1", "rewrite", "", SHA, OWN]]);
    expect(vi.mocked(updateReport).mock.calls).toEqual([reference(4)]);
    expect(vi.mocked(reviewLearning).mock.invocationCallOrder[0]).toBeLessThan(
      vi.mocked(updateReport).mock.invocationCallOrder[0],
    );
    expect(toast).not.toHaveBeenCalledWith("Rewritten", "ok");

    // A resolve that is refused leaves the rewrite standing, and the notice says which it was.
    cleanup();
    toast.mockClear();
    vi.mocked(updateReport).mockReset();
    vi.mocked(updateReport).mockRejectedValue(conflict409());
    const again = await reviewing();
    await rewriting(again.user);
    await again.user.click(save());
    expect(await notice()).toHaveTextContent(
      "The draft is rewritten. The report is still open: The report changed since it was read.",
    );
    expect(toast).not.toHaveBeenCalled();

    // With the tick off the rewrite is sent alone.
    cleanup();
    vi.mocked(updateReport).mockReset();
    vi.mocked(reviewLearning).mockClear();
    const alone = await reviewing();
    await rewriting(alone.user);
    await alone.user.click(screen.getByRole("checkbox", { name: TICK }));
    await alone.user.click(save());
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Rewritten", "ok"), WAIT);
    expect(updateReport).not.toHaveBeenCalled();
  }, 60_000);
});
