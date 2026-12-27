import { lazy, Suspense, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { create } from "zustand";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Icon, type IconName } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  acceptResolverSuggestions,
  type ResolverAcceptItem,
  type ResolverAcceptResult,
  listConflicts,
  resolveConflict,
  listAllowlist,
  removeAllowlist,
  listLearnings,
  reviewLearning,
  listAutoResolved,
  autoResolvedNow,
  listUnsuperseded,
  auditInstant,
  CLEAN_UP_REASONS,
  isSingleUser,
  autoResolveReasonText,
  type AutoResolvedRow,
  type ConflictRow,
  type ConflictBacklog,
  type ConflictSourceCounts,
  type AllowlistRow,
  type ResolveDecision,
  type LearningEntry,
  type LearningStatus,
  proposeRevision,
  type RevisionSuggestion,
  getMemoryById,
  listAuditLog,
  parseAuditSubject,
  type AuditEntry,
  storedToken,
  countReview,
  type ReviewCounts,
} from "../../api";
import { curatorStatus, type CuratorDraft } from "../../api/curator";
import { LABELLED_KIND, settles, type KindCount, type ReviewWork } from "../../api/reviewWork";
import {
  countSuggestions,
  SUGGESTION_KIND,
  ENTITY_SUGGESTION_KIND,
  type SuggestionCounts,
} from "../../api/suggestionCount";
import { CuratorPanel } from "./Curator";
import {
  ACCEPTED_AND_RESOLVED,
  CuratorDraftPanel,
  DRAFT_NEEDS_PERSON,
  DRAFT_NOT_READ,
  REWRITTEN_AND_RESOLVED,
  RewrittenFact,
  useFactResolves,
  type FactResolve,
} from "./CuratorDraftReview";
import { DuplicatesPanel } from "./Duplicates";
import { queueReadSignal } from "./queueReadSignal";
import { ProposalsPanel } from "./Proposals";
import { restateNoteOf, restateOf, useRestates } from "./restates";
import {
  readReviewCounts,
  reviewDecided,
  STEWARDSHIP_ITEM_KEYS,
  setViewParam,
  urlParam,
  useIdentity,
  useStore,
} from "../../lib/state";
import { useUrlParam } from "../../lib/useUrlParam";
import { Panel } from "../../components/ui/Panel";
import { LoadingSkeleton, PageHeader, SectionHeading, Summary, TabTrigger, Unavailable } from "../../components/ui";
import { Skeleton, TableSkeleton } from "../../components/Skeleton";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { ListToolbar } from "../../components/ui/ListToolbar";
import { BusyButton } from "../../components/ui/BusyButton";
import { JOB_KEY_MISSING, RESOLVER_OFF, useHealthProblems } from "../../components/ProblemsBanner";
import { ScopeBadge } from "../../components/ScopeBadge";
import { toast, toastError } from "../../components/Toast";
import { confirmAction } from "../../components/ConfirmDialog";
import { bringBack } from "../../lib/bringBack";
import { focusViewHeading, keyedTarget } from "../../lib/place";
import { ApiError } from "../../lib/errors";
import { fmtInt, formatValue, truncate, SENSITIVE_READ_BY_KEY } from "../../lib/format";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { useNamespaceRoleRead, type NamespaceRole } from "../../lib/namespaceRole";
import { PAGE_OP_MIN_ROLE, callReason, needsLine, type GatedNamespaceOp } from "../../lib/callReason";
import { useOpReason } from "../../lib/useOpReason";
import { GatedIconButton } from "../../components/ui/GatedIconButton";
import { canCall } from "../../lib/canCall";
import { forgetShared, readAfterDecision, shared } from "../../lib/sharedReads";
import { listReviewQueue } from "../../api/reviewQueue";
import { memoryReadLimits } from "../../lib/readScope";
import { useRowNav } from "../../lib/useRowNav";
import { drawnRows, MORE_SHOWN, useShowMore } from "../../lib/useShowMore";
import {
  acceptAdds,
  deleteAdds,
  LOADING as UPSTREAM_LOADING,
  restingNow,
  restOnThis,
  TAB as UPSTREAM_TAB,
} from "../../lib/upstream";
import { useRestingOn } from "../../lib/useRestingOn";
import { useMemoryById } from "../../lib/useMemoryById";
import { isMemoryNamespace } from "../../lib/namespace";
import { PageContainer } from "../../layout/PageContainer";
import { docsText } from "../../lib/docsText";
import { learningSource } from "../../lib/learningWords";

// The Meetings and chat tab's code loads when the tab first opens, with its rows' quotes and
// review actions.
/** The namespace's conflict counts (`countReview`), once per 25 s for every asker: the
 *  Conflicts tab reads them, and reads them again after each decision. `fresh` counts
 *  now instead of answering from the replica's cache, and drops the answer held; an asker
 *  that does not ask fresh takes the newest answer held, fresh or not. */
function sharedReviewCount(id: { org: string; namespace: string }, fresh = false): Promise<ReviewCounts> {
  const key = `review_count:${id.org}/${id.namespace}`;
  if (fresh) forgetShared(key);
  return shared(key, 25_000, () => countReview({ org: id.org, namespace: id.namespace }, { fresh }));
}

/** Keep the two permission scopes separate and invalidate both after a decision. */
function sharedSuggestionCount(
  id: { org: string; namespace: string },
  entityAdmin: boolean,
): Promise<SuggestionCounts> {
  const key = `review_work:suggestions:${entityAdmin}:${id.org}/${id.namespace}`;
  return shared(key, 25_000, () => readAfterDecision(key, (fresh) => countSuggestions(id, fresh, entityAdmin)));
}

const DiscussionReviewTab = lazy(() => import("./DiscussionReview").then((m) => ({ default: m.DiscussionReviewTab })));
// The Stewardship tab's code loads when the tab first opens: in the page's chunk its words
// and its client would be one more file the boot chunk names for every page load.
const StewardshipPanel = lazy(() => import("./Stewardship").then((m) => ({ default: m.StewardshipPanel })));
// The Skills tab's code loads the same way, with the Skills page's client it lists through.
const SkillDraftsPanel = lazy(() => import("./SkillDrafts").then((m) => ({ default: m.SkillDraftsPanel })));
// The Document drafts tab's code loads the same way, with its client.
const DocumentDraftsPanel = lazy(() => import("./DocumentDrafts").then((m) => ({ default: m.DocumentDraftsPanel })));
// The Schema checks tab's code loads the same way, with the list's client.
const SchemaChecksPanel = lazy(() => import("./SchemaChecks").then((m) => ({ default: m.SchemaChecksPanel })));
// The Reports tab's code loads the same way, with its client and the report dialog.
const ReportsPanel = lazy(() => import("./Reports").then((m) => ({ default: m.ReportsPanel })));
// The Definitions tab's code loads the same way, with the client the memory drawer shares.
const DefinitionsPanel = lazy(() => import("./Definitions").then((m) => ({ default: m.DefinitionsPanel })));
// The Corrections view's code loads the same way, with its client and the correction's view.
const CorrectionsPanel = lazy(() => import("./Corrections").then((m) => ({ default: m.CorrectionsPanel })));
// The Upstream changes tab's code loads the same way, with its client and Compare.
const UpstreamChangesPanel = lazy(() =>
  import("./UpstreamChangesTab").then((m) => ({ default: m.UpstreamChangesPanel })),
);

// The Entity suggestions tab's code loads the same way, with the entity client.
const EntitySuggestionsPanel = lazy(() =>
  import("./EntitySuggestionsTab").then((m) => ({ default: m.EntitySuggestionsPanel })),
);
// The Suggestions tab's code loads the same way, with its client.
const SuggestionsPanel = lazy(() => import("./SuggestionsTab").then((m) => ({ default: m.SuggestionsPanel })));
// The Other tab's code loads the same way, with the worklist card's sections it shows.
const OtherDecisionsPanel = lazy(() => import("./OtherDecisions").then((m) => ({ default: m.OtherDecisionsPanel })));
const LinkAuditsPanel = lazy(() => import("./LinkAudits").then((m) => ({ default: m.LinkAuditsPanel })));
// The Labelled outputs tab's code loads the same way, with its client and the declassify
// dialog.
const LabelledOutputsPanel = lazy(() => import("./LabelledOutputs").then((m) => ({ default: m.LabelledOutputsPanel })));

/**
 * Review queue — what waits for a person in a namespace, in two groups.
 *
 * To decide: a tab per queue, with its count, shown while something waits in it, while it is
 * open, or when the address asks for it. The counts are the namespace.worklist counts
 * (`sharedReviewWork`) the sidebar's badge sums, and the kinds and links Loom suggested, a
 * worklist count of their own (`sharedSuggestionCount`), since those counts and the badge
 * leave them out. A queue whose kinds the caller's role is not shown is left out, and one
 * the role reads but does not settle says who does.
 *   - Conflicts:   pairs of memories that disagree on a value
 *   - Proposals:   facts on trial, accepted or rejected by hand
 *   - Suggestions: what agents ask a person to change on pinned and protected memories,
 *                  then the kinds and links Loom suggested from coding sessions, each
 *                  decided by a writer
 *   - Skills:      the skill drafts that wait, each opened on its skill's page, where it is
 *                  decided
 *   - Document drafts: agents' edits of the namespace's documents held under Agent drafts,
 *                  each opened in the Library, where it is published or rejected
 *   - Duplicates:  memories stored as a duplicate of another, the documents that hold the same
 *                  content, and the repairs
 *   - Definitions: the names whose definitions differ, then the shared definitions, each with
 *                  whether it is governed
 *   - Reports:     the problems people flagged and the Corrections view, where an
 *                  investigation opens with its stages, evidence and cost
 *   - Upstream changes: the memories that rest on a memory that changed, one group per
 *                  changed upstream, each settled by edge
 *   - Entity suggestions: the pairs of entity addresses that may name one entity, each
 *                  with its evidence, decided by a namespace admin after a dry run
 *   - Meetings and chat: the decisions of meetings and threads no person confirmed yet,
 *                  newest meeting first, and those marked wrong
 *   - Link audits: samples of a source extractor's links, labelled correct or incorrect by
 *                  an admin until the extractor's links may be read as strong
 *   - Learnings:   the candidates the seeders proposed for promotion, with the curator's
 *                  drafted answers
 *   - Labelled outputs: the rows a run derived that stay hidden behind the namespaces it
 *                  read, for a caller who holds a declassify role or answers for a target,
 *                  each declassified after a dry run; also the one tab of a namespace that
 *                  holds no memory
 *   - Other:       what else waits for a decision, by kind, each row opening where it is
 *                  settled
 *
 * Browse: what a person reads, each tab there for a role that reads it.
 *   - Auto-resolved: memories Loom retired on its own (`memory.auto_supersede`), each
 *                  with an Undo (`memory.restore`)
 *   - Conflicts: includes the pairs an admin allowed to coexist, even with none pending
 *   - Stewardship: who answers for each shared memory, and what keeps a steward from acting
 *   - Schema checks: every schema check attached in the namespace, by state, each opened
 *                  on its document or its memory
 *   - Curator:     the proposal queue in counts, the facts to look at again, the startup
 *                  budget and the pins (admin only)
 */

type QueueTab =
  | "conflicts"
  | "meetings_chat"
  | "learnings"
  | "auto"
  | "exceptions"
  | "proposals"
  | "suggestions"
  | "skills"
  | "document_drafts"
  | "duplicates"
  | "definitions"
  | "stewardship"
  | "schema_checks"
  | "reports"
  | "curator"
  | "corrections"
  | "upstream"
  | "link_audits"
  | "entity_suggestions"
  | "labelled"
  | "other";
const TAB_HELP: Partial<Record<QueueTab, string>> = {
  auto: "Check why Loom retired a memory and whether to undo the decision. Links open the current version of each available memory.",
  conflicts:
    "Check whether two similar memories disagree. Choose which one to keep, or allow both if they apply in different situations. See Exceptions for pairs already allowed.",
  exceptions: "An exception keeps two memories or definitions that disagree. Remove it to check the pair again.",
  stewardship:
    "Schedule checks for information that can go stale. For example, have Support review the refund policy every 90 days. Skip one-off meeting notes.",
  schema_checks:
    "Catch outdated database instructions. If a saved query uses orders.total and the column changes, a schema check flags the memory or document that mentions it.",
  curator:
    "Choose what to review next. Curator checks this namespace when you open the page. Opening a finding leaves the memory unchanged.",
  definitions:
    "Agree on what a term means when agents answer questions. If Sales counts active customers over 30 days and Finance uses 90, label each definition with its team.",
  reports:
    "Track problems people flag in memories and documents. Take a report to investigate it, ask for evidence or record a resolution. See Corrections for agent investigations.",
  corrections:
    "Review what an agent investigated and which changes it proposes. A correction can start from a report or from other evidence, such as a run.",
};

// A direct link names the exact view. Both views share one tab and one place in the worklist.
function parentTab(view: QueueTab | null): QueueTab | null {
  return view === "exceptions" ? "conflicts" : view === "corrections" ? "reports" : view;
}

const QUEUE_TABS: Record<QueueTab, string> = {
  conflicts: "Conflicts",
  meetings_chat: "Meetings and chat",
  learnings: "Learnings",
  auto: "Auto-resolved",
  exceptions: "Exceptions",
  proposals: "Proposals",
  suggestions: "Suggestions",
  skills: "Skills",
  document_drafts: docsText("ui.review.tab"),
  duplicates: "Duplicates",
  definitions: "Definitions",
  stewardship: "Owners & review dates",
  schema_checks: "Schema checks",
  reports: "Reports",
  curator: "Curator",
  corrections: "Corrections",
  upstream: UPSTREAM_TAB,
  link_audits: "Link audits",
  entity_suggestions: "Entity suggestions",
  labelled: "Labelled outputs",
  other: "Other",
};

const HOW_TO: Partial<Record<QueueTab, { title: string; steps: string[] }>> = {
  stewardship: {
    title: "Who can review an item?",
    steps: [
      "An admin selects Add for review here or chooses Owners & review dates from a shared memory or document’s menu.",
      "Choose a person with direct writer or admin access and set a review interval of 30 to 730 days. A backup owner covers existing items when their owner cannot act.",
      "A person you choose from Members sees the item under Mine. If you name a synced group, only the backup owner sees it under Mine.",
      "A signed-in writer or admin selects Review to confirm the content, ask for evidence or request a correction. Review history shows who checked which version and when. An agent can prepare the review. Only a person can record it.",
    ],
  },
  schema_checks: {
    title: "How to check a saved query",
    steps: [
      "Open the shared memory or document preview and expand Schema check. An admin chooses Attach check and selects a registered ClickHouse source.",
      "Name the database, table and column the instructions rely on. Add the expected type if it matters. Loom reads the schema without running the saved query.",
      "A writer or admin can choose Run check. Drift means something no longer matches. Open the result, check the query and update the instructions or the check.",
    ],
  },
  definitions: {
    title: "How agents use definitions",
    steps: [
      "Ask your agent to save each meaning as a definition for the whole namespace. Give each one a separate key, such as definition/active-sales and definition/active-finance, and the same term, such as active customer.",
      "Choose Applies to for each meaning to specify its team, product or dates. If the difference is a mistake, open the memory and correct it.",
      "An admin can choose Share with every agent here from the memory’s menu. When an agent searches memory for the term or one of its aliases, the approved definition comes first.",
    ],
  },
  reports: {
    title: "How to report a problem",
    steps: [
      "With writer access, open the memory or document that gave the wrong answer and choose Report a problem. Explain what is wrong and include the correct source if you know it.",
      "For a missing answer, choose Report missing knowledge. For example, ask the team to add the return window for online orders.",
      "An admin takes the report and records the outcome. If an agent investigates, open the report to see its linked corrections. Filing a report leaves the original content unchanged.",
    ],
  },
  corrections: {
    title: "When to review a correction",
    steps: [
      "Use Awaiting review to find changes proposed by an agent. Open a correction to check its inputs, evidence and proposed edits.",
      "Compare the proposed text with the source before approving or rejecting the plan. An investigation can also end without proposing changes.",
      "Use Reports for the original problem and its resolution. A report can be handled directly, without an agent investigation.",
    ],
  },
};

function ReviewGuide({ view }: { view: QueueTab }) {
  const guide = HOW_TO[view];
  if (!guide) return null;
  return (
    <details className="mb-4 text-sm">
      <Summary>{guide.title}</Summary>
      <ol className="mt-2 mb-0 max-w-2xl list-decimal space-y-2 pl-5 text-text-muted">
        {guide.steps.map((step) => (
          <li key={step}>{step}</li>
        ))}
      </ol>
    </details>
  );
}

/** The worklist kinds with no tab of their own, which the Other tab lists. */
export const OTHER_KINDS = [
  "user_contradicted",
  "misleading_memory",
  "evidence_changed",
  "stale_section",
  "stale_term",
  "stale_verification",
  "review",
  "suite_draft",
  "channel_pending_notice",
  "question",
];

/** The worklist's counts with that of the kinds and links Loom suggested, which its read
 *  leaves out (`REVIEW_KINDS`); a writer decides those. Null until both are read; that count
 *  is not known when it could not be read. */
function withSuggestions(work: ReviewWork | "failed" | undefined, n: number | null | undefined): Work {
  if (work === undefined) return null;
  if (work === "failed" || n === null) return work;
  return n === undefined
    ? null
    : { ...work, counts: { ...work.counts, [SUGGESTION_KIND]: { n, capped: false, settleRole: "writer" } } };
}

/** The worklist's counts with the open entity suggestions', counted for a namespace admin
 *  alone (`admin`): to any other role the kind is not shown. Null until the count is read;
 *  a count that could not be read is not known. */
function withEntitySuggestions(work: Work, admin: boolean, n: number | null | undefined): Work {
  if (work === null || work === "failed") return work;
  if (!admin) return { ...work, hidden: [...work.hidden, ENTITY_SUGGESTION_KIND] };
  if (n === undefined) return null;
  if (n === null) return work;
  return {
    ...work,
    counts: { ...work.counts, [ENTITY_SUGGESTION_KIND]: { n, capped: false, settleRole: "admin" } },
  };
}

/** The To decide tabs in order, each with the worklist kinds it lists. `own`: the op with
 *  which a caller below the settling role may still decide some of them (a writer its own
 *  session memories, an opener its correction, a participant a meeting's decisions). */
const DECIDE: readonly { tab: QueueTab; kinds: readonly string[]; icon: IconName; own?: GatedNamespaceOp }[] = [
  { tab: "conflicts", kinds: ["conflict"], icon: "warning" },
  { tab: "proposals", kinds: ["proposal"], icon: "question", own: "memory.proposal_decide" },
  { tab: "suggestions", kinds: ["change_request", SUGGESTION_KIND], icon: "share-network" },
  { tab: "skills", kinds: ["skill_draft"], icon: "puzzle-piece", own: "skill.review" },
  { tab: "document_drafts", kinds: ["document_draft"], icon: "document" },
  { tab: "duplicates", kinds: ["duplicate"], icon: "copy" },
  { tab: "definitions", kinds: ["definition_dispute", "live_operation"], icon: "book" },
  { tab: "reports", kinds: ["report", "correction", "answer_report"], icon: "flag" },
  { tab: "upstream", kinds: ["upstream_changed", "names_replaced"], icon: "tree-structure" },
  { tab: "entity_suggestions", kinds: [ENTITY_SUGGESTION_KIND], icon: "connect" },
  { tab: "meetings_chat", kinds: ["discussion_decision"], icon: "chat", own: "decision.review" },
  { tab: "learnings", kinds: ["learning", "curator_draft"], icon: "sparkle" },
  { tab: "link_audits", kinds: ["extractor_audit_due"], icon: "check-in-circle" },
  { tab: "labelled", kinds: [LABELLED_KIND], icon: "lock" },
  { tab: "other", kinds: OTHER_KINDS, icon: "list-bulleted" },
];
/** The To decide tabs that also show history (exceptions, duplicate repairs and merges,
 *  the Definitions list, the Reports history, the Corrections history, the decisions marked
 *  wrong, every extractor's audit): with nothing waiting they are under Browse, with no
 *  count. Meetings and chat is there once a decision is marked wrong, or while it is open. */
const ALSO_BROWSED: readonly QueueTab[] = [
  "conflicts",
  "duplicates",
  "definitions",
  "reports",
  "meetings_chat",
  "link_audits",
  "labelled",
];
/** The Browse tabs in order. */
const BROWSE: readonly { tab: QueueTab; icon: IconName }[] = [
  { tab: "auto", icon: "flash" },
  { tab: "stewardship", icon: "user" },
  { tab: "schema_checks", icon: "database" },
  { tab: "curator", icon: "light-bulb" },
];
const GROUPS = [
  { value: "decide", label: "To decide" },
  { value: "browse", label: "Browse" },
];

// A task stays in one place even when its tab moves between Browse and To decide.
const REVIEW_TASKS: readonly [QueueTab, string][] = [
  ["curator", "Find what needs attention first"],
  ["proposals", "Decide whether to share a suggested memory"],
  ["conflicts", "Check possible disagreements"],
  ["exceptions", "Revisit a pair allowed to coexist"],
  ["duplicates", "Compare copies of the same information"],
  ["auto", "See why a memory was retired"],
  ["stewardship", "Schedule a review or see who last checked an item"],
  ["schema_checks", "Check the tables and columns a saved query uses"],
  ["definitions", "Clarify a term with several meanings"],
  ["skills", "Review a teammate’s skill before publication"],
  ["reports", "Report missing knowledge or investigate an error"],
  ["corrections", "Check a proposed fix and its evidence"],
];

const NEEDS_NAMESPACE = "Needs a token that can read the whole namespace.";
const LINK_SCOPE =
  "Accepting a link needs access to the whole namespace. Writers can still accept individual kinds and reject suggestions.";
const NARROW_TASKS: Partial<Record<QueueTab, string>> = {
  reports: NEEDS_NAMESPACE,
  corrections: NEEDS_NAMESPACE,
  stewardship: NEEDS_NAMESPACE,
  schema_checks: NEEDS_NAMESPACE,
  curator: NEEDS_NAMESPACE,
  definitions: NEEDS_NAMESPACE,
  exceptions: NEEDS_NAMESPACE,
  skills: NEEDS_NAMESPACE,
  labelled: NEEDS_NAMESPACE,
  upstream: NEEDS_NAMESPACE,
  entity_suggestions: NEEDS_NAMESPACE,
  meetings_chat: NEEDS_NAMESPACE,
  learnings: NEEDS_NAMESPACE,
  other: NEEDS_NAMESPACE,
  suggestions: LINK_SCOPE,
  proposals: "Decisions need a token that can read the whole namespace.",
  conflicts: "You can check conflicts in scope. Resolving them needs a token that can read the whole namespace.",
  duplicates: "Checking duplicate memories needs a token that can read the whole namespace.",
  auto: "The audit history and undo need a token that can read the whole namespace.",
};

const NEEDS_USER =
  "This list needs a token for one specific user or the whole namespace. It cannot choose a user or session for you.";
const UNBOUND_TASKS = {
  ...NARROW_TASKS,
  conflicts: NEEDS_USER,
  proposals: `To read your own proposals, use a token for one specific user. ${NARROW_TASKS.proposals}`,
  auto: NEEDS_USER,
  suggestions: NEEDS_USER,
};

function ReviewTasks({
  onPick,
  access,
}: {
  onPick: (tab: QueueTab) => void;
  access: Partial<Record<QueueTab, string | null>>;
}) {
  const [open, setOpen] = useState(false);
  const guide = useRef<HTMLDetailsElement>(null);
  const taskId = useId();
  return (
    <details
      ref={guide}
      className="min-w-0 text-sm open:w-full max-sm:max-w-32 max-sm:open:max-w-none"
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <Summary>Find a queue by task</Summary>
      {open && (
        <nav aria-label="Review tasks" className="mt-3 grid gap-x-6 gap-y-3 sm:grid-cols-2 xl:grid-cols-3">
          {REVIEW_TASKS.map(([destination, task]) => (
            <div key={destination}>
              <Link
                component="button"
                type="button"
                size="sm"
                className="whitespace-normal text-left"
                aria-label={task}
                aria-describedby={`${taskId}-${destination}`}
                onClick={() => {
                  if (guide.current) guide.current.open = false;
                  onPick(destination);
                  focusViewHeading();
                }}
              >
                <span className="block">
                  {task}
                  <span id={`${taskId}-${destination}`} className="block text-xs text-text-muted">
                    <span className="block">{QUEUE_TABS[destination]}</span>{" "}
                    {access[destination] && <span className="block">{access[destination]}</span>}
                  </span>
                </span>
              </Link>
            </div>
          ))}
        </nav>
      )}
    </details>
  );
}

/** The worklist's answer for the page: null until it is read, `failed` when it could not be. */
type Work = ReviewWork | "failed" | null;

/** The answer on a namespace that holds no memory, whose worklist is not read: every memory
 *  queue is shown none. */
const NO_MEMORY_WORK: ReviewWork = {
  counts: {},
  hidden: DECIDE.flatMap((d) => (d.tab === "labelled" ? [] : d.kinds)),
  unknown: [],
};

/** What a To decide tab holds by `work`: `hidden` when the caller's role is shown none of
 *  its kinds, `unknown` when no count is known, or the total is a floor of 0 (a read cut
 *  short before it found any), else its count and whether that is a floor; null until the
 *  answer is read. */
export function tabWork(work: Work, kinds: readonly string[]): "hidden" | "unknown" | KindCount | null {
  if (work === null) return null;
  if (work === "failed") return "unknown";
  const shown = kinds.filter((k) => !work.hidden.includes(k));
  if (shown.length === 0) return "hidden";
  // A known positive count is still a lower bound when another kind could not be counted.
  const counted = shown.map((k) => work.counts[k]).filter(Boolean);
  const n = counted.reduce((sum, k) => sum + k.n, 0);
  const capped = counted.length < shown.length || counted.some((k) => k.capped);
  return n === 0 && capped ? "unknown" : { n, capped, settleRole: "" };
}

/** Whether the Reports tab's count is answer reports alone: the knowledge reports are
 *  counted, exactly, as none. A count that failed, is unknown or is a floor may hide some. */
export function onlyAnswerReports(work: Work): boolean {
  if (work === null || work === "failed") return false;
  const reports = work.counts.report;
  return reports?.n === 0 && !reports.capped && (work.counts.answer_report?.n ?? 0) > 0;
}

/** Whether a To decide tab's count says something waits in it. */
const waits = (w: ReturnType<typeof tabWork> | undefined): w is KindCount =>
  w !== null && typeof w === "object" && w.n > 0;
function countNotice(
  work: Work,
  wholeNamespace: boolean,
  tabs: readonly { tab: QueueTab; kinds: readonly string[]; work: ReturnType<typeof tabWork> }[],
  reports: ReturnType<typeof tabWork>,
  corrections: ReturnType<typeof tabWork>,
): string | null {
  if (!wholeNamespace) return "This token can read only part of the namespace. Queue counts are unavailable.";
  if (work === "failed") return "Queue counts are unavailable. Open a list to check for work.";
  const unknown = tabs.flatMap((d) => {
    // The sidebar supplies the Labelled outputs count separately.
    if (d.tab === "labelled") return d.work === "unknown" ? [QUEUE_TABS.labelled] : [];
    // A known count for one list can mask a missing count on another.
    if (d.tab !== "reports") {
      const missing = d.kinds.filter((k) => tabWork(work, [k]) === "unknown");
      if (!missing.length) return [];
      if (d.tab === "suggestions" && missing.length === 1) {
        const list = missing[0] === SUGGESTION_KIND ? "links and kinds" : "change requests";
        return [`${QUEUE_TABS.suggestions} (${list})`];
      }
      return [QUEUE_TABS[d.tab]];
    }
    const missing: string[] = [];
    if (reports === "unknown") missing.push(QUEUE_TABS.reports);
    if (corrections === "unknown") missing.push(QUEUE_TABS.corrections);
    return missing;
  });
  if (!unknown.length) return null;
  return `Counts unavailable for ${unknown.join(", ")}. Open ${unknown.length === 1 ? "the list" : "each list"} to check for work.`;
}

function viewLabel(label: string, count: ReturnType<typeof tabWork>) {
  return waits(count) ? `${label} (${fmtInt(count.n)}${count.capped ? "+" : ""})` : label;
}

/** Who decides a tab's kinds, for a role that reads them and settles none; null otherwise.
 *  Where the role still decides some of them (`own`), it names who decides the rest. */
export function whoDecides(
  work: Work,
  kinds: readonly string[],
  role: NamespaceRole | null,
  namespace: string,
  own = false,
) {
  if (work === null || work === "failed" || role === null) return null;
  const roles = kinds.flatMap((k) => (work.counts[k]?.settleRole ? [work.counts[k].settleRole] : []));
  if (roles.length === 0 || roles.some((r) => settles(role, r))) return null;
  if (own && kinds.includes("skill_draft"))
    return "You can approve another writer’s draft and publish your own draft after an admin approves it.";
  return `${roles.includes("writer") ? "A writer" : "An admin"} of ${namespace} decides ${own ? "the rest" : "these"}.`;
}

function isQueueTab(v: string | null): v is QueueTab {
  return v !== null && Object.hasOwn(QUEUE_TABS, v);
}

/** The tab the address asks for: its `tab`, else Corrections when it names a `correction`,
 *  else Proposals when it names a proposal's `key`; null when it asks for none. */
function readTab(): QueueTab | null {
  const tab = urlParam("tab");
  if (isQueueTab(tab)) return tab;
  if (urlParam("correction") !== null) return "corrections";
  return urlParam("key") === null ? null : "proposals";
}

export function ReviewQueue() {
  const identity = useIdentity();
  const scopeKey = `${identity.org}/${identity.namespace}`;
  const whoami = useStore((s) => s.whoami);
  const queueRole = useNamespaceRoleRead(identity.namespace);
  const { role } = queueRole;
  const roleKnown = !!whoami && !queueRole.loading;
  // The worklist's counts: the namespace's latest answer, whoever read it (this page, or
  // the sidebar's badge, which draws the same one), read again after each decision.
  const decisions = useStore((s) => s.reviewDecisions);
  const held = useStore((s) => s.reviewWork[scopeKey]);
  // A token narrowed below the namespace is refused the worklist, as the sidebar's badge
  // knows: it is not asked, nor are the suggestions counted, and every tab shows with no
  // count. The memory lists send no user or session ID, so only the token can supply it.
  const { readScope, pinned } = memoryReadLimits(storedToken(), whoami);
  const wholeNamespace = !readScope;
  const readsMemory = wholeNamespace || (readScope === "own_user" && pinned);
  const narrowTasks = readsMemory ? NARROW_TASKS : UNBOUND_TASKS;
  // A namespace that holds no memory (a collection, a code index) has no memory queue: the
  // page lists its labelled outputs alone, and reads no worklist count.
  const myNamespaces = useStore((s) => s.myNamespaces);
  const memory = isMemoryNamespace(identity.namespace, myNamespaces);
  // The labelled outputs: counted by the sidebar's poll for a caller whose whoami says it
  // reviews some, and offered to it and to a namespace's admin, who reaches the targets it
  // answers for from there.
  const declassifies = whoami?.declassifies === true;
  const labelledCount = useStore((s) => s.adminBadges?.labelled);
  // Count with each sidebar refresh and after each decision. Only an admin can see entities.
  const entityReason = callReason("entity.suggestions", queueRole, whoami, identity.namespace);
  const entityAdmin = entityReason === null;
  const [suggested, setSuggested] = useState<(SuggestionCounts & { scope: string; entityAdmin: boolean }) | null>(null);
  useAbortableEffect(
    (_signal, live) => {
      if (!wholeNamespace || !memory) return;
      const scope = `${identity.org}/${identity.namespace}`;
      sharedSuggestionCount(identity, entityAdmin).then(
        (counts) => live() && setSuggested({ scope, entityAdmin, ...counts }),
        () => live() && setSuggested({ scope, entityAdmin, links: null, entities: null }),
      );
    },
    [identity.org, identity.namespace, decisions, wholeNamespace, held, entityAdmin, memory],
  );
  const here = suggested?.scope === scopeKey && suggested.entityAdmin === entityAdmin ? suggested : null;
  const suggestedHere = here?.links;
  const entityHere = here?.entities;
  const work: Work = useMemo(
    () =>
      !memory
        ? NO_MEMORY_WORK
        : wholeNamespace
          ? withEntitySuggestions(withSuggestions(held, suggestedHere), entityAdmin, entityHere)
          : "failed",
    [memory, wholeNamespace, held, suggestedHere, entityAdmin, entityHere],
  );
  // The namespace whose counts this visit read: the tab the page opens on is picked from
  // them, not from an answer held from an earlier visit.
  const [readFor, setReadFor] = useState<string | null>(null);
  // What the live region last said: the open tab moved to the other group.
  const [moved, setMoved] = useState("");
  useAbortableEffect(
    (_signal, live) => {
      if (!wholeNamespace || !memory) return;
      const settled = () => live() && setReadFor(scopeKey);
      readReviewCounts({ org: identity.org, namespace: identity.namespace }).then(settled, settled);
    },
    [identity.org, identity.namespace, decisions, wholeNamespace, memory],
  );
  // The tab lists retirements and reads their Undo records (audit.list): shown to a role
  // known to reach both. A role known not to sees it only when the address asks for it.
  const autoReadable = canCall("memory.auto_retirements", role, whoami) && canCall("audit.list", role, whoami);
  const autoReason =
    callReason("memory.auto_retirements", queueRole, whoami, identity.namespace) ??
    callReason("audit.list", queueRole, whoami, identity.namespace);
  const curatorReason = callReason("curator.status", queueRole, whoami, identity.namespace);
  // Panels that cannot be read say what they need when the address asks for them.
  const duplicatesReason =
    callReason("memory.dedup_list", queueRole, whoami, identity.namespace) ??
    callReason("knowledge.dedup_list", queueRole, whoami, identity.namespace);
  const proposalsReason = callReason("memory.proposals", queueRole, whoami, identity.namespace);
  // A role below admin sees what the audits need, and nothing is read.
  const linkAuditsReason = callReason("knowledge.links.audit", queueRole, whoami, identity.namespace);
  // One below admin sees what the shared list needs, and the list is not read; the panel
  // reads the names whose definitions differ for a viewer and up.
  const definitionsReason = callReason("memory.definitions.list", queueRole, whoami, identity.namespace);
  // What the role reads of each queue the page knows a gate for: a queue whose count is not
  // known is offered only to a role not known to be refused it, and one that holds more
  // than what waits is under Browse for a role that reads it.
  const canReadReports = callReason("knowledge.reports.list", queueRole, whoami, identity.namespace) === null;
  const canReadCorrections = callReason("knowledge.corrections.list", queueRole, whoami, identity.namespace) === null;
  const reads: Partial<Record<QueueTab, boolean>> = {
    conflicts: true,
    proposals: proposalsReason === null,
    skills: callReason("skill.save", queueRole, whoami, identity.namespace) === null,
    document_drafts: callReason("knowledge.draft_decide", queueRole, whoami, identity.namespace) === null,
    suggestions: callReason("memory.suggestions", queueRole, whoami, identity.namespace) === null,
    duplicates: duplicatesReason === null,
    definitions:
      definitionsReason === null ||
      callReason("memory.definitions.disputes", queueRole, whoami, identity.namespace) === null,
    reports: canReadReports || canReadCorrections,
    meetings_chat: callReason("decision.review_queue", queueRole, whoami, identity.namespace) === null,
    link_audits: linkAuditsReason === null,
    entity_suggestions: entityAdmin,
    labelled: wholeNamespace && (declassifies || role === "admin"),
  };
  // What the Labelled outputs tab holds, which the worklist's answer does not count: the
  // sidebar's poll counts it for a caller whose whoami says it reviews some, and nothing
  // waits for any other caller's review.
  const labelledWork: ReturnType<typeof tabWork> = !roleKnown
    ? null
    : !reads.labelled
      ? "hidden"
      : !declassifies
        ? { n: 0, capped: false, settleRole: "" }
        : typeof labelledCount === "number"
          ? { n: labelledCount, capped: false, settleRole: "" }
          : "unknown";
  const workOf = (kinds: readonly string[]) => (kinds.includes(LABELLED_KIND) ? labelledWork : tabWork(work, kinds));
  // The name the Definitions tab's differing names are filtered to (`?term=`). Clearing it
  // rewrites the address in place, which draws nothing: the count draws the page again.
  const term = useUrlParam("term");
  const [, setTermCleared] = useState(0);
  // The resolve an acceptance sends for the report its draft answers, and the notices of
  // the reports one did not close. Held here, so a notice outlives the Learnings tab, which
  // its own link to the report leaves.
  const resolves = useFactResolves(identity.org, identity.namespace);
  // The tab picked or asked for by the address (`?tab=`), so a link, a reload and Back
  // reopen it. With none, the page opens the first To decide tab that holds something once
  // the counts are read (`choose`), and null says nothing waits.
  const [requested, setTab] = useState<QueueTab | null>(readTab);
  // A link into a code or tracker namespace can only open labelled outputs.
  // Check current access for an explicit link even if the initial lookup failed.
  const view = memory ? requested : requested || (roleKnown && (declassifies || role === "admin")) ? "labelled" : null;
  const tab = parentTab(view);
  const [choose, setChoose] = useState(() => readTab() === null);
  // A link or browser history can change the tab without remounting the page. An address
  // that asks for none leaves the tab as it is.
  const navSeq = useStore((s) => s.navSeq);
  useEffect(() => {
    const sync = () => {
      // Settings owns `tab` too, and a navigation carries it between the two pages.
      if (urlParam("tab") !== null && !isQueueTab(urlParam("tab"))) setViewParam("tab", null);
      const linked = readTab();
      if (!linked) return;
      const next = memory ? linked : "labelled";
      // An address that names a tab while the first count is read keeps it.
      setChoose(false);
      // Keep Back and reload on the same panel, including a link with only a correction.
      if (next !== linked || (next === "corrections" && urlParam("tab") === null)) setViewParam("tab", next);
      setTab(next);
    };
    sync();
    window.addEventListener("popstate", sync);
    return () => window.removeEventListener("popstate", sync);
  }, [navSeq, memory]);
  // A namespace switch starts over: the previous namespace's tab, and the filters that go
  // with their tabs, do not outlive it. The open tab stays while the new counts are read,
  // so its panel moves to the new namespace in place. The mount keeps the tab the address
  // asked for.
  const tabScope = useRef(scopeKey);
  const [autoOpened, setAutoOpened] = useState(false);
  const [keptOpen, setKeptOpen] = useState<string | null>(null);
  // The namespace whose first count opened Reports on answer reports alone: there Reports
  // opens on its Answers view. Held by namespace, so a switch opens the next one's Reports
  // as its own count says, from the first draw.
  const [answersFirst, setAnswersFirst] = useState<string | null>(null);
  useEffect(() => {
    if (tabScope.current === scopeKey) return;
    tabScope.current = scopeKey;
    setChoose(true);
    setReadFor(null);
    setMoved("");
    setAutoOpened(false);
    setAnswersFirst(null);
    for (const key of ["tab", "check_state", "upstream", "audit_source", "audit_extractor"]) setViewParam(key, null);
  }, [scopeKey]);

  // Whether a decision was marked wrong, which Meetings and chat lists: read once nothing
  // waits in it, for a role that reads it, and again after a review made on that tab, the
  // one decision that marks or reopens one.
  const meetings = tabWork(work, ["discussion_decision"]);
  const meetingsIdle =
    wholeNamespace && roleKnown && reads.meetings_chat === true && typeof meetings === "object" && meetings?.n === 0;
  const [marked, setMarked] = useState<{ scope: string; any: boolean } | null>(null);
  const [meetingsReviews, setMeetingsReviews] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      if (!meetingsIdle) return;
      listReviewQueue(identity, { markedWrong: true, limit: 1 }, { signal })
        .then((p) => live() && setMarked({ scope: scopeKey, any: p.total > 0 }))
        .catch(() => live() && setMarked({ scope: scopeKey, any: false }));
    },
    [identity.org, identity.namespace, meetingsIdle, meetingsReviews],
  );
  // A To decide tab shows while something of it waits, or while its count is not known to
  // a role not known to be refused it.
  const readable = (d: { tab: QueueTab }) => !roleKnown || reads[d.tab] !== false;
  const reports = tabWork(work, ["report", "answer_report"]);
  const corrections = tabWork(work, ["correction"]);
  const offered = (d: (typeof DECIDE)[number]) => {
    const w = workOf(d.kinds);
    if (d.tab === "reports" && w === "unknown" && roleKnown) {
      return (canReadReports && reports === "unknown") || (canReadCorrections && corrections === "unknown");
    }
    return w === "unknown" ? readable(d) : waits(w);
  };
  // A queue that holds more than what waits is under Browse while nothing of it waits, and
  // while the counts are read, for a role that reads it.
  const browses = (t: QueueTab) =>
    ALSO_BROWSED.includes(t) &&
    (memory || t === "labelled") &&
    roleKnown &&
    reads[t] === true &&
    (t !== "meetings_chat" || t === tab || (marked?.scope === scopeKey && marked.any));
  // The tab that is open stays, so the last decision in it does not take it away: under To
  // decide, unless Browse holds it and nothing waited in it while it was open (`keptOpen`).
  const decide = DECIDE.map((d) => ({ ...d, work: workOf(d.kinds) })).filter(
    (d) => offered(d) || (d.tab === tab && (!browses(d.tab) || keptOpen === `${scopeKey}/${d.tab}`)),
  );
  const browse = [
    ...BROWSE.filter(
      (b) =>
        b.tab === tab ||
        (memory &&
          (b.tab === "auto" ? autoReadable : b.tab === "curator" ? roleKnown && curatorReason === null : true)),
    ),
    ...DECIDE.filter((d) => browses(d.tab) && !decide.some((x) => x.tab === d.tab)),
  ];
  // The tab a page opens on: the first where something is counted, else the first whose
  // count is not known (a count cut short before it found any is not known), so a
  // namespace switch does not keep the previous namespace's tab. It waits for the role, so
  // a queue whose count is not known is not opened for a role refused it.
  // Prefer a known positive count, then a view whose count failed. Its list loads independently.
  const entryView = (t: QueueTab | null) => {
    if (t !== "reports" || !canReadCorrections) return t;
    if (!canReadReports) return "corrections";
    if (waits(reports)) return "reports";
    if (waits(corrections)) return "corrections";
    return corrections === "unknown" && reports !== "unknown" ? "corrections" : "reports";
  };
  // A namespace that holds no memory opens on Labelled outputs, its one tab.
  const first =
    entryView((DECIDE.find((d) => waits(workOf(d.kinds))) ?? DECIDE.find(offered))?.tab ?? null) ??
    (!memory && roleKnown && reads.labelled ? "labelled" : null);
  const counted = !memory || !wholeNamespace || readFor === scopeKey;
  useEffect(() => {
    if (work === null || !counted || queueRole.loading) return;
    // A later count can bring work to an empty queue. Keep an open list in place.
    if (!choose && (tab !== null || first === null)) return;
    setChoose(false);
    setTab(first);
    setAnswersFirst(first === "reports" && onlyAnswerReports(work) ? scopeKey : null);
  }, [choose, tab, work, counted, first, queueRole.loading, scopeKey]);
  const group =
    tab !== null && browse.some((b) => b.tab === tab) && !decide.some((d) => d.tab === tab) ? "browse" : "decide";
  // The open tab moving to the other group, as a decision or a later count moves it, is
  // said; where this visit's first count places it is not a move.
  const placed = useRef<{ tab: QueueTab | null; group: string; counted: boolean } | null>(null);
  const openWaits = waits(decide.find((d) => d.tab === tab)?.work);
  // Marks the open tab as one something waited in (`keptOpen`, read by `decide` above).
  useEffect(() => {
    const open = `${scopeKey}/${tab}`;
    if (tab !== null && openWaits) setKeptOpen(open);
    else if (keptOpen !== open) setKeptOpen(null);
  }, [tab, scopeKey, openWaits, keptOpen]);
  useEffect(() => {
    const was = placed.current;
    const settled = !choose && counted;
    placed.current = { tab, group, counted: settled };
    if (!settled || !was?.counted || tab === null || was.tab !== tab || was.group === group) return;
    setMoved(
      group === "browse"
        ? `Nothing waits in ${QUEUE_TABS[tab]}: it is under Browse.`
        : `${QUEUE_TABS[tab]} ${openWaits ? "has" : "may have"} something to decide: it is under To decide.`,
    );
  }, [tab, group, choose, counted, openWaits]);
  useEffect(() => {
    if (tab === "auto") setAutoOpened(true);
  }, [tab]);
  // The open tab is scrolled into the strip's view, so an address that asks for the last
  // tab shows it.
  const strip = useRef<HTMLDivElement>(null);
  // A count refresh can replace the empty page's shortcuts with tabs.
  const shortcuts = useRef<HTMLElement | null>(null);
  const attachShortcuts = useCallback((node: HTMLElement | null) => {
    if (!node && shortcuts.current?.contains(document.activeElement)) focusViewHeading();
    shortcuts.current = node;
  }, []);
  useEffect(() => {
    strip.current
      ?.querySelector<HTMLElement>('[role="tab"][data-state="active"]')
      ?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
  }, [tab, group]);

  // Meetings and chat picked under Browse, where nothing waits in it, opens on the decisions
  // marked wrong; opened any other way, on those that wait.
  const [markedFirst, setMarkedFirst] = useState(false);
  const pick = (t: QueueTab | null) => {
    setChoose(false);
    setTab(t);
    setAnswersFirst(null);
    setMarkedFirst(t === "meetings_chat" && browse.some((b) => b.tab === t));
    // Every pick is written: a reload keeps it.
    setViewParam("tab", t);
    // An item's key belongs to the two tabs that read it: Proposals opens the pending
    // proposal under it and Reports lists the reports about it. On Meetings and chat the key
    // names one decision, so it moves with no other tab.
    if (tab === "meetings_chat" || (t !== "proposals" && t !== "reports")) setViewParam("key", null);
    // The meeting or conversation the Meetings and chat tab is filtered to belongs to it.
    if (t !== "meetings_chat") setViewParam("source_uri", null);
    if (t !== "reports") setViewParam("report", null);
    // The item a link marked on the Stewardship tab: a later return marks nothing.
    if (t !== "stewardship") for (const key of STEWARDSHIP_ITEM_KEYS) setViewParam(key, null);
    // A review candidate belongs to the Learnings tab, which opens its review.
    if (t !== "learnings") setViewParam("candidate", null);
    // A correction, and the report the corrections are filtered to, belong to the
    // Corrections view.
    if (t !== "corrections") for (const key of ["correction", "for_report"]) setViewParam(key, null);
    // The name the differing definitions are filtered to belongs to Definitions.
    if (t !== "definitions") setViewParam("term", null);
    // The states the checks are filtered to belong to Schema checks.
    if (t !== "schema_checks") setViewParam("check_state", null);
    // The upstream shown alone belongs to Upstream changes.
    if (t !== "upstream") setViewParam("upstream", null);
    // The extractor picked belongs to Link audits.
    if (t !== "link_audits") for (const key of ["audit_source", "audit_extractor"]) setViewParam(key, null);
  };
  const decides =
    view === "corrections"
      ? { kinds: ["correction"], own: "knowledge.corrections.cancel" as const }
      : view === "reports"
        ? { kinds: ["report"], own: undefined }
        : DECIDE.find((d) => d.tab === view && d.tab !== "other");
  const decidesOwn =
    decides?.own !== undefined && callReason(decides.own, queueRole, whoami, identity.namespace) === null;
  const decider =
    decides && wholeNamespace ? whoDecides(work, decides.kinds, role, identity.namespace, decidesOwn) : null;
  // The line under the tabs describes the open panel.
  const deciderId = useId();
  const describedBy = decider ? deciderId : undefined;
  const narrowAccess = view && !wholeNamespace ? narrowTasks[view] : null;
  const help = narrowAccess || (view && TAB_HELP[view]);
  const panelIntro = (
    <>
      {help && <p className="mt-0 mb-3 max-w-2xl text-sm text-text-muted">{help}</p>}
      {decider && (
        <p id={deciderId} className="mt-0 mb-4 text-sm text-text-muted">
          {decider}
        </p>
      )}
    </>
  );

  // Each task opens a panel with the full reason. Keep pending membership
  // and uncertain access distinct from a known role requirement.
  const taskAccess = (op: keyof typeof PAGE_OP_MIN_ROLE) =>
    needsLine(op, queueRole, whoami, identity.namespace)
      ? `Needs ${PAGE_OP_MIN_ROLE[op]} access`
      : callReason(op, queueRole, whoami, identity.namespace);
  const needs = (op: GatedNamespaceOp) => needsLine(op, queueRole, whoami, identity.namespace) !== null;
  // A member can read these lists without permission to act on them.
  const proposalTask = () => {
    if (proposalsReason) return proposalsReason;
    if (role === "viewer") return "You can read proposals. Admins decide for the team.";
    if (role === "writer")
      return "Admins decide for the team. In your personal namespace you can keep your own session memories.";
    return null;
  };
  const reportTask = () => {
    if (!canReadReports) return taskAccess("knowledge.reports.list");
    if (needs("knowledge.reports.submit"))
      return "You can see your own reports. Writers file reports. Admins investigate.";
    const submitReason = callReason("knowledge.reports.submit", queueRole, whoami, identity.namespace);
    if (submitReason) return submitReason;
    if (needs("knowledge.reports.update")) return "You can file and view your own reports. Admins investigate.";
    return reports === "hidden" ? "The team total is hidden for this account." : null;
  };
  const access = !wholeNamespace
    ? narrowTasks
    : roleKnown
      ? {
          curator: taskAccess("curator.status"),
          auto: autoReason,
          duplicates: taskAccess("memory.dedup_list") ?? taskAccess("knowledge.dedup_list"),
          proposals: proposalTask(),
          skills: taskAccess("skill.save"),
          reports: reportTask(),
          corrections: taskAccess("knowledge.corrections.list"),
          stewardship:
            taskAccess("stewardship.list") ??
            (needs("stewardship.assign") ? "Admins set the schedule. Signed-in writers can record reviews." : null),
          schema_checks:
            taskAccess("knowledge.schema_checks.list") ??
            (needs("knowledge.schema_checks.set") ? "Writers can run checks. Admins attach them." : null),
        }
      : {};
  const notice =
    counted && group === "decide"
      ? countNotice(
          work,
          wholeNamespace,
          decide.filter(readable),
          canReadReports ? reports : null,
          canReadCorrections ? corrections : null,
        )
      : null;

  return (
    <PageContainer>
      <PageHeader
        title="Review queue"
        tab={view ? QUEUE_TABS[view] : undefined}
        description={
          !memory
            ? "Only labelled outputs can be reviewed in this namespace."
            : help
              ? undefined
              : "Use To decide for pending decisions. Browse shows past decisions, review assignments and checks on shared knowledge."
        }
      >
        <ScopeBadge kind="namespace" value={identity.namespace} />
      </PageHeader>
      {memory && (
        <div className="mb-4 flex flex-wrap items-center gap-x-2 gap-y-2 sm:gap-x-5">
          <ButtonGroup
            aria-label="Review queue"
            options={GROUPS}
            selected={group}
            onClick={(v) => {
              if (v !== group) pick(v === "browse" ? (browse[0]?.tab ?? "stewardship") : first);
            }}
          />
          <ReviewTasks key={scopeKey} onPick={pick} access={access} />
          <p className="sr-only" aria-live="polite">
            {moved}
          </p>
        </div>
      )}
      {notice && (
        <p className="mt-0 mb-3 text-sm text-text-muted" role="note">
          {notice}
        </p>
      )}
      {tab === null ? (
        choose || work === null || first !== null ? (
          <TableSkeleton label="Loading the review queue" />
        ) : (
          <>
            <p className="m-0 text-sm text-text-muted" role="status">
              {work !== "failed" && work.hidden.length > 0
                ? `No decisions are waiting in the queues you can see in ${identity.namespace}.`
                : `Nothing waits for a decision in ${identity.namespace}.`}
            </p>
            <nav
              ref={attachShortcuts}
              aria-label="Browse the review queue"
              className="mt-4 flex flex-wrap gap-x-4 gap-y-2"
            >
              {browse.map(({ tab: destination }) => (
                <Link
                  component="button"
                  type="button"
                  size="sm"
                  key={destination}
                  onClick={() => {
                    pick(destination);
                    focusViewHeading();
                  }}
                >
                  {QUEUE_TABS[destination]}
                </Link>
              ))}
            </nav>
          </>
        )
      ) : (
        <Tabs value={tab} onValueChange={(t) => pick(entryView(t as QueueTab))}>
          <div ref={strip}>
            <Tabs.TriggersList className="mb-5" aria-label={group === "browse" ? "Browse" : "To decide"}>
              {group === "decide"
                ? decide.map((d) => (
                    <TabTrigger key={d.tab} value={d.tab} icon={d.icon}>
                      {QUEUE_TABS[d.tab]}
                      {waits(d.work) && (
                        <span className="tabular-nums">
                          {fmtInt(d.work.n)}
                          {d.work.capped ? "+" : ""}
                        </span>
                      )}
                    </TabTrigger>
                  ))
                : browse.map((b) => (
                    <TabTrigger key={b.tab} value={b.tab} icon={b.icon}>
                      {QUEUE_TABS[b.tab]}
                    </TabTrigger>
                  ))}
            </Tabs.TriggersList>
          </div>
          <Tabs.Content value="conflicts" aria-describedby={describedBy}>
            {panelIntro}
            <div className="mb-4">
              <ButtonGroup
                aria-label="Conflict views"
                options={[
                  { value: "conflicts", label: "Open conflicts" },
                  { value: "exceptions", label: "Exceptions" },
                ]}
                selected={view === "exceptions" ? "exceptions" : "conflicts"}
                onClick={(v) => {
                  if (v !== view) pick(v === "exceptions" ? "exceptions" : "conflicts");
                }}
              />
            </div>
            {view === "exceptions"
              ? wholeNamespace && (
                  <AllowlistPanel
                    onDefinitions={() => {
                      pick("definitions");
                      focusViewHeading();
                    }}
                  />
                )
              : readsMemory && <ConflictsPanel key={String(wholeNamespace)} wholeNamespace={wholeNamespace} />}
          </Tabs.Content>
          <Tabs.Content value="meetings_chat" aria-describedby={describedBy}>
            {panelIntro}
            {/* Keyed by namespace: another namespace's decisions are a new panel. */}
            {wholeNamespace && (
              <Suspense fallback={<TableSkeleton label="Loading decisions" />}>
                <DiscussionReviewTab
                  key={scopeKey}
                  marked={markedFirst}
                  onReviewed={() => {
                    reviewDecided();
                    setMeetingsReviews((n) => n + 1);
                  }}
                />
              </Suspense>
            )}
          </Tabs.Content>
          <Tabs.Content value="learnings" aria-describedby={describedBy}>
            {panelIntro}
            {wholeNamespace && <LearningsPanel resolves={resolves} onDecided={reviewDecided} />}
          </Tabs.Content>
          {(!readsMemory || autoReason) && (
            <Tabs.Content value="auto">
              {panelIntro}
              {readsMemory && <p className="m-0 text-sm text-text-muted">{autoReason}</p>}
            </Tabs.Content>
          )}
          {readsMemory && !autoReason && (autoOpened || tab === "auto") && (
            // Kept mounted once opened, so its loaded pages and Undo outcomes survive a tab
            // switch; a namespace switch drops it.
            <Tabs.Content value="auto" forceMount className="data-[state=inactive]:hidden">
              {tab === "auto" && panelIntro}
              {/* Keyed by namespace: another namespace's rows are a new panel. */}
              <AutoResolvedPanel
                key={`${scopeKey}/${wholeNamespace}`}
                active={tab === "auto"}
                wholeNamespace={wholeNamespace}
              />
            </Tabs.Content>
          )}
          <Tabs.Content value="proposals" aria-describedby={describedBy}>
            {panelIntro}
            {/* Keyed by namespace: another namespace's proposals are a new panel. */}
            {readsMemory &&
              (proposalsReason ? (
                <p className="m-0 text-sm text-text-muted">{proposalsReason}</p>
              ) : (
                <ProposalsPanel
                  key={`${scopeKey}/${wholeNamespace}`}
                  scopeReason={wholeNamespace ? null : NEEDS_NAMESPACE}
                />
              ))}
          </Tabs.Content>
          <Tabs.Content value="suggestions" aria-describedby={describedBy}>
            {panelIntro}
            {/* Keyed by namespace: another namespace's suggestions are a new panel. It reads
                each time the tab opens. */}
            {readsMemory && (
              <Suspense fallback={<TableSkeleton label="Loading suggestions" />}>
                <SuggestionsPanel key={scopeKey} linkReason={wholeNamespace ? null : LINK_SCOPE} />
              </Suspense>
            )}
          </Tabs.Content>
          <Tabs.Content value="skills" aria-describedby={describedBy}>
            {panelIntro}
            {/* Keyed by namespace: another namespace's drafts are a new panel. The panel lists
                for a role that decides on a draft, and tells any other what it needs. It
                reads each time the tab opens. */}
            {wholeNamespace && (
              <Suspense fallback={<TableSkeleton label="Loading skill drafts" />}>
                <SkillDraftsPanel key={scopeKey} />
              </Suspense>
            )}
          </Tabs.Content>
          <Tabs.Content value="document_drafts" aria-describedby={describedBy}>
            {panelIntro}
            {/* Keyed by namespace: another namespace's drafts are a new panel. The panel reads
                for a writer, and tells any other what it needs. It reads each time the tab
                opens. */}
            <Suspense fallback={<TableSkeleton label="Loading document drafts" />}>
              <DocumentDraftsPanel key={scopeKey} />
            </Suspense>
          </Tabs.Content>
          <Tabs.Content value="duplicates" aria-describedby={describedBy}>
            {panelIntro}
            {duplicatesReason ? (
              <p className="m-0 text-sm text-text-muted">{duplicatesReason}</p>
            ) : (
              <DuplicatesPanel key={scopeKey} wholeNamespace={wholeNamespace} onDecided={reviewDecided} />
            )}
          </Tabs.Content>
          <Tabs.Content value="definitions" aria-describedby={describedBy}>
            {panelIntro}
            {wholeNamespace && (
              <>
                <ReviewGuide view="definitions" />
                {/* Keyed by namespace: another namespace's definitions are a new panel. Always
                mounted while the tab is open: the panel shows the reason itself. */}
                <Suspense fallback={<TableSkeleton label="Loading definitions" />}>
                  <DefinitionsPanel
                    key={scopeKey}
                    listReason={definitionsReason}
                    onDecided={reviewDecided}
                    term={term}
                    onClearTerm={() => {
                      setViewParam("term", null);
                      setTermCleared((n) => n + 1);
                    }}
                  />
                </Suspense>
              </>
            )}
          </Tabs.Content>
          <Tabs.Content value="stewardship">
            {panelIntro}
            {wholeNamespace && (
              <>
                <ReviewGuide view="stewardship" />
                {/* Keyed by namespace: another namespace's stewards are a new panel. It reads each
                time the tab opens. */}
                <Suspense fallback={<TableSkeleton label="Loading stewardship" />}>
                  <StewardshipPanel key={scopeKey} />
                </Suspense>
              </>
            )}
          </Tabs.Content>
          <Tabs.Content value="schema_checks">
            {panelIntro}
            {wholeNamespace && (
              <>
                <ReviewGuide view="schema_checks" />
                {/* Keyed by namespace: another namespace's checks are a new panel. It reads each
                time the tab opens. */}
                <Suspense fallback={<TableSkeleton label="Loading schema checks" />}>
                  <SchemaChecksPanel key={scopeKey} />
                </Suspense>
              </>
            )}
          </Tabs.Content>
          <Tabs.Content value="reports" aria-describedby={describedBy}>
            {panelIntro}
            <div className="mb-4">
              <ButtonGroup
                aria-label="Report views"
                options={[
                  { value: "reports", label: viewLabel("Reports", reports) },
                  { value: "corrections", label: viewLabel("Corrections", corrections) },
                ]}
                selected={view === "corrections" ? "corrections" : "reports"}
                onClick={(v) => {
                  if (v !== view) pick(v === "corrections" ? "corrections" : "reports");
                }}
              />
            </div>
            {wholeNamespace && view === "reports" && canReadCorrections && corrections === "unknown" && (
              <p className="mt-0 mb-3 text-sm text-text-muted">
                The correction count is unavailable. Open Corrections to check the list.
              </p>
            )}
            {wholeNamespace && view === "corrections" && canReadReports && reports === "unknown" && (
              <p className="mt-0 mb-3 text-sm text-text-muted">
                The report count is unavailable. Open Reports to check the list.
              </p>
            )}
            {wholeNamespace && (
              <>
                <ReviewGuide key={view} view={view === "corrections" ? "corrections" : "reports"} />
                {view === "corrections" ? (
                  <Suspense fallback={<TableSkeleton label="Loading corrections" />}>
                    <CorrectionsPanel key={scopeKey} />
                  </Suspense>
                ) : (
                  <Suspense fallback={<TableSkeleton label="Loading reports" />}>
                    <ReportsPanel key={scopeKey} startView={answersFirst === scopeKey ? "answers" : undefined} />
                  </Suspense>
                )}
              </>
            )}
          </Tabs.Content>
          <Tabs.Content value="curator">
            {panelIntro}
            {/* Keyed by namespace: another namespace's findings are a new panel. It reads each
                time the tab opens, and tells a role that cannot read the report what it needs. */}
            {wholeNamespace && <CuratorPanel key={scopeKey} />}
          </Tabs.Content>
          <Tabs.Content value="upstream" aria-describedby={describedBy}>
            {panelIntro}
            {/* Keyed by namespace: another namespace's notes are a new panel. It reads each
                time the tab opens. */}
            {wholeNamespace && (
              <Suspense fallback={<TableSkeleton label={UPSTREAM_LOADING} />}>
                <UpstreamChangesPanel key={scopeKey} />
              </Suspense>
            )}
          </Tabs.Content>
          <Tabs.Content value="link_audits" aria-describedby={describedBy}>
            {panelIntro}
            {/* Keyed by namespace: another namespace's extractors are a new panel. */}
            {linkAuditsReason ? (
              <p className="m-0 text-sm text-text-muted">{linkAuditsReason}</p>
            ) : (
              <Suspense fallback={<TableSkeleton label="Loading link audits" />}>
                <LinkAuditsPanel key={scopeKey} />
              </Suspense>
            )}
          </Tabs.Content>
          <Tabs.Content value="entity_suggestions" aria-describedby={describedBy}>
            {panelIntro}
            {/* Keyed by namespace: another namespace's pairs are a new panel. The panel lists
                for a namespace admin, and tells any other role what it needs. */}
            {wholeNamespace && (
              <Suspense fallback={<TableSkeleton label="Loading entity suggestions" />}>
                <EntitySuggestionsPanel key={scopeKey} />
              </Suspense>
            )}
          </Tabs.Content>
          <Tabs.Content value="labelled" aria-describedby={describedBy}>
            {panelIntro}
            {/* Keyed by namespace: another namespace's labelled outputs are a new panel. It
                reads each time the tab opens. */}
            {wholeNamespace && (
              <Suspense fallback={<TableSkeleton label="Loading labelled outputs" />}>
                <LabelledOutputsPanel key={scopeKey} />
              </Suspense>
            )}
          </Tabs.Content>
          <Tabs.Content value="other">
            {panelIntro}
            {/* Keyed by namespace: another namespace's kinds are a new panel. */}
            {wholeNamespace && (
              <Suspense fallback={<TableSkeleton label="Loading what else waits" />}>
                <OtherDecisionsPanel key={scopeKey} kinds={OTHER_KINDS} />
              </Suspense>
            )}
          </Tabs.Content>
        </Tabs>
      )}
    </PageContainer>
  );
}

// ─── Conflicts panel ───────────────────────────────────────────────────

const CONFLICT_PAGE = 50;
const CONFLICT_LIMIT = 500;
const SUGGESTION_PAGE = 100;

interface ConflictRevision {
  version: number;
  exact?: bigint;
  visible?: string;
}
type ConflictVersions = Map<string, ConflictRevision>;

// A list and a decision can come from different builds during an upgrade.
// When either lacks the exact integer, two different claims or sets of peers
// can still be distinguished even if their versions rounded to the same number.
function laterRevision(row: ConflictRevision, previous?: ConflictRevision) {
  if (!previous) return true;
  if (row.exact !== undefined && previous.exact !== undefined) return row.exact > previous.exact;
  if (row.version !== previous.version) return row.version > previous.version;
  return row.visible !== undefined && previous.visible !== undefined && row.visible !== previous.visible;
}

// Counts refresh across the dashboard. Only the affected namespace should
// interrupt an open comparison or refresh its list of exceptions.
interface ConflictDecision {
  sequence: number;
  resolved?: ConflictVersions;
  unseen?: Map<string, ConflictVersions>;
}
export const useConflictDecisions = create<Record<string, ConflictDecision[]>>(() => ({}));
function conflictDecided(scope: string, resolved?: ConflictDecision["resolved"], unseen?: ConflictDecision["unseen"]) {
  reviewDecided();
  // Keep a page of decisions across visits. Removing an exception also
  // updates the list, but does not reopen previously settled versions.
  const recent = useConflictDecisions.getState()[scope] ?? [];
  const sequence = (recent.at(-1)?.sequence ?? 0) + 1;
  const decision = { sequence, resolved, unseen };
  const history = [...recent.slice(1 - CONFLICT_PAGE), decision];
  useConflictDecisions.setState({ [scope]: history });
  return history;
}

interface ConflictPosition {
  selection: string;
  ids: string[];
  oldestVersion: number;
  limit: number;
}

// Newer rows can push the selected pair beyond the original page. Read the
// loaded range, then follow exact cursors until both rows or their versions pass.
async function readConflictRows(
  id: { org: string; namespace: string },
  resume: ConflictPosition | null,
  signal: AbortSignal,
  fresh: boolean,
) {
  const rows = new Map<string, ConflictRow>();
  const seen = new Set<string>();
  const stop = queueReadSignal(signal);
  let next: string | number | null = null;
  let left = resume?.limit ?? CONFLICT_PAGE;
  for (;;) {
    const limit = left > 0 ? Math.min(left, CONFLICT_LIMIT) : CONFLICT_PAGE;
    const page = await listConflicts(id, {
      limit,
      ...(fresh && { fresh }),
      ...(next !== null && { before_version: next }),
      signal: stop,
    });
    for (const row of page.rows) if (!rows.has(row.memory_id)) rows.set(row.memory_id, row);
    next = page.next_version_cursor ?? page.next_before_version;
    if (!resume || next === null || signal.aborted) break;
    left -= limit;
    if (left <= 0 && (resume.ids.every((key) => rows.has(key)) || Number(next) < resume.oldestVersion)) break;
    if (seen.has(String(next))) throw new Error("The conflict list returned the same page twice.");
    seen.add(String(next));
  }
  return { rows: [...rows.values()], next };
}

// Why a restater whose `conflict_with` the read scope cut offers no decision.
const CUT_PEER_REASON =
  "It names a memory outside your read scope, which a decision may change. Decide it with a token that reads the whole namespace.";

/** One conflict on the page: a row, and `peer`, the loaded row it names that names it back. */
interface QueuedConflict {
  key: string;
  row: ConflictRow;
  peer?: ConflictRow;
}

/** The conflicts the loaded rows hold, as a person counts them and the server's
 *  `open_conflicts` does: two rows that name each other are one, at the one listed first; a
 *  row that several rows name back is one with each; a row no loaded row names back is one
 *  on its own. */
function conflictsOf(rows: ConflictRow[]): QueuedConflict[] {
  const at = new Map(rows.map((r, i) => [r.memory_id, i]));
  return rows.flatMap((row, i) => {
    const back = [...new Set(row.conflict_with)].flatMap((id) => {
      const j = at.get(id) ?? i;
      return j !== i && rows[j].conflict_with.includes(row.memory_id) ? [j] : [];
    });
    if (back.length === 0) return [{ key: row.memory_id, row }];
    return back.filter((j) => j > i).map((j) => ({ key: `${row.memory_id}/${rows[j].memory_id}`, row, peer: rows[j] }));
  });
}

/** Where the selection at `i` of `before` sits in `after`: the same conflict, else the next
 *  line from `i` on that is still listed, or else keeps one of its memories (a line whose key
 *  changed when a partner loaded or left), else the last line. */
function follow(before: QueuedConflict[], after: QueuedConflict[], i: number): number {
  if (!before.length) return 0;
  const same = after.findIndex((q) => q.key === before[i]?.key);
  if (same >= 0) return same;
  const ids = (q: QueuedConflict) => [q.row.memory_id, ...(q.peer ? [q.peer.memory_id] : [])];
  for (const q of before.slice(i)) {
    const kept = after.findIndex((a) => a.key === q.key);
    const next = kept >= 0 ? kept : after.findIndex((a) => ids(a).some((id) => ids(q).includes(id)));
    if (next >= 0) return next;
  }
  return Math.max(after.length - 1, 0);
}

// Bound a click even on a replica that ignores the filter or repeats a cursor. Read both
// directions before offering a pair: a tied judgement can be on the next page or batch.
async function resolverHistory(scope: { org: string; namespace: string }, ids: string[], signal: AbortSignal) {
  const events: AuditEntry[] = [];
  const stop = queueReadSignal(signal);
  for (let start = 0; start < ids.length; start += 500) {
    const seen = new Set<string>();
    let cursor: string | undefined;
    do {
      const page = await listAuditLog(scope, {
        event_type: "memory.conflict_resolver",
        resolver_memory_ids: ids.slice(start, start + 500),
        fields: ["ts", "event_type", "actor", "subject", "request_id", "row_hash"],
        limit: 500,
        cursor,
        signal: stop,
      });
      if (signal.aborted) return null;
      events.push(...page.rows);
      cursor = page.next_cursor ?? undefined;
      if (cursor && (seen.has(cursor) || seen.size >= 9)) return null;
      if (cursor) seen.add(cursor);
    } while (cursor);
  }
  return events.sort((a, b) => auditInstant(b.ts) - auditInstant(a.ts));
}

type Comparison = Pick<ConflictRow, "memory_id" | "memory_key" | "value" | "sensitivity">;

/** A key can identify more than one writer's memory. */
function comparisonLabel(row: Comparison, other?: Comparison): string {
  if (row.memory_key !== other?.memory_key) return row.memory_key;
  const preview = (r: Comparison) =>
    r.sensitivity === "high" || r.value == null ? "" : truncate(formatValue(r.value), 54);
  const text = preview(row);
  return text && text !== preview(other) ? `${row.memory_key} “${text}”` : `${row.memory_key} (ID ${row.memory_id})`;
}

// Only the last memory chosen on this visit can open the inspector.
function useMemoryLookup(active = true) {
  const { org, namespace } = useIdentity();
  const lookup = useRef<AbortController | null>(null);
  useEffect(() => () => lookup.current?.abort(), [org, namespace, active]);
  return () => {
    lookup.current?.abort();
    lookup.current = new AbortController();
    return lookup.current.signal;
  };
}

function RelatedMemories({
  ids,
  byId,
  beginLookup,
}: {
  ids: string[];
  byId: ReadonlyMap<string, ConflictRow>;
  beginLookup: () => AbortSignal;
}) {
  const [open, setOpen] = useState(false);
  const { list, shown, moreLabel, showMore } = useShowMore(ids, MORE_SHOWN, {
    key: (id) => id,
    rows: (root) => drawnRows(root, "data-peer"),
  });
  const nav = useRowNav({ local: true });
  const attach = useCallback(
    (el: HTMLUListElement | null) => {
      list.current = el;
      nav(el);
    },
    [list, nav],
  );
  return (
    <details className="mt-2" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <Summary>Other memories named by A ({fmtInt(ids.length)})</Summary>
      {open && (
        <>
          <ul ref={attach} className="m-0 mt-2 space-y-1 pl-5">
            {shown.map((id) => (
              <li key={id} className="list-row" data-peer={id}>
                <MemoryKey primary beginLookup={beginLookup} memoryId={id} memKey={byId.get(id)?.memory_key} />
              </li>
            ))}
          </ul>
          {moreLabel && (
            <Link component="button" type="button" size="sm" onClick={showMore}>
              {moreLabel}
            </Link>
          )}
        </>
      )}
    </details>
  );
}

const REVIEW_REASON = {
  retry: "The last decision needs another look. Check the current memories before deciding.",
  protected: "A pinned or sensitive memory needs an individual decision.",
  unchanged: "The last comparison found no update to apply. Check whether both claims can be true.",
  unknown: "Loom cannot verify both versions from the recorded comparison. Read both memories before deciding.",
  changed: "At least one memory has changed since the comparison. Check the current versions below.",
  contradiction: "The resolver found a contradiction. It could not tell which memory to keep.",
  different:
    "The comparison did not establish that one claim updates the same fact. Check the subject, scope and date.",
  individual: "The resolver flagged this update for individual review. Check which version still applies.",
  noOrder: "Loom could not confirm when both claims took effect. Compare their sources and dates before deciding.",
  older: "The suggested replacement is older. Check both sources before choosing which memory to keep.",
  sameDay: "The two claims have the same effective date. Check the sources to decide which value applies.",
  sameTime: "The dates do not establish which claim came first. Choose which memory still applies.",
  restored:
    "A reviewer reversed an earlier retirement of one of these memories. Compare both before making a new decision.",
  tied: "Two comparisons have the same time. Review the memories before choosing which to keep.",
  missing: "No recorded comparison was found for this pair. Check both sources before deciding.",
};
type ManualReason = keyof typeof REVIEW_REASON;

/** Only a verified update of the same fact can retire another memory in bulk. */
function whyReviewPair(
  target: ConflictRow,
  peer: ConflictRow,
  pair: Record<string, unknown>,
  judgedSha: string,
  unsettled: boolean,
): ManualReason | null {
  if (unsettled) return "retry";
  if (target.pinned || peer.pinned || target.sensitivity === "high" || peer.sensitivity === "high") return "protected";
  if (pair.action !== "flag") return "unchanged";
  if (!judgedSha || !target.content_sha256 || !peer.content_sha256 || !pair.memory_sha256 || !pair.peer_sha256)
    return "unknown";
  if (
    judgedSha !== target.content_sha256 ||
    pair.memory_sha256 !== target.content_sha256 ||
    pair.peer_sha256 !== peer.content_sha256
  )
    return "changed";
  if (pair.verdict === "contradiction") return "contradiction";
  if (pair.verdict !== "update" || pair.same_entity !== true || pair.same_attribute !== true) return "different";
  if (pair.reason || typeof pair.confidence !== "number" || !Number.isFinite(pair.confidence)) return "individual";
  return checkUpdateOrder(target, peer);
}

function validClaimTime(ns: string): boolean {
  return typeof ns === "string" && /^-?\d{1,20}$/.test(ns);
}

function ClaimTime({ order, created }: { order?: ConflictRow["claim_order"]; created?: string | null }) {
  if (order?.dated_day)
    return (
      <span>
        Effective date <time dateTime={order.dated_day}>{order.dated_day}</time>
      </span>
    );
  if (order && validClaimTime(order.asserted_ns)) {
    const time = new Date(Number(BigInt(order.asserted_ns) / 1_000_000n)).toISOString();
    return (
      <span>
        Value recorded <ListTime time={time} quiet />
      </span>
    );
  }
  return created ? (
    <span>
      Record created <ListTime time={created} quiet />
    </span>
  ) : null;
}

/** Bulk acceptance compares the effective time, then the first assertion
 * of this text. A touch or pin can change a row's version after either. */
function checkUpdateOrder(winner: ConflictRow, loser: ConflictRow): ManualReason | null {
  const target = winner.claim_order;
  const peer = loser.claim_order;
  if (
    !target ||
    !peer ||
    !validClaimTime(target.effective_ns) ||
    !validClaimTime(peer.effective_ns) ||
    !validClaimTime(target.asserted_ns) ||
    !validClaimTime(peer.asserted_ns)
  )
    return "noOrder";
  // Restoring either value protects this pair until one of the claims changes.
  const restored = [target.restored?.[loser.memory_id], peer.restored?.[winner.memory_id]];
  for (const ns of restored) {
    if (ns === undefined) continue;
    if (!validClaimTime(ns)) return "noOrder";
    if (BigInt(ns) > BigInt(target.asserted_ns) && BigInt(ns) > BigInt(peer.asserted_ns)) return "restored";
  }
  if (target.dated_day && target.dated_day === peer.dated_day) return "sameDay";
  const difference = BigInt(target.effective_ns) - BigInt(peer.effective_ns);
  const order = difference || BigInt(target.asserted_ns) - BigInt(peer.asserted_ns);
  if (order === 0n) return "sameTime";
  return order < 0n ? "older" : null;
}

/** The backlog counts memories. An update requires a comparison of this exact pair. */
function noUpdates(queued: QueuedConflict[], manual: Map<string, ManualReason>): string {
  let pairs = 0;
  const totals = { missing: 0, unchanged: 0, versions: 0, individual: 0 };
  for (const { row, peer } of queued) {
    if (!peer) continue;
    pairs++;
    const reason = manual.get([row.memory_id, peer.memory_id].sort().join("/")) ?? "missing";
    if (reason === "missing" || reason === "unchanged") totals[reason]++;
    else if (reason === "changed" || reason === "unknown") totals.versions++;
    else totals.individual++;
  }
  if (!pairs) return "None of the loaded memories flag each other. Review them one at a time.";
  if (pairs === totals.missing)
    return "The resolver has no saved comparisons for these pairs. Compare the two memories below.";
  if (pairs === 1) return "Check both memories before deciding.";
  const parts = [
    totals.missing && `${fmtInt(totals.missing)} without a saved comparison`,
    totals.unchanged && `${fmtInt(totals.unchanged)} with no update to apply`,
    totals.versions && `${fmtInt(totals.versions)} with changed or unverified versions`,
    totals.individual && `${fmtInt(totals.individual)} needing an individual decision`,
  ].filter(Boolean);
  return `${fmtInt(pairs)} pairs checked. ${parts.join(" · ")}. Check each pair below.`;
}

interface DecisionScope {
  scope: string;
  stop: AbortController;
}

interface ResolverSuggestion extends ResolverAcceptItem {
  key: string;
  target: ConflictRow;
  peer: ConflictRow;
  confidence: number;
}

function keepConfirmation(previous: DecisionScope | undefined, scope: string) {
  if (previous?.scope === scope && !previous.stop.signal.aborted) return previous;
  previous?.stop.abort();
  return scope ? { scope, stop: new AbortController() } : undefined;
}

// A pair can look complete when only one side loaded. Keep both counts even
// when they describe the same queue, and deduct decisions in their own units.
type ConflictCount = { memories: number | null; conflicts: number | null };
type Removed = { conflicts: number; memories: number };
type QueueChange = Removed & { loaded: ConflictCount };

function conflictCount(r: Pick<ReviewCounts, "total" | "open_conflicts">): ConflictCount | null {
  if (r.total == null && r.open_conflicts == null) return null;
  return { memories: r.total ?? null, conflicts: r.open_conflicts ?? null };
}

function remainingCount(count: ConflictCount | null, taken: Removed) {
  return (
    count && {
      memories: count.memories === null ? null : Math.max(count.memories - taken.memories, 0),
      conflicts: count.conflicts === null ? null : Math.max(count.conflicts - taken.conflicts, 0),
    }
  );
}

function hasConflicts(count: ConflictCount | null) {
  return !!(count?.memories || count?.conflicts);
}

function exceeds(count: ConflictCount, before: ConflictCount) {
  return (
    (before.memories !== null && (count.memories ?? 0) > before.memories) ||
    (before.conflicts !== null && (count.conflicts ?? 0) > before.conflicts)
  );
}

function ConflictsPanel({ wholeNamespace }: { wholeNamespace: boolean }) {
  const identity = useIdentity();
  const beginLookup = useMemoryLookup();
  // Each decision stays in view for a role that cannot resolve, with what it needs.
  const roleReason = useOpReason("conflicts.resolve", identity.namespace);
  const resolveReason = wholeNamespace ? roleReason : NEEDS_NAMESPACE;
  const [rows, setRows] = useState<ConflictRow[] | null>(null);
  const [settledPage, setSettledPage] = useState(false);
  // The next older page (conflicts.list is keyed by version), and how many the namespace
  // holds in all.
  const [next, setNext] = useState<number | string | null>(null);
  const [total, setTotal] = useState<ConflictCount | null>(null);
  // The line whose two memories trade sides, so either can be side A: the one decided.
  const [swapped, setSwapped] = useState<string | null>(null);
  // Side B's key as its card read it by id, for a peer the queue does not list.
  const [peerRead, setPeerRead] = useState<{ id: string; key: string } | null>(null);
  const [backlog, setBacklog] = useState<ConflictBacklog | null>(null);
  const [resolverEvents, setResolverEvents] = useState<AuditEntry[]>([]);
  const [historyIncomplete, setHistoryIncomplete] = useState(false);
  const [loadingResolver, setLoadingResolver] = useState(false);
  // The resolver's judgements are read when asked for: a page of audit rows is no read for every visit.
  const [suggestionsAsked, setSuggestionsAsked] = useState(false);
  const [suggestionPage, setSuggestionPage] = useState<{ order: string[]; start: number } | null>(null);
  const [bulkSelected, setBulkSelected] = useState<Set<string>>(new Set());
  const [bulkResults, setBulkResults] = useState<
    (ResolverAcceptResult & { targetKey: string; peerKey: string })[] | null
  >(null);
  // Pairs a bulk accept left stale or failed: sent again they answer the same, so they
  // leave the suggestions until the queue reloads.
  const [unsettled, setUnsettled] = useState<Set<string>>(new Set());
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [index, setIndex] = useState(0);
  const [draft, setDraft] = useState<{ scope: string; text: string } | null>(null);
  const reasonField = useRef<HTMLTextAreaElement>(null);
  const comparisonNow = useRef<DecisionScope>();
  const batchNow = useRef<DecisionScope>();
  const resumeTyping = useRef<{
    scope: string;
    start: number;
    end: number;
    direction: HTMLTextAreaElement["selectionDirection"];
  } | null>(null);
  const selectedNow = useRef<ConflictPosition | null>(null);
  const resumeAfterRead = useRef<ConflictPosition | null>(null);
  const [busy, setBusy] = useState(false);
  // Bumped by Retry, and when a decision empties the loaded rows while more wait past
  // them: the refetch runs through the namespace-keyed effect, so a reply that lands after
  // a namespace switch is dropped.
  const [reload, setReload] = useState(0);
  const [lastDecision, setLastDecision] = useState<"counted" | "uncounted" | null>(null);
  // The rows flagged for restating a value another row replaced: read with the queue.
  const [newFlags, setNewFlags] = useState(0);
  // Only a namespace reader can check whether a row repeats a retired value.
  const restates = useRestates(identity.org, identity.namespace, reload, wholeNamespace ? rows : [], newFlags);
  const rowsOnlyReload = useRef<number | null>(null);
  const queueSignal = useRef<AbortSignal>();
  const resolverLoadingNow = useRef(false);
  // Once the peer read succeeds, retry only the failed audit read.
  const peersLoaded = useRef(false);
  const reloadNow = useRef(reload);
  reloadNow.current = reload;
  // The reload keeps what is on screen until it answers; another namespace starts over,
  // during render, so the old queue (and its decision buttons) never paints under it. The
  // count and the cursor are the queue's too: none of them carries over.
  const queueKey = `${identity.org}/${identity.namespace}`;
  const [queueFor, setQueueFor] = useState(queueKey);
  // The visit to this namespace a decision or a Load more was made in, for an answer that
  // lands after: it changes nothing here, its busy flags included. A count, not the name:
  // a switch away and back is another visit.
  const visit = useRef(0);
  if (queueFor !== queueKey) {
    rowsOnlyReload.current = null;
    resumeAfterRead.current = null;
    resumeTyping.current = null;
    visit.current += 1;
    setQueueFor(queueKey);
    setSwapped(null);
    setPeerRead(null);
    setDraft(null);
    setLastDecision(null);
    setRows(null);
    setTotal(null);
    setBacklog(null);
    setNext(null);
    setError(null);
    setBulkResults(null);
    // A decision or a Load more still out was the old queue's: its controls are free here.
    setBusy(false);
    setLoadingMore(false);
    setLoadingResolver(false);
  }
  // The last page removes Load more, which held the focus: it goes to the first conflict
  // that page added, else the last one in the queue (a page can add none: its rows can pair
  // with rows on hand).
  const queueBox = useRef<HTMLDivElement>(null);
  const comparison = useRef<HTMLElement>(null);
  // The queue's keys are one tab stop, as every row list (lib/useRowNav).
  const queueNav = useRowNav({ enabled: (rows?.length ?? 0) > 0, detail: comparison });
  const focusAdded = useRef<number | null>(null);
  // Conflicts decided here, by id and the version decided, whichever visit: no read (a
  // re-read on a return, a Load more) offers that version again, even one the server
  // answered before the decision was visible. A later version is a new conflict (a write
  // flagged it again) and is offered.
  const decidedAt = useRef<ConflictVersions>(new Map());
  // A restored copy keeps the source's memory ids.
  const decisionKey = (id: string) => `${queueKey}/${id}`;
  const visibleRevision = (c: ConflictRow) =>
    JSON.stringify([decisionKey(c.memory_id), c.content_sha256, c.conflict_with, !!c.conflict_with_hidden]);
  const revision = (row: ConflictRow): ConflictRevision => ({
    version: row.version,
    exact: row.version_text ? BigInt(row.version_text) : undefined,
    visible: visibleRevision(row),
  });
  const newer = (row: ConflictRow, versions: ConflictVersions) =>
    laterRevision(revision(row), versions.get(decisionKey(row.memory_id)));
  const comparisonVersion = ({ row, peer }: QueuedConflict) =>
    JSON.stringify([
      visibleRevision(row),
      row.version_text || row.version,
      peer && visibleRevision(peer),
      peer?.version_text || peer?.version,
    ]);
  const undecided = (c: ConflictRow) => newer(c, decidedAt.current);
  // A read already in flight can still list off-screen peers after a decision.
  const readsOut = useRef(new Set<Set<string>>());
  // A third memory can still name a peer the decision made active. Its
  // unchanged reference is not evidence that the peer was flagged again.
  const earlierLinks = useRef(new Map<string, ConflictVersions>());
  const rememberDecisions = (history: ConflictDecision[] | undefined, after: number) => {
    for (const decision of history ?? []) {
      if (decision.sequence <= after) continue;
      for (const [key, version] of decision.resolved ?? []) {
        if (laterRevision(version, decidedAt.current.get(key))) decidedAt.current.set(key, version);
      }
      for (const [key, links] of decision.unseen ?? []) {
        earlierLinks.current.set(key, links);
        for (const out of readsOut.current) out.add(key);
      }
    }
  };
  const awaitingPartner = useRef(new Map<string, ConflictRow>());
  const openRows = (page: ConflictRow[], shown: ConflictRow[], more: boolean) => {
    const added = page.filter(undecided);
    const previous = earlierLinks.current;
    if (!previous.size) return added;
    // Both a refill and the retry of a pending page can be stale. Give an
    // unseen peer's new partner a chance to arrive on a later page.
    const waiting = awaitingPartner.current;
    const candidates = new Map([...waiting.values(), ...added].map((row) => [row.memory_id, row]));
    // Both peers can be off screen at the decision. Read their pages with
    // sequential consistency so a new pair can span two such pages.
    const partners = new Map([...candidates.values(), ...shown].filter(undecided).map((row) => [row.memory_id, row]));
    waiting.clear();
    let recheckFlags = false;
    const open = [...candidates.values()].filter((row) => {
      if (!undecided(row)) return false;
      const key = decisionKey(row.memory_id);
      const earlier = previous.get(key);
      if (!earlier) return true;
      const fresh = row.conflict_with.some((id) => {
        const other = partners.get(id);
        return other?.conflict_with.includes(row.memory_id) && id !== row.memory_id && newer(other, earlier);
      });
      // A restatement has no reciprocal peer. When we know a decided version,
      // undecided already checked it, even if a later reply omitted versions.
      if (!fresh) {
        if (!decidedAt.current.has(key)) {
          if (more) waiting.set(row.memory_id, row);
          return false;
        }
        recheckFlags = true;
      }
      previous.delete(key);
      return true;
    });
    if (recheckFlags && shown.length) setNewFlags((n) => n + 1);
    return open;
  };
  // The count is read fresh (no replica's cache) and a resolve answers the namespace's
  // count after its writes, which the queue takes as is; a count read still out then is
  // older, and its answer is dropped. After a resolve that answers no count, each count read
  // out collects the conflicts decisions take meanwhile instead and subtracts them from its
  // answer.
  const countsOut = useRef(new Set<Removed & { stale: boolean }>());
  const countRefresh = useRef(0);
  // The namespace on screen as of the latest render, for a resolve's count.
  const queueNow = useRef(queueKey);
  queueNow.current = queueKey;
  // The rows on screen as of the latest render, for an answer from another visit.
  const rowsNow = useRef(rows);
  rowsNow.current = rows;
  const totalNow = useRef(total);
  totalNow.current = total;

  const reread = useCallback((preserveSelection: boolean) => {
    if (preserveSelection && rowsNow.current?.length) {
      resumeAfterRead.current = selectedNow.current;
      const field = reasonField.current;
      if (field && field === document.activeElement) {
        resumeTyping.current = {
          scope: comparisonNow.current?.scope ?? "",
          start: field.selectionStart,
          end: field.selectionEnd,
          direction: field.selectionDirection,
        };
      }
    }
    rowsOnlyReload.current = null;
    setLastDecision(null);
    setRows(null);
    setTotal(null);
    setBacklog(null);
    setReload((n) => n + 1);
  }, []);
  // When a decision finishes on another tab, pass the exact versions it
  // settled to the reopened queue. A peer we never saw requires a fresh list.
  const byId = new Map(rows?.map((r) => [r.memory_id, r]));
  const decisions = useConflictDecisions((s) => s[queueKey]);
  // A retry can start inside a request that predates the decision.
  const needsFreshRows = () => reload > 0 || !!decisions?.length || earlierLinks.current.size > 0;
  const handled = useRef<{ queueKey: string; sequence: number } | null>(null);
  const announceDecision = (gone: Set<string>, handledHere: boolean, affected?: Record<string, string>) => {
    const versions: ConflictVersions = new Map();
    const unseen = new Map<string, ConflictVersions>();
    for (const id of gone) {
      const row = byId.get(id);
      if (!row) unseen.set(decisionKey(id), new Map());
      const exact = affected?.[id];
      if (exact)
        versions.set(decisionKey(id), {
          version: Number(exact),
          exact: BigInt(exact),
          visible: row && visibleRevision(row),
        });
      else if (row) versions.set(decisionKey(id), revision(row));
    }
    if (unseen.size) {
      for (const row of byId.values()) {
        for (const id of row.conflict_with) unseen.get(decisionKey(id))?.set(decisionKey(row.memory_id), revision(row));
      }
    }
    const history = conflictDecided(queueKey, versions, unseen);
    rememberDecisions(history, handled.current?.queueKey === queueKey ? handled.current.sequence : 0);
    if (handledHere && queueNow.current === queueKey)
      handled.current = { queueKey, sequence: history[history.length - 1].sequence };
  };

  useAbortableEffect(
    (signal, live) => {
      queueSignal.current = signal;
      setLoadingMore(false);
      resolverLoadingNow.current = false;
      setLoadingResolver(false);
      focusAdded.current = null;
      setError(null);
      setResolverEvents([]);
      setHistoryIncomplete(false);
      peersLoaded.current = false;
      awaitingPartner.current.clear();
      setSuggestionsAsked(false);
      setSuggestionPage(null);
      setBulkSelected(new Set());
      setUnsettled(new Set());
      const goneHere = new Set<string>();
      readsOut.current.add(goneHere);
      const resume = resumeAfterRead.current;
      readConflictRows({ org: identity.org, namespace: identity.namespace }, resume, signal, needsFreshRows())
        .then((r) => {
          if (live()) {
            const nextRows = openRows(
              r.rows.filter((c) => !goneHere.has(decisionKey(c.memory_id))),
              [],
              r.next !== null,
            );
            // A delayed reply can require a fresh read while someone drafts a
            // reason. Keep their place only if the exact comparison survives.
            const selected = resume
              ? conflictsOf(nextRows).findIndex((q) => comparisonVersion(q) === resume.selection)
              : -1;
            resumeAfterRead.current = null;
            setSettledPage(r.rows.length > 0 && nextRows.length === 0);
            setRows(nextRows);
            setNext(r.next);
            setIndex(Math.max(0, selected));
            if (selected < 0) setDraft(null);
          }
        })
        .catch((e) => {
          if (live()) setError(e);
        })
        .finally(() => readsOut.current.delete(goneHere));
      if (rowsOnlyReload.current === reload) return;
      // A fresh queue supersedes any pending refresh from a prior decision.
      countRefresh.current += 1;
      const countHere = { conflicts: 0, memories: 0, stale: false };
      countsOut.current.add(countHere);
      // Shared with the sidebar's badge, which takes this count instead of asking again.
      sharedReviewCount({ org: identity.org, namespace: identity.namespace }, true)
        .then((r) => {
          if (!live()) return;
          if (!countHere.stale) setTotal(remainingCount(conflictCount(r), countHere));
          if (!countHere.stale && countHere.memories === 0) setBacklog(r.backlog ?? null);
        })
        .catch(() => {
          if (live() && !countHere.stale && countHere.memories === 0) setTotal(null);
        })
        .finally(() => countsOut.current.delete(countHere));
    },
    [identity.org, identity.namespace, reload],
  );

  // A new conflict can arrive after the last page loaded. A batch or a failed
  // count leaves the remaining total unknown, so check an emptied page once.
  const refilling =
    rows?.length === 0 &&
    lastDecision !== null &&
    (lastDecision === "uncounted" || next !== null || hasConflicts(total));
  useEffect(() => {
    if (!lastDecision || rows === null) return;
    setLastDecision(null);
    if (refilling) {
      rowsOnlyReload.current = reload + 1;
      setRows(null);
      setReload(reload + 1);
    }
  }, [rows, lastDecision, refilling, reload]);

  const staleResults = bulkResults?.some((r) => r.status !== "resolved");
  const refreshConflicts = (
    <Button
      htmlType="button"
      type="secondary"
      disabled={busy || loadingMore || loadingResolver || rows === null}
      onClick={() => {
        focusViewHeading();
        setBulkResults(null);
        reread(true);
      }}
    >
      Refresh conflicts
    </Button>
  );
  const bulkOutcome = bulkResults && (
    <div role="status" className="mt-3 text-sm">
      <ul className="m-0 space-y-1 pl-5">
        {bulkResults.map((r) => (
          <li key={`${r.memory_id}/${r.peer_id}`} className="break-words">
            {r.status === "resolved"
              ? `Kept ${r.targetKey} and retired ${r.peerKey}.`
              : `Skipped ${r.targetKey} and ${r.peerKey}. ${r.reason || (r.status === "stale" ? "The conflict changed." : "The update failed.")}`}
          </li>
        ))}
      </ul>
      {staleResults && refreshConflicts}
    </div>
  );

  /** Remove only the versions submitted, even if a later visit already shows new conflicts. */
  const removeResolvedRows = (gone: Set<string>): QueueChange => {
    if (queueNow.current !== queueKey) return { conflicts: 0, memories: 0, loaded: { conflicts: 0, memories: 0 } };
    const shown = rowsNow.current ?? [];
    const keep = (c: ConflictRow) => !gone.has(c.memory_id) || (byId.has(c.memory_id) && undecided(c));
    const before = conflictsOf(shown);
    const kept = shown.filter(keep);
    const after = conflictsOf(kept);
    setRows((prev) => prev && prev.filter(keep));
    // Keep the selected conflict if it survives, else the next one that keeps a memory, or
    // clamp to the previous one when the removal reached the end.
    setIndex((i) => follow(before, after, i));
    return {
      conflicts: before.length - after.length,
      memories: shown.length - kept.length,
      loaded: { conflicts: after.length, memories: kept.length },
    };
  };

  // A resolve can already have supplied its own total. Otherwise compare
  // the fresh count with what the reviewer took off the screen.
  const refreshCounts = (myVisit: number, myQueue: string, dropped?: QueueChange) => {
    const request = ++countRefresh.current;
    const countHere = { conflicts: 0, memories: 0, stale: false };
    countsOut.current.add(countHere);
    const before = totalNow.current;
    const estimate = dropped?.memories && hasConflicts(dropped.loaded) ? remainingCount(before, dropped) : null;
    const scope = { org: identity.org, namespace: identity.namespace };
    const live = () =>
      visit.current === myVisit && queueNow.current === myQueue && request === countRefresh.current && !countHere.stale;
    sharedReviewCount(scope, true)
      .then(async (r) => {
        if (!live()) return;
        if (countHere.memories === 0) setBacklog(r.backlog ?? null);
        if (!dropped) return;
        const remaining = remainingCount(conflictCount(r), countHere);
        if (!remaining) return;
        // A replica may be several decisions behind. Check one page for
        // new versions before increasing the estimate above the loaded work.
        if (estimate && exceeds(remaining, dropped.loaded) && exceeds(remaining, estimate)) {
          const signal = queueSignal.current;
          if (!signal || signal.aborted) return;
          // The resolver counts are still useful if this separate read fails.
          const page = await listConflicts(scope, {
            limit: CONFLICT_PAGE,
            fresh: true,
            signal: queueReadSignal(signal),
          }).catch(() => null);
          if (!page || !live() || signal.aborted) return;
          const known = new Map(rowsNow.current?.map((row) => [decisionKey(row.memory_id), revision(row)]));
          if (!page.rows.some((row) => undecided(row) && newer(row, known))) return;
        }
        // A queue read started before this refresh may still be in flight.
        for (const out of countsOut.current) if (out !== countHere) out.stale = true;
        setTotal(remaining);
        // A refill may already have read one side of a pair. Keep its
        // cursor so the next read can find the other side.
        if (hasConflicts(remaining) && rowsNow.current?.length === 0 && !awaitingPartner.current.size)
          setLastDecision("counted");
      })
      .catch(() => {
        if (live()) setBacklog(null);
      })
      .finally(() => countsOut.current.delete(countHere));
  };

  useLayoutEffect(() => {
    const last = handled.current;
    const latest = decisions?.at(-1);
    const sequence = latest?.sequence ?? 0;
    const returning = last?.queueKey !== queueKey;
    handled.current = { queueKey, sequence };
    if (!returning && last.sequence === sequence) return;
    // A decision can finish in Exceptions. Apply it before the first read
    // on return, without starting a second request.
    rememberDecisions(decisions, returning ? 0 : last.sequence);
    if (returning) return;
    // A full reload clears the resolver history and any unrelated checks.
    // Apply a single known change in place while reviewing suggestions.
    const versions = latest?.resolved;
    // A page still in flight can contain a settled version we haven't seen.
    // Another write under the same ID must remain eligible.
    if (!bulkSelected.size || !rows?.length || !versions || latest.unseen?.size || sequence !== last.sequence + 1) {
      reread(true);
      return;
    }
    const gone = new Set(rows.filter((row) => !newer(row, versions)).map((row) => row.memory_id));
    const dropped = removeResolvedRows(gone);
    if (dropped.memories) {
      setLastDecision("uncounted");
      setTotal((total) => remainingCount(total, dropped));
    }
    for (const out of countsOut.current) out.stale = true;
    refreshCounts(visit.current, queueKey, dropped);
  });

  // A late answer can replace the comparison or remove a checked suggestion.
  // A prompt belongs to the exact choice. A decision already sent belongs to the queue.
  let draftScope = "";
  let batchScope = "";
  useLayoutEffect(() => {
    comparisonNow.current = keepConfirmation(comparisonNow.current, draftScope);
    batchNow.current = keepConfirmation(batchNow.current, batchScope);
  });
  useLayoutEffect(
    () => () => {
      comparisonNow.current?.stop.abort();
      batchNow.current?.stop.abort();
    },
    [queueKey, reload],
  );

  // The skeleton replaces the reason field. Resume only if the reviewer
  // hasn't moved focus and the decision still means the same thing.
  useLayoutEffect(() => {
    const saved = resumeTyping.current;
    if (!saved || (!error && (rows === null || !restates))) return;
    resumeTyping.current = null;
    if (document.activeElement !== document.body) return;
    const field = reasonField.current;
    if (field && !field.disabled && comparisonNow.current?.scope === saved.scope) {
      field.focus();
      field.setSelectionRange(saved.start, saved.end, saved.direction);
    } else if (comparison.current) comparison.current.focus();
    else focusViewHeading();
  }, [rows, error, restates]);

  useEffect(() => {
    const at = focusAdded.current;
    if (at === null || loadingMore || !restates) return;
    focusAdded.current = null;
    if (next !== null || document.activeElement !== document.body) return;
    const keys = queueBox.current?.querySelectorAll<HTMLElement>("tbody button") ?? [];
    (keys[at] ?? keys[keys.length - 1])?.focus();
  });

  // The next older page joins the queue; the decision in progress stays where it is.
  const loadMore = async (forSuggestions = false) => {
    if (next === null || !rows) return rows;
    const signal = queueSignal.current;
    if (!signal || signal.aborted) return;
    const myVisit = visit.current;
    const current = () => !signal.aborted && visit.current === myVisit && reloadNow.current === reload;
    const goneHere = new Set<string>();
    readsOut.current.add(goneHere);
    setLoadingMore(true);
    try {
      const stop = queueReadSignal(signal);
      const page = () =>
        listConflicts(
          { org: identity.org, namespace: identity.namespace },
          {
            limit: forSuggestions ? CONFLICT_LIMIT : CONFLICT_PAGE,
            before_version: next,
            ...(needsFreshRows() && { fresh: true }),
            signal: stop,
          },
        );
      let r = await page();
      const rechecked = new Set<string>();
      // A retry can fill a vacated slot with another decided peer. Recheck
      // each peer once when it appears, since it may have a new conflict.
      while (current()) {
        const changed = r.rows.filter((c) => goneHere.has(decisionKey(c.memory_id)) && !rechecked.has(c.memory_id));
        if (!changed.length) break;
        for (const c of changed) rechecked.add(c.memory_id);
        r = await page();
      }
      if (!current()) return;
      peersLoaded.current = forSuggestions;
      if (!forSuggestions) {
        setSuggestionsAsked(false);
        setResolverEvents([]);
        setBulkSelected(new Set());
        setSuggestionPage(null);
      }
      const shown = rowsNow.current ?? [];
      const added = openRows(r.rows, shown, (r.next_version_cursor ?? r.next_before_version) !== null);
      setSettledPage(r.rows.length > 0 && added.length === 0);
      const joined = (prev: ConflictRow[]) => {
        const have = new Set(prev.map((c) => c.memory_id));
        return [...prev, ...added.filter((c) => !have.has(c.memory_id))];
      };
      setRows((prev) => prev && joined(prev));
      // A new row can pair with one listed earlier, adding a line above the selected one:
      // the selection follows its conflict.
      const before = conflictsOf(shown);
      const after = conflictsOf(joined(shown));
      const had = new Set(before.map((q) => q.key));
      focusAdded.current = forSuggestions ? null : after.findIndex((q) => !had.has(q.key));
      setIndex((i) => follow(before, after, i));
      setNext(r.next_version_cursor ?? r.next_before_version);
      return joined(shown);
    } catch (e) {
      if (!current()) return;
      if (forSuggestions) throw e;
      toastError("Couldn't load more conflicts", e, { read: true });
    } finally {
      readsOut.current.delete(goneHere);
      if (current()) setLoadingMore(false);
    }
  };

  if (error) {
    return (
      <>
        <BacklogSummary backlog={backlog} />
        {bulkOutcome}
        <ListState kind="error" things="conflicts" error={error} onRetry={() => setReload((n) => n + 1)} />
      </>
    );
  }
  // Emptied with more past it: the reload is reading them, so the queue is loading, not empty.
  if (rows === null || refilling || !restates)
    return (
      <>
        <BacklogSummary backlog={backlog} />
        {bulkOutcome}
        <QueueTable conflicts={[]} current={null} onPick={() => {}} loading />
      </>
    );
  const moreConflicts = next !== null && (
    <BusyButton
      type="secondary"
      htmlType="button"
      fillWidth
      className="mt-3"
      busy={loadingMore}
      disabled={loadingResolver}
      onClick={() => void loadMore()}
    >
      Load more
    </BusyButton>
  );
  if (rows.length === 0) {
    return (
      <>
        <BacklogSummary backlog={backlog} />
        {bulkOutcome}
        {moreConflicts ? (
          <>
            <p className="m-0 text-sm">No open conflicts on this page. Load more to check older memories.</p>
            {moreConflicts}
          </>
        ) : settledPage && hasConflicts(total) ? (
          <>
            <p className="m-0 text-sm">Only settled conflicts came back. Refresh to check the remaining count.</p>
            {!staleResults && refreshConflicts}
          </>
        ) : (
          <ListState
            kind="empty"
            icon="secure"
            title="No conflicts"
            description="A conflict is two memories that say nearly the same thing with different values, such as “the user lives in Paris” and “the user lives in Berlin”. Their keys can differ: deploy.region and deploy.primary_region can conflict. None right now means no two memories here are flagged against each other."
          />
        )}
      </>
    );
  }

  // One conflict per pair (`conflictsOf`); the cursor walks them. A guard: it can outrun
  // them only between two batched updates.
  const queued = conflictsOf(rows);
  const at = Math.min(index, queued.length - 1);
  const picked = queued[at];
  const selection = comparisonVersion(picked);
  selectedNow.current = {
    selection,
    ids: picked.peer ? [picked.row.memory_id, picked.peer.memory_id] : [picked.row.memory_id],
    oldestVersion: Math.min(picked.row.version, picked.peer?.version ?? picked.row.version),
    limit: Math.max(CONFLICT_PAGE, rows.length),
  };
  const flip = picked.peer !== undefined && swapped === selection;
  const current = flip && picked.peer ? picked.peer : picked.row;
  const other = flip ? picked.row : picked.peer;
  const suggestions = new Map<string, ResolverSuggestion>();
  const firstByPair = new Map<string, { ts: string; hash: string }>();
  const manual = new Map<string, ManualReason>();
  for (const event of resolverEvents) {
    if (!event.row_hash) continue;
    const subject = parseAuditSubject(event.subject);
    const memoryId = String(subject.memory_id || "");
    const judgedSha = String(subject.content_sha256 || "");
    const pairs = Array.isArray(subject.pairs) ? subject.pairs : [];
    for (const raw of pairs) {
      if (!raw || typeof raw !== "object") continue;
      const p = raw as Record<string, unknown>;
      const peerId = String(p.peer_id || "");
      const pairKey = [memoryId, peerId].sort().join("/");
      const first = firstByPair.get(pairKey);
      if (first) {
        if (first.ts === event.ts && first.hash !== event.row_hash) {
          suggestions.delete(pairKey);
          manual.set(pairKey, "tied");
        }
        continue;
      }
      firstByPair.set(pairKey, { ts: event.ts, hash: event.row_hash });
      const target = byId.get(memoryId);
      const peer = byId.get(peerId);
      if (!target || !peer || !target.conflict_with.includes(peerId) || !peer.conflict_with.includes(memoryId))
        continue;
      const reason = whyReviewPair(target, peer, p, judgedSha, unsettled.has(pairKey));
      if (reason) {
        manual.set(pairKey, reason);
        continue;
      }
      const key = `${memoryId}/${peerId}/${event.row_hash}`;
      suggestions.set(pairKey, {
        key,
        target,
        peer,
        confidence: Number(p.confidence),
        memory_id: memoryId,
        peer_id: peerId,
        memory_sha256: target.content_sha256,
        peer_sha256: peer.content_sha256,
      });
    }
  }
  // Keep page boundaries while a reviewer moves between batches. If an
  // earlier pair disappears, the checked pairs must stay together on screen.
  const order = suggestionPage?.order ?? [...suggestions.keys()];
  const pages: { start: number; items: ResolverSuggestion[] }[] = [];
  for (let start = 0; start < order.length; start += SUGGESTION_PAGE) {
    const items = order.slice(start, start + SUGGESTION_PAGE).flatMap((key) => suggestions.get(key) ?? []);
    if (items.length) pages.push({ start, items });
  }
  const currentPage = pages.find((page) => page.start >= (suggestionPage?.start ?? 0)) ?? pages.at(-1);
  const visiblePage = currentPage ? pages.indexOf(currentPage) : 0;
  const selectableSuggestions = currentPage?.items ?? [];
  const showSuggestions = (index: number) => {
    setSuggestionPage({ order, start: pages[index].start });
    setBulkSelected(new Set());
  };
  // A manual decision can remove a checked pair while the rest of the page stays open.
  const selectedItems = selectableSuggestions.filter((s) => bulkSelected.has(s.key));
  if (selectedItems.length)
    batchScope = JSON.stringify(
      selectedItems.map((s) => [
        s.key,
        s.target.version_text || s.target.version,
        s.peer.version_text || s.peer.version,
      ]),
    );
  // The rows the ticked suggestions retire (each `peer_id`): what rests on them is read while
  // they are ticked, so the confirm can say it.
  const retiredKeys = selectedItems.map((s) => s.peer.memory_key);

  const loadSuggestions = async () => {
    const signal = queueSignal.current;
    if (!signal || resolverLoadingNow.current || loadingMore) return;
    const myVisit = visit.current;
    const myReload = reload;
    const current = () => !signal.aborted && visit.current === myVisit && reloadNow.current === myReload;
    resolverLoadingNow.current = true;
    setLoadingResolver(true);
    try {
      // The page can end between the two sides of a conflict.
      const loaded = next === null || peersLoaded.current ? rows : await loadMore(true);
      if (!current() || !loaded) return;
      const ids = conflictsOf(loaded).flatMap(({ row, peer }) => (peer ? [row.memory_id, peer.memory_id] : []));
      const events = await resolverHistory(
        { org: identity.org, namespace: identity.namespace },
        [...new Set(ids)],
        signal,
      );
      if (!current()) return;
      setSuggestionsAsked(true);
      setHistoryIncomplete(events === null);
      setResolverEvents(events ?? []);
    } catch (e) {
      if (current()) toastError("Couldn't load resolver suggestions", e, { read: true });
    } finally {
      if (current()) {
        resolverLoadingNow.current = false;
        setLoadingResolver(false);
      }
    }
  };

  const acceptSelected = async () => {
    const signal = queueSignal.current;
    const batch = batchNow.current;
    if (resolveReason || busy || !signal || signal.aborted || batch?.scope !== batchScope) return;
    const confirming = batch.stop.signal;
    const myVisit = visit.current;
    const myQueue = queueKey;
    const myOrg = identity.org;
    const myNamespace = identity.namespace;
    const acceptResting = restingNow(identity, retiredKeys);
    const yes = await confirmAction({
      signal: confirming,
      title: `Accept ${selectedItems.length} resolver suggestion${selectedItems.length === 1 ? "" : "s"}?`,
      message: `Each pair is accepted only while both memories are the revisions shown here. Changed or protected conflicts stay in the queue.${
        acceptResting ? ` ${acceptAdds(acceptResting.n, acceptResting.atLeast)}` : ""
      }`,
      confirmLabel: "Accept suggestions",
    });
    if (!yes || confirming.aborted || signal.aborted || visit.current !== myVisit || queueNow.current !== myQueue)
      return;
    setBusy(true);
    try {
      const result = await acceptResolverSuggestions(
        { org: myOrg, namespace: myNamespace },
        selectedItems.map(({ key: _key, target: _target, peer: _peer, confidence: _confidence, ...item }) => item),
      );
      const sameVisit = !signal.aborted && visit.current === myVisit && queueNow.current === myQueue;
      const accepted = result.results.filter((r) => r.status === "resolved");
      const gone = new Set(accepted.flatMap((r) => [r.memory_id, r.peer_id]));
      if (result.resolved) announceDecision(gone, sameVisit);
      if (!sameVisit) return;
      // Keep the labels the reviewer saw, including for rows about to leave the queue.
      setBulkResults(
        result.results.map((r) => {
          const target = byId.get(r.memory_id);
          const peer = byId.get(r.peer_id);
          return {
            ...r,
            targetKey: target ? comparisonLabel(target, peer) : r.memory_id,
            peerKey: peer ? comparisonLabel(peer, target) : r.peer_id,
          };
        }),
      );
      setBulkSelected(new Set());
      const left = result.results.filter((r) => r.status !== "resolved");
      if (left.length)
        setUnsettled((keys) => new Set([...keys, ...left.map((r) => [r.memory_id, r.peer_id].sort().join("/"))]));
      toast(
        `${result.resolved} accepted · ${result.stale} stale · ${result.failed} failed`,
        result.resolved ? "ok" : "error",
      );
      if (result.resolved) {
        setBacklog(null);
        // The kept memory is active even if it names a third memory. Only that
        // third memory can still need review.
        if (gone.has(current.memory_id)) setDraft(null);
        const dropped = removeResolvedRows(gone);
        if (dropped.memories > 0) setLastDecision("uncounted");
        setTotal((total) => remainingCount(total, dropped));
        // A count already in flight may have observed either side of this write.
        for (const out of countsOut.current) out.stale = true;
        refreshCounts(myVisit, myQueue, dropped);
      }
    } catch (e) {
      if (signal.aborted || visit.current !== myVisit || queueNow.current !== myQueue) return;
      toastError("Couldn't accept resolver suggestions", e);
    } finally {
      if (visit.current === myVisit && queueNow.current === myQueue) setBusy(false);
    }
  };

  // A row whose one open conflict is that it restates a replaced value is decided against
  // the row that replaced it, which the resolve leaves as it is. One with another open
  // conflict keeps the generic decisions, with the restatement as a note, and side B is
  // that other conflict, which the resolve writes: a loaded peer that names the row back,
  // else the first it names that is not the replacing row. `conflict_with` also keeps
  // the settled and retired peers, often first. A note row whose `conflict_with` the read
  // scope cut, with no loaded peer naming it back, shows no side B: the open conflict may
  // be the cut peer, which a decision would write unseen, so none is offered here.
  // A conflict of two rows that name each other is decided against the other row of its pair.
  const restate = restateOf(current, restates, rows);
  const note = restate ? null : restateNoteOf(current, restates);
  const open =
    other?.memory_id ??
    (note
      ? current.conflict_with?.find((id) =>
          rows.some((p) => p.memory_id === id && p.conflict_with.includes(current.memory_id)),
        )
      : undefined);
  const cut = note !== null && !open && current.conflict_with_hidden === true;
  const peerId =
    restate?.successorId ??
    open ??
    (cut ? undefined : (current.conflict_with?.find((id) => id !== note?.successorId) ?? current.conflict_with?.[0]));
  const selectedPair = [current.memory_id, peerId].sort().join("/");
  // An unscoped decision settles every open conflict of A. A named peer may be on a later
  // page or already settled, so distinguish references from confirmed conflicts.
  const alsoWith = [...new Set(current.conflict_with)].filter((id) => id && id !== current.memory_id && id !== peerId);
  const multiple = !cut && (alsoWith.length > 0 || current.conflict_with_hidden === true);
  // Only the conflict list proves that the two memories name each other. A read by
  // id can show B's value, but cannot justify a decision scoped to B.
  const pair = !multiple && !restate ? other : undefined;
  const unpaired = !cut && !restate && !other && !multiple;
  const allConflicts = multiple || unpaired;
  // A late reply, a page of peers or a swap can change what the next decision
  // means. Never record a reason written for another comparison.
  draftScope = JSON.stringify([selection, current.memory_id, peerId, allConflicts, !!restate]);
  const reason = draft?.scope === draftScope ? draft.text : "";
  const decideReason = resolveReason ?? (cut ? CUT_PEER_REASON : null);
  const missingMemories = (total?.memories ?? 0) > rows.length;
  const missingConflicts = (total?.conflicts ?? 0) > queued.length;
  const missing = missingMemories || missingConflicts;
  const held =
    missingMemories && !missingConflicts
      ? null
      : total?.conflicts != null
        ? Math.max(total.conflicts, queued.length)
        : total && next === null
          ? queued.length
          : null;

  // Side B by key, for the delete's confirm and a decision's notice, as its card names it:
  // the value that replaced a restated one, else the peer the queue lists or the card read
  // by id. None for a peer the card could not read.
  const peerKey =
    restate?.successorKey ??
    (peerId ? byId.get(peerId)?.memory_key : undefined) ??
    (peerRead !== null && peerRead.id === peerId ? peerRead.key : undefined);
  const displayed =
    peerId && peerKey !== undefined
      ? (byId.get(peerId) ?? { memory_id: peerId, memory_key: peerKey, value: null })
      : undefined;
  const targetLabel = comparisonLabel(current, displayed);
  const peerLabel = displayed ? comparisonLabel(displayed, current) : undefined;

  const decide = async (decision: ResolveDecision) => {
    const signal = queueSignal.current;
    const active = comparisonNow.current;
    if (decideReason || !signal || signal.aborted || active?.scope !== draftScope) return;
    const confirming = active.stop.signal;
    const myVisit = visit.current;
    const myQueue = queueKey;
    // A contract deletes side A: it asks first, as every delete of a memory does.
    if (decision === "contract") {
      const resting = restingNow(identity, [current.memory_key]);
      const scope = pair && peerLabel ? `${peerLabel} stays. ` : "";
      const settles = allConflicts
        ? " This settles all open conflicts involving A. Only A is deleted. Memories still flagged against A become active."
        : restate
          ? " Any memories still flagged against A since you opened this page become active."
          : "";
      const yes = await confirmAction({
        signal: confirming,
        title: `Delete ${targetLabel}?`,
        // A peer keeps A in its conflict list: a restore brings A back conflicted while a
        // peer then in conflict names it, else active (`_standing` in memory.restore).
        message: `${scope}Memories → Recently deleted can restore ${targetLabel} for 14 days. It comes back active, unless a memory then in conflict still names it.${settles}${resting ? ` ${deleteAdds(resting.n)}` : ""}`,
        confirmLabel: "Delete",
        danger: true,
      });
      if (!yes) return;
    } else if (allConflicts) {
      const keep = decision === "revise";
      const yes = await confirmAction({
        signal: confirming,
        title: keep ? "Keep A in all its open conflicts?" : "Allow all related memories?",
        message: keep
          ? `Keeping ${targetLabel} retires every memory still flagged against it, including any outside this comparison.`
          : `This keeps ${targetLabel} and settles all open conflicts involving A. Memories still flagged against A become active. Loom can save exceptions for pairs with two different, nonempty keys. An exception can cover any text under those keys. This includes earlier conflicts that are already settled and proposals still on trial. The proposals stay on trial.`,
        confirmLabel: keep ? "Keep A in all conflicts" : "Allow all",
      });
      if (!yes) return;
    } else if (restate) {
      const exception =
        current.memory_key && peerKey && current.memory_key !== peerKey
          ? " If both memories are active, Loom can save an exception that covers any text under these keys, even after edits."
          : "";
      const yes = await confirmAction({
        signal: confirming,
        title: "Keep this restatement?",
        message: `This keeps the repeated claim in ${targetLabel}. It does not restore an earlier version of ${peerLabel ?? restate.successorKey}.${exception} This also settles any new conflicts involving A since you opened this page.`,
        confirmLabel: "Keep this restatement",
      });
      if (!yes) return;
    }
    if (confirming.aborted || signal.aborted || visit.current !== myVisit || queueNow.current !== myQueue) return;
    setBusy(true);
    const unresolved = () => {
      if (signal.aborted || visit.current !== myVisit || queueNow.current !== myQueue) return;
      toast("That conflict could not be resolved. It may have changed. Refreshing the queue.", "error");
      reread(true);
    };
    try {
      const res = await resolveConflict(
        { org: identity.org, namespace: identity.namespace },
        current.memory_id,
        decision,
        { ...(pair && { peer_id: pair.memory_id }), ...(reason.trim() && { reason: reason.trim() }) },
      );
      const sameVisit = !signal.aborted && visit.current === myVisit && queueNow.current === myQueue;
      if (!res.resolved) {
        unresolved();
        return;
      }
      const gone = new Set([current.memory_id, ...res.affected_memory_ids]);
      announceDecision(gone, true, res.affected_versions);
      if (sameVisit && !queueSignal.current?.aborted) {
        setBacklog(null);
        setDraft(null);
        // The first reference can be settled already. Name only the peer the server wrote.
        const peers = res.affected_memory_ids.filter((id) => id !== current.memory_id);
        const affected = !peers.length
          ? undefined
          : peers.length === 1 && peers[0] !== peerId
            ? byId.get(peers[0])
            : displayed;
        const affectedLabel = affected ? comparisonLabel(affected, current) : undefined;
        toast(
          decidedLine(
            decision,
            affected ? comparisonLabel(current, affected) : targetLabel,
            affectedLabel,
            peers.length,
          ),
          "ok",
        );
      }
      // A previously unloaded peer can already belong to a new pair.
      // Reconcile the whole comparison before offering another decision.
      if (
        queueNow.current === myQueue &&
        !queueSignal.current?.aborted &&
        res.affected_memory_ids.some(
          (id) => !byId.has(id) && (!rowsNow.current || rowsNow.current.some((row) => row.memory_id === id)),
        )
      ) {
        reread(!sameVisit);
        return;
      }
      const dropped = removeResolvedRows(gone);
      if (queueNow.current !== myQueue) return;
      // A previous visit's reply can predate every row on this page.
      const reflagged = rowsNow.current?.some((c) => gone.has(c.memory_id) && byId.has(c.memory_id) && undecided(c));
      const reported = conflictCount(res);
      const counted = sameVisit && !reflagged ? reported : null;
      setLastDecision(counted === null ? "uncounted" : "counted");
      if (counted !== null) {
        // The resolve's own count, made after its writes, for the namespace on screen.
        for (const out of countsOut.current) out.stale = true;
        setTotal(counted);
      } else {
        // A resolve whose count failed: the conflicts taken off the screen come off the count
        // as it is now (another answer may have changed it meanwhile); a peer on a page not
        // loaded comes off at the next count read. On this visit the decided conflict was on
        // screen even if an earlier answer took it off.
        const taken = {
          conflicts: Math.max(dropped.conflicts, sameVisit ? 1 : 0),
          memories: Math.max(dropped.memories, sameVisit ? 1 : 0),
        };
        setTotal((t) => remainingCount(t, taken));
        for (const out of countsOut.current) {
          out.conflicts += taken.conflicts;
          out.memories += taken.memories;
        }
      }
      if (!sameVisit) {
        if (reported !== null && !queueSignal.current?.aborted) refreshCounts(visit.current, myQueue, dropped);
        return;
      }
      // While rows remain, keep the estimate that deducted this decision. A count
      // from another replica may still include the memories we just removed.
      const emptied = rowsNow.current?.every((row) => gone.has(row.memory_id));
      refreshCounts(myVisit, myQueue, counted === null && emptied ? dropped : undefined);
    } catch (e) {
      if (visit.current !== myVisit || queueNow.current !== myQueue || queueSignal.current?.aborted) return;
      // If the resolver has unlinked this pair, the server interprets a
      // scoped allow as a request to approve two definitions.
      if (
        pair &&
        decision === "allow" &&
        e instanceof ApiError &&
        e.status === 422 &&
        e.serverMessage.includes("names no live namespace-wide definition")
      ) {
        unresolved();
        return;
      }
      toastError("Couldn't resolve the conflict", e);
    } finally {
      if (visit.current === myVisit) setBusy(false);
    }
  };

  return (
    <div>
      <div className="mb-3 text-sm text-text-muted tabular">
        Conflict {at + 1}
        {held !== null && ` of ${held.toLocaleString()}`} · resolve in order
      </div>
      <div className="mb-3 text-sm text-text-muted">
        These memories may disagree about the same fact. Compare their values and open either key for the full memory.
      </div>
      <BacklogSummary backlog={backlog} />
      {wholeNamespace && !suggestionsAsked && (
        <div className="mb-4">
          <Button
            type="secondary"
            htmlType="button"
            disabled={loadingResolver || loadingMore}
            onClick={() => void loadSuggestions()}
          >
            {loadingResolver ? "Loading suggestions…" : "Show resolver suggestions"}
          </Button>
        </div>
      )}
      {suggestionsAsked && suggestions.size === 0 && (
        <p role="status" className="m-0 mb-4 text-sm text-text-muted">
          {historyIncomplete ? (
            "Could not check the full resolver history. Review each conflict individually."
          ) : (
            <>
              <span>No verified updates to review in bulk.</span> {noUpdates(queued, manual)}
              {next !== null && " Load more conflicts to check additional pairs."}
            </>
          )}
        </p>
      )}
      {selectableSuggestions.length > 0 && (
        <Panel className="mb-4">
          <CountResting keys={retiredKeys} />
          <SectionHeading label="Resolver update suggestions" />
          <p className="m-0 mb-3 text-sm text-text-muted">
            Check each proposed change before accepting. Open a memory to read the full text.
          </p>
          <div className="mb-3 flex flex-wrap items-center gap-2">
            <Button
              type="secondary"
              htmlType="button"
              onClick={() => setBulkSelected(new Set(selectableSuggestions.map((s) => s.key)))}
              disabled={busy || !!resolveReason}
            >
              Select this page
            </Button>
            <Button
              type="empty"
              htmlType="button"
              onClick={() => setBulkSelected(new Set())}
              disabled={busy || selectedItems.length === 0}
            >
              Clear selection
            </Button>
            <span className="text-sm text-text-muted">{selectedItems.length} selected</span>
            <BusyButton
              type="primary"
              htmlType="button"
              busy={busy}
              disabled={selectedItems.length === 0 || !!resolveReason}
              onClick={() => void acceptSelected()}
            >
              Accept selected
            </BusyButton>
          </div>
          <ul className="m-0 list-none space-y-3 p-0">
            {selectableSuggestions.map((s) => (
              <li key={s.key} className="border-t border-border-subtle pt-3">
                <label className="flex items-center gap-2">
                  <input
                    type="checkbox"
                    checked={bulkSelected.has(s.key)}
                    disabled={busy || !!resolveReason}
                    onChange={(e) =>
                      setBulkSelected((prev) => {
                        const next = new Set(prev);
                        if (e.target.checked) next.add(s.key);
                        else next.delete(s.key);
                        return next;
                      })
                    }
                  />
                  <span className="text-sm">
                    Select update · Resolver confidence {(s.confidence * 100).toFixed(1)}%
                  </span>{" "}
                  <span className="sr-only">
                    Keep {comparisonLabel(s.target, s.peer)} and retire {comparisonLabel(s.peer, s.target)}
                  </span>
                </label>
                <div className="mt-2 grid gap-3 sm:grid-cols-2">
                  {(
                    [
                      ["Keep", s.target],
                      ["Retire", s.peer],
                    ] as const
                  ).map(([action, memory]) => (
                    <div key={action} className="min-w-0">
                      <div className="flex flex-wrap items-baseline gap-x-2">
                        <strong className="text-sm">{action}</strong>
                        <MemoryKey beginLookup={beginLookup} memoryId={memory.memory_id} memKey={memory.memory_key} />
                        {memory.capture_origin && (
                          <span className="break-all text-xs text-text-muted">{memory.capture_origin}</span>
                        )}
                      </div>
                      <div className="text-xs text-text-muted mt-1">
                        <ClaimTime order={memory.claim_order} created={memory.created_at} />
                      </div>
                      <p className="m-0 mt-1 break-words text-sm">{truncate(formatValue(memory.value), 220)}</p>
                    </div>
                  ))}
                </div>
              </li>
            ))}
          </ul>
          {pages.length > 1 && (
            <div className="mt-3 flex flex-wrap gap-2">
              <Button
                type="secondary"
                htmlType="button"
                disabled={visiblePage === 0 || busy}
                onClick={() => showSuggestions(visiblePage - 1)}
              >
                Previous suggestions
              </Button>
              <Button
                type="secondary"
                htmlType="button"
                disabled={visiblePage + 1 >= pages.length || busy}
                onClick={() => showSuggestions(visiblePage + 1)}
              >
                Next suggestions
              </Button>
            </div>
          )}
        </Panel>
      )}
      {bulkOutcome}
      <Panel>
        {restate && (
          <p className="m-0 mb-3 text-sm">
            This memory restates the replaced value of <strong>{restate.successorKey}</strong>.
          </p>
        )}
        {note && (
          <p className="m-0 mb-3 text-sm">
            This memory also restates the replaced value of <strong>{note.successorKey}</strong>.{" "}
            {cut ? "It names a memory outside your read scope." : "Deciding it here clears that flag too."}
          </p>
        )}
        {unpaired && (
          <p className="m-0 mb-3 text-sm">
            {peerId && !byId.has(peerId) && next !== null ? (
              <>
                Load more to check whether B also flags A. Until then, a decision here covers all open conflicts
                involving A.{" "}
                <Link
                  component="button"
                  size="sm"
                  disabled={busy || loadingMore || loadingResolver}
                  onClick={() => {
                    comparison.current?.focus();
                    void loadMore();
                  }}
                >
                  {loadingMore ? "Checking…" : "Check next page"}
                </Link>
              </>
            ) : missingMemories && next === null ? (
              "Some flagged memories are missing from this list. Use Refresh conflicts to check for the other side. A decision here covers all open conflicts involving A."
            ) : (
              "The queue has no matching pair for A. A decision here covers all open conflicts involving A."
            )}
          </p>
        )}
        {multiple && (
          <div className="mb-3 text-sm">
            <p className="m-0">
              {restate
                ? "Keeping this restatement can also create exceptions for earlier conflicts. Check the other memories named by A."
                : "This decision applies to all open conflicts involving A. Keeping A retires every memory still flagged against it."}
            </p>
            {current.conflict_with_hidden && <p className="m-0">Some related memories are outside your access.</p>}
            {alsoWith.length > 0 && (
              <RelatedMemories
                key={JSON.stringify([identity.org, identity.namespace, selectedPair, current.memory_id])}
                ids={alsoWith}
                byId={byId}
                beginLookup={beginLookup}
              />
            )}
          </div>
        )}
        {!multiple &&
          !cut &&
          peerKey !== undefined &&
          (!current.memory_key || !peerKey || current.memory_key === peerKey) && (
            <p className="m-0 mb-3 text-sm">
              {pair && "You can keep both memories. "}A saved exception requires two different, nonempty keys.
            </p>
          )}
        {pair && current.memory_key && peerKey && current.memory_key !== peerKey && (
          <p className="m-0 mb-3 text-sm text-text-muted">
            Allow both usually saves an exception for these two values. Some exceptions cover any text under the keys,
            even after edits. Check the scope in Exceptions.
          </p>
        )}
        {suggestionsAsked && !historyIncomplete && other && !restate && !suggestions.has(selectedPair) && (
          <p className="m-0 mb-3 text-sm">{REVIEW_REASON[manual.get(selectedPair) ?? "missing"]}</p>
        )}
        <section
          ref={comparison}
          aria-label="Compare memories"
          tabIndex={-1}
          className="grid grid-cols-1 md:grid-cols-2 gap-3 mb-4 outline-none"
        >
          <Side
            beginLookup={beginLookup}
            label="A · this memory"
            memoryId={current.memory_id}
            memKey={current.memory_key}
            value={current.value}
            pinned={current.pinned}
            writtenAt={current.created_at}
            order={current.claim_order}
            sensitive={current.sensitivity === "high"}
          />
          <PeerSide
            beginLookup={beginLookup}
            rows={rows}
            peerId={peerId}
            onRead={setPeerRead}
            label={
              restate ? "B · the value that replaced it" : cut ? "B · a memory outside your read scope" : undefined
            }
          />
        </section>
        {picked.peer && (
          <Button
            type="secondary"
            htmlType="button"
            className="mb-4"
            onClick={() => setSwapped(flip ? null : selection)}
          >
            Swap A and B
          </Button>
        )}
        <TextAreaField
          ref={reasonField}
          label="Reason for the decision"
          value={reason}
          onChange={(text) => setDraft({ scope: draftScope, text })}
          // Like the buttons, held while a decision is out: its answer moves on from here.
          disabled={busy}
          placeholder="Optional — recorded in the audit trail"
          rows={3}
        />
        {/* conflicts.propose_revision reads no high row, so a sensitive conflict gets none; a
            restatement is kept or removed, not revised. */}
        {wholeNamespace && current.sensitivity !== "high" && !restate && (
          <RevisionHint
            key={JSON.stringify([draftScope, suggestionsAsked, suggestions.has(selectedPair)])}
            memoryId={current.memory_id}
            peerId={pair?.memory_id}
            multiple={allConflicts}
            automatic={suggestionsAsked && !suggestions.has(selectedPair)}
          />
        )}
        <div className="mt-4 flex items-center justify-end gap-2 flex-wrap">
          <Button
            type="empty"
            htmlType="button"
            iconLeft="slide-in"
            onClick={() => {
              setDraft(null);
              setIndex((i) => Math.min(queued.length - 1, i + 1));
            }}
            disabled={busy || at >= queued.length - 1}
          >
            Skip
          </Button>
          {restate ? (
            // No revise: with no peer flagged against A it would only clear the flag, which
            // allow does and also keeps the pair from being flagged again.
            <>
              <Unavailable reason={decideReason}>
                <Button type="secondary" htmlType="button" onClick={() => decide("allow")} disabled={busy}>
                  Keep this restatement
                </Button>
              </Unavailable>
              <Unavailable reason={decideReason}>
                <Button
                  type="primary"
                  htmlType="button"
                  iconLeft="cross"
                  onClick={() => decide("contract")}
                  disabled={busy}
                >
                  Remove this restatement
                </Button>
              </Unavailable>
            </>
          ) : (
            <>
              <Unavailable reason={decideReason}>
                <Button type="secondary" htmlType="button" onClick={() => decide("allow")} disabled={busy}>
                  {allConflicts ? "Allow all" : "Allow both"}
                </Button>
              </Unavailable>
              <Unavailable reason={decideReason}>
                <Button
                  type="secondary"
                  htmlType="button"
                  iconLeft="cross"
                  onClick={() => decide("contract")}
                  disabled={busy}
                >
                  Drop A
                </Button>
              </Unavailable>
              <Unavailable reason={decideReason}>
                <Button
                  type="primary"
                  htmlType="button"
                  iconLeft="check"
                  onClick={() => decide("revise")}
                  disabled={busy}
                >
                  {allConflicts ? "Keep A in all conflicts" : "Keep A"}
                </Button>
              </Unavailable>
            </>
          )}
        </div>
      </Panel>

      <SectionHeading
        label="Queue"
        level={2}
        className="mt-6"
        caption={
          held !== null
            ? `${queued.length} of ${held} loaded`
            : missingMemories
              ? `Flagged memories · ${rows.length} of ${total?.memories} loaded`
              : `${queued.length} loaded`
        }
        actions={!staleResults && next === null && missing && refreshConflicts}
      />
      <div ref={queueBox}>
        <div ref={queueNav}>
          <QueueTable
            conflicts={queued}
            current={picked.key}
            onPick={(i) => {
              if (i !== at) setDraft(null);
              setIndex(i);
              comparison.current?.focus();
              comparison.current?.scrollIntoView?.({ block: "nearest" });
            }}
            busy={loadingMore}
            picking={!busy}
          />
        </div>
      </div>
      {moreConflicts}
    </div>
  );
}

/** One resolver state's memories by where they came from. A server one build behind sends no
 *  `agent_written` and counts those memories as unknown, so the line leaves that part out. */
function sourcesLine(c: ConflictSourceCounts): string {
  return [
    `${fmtInt(c.plugin_captured)} captured in coding sessions`,
    `${fmtInt(c.caller_written)} written by a person`,
    ...(c.agent_written === undefined ? [] : [`${fmtInt(c.agent_written)} written by an agent or service`]),
    `${fmtInt(c.unknown)} from an unknown source`,
  ].join(" · ");
}

/** Why the resolver judges nothing, by the code of the `/v1/health` problem that says so. A
 *  reviewer who does not run the deployment never sees that problem on the banner. */
const RESOLVER_STOPPED: Record<string, string> = {
  [`${JOB_KEY_MISSING}conflict_resolver_model`]: "The resolver is off because its model has no key.",
  [RESOLVER_OFF]: "The resolver is off.",
};

/** Health can explain a stopped resolver even when the source counts are unavailable. */
function BacklogSummary({ backlog }: { backlog: ConflictBacklog | null }) {
  const problem = useHealthProblems().find((p) => Object.hasOwn(RESOLVER_STOPPED, p.code));
  const stopped = problem ? RESOLVER_STOPPED[problem.code] : "";
  return (
    <>
      {stopped && (
        <p className="m-0 mb-2 text-sm" role="status">
          {stopped} Review new conflicts individually.
        </p>
      )}
      {backlog && <BacklogSources backlog={backlog} />}
    </>
  );
}

function BacklogSources({ backlog }: { backlog: ConflictBacklog }) {
  const states = [
    ["Waiting for the resolver", backlog.pending_judgement],
    ["Judged by the resolver, still open", backlog.resolver_judged],
    ["Flagged by similarity alone", backlog.cosine_only],
  ] as const;
  if (states.every(([, c]) => c.plugin_captured + c.caller_written + (c.agent_written ?? 0) + c.unknown === 0))
    return null;
  return (
    <div className="mb-3 text-sm">
      <details>
        <Summary>Resolver status and memory sources</Summary>
        <div className="mt-2 grid grid-cols-1 gap-3 md:grid-cols-3">
          {states.map(([label, counts]) => (
            <section key={label} aria-label={label}>
              <h3 className="m-0 text-sm">{label}</h3>
              <p className="m-0 text-sm text-text-muted tabular">{sourcesLine(counts)}</p>
            </section>
          ))}
        </div>
        <p className="m-0 mt-2 text-xs text-text-muted">
          These totals count memories. A memory can appear in several conflicts. Comparing it with one memory doesn't
          cover its other pairs.
        </p>
      </details>
    </div>
  );
}

/** What a decision did, for its notice: memory A by key, B by key when known, and `others`,
 *  how many memories besides A the resolve wrote. */
export function decidedLine(decision: ResolveDecision, a: string, b: string | undefined, others: number): string {
  if (others === 0) return decision === "contract" ? `Deleted ${a}` : `Kept ${a}`;
  const rest = others > 1 ? `${others} memories` : (b ?? "the other memory");
  if (decision === "revise") return `Kept ${a}; ${rest} retired`;
  if (decision === "contract") return `Deleted ${a}; ${rest} ${others > 1 ? "stay" : "stays"}`;
  return others > 1 ? `${a} and ${rest} stand` : `${a} and ${rest} both stand`;
}

/** A rule-based suggestion for the same decision the buttons offer. */
function RevisionHint({
  memoryId,
  peerId,
  automatic,
  multiple,
}: {
  memoryId: string;
  peerId?: string;
  automatic: boolean;
  multiple: boolean;
}) {
  const identity = useIdentity();
  // null until asked; `gone` when the conflict is no longer open.
  const [hint, setHint] = useState<RevisionSuggestion[] | "gone" | null>(null);
  const mounted = useMounted();
  const [busy, setBusy] = useState(false);
  const region = useRef<HTMLDivElement>(null);
  const ask = async (manual = true) => {
    setBusy(true);
    try {
      const r = await proposeRevision({ org: identity.org, namespace: identity.namespace }, memoryId, peerId);
      if (!mounted.current) return;
      setHint(r.found ? r.suggestions : "gone");
      // The link that had focus is gone; the answer takes it.
      if (manual) region.current?.focus();
    } catch (e) {
      if (manual && mounted.current) toastError("Couldn't read a suggestion", e, { read: true });
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  useEffect(() => {
    if (automatic && hint === null && !busy) void ask(false);
  }, [automatic]);
  return (
    <div className="mt-3 text-sm">
      {hint === null && (
        <Link component="button" size="sm" onClick={() => void ask()} disabled={busy}>
          {busy ? "Checking the decision…" : "Suggest a decision"}
        </Link>
      )}
      {/* Mounted empty, so the answer is announced when it fills in. */}
      <div ref={region} role="status" tabIndex={-1} className="outline-none">
        {hint === "gone" && "This conflict is no longer open."}
        {Array.isArray(hint) && hint.length === 0 && "No suggestion for this conflict."}
        {Array.isArray(hint) &&
          hint.map((s) =>
            s.decision === "allow" ? (
              <p key={s.decision}>
                <strong>Can these claims coexist?</strong> Different keys can still describe the same fact. Check which
                project, team or date each claim applies to.
                {multiple
                  ? " Choose Allow all only if A can coexist with every related memory."
                  : " Choose Allow both only if both claims can hold."}
              </p>
            ) : (
              <p key={s.decision}>
                <span className="text-text-muted">Rule-based suggestion for memory A · </span>
                <strong>
                  {s.decision === "contract" ? "Drop A" : multiple ? "Keep A in all conflicts" : "Keep A"}
                </strong>
                {" — "}
                {s.rationale}
              </p>
            ),
          )}
      </div>
    </div>
  );
}

/** The conflicts on hand, one row each, named by the keys of their memories; the one being
 *  decided is the active row, and a key opens that conflict. The first read is the table's
 *  header over a skeleton. */
function QueueTable({
  conflicts,
  current,
  onPick,
  loading = false,
  busy = false,
  picking = true,
}: {
  conflicts: QueuedConflict[];
  current: string | null;
  onPick: (index: number) => void;
  loading?: boolean;
  busy?: boolean;
  /** Off while a decision is out: its answer picks the next conflict. */
  picking?: boolean;
}) {
  return (
    <Table
      aria-label="Conflicts"
      aria-busy={loading || busy || undefined}
      noDataMessage={loading ? <TableSkeleton label="Loading conflicts" /> : undefined}
      size="sm"
      headers={[{ label: "Key" }, { label: "Pinned", width: "90px" }, { label: "Written", width: "120px" }]}
      rows={conflicts.map(({ key, row: c, peer }, i) => ({
        id: key,
        isActive: key === current,
        items: [
          {
            label: (
              <Link
                component="button"
                type="button"
                data-row-open=""
                size="sm"
                weight="mono"
                className="min-w-0 max-w-full truncate text-left"
                aria-current={key === current || undefined}
                aria-disabled={!picking || undefined}
                onClick={() => picking && onPick(i)}
              >
                {peer ? `${comparisonLabel(c, peer)} and ${comparisonLabel(peer, c)}` : c.memory_key}
              </Link>
            ),
          },
          { label: c.pinned || peer?.pinned ? "Pinned" : <span className="text-text-muted">—</span> },
          { label: <ListTime time={c.created_at} quiet className="text-text-muted" /> },
        ],
      }))}
    />
  );
}

// ─── Learnings panel ───────────────────────────────────────────────────

// One read of learnings: a list as long as this may hold more.
const LEARNINGS_READ = 50;
const LEARNING_STATUSES: readonly LearningStatus[] = ["pending", "promoted", "rejected"];
// A rewritten draft is listed with the rejected ones: its own text was not accepted.
const STATUS_LABEL: Record<LearningStatus, string> = {
  pending: "Pending",
  promoted: "Promoted",
  rejected: "Rejected or rewritten",
};

const plural = (n: number, one: string) => `${n} ${n === 1 ? one : `${one}s`}`;

// A rule a bot stated about itself in conversations (`assistant_turn`).
const isAgentRule = (r: LearningEntry) => r.source_kind === "assistant_turn";

// What filed a candidate, in words.
const sourceLabel = (r: LearningEntry) => learningSource(r.source_kind);

// Who a promoted rule applies to: its agent, or the namespace when it names none.
const agentLabel = (r: LearningEntry) =>
  r.agent && r.agent !== "-" ? `agent ${r.agent}` : "every agent in this namespace";

// What promoting does: a named bot's reads serve the rule, and so do reads under
// agent * and knowledge.search, which are not filtered by agent.
const promoteNote = (r: LearningEntry) =>
  r.agent && r.agent !== "-"
    ? `Promote publishes this rule to the namespace's knowledge for ${r.agent}, for every user; reads across every agent and knowledge searches also find it.`
    : "Promote publishes this rule to the namespace's knowledge for every agent and every user.";

// A bot's rule is backed by distinct users, its sessions and writers beside them
// (one token can send many user_ids); every other candidate by its supporters. A
// server a release behind sends no supporter_sessions, so its rows show the stored
// supporter count.
function supportLabel(r: LearningEntry): string {
  if (isAgentRule(r) && r.supporter_sessions !== undefined) {
    const support = `${plural(r.supporter_count, "user")}, ${plural(r.supporter_sessions, "session")}`;
    return r.supporter_writers === undefined ? support : `${support}, ${plural(r.supporter_writers, "writer")}`;
  }
  return plural(r.supporter_count, "supporter");
}

const isDefinitionDraft = (r: LearningEntry) => r.source_kind === "query_history" || r.source_kind === "knowledge_gap";

// An answer the curator drafted from a shared document: only an admin lists one.
const isCuratorDraft = (r: LearningEntry) => r.source_kind === "curator_draft";

// A named live operation proposed from proven queries: the Definitions tab reviews it.
const isLiveOperationDraft = (r: LearningEntry) => r.source_kind === "live_operation";

function DefinitionDraftValue({ value }: { value: unknown }) {
  const [expanded, setExpanded] = useState(false);
  const text = formatValue(value);
  return (
    <div className="mb-2">
      <div className="text-sm text-text whitespace-pre-wrap break-words">{expanded ? text : truncate(text, 240)}</div>
      <Button type="empty" htmlType="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        {expanded ? "Hide full definition" : "Review full definition"}
      </Button>
    </div>
  );
}

function LearningsPanel({
  resolves,
  onDecided,
}: {
  /** The page's resolves: `send` for an accepted draft's report, and the notices drawn here. */
  resolves: ReturnType<typeof useFactResolves>;
  /** Hears of each decision, which the page's counts read again. */
  onDecided: () => void;
}) {
  const identity = useIdentity();
  const reviewReason = useOpReason("learnings.review", identity.namespace);
  const [status, setStatus] = useState<LearningStatus>("pending");
  const [rows, setRows] = useState<LearningEntry[] | null>(null);
  // Whether the server answered a full read, counted before the proposed operations are left
  // out: such a read may not hold every learning.
  const [fullRead, setFullRead] = useState(false);
  const [reason, setReason] = useState<Record<string, string>>({});
  const [reload, setReload] = useState(0);
  // What the curator's report holds of each pending draft in the list: the question it
  // answers and the passage it quotes. A draft the report does not hold, from a server
  // without the section or a read that failed, stays an ordinary candidate.
  const statusReason = useOpReason("curator.status", identity.namespace);
  const whoami = useStore((s) => s.whoami);
  const [drafts, setDrafts] = useState<Map<string, CuratorDraft>>(new Map());
  // The draft whose review is open: the one the address names, until another is opened.
  const [opened, setOpened] = useState<string | null>(() => urlParam("candidate"));
  const draftIds = status === "pending" ? (rows ?? []).filter(isCuratorDraft).map((r) => r.candidate_id) : [];
  const draftKey = draftIds.join(",");
  // Accept stays in view for a caller who is no person, with the server's reason. The single
  // user of a server only this machine reaches is the person, with no token.
  const isPerson =
    whoami?.authenticated === false ? isSingleUser() : !!whoami?.subject && whoami.is_service_account === false;
  const personReason = isPerson ? null : DRAFT_NEEDS_PERSON;
  // A reload after a decision keeps the list on screen, marked busy; another namespace or
  // status is another list, so it starts from the skeleton.
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // Another namespace or status starts from the skeleton, during render, so the old list
  // (and its Promote / Reject buttons) never paints under it.
  const listKey = `${identity.org}/${identity.namespace}/${status}`;
  const [listFor, setListFor] = useState(listKey);
  if (listFor !== listKey) {
    setListFor(listKey);
    setRows(null);
    setError(null);
  }

  useAbortableEffect(
    (signal, live) => {
      setRefreshing(true);
      setError(null);
      listLearnings({ org: identity.org, namespace: identity.namespace }, status, LEARNINGS_READ, undefined, {
        signal,
      })
        .then((r) => {
          if (!live()) return;
          const read = r.rows || [];
          setFullRead(read.length >= LEARNINGS_READ);
          setRows(read.filter((row) => !isLiveOperationDraft(row)));
        })
        .catch((e) => {
          if (live()) setError(e);
        })
        .finally(() => {
          if (live()) setRefreshing(false);
        });
    },
    [identity.org, identity.namespace, status, reload],
  );

  useAbortableEffect(
    (signal, live) => {
      // What is held stays on screen while the report is read again: the rows of a list
      // read again after a decision keep their reviews.
      if (!draftKey || statusReason) {
        setDrafts(new Map());
        return;
      }
      curatorStatus(
        { org: identity.org, namespace: identity.namespace },
        { limit: 1, sections: ["drafts"], candidateIds: draftKey.split(","), signal },
      )
        .then((r) => {
          if (live()) setDrafts(new Map((r.drafts?.items ?? []).map((d) => [d.candidate_id, d])));
        })
        // Without the report the drafts are listed as ordinary candidates.
        .catch(() => {
          if (live()) setDrafts(new Map());
        });
    },
    [identity.org, identity.namespace, draftKey, statusReason, reload],
  );

  // A draft's review opens and closes in its row, and the address names the open one. Closing
  // one whose evidence was read for other text reads the list and the report again.
  const toggle = (r: LearningEntry) => {
    const closing = opened === r.candidate_id;
    setOpened(closing ? null : r.candidate_id);
    setViewParam("candidate", closing ? null : r.candidate_id);
    if (closing && drafts.get(r.candidate_id)?.content_sha256 !== r.content_sha256) setReload((n) => n + 1);
  };

  // `resolve`: the report an accepted or rewritten draft answers, resolved with the fact in a
  // second call once the review is written. The report is the one the reviewed draft names,
  // so an answer of the review that names none still resolves it. `value`: the text of a
  // rewrite. Answers whether the decision was written.
  const decide = async (
    id: string,
    decision: "promote" | "reject" | "rewrite",
    approvedSha256?: string,
    resolve?: FactResolve,
    value?: string,
  ) => {
    if (reviewReason) return false;
    try {
      const scope = { org: identity.org, namespace: identity.namespace };
      // A rewrite stores no reason of the reviewer's: the closed draft names the fact.
      if (decision === "rewrite") await reviewLearning(scope, id, decision, "", approvedSha256, value);
      // The hash goes only with a draft's acceptance: it names the text the reviewer read.
      else if (approvedSha256) await reviewLearning(scope, id, decision, reason[id] || "", approvedSha256);
      else await reviewLearning(scope, id, decision, reason[id] || "");
    } catch (e) {
      toastError("Failed", e);
      return false;
    }
    const rewritten = decision === "rewrite";
    // The decision stands whatever the resolve answers: a resolve that fails is a notice.
    if (!resolve) toast(rewritten ? "Rewritten" : decision === "promote" ? "Promoted" : "Rejected", "ok");
    else if (await resolves.send({ ...resolve, rewritten }))
      toast(rewritten ? REWRITTEN_AND_RESOLVED : ACCEPTED_AND_RESOLVED, "ok");
    setReload((n) => n + 1);
    onDecided();
    return true;
  };

  return (
    <div>
      {resolves.notices}
      <ListToolbar
        label="Learning status"
        search={false}
        // A full read may not be every learning: it says it holds the newest.
        count={
          !error && rows !== null
            ? `${fullRead ? "the newest " : ""}${rows.length} ${rows.length === 1 ? "learning" : "learnings"}`
            : undefined
        }
      >
        <ButtonGroup
          aria-label="Learning status"
          options={LEARNING_STATUSES.map((s) => ({ value: s, label: STATUS_LABEL[s] }))}
          selected={status}
          onClick={(value) => {
            const next = LEARNING_STATUSES.find((s) => s === value);
            if (next) setStatus(next);
          }}
        />
      </ListToolbar>
      {!!error && <ListState kind="error" things="learnings" error={error} onRetry={() => setReload((n) => n + 1)} />}
      {!error && rows === null && (
        <LoadingSkeleton label="Loading learnings">
          <Skeleton className="h-40 w-full" />
        </LoadingSkeleton>
      )}
      {!error && rows !== null && rows.length === 0 && (
        <ListState
          kind="empty"
          icon="sparkle"
          title={`No ${status} learnings`}
          description="A learning is a candidate waiting for a person's decision: a fact several writers back, a fact seen in conversations, or a rule a bot stated about itself (when the deployment files those). Nothing is promoted without a review."
        />
      )}
      {!error && rows !== null && rows.length > 0 && (
        <div className="space-y-2" aria-busy={refreshing || undefined}>
          {rows.map((r) => {
            const draft = status === "pending" ? drafts.get(r.candidate_id) : undefined;
            if (draft)
              return (
                <CuratorDraftPanel
                  key={r.candidate_id}
                  entry={r}
                  draft={draft}
                  open={opened === r.candidate_id}
                  onToggle={() => toggle(r)}
                  reason={reason[r.candidate_id] || ""}
                  onReason={(value) => setReason((m) => ({ ...m, [r.candidate_id]: value }))}
                  reviewReason={reviewReason}
                  personReason={personReason}
                  onDecide={(decision, report, value) =>
                    decide(
                      r.candidate_id,
                      decision,
                      decision === "reject" ? undefined : r.content_sha256,
                      report && { ...report, key: r.memory_key, agent: r.agent ?? "" },
                      value,
                    )
                  }
                />
              );
            return (
              <Panel key={r.candidate_id}>
                <div className="flex flex-wrap items-center justify-between gap-3 mb-2">
                  <span className="min-w-0 break-all font-mono text-sm text-text-muted">{r.memory_key}</span>
                  <span className="text-xs text-text-muted tabular">
                    {supportLabel(r)} · conf {(r.confidence_avg ?? 0).toFixed(2)} ·{" "}
                    <ListTime time={r.proposed_at} quiet />
                  </span>
                </div>
                <div className="text-xs text-text-muted mb-2">
                  {sourceLabel(r)}
                  {isAgentRule(r) && r.agent !== undefined && <> · {agentLabel(r)}</>}
                </div>
                {isAgentRule(r) && (r.proposed_value === null || r.proposed_value === "") ? (
                  // A user erasure took the rule's last supporter: only the decision is kept.
                  <div className="text-sm text-text-muted mb-2">
                    Rule removed by a user erasure; the decision stands.
                  </div>
                ) : isDefinitionDraft(r) ? (
                  <DefinitionDraftValue value={r.proposed_value} />
                ) : (
                  <div className="text-sm text-text mb-2">{truncate(formatValue(r.proposed_value), 240)}</div>
                )}
                {/* A bot rule's rationale quotes the user turn, then what the assistant said, one per line. */}
                {r.rationale && (
                  <div className="text-sm text-text-muted mb-2 italic whitespace-pre-line">{r.rationale}</div>
                )}
                {status === "pending" && (
                  <>
                    {isAgentRule(r) && r.agent !== undefined && (
                      <div className="text-sm text-text-muted mb-2">{promoteNote(r)}</div>
                    )}
                    {isDefinitionDraft(r) && (
                      <div className="text-sm text-text-muted mb-2">
                        Promote publishes this entire definition, including all evidence, to everyone who can read this
                        namespace.
                      </div>
                    )}
                    <TextAreaField
                      label="Reason for the decision"
                      value={reason[r.candidate_id] || ""}
                      onChange={(value) => setReason((m) => ({ ...m, [r.candidate_id]: value }))}
                      placeholder="Optional — recorded in the audit trail"
                      rows={2}
                    />
                    <div className="mt-2 flex items-center justify-end gap-2">
                      <Unavailable reason={reviewReason}>
                        <Button
                          type="secondary"
                          htmlType="button"
                          iconLeft="cross"
                          onClick={() => decide(r.candidate_id, "reject")}
                        >
                          Reject
                        </Button>
                      </Unavailable>
                      {/* A draft is accepted by the hash of the text read in its review. */}
                      <Unavailable reason={reviewReason ?? (isCuratorDraft(r) ? DRAFT_NOT_READ : null)}>
                        <Button
                          type="secondary"
                          htmlType="button"
                          iconLeft="check"
                          onClick={() => decide(r.candidate_id, "promote")}
                        >
                          Promote
                        </Button>
                      </Unavailable>
                    </div>
                  </>
                )}
                {status !== "pending" && (
                  <div className="mt-1 text-sm text-text-muted">
                    {/* What was decided: a rewritten draft is listed with the rejected ones. */}
                    {r.decision === "rewritten" ? "Rewritten" : status === "promoted" ? "Promoted" : "Rejected"}
                    {r.decided_at && (
                      <>
                        {" "}
                        <ListTime time={r.decided_at} quiet />
                      </>
                    )}
                    {r.decided_by && <> by {r.decided_by}</>}
                    {r.decision === "rewritten" && r.memory_id && <RewrittenFact memoryId={r.memory_id} />}
                  </div>
                )}
              </Panel>
            );
          })}
        </div>
      )}
    </div>
  );
}

// ─── Auto-resolved panel ───────────────────────────────────────────────

/** What became of a row after the Undo: restored, no longer retired as its record says
 *  (restored, deleted or retired behind another since), or deleted too long ago. */
type UndoOutcome = "restored" | "gone" | "too_late";

/** How long a deleted memory can be restored. */
const RESTORE_WINDOW_MS = 14 * 24 * 60 * 60 * 1000;

/** What a memory the automatic clean-up expired shows, by its state now: nothing retired it,
 *  so no Undo record tells. "undo" only while it stands as the clean-up left it, since an Undo
 *  would also clear an expiry, or reverse a delete, of someone since. Null when not known. */
function cleanUpState(r: AutoResolvedRow): UndoOutcome | "undo" | null {
  if (!r.current) return null;
  const { status, expired, as_cleaned_up } = r.current;
  if (expired || status === "deleted") {
    if (as_cleaned_up === undefined) return null;
    if (!as_cleaned_up) return "gone";
    return expired || Date.now() - auditInstant(r.ts) < RESTORE_WINDOW_MS ? "undo" : "too_late";
  }
  return status === "active" || status === "conflicted" ? "restored" : "gone";
}

// One retirement record: a memory retired twice shows up once per record.
const entryKey = (r: AutoResolvedRow) => `${r.memory_id}@${r.ts}>${r.superseded_by}`;

/** The earlier of two audit times; "" is none yet. */
const earlierTime = (a: string, b: string): string => (a === "" || auditInstant(b) < auditInstant(a) ? b : a);

/** Newest restore per id across two reads. */
function mergeUndone(a: Map<string, string>, b: Map<string, string>): Map<string, string> {
  const out = new Map(a);
  for (const [id, ts] of b) {
    const prev = out.get(id);
    if (!prev || auditInstant(ts) > auditInstant(prev)) out.set(id, ts);
  }
  return out;
}

function AutoResolvedPanel({ active, wholeNamespace }: { active: boolean; wholeNamespace: boolean }) {
  const beginLookup = useMemoryLookup(active);
  const identity = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(identity.namespace);
  // Undo stays in view for a role that cannot restore, with the role it needs.
  const restoreReason = wholeNamespace
    ? callReason("memory.restore", roleRead, whoami, identity.namespace)
    : NEEDS_NAMESPACE;
  const [rows, setRows] = useState<AutoResolvedRow[] | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  // The tab showed because a row exists, so a failed read must not look like an empty list.
  const [loadError, setLoadError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  // Restores read so far (memory_id -> newest restore), and how far back that read
  // reaches: a row older than `undoneSince` is not known yet and offers no Undo.
  const [undone, setUndone] = useState<Map<string, string>>(new Map());
  const [undoneSince, setUndoneSince] = useState<string | null>(null);
  const [outcome, setOutcome] = useState<Map<string, UndoOutcome>>(new Map());
  const [busy, setBusy] = useState<Set<string>>(new Set());
  // What the live region last said: one region for the panel, so rows changing are quiet.
  const [announcement, setAnnouncement] = useState("");
  // The panel is keyed by namespace, so a reply that lands after it goes is dropped.
  const mounted = useRef(true);
  const loadingRef = useRef(false);
  // The last page removes Load more, so the first added action takes focus.
  const listBox = useRef<HTMLDivElement>(null);
  const focusAdded = useRef<number | null>(null);
  const oldest = (rows ?? []).map((r) => r.ts).reduce(earlierTime, "");

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useAbortableEffect(
    (signal, live) => {
      setLoadError(null);
      listAutoResolved({ org: identity.org, namespace: identity.namespace }, { signal: queueReadSignal(signal) })
        .then((r) => {
          if (!live()) return;
          setRows(r.rows || []);
          setCursor(r.next_cursor);
        })
        .catch((e) => {
          if (live()) setLoadError(e);
        });
    },
    [identity.org, identity.namespace, reload],
  );

  // Both a status refresh and Undo can replace the focused action. Check focus when the
  // reply arrives so moving away during the request keeps the user's new selection.
  const beforeUpdate = useRef<HTMLElement | null>(null);
  const rememberFocus = () => {
    const focused = document.activeElement;
    beforeUpdate.current = focused instanceof HTMLElement && listBox.current?.contains(focused) ? focused : null;
  };
  useLayoutEffect(() => {
    const previous = beforeUpdate.current;
    beforeUpdate.current = null;
    if (active && previous && !previous.isConnected && document.activeElement === document.body) {
      const key = previous.dataset.focusKey;
      if (key) keyedTarget(key)?.focus();
    }
  }, [rows, active, outcome, undone]);

  // A drawer write can restore a retired memory or delete its replacement. Keep the loaded pages and cursor.
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  const [checkedVersion, setCheckedVersion] = useState(memoriesVersion);
  useAbortableEffect(
    async (signal, live) => {
      if (!active || !rows?.length || loadingMore || checkedVersion === memoriesVersion) return;
      try {
        const refreshed: AutoResolvedRow[] = [];
        // Each row names at most two of the 5,000 IDs accepted in one status read.
        const batch = 2500;
        for (let i = 0; i < rows.length && live(); i += batch) {
          const part = await autoResolvedNow(
            { org: identity.org, namespace: identity.namespace },
            rows.slice(i, i + batch),
            { signal: queueReadSignal(signal) },
          );
          refreshed.push(...part);
        }
        if (!live()) return;
        rememberFocus();
        setRows(refreshed);
        setCheckedVersion(memoriesVersion);
        // Keep local Undo results unless the memory has since been retired or removed again.
        setOutcome((current) => {
          const next = new Map(current);
          for (const r of refreshed) {
            const key = entryKey(r);
            if (outcome.get(key) !== "restored" || current.get(key) !== "restored") continue;
            // Only an automatic cleanup undo cleared the expiry in the first place.
            const expiredAgain = r.current?.expired && CLEAN_UP_REASONS.includes(r.reason);
            if (expiredAgain || r.current?.status === "deleted" || r.current?.status === "superseded") next.delete(key);
          }
          return next;
        });
      } catch (error) {
        if (live()) toastError("Couldn't refresh retired memories", error, { read: true });
      }
    },
    [active, rows, loadingMore, memoriesVersion, checkedVersion],
  );

  useAbortableEffect(
    (signal, live) => {
      if (!wholeNamespace || !oldest) return;
      // Re-reads from the oldest row on show up to now (audit.list has no upper bound);
      // capped at UNSUPERSEDED_MAX_PAGES, and what is known stays on screen meanwhile.
      listUnsuperseded(
        { org: identity.org, namespace: identity.namespace },
        { since: oldest, signal: queueReadSignal(signal) },
      )
        .then((m) => {
          if (!live()) return;
          rememberFocus();
          setUndone((prev) => mergeUndone(prev, m));
          setUndoneSince(oldest);
        })
        .catch(() => {
          // Unknown: offer Undo. A row an Undo restored answers restored; one changed since
          // answers restored=false.
          if (live()) setUndoneSince(oldest);
        });
    },
    [identity.org, identity.namespace, oldest, checkedVersion, wholeNamespace],
  );

  // A row retired again after an undo is retired, so the undo must be the later event, and
  // the row must no longer be retired behind that memory: an Undo record whose restore
  // failed names a row still retired. With the row's state unknown, Undo is offered: a
  // repeat Undo of a restored row answers restored.
  const undoneBefore = (r: AutoResolvedRow) => {
    const at = undone.get(r.memory_id);
    const stillRetired =
      r.current == null || (r.current.status === "superseded" && r.current.superseded_by === r.superseded_by);
    return at != null && auditInstant(at) >= auditInstant(r.ts) && !stillRetired;
  };
  const known = (r: AutoResolvedRow) => undoneSince != null && auditInstant(r.ts) >= auditInstant(undoneSince);

  useEffect(() => {
    const at = focusAdded.current;
    if (at === null || loadingMore) return;
    focusAdded.current = null;
    if (cursor !== null || document.activeElement !== document.body) return;
    const added = listBox.current?.querySelectorAll<HTMLElement>("tbody tr") ?? [];
    for (const tr of [...added].slice(at)) {
      const button = tr.querySelector<HTMLElement>("button");
      if (button) return button.focus();
    }
    [...(listBox.current?.querySelectorAll<HTMLElement>("tbody button") ?? [])].at(-1)?.focus();
  });

  const loadMore = async () => {
    if (!cursor || loadingRef.current) return;
    loadingRef.current = true;
    focusAdded.current = rows?.length ?? 0;
    setLoadingMore(true);
    try {
      const page = await listAutoResolved({ org: identity.org, namespace: identity.namespace }, { cursor });
      if (!mounted.current) return;
      setRows((rs) => [...(rs ?? []), ...page.rows]);
      setCursor(page.next_cursor);
    } catch (e) {
      if (mounted.current) toastError("Couldn't load more", e, { read: true });
    } finally {
      loadingRef.current = false;
      if (mounted.current) setLoadingMore(false);
    }
  };

  const setBusyFor = (id: string, on: boolean) =>
    setBusy((s) => {
      const next = new Set(s);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });

  // The server holds a replaced row to its record. A cleaned-up one has none to be held to, so
  // its state is read again first.
  const runUndo = async (r: AutoResolvedRow): Promise<UndoOutcome> => {
    const { org, namespace } = identity;
    let pastExpiry = false;
    if (CLEAN_UP_REASONS.includes(r.reason)) {
      const [now] = await autoResolvedNow({ org, namespace }, [r]);
      const state = cleanUpState(now);
      if (state === null) throw new Error("Couldn't read whether it changed since.");
      if (state !== "undo") return state;
      pastExpiry = !!now.current?.expired;
    }
    const { restored } = await bringBack(
      { org, namespace, agent: r.agent },
      r.memory_key,
      { user_id: r.user_id, session_id: r.session_id, if_superseded_by: r.superseded_by || undefined },
      pastExpiry,
    );
    return restored ? "restored" : "gone";
  };

  const undo = async (r: AutoResolvedRow) => {
    const k = entryKey(r);
    if (busy.has(k)) return;
    setBusyFor(k, true);
    try {
      const became = await runUndo(r);
      if (!mounted.current) return;
      const restored = became === "restored";
      rememberFocus();
      setOutcome((m) => new Map(m).set(k, became));
      const said = restored
        ? `Restored ${r.memory_key}`
        : became === "too_late"
          ? `${r.memory_key} can no longer be restored`
          : `${r.memory_key} changed since; nothing undone`;
      // A screen reader repeats nothing when the text does not change: a trailing non-breaking
      // space makes a second Undo of the same key read again.
      setAnnouncement((prev) => (prev === said ? `${said}\u00a0` : said));
      if (restored) toast("Restored", "ok");
    } catch (e) {
      if (mounted.current) toastError("Failed", e);
    } finally {
      setBusyFor(k, false);
    }
  };

  // A memory can be the replacement in one record and retired in another.
  const unavailable = useMemo(() => {
    const states = new Map<string, AutoResolvedRow["current"]>();
    for (const r of rows ?? []) {
      if (r.current) states.set(r.memory_id, r.current);
      if (r.replacement) states.set(r.superseded_by, r.replacement);
    }
    // Undoing a replacement leaves any independent expiry in force.
    for (const r of rows ?? []) {
      if (CLEAN_UP_REASONS.includes(r.reason) && outcome.get(entryKey(r)) === "restored") states.delete(r.memory_id);
    }
    return (id: string) => {
      const state = states.get(id);
      return state?.status === "deleted" ? "Deleted" : state?.expired ? "Expired" : null;
    };
  }, [rows, outcome]);
  const undoState = (r: AutoResolvedRow) => {
    const state = outcome.get(entryKey(r)) ?? (CLEAN_UP_REASONS.includes(r.reason) ? cleanUpState(r) : null);
    if (state === "gone" || state === "too_late") return state;
    if (state === "restored" || undoneBefore(r)) return "restored";
    if (state === "undo") return "undo";
    // Without the row it retired behind, an Undo could only be an unguarded restore.
    if (!r.superseded_by) return null;
    // A guarded restore cannot undo a later deletion or a different retirement.
    if (
      r.current?.status === "deleted" ||
      (r.current?.status === "superseded" && r.current.superseded_by !== r.superseded_by)
    )
      return "gone";
    return !wholeNamespace || known(r) ? "undo" : "checking";
  };
  const opensMemory = (r: AutoResolvedRow) =>
    !unavailable(r.memory_id) ||
    (r.superseded_by && r.superseded_by_key && !CLEAN_UP_REASONS.includes(r.reason) && !unavailable(r.superseded_by));
  const inspected = useStore((s) => s.inspectedMemoryKey);
  const nav = useRowNav({
    enabled: active && !inspected && !!rows?.some((r) => opensMemory(r) || undoState(r) === "undo"),
  });
  // Both links return to the first action left on the same retirement if their opener disappears.
  const rowFocusKey = (r: AutoResolvedRow) => `retirement:${identity.namespace}:${entryKey(r)}`;
  const memoryLink = (
    r: AutoResolvedRow,
    kind: "retired" | "replacement",
    id: string,
    key: string,
    primary: boolean,
  ) => {
    const focusKey = rowFocusKey(r);
    const reason = unavailable(id);
    if (reason) {
      const lastTarget = kind === "retired" && !opensMemory(r) && undoState(r) !== "undo";
      return (
        <div
          className="text-sm text-text-muted"
          data-focus-key={lastTarget ? focusKey : undefined}
          tabIndex={lastTarget ? -1 : undefined}
        >
          <span className="block break-all font-mono text-xs">{key}</span>
          <span>{reason}</span>
        </div>
      );
    }
    return (
      <MemoryKey
        focusKey={focusKey}
        primary={primary}
        kind={kind}
        beginLookup={beginLookup}
        memoryId={id}
        memKey={key}
      />
    );
  };

  const status = (r: AutoResolvedRow) => {
    const o = undoState(r);
    if (o === "gone") {
      return <span className="text-sm text-text-muted">Changed since</span>;
    }
    if (o === "too_late") {
      return <span className="text-sm text-text-muted">Can no longer be restored</span>;
    }
    if (o === "restored") {
      return (
        <span className="inline-flex items-center gap-1 text-sm text-success">
          <Icon name="check" size="sm" aria-hidden="true" /> Restored
        </span>
      );
    }
    if (o === null) return null;
    if (o === "checking") return <span className="text-sm text-text-muted">Checking…</span>;
    return (
      <Unavailable reason={restoreReason}>
        <BusyButton
          type="secondary"
          htmlType="button"
          iconLeft="history"
          data-focus-key={rowFocusKey(r)}
          data-row-open={opensMemory(r) ? undefined : ""}
          onClick={() => undo(r)}
          busy={busy.has(entryKey(r))}
          aria-label={`Undo retirement of ${r.memory_key}`}
        >
          Undo
        </BusyButton>
      </Unavailable>
    );
  };

  if (loadError != null) {
    return (
      <ListState kind="error" things="retired memories" error={loadError} onRetry={() => setReload((n) => n + 1)} />
    );
  }
  if (rows !== null && rows.length === 0 && !cursor) {
    return (
      <ListState
        kind="empty"
        icon="secure"
        title="Nothing retired automatically"
        description="No automatic retirements were recorded in the last 30 days. Pending disagreements appear in Conflicts."
      />
    );
  }
  return (
    <div ref={nav}>
      <p className="text-sm text-text-muted mb-3 max-w-2xl">
        The last 30 days of automatic retirements. Retired memories stay in history and leave normal searches. Undo
        brings a memory back. An expired memory can be restored for 14 days.
      </p>
      <p className="sr-only" aria-live="polite">
        {announcement}
      </p>
      {/* The first read is the table's header over a skeleton. */}
      <div ref={listBox}>
        <Table
          aria-label="Auto-resolved memories"
          aria-busy={rows === null || loadingMore || undefined}
          noDataMessage={rows === null ? <TableSkeleton label="Loading retired memories" /> : undefined}
          size="sm"
          headers={[
            { label: "Key" },
            { label: "Why" },
            { label: "Replaced by" },
            { label: "Retired", width: "120px" },
            { label: <span className="sr-only">Undo</span>, width: "140px" },
          ]}
          rows={(rows ?? []).map((r) => ({
            id: entryKey(r),
            items: [
              { label: memoryLink(r, "retired", r.memory_id, r.memory_key, true) },
              {
                label: (
                  <span className="text-sm">
                    {r.detail ?? autoResolveReasonText(r.reason) ?? "Retired automatically"}
                    {r.unconfirmed ? <span className="text-text-muted"> · may not have taken effect</span> : null}
                  </span>
                ),
              },
              {
                label: CLEAN_UP_REASONS.includes(r.reason) ? (
                  <span className="text-sm text-text-muted">Nothing replaced it</span>
                ) : r.superseded_by && r.superseded_by_key ? (
                  memoryLink(r, "replacement", r.superseded_by, r.superseded_by_key, !!unavailable(r.memory_id))
                ) : (
                  <span className="block min-w-0 truncate font-mono text-xs">
                    {r.superseded_by_key || r.superseded_by || "—"}
                  </span>
                ),
              },
              { label: <ListTime time={r.ts} quiet className="text-text-muted" /> },
              { label: status(r) },
            ],
          }))}
        />
      </div>
      {cursor ? (
        <BusyButton
          type="secondary"
          htmlType="button"
          fillWidth
          className="mt-3"
          busy={loadingMore}
          onClick={() => void loadMore()}
        >
          Load more
        </BusyButton>
      ) : (
        rows !== null && <p className="mt-3 text-sm text-text-muted">Nothing older within 30 days.</p>
      )}
    </div>
  );
}

// ─── Exceptions (allowlist) panel ──────────────────────────────────────

function sameException(a: AllowlistRow, b: AllowlistRow) {
  return (
    a.memory_key_a === b.memory_key_a &&
    a.memory_key_b === b.memory_key_b &&
    a.allowed_at === b.allowed_at &&
    a.allowed_by === b.allowed_by &&
    a.reason === b.reason &&
    a.bound === b.bound
  );
}

function AllowlistPanel({ onDefinitions }: { onDefinitions: () => void }) {
  const identity = useIdentity();
  // An Allow decision can finish while its author is already looking here.
  const listKey = `${identity.org}/${identity.namespace}`;
  const decisions = useConflictDecisions((s) => s[listKey]);
  const removeReason = useOpReason("conflicts.allowlist_remove", identity.namespace);
  const reading = useRef<Promise<void>>();
  const removal = useRef<{ row: AllowlistRow; stop: AbortController; sent: boolean }>();
  const [removing, setRemoving] = useState(false);
  const [rows, setRows] = useState<AllowlistRow[] | null>(null);
  const [reload, setReload] = useState(0);
  // A reload after a removal keeps the list on screen, marked busy; another namespace
  // starts from the skeleton.
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<unknown>(null);
  // Another namespace starts from the skeleton, during render, so the old pairs (and
  // their Remove buttons) never paint under it.
  const [listFor, setListFor] = useState(listKey);
  if (listFor !== listKey) {
    setListFor(listKey);
    setRows(null);
    setError(null);
    setRemoving(false);
  }

  // A refresh can add an unrelated pair while the confirmation is open.
  // Only leaving this list or losing the exact exception cancels the prompt.
  useLayoutEffect(
    () => () => {
      removal.current?.stop.abort();
      removal.current = undefined;
    },
    [listKey],
  );

  useAbortableEffect(
    (signal, live) => {
      setRefreshing(true);
      setError(null);
      reading.current = listAllowlist(
        { org: identity.org, namespace: identity.namespace },
        { signal: queueReadSignal(signal) },
      )
        .then((r) => {
          if (!live()) return;
          const pending = removal.current;
          if (pending && !pending.sent && !r.rows?.some((row) => sameException(row, pending.row))) pending.stop.abort();
          setRows(r.rows || []);
        })
        .catch((e) => {
          if (!live()) return;
          const pending = removal.current;
          if (pending && !pending.sent) pending.stop.abort();
          setError(e);
        })
        .finally(() => {
          if (!live()) return;
          reading.current = undefined;
          setRefreshing(false);
        });
    },
    [identity.org, identity.namespace, reload, decisions],
  );

  const blocked = removeReason ?? (removing ? "Removing an exception." : refreshing ? "Refreshing exceptions." : null);
  const remove = async (row: AllowlistRow) => {
    if (blocked || removal.current) return;
    const pending = { row, stop: new AbortController(), sent: false };
    removal.current = pending;
    const { signal } = pending.stop;
    const { memory_key_a: a, memory_key_b: b } = row;
    try {
      const yes = await confirmAction({
        signal,
        title: "Remove this exception?",
        message: `This removes the exception for ${a} and ${b}. Memories are checked again on their next write. Conflicting definitions need review again immediately.`,
        confirmLabel: "Remove",
        danger: true,
      });
      if (!yes || signal.aborted) return;
      setRemoving(true);
      // A confirmation during a refresh must still refer to the same row.
      while (reading.current && !signal.aborted) await reading.current;
      if (signal.aborted) return;
      pending.sent = true;
      const result = await removeAllowlist({ org: identity.org, namespace: identity.namespace }, a, b);
      if (!signal.aborted) toast(result.removed ? "Exception removed." : "The exception was already gone.", "ok");
      conflictDecided(listKey);
    } catch (e) {
      if (!signal.aborted) toastError("Couldn't remove the exception", e);
    } finally {
      if (removal.current === pending) {
        removal.current = undefined;
        setRemoving(false);
      }
    }
  };

  if (error) {
    return <ListState kind="error" things="allowed exceptions" error={error} onRetry={() => setReload((n) => n + 1)} />;
  }
  if (rows !== null && rows.length === 0) {
    return (
      <ListState
        kind="empty"
        icon="line-in-circle"
        title="No allowed exceptions"
        description="An admin can choose Allow both for conflicting memories or definitions. Only pairs with two different, nonempty keys appear here. If the memories share a key, the decision settles the conflict without saving an exception."
        action={{ label: "Open Definitions", onClick: onDefinitions }}
      />
    );
  }
  // The first read is the table's header over a skeleton; a reload keeps the rows, marked busy.
  return (
    <div data-testid="allowlist" aria-busy={refreshing || undefined}>
      <Table
        aria-label="Allowed exceptions"
        aria-busy={rows === null || undefined}
        noDataMessage={rows === null ? <TableSkeleton label="Loading allowed exceptions" /> : undefined}
        size="sm"
        headers={[
          { label: "Pair" },
          { label: "Applies to", width: "220px" },
          { label: "Allowed by", width: "180px" },
          { label: "When", width: "110px" },
          { label: "Reason" },
          { label: <span className="sr-only">Remove</span>, width: "56px" },
        ]}
        rows={(rows ?? []).map((r) => ({
          id: `${r.memory_key_a}-${r.memory_key_b}`,
          items: [
            {
              label: (
                <span className="flex min-w-0 items-center gap-2 font-mono text-xs">
                  <span className="truncate">{r.memory_key_a}</span>
                  <Icon name="resize-arrows-horizontal" size="xs" aria-hidden="true" className="shrink-0" />
                  <span className="sr-only"> and </span>
                  <span className="truncate">{r.memory_key_b}</span>
                </span>
              ),
            },
            {
              label: <span className="text-xs">{r.bound ? "Only the text it was allowed for" : "Any text"}</span>,
            },
            { label: <span className="text-xs">{r.allowed_by}</span> },
            { label: <ListTime time={r.allowed_at} quiet className="text-xs text-text-muted" /> },
            {
              label: r.reason ? (
                <span className="text-xs">{r.reason}</span>
              ) : (
                <span className="text-text-muted">—</span>
              ),
            },
            {
              label: (
                <GatedIconButton
                  icon="cross"
                  type="danger"
                  size="sm"
                  label={`Remove exception ${r.memory_key_a} and ${r.memory_key_b}`}
                  reason={blocked}
                  onClick={() => remove(r)}
                />
              ),
            },
          ],
        }))}
      />
      {rows !== null && (
        <p className="mt-2 text-xs text-text-muted">
          An exception for any text stays until it is removed. Removing an exception makes the next write of either
          memory be checked again.
        </p>
      )}
    </div>
  );
}

/** Reads what rests on `keys` while shown, for a confirm that says it (`restingNow`). */
function CountResting({ keys }: { keys: string[] }) {
  useRestingOn(useIdentity(), keys);
  return null;
}

/** The peer a conflict names by id: its own key and value, from the queue when the peer
 *  is conflicted there too, else read by id, which `onRead` is told. Until then (or when
 *  the id reads nothing) the card names the peer by its id only. */
function PeerSide({
  rows,
  beginLookup,
  peerId,
  onRead,
  label = "B · conflicting peer",
}: {
  rows: ConflictRow[];
  beginLookup: () => AbortSignal;
  peerId?: string;
  onRead: (peer: { id: string; key: string }) => void;
  label?: string;
}) {
  const identity = useIdentity();
  const listed = peerId ? rows.find((r) => r.memory_id === peerId) : undefined;
  const fetched = useMemoryById(identity.org, listed ? undefined : peerId).row;
  const read = fetched?.namespace === identity.namespace ? fetched : null;
  useEffect(() => {
    if (peerId && read) onRead({ id: peerId, key: read.memory_key });
  }, [peerId, read, onRead]);
  const peer = listed ?? read;
  if (!peer) {
    return <Side beginLookup={beginLookup} label={label} memKey="—" value={null} peerId={peerId} />;
  }
  return (
    <Side
      beginLookup={beginLookup}
      label={label}
      memoryId={peer.memory_id}
      memKey={peer.memory_key}
      value={peer.value}
      pinned={peer.pinned}
      writtenAt={peer.created_at}
      order={listed?.claim_order}
      // A high peer's value is read by key in Memories, as side A's is.
      sensitive={peer.sensitivity === "high"}
    />
  );
}

/** A key can belong to several writers. Resolve the exact identity on demand. */
function MemoryKey({
  focusKey,
  memoryId,
  memKey,
  beginLookup,
  kind,
  primary,
}: {
  focusKey?: string;
  primary?: boolean;
  kind?: "retired" | "replacement";
  memoryId: string;
  memKey?: string;
  beginLookup: () => AbortSignal;
}) {
  const { org, namespace } = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const mounted = useMounted();
  const [opening, setOpening] = useState(false);
  const label = memKey ?? `Related memory ${memoryId.slice(0, 12)}…`;
  const open = async () => {
    const signal = beginLookup();
    setOpening(true);
    try {
      const row = await getMemoryById(org, memoryId, {
        omit_high_value: true,
        signal: queueReadSignal(signal),
      });
      if (!mounted.current || signal.aborted) return;
      if (
        !row.found ||
        row.namespace !== namespace ||
        row.memory_id !== memoryId ||
        !row.memory_key ||
        (memKey !== undefined && row.memory_key !== memKey) ||
        typeof row.agent !== "string"
      ) {
        toast(
          memKey
            ? `Couldn't match this ID to one memory. In Memories, look up ${memKey} in this namespace and check the ID.`
            : `Couldn't match this ID to one memory. In Memories, check for ${memoryId} in this namespace.`,
          "error",
        );
        return;
      }
      inspect(row.memory_key, {
        memoryId,
        agent: row.agent,
        userId: row.user_id,
        sessionId: row.session_id,
        namespace,
        exact: true,
      });
    } catch (e) {
      if (mounted.current && !signal.aborted) toastError("Couldn't open the memory", e, { read: true });
    } finally {
      if (mounted.current) setOpening(false);
    }
  };
  return (
    <Link
      component="button"
      type="button"
      size="sm"
      weight="mono"
      data-focus-key={focusKey}
      data-row-open={primary ? "" : undefined}
      aria-label={kind ? `Open ${kind} memory ${label}` : memKey ? `Open memory ${label}` : `Open ${label}`}
      aria-disabled={opening || undefined}
      className="max-w-full break-all text-left underline"
      onClick={() => {
        if (!opening) void open();
      }}
    >
      {label}
    </Link>
  );
}

function Side({
  beginLookup,
  memoryId,
  label,
  memKey,
  value,
  pinned,
  writtenAt,
  order,
  peerId,
  sensitive,
}: {
  beginLookup: () => AbortSignal;
  memoryId?: string;
  label: string;
  memKey: string;
  value: unknown;
  pinned?: boolean;
  /** When the memory was first written (`created_at`). */
  writtenAt?: string | null;
  order?: ConflictRow["claim_order"];
  peerId?: string;
  sensitive?: boolean;
}) {
  // How many memories rest on this side, in view before a decision retires it.
  const identity = useIdentity();
  const resting = useRestingOn(identity, memoryId ? [memKey] : []);
  return (
    <Panel tone="surface-2" padding="sm">
      <div className="text-xs text-text-muted mb-1.5">{label}</div>
      <div className="font-mono text-xs text-text mb-2">
        {memoryId ? (
          <MemoryKey
            key={`${identity.org}/${identity.namespace}/${memoryId}`}
            beginLookup={beginLookup}
            memoryId={memoryId}
            memKey={memKey}
          />
        ) : (
          memKey
        )}
      </div>
      <div className="text-sm text-text mb-2 leading-snug min-h-10">
        {sensitive ? (
          <span className="text-text-muted">{SENSITIVE_READ_BY_KEY}</span>
        ) : value == null ? (
          peerId && (
            <span className="text-text-muted">
              Peer: <span className="font-mono">{peerId.slice(0, 12)}…</span>
            </span>
          )
        ) : (
          truncate(formatValue(value), 200)
        )}
      </div>
      <div className="flex items-center gap-2 text-xs text-text-muted tabular">
        {pinned && <span>Pinned</span>}
        <ClaimTime order={order} created={writtenAt} />
      </div>
      {resting && <div className="mt-1.5 text-xs text-text-muted">{restOnThis(resting.n)}</div>}
    </Panel>
  );
}
