import {
  lazy,
  startTransition,
  Suspense,
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import { MemoryReadScope } from "../components/MemoryReadScope";
import { Select } from "@clickhouse/click-ui/Select";
import { getMemory, pinMemory, isAuthDisabled, storedToken, type Identity, type MemoryListEntry } from "../api";
import { pathnameView, setViewParam, urlParam, useStore, useIdentity } from "../lib/state";
import { useTrunkRepository } from "../lib/trunkRepository";
import { loadDockRuntime, useDock } from "../lib/assistantDock";
import { STARTERS_WAIT } from "./assistant/startersWait";
import { MemoryCard } from "../components/MemoryCard";
import { DisputeChip } from "../components/DisputeChip";
import { SearchScores, SearchWhy } from "../components/SearchWhy";
import { UpstreamBadge } from "../components/UpstreamBadge";
import { IconButton } from "../components/IconButton";
import { Alert, ListRow, Loading, LoadingSkeleton, PageHeader, SectionHeading } from "../components/ui";
import { MemoryScopeMissing } from "../components/MemoryScopeMissing";
import { BusyButton } from "../components/ui/BusyButton";
import { ListPager, usePageSize } from "../components/ui/ListPager";
import { DegradedNotes } from "../components/ui/DegradedNotes";
import { ListState } from "../components/ui/ListState";
import { ListToolbar, ListToolbarSearch } from "../components/ui/ListToolbar";
import { RowSkeleton } from "../components/Skeleton";
import { toast, toastErrorLine } from "../components/Toast";
import { CHANGE, NARROWED_CHANGE } from "../lib/bulkChangeWords";
import { toastCommitted } from "../lib/errorWords";
import { dayLabel, displayAgent, DASHBOARD_AGENT, SENTINEL_AGENTS } from "../lib/format";
import { AddMemoryDialog } from "../flows/AddMemoryDialog";
import type { ReviewRow } from "../flows/ApplyReview";
import type { ApplyAction } from "../flows/ApplyRowsTable";
import { GettingStarted, useOnboarding } from "../components/GettingStarted";
import { shouldShowGettingStarted } from "../lib/onboarding";
import { PageContainer } from "../layout/PageContainer";
import { MemoryTabs } from "../components/MemoryTabs";
import { ScopeBadge } from "../components/ScopeBadge";
import { NamespaceGuideButton } from "../components/NamespaceGuideButton";
import { Unavailable } from "../components/ui";
import { cascadeKind } from "../lib/deletedDocuments";
import { NONE_DELETED } from "../lib/deletedMemories";
import { DeletedMemoryFooter, useDocumentsOfDecisions, useRetiredDecisionIds } from "./recent/DeletedMemoryFooter";
import { roleOnNamespace, useNamespaceRoleRead } from "../lib/namespaceRole";
import { isMemoryNamespace } from "../lib/namespace";
import { type GatedNamespaceOp, callReason, codeMember, needsLine } from "../lib/callReason";
import { canCall } from "../lib/canCall";
import {
  hasWriterTuple,
  parseSearchQuery,
  type SearchQuery,
  namesWriter,
  removeQueryToken,
  rowIdOf,
  toggleQueryToken,
} from "../lib/memoriesSearch";
import { isBeside, NOT_INCLUDED, notesBetween, withNotes } from "../lib/privateNotes";
import { inFile } from "../lib/instructionRefs";
import { factScopeOf } from "../lib/factScope";
import { narrowedToken } from "../lib/readScope";
import { oneOf } from "../lib/oneOf";
import { isPublicationPending } from "../lib/errors";
import { useLastPageFocus } from "../lib/useLastPageFocus";
import { PHONE_QUERY, useMedia } from "../lib/useMedia";
import { useRowNav } from "../lib/useRowNav";
import { useRowSelection } from "../lib/useRowSelection";
import {
  APPLIES,
  sameFilter,
  useMemoryListRead,
  useMemorySearch,
  useSameFilter,
  type TagAgentFilter,
} from "./memoryListReads";
import { PastTimeControl, timeChosen, usePastTime, type PastTime } from "../components/PastTimeControl";
import { CHANGED_SINCE, MemoriesChanged } from "../components/ChangeList";
import { useUrlParam } from "../lib/useUrlParam";
import { MemoriesAtTime } from "./MemoriesAtTime";
import { OutOfDateChip, OutOfDateList, useOutOfDate } from "./OutOfDateMemories";
import { useEntityTypes } from "./explorer/useEntityTypes";
import {
  EntityTypeReadState,
  EntityTypeSelect,
  TYPE_IGNORED,
  TYPE_PAST_TIME,
  typeCheckLines,
  typeRefusedLine,
} from "./recent/EntityTypeSelect";

/** No time chosen: the live list. */
const NO_TIME: PastTime = { knownAsOf: null, asOf: null };

const NARROWED_DELETE =
  "This token is narrowed to one user or session, and Delete here needs one that reads the whole namespace. Open the memory to delete it.";
const NARROWED_EXPIRE =
  "This token is narrowed to one user or session, and Expire here needs one that reads the whole namespace. Open the memory to change its expiry.";

/** A row of Recently deleted: deleted, or past its expiry with the deletion still to come. */
const isGone = (e: MemoryListEntry) => !!e.tombstoned_at || !!e.expired;

const MembersDialog = lazy(() => import("../flows/MembersDialog").then((m) => ({ default: m.MembersDialog })));
// Its chunk loads on the first open, so the page's first load does not carry it.
const BulkExpireDialog = lazy(() => import("../flows/BulkExpireDialog").then((m) => ({ default: m.BulkExpireDialog })));
const ApplyReview = lazy(() => import("../flows/ApplyReview").then((m) => ({ default: m.ApplyReview })));

// The cards the first screen shows. A page of a hundred mounts them all in one task
// (395–681 ms of long tasks at 4x CPU, LCP 0.9–1.4 s); the first screen is about two
// dozen. Those mount with the page, the rest in a transition after first paint — same
// DOM, same scroll, same find-in-page once it settles.
const FIRST_SCREEN_CARDS = 12; // A screen shows eight or nine

/** What the Status select shows. Pinned, Conflicted, Undecided, the two instruction-file
 *  statuses and the four "Applies to" statuses are server filters; Verified reads the
 *  newest 1,000 and keeps the matching rows.
 *  "Verified by another person" is the search's filter: the list is read as Live, and the
 *  rows shown are a search's hits. */
type Status =
  | "live"
  | "pinned"
  | "conflicted"
  | "undecided"
  | "verified"
  | "reviewed"
  | "in_file"
  | "declined_in_review"
  | "session_only"
  | "branch_only"
  | "person_only"
  | "scope_ended"
  | "deleted";
const STATUSES: ReadonlyArray<{ value: Status; label: string }> = [
  { value: "live", label: "Live" },
  { value: "pinned", label: "Pinned" },
  { value: "conflicted", label: "Conflicted" },
  { value: "undecided", label: "Undecided" },
  { value: "verified", label: "Verified" },
  { value: "reviewed", label: "Verified by another person" },
  { value: "in_file", label: "In an instruction file" },
  { value: "declined_in_review", label: "Declined in review" },
  { value: "session_only", label: "Applies to: session-only" },
  { value: "branch_only", label: "Applies to: branch-only" },
  { value: "person_only", label: "Applies to: one person" },
  { value: "scope_ended", label: "Applies to: ended" },
  { value: "deleted", label: "Recently deleted" },
];
/** How the note on a list cut short names a status's rows, where its label does not read
 *  as an adjective ("the pinned memories"). */
const STATUS_ROWS: Partial<Record<Status, string>> = {
  in_file: "memories in an instruction file",
  declined_in_review: "memories declined in review",
  session_only: "memories kept for one session",
  branch_only: "memories kept for one branch",
  person_only: "memories kept for one person",
  scope_ended: "memories whose session or branch ended",
};
const EVERY_AGENT = "*";
/** Why a search's passage hit (`chunk:` key) opens no drawer: it is a piece of a conversation,
 *  with no writer and no revision, so the drawer has no row to read or act on. */
const PASSAGE_PREVIEW = "Preview only: this passage has no memory of its own to open.";

/** The tags and agent a parsed search filters the list by. */
function filterOf({ tags, agent }: SearchQuery): TagAgentFilter {
  return { tags, agent: agent ?? "" };
}

/** Memories: the list. What the namespace's usage says, read as a whole (the audit, the
 *  mentor, the inventory), is the assistant's starters: the page's Insights button. */
export function Recent() {
  const identity = useIdentity();
  const mine = useStore((s) => s.myNamespaces);
  // App mounts the page on a code namespace too: a repository's trunk shows its review (list,
  // open and decide), known once code.repos answers, so until then the page says it is
  // loading. Any other code namespace keeps the page that says it is a repository index.
  const trunk = useTrunkRepository(identity.org, identity.namespace, mine, true);
  // A time in the address (`?known_as_of=`, `?as_of=`) shows the list as recorded then,
  // whichever control wrote it: Show under a memory's History switches the list behind it.
  // The live list is not mounted beside it, so its 8-second refresh does not run.
  const [time, setTime] = usePastTime();
  // `?changed_since=` shows what changed after that record time in place of a list.
  const changedSince = useUrlParam(CHANGED_SINCE);
  if (trunk.loading) return <Loading label="Loading memories" />;
  if (!trunk.repository && !isMemoryNamespace(identity.namespace, mine)) return <MemoryScopeMissing view="memories" />;
  return (
    <MemoryReadScope active="memories">
      {(listIdentity, fields) => {
        if (changedSince) {
          return (
            <MemoriesChanged identity={listIdentity} since={changedSince}>
              {fields}
            </MemoriesChanged>
          );
        }
        return timeChosen(time) ? (
          <MemoriesAtTime identity={listIdentity} time={time} onTime={setTime}>
            {fields}
          </MemoriesAtTime>
        ) : (
          <MemoryList listIdentity={listIdentity} repository={trunk.repository} onTime={setTime}>
            {fields}
          </MemoryList>
        );
      }}
    </MemoryReadScope>
  );
}

/** Opens the assistant on its starters, nothing asked; while an answer streams the panel
 *  opens on it, and the button says when the starters show. */
function InsightsButton() {
  const working = useDock((s) => s.working);
  return (
    <>
      <Button
        type="secondary"
        htmlType="button"
        iconLeft="light-bulb"
        aria-describedby={working ? "memories-insights-wait" : undefined}
        onClick={() => void loadDockRuntime().then((m) => m.openStarters(false))}
      >
        Insights
      </Button>
      {working && (
        <span id="memories-insights-wait" className="sr-only">
          {STARTERS_WAIT}
        </span>
      )}
    </>
  );
}

const SEARCH_HELP = "Search by keyword, filter with tag:work or agent:name, or paste a loom: marker.";

// The count and filters share this row. The field can shrink as a filter moves
// into the toolbar, even when the page grows.
function MemorySearch({
  inputRef,
  value,
  onChange,
}: {
  inputRef: RefObject<HTMLInputElement>;
  value: string;
  onChange: (value: string) => void;
}) {
  const help = useId();
  const [hint, setHint] = useState("Search");
  useEffect(() => {
    const field = inputRef.current;
    if (!field || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) => {
      const width = entry.contentRect.width;
      if (width >= 360) setHint("Keyword, tag:work, agent:name, or a loom: marker");
      else if (width >= 256) setHint("Keyword, tag:work or agent:name");
      else if (width >= 140) setHint("Search or tag:work");
      else setHint("Search");
    });
    observer.observe(field);
    return () => observer.disconnect();
  }, [inputRef]);
  return (
    <ListToolbarSearch>
      <SearchField
        ref={inputRef}
        value={value}
        onChange={onChange}
        placeholder={hint}
        aria-label="Search memories"
        aria-describedby={help}
        title={SEARCH_HELP}
      />
      <span className="sr-only" id={help}>
        {SEARCH_HELP}
      </span>
    </ListToolbarSearch>
  );
}

function MemoryList({
  listIdentity,
  repository,
  onTime,
  children,
}: {
  listIdentity: Identity;
  /** The repository whose trunk the page shows, as `owner/name`; "" on a memory namespace.
   *  Every write of the page but the review's is not drawn on a trunk. */
  repository: string;
  onTime: (next: PastTime) => void;
  children?: ReactNode;
}) {
  const identity = useIdentity();
  // The two time fields wait behind the toolbar's button, so the first memory keeps its place.
  const [timeOpen, setTimeOpen] = useState(false);
  // Add memory stays in view for a role that cannot write, unavailable with why. A role known
  // to fall short (`needsLine`) reads the viewer's empty state. The checklist, which adds a
  // memory itself, shows only where Add memory is available, so it never shows and then goes.
  const roleRead = useNamespaceRoleRead(identity.namespace);
  const role = roleRead.role;
  const whoami = useStore((s) => s.whoami);
  const why = (op: GatedNamespaceOp) => callReason(op, roleRead, whoami, identity.namespace);
  // A repository's member may add there whatever its role (`codeMember`): the server decides.
  const addReason = codeMember(roleRead, identity.namespace) ? null : why("memory.set");
  const readOnly = addReason !== null && needsLine("memory.set", roleRead, whoami, identity.namespace) !== null;
  // Restore stays in view for a role that cannot call it, unavailable with why; Pin, Change,
  // Expire and Delete live in the selection, which waits for a role that can.
  const pinReason = why("memory.pin");
  // The review of the ticked rows previews and writes with `memory.apply`, which the server
  // refuses to a token narrowed to one user or session: Change, Expire and Delete stay in
  // the selection, unavailable with why. The drawer's Delete, its expiry, its tags and its
  // lock are open to such a token.
  const narrowedCaller = !!whoami?.read_scope || narrowedToken(storedToken());
  const restoreReason = why("memory.restore");
  // Expire by filter stays in view for a role that cannot call it, unavailable with why.
  const expireReason = why("memory.apply");
  const [expireOpen, setExpireOpen] = useState(false);
  // A reason that appears while it is open closes it, so nothing is sent below the gate.
  useEffect(() => {
    if (expireReason) setExpireOpen(false);
  }, [expireReason]);
  // The review of a change, an expiry or a delete of the ticked rows, as they were when it
  // opened.
  const [review, setReview] = useState<{ action: ApplyAction; rows: ReviewRow[] } | null>(null);
  const selectable = !repository && !pinReason && !expireReason;
  const inspectedKey = useStore((s) => s.inspectedMemoryKey);
  const inspect = useStore((s) => s.inspect);
  const inspectedAgent = useStore((s) => s.inspectedAgent);
  const inspectedOwner = useStore((s) => s.inspectedOwner);
  const inspectedScope = useStore((s) => s.inspectedScope);
  // Bumped on memory writes from any surface so we re-fetch immediately
  // instead of waiting for the polling cycle.
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  // Re-fetch the current page after a local mutation (bump drives the fetch
  // effect below), instead of reloading a fixed slice that ignores pagination.
  const bumpMemoriesVersion = useStore((s) => s.bumpMemoriesVersion);
  // The "Out of date" chip needs a namespace-wide report, even for one user's list.
  const outOfDate = useOutOfDate(identity, !narrowedCaller && why("memory.health") === null, memoriesVersion);
  const [outOfDateOn, setOutOfDateOn] = useState(false);
  const outOfDateHealth = outOfDateOn && outOfDate && !outOfDate.view.disabled ? outOfDate.health : null;
  const outOfDateShown = outOfDateHealth !== null;
  // A chip that can no longer be pressed (its read failed, or nothing is checked) is off.
  const outOfDateDisabled = outOfDate?.view.disabled ?? true;
  useEffect(() => {
    if (outOfDateDisabled) setOutOfDateOn(false);
  }, [outOfDateDisabled]);
  const phone = useMedia(PHONE_QUERY);
  // On a narrow page, a phone's or one beside the Ask AI dock, the status and agent filters
  // wait behind the toolbar's Filters button, so the first memory is inside the chrome
  // budget and nothing in the bar overlaps.
  const [phoneFilters, setPhoneFilters] = useState(false);
  // First paint mounts the first screen; the rest follow in a transition (see
  // FIRST_SCREEN_CARDS).
  const [firstScreenOnly, setFirstScreenOnly] = useState(true);
  const [busy, setBusy] = useState(false);
  // A link opens on Undecided with `stage=proposed`, and the address names Undecided while it
  // is picked, so a reload keeps what the page shows.
  const [status, setStatus] = useState<Status>(() => (urlParam("stage") === "proposed" ? "undecided" : "live"));
  useEffect(() => setViewParam("stage", status === "undecided" ? "proposed" : null), [status]);
  // Lists the tombstoned rows, each with a Restore: it brings the row back within 14 days,
  // unless the row's text is refused.
  const showDeleted = status === "deleted";
  // Only the server's search applies this rule, before it cuts the page: a listed row
  // names no writer's actor, so the page judges none itself.
  const reviewedOnly = status === "reviewed";
  // The Entity type select ("" is any type), which only the search applies too. The address
  // names it (`entity_type`), so a reload keeps what the page shows.
  const [entityType, setEntityType] = useState(() => urlParam("entity_type") ?? "");
  useEffect(() => setViewParam("entity_type", entityType || null), [entityType]);
  const typeOn = entityType !== "";
  // The filters no list read applies: with either, the rows are the search's hits alone.
  const searchOnly = reviewedOnly || typeOn;
  // The accepted types the select offers, read when it first opens.
  const [typesOpened, setTypesOpened] = useState(false);
  const types = useEntityTypes(identity, typesOpened, { counts: false });
  const typeRefusalId = useId();
  // Tag filter from the global store — set by clicking a tag chip in the
  // Inspector; it joins the search as a `tag:` token.
  const memoryTagFilter = useStore((s) => s.memoryTagFilter);
  const setMemoryTagFilter = useStore((s) => s.setMemoryTagFilter);
  // The Agent select — null means every agent. Its options are the agents seen in this
  // namespace so far, so picking one does not take the others away.
  const [agentFilter, setAgentFilter] = useState<string | null>(null);
  const [seenAgents, setSeenAgents] = useState<string[]>([]);
  // Zero-indexed page into the recency-ordered namespace list.
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = usePageSize("memories");
  const [addOpen, setAddOpen] = useState(false);
  // A reason that appears while it is open closes it, so nothing is sent below the gate.
  useEffect(() => {
    if (addReason) setAddOpen(false);
  }, [addReason]);
  const [membersOpen, setMembersOpen] = useState(false);
  // A link's tag filter (`tag`) is the search's `tag:` token from the first read.
  const [query, setQuery] = useState(() => {
    const tag = urlParam("tag");
    return tag ? `tag:${tag}` : "";
  });
  // Another namespace's agents are not this one's: they go during render,
  // before the new namespace's first read or paint can use them (useMemorySearch drops its
  // results the same way). An open bulk expire closes with them: its preview was of the
  // namespace the page has left, and its write would go to this one.
  const namespaceKey = `${identity.org}/${identity.namespace}`;
  const [stateFor, setStateFor] = useState(namespaceKey);
  if (stateFor !== namespaceKey) {
    setStateFor(namespaceKey);
    setAgentFilter(null);
    setSeenAgents([]);
    setExpireOpen(false);
    setReview(null);
    setOutOfDateOn(false);
    setEntityType("");
  }
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  // Inline search: debounced semantic match on the server; the result
  // becomes a key-set filter on the already-loaded entries, so day
  // grouping, the pinned star and the conflict badge stay intact (a selected row that is
  // not a hit leaves the selection).
  //
  // Query language:
  //   `tag:work`              — only memories tagged `work`
  //   `tag:work tag:urgent`   — AND-intersection (both tags)
  //   `tag:work coffee`       — semantic search for "coffee" within tag work
  //   `agent:foo bar`         — same shape for agent filter
  //
  // A tag or agent filter narrows the read on the server (every tag, in any case); the
  // list applies the same filters to a search's hits, which the server ranks unfiltered.
  const parsed = useMemo(() => parseSearchQuery(query), [query]);
  const rawQuery = parsed.text;
  // A filter covers the whole namespace, not the page on screen. A tag or agent filter is
  // asked of the server, which returns the rows carrying every tag, in any case (a server a
  // release behind matches any one tag exactly, and the list then requires every tag
  // itself). Pinned, Conflicted, Undecided and the instruction-file statuses are asked of the
  // server too; Verified reads the newest 1,000 and keeps the matching ones (a server a
  // release behind lists those statuses the same way). What is typed is debounced, so `tag:…`
  // sends one read, not one per key; a chip applies at once.
  const typedNow = useSameFilter(filterOf(parsed));
  const [typed, setTyped] = useState(typedNow);
  // A tag chosen on a card or elsewhere in the app, or Clear filters, applies at once.
  const applyQuery = useCallback((next: string) => {
    setQuery(next);
    setTyped(filterOf(parseSearchQuery(next)));
  }, []);
  // A card's tag adds `tag:<tag>` to the search, or takes it out again, so tags stack the
  // way typed ones do. One callback for every card: it reads the query through a ref.
  const queryRef = useRef(query);
  queryRef.current = query;
  const toggleTag = useCallback(
    (tag: string) => applyQuery(toggleQueryToken(queryRef.current, `tag:${tag}`)),
    [applyQuery],
  );
  // A card's "undecided" chip applies the Undecided status, or takes it off again. One
  // callback for every card, so the memoised cards keep their props.
  const toggleUndecided = useCallback(() => setStatus((s) => (s === "undecided" ? "live" : "undecided")), []);
  // A tag picked elsewhere in the app (searchByTag) joins the same way.
  useEffect(() => {
    if (!memoryTagFilter) return;
    setMemoryTagFilter(null);
    if (typedNow.tags.some((t) => t.toLowerCase() === memoryTagFilter.toLowerCase())) return;
    applyQuery(`${query} tag:${memoryTagFilter}`.trim());
  }, [memoryTagFilter, setMemoryTagFilter, query, typedNow, applyQuery]);
  // A link followed (a navigation, a second Review click) or an entry reached by Back or
  // Forward sets Status and the tag filter from the address: Undecided with `stage=proposed`
  // and Live in its place without it; the link's `tag:` token, the last link's leaving once
  // the address names it no more. The page's own address writes (setViewParam) are not
  // navigations and are not followed: an effect keyed on the address's values would see each
  // one a render late and, after two quick toggles, flip Status back and forth.
  const linkedTag = useRef(urlParam("tag"));
  const navSeq = useStore((s) => s.navSeq);
  useEffect(() => {
    const follow = () => {
      // Back to another page's entry is that page's to read.
      if (pathnameView() !== "memories") return;
      const proposed = urlParam("stage") === "proposed";
      setStatus((s) => (proposed ? "undecided" : s === "undecided" ? "live" : s));
      setEntityType(urlParam("entity_type") ?? "");
      const tag = urlParam("tag");
      const left = linkedTag.current;
      linkedTag.current = tag;
      if (left && left.toLowerCase() !== tag?.toLowerCase()) {
        const kept = removeQueryToken(queryRef.current, `tag:${left}`);
        if (kept !== queryRef.current) applyQuery(kept);
      }
      if (tag) setMemoryTagFilter(tag);
    };
    follow();
    window.addEventListener("popstate", follow);
    return () => window.removeEventListener("popstate", follow);
  }, [navSeq, applyQuery, setMemoryTagFilter]);
  // The link's tag leaves the address with its token, so a reload keeps what the page shows.
  const tagsText = typedNow.tags.map((t) => t.toLowerCase()).join(" ");
  const searchedTags = useRef(tagsText);
  useEffect(() => {
    const before = searchedTags.current.split(" ");
    searchedTags.current = tagsText;
    const tag = urlParam("tag")?.toLowerCase();
    if (!tag || !before.includes(tag) || tagsText.split(" ").includes(tag)) return;
    setViewParam("tag", null);
    linkedTag.current = null;
  }, [tagsText]);
  // A search another surface opened the page with (an assistant card's agent) replaces it.
  const pendingSearch = useStore((s) => s.pendingMemoriesSearch);
  useEffect(() => {
    if (pendingSearch === undefined) return;
    useStore.setState({ pendingMemoriesSearch: undefined });
    applyQuery(pendingSearch);
  }, [pendingSearch, applyQuery]);
  // Typing waits for a pause.
  useEffect(() => {
    const t = setTimeout(() => setTyped((prev) => (sameFilter(prev, typedNow) ? prev : typedNow)), 250);
    return () => clearTimeout(t);
  }, [typedNow]);
  const filterPending = !sameFilter(typedNow, typed);
  // The list filters by what the read was asked for, so a half-typed `tag:`/`agent:` keeps
  // the cards on screen. Built from the tags' text (a tag holds no space), so a keystroke that
  // leaves the tags as they were hands every memoised card the same set.
  const activeTagsText = typed.tags.map((t) => t.toLowerCase()).join(" ");
  const activeTags = useMemo(() => new Set(activeTagsText.split(" ").filter(Boolean)), [activeTagsText]);
  // memory.list matches an agent exactly: a typed agent the list has seen is sent as it is
  // written; one it has not (its rows all past the first page) is sent as typed, so its case
  // must match.
  const typedAgent = typed.agent
    ? (seenAgents.find((a) => a.toLowerCase() === typed.agent.toLowerCase()) ?? typed.agent)
    : "";
  const listFilter = useSameFilter({
    tags: typed.tags,
    agent: typedAgent || agentFilter || "",
    status: showDeleted || reviewedOnly ? "live" : status,
  });
  const listFiltered = listFilter.tags.length > 0 || listFilter.agent !== "" || listFilter.status !== "live";
  // The keyword half of a search reads the rows holding the word that also pass the list's
  // tag and agent filter.
  const searchFilter = useSameFilter({ tags: listFilter.tags, agent: listFilter.agent });

  // A new namespace, view or filter starts at its first page, set before the read so the
  // read never asks for a page of the old scope; `scope` counts them, for the pager's reset.
  const [pagedFor, setPagedFor] = useState({ namespaceKey, showDeleted, listFilter, scope: 0 });
  if (
    pagedFor.namespaceKey !== namespaceKey ||
    pagedFor.showDeleted !== showDeleted ||
    !sameFilter(pagedFor.listFilter, listFilter)
  ) {
    setPagedFor({ namespaceKey, showDeleted, listFilter, scope: pagedFor.scope + 1 });
    setPage(0);
  }

  const {
    entries,
    loadError,
    truncated,
    serverMatches,
    statusServed,
    newRows,
    bulkValues,
    refreshing,
    entriesAt,
    browsedTotal,
    filterRead,
    listedIn,
    notes: own,
    showAllNotes,
    readingAllNotes,
    retry,
  } = useMemoryListRead({
    identity: listIdentity,
    filter: listFilter,
    filtered: listFiltered,
    page,
    pageSize,
    showDeleted,
    memoriesVersion,
  });
  const browsedCurrent = entriesAt.size === pageSize;
  // The rows read and the reader's own private notes beside them: a search and the page's
  // filters judge both alike.
  const held = useMemo(() => (own.rows.length > 0 ? [...(entries ?? []), ...own.rows] : entries), [entries, own.rows]);

  // The first-run checklist (components/GettingStarted). Every signal it takes comes from
  // this list's one read: the unfiltered, live first page, read in this namespace for the
  // filter in force. Right after a namespace switch or a filter change the rows on screen
  // are still the last read's, and count for nothing.
  const mine = useStore((s) => s.myNamespaces);
  const authOff = isAuthDisabled();
  const onboarding = useOnboarding(whoami?.subject ?? "", namespaceKey);
  const plainRead =
    entries !== null && listedIn === namespaceKey && filterRead && !loadError && !listFiltered && !showDeleted;
  const firstPage = plainRead && !filterPending && page === 0;
  const memoryTotal = firstPage ? (browsedTotal ?? entries.length) : null;
  const readEmpty = memoryTotal === 0;
  const agentSeen =
    firstPage && entries.some((e) => !!e.agent && e.agent !== DASHBOARD_AGENT && !SENTINEL_AGENTS.has(e.agent));
  const isNew = shouldShowGettingStarted({ mine, memoryTotal, authOff });
  const { start } = onboarding;
  useEffect(() => {
    if (isNew) start();
  }, [isNew, start]);
  const checklist =
    !repository &&
    !addReason &&
    entries !== null &&
    listedIn === namespaceKey &&
    !onboarding.state.dismissed &&
    !onboarding.state.finished &&
    (isNew || onboarding.state.started);
  // Open in full while the namespace is empty, and kept open once it was, so the first
  // memory's arrival ticks the step in place; otherwise one line under the toolbar. Kept
  // per namespace: another one's checklist starts as its own.
  const [checklistOpenFor, setChecklistOpenFor] = useState<string | null>(null);
  const checklistOpen = checklistOpenFor === namespaceKey;
  useEffect(() => {
    if (!firstScreenOnly || entries === null) return;
    let raf = 0;
    raf = requestAnimationFrame(() => {
      startTransition(() => setFirstScreenOnly(false));
    });
    return () => cancelAnimationFrame(raf);
  }, [firstScreenOnly, entries]);

  const {
    searchHits,
    searchWhy,
    searchExtra,
    searchAbstain,
    rankedError,
    searchNotes,
    keywordTotal,
    keywordShown,
    keywordKeys,
    keywordFor,
    searching,
    ranking,
    reviewFilter,
    typeFilter,
    typeCheck,
    markerMissing,
    retry: retrySearch,
  } = useMemorySearch(listIdentity, rawQuery, searchFilter, held, memoriesVersion, reviewedOnly, entityType);
  // Why the search refused the type, said under the select; null for any other answer.
  const typeRefusal = typeFilter === "ignored" ? null : typeFilter;
  // The search left this namespace out, as the type is not accepted here while another
  // namespace it read accepts it: a line says so (`typeCheckLines`), not the empty state.
  const typeSkipped = typeOn && (typeCheck?.skipped.includes(identity.namespace) ?? false);
  // A search-only filter runs on a search: with none typed the choice shows no row.
  const unsearched = rawQuery.trim().length < 2;
  const reviewedUnsearched = reviewedOnly && unsearched;
  const typeUnsearched = typeOn && unsearched;
  const conflictsReadable = canCall("conflicts.list", role, whoami);

  // The namespace's rows and the private notes that pass the filters, a search's by rank.
  const listed = useMemo(() => {
    // Under "Verified by another person" or a type the rows are a filtered search's hits and
    // nothing else: no listed row stands in while the search is on its way or was not filtered.
    if (searchOnly && (searchHits == null || reviewFilter != null || typeFilter != null)) return [];
    let all = held ?? [];
    // Fold in search hits fetched from outside the preloaded window so the
    // same filters + ranking below apply to them uniformly.
    if (searchHits != null && searchExtra.size > 0) {
      const have = new Set(all.map((e) => rowIdOf(identity.namespace, e)));
      const extras = [...searchExtra.values()].filter((e) => !have.has(rowIdOf(identity.namespace, e)));
      if (extras.length > 0) all = [...all, ...extras];
    }
    // When "Recently deleted" is on, show only the deleted and the expired rows; otherwise
    // only live rows (defensive against polling overlap carrying both).
    all = all.filter((e) => isGone(e) === showDeleted);
    if (status === "pinned") all = all.filter((e) => e.pinned);
    // A row's own status: another agent's or user's row under a conflicted key is not
    // conflicted.
    else if (status === "conflicted") all = all.filter((e) => e.status === "conflicted");
    // The server's stage, never a tag: a pinned row is decided whatever its tags.
    else if (status === "undecided") all = all.filter((e) => e.stage === "undecided");
    else if (status === "verified") all = all.filter((e) => e.verification === "human" || e.verification === "process");
    // Kept here too, by each row's refs: a server a release behind lists every row.
    else if (status === "in_file") all = all.filter((e) => (e.instruction_refs ?? []).some(inFile));
    else if (status === "declined_in_review")
      all = all.filter((e) => (e.instruction_refs ?? []).some((ref) => ref.state === "declined"));
    // Ended rows as the server marked them: every row it lists under the filter, and a
    // search's rows from outside the page as it judged each; a server a release behind
    // marks none.
    else if (status === "scope_ended") all = all.filter((e) => e.fact_scope_ended);
    // By each row's scope, or its tags from a server a release behind, which lists every row.
    else if (APPLIES[status] !== undefined) all = all.filter((e) => factScopeOf(e) === APPLIES[status]);
    // The agent chip and the `agent:` / `tag:` query syntax. What was typed keeps its case,
    // so a typed tag or agent and the rows' compare lowercased (humans and agents both
    // write tags).
    if (typed.agent) all = all.filter((e) => (e.agent || "").toLowerCase() === typed.agent.toLowerCase());
    else if (agentFilter != null) all = all.filter((e) => (e.agent || "") === agentFilter);
    if (activeTags.size > 0) {
      // AND-intersection: row must carry EVERY required tag.
      all = all.filter((e) => {
        const t = new Set((e.tags || []).map((x) => x.toLowerCase()));
        for (const required of activeTags) {
          if (!t.has(required)) return false;
        }
        return true;
      });
    }
    if (searchHits != null) {
      // Re-order to the server's relevance ranking; drop entries outside top_k.
      // A row is ranked by its own id; a hit that names less than its writer is resolved first.
      const rank = new Map(searchHits.map((id, i) => [id, i] as const));
      const at = (e: MemoryListEntry) => rank.get(rowIdOf(identity.namespace, e)) ?? Infinity;
      all = all.filter((e) => at(e) !== Infinity).sort((a, b) => at(a) - at(b));
    }
    return all;
  }, [
    held,
    searchHits,
    searchExtra,
    status,
    showDeleted,
    searchOnly,
    reviewFilter,
    typeFilter,
    agentFilter,
    typed.agent,
    activeTags,
    identity.namespace,
  ]);
  // The namespace's rows alone: what the pager counts and a bulk action takes.
  const flatList = useMemo(() => listed.filter((e) => !isBeside(identity.namespace, e)), [listed, identity.namespace]);
  const notes = useMemo(() => listed.filter((e) => isBeside(identity.namespace, e)), [listed, identity.namespace]);

  // Each row's scores and "Why this result", made when the results or the rows change rather
  // than in every render: an element made in render is a new prop each time, and every
  // memoised card would render again on each keystroke. A ranked hit is shown only on the row
  // it names in full (agent, user and session) and only while that row is at the revision the
  // hit was read at: not on a namesake from another session, a row that names no writer, or a
  // row since written again. A row holding the typed words and no such hit says what it holds.
  const { searchScores, searchAsides } = useMemo(() => {
    const scores = new Map<string, ReactNode>();
    const asides = new Map<string, ReactNode>();
    const rank = new Map((searchHits ?? []).map((id, i) => [id, i + 1] as const));
    for (const row of searchHits ? listed : []) {
      const id = rowIdOf(identity.namespace, row);
      const hit = searchWhy.get(id);
      const at = rank.get(id);
      if (hit && at && hit.version_text && hit.version_text === row.version_text) {
        // A disputed definition says so on its row, not only inside "Why this result", as
        // does a row whose upstream changed.
        scores.set(
          id,
          <>
            <SearchScores hit={hit} /> <DisputeChip hit={hit} />{" "}
            <UpstreamBadge
              hit={hit}
              row={{
                namespace: row.namespace || identity.namespace,
                key: row.memory_key,
                agent: row.agent ?? "",
                user_id: row.user_id ?? "-",
                session_id: row.session_id ?? "-",
              }}
            />
          </>,
        );
        asides.set(id, <SearchWhy hit={hit} rank={at} />);
      } else if (keywordKeys.has(id)) asides.set(id, <SearchWhy contains={keywordFor} />);
    }
    return { searchScores: scores, searchAsides: asides };
  }, [searchHits, searchWhy, keywordKeys, keywordFor, listed, identity.namespace]);

  // The agents the namespace's rows were written by, gathered as pages and filters load
  // (sentinels "*" and "-" are not writers); a new namespace starts again.
  useEffect(() => {
    const here = (entries ?? []).map((e) => e.agent || "").filter((a) => a && !SENTINEL_AGENTS.has(a));
    setSeenAgents((prev) => {
      const next = [...new Set([...prev, ...here])].sort();
      return next.length === prev.length ? prev : next;
    });
  }, [entries]);

  const rowById = (id: string) => flatList.find((e) => rowIdOf(identity.namespace, e) === id);
  // A ranked preview from another readable namespace acts in its own, under that namespace's role.
  // A listed row's tuple is exact, a namespace-wide definition's `-/-/-` included; only a
  // preview that resolved to no row (`namesWriter`'s placeholders) has no writer to act as.
  const actionIdentity = (e: MemoryListEntry) =>
    hasWriterTuple(e) && e.agent !== "_shared"
      ? {
          ...identity,
          namespace: e.namespace || identity.namespace,
          agent: e.agent,
          user_id: e.user_id,
          session_id: e.session_id,
        }
      : null;
  const rowReason = (op: GatedNamespaceOp, e: MemoryListEntry) =>
    !e.namespace || e.namespace === identity.namespace
      ? null
      : callReason(op, { ...roleRead, role: roleOnNamespace(whoami, roleRead.rows, e.namespace) }, whoami, e.namespace);

  const bulkPin = async () => {
    if (selected.size === 0 || busy || pinReason) return;
    setBusy(true);
    const keys = Array.from(selected);
    let ok = 0,
      fail = 0;
    // The last pin that committed with lists behind, and the last call that failed, for
    // their request ids.
    let lagging: unknown = null;
    let failure: unknown = null;
    for (const k of keys) {
      const entry = rowById(k);
      const rowId = entry && actionIdentity(entry);
      if (!entry?.version_text || !rowId || rowReason("memory.pin", entry)) {
        fail++;
        continue;
      }
      try {
        // A point read can fall back to another writer or follow a redirect.
        const got = await getMemory(rowId, entry.memory_key);
        if (
          got?.found &&
          !got.resolved_from &&
          got.agent === rowId.agent &&
          got.user_id === rowId.user_id &&
          got.session_id === rowId.session_id &&
          got.version_text === entry.version_text
        ) {
          await pinMemory(rowId, entry.memory_key, got);
          ok++;
        } else {
          fail++;
        }
      } catch (e) {
        // Pinned, with only lists and search behind: counted as pinned, and said once below.
        if (isPublicationPending(e)) {
          ok++;
          lagging = e;
        } else {
          fail++;
          failure = e;
        }
      }
    }
    setBusy(false);
    selection.clear();
    const behind = lagging ? " · lists may show the old state for a moment" : "";
    const line = `Pinned ${ok}${fail ? ` · ${fail} failed` : ""}${behind}`;
    if (fail) toastErrorLine(line, failure);
    else if (lagging) toastCommitted(lagging, line);
    else toast(line, "ok");
    bumpMemoriesVersion();
  };

  // Opens the review on the ticked rows, each under its own writer in the namespace it was
  // read in. A row that names no writer to act as, or sits in another namespace where the
  // role is known to fall short of writing, is listed there and sent in no call. Where the
  // role there is not known, or the server decides, the row is sent and the server answers.
  const openReview = (action: ApplyAction) => {
    const rows: ReviewRow[] = [];
    for (const id of selected) {
      const entry = rowById(id);
      if (!entry) continue;
      const away = entry.namespace && entry.namespace !== identity.namespace ? entry.namespace : null;
      const refused =
        away &&
        needsLine("memory.apply", { ...roleRead, role: roleOnNamespace(whoami, roleRead.rows, away) }, whoami, away);
      const writer = refused ? null : actionIdentity(entry);
      rows.push({
        id,
        memory_key: entry.memory_key,
        listed: entry.version_text,
        writer: writer && {
          namespace: writer.namespace,
          agent: writer.agent,
          user_id: writer.user_id,
          session_id: writer.session_id,
        },
        ...(refused ? { refused } : {}),
      });
    }
    if (rows.length > 0) setReview({ action, rows });
  };

  // A filtered list is one read of its newest 1,000 matches, paged here.
  const searchActive = searchHits != null;
  const teamPage = useMemo(
    () => (listFiltered && !searchActive ? flatList.slice(page * pageSize, (page + 1) * pageSize) : flatList),
    [flatList, listFiltered, searchActive, page, pageSize],
  );
  // A private note stands on the page its date falls on; the deleted view is one page.
  const pageList = useMemo(() => {
    if (searchActive) return listed;
    if (showDeleted) return withNotes(teamPage, notes);
    const at = listFiltered
      ? { page, first: teamPage[0] ?? null, next: flatList[(page + 1) * pageSize] ?? null }
      : entriesAt;
    return withNotes(teamPage, notesBetween(notes, at.page === 0 ? null : at.first, at.next));
  }, [searchActive, showDeleted, listFiltered, listed, notes, flatList, teamPage, entriesAt, page, pageSize]);
  // "Show all your private notes" leaves with its last note read.
  const olderNotes = own.total > own.rows.length;
  const handOffFocus = useLastPageFocus({
    loading: readingAllNotes,
    more: olderNotes,
    rows: () => [], // the notes it adds stand at their dates, on this page or another
    fallback: () => document.getElementById("memories-list-top"),
  });
  // A decision the cascade retired with its document maps to that document while it can
  // still bring the decision back: read once, when one is listed and Restore is open.
  const decisionDocs = useDocumentsOfDecisions(
    identity.org,
    identity.namespace,
    showDeleted &&
      !repository &&
      restoreReason === null &&
      teamPage.some((e) => cascadeKind(e.source_trace) === "retired"),
    memoriesVersion,
  );
  // Their ids, by which those documents name them, read once one of the documents can bring
  // a decision back: one read for each trace the retired decisions on the page carry, over
  // the writers the list reads.
  const retiredTraces = useMemo(
    () =>
      showDeleted
        ? [
            ...new Set(
              teamPage.flatMap((e) => (cascadeKind(e.source_trace) === "retired" ? [e.source_trace ?? ""] : [])),
            ),
          ].sort()
        : [],
    [showDeleted, teamPage],
  );
  const decisionIds = useRetiredDecisionIds(
    listIdentity,
    retiredTraces,
    (decisionDocs?.size ?? 0) > 0,
    memoriesVersion,
  );
  // A checkbox names a row by its whole identity, not its key: two rows of a key are two boxes.
  // A search's chunk preview has no writer or revision to act on, so it has no box, and a
  // bulk action is the namespace's, so a private note has none.
  const pageKeys = useMemo(
    () => teamPage.filter((e) => !e.memory_key.startsWith("chunk:")).map((e) => rowIdOf(identity.namespace, e)),
    [teamPage, identity.namespace],
  );
  // Checkboxes: one row, a Shift-click range, every row on the page; Escape clears them
  // while the drawer is closed (it owns Escape while open).
  const selection = useRowSelection(pageKeys, { enabled: !inspectedKey && selectable });
  const { selected, toggle: toggleSelect } = selection;
  // One callback for every card, so the memoised cards skip a render when it is not theirs.
  // A selection made before the role fell short is not acted on: the bar goes with the boxes.
  const selecting = selectable && selected.size > 0;
  const openCard = useCallback(
    (e: MemoryListEntry) => {
      if (selecting && !isBeside(identity.namespace, e)) return toggleSelect(rowIdOf(identity.namespace, e));
      // Every row opens in the namespace it was read in. One that names its writer is held to
      // that writer; a namespace-wide or shared row names none, and opens by its key there.
      const namespace = e.namespace || identity.namespace;
      inspect(
        e.memory_key,
        namesWriter(e)
          ? { agent: e.agent, userId: e.user_id, sessionId: e.session_id, namespace, exact: true }
          : { agent: e.agent, namespace },
      );
    },
    [selecting, toggleSelect, inspect, identity.namespace],
  );

  // Keyboard nav, active when no inspector is open and not typing: the list is one tab
  // stop, the arrows move the focus from card to card, Enter opens the focused
  // card (its button), Space selects it, and the inspector returns focus to it on close.
  const listNav = useRowNav({ enabled: !inspectedKey && pageList.length > 0 && !outOfDateShown });

  // The namespace is empty only when the read worked and no filter narrowed it; a filter
  // that matches nothing keeps the toolbar and says so below.
  const failed = entries !== null && entries.length === 0 && !!loadError;
  const hiddenProfiles = plainRead && !searchActive ? entriesAt.hiddenProfiles : 0;
  const emptyNamespace =
    entries !== null &&
    entries.length === 0 &&
    own.total === 0 &&
    !browsedTotal &&
    !loadError &&
    !listFiltered &&
    !filterPending &&
    !showDeleted;
  // A server a release behind ignored or refused "Applies to: ended": it cannot tell which
  // memories ended.
  const endedUnknown = status === "scope_ended" && filterRead && !filterPending && !statusServed;
  useEffect(() => {
    if (readEmpty && checklist) setChecklistOpenFor(namespaceKey);
  }, [readEmpty, checklist, namespaceKey]);

  // Group entries by day label, but not while searching — day buckets would hide the
  // relevance ranking.
  // A tag or an agent narrows any status; a status but Live is a filter too.
  // Built from the debounced filter the cards follow, so a half-typed `tag:` changes none of it.
  const narrowed = typed.tags.length > 0 || !!typed.agent || agentFilter != null;
  const filtering = narrowed || status !== "live" || outOfDateShown || typeOn;
  // The filters in force, as they read in the toolbar ("tag:api, agent:bot, Pinned").
  const filterNames = [
    ...typed.tags.map((t) => `tag:${t}`),
    ...(typed.agent ? [`agent:${typed.agent}`] : agentFilter != null ? [displayAgent(agentFilter)] : []),
    ...(status !== "live" ? [STATUSES.find((o) => o.value === status)?.label ?? status] : []),
  ].join(", ");
  // What the reader typed, for the no-match row. With a select in force too (agent, a
  // status but Live) the row says "the filters in force", not blame the words alone.
  const typedWords =
    agentFilter != null || status !== "live"
      ? ""
      : [
          searchActive ? keywordFor : "",
          ...typed.tags.map((t) => `tag:${t}`),
          typed.agent ? `agent:${typed.agent}` : "",
        ]
          .filter(Boolean)
          .join(", ");
  const clearFilters = () => {
    // Every Clear leaves with the filters it clears: focus goes to the search.
    searchInputRef.current?.focus();
    applyQuery(rawQuery);
    setStatus("live");
    setAgentFilter(null);
    setOutOfDateOn(false);
    setEntityType("");
  };
  const mountedList = firstScreenOnly ? pageList.slice(0, FIRST_SCREEN_CARDS) : pageList;
  const byDay = new Map<string, MemoryListEntry[]>();
  for (const e of mountedList) {
    const label = searchActive ? "" : dayLabel(e.created_at);
    const arr = byDay.get(label) || [];
    arr.push(e);
    byDay.set(label, arr);
  }
  // The deleted view is fetched in one shot: the namespace's live total has nothing to do
  // with the deleted count. A filtered list counts its matches.
  const listTotal = showDeleted || listFiltered ? flatList.length : (browsedTotal ?? entries?.length ?? 0);
  const pageRows = teamPage.length + hiddenProfiles;
  const rangeStart = pageRows === 0 ? 0 : (showDeleted ? 0 : page * pageSize) + 1;
  const rangeEnd = (showDeleted ? 0 : page * pageSize) + pageRows;
  // One count, at the end of the toolbar: the range while browsing, the
  // matches for a search or a filter, the last one while a read is in flight, nothing on an
  // error or before the first read. A reader's private notes are counted after it, the ones
  // not read yet too while the server alone filtered them (it takes no agent for them and
  // knows no Verified); beside them the browse says its total, as the pager holds the range.
  const matches = (n: number) => `${n.toLocaleString()} match${n === 1 ? "" : "es"}`;
  const filteredHere = listFilter.agent !== "" || listFilter.status === "verified" || notes.length < own.rows.length;
  const privateCount = searchActive || showDeleted || filteredHere ? notes.length : own.total;
  const andPrivate = privateCount > 0 ? `, ${privateCount.toLocaleString()} private to you` : "";
  // The server's "no strong match" is of the namespace's rows: nothing where only notes show.
  const weak = searchAbstain !== null && (flatList.length > 0 || notes.length === 0);
  // "Verified by another person" or a type before its search has answered (none typed, or
  // one on its way): no row is shown, so no count is, neither the browse range nor an
  // earlier search's.
  const searchUnanswered = searchOnly && (unsearched || !searchActive);
  const withheld = searchUnanswered || reviewFilter != null || typeFilter != null;
  const countText =
    entries === null || failed || withheld
      ? ""
      : searchActive
        ? // What a search covers: the newest rows holding the word, when there are more.
          // With no strong match (the low-confidence note), the rows shown are the nearest.
          `${weak ? `0 matches · ${flatList.length.toLocaleString()} nearest` : matches(flatList.length)}${andPrivate}${keywordTotal > keywordShown ? ` · the newest ${keywordShown.toLocaleString()} of ${keywordTotal.toLocaleString()} holding "${keywordFor}"` : ""}${ranking ? " · finding related…" : ""}`
        : showDeleted || listFiltered
          ? // A tag or agent filter, Pinned, Conflicted, Undecided and the instruction-file
            // statuses are matched on the server, whose total is exact; Verified counts the
            // rows kept here.
            matches(
              // Of the filter it read: not of a typed tag still on its way.
              !showDeleted &&
                (listFilter.status === "live" || statusServed) &&
                serverMatches !== null &&
                filterRead &&
                !filterPending
                ? serverMatches
                : flatList.length,
            ) + andPrivate
          : andPrivate
            ? `${listTotal.toLocaleString()} ${listTotal === 1 ? "memory" : "memories"}${andPrivate}`
            : `${rangeStart.toLocaleString()}–${rangeEnd.toLocaleString()} of ${listTotal.toLocaleString()}`;
  const lastCount = useRef("");
  // A search-only filter keeps no earlier count for its next search before its first answer
  // or failure, or after an answer whose rows are withheld (`reviewFilter`, `typeFilter`).
  if (withheld) lastCount.current = "";
  else if (countText && !(searching || refreshing)) lastCount.current = countText;
  const countShown = searching || refreshing ? lastCount.current : countText;
  const busyList = refreshing || searching || ranking;

  // Opens the time fields. The toolbar draws it on a page of 960 px or more, and a narrower
  // page in the row its Filters button opens: its toolbar has room for the search only. A
  // search at another time takes no type, so it waits for the type to be cleared.
  const timeButton = (className: string) => (
    <Unavailable reason={typeOn ? TYPE_PAST_TIME : null}>
      <Button
        type="empty"
        htmlType="button"
        className={className}
        aria-expanded={timeOpen && !typeOn}
        onClick={() => setTimeOpen((v) => !v)}
      >
        Another time
      </Button>
    </Unavailable>
  );
  const typeSelect = (className: string) => (
    <EntityTypeSelect
      types={types}
      opened={typesOpened}
      onOpen={() => setTypesOpened(true)}
      value={entityType}
      onChange={setEntityType}
      className={className}
      describedBy={typeRefusal ? typeRefusalId : undefined}
    />
  );
  const statusSelect = (className: string) => (
    <Select
      value={status}
      onSelect={(value) => {
        const v = oneOf(
          STATUSES.map((o) => o.value),
          value,
        );
        if (v !== null) setStatus(v);
      }}
      triggerProps={{ "aria-label": "Status" }}
      className={className}
    >
      {STATUSES.filter((o) => o.value !== "conflicted" || conflictsReadable).map((o) => (
        <Select.Item key={o.value} value={o.value}>
          {o.label}
        </Select.Item>
      ))}
    </Select>
  );
  // The wrapper takes the display classes: the chip's own `inline-flex` would win over a
  // `hidden` passed to it, and the phone's toolbar would lose the search's room to it.
  const outOfDateToggle = (className: string) =>
    outOfDate && (
      <span className={className}>
        <OutOfDateChip
          view={outOfDate.view}
          on={outOfDateShown}
          onToggle={() => {
            setOutOfDateOn(!outOfDateShown);
            // The ticked rows leave the screen with the browse.
            selection.clear();
          }}
        />
      </span>
    );
  const agentSelect = (className: string) =>
    (seenAgents.length > 1 || agentFilter != null) && (
      <Select
        value={agentFilter ?? EVERY_AGENT}
        onSelect={(value) => setAgentFilter(value === EVERY_AGENT ? null : value)}
        triggerProps={{ "aria-label": "Agent" }}
        className={className}
      >
        <Select.Item value={EVERY_AGENT}>Every agent</Select.Item>
        {seenAgents.map((a) => (
          <Select.Item key={a} value={a}>
            {displayAgent(a)}
          </Select.Item>
        ))}
      </Select>
    );

  // The empty page's Add memory, one element for a viewer, a writer and a role still loading,
  // so it keeps its focus as the role resolves while the empty state stays (a writer's
  // Getting started checklist takes the empty state's place).
  const emptyAdd = (
    <Unavailable reason={addReason}>
      <Button type="primary" htmlType="button" onClick={() => setAddOpen(true)}>
        Add memory
      </Button>
    </Unavailable>
  );
  return (
    // The page is the container the toolbar's filters fold by (`@min-[960px]/memories`): its
    // width, not the window's, as the sidebar and the Ask AI dock take their share.
    <PageContainer className="pb-24 @container/memories">
      <PageHeader
        title={repository ? `Memories in ${repository}` : "Memories"}
        description="Find the decisions, preferences, and lessons your agents use across sessions."
        actions={
          !repository && (
            <>
              {/* Not on a phone, where the title row keeps the first memory inside the first
                  screen: there the top bar's Ask AI opens the panel, which shows the starters
                  on an empty conversation (New chat starts one). */}
              {!phone && <InsightsButton />}
              <NamespaceGuideButton identity={identity} compact={phone} />
              {/* Not on a phone, for the same reason; an empty namespace keeps it, and its
                  preview says that nothing matches. */}
              {!phone && (
                <Unavailable reason={expireReason}>
                  <Button type="secondary" htmlType="button" onClick={() => setExpireOpen(true)}>
                    Expire by filter
                  </Button>
                </Unavailable>
              )}
              {/* The empty state's own Add is the one primary while it shows. */}
              {!emptyNamespace && (
                <Unavailable reason={addReason}>
                  <Button type="primary" htmlType="button" iconLeft="plus" onClick={() => setAddOpen(true)}>
                    Add memory
                  </Button>
                </Unavailable>
              )}
            </>
          )
        }
      >
        {/* The phone's top bar names the namespace; the title row keeps its actions beside it. */}
        <span className="hidden sm:contents">
          <ScopeBadge kind="namespace" value={identity.namespace} />
        </span>
      </PageHeader>
      <MemoryTabs active="memories" />
      {children}

      <AddMemoryDialog
        open={addOpen}
        onOpenChange={setAddOpen}
        identity={identity}
        reason={addReason}
        onAdded={() => bumpMemoriesVersion()}
      />
      {expireOpen && !expireReason && (
        <Suspense fallback={null}>
          <BulkExpireDialog
            identity={identity}
            agents={seenAgents}
            // The agent the list is filtered by, else the only agent seen.
            agent={listFilter.agent || (seenAgents.length === 1 ? seenAgents[0] : "")}
            onClose={() => setExpireOpen(false)}
            onExpired={bumpMemoriesVersion}
          />
        </Suspense>
      )}
      {review && (
        <Suspense fallback={null}>
          <ApplyReview
            identity={identity}
            action={review.action}
            rows={review.rows}
            // A role that fell below writer while it is open: nothing more is sent.
            unavailable={expireReason}
            onClose={(wrote) => {
              setReview(null);
              if (!wrote) return;
              selection.clear();
              bumpMemoriesVersion();
            }}
          />
        </Suspense>
      )}

      {/* The search, the filters and where the list stands, in the one bar that stays at
          the top as the list scrolls, in every state: nothing moves when the rows land. A
          filter picked from a card further down is seen to apply. While memories are
          selected, the bar holds their actions instead. */}
      <ListToolbar
        label="Search and filters"
        count={!outOfDateShown && countShown && <span aria-busy={busyList || undefined}>{countShown}</span>}
        selection={
          selecting
            ? {
                count: selected.size,
                onClear: selection.clear,
                note: notes.length > 0 ? NOT_INCLUDED : undefined,
                all: { total: pageKeys.length, checked: selection.allSelected, onToggle: selection.toggleAll },
                actions: [
                  { label: "Pin", icon: "pin", disabled: busy, onClick: bulkPin },
                  {
                    label: CHANGE,
                    icon: "pencil",
                    disabled: busy,
                    reason: narrowedCaller ? NARROWED_CHANGE : null,
                    onClick: () => openReview("label"),
                  },
                  {
                    label: "Expire…",
                    icon: "clock",
                    disabled: busy,
                    reason: narrowedCaller ? NARROWED_EXPIRE : null,
                    onClick: () => openReview("expire"),
                  },
                  {
                    label: "Delete…",
                    icon: "trash",
                    danger: true,
                    disabled: busy,
                    reason: narrowedCaller ? NARROWED_DELETE : null,
                    onClick: () => openReview("delete"),
                  },
                ],
              }
            : null
        }
      >
        <MemorySearch inputRef={searchInputRef} value={query} onChange={setQuery} />
        {/* The filters stand in the bar on a page of 960 px or more: two 176 px selects, Out
            of date, Clear filters, Another time, the count and the search at its 160 px
            least; the third 176 px select, Entity type, from 1,140 px. A narrower page, a
            phone's or one beside the Ask AI dock, folds what the bar does not hold behind
            Filters. */}
        <span className="@min-[960px]/memories:hidden">
          <IconButton
            icon="filter"
            // Filled (Click UI's secondary) while a status, an agent, Out of date or a type
            // is picked.
            type={status !== "live" || agentFilter != null || outOfDateShown || typeOn ? "secondary" : "ghost"}
            label={
              status !== "live" || agentFilter != null || outOfDateShown || typeOn
                ? "Filters, some in force"
                : "Filters"
            }
            tooltip="Status, agent and entity type"
            aria-expanded={phoneFilters}
            onClick={() => setPhoneFilters((v) => !v)}
          />
        </span>
        <span className="hidden @min-[960px]/memories:inline @min-[1140px]/memories:hidden">
          <IconButton
            icon="filter"
            type={typeOn ? "secondary" : "ghost"}
            label={typeOn ? "Filters, some in force" : "Filters"}
            tooltip="Entity type"
            aria-expanded={phoneFilters}
            onClick={() => setPhoneFilters((v) => !v)}
          />
        </span>
        {statusSelect("hidden w-44 shrink-0 @min-[960px]/memories:block")}
        {outOfDateToggle("hidden shrink-0 @min-[960px]/memories:inline-flex")}
        {agentSelect("hidden w-44 shrink-0 @min-[960px]/memories:block")}
        {typeSelect("hidden w-44 shrink-0 @min-[1140px]/memories:block")}
        {filtering && (
          <Button
            type="empty"
            htmlType="button"
            className="hidden shrink-0 @min-[960px]/memories:inline-flex"
            onClick={clearFilters}
          >
            Clear filters
          </Button>
        )}
        {timeButton("hidden shrink-0 @min-[960px]/memories:inline-flex")}
      </ListToolbar>
      {/* A narrow page's toolbar has room for the search only; the filters open under it,
          and Entity type and Another time on lines of their own, which leaves the two
          selects their width. From 960 px the bar holds all but Entity type. */}
      {phoneFilters && (
        <>
          <div className="-mt-1 mb-3 flex flex-col items-start gap-2 @min-[960px]/memories:hidden">
            <div className="flex w-full items-center gap-2">
              {statusSelect("min-w-0 flex-1")}
              {outOfDateToggle("inline-flex shrink-0")}
              {agentSelect("min-w-0 flex-1")}
              {filtering && (
                <Button type="empty" htmlType="button" onClick={clearFilters} aria-label="Clear filters">
                  Clear
                </Button>
              )}
            </div>
            {typeSelect("w-44")}
            {timeButton("shrink-0")}
          </div>
          <div className="-mt-1 mb-3 hidden @min-[960px]/memories:block @min-[1140px]/memories:hidden">
            {typeSelect("w-44")}
          </div>
        </>
      )}
      {/* Under the phone's row, so the fields open below the button that opened them. */}
      {timeOpen && !typeOn && (
        <div className="mb-3">
          <PastTimeControl time={NO_TIME} onChange={onTime} />
        </div>
      )}
      <EntityTypeReadState types={types} />
      {typeRefusal && (
        <p id={typeRefusalId} role="alert" className="mb-3 text-xs text-danger">
          {typeRefusedLine(entityType, identity.namespace, typeRefusal)}
        </p>
      )}
      {searchOnly && !unsearched && (
        <p className="mb-3 text-xs text-text-muted">Keyword matches are hidden while this filter is on</p>
      )}
      {!searching && !ranking && rankedError && (
        <p role="status" className="mb-3 flex flex-wrap items-center gap-x-3 text-xs text-text-muted">
          {listed.length > 0
            ? `Ranked search failed (${rankedError}); showing the keyword matches only.`
            : `Search failed (${rankedError}).`}
          {/* The filtered list has no keyword rows to fall back on: the search runs again. */}
          {searchOnly && (
            <Button type="empty" htmlType="button" onClick={retrySearch}>
              Retry
            </Button>
          )}
        </p>
      )}
      {reviewFilter === "ignored" && (
        <Alert
          role="status"
          state="warning"
          size="small"
          className="mb-3"
          text={
            <>
              <strong>This server did not apply the filter.</strong> Its search does not know "Verified by another
              person" yet.
            </>
          }
        />
      )}
      {reviewFilter === "unchecked" && (
        <div role="status" className="mb-3 flex flex-wrap items-center gap-x-3 text-sm text-text-muted">
          <span>Reviews could not be checked, so no memory is shown.</span>
          <Button type="empty" htmlType="button" onClick={retrySearch}>
            Retry
          </Button>
        </div>
      )}
      {typeFilter === "ignored" && (
        <Alert
          role="status"
          state="warning"
          size="small"
          className="mb-3"
          text={
            <span className="flex flex-wrap items-center gap-x-3">
              {TYPE_IGNORED}
              <Button type="empty" htmlType="button" onClick={retrySearch}>
                Retry
              </Button>
            </span>
          }
        />
      )}
      {typeOn &&
        typeCheckLines(typeCheck, entityType, identity.namespace).map((line) => (
          <p key={line} role="status" className="mb-3 text-xs text-text-muted">
            {line}
          </p>
        ))}
      {!searching && !ranking && weak && (
        <Alert
          role="status"
          state="warning"
          size="small"
          className="mb-3"
          text={
            <>
              <strong>Low confidence.</strong> No strong match for "{keywordFor}"{" "}
              {notes.length > 0 ? `in ${identity.namespace}: the memories not marked Private` : "— these"} are
              best-effort results; treat them as weak.
            </>
          }
        />
      )}
      {/* What the search's answer left out: the last notice under the count. Nothing while
          the list is not a search, and no node for a complete answer. */}
      <DegradedNotes notes={searchNotes} className="mb-3" />

      {checklist && (
        <GettingStarted
          // A token form opened, or a token followed, in one namespace is not another's.
          key={namespaceKey}
          onboarding={onboarding}
          identity={identity}
          agentSeen={agentSeen}
          // The live, unfiltered count: a deleted memory is not a first memory.
          hasMemory={(memoryTotal ?? 0) > 0}
          authOff={authOff}
          collapsed={!readEmpty && !checklistOpen}
          onExpand={() => setChecklistOpenFor(namespaceKey)}
          onMemoryAdded={() => bumpMemoriesVersion()}
          onHidden={() => searchInputRef.current?.focus()}
        />
      )}

      {/* The chip on: the out-of-date memories in place of the browse, its states and pages. */}
      {outOfDateHealth ? (
        <OutOfDateList
          staleness={outOfDateHealth.staleness}
          activeKey={inspectedKey}
          onOpen={(key) => inspect(key, { agent: "*", namespace: identity.namespace })}
        />
      ) : (
        <>
          {entries === null && (
            <LoadingSkeleton label="Loading memories">
              <div className="space-y-2">
                <RowSkeleton kind="memory" />
                <RowSkeleton kind="memory" />
                <RowSkeleton kind="memory" />
              </div>
            </LoadingSkeleton>
          )}

          {failed && (
            <ListState
              kind="error"
              things="memories"
              error={loadError.text}
              requestId={loadError.requestId || undefined}
              onRetry={retry}
            />
          )}

          {hiddenProfiles > 0 && (
            <p className="mb-3 text-sm text-text-muted">
              The total includes {hiddenProfiles} profile {hiddenProfiles === 1 ? "section" : "sections"} hidden on this
              page.
            </p>
          )}

          {/* A repository grants no writer and nobody adds a trunk row here: its empty state says
              where the rows come from, the same for a reader and a maintainer. */}
          {emptyNamespace && repository && (
            <ListState
              kind="empty"
              icon="clock"
              title={`No memories in ${repository} yet`}
              description="File rules and team decisions that agents save for this repository appear here, and, when a maintainer turns on Read decisions from merged PR descriptions, the decisions those PRs state."
            />
          )}
          {emptyNamespace && !repository && !checklist && (
            <ListState
              kind="empty"
              icon="clock"
              title="No memories yet"
              // Auth off reads as a writer's: the connect dialog itself shows that server's setup.
              {...(readOnly
                ? {
                    description: "Memories appear here when someone with writer access saves one.",
                    actions: (
                      <>
                        {emptyAdd}
                        <Button type="secondary" htmlType="button" onClick={() => setMembersOpen(true)}>
                          See who the admins are
                        </Button>
                      </>
                    ),
                    children: (
                      <p className="mt-2 max-w-md text-sm text-text-muted">
                        You're a viewer in {identity.namespace}. Ask an admin for writer to add memories.
                      </p>
                    ),
                  }
                : {
                    description:
                      "Memories appear here when your agent saves one. Connect an agent, or add one yourself.",
                    actions: <>{emptyAdd}</>,
                    connect: "secondary" as const,
                  })}
            />
          )}
          {/* A viewer reads the members list to find an admin; its chunk loads on the first open. */}
          {membersOpen && (
            <Suspense fallback={null}>
              <MembersDialog open onOpenChange={setMembersOpen} org={identity.org} namespace={identity.namespace} />
            </Suspense>
          )}

          {/* Rows exist, or a filter was asked of the server, and none pass: one line and a way
              out, once the read for the filter in force has landed. */}
          {/* "Verified by another person" with no search: the filter is the search's. */}
          {entries !== null && !failed && !emptyNamespace && reviewedUnsearched && (
            <ListState
              kind="empty"
              icon="search"
              title="Search to see the memories another person verified"
              description="This filter is applied by the search."
            />
          )}
          {/* A type with no search: the filter is the search's. */}
          {entries !== null && !failed && !emptyNamespace && typeUnsearched && !reviewedOnly && (
            <ListState
              kind="empty"
              icon="search"
              title={`Search to see memories naming an entity of type ${entityType}`}
              description="This filter is applied by the search."
            />
          )}
          {/* A typed search that found nothing; an answer that was not filtered says so above. */}
          {entries !== null &&
            !failed &&
            !emptyNamespace &&
            typeOn &&
            !reviewedOnly &&
            !typeUnsearched &&
            searchActive &&
            listed.length === 0 &&
            !searching &&
            !ranking &&
            !rankedError &&
            typeFilter == null &&
            !typeSkipped &&
            searchNotes.length === 0 &&
            !filterPending && (
              <ListState
                kind="empty"
                icon="search"
                title={`No memory here names an entity of type ${entityType}`}
                action={{
                  label: "Clear filter",
                  onClick: () => {
                    searchInputRef.current?.focus();
                    setEntityType("");
                  },
                }}
              />
            )}
          {/* A filtered search that found nothing; an answer that was not filtered says so above. */}
          {entries !== null &&
            !failed &&
            !emptyNamespace &&
            reviewedOnly &&
            !reviewedUnsearched &&
            searchActive &&
            listed.length === 0 &&
            !searching &&
            !ranking &&
            !rankedError &&
            reviewFilter == null &&
            typeFilter == null &&
            // A partial answer is not an empty one: its notes stand under the count.
            searchNotes.length === 0 &&
            !filterPending && (
              <ListState
                kind="empty"
                icon="search"
                title="No memory here was verified by another person"
                action={{
                  label: "Clear search",
                  onClick: () => {
                    searchInputRef.current?.focus();
                    applyQuery("");
                  },
                }}
              />
            )}
          {/* A pasted marker that no memory here carries: it may be another namespace's. */}
          {entries !== null && !failed && !emptyNamespace && markerMissing && !searching && (
            <ListState
              kind="empty"
              icon="search"
              title={`No memory in ${identity.namespace} carries this marker.`}
              description="It may be in another namespace you can read; switch namespace and paste the marker again."
            />
          )}
          {entries !== null && !failed && !emptyNamespace && endedUnknown && (
            <ListState
              kind="empty"
              icon="search"
              title="Ended memories need a newer server"
              description="This server cannot tell which session or branch memories ended. Try again after the upgrade."
            />
          )}
          {entries !== null &&
            !failed &&
            !emptyNamespace &&
            !hiddenProfiles &&
            !searchOnly &&
            !markerMissing &&
            !endedUnknown &&
            listed.length === 0 &&
            !searching &&
            !ranking &&
            !rankedError &&
            searchNotes.length === 0 &&
            filterRead &&
            !filterPending &&
            (showDeleted && !narrowed ? null : (
              <ListState
                kind="filtered"
                things="memories"
                filter={typedWords || undefined}
                onClear={() => {
                  // After clearFilters, which keeps the typed words: this row clears them too.
                  clearFilters();
                  setQuery("");
                }}
              />
            ))}
          {/* A search's partial answer does not say that nothing was deleted. */}
          {entries !== null &&
            !failed &&
            showDeleted &&
            listed.length === 0 &&
            !narrowed &&
            searchNotes.length === 0 &&
            filterRead && (
              <ListState
                kind="empty"
                icon="trash"
                title="No recently deleted memories"
                description={NONE_DELETED}
                action={{ label: "Show live memories", onClick: () => setStatus("live") }}
              />
            )}

          {truncated && (
            <p className="mb-3 text-xs text-text-muted">
              {listFilter.tags.length > 0 || listFilter.agent || statusServed
                ? "Showing the newest matches. Add a tag or a search word to narrow them."
                : `Showing the ${STATUS_ROWS[status] ?? `${filterNames.toLowerCase()} memories`} among the newest ones read.`}
            </p>
          )}
          {own.unread && (
            <p role="status" className="mb-3 text-xs text-text-muted">
              Your private notes could not be read just now.
            </p>
          )}
          {!searchActive && olderNotes && (
            <p className="mb-3 flex flex-wrap items-center gap-x-3 text-xs text-text-muted">
              Older private notes of yours are not in this list.
              <BusyButton
                type="empty"
                htmlType="button"
                busy={readingAllNotes}
                onClick={() => {
                  handOffFocus([]);
                  showAllNotes();
                }}
              >
                Show all your private notes
              </BusyButton>
            </p>
          )}
          {/* Where a page change takes the reader: a heading a screen reader announces. */}
          <h2 id="memories-list-top" tabIndex={-1} className="sr-only focus:not-sr-only focus:mb-2 focus:text-sm">
            Memories, page {page + 1}
          </h2>
          <div ref={listNav} className="space-y-6" aria-busy={refreshing || undefined}>
            {Array.from(byDay.entries()).map(([day, items]) => (
              <section key={day || "results"} aria-label={day ? undefined : "Search results"}>
                {day && <SectionHeading level={2} label={day} count={items.length} />}
                <div className={`space-y-2 ${day ? "mt-2" : ""}`}>
                  {items.map((e) => {
                    const rowId = rowIdOf(identity.namespace, e);
                    const isNew = newRows.has(rowId);
                    const isSelected = selected.has(rowId);
                    const deleted = isGone(e);
                    const beside = isBeside(identity.namespace, e);
                    // The open row is the one opened, not another row of its key.
                    const isActive =
                      inspectedKey === e.memory_key &&
                      (e.namespace || identity.namespace) === (inspectedScope?.namespace || identity.namespace) &&
                      (inspectedAgent === e.agent ||
                        (!inspectedScope?.exact && (!inspectedAgent || inspectedAgent === "*"))) &&
                      (inspectedOwner
                        ? inspectedOwner.user_id === (e.user_id || "-") &&
                          inspectedOwner.session_id === (e.session_id || "-")
                        : inspectedAgent !== "-" || !namesWriter(e));
                    return (
                      <ListRow
                        key={rowId}
                        data-card=""
                        // Back to this page focuses the card that had the focus.
                        data-focus-key={`memory:${rowId}`}
                        checked={isSelected}
                        active={isActive}
                        deleted={deleted}
                        className={isNew ? "animate-fade-in" : ""}
                        leading={
                          selectable &&
                          !beside &&
                          !e.memory_key.startsWith("chunk:") && (
                            <Checkbox
                              checked={isSelected}
                              onClick={(ev) => {
                                ev.stopPropagation();
                                toggleSelect(rowId, ev.shiftKey);
                              }}
                              aria-label={`Select ${e.memory_key}`}
                              className="list-row-control"
                            />
                          )
                        }
                      >
                        <MemoryCard
                          embedded
                          hasConflict={(searchActive || conflictsReadable) && e.status === "conflicted"}
                          identity={identity}
                          entry={e}
                          value={e.value !== undefined ? e.value : bulkValues.get(rowId)}
                          active={isActive}
                          onSelect={openCard}
                          readOnly={e.memory_key.startsWith("chunk:") ? PASSAGE_PREVIEW : undefined}
                          onTagClick={toggleTag}
                          activeTags={activeTags}
                          onStageClick={toggleUndecided}
                          stageActive={status === "undecided"}
                          meta={searchScores.get(rowId)}
                          aside={searchAsides.get(rowId)}
                        />
                        {deleted && (
                          <DeletedMemoryFooter
                            entry={e}
                            place={{ ...identity, namespace: e.namespace || identity.namespace }}
                            restoreReason={beside ? rowReason("memory.restore", e) : restoreReason}
                            restores={!repository}
                            docs={decisionDocs}
                            memoryId={decisionIds?.get(rowId)}
                            onRestored={bumpMemoriesVersion}
                          />
                        )}
                      </ListRow>
                    );
                  })}
                </div>
              </section>
            ))}
          </div>

          {/* A filtered list is paged here, so its page is the page asked for; a browsed one is
              read a page at a time, so the pager pages from the rows' page. */}
          {!searchActive && !showDeleted && !searchOnly && !failed && entries !== null && (
            <ListPager
              label="Memories pages"
              page={!listFiltered && browsedCurrent ? entriesAt.page : page}
              busy={refreshing}
              resetKey={String(pagedFor.scope)}
              pageSize={pageSize}
              shown={(listFiltered && filterRead) || (!listFiltered && browsedCurrent) ? pageRows : 0}
              total={listFiltered ? (filterRead ? listTotal : undefined) : browsedTotal}
              // A tag, agent or server-filtered status read the server cut short holds its newest
              // matches, not every one. Verified is kept among the rows read, which the note under
              // the toolbar says.
              capped={
                truncated &&
                ((listFilter.status === "live" && (listFilter.tags.length > 0 || listFilter.agent !== "")) ||
                  statusServed)
              }
              onPage={setPage}
              onPageSize={(n) => {
                setPageSize(n);
                setPage(0);
              }}
              topId="memories-list-top"
            />
          )}
        </>
      )}
    </PageContainer>
  );
}
