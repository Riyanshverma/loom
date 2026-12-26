import { useCallback, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { ApiError, type DecisionQuote } from "../../api";
import { listReviewQueue, type QueueQuote, type QueueRow, type ReviewQueueFilters } from "../../api/reviewQueue";
import {
  CheckFlagChips,
  ConfirmationLabel,
  OriginBadge,
  QuoteWords,
  SaidBy,
  useQuoteIds,
} from "../../components/DecisionTrust";
import { DecisionReviewActions } from "../../components/DecisionReviewActions";
import { TableSkeleton } from "../../components/Skeleton";
import { Chip } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { type FlagSpan, flagSpans } from "../../lib/checkFlags";
import { listTimeTitle, SENSITIVE_LABEL, utcDate } from "../../lib/format";
import { actorName } from "../../lib/grantSubject";
import { useAbortableEffect } from "../../lib/hooks";
import { setViewParam, useIdentity, useStore } from "../../lib/state";
import { useUrlParam } from "../../lib/useUrlParam";

// The Review queue's Meetings and chat tab: the decisions of meetings and threads that wait for
// a person (decision.review_queue), newest meeting or conversation first, and in the Marked
// wrong view the decisions whose mark stands. Every filter is the server's: the list is never
// filtered here, so a page, its count and its cursor agree.

const PAGE = 20;
/** The default window, in days: the server's. */
export const WINDOW_DAYS = 30;

type View = "waiting" | "marked";
type Origin = "all" | "meeting" | "chat";

const VIEWS: { value: View; label: string }[] = [
  { value: "waiting", label: "Waiting" },
  { value: "marked", label: "Marked wrong" },
];
const ORIGINS: { value: Origin; label: string }[] = [
  { value: "all", label: "All" },
  { value: "meeting", label: "Meetings" },
  { value: "chat", label: "Slack" },
];

/** What the origin control picks the words of each empty state and chip by. */
const WORDS: Record<Origin, { mine: string; noneMine: string; none: string; noneMarked: string }> = {
  all: {
    mine: "From conversations I was in",
    noneMine: "Nothing from conversations you were in.",
    none: "No decisions of meetings or threads wait for review.",
    noneMarked: "No decision is marked wrong.",
  },
  meeting: {
    mine: "From meetings I attended",
    noneMine: "Nothing from meetings you attended.",
    none: "No meeting decisions wait for review.",
    noneMarked: "No meeting decision is marked wrong.",
  },
  chat: {
    mine: "From Slack conversations I was in",
    noneMine: "Nothing from Slack conversations you were in.",
    none: "No Slack decisions wait for review.",
    noneMarked: "No Slack decision is marked wrong.",
  },
};
export const MARKED_CAPTION =
  "Decisions marked wrong in a review, newest mark first, from meetings, chat, email and issue threads, documents and recorded decisions.";
export const ACTIONS_UNREAD =
  "Couldn't check which reviews you may make on some of these decisions. Reload to try again.";
const ACTIONS_UNREAD_NOTES = ["decision_trust: item_facts_unread", "decision_trust: roles_unread"];
const OLDER_CHIP = `Include older than ${WINDOW_DAYS} days`;

interface Listed {
  rows: QueueRow[];
  cursor: string;
  olderTotal: number;
  total: number;
  degraded: string[];
}

export const MEETINGS_UNAVAILABLE = "Available once every Loom replica runs this version.";

/** The Meetings and chat tab: its count read first (`limit: 1`, default filters), then the
 *  list, and the count read again after each review. A fleet mid-upgrade (503 OVERLOADED)
 *  shows the tab closed; another failed count opens the list with none. `marked` opens it
 *  on the decisions marked wrong, as Browse does while nothing waits. */
export function DiscussionReviewTab({ marked, onReviewed }: { marked?: boolean; onReviewed?: () => void }) {
  const identity = useIdentity();
  const [reviews, setReviews] = useState(0);
  const [probe, setProbe] = useState<{ total: number; participant_items: number } | "unavailable" | null>(null);
  useAbortableEffect(
    (signal, live) => {
      listReviewQueue(identity, { limit: 1 }, { signal })
        .then((p) => {
          if (live()) setProbe({ total: p.total, participant_items: p.participant_items });
        })
        .catch((e) => {
          const unavailable = e instanceof ApiError && e.status === 503 && e.code === "OVERLOADED";
          if (live()) setProbe(unavailable ? "unavailable" : { total: 0, participant_items: 0 });
        });
    },
    [identity.org, identity.namespace, reviews],
  );
  if (probe === "unavailable") return <p className="m-0 text-sm text-text-muted">{MEETINGS_UNAVAILABLE}</p>;
  if (probe === null) return <TableSkeleton label="Loading decisions" />;
  return (
    <DiscussionReviewPanel
      probe={probe}
      marked={marked}
      onReviewed={() => {
        setReviews((n) => n + 1);
        onReviewed?.();
      }}
    />
  );
}

/** The Meetings and chat tab's list. `probe` is the tab's count: its participant count
 *  turns the participant filter on, and "N others wait" is its total less that count.
 *  `onReviewed` follows each review made here, so the count is read again. */
export function DiscussionReviewPanel({
  probe,
  marked: openMarked = false,
  onReviewed,
}: {
  probe: { total: number; participant_items: number };
  marked?: boolean;
  onReviewed?: () => void;
}) {
  const identity = useIdentity();
  const sourceUri = useUrlParam("source_uri") ?? "";
  const memoryKey = useUrlParam("key") ?? "";
  const [view, setView] = useState<View>(openMarked ? "marked" : "waiting");
  const [origin, setOrigin] = useState<Origin>("all");
  const [mine, setMine] = useState(probe.participant_items > 0);
  const [withFlags, setWithFlags] = useState(false);
  const [needsEvidence, setNeedsEvidence] = useState(false);
  const [older, setOlder] = useState(false);
  const [listed, setListed] = useState<Listed | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [more, setMore] = useState(false);
  // Bumped by each list read: a later page read for an earlier list is dropped.
  const generation = useRef(0);
  const marked = view === "marked";
  // One item or one decision, from a link: every date, so it is there whatever its date.
  const pinned = sourceUri !== "" || memoryKey !== "";
  // A pin is the address, rewritten in place, which draws nothing: its change draws the tab.
  const [, setPins] = useState(0);
  const pin = (uri: string | null, key: string | null) => {
    setViewParam("source_uri", uri);
    setViewParam("key", key);
    setPins((n) => n + 1);
  };

  const filters = useCallback(
    (): ReviewQueueFilters => ({
      origin: origin === "all" ? undefined : origin,
      markedWrong: marked || undefined,
      memoryKey: memoryKey || undefined,
      ...(marked
        ? {}
        : {
            participantMine: mine && !pinned,
            hasCheckFlags: withFlags || undefined,
            needsEvidence: needsEvidence || undefined,
            sourceUri: sourceUri || undefined,
            windowDays: older || pinned ? 0 : undefined,
          }),
      limit: PAGE,
    }),
    [origin, marked, memoryKey, mine, pinned, withFlags, needsEvidence, sourceUri, older],
  );

  useAbortableEffect(
    (signal, live) => {
      generation.current += 1;
      setListed(null);
      setError(null);
      setMore(false);
      listReviewQueue(identity, filters(), { signal })
        .then((p) => {
          if (!live()) return;
          setListed({
            rows: p.rows,
            cursor: p.next_cursor,
            olderTotal: p.older_total,
            total: p.total,
            degraded: p.degraded ?? [],
          });
        })
        .catch((e) => {
          if (live()) setError(e);
        });
    },
    [identity.org, identity.namespace, filters, reload],
  );

  const loadMore = () => {
    if (!listed?.cursor || more) return;
    const asked = generation.current;
    const current = () => asked === generation.current;
    setMore(true);
    listReviewQueue(identity, { ...filters(), cursor: listed.cursor })
      .then((p) => {
        if (!current()) return;
        setListed((held) =>
          held
            ? {
                ...held,
                rows: [...held.rows, ...p.rows],
                cursor: p.next_cursor,
                degraded: [...new Set([...held.degraded, ...(p.degraded ?? [])])],
              }
            : held,
        );
      })
      .catch((e) => {
        if (current()) setError(e);
      })
      .finally(() => {
        if (current()) setMore(false);
      });
  };
  const reviewed = () => {
    setReload((n) => n + 1);
    onReviewed?.();
  };
  // A row opened by its key offers every decision of its meeting or conversation, at every
  // date.
  const showAll = memoryKey && !sourceUri && !marked ? (uri: string) => pin(uri, null) : null;

  const words = WORDS[origin];
  const others = probe.total - probe.participant_items;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <ButtonGroup
          aria-label="View"
          options={VIEWS}
          selected={view}
          onClick={(v) => {
            // Marked wrong lists by the mark, every meeting at once: a meeting's filter goes.
            if (v === "marked") setViewParam("source_uri", null);
            setView(v === "marked" ? "marked" : "waiting");
          }}
        />
        <ButtonGroup
          aria-label="Origin"
          options={ORIGINS}
          selected={origin}
          onClick={(v) => setOrigin(ORIGINS.find((o) => o.value === v)?.value ?? "all")}
        />
      </div>
      {pinned && (
        <div className="flex flex-wrap items-center gap-2">
          <Chip
            label={pinLabel(sourceUri, listed?.rows[0])}
            onRemove={() => pin(null, null)}
            removeLabel="Show every decision"
          />
        </div>
      )}
      {marked ? (
        <p className="m-0 text-sm text-text-muted">{MARKED_CAPTION}</p>
      ) : (
        !pinned && (
          <fieldset className="m-0 flex min-w-0 flex-wrap items-center gap-2 border-0 p-0">
            <legend className="sr-only">Filters</legend>
            <Chip label={words.mine} selected={mine} onClick={() => setMine(!mine)} />
            <Chip label="With check flags" selected={withFlags} onClick={() => setWithFlags(!withFlags)} />
            <Chip label="Needs evidence" selected={needsEvidence} onClick={() => setNeedsEvidence(!needsEvidence)} />
            <Chip label={OLDER_CHIP} selected={older} onClick={() => setOlder(!older)} />
          </fieldset>
        )
      )}
      {error !== null && (
        <ListState
          kind="error"
          things="the decisions that wait for review"
          error={error}
          onRetry={() => setReload((n) => n + 1)}
        />
      )}
      {error === null && listed === null && <TableSkeleton label="Loading decisions" />}
      {error === null && listed !== null && (
        <>
          {listed.degraded.some((n) => ACTIONS_UNREAD_NOTES.some((note) => n.startsWith(note))) && (
            <p className="m-0 text-sm text-text-muted">{ACTIONS_UNREAD}</p>
          )}
          {listed.rows.length === 0 ? (
            <EmptyLine
              text={
                marked
                  ? words.noneMarked
                  : mine && !pinned
                    ? words.noneMine
                    : listed.olderTotal > 0 && !older
                      ? `None from the last ${WINDOW_DAYS} days. ${listed.olderTotal} older decision${listed.olderTotal === 1 ? " waits" : "s wait"}.`
                      : words.none
              }
              action={
                marked
                  ? null
                  : mine && !pinned
                    ? others > 0
                      ? {
                          label: "Show all",
                          lead: `${others} other${others === 1 ? "" : "s"} wait.`,
                          run: () => setMine(false),
                        }
                      : null
                    : listed.olderTotal > 0 && !older
                      ? { label: "Show older", run: () => setOlder(true) }
                      : null
              }
            />
          ) : (
            <ul className="m-0 list-none space-y-3 p-0">
              {listed.rows.map((row) => (
                <QueueRowView
                  key={row.memory_id}
                  row={row}
                  marked={marked}
                  degraded={listed.degraded}
                  onReviewed={reviewed}
                  onShowAll={showAll}
                />
              ))}
            </ul>
          )}
          {listed.cursor && (
            <Button type="secondary" htmlType="button" disabled={more} onClick={loadMore}>
              Load more
            </Button>
          )}
        </>
      )}
    </div>
  );
}

/** "Show all from Weekly planning": the row's meeting or conversation by its title, or by
 *  what it is when its title cannot be read. */
export function showAllLabel(row: QueueRow): string {
  const item = row.item.title || (row.origin === "chat" ? "this Slack conversation" : "this meeting");
  return `Show all from ${item}`;
}

function pinLabel(sourceUri: string, first: QueueRow | undefined): string {
  if (!sourceUri) return "One decision";
  const title = first?.item.title || sourceUri;
  return first?.origin === "chat" ? `One Slack conversation: ${title}` : `One meeting: ${title}`;
}

function EmptyLine({
  text,
  action,
}: {
  text: string;
  action: { label: string; lead?: string; run: () => void } | null;
}) {
  return (
    <p className="m-0 flex flex-wrap items-center gap-2 text-sm text-text-muted">
      <span>{action?.lead ? `${text} ${action.lead}` : text}</span>
      {action && (
        <Button type="secondary" htmlType="button" onClick={action.run}>
          {action.label}
        </Button>
      )}
    </p>
  );
}

/** One decision: where it came from and when, its outcome, the quote with the turns around
 *  it, its confirmation and the review actions it offers the caller. */
function QueueRowView({
  row,
  marked,
  degraded,
  onReviewed,
  onShowAll,
}: {
  row: QueueRow;
  marked: boolean;
  degraded: string[];
  onReviewed: () => void;
  onShowAll: ((sourceUri: string) => void) | null;
}) {
  const identity = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const mark = row.confirmation.marked_wrong;
  const when = marked ? (mark?.at ?? null) : row.item.item_time;
  const uri = row.item.source_uri;
  const ids = useQuoteIds(row.memory_id);
  const spans = row.quote && row.sensitivity !== "high" ? flagSpans(ids.flags, row.check_flags, row.quote) : [];
  return (
    <li className="rounded border border-border p-3">
      <div className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
        <OriginBadge origin={row.origin} />
        {row.item.title && <span>{row.item.title}</span>}
        {when && (
          <time dateTime={when}>
            {marked && mark ? `Marked wrong by ${actorName(mark.actor)} · ` : ""}
            {utcDate(when)}
            <span className="sr-only"> ({listTimeTitle(when)})</span>
          </time>
        )}
      </div>
      {row.sensitivity === "high" ? (
        // The list leaves a sensitive decision's text out; its drawer reads it, audited,
        // with the review actions that name its content.
        <Button
          type="empty"
          htmlType="button"
          className="mt-2"
          onClick={() => inspect(row.memory_key, { namespace: row.namespace })}
        >
          {SENSITIVE_LABEL}
        </Button>
      ) : (
        <p className="m-0 mt-2 text-sm font-medium [overflow-wrap:anywhere]">{row.outcome}</p>
      )}
      {/* A sensitive decision's quote holds its words: the list serves who said it and when. */}
      {row.quote &&
        (row.sensitivity === "high" ? (
          <SaidBy quote={row.quote} origin={row.origin} />
        ) : (
          <QuoteView row={row} quote={row.quote} spans={spans} quoteId={ids.quote} />
        ))}
      <CheckFlagChips flags={row.check_flags} spans={spans} quoteId={ids.quote} />
      <MoreQuotes row={row} marked={marked} />
      {onShowAll && uri && (
        <Button type="secondary" htmlType="button" className="mt-2" onClick={() => onShowAll(uri)}>
          {showAllLabel(row)}
        </Button>
      )}
      <div className="mt-2 flex flex-wrap gap-1">
        {/* A marked row's head line names its marker: its head is rejected. */}
        <ConfirmationLabel
          origin={row.origin}
          confirmation={row.confirmation}
          status={marked ? "rejected" : null}
          degraded={degraded}
        />
      </div>
      <DecisionReviewActions
        compact
        org={identity.org}
        namespace={row.namespace}
        memoryId={row.memory_id}
        memoryKey={row.memory_key}
        origin={row.origin}
        status={marked ? "rejected" : null}
        contentSha256={row.content_sha256}
        fields={row}
        onReviewed={onReviewed}
      />
    </li>
  );
}

/** The quote's words (in `quoteId`), each check-flag span marked in the wrapper its chip
 *  names (`flagSpans`), each low-confidence span marked elsewhere; the turns before and
 *  after it dimmed; then who said it and its link. */
function QuoteView({
  row,
  quote,
  spans,
  quoteId,
}: {
  row: QueueRow;
  quote: QueueQuote;
  spans: FlagSpan[];
  quoteId: string;
}) {
  return (
    <figure className="m-0 mt-2 text-sm">
      {quote.turn_before && <p className="m-0 text-xs text-text-muted [overflow-wrap:anywhere]">{quote.turn_before}</p>}
      <blockquote id={quoteId} className="m-0 my-1 border-l-2 border-border pl-3 [overflow-wrap:anywhere]">
        <QuoteWords text={quote.text} spans={spans} lowConfidence={quote.low_confidence_spans} />
      </blockquote>
      {quote.turn_after && <p className="m-0 text-xs text-text-muted [overflow-wrap:anywhere]">{quote.turn_after}</p>}
      <SaidBy quote={quote} origin={row.origin} />
    </figure>
  );
}

/** "Show 3 more quotes": reads this row alone with its other quotes, so the list's filters
 *  and cursor stay as they are. */
function MoreQuotes({ row, marked }: { row: QueueRow; marked: boolean }) {
  const identity = useIdentity();
  const [quotes, setQuotes] = useState<DecisionQuote[] | null>(null);
  const [busy, setBusy] = useState(false);
  const n = row.more_quotes_count;
  if (n === 0) return null;
  if (quotes)
    return (
      <ul className="m-0 mt-2 list-none space-y-2 p-0 text-sm">
        {quotes.map((q, i) => (
          <li key={i} className="border-l-2 border-border pl-3">
            <span className="[overflow-wrap:anywhere]">{q.text}</span>
            <SaidBy quote={q} origin={row.origin} />
          </li>
        ))}
      </ul>
    );
  return (
    <Button
      type="empty"
      htmlType="button"
      disabled={busy}
      onClick={() => {
        setBusy(true);
        const one = { memoryKey: row.memory_key, includeQuotes: true, limit: 1 };
        listReviewQueue(identity, marked ? { ...one, markedWrong: true } : { ...one, windowDays: 0 })
          .then((p) => setQuotes(p.rows[0]?.more_quotes ?? []))
          .catch(() => setQuotes([]))
          .finally(() => setBusy(false));
      }}
    >
      {n === 1 ? "Show 1 more quote" : `Show ${n} more quotes`}
    </Button>
  );
}
