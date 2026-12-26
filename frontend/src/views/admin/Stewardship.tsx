import { lazy, Suspense, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Dropdown } from "@clickhouse/click-ui/Dropdown";
import { MenuChoice } from "../../components/MenuChoice";
import { MenuTrigger } from "../../components/ui/Menu";
import { Table, type TableRowType } from "@clickhouse/click-ui/Table";
import {
  assignStewardship,
  listStewardship,
  type ItemTarget,
  type StewardTarget,
  type StewardshipItem,
  type StewardshipList,
} from "../../api/stewardship";
import { NamespaceReminderInbox } from "../../flows/NamespaceReminderInbox";
import { ReviewHistory, StewardshipReviewDialog } from "../../flows/StewardshipReviewDialog";
import { AgentBadge } from "../../components/AgentBadge";
import { confirmAction } from "../../components/ConfirmDialog";
import { RewrittenSinceMark } from "../../components/RewrittenSinceMark";
import { TableSkeleton } from "../../components/Skeleton";
import { toast, toastError } from "../../components/Toast";
import { Chip, TipTarget, Unavailable } from "../../components/ui";
import { focusInMain, ListState } from "../../components/ui/ListState";
import { queueReadSignal } from "./queueReadSignal";
import { ReviewItemLinks } from "./ReviewItemLinks";
import { ListTime } from "../../components/ui/ListTime";
import { RowMenu } from "../../components/ui/RowMenu";
import { docsCount, docsText } from "../../lib/docsText";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { isSingleUser } from "../../api";
import { reviewDecided, setViewParam, STEWARDSHIP_ITEM_KEYS, useIdentity, useStore } from "../../lib/state";
import {
  ABSENT,
  DOCUMENT_UNAVAILABLE_WHY,
  FILTER_STATES,
  memoryReviewIssue,
  NEEDS_PERSON,
  problemLabel,
  resultLabel,
  reviewGroups,
  reviewWriter,
  STEWARDSHIP_LIMIT,
  stateLabel,
  stateTone,
  stewardName,
  UNAVAILABLE_WHY,
} from "../../lib/stewardship";
import { PHONE_QUERY, useMedia } from "../../lib/useMedia";
import { useOpReason } from "../../lib/useOpReason";
import { useRowNav } from "../../lib/useRowNav";
import { useUrlParam } from "../../lib/useUrlParam";
import { MORE_SHOWN, useShowMore } from "../../lib/useShowMore";

// The item dialog opens on a click: its chunk loads on the first open, here and in the
// memory drawer. The review dialog is part of this tab's own chunk: only the tab opens it.
const StewardshipDialog = lazy(() =>
  import("../../flows/StewardshipDialog").then((m) => ({ default: m.StewardshipDialog })),
);
const ReviewItemPicker = lazy(() =>
  import("../../flows/ReviewItemPicker").then((m) => ({ default: m.ReviewItemPicker })),
);

const HEADERS = [
  { label: "Item" },
  { label: "Review owner" },
  { label: "State" },
  { label: "Last review" },
  { label: "Next review" },
  { label: "Problems" },
  { label: <span className="sr-only">Actions</span>, width: "56px" },
];

const PHONE_HEADERS = [{ label: "Item and review" }, HEADERS[6]];

// Keep the item, review and history in the same cell so a phone needs no horizontal scroll.
function reviewCells(phone: boolean, item: StewardshipItem, cells: TableRowType["items"]): TableRowType["items"] {
  if (!phone) return cells;
  const [target, owner, state, last, next, problem, menu] = cells;
  return [
    {
      overflowMode: "wrap",
      label: (
        <div className="flex min-w-0 flex-col gap-2 py-1 text-sm wrap-anywhere">
          {target.label}
          {item.state && item.state !== "missing" && state.label}
          {item.problem && problem.label}
          {item.state !== "missing" && (
            <div>
              <div className="text-xs text-text-muted">Next review</div>
              {next.label}
            </div>
          )}
          <div>
            <div className="text-xs text-text-muted">Review owner</div>
            {owner.label}
          </div>
          <div>
            <div className="text-xs text-text-muted">Last review</div>
            {last.label}
          </div>
        </div>
      ),
    },
    menu,
  ];
}

function ownerLabel(id: string | null) {
  return id === null ? "All owners" : id ? stewardName(id) : "No owner";
}

function OwnerChoices({
  owners,
  current,
  choose,
}: {
  owners: ReadonlySet<string>;
  current: string | null;
  choose: (id: string | null) => void;
}) {
  // Keep the focused choice through a refresh. The menu mounts again
  // with the latest owners each time it opens.
  const [choices] = useState(() => [null, ...[...owners].sort()]);
  return choices.map((id) => (
    <MenuChoice key={id === null ? "all" : `owner:${id}`} radio checked={current === id} onSelect={() => choose(id)}>
      <span className="min-w-0 whitespace-normal wrap-anywhere">{ownerLabel(id)}</span>
    </MenuChoice>
  ));
}

// One empty list for every render before the first answer.
const NONE: StewardshipItem[] = [];

// A memory key and a document address can be spelled alike: the kind is part of the key.
const rowKey = (i: StewardshipItem) => targetKey(targetOf(i));
const isDocument = (i: StewardshipItem) => i.target_kind === "document";
/** What an item is, in a sentence about it. */
const noun = (i: StewardshipItem) => (isDocument(i) ? "document" : "memory");
const ROW_ACTIONS = [
  "[data-row-open]",
  "[data-review]",
  "[data-history]",
  '[aria-haspopup="menu"]',
  "[data-review-state] button",
  '[role="note"]',
];
const ROWS = {
  key: rowKey,
  rows: (box: HTMLDivElement | null): Array<[string, HTMLElement]> =>
    [...(box?.querySelectorAll<HTMLElement>("[data-row-open]") ?? [])].map((el) => [el.dataset.key ?? "", el]),
};

const targetOf = (i: StewardshipItem): ItemTarget =>
  isDocument(i)
    ? { kind: "document", uri: i.target_key }
    : { kind: "memory", key: i.target_key, agent: i.agent ?? "-" };
/** One dialog per target: a draft never carries over to another item. Two memories of one
 *  key differ by their agent. */
function targetKey(t: StewardTarget): string {
  if (t.kind === "namespace") return "namespace";
  return JSON.stringify(t.kind === "memory" ? [t.kind, t.agent, t.key] : [t.kind, t.uri]);
}

const NONE_YET = <span className="text-text-muted">—</span>;

const GONE = "That item is not under stewardship any more.";

const COUNT_LABELS: Record<string, string> = {
  missing: "unavailable",
  never_reviewed: "unreviewed",
  correction_requested: "awaiting correction",
  needs_evidence: "awaiting evidence",
  unassigned: "without an owner",
  steward_no_grant: "where the owner lacks write access",
  steward_revoked: "with a revoked owner account",
  group_inactive: "with an inactive group",
};

/** The counts over every item of the namespace, whatever the filters: the total, then each
 *  state and each problem that holds an item, then the items nobody can act on. */
function countsLine(list: StewardshipList): string {
  const counts = list.counts ?? {};
  const nobody = counts.nobody_to_act ?? 0;
  const parts = [
    ...Object.entries(counts.by_state ?? {}).map(
      ([state, n]) => `${fmtInt(n)} ${COUNT_LABELS[state] ?? stateLabel(state).toLowerCase()}`,
    ),
    ...Object.entries(counts.by_problem ?? {}).map(
      ([problem, n]) => `${fmtInt(n)} ${COUNT_LABELS[problem] ?? problemLabel(problem).toLowerCase()}`,
    ),
    ...(nobody > 0 ? [`${fmtInt(nobody)} without an owner who can act`] : []),
  ];
  const total = counts.total ?? 0;
  const lead = `${fmtInt(total)} ${total === 1 ? "item" : "items"} tracked for review`;
  return parts.length ? `${lead}. ${parts.join(" · ")}` : lead;
}

/**
 * Stewardship: who answers for each shared memory and each document of the namespace, as a
 * register. Each row is an item (a memory by its key, a document by its address), its
 * steward, whether its review is current, its last and next review and what keeps the
 * steward from acting. A document whose text was stored again since its review under the
 * same content hash carries a mark beside its state, with a link to the document.
 * A signed-in writer can review an item from its row. An admin can start tracking
 * an item here or from the item itself, change its owner, stop tracking it and
 * name a backup owner. Every other role sees the rows, and each control says the
 * role it needs. Under the backup owner, the weekly reminder's inbox is named
 * (`NamespaceReminderInbox`, which makes its own two reads).
 *
 * It reads when the tab opens, for a role that reaches the list, and again when a filter
 * changes (except the local owner filter) or the memory drawer over it writes. A deployment
 * that does not serve stewardship says so in one line.
 *
 * An address that names an item (`STEWARDSHIP_ITEM_KEYS`) draws that item first, marked as selected,
 * and gives its link the focus; when the whole list (no filter, not cut) does not hold it, a line
 * says so over the list.
 */
export function StewardshipPanel() {
  const identity = useIdentity();
  const inspectedMemoryKey = useStore((s) => s.inspectedMemoryKey);
  // Bumped by every write the memory drawer makes, an assignment among them: the register
  // is read again.
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  const listReason = useOpReason("stewardship.list", identity.namespace);
  const assignReason = useOpReason("stewardship.assign", identity.namespace);
  const reviewRole = useOpReason("stewardship.review", identity.namespace);
  // A review is a person's: the server refuses a service account, and with sign-in off a
  // call carries no principal, except the single user's on a server only this machine reaches.
  const noPerson = useStore(
    (s) => (s.whoami?.authenticated === false && !isSingleUser()) || s.whoami?.is_service_account === true,
  );
  const reviewReason = (item: StewardshipItem) =>
    reviewRole ?? (noPerson ? NEEDS_PERSON : isDocument(item) ? null : memoryReviewIssue(item.target_key, item.agent));
  const [owner, setOwner] = useState<string | null>(null);
  const ownerStatus = useId();
  const ownerFilter = useRef<HTMLDivElement>(null);
  // Focus events include the menu in its portal. Losing the last schedule
  // removes the filters, so the menu can no longer return to its button.
  const focusedFilter = useRef<Element | null>(null);
  const attachFilters = useCallback((bar: HTMLDivElement | null) => {
    if (bar) return;
    if (focusedFilter.current === document.activeElement) focusInMain(null);
    focusedFilter.current = null;
  }, []);
  const beforeRefresh = useRef<Element | null>(null);
  const [mine, setMine] = useState(false);
  const [problemsOnly, setProblemsOnly] = useState(false);
  // The states listed; none lists every state.
  const [states, setStates] = useState<string[]>([]);
  const narrowed = mine || problemsOnly || states.length > 0;
  const [list, setList] = useState<(StewardshipList & { narrowed: boolean }) | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  // The read asked for and the one the rows answer: a filter change keeps the rows, busy.
  const asked = `${mine}/${problemsOnly}/${states.join()}/${reload}/${memoriesVersion}`;
  const [answered, setAnswered] = useState<string | null>(null);
  const [editing, setEditing] = useState<StewardTarget | null>(null);
  const [adding, setAdding] = useState(false);
  const [history, setHistory] = useState<ItemTarget | null>(null);
  const [reviewing, setReviewing] = useState<ItemTarget | null>(null);
  const scope = { org: identity.org, namespace: identity.namespace };

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      if (listReason) {
        // What is held may be another role's answer.
        setList(null);
        return;
      }
      listStewardship(scope, { mine, problemsOnly, states, limit: STEWARDSHIP_LIMIT, signal: queueReadSignal(signal) })
        .then((r) => {
          if (!live()) return;
          const active = document.activeElement;
          beforeRefresh.current = box.current?.contains(active) ? active : null;
          setList({ ...r, narrowed });
        })
        .catch((e: unknown) => live() && setError(e))
        .finally(() => live() && setAnswered(asked));
    },
    [identity.org, identity.namespace, mine, problemsOnly, states.join(), reload, memoriesVersion, listReason],
  );

  const available = list?.items ?? NONE;
  const listed = useMemo(
    () => (owner === null ? available : available.filter((item) => (item.steward ?? "") === owner)),
    [available, owner],
  );
  const namedKind = useUrlParam(STEWARDSHIP_ITEM_KEYS[0]);
  const namedKey = useUrlParam(STEWARDSHIP_ITEM_KEYS[1]);
  const namedAgent = useUrlParam(STEWARDSHIP_ITEM_KEYS[2]) ?? "-";
  const named = namedKind !== null && namedKey !== null;
  const selected = named
    ? (listed.find(
        (i) =>
          i.target_kind === namedKind &&
          i.target_key === namedKey &&
          (isDocument(i) || (i.agent ?? "-") === namedAgent),
      ) ?? null)
    : null;
  const selectedKey = selected ? rowKey(selected) : null;
  // The item the address names leads, whatever the list's order.
  const items = useMemo(
    () => (selected ? [selected, ...listed.filter((i) => i !== selected)] : listed),
    [listed, selected],
  );
  const {
    shown,
    list: box,
    moreLabel,
    showMore,
  } = useShowMore<StewardshipItem, HTMLDivElement>(items, MORE_SHOWN, ROWS);
  // The dialog returns focus to its row. A new owner can take that row out of the list.
  useLayoutEffect(() => {
    const previous = beforeRefresh.current;
    beforeRefresh.current = null;
    if (previous && !previous.isConnected && document.activeElement === document.body) {
      focusInMain(ownerFilter.current?.querySelector("button") ?? null);
    }
  }, [list]);
  // Keep the existing cells until we know which control has focus. Zooming
  // can replace all of them, and the same key can occur under several writers.
  const small = useMedia(PHONE_QUERY);
  const [phone, setPhone] = useState(small);
  useLayoutEffect(() => {
    const active = document.activeElement;
    setPhone(small);
    if (!active || !box.current?.contains(active)) return;
    const key = active.closest("tr")?.querySelector<HTMLElement>("[data-row-open]")?.dataset.key;
    const selector = ROW_ACTIONS.find((s) => active.matches(s));
    if (!key || !selector) return;
    // A tooltip may open on focus. Let the table finish rendering first.
    const frame = requestAnimationFrame(() => {
      if (active.isConnected || document.activeElement !== document.body) return;
      const open = ROWS.rows(box.current).find(([id]) => id === key)?.[1];
      open?.closest("tr")?.querySelector<HTMLElement>(selector)?.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [small, box]);
  // Focus once per address. Filtering the named row out and back in
  // must leave the focus on the control the reviewer is using.
  const address = named ? JSON.stringify([identity.org, identity.namespace, namedKind, namedKey, namedAgent]) : null;
  const focused = useRef<string | null>(null);
  useEffect(() => {
    if (address === focused.current) return;
    focused.current = null;
    if (selectedKey === null) return;
    focused.current = address;
    ROWS.rows(box.current)
      .find(([key]) => key === selectedKey)?.[1]
      .focus();
  }, [address, selectedKey, box]);
  // The keys are one tab stop, as every row list (lib/useRowNav).
  const nav = useRowNav({
    enabled:
      !adding && !inspectedMemoryKey && editing === null && history === null && reviewing === null && shown.length > 0,
  });

  if (listReason) return <p className="m-0 text-sm text-text-muted">{listReason}</p>;
  if (error)
    return isOpAbsent(error) ? (
      <p className="m-0 text-sm text-text-muted">{ABSENT}</p>
    ) : (
      <ListState kind="error" things="stewardship" error={error} onRetry={() => setReload((n) => n + 1)} />
    );
  if (list === null) return <TableSkeleton label="Loading stewardship" />;

  const change = async (item: StewardshipItem, to: { steward?: string; review_every_days?: number }, done: string) => {
    try {
      await assignStewardship(scope, targetOf(item), to);
      toast(done, "ok");
      setReload((n) => n + 1);
    } catch (e) {
      toastError(`Couldn't change stewardship of ${item.target_key}`, e);
    }
  };
  const end = async (item: StewardshipItem) => {
    const sure = await confirmAction({
      title: `Stop tracking reviews of ${item.target_key}?`,
      message: `The ${noun(item)} stays as it is. It leaves this list, and its owner and review interval are removed.`,
      confirmLabel: "Stop tracking reviews",
      danger: true,
    });
    // Both fields: an interval of 0 alone keeps the stored steward on the ended item.
    if (sure)
      await change(item, { steward: "", review_every_days: 0 }, `Stopped tracking reviews for ${item.target_key}`);
  };
  const filtered = narrowed || owner !== null;
  const refreshing = answered !== asked;
  const groups = { known: reviewGroups(available), complete: !narrowed && !list.truncated && !refreshing };
  const owners = new Set(available.map((item) => item.steward ?? ""));
  if (owner !== null) owners.add(owner);
  // A filter or a cut list may hide the item: only the whole list says that it is gone.
  const gone = named && !selected && !filtered && !list.truncated && !refreshing;
  const toggleState = (state: string) =>
    setStates((on) => (on.includes(state) ? on.filter((s) => s !== state) : [...on, state]));
  const fallback = list.fallback_steward ?? "";
  // Keep the empty list actions during a refresh. A filtered answer cannot establish that the whole list is empty.
  const empty = !list.narrowed && !filtered && items.length === 0;
  const showSavedItem = (target: ItemTarget, changed: boolean) => {
    // A filter or a link to a different item could hide the first review.
    setOwner(null);
    setMine(false);
    setProblemsOnly(false);
    setStates([]);
    setViewParam(STEWARDSHIP_ITEM_KEYS[0], target.kind);
    setViewParam(STEWARDSHIP_ITEM_KEYS[1], target.kind === "memory" ? target.key : target.uri);
    setViewParam(STEWARDSHIP_ITEM_KEYS[2], target.kind === "memory" ? target.agent : null);
    setReload((n) => n + 1);
    if (changed) reviewDecided();
  };

  const add = (
    <Unavailable reason={assignReason}>
      <Button type="primary" htmlType="button" onClick={() => setAdding(true)}>
        Add for review
      </Button>
    </Unavailable>
  );
  return (
    <div className="flex flex-col gap-3">
      {empty ? (
        <ListState
          kind="empty"
          icon="users"
          title={fallback ? "No items assigned for review" : "No review owners yet"}
          actions={
            <>
              {add}
              {!assignReason && <ReviewItemLinks />}
            </>
          }
          description={
            assignReason
              ? "A namespace admin adds a shared memory or document and sets a review interval. The first review is due immediately."
              : "Choose a shared memory or document, a review owner and an interval. The first review is due immediately. A backup owner alone does not add items here."
          }
        />
      ) : (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="text-sm">
            <p className="m-0">{countsLine(list)}</p>
            <p className="m-0 text-text-muted">
              The first review is due immediately. Confirmation starts the interval. An edit calls for another review.
            </p>
          </div>
          {add}
        </div>
      )}
      <div className="flex flex-wrap items-start gap-x-6 gap-y-2">
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <span>Backup owner: {fallback ? stewardName(fallback) : "none"}</span>
          {list.fallback_problem && <Badge text={problemLabel(list.fallback_problem)} state="warning" size="sm" />}
          <Unavailable reason={assignReason}>
            <Button type="secondary" htmlType="button" onClick={() => setEditing({ kind: "namespace" })}>
              Change
            </Button>
          </Unavailable>
        </div>
        <NamespaceReminderInbox org={identity.org} namespace={identity.namespace} phone={phone} />
      </div>
      {!empty && (
        <div
          ref={attachFilters}
          onFocusCapture={(event) => {
            focusedFilter.current = event.target;
          }}
          className="flex flex-wrap items-center gap-2"
        >
          <div ref={ownerFilter} className="min-w-0 max-w-full sm:max-w-xs">
            <div className="mb-1 text-sm text-text-muted">Review owner</div>
            <Dropdown modal={false}>
              <MenuTrigger>
                <Button
                  type="secondary"
                  htmlType="button"
                  iconRight="chevron-down"
                  className="max-w-full"
                  aria-label="Filter by review owner"
                  aria-describedby={!refreshing && list.truncated ? `${ownerStatus} ${ownerStatus}-limit` : ownerStatus}
                >
                  <span className="truncate">{ownerLabel(owner)}</span>
                </Button>
              </MenuTrigger>
              <Dropdown.Content
                align="start"
                aria-label="Review owner"
                aria-labelledby={undefined}
                className="max-h-[min(20rem,var(--radix-dropdown-menu-content-available-height))] max-w-[calc(100vw-2rem)] overflow-y-auto"
              >
                <OwnerChoices
                  owners={owners}
                  current={owner}
                  choose={(id) => {
                    setOwner(id);
                    setMine(false);
                  }}
                />
              </Dropdown.Content>
            </Dropdown>
          </div>
          <Chip
            label="Mine"
            selected={mine}
            onClick={() => {
              setOwner(null);
              setMine((v) => !v);
            }}
          />
          <Chip label="Problems only" selected={problemsOnly} onClick={() => setProblemsOnly((v) => !v)} />
          {/* biome-ignore lint/a11y/useSemanticElements: a fieldset draws a frame the filter row has none of */}
          <span role="group" aria-label="State" className="flex flex-wrap items-center gap-2">
            {FILTER_STATES.map((state) => (
              <Chip
                key={state}
                label={stateLabel(state)}
                selected={states.includes(state)}
                onClick={() => toggleState(state)}
              />
            ))}
          </span>
        </div>
      )}
      {!refreshing && list.truncated && (
        <p id={`${ownerStatus}-limit`} className="m-0 text-xs text-text-muted">
          <span>The first {fmtInt(STEWARDSHIP_LIMIT)} are listed.</span> The owner filter checks only these items.
          Choose a review state to narrow the list.
        </p>
      )}
      {refreshing ? (
        <p id={ownerStatus} className="m-0 wrap-anywhere text-sm text-text-muted" role="status">
          {owner === null
            ? "Updating reviews…"
            : owner
              ? `Updating reviews for ${stewardName(owner)}…`
              : "Updating reviews without an owner…"}
        </p>
      ) : owner === null ? (
        <span id={ownerStatus} className="sr-only">
          All owners
        </span>
      ) : (
        <p id={ownerStatus} className="m-0 wrap-anywhere text-sm text-text-muted" role="status">
          Showing {fmtInt(items.length)} {items.length === 1 ? "item" : "items"}{" "}
          {owner ? `assigned to ${stewardName(owner)}` : "without an owner"}.
        </p>
      )}
      {mine && (
        <p className="m-0 text-sm text-text-muted">
          Mine shows items assigned to you directly or as the backup owner. Group membership alone doesn’t add items
          here.
        </p>
      )}
      {gone && (
        <p className="m-0 text-sm text-text-muted" role="status">
          {GONE}
        </p>
      )}
      {!refreshing && items.length === 0 && filtered ? (
        <ListState
          kind="filtered"
          things="items"
          onClear={() => {
            setOwner(null);
            setMine(false);
            setProblemsOnly(false);
            setStates([]);
          }}
        />
      ) : items.length === 0 ? null : (
        <>
          <div ref={nav}>
            <div ref={box}>
              <Table
                aria-label="Owners & review dates"
                aria-busy={refreshing || undefined}
                size="sm"
                headers={phone ? PHONE_HEADERS : HEADERS}
                rows={shown.map((item) => ({
                  id: rowKey(item),
                  "aria-current": item === selected ? ("true" as const) : undefined,
                  items: reviewCells(phone, item, [
                    {
                      label: (
                        <div className="flex min-w-0 flex-wrap items-center gap-2">
                          <Link
                            component="button"
                            type="button"
                            data-row-open=""
                            data-key={rowKey(item)}
                            size="sm"
                            weight="mono"
                            className="min-w-0 max-w-full truncate text-left"
                            onClick={() => setEditing(targetOf(item))}
                          >
                            {item.target_key}
                          </Link>
                          {item === selected && <Badge text="Selected" state="neutral" size="sm" />}
                          <Badge text={isDocument(item) ? "Document" : "Memory"} state="neutral" size="sm" />
                          {!!item.open_marks && (
                            <Badge
                              text={docsText("ui.stewardship.open_marks", { n: fmtInt(item.open_marks) })}
                              state="neutral"
                              size="sm"
                            />
                          )}
                          {(item.open_drafts ?? 0) > 0 && (
                            <Badge
                              text={docsCount("ui.review.stewardship_drafts", item.open_drafts ?? 0)}
                              state="warning"
                              size="sm"
                            />
                          )}
                          {!!item.agent && item.agent !== "-" && <AgentBadge agent={item.agent} />}
                          {!isDocument(item) && (item.agent === "" || item.agent === "-") && (
                            <Badge
                              text={item.agent === "-" ? "Default writer" : "Unnamed writer"}
                              state="neutral"
                              size="sm"
                            />
                          )}
                          {item.state === "missing" && (
                            <TipTarget tip={isDocument(item) ? DOCUMENT_UNAVAILABLE_WHY : UNAVAILABLE_WHY}>
                              <Badge text={stateLabel("missing")} state="neutral" size="sm" />
                            </TipTarget>
                          )}
                        </div>
                      ),
                      overflowMode: "wrap",
                    },
                    {
                      label: (
                        <div className="min-w-0">
                          <div className="break-all">
                            {item.steward ? stewardName(item.steward) : <span className="text-text-muted">—</span>}
                          </div>
                          {item.steward?.startsWith("group:") ? (
                            <div className="break-words text-xs text-text-muted">
                              {item.responsible
                                ? `Only ${stewardName(item.responsible)} sees this under Mine.`
                                : "No one sees this under Mine."}
                            </div>
                          ) : (
                            !!item.responsible &&
                            item.responsible !== item.steward && (
                              <div className="text-xs text-text-muted">falls to {stewardName(item.responsible)}</div>
                            )
                          )}
                        </div>
                      ),
                      overflowMode: "wrap",
                    },
                    {
                      label:
                        item.state && item.state !== "missing" ? (
                          <div data-review-state="" className="flex min-w-0 flex-wrap items-center gap-2">
                            <Badge text={stateLabel(item.state)} state={stateTone(item.state)} size="sm" />
                            {item.rewritten_since_review && <RewrittenSinceMark uri={item.target_key} />}
                          </div>
                        ) : (
                          NONE_YET
                        ),
                      overflowMode: "wrap",
                    },
                    {
                      label: (
                        <div>
                          {" "}
                          {item.last_review ? (
                            <div className="min-w-0">
                              <div>
                                {resultLabel(item.last_review.result)},{" "}
                                <ListTime time={item.last_review.reviewed_at} quiet />
                              </div>
                              <div className="break-all text-xs text-text-muted">
                                by {stewardName(item.last_review.reviewed_by.replace(/^(human|process):/, ""))}
                              </div>
                            </div>
                          ) : (
                            <div>None yet</div>
                          )}
                          <Link
                            component="button"
                            type="button"
                            data-history=""
                            onClick={() => setHistory(targetOf(item))}
                          >
                            Review history
                          </Link>
                        </div>
                      ),
                      overflowMode: "wrap",
                    },
                    {
                      label: (
                        <div className="flex flex-col items-start gap-1">
                          {item.next_review_at ? (
                            <ListTime time={item.next_review_at} quiet />
                          ) : item.state === "never_reviewed" && (item.review_every_days ?? 0) > 0 ? (
                            <span>First review due</span>
                          ) : (
                            NONE_YET
                          )}
                          {item.state !== "missing" && (
                            <Unavailable reason={reviewReason(item)}>
                              <Button
                                type="secondary"
                                htmlType="button"
                                data-review=""
                                aria-label={`Review ${noun(item)} ${item.target_key}${!isDocument(item) ? ` by ${reviewWriter(item.agent ?? "-")}` : ""}`}
                                onClick={() => setReviewing(targetOf(item))}
                              >
                                Review
                              </Button>
                            </Unavailable>
                          )}
                        </div>
                      ),
                      overflowMode: "wrap",
                    },
                    {
                      label: item.problem ? (
                        <Badge text={problemLabel(item.problem)} state="warning" size="sm" />
                      ) : (
                        <span className="text-text-muted">—</span>
                      ),
                    },
                    {
                      label: (
                        <RowMenu
                          name={item.target_key}
                          items={[
                            // An unavailable item has no content to read.
                            ...(item.state === "missing"
                              ? []
                              : [
                                  {
                                    label: "Review…",
                                    reason: reviewReason(item),
                                    onSelect: () => setReviewing(targetOf(item)),
                                  },
                                ]),
                            {
                              label: "Change owner…",
                              reason: assignReason,
                              onSelect: () => setEditing(targetOf(item)),
                            },
                            ...(item.steward
                              ? [
                                  {
                                    label: "Remove owner",
                                    reason: assignReason,
                                    onSelect: () =>
                                      void change(item, { steward: "" }, `Removed the steward of ${item.target_key}`),
                                  },
                                ]
                              : []),
                            {
                              label: "Stop tracking reviews",
                              danger: true,
                              reason: assignReason,
                              onSelect: () => void end(item),
                            },
                          ]}
                        />
                      ),
                    },
                  ]),
                }))}
              />
            </div>
          </div>
          {moreLabel && (
            <Button type="secondary" htmlType="button" onClick={showMore}>
              {moreLabel}
            </Button>
          )}
        </>
      )}
      {history && (
        <ReviewHistory
          key={targetKey(history)}
          org={identity.org}
          namespace={identity.namespace}
          target={history}
          onClose={() => setHistory(null)}
        />
      )}
      {reviewing && (
        <StewardshipReviewDialog
          key={targetKey(reviewing)}
          org={identity.org}
          namespace={identity.namespace}
          target={reviewing}
          onClose={() => setReviewing(null)}
          onReviewed={() => {
            setReload((n) => n + 1);
            // An overdue review is a worklist kind: the counts are read again.
            reviewDecided();
          }}
        />
      )}
      {adding && !assignReason && (
        <Suspense fallback={null}>
          <ReviewItemPicker
            groups={groups}
            key={identity.namespace}
            identity={identity}
            onClose={() => setAdding(false)}
            onSaved={showSavedItem}
          />
        </Suspense>
      )}
      {editing && (
        <Suspense fallback={null}>
          <StewardshipDialog
            groups={groups}
            key={targetKey(editing)}
            org={identity.org}
            namespace={identity.namespace}
            target={editing}
            onClose={() => setEditing(null)}
            onChanged={() => setReload((n) => n + 1)}
          />
        </Suspense>
      )}
    </div>
  );
}
