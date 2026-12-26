import { useEffect, useId, useState, type MouseEvent, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { getMemoryById } from "../api";
import type {
  DecisionCheckFlag,
  DecisionConfirmation,
  DecisionConfirmer,
  DecisionOrigin,
  DecisionQuote,
  DecisionReview,
} from "../api";
import { chipLabel, type FlagSpan, flagGroups, flagNote, flagSpans, spanOf } from "../lib/checkFlags";
import { codePointSlice, goToText, type LowConfidenceSpan, spanPieces } from "../lib/discussion";
import { isModifiedClick } from "../lib/graphLink";
import { navigationHref, useStore } from "../lib/state";
import { ORIGIN_WORDS, REOPENED_WORDS, REVIEW_ACTION_WORDS, TEXT_NOT_KEPT, isDiscussion } from "../lib/decisionWords";
import { parseChTime } from "../lib/chTime";
import { listTimeTitle, utcDate } from "../lib/format";
import { actorName } from "../lib/grantSubject";
import { MarkedPieces, SpanMark } from "./SpanMark";
import { Alert, TipTarget } from "./ui";

// Where a decision came from, who said its outcome and when, and the link to the words.
// Every offset printed here is the server's `offset_text` except the "then go to" hint
// beside a recording link, which `goToText` formats from `offset_start_ms`.

/** Where the decision came from, as a badge beside its type. */
export function OriginBadge({ origin }: { origin: DecisionOrigin }) {
  return <Badge size="sm" state="neutral" text={ORIGIN_WORDS[origin].badge} />;
}

/** "Said by Ben · 12:34 into the recording · Nov 3, 2026, 14:12 UTC" for a quote located in
 *  a turn; "Said between 10:00 and 15:00 into the recording" for a meeting quote known by its
 *  section only; no line when neither is served. Then the quote's link. */
export function SaidBy({ quote, origin }: { quote: DecisionQuote; origin: DecisionOrigin }) {
  const line = saidLine(quote, origin);
  return (
    <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-text-muted">
      {line && <span>{line}</span>}
      <QuoteLink quote={quote} />
    </div>
  );
}

function saidLine(quote: DecisionQuote, origin: DecisionOrigin): string {
  if (quote.turn_id !== null) {
    const parts = [quote.speaker ? `Said by ${quote.speaker}` : "Said"];
    if (origin === "meeting" && quote.offset_text) parts.push(quote.offset_text);
    const at = listTimeTitle(quote.said_at);
    if (at) parts.push(at);
    return parts.length > 1 || quote.speaker ? parts.join(" · ") : "";
  }
  const [from, to] = quote.section_window.split("–");
  return origin === "meeting" && from && to ? `Said between ${from} and ${to} into the recording` : "";
}

// The button's words for what the quote's link opens, as the server names it.
const LINK_LABELS: Record<DecisionQuote["link_kind"], string> = {
  recording: "Open recording",
  transcript: "Open transcript in Drive",
  chat: "Open in Slack",
  "": "",
};

/** The button that opens the quote's words: the recording, the transcript or the Slack
 *  message. A recording opens at its start, so no label promises a position; beside
 *  "Open recording" the muted text says where to go in it. */
export function QuoteLink({ quote }: { quote: DecisionQuote }) {
  const id = useId();
  const label = quote.link ? LINK_LABELS[quote.link_kind] : "";
  if (!label) return null;
  // Only a recording plays on the offset's timeline; a transcript or a message has none.
  const goTo =
    quote.link_kind === "recording"
      ? goToText(quote.offset_start_ms, quote.time_precision, quote.recording_file, quote.recording_files)
      : "";
  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      <Button
        type="secondary"
        htmlType="button"
        aria-describedby={goTo ? id : undefined}
        onClick={() => window.open(quote.link, "_blank", "noopener,noreferrer")}
      >
        {label}
      </Button>
      {goTo && (
        <span id={id} className="text-text-muted">
          {goTo}
        </span>
      )}
    </span>
  );
}

/** A quote's words, each check-flag span marked in the wrapper its chips name (`spans`,
 *  from `flagSpans`), whose hidden note names the flag, and each low-confidence span marked
 *  where no flag is. */
export function QuoteWords({
  text,
  spans,
  lowConfidence = [],
}: {
  text: string;
  spans: FlagSpan[];
  lowConfidence?: LowConfidenceSpan[];
}) {
  const length = Array.from(text).length;
  const parts: ReactNode[] = [];
  let at = 0;
  for (const s of spans) {
    if (s.start > at) parts.push(<MarkedPieces key={`t${at}`} pieces={spanPieces(text, at, s.start, lowConfidence)} />);
    parts.push(
      <span key={s.id} id={s.id}>
        <SpanMark note={flagNote(s.flags)}>{codePointSlice(text, s.start, s.end)}</SpanMark>
      </span>,
    );
    at = s.end;
  }
  if (at < length) parts.push(<MarkedPieces key={`t${at}`} pieces={spanPieces(text, at, length, lowConfidence)} />);
  return <>{parts}</>;
}

/** Brings the flagged span, or the quote when the flag has no span on screen, into view. */
function seek(id: string) {
  document.getElementById(id)?.scrollIntoView?.({ block: "nearest", behavior: "smooth" });
}

/** The Check flags row of a meeting decision: one button per flagged text ("18 · number",
 *  "Russia · name · may be 'Rusk'") with where to listen as the server serves it ("0:05
 *  into recording 2 of 2"), a reviewed one muted and "checked". A chip whose span is on
 *  screen names that span's wrapper (`aria-describedby`), whose hidden note names the flag,
 *  and brings it into view; a chip with no span on screen names none and brings the quote
 *  (`quoteId`) into view. Nothing without flags. */
export function CheckFlagChips({
  flags,
  spans,
  quoteId,
  onSeek = seek,
}: {
  flags: DecisionCheckFlag[];
  spans: FlagSpan[];
  quoteId: string;
  onSeek?: (id: string) => void;
}) {
  const groups = flagGroups(flags);
  if (groups.length === 0) return null;
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
      <span className="text-text-muted">Check flags</span>
      {groups.map((g) => {
        const span = spanOf(g, spans);
        return (
          <Button
            key={g.key}
            type="secondary"
            htmlType="button"
            aria-describedby={span?.id}
            onClick={() => onSeek(span?.id ?? quoteId)}
          >
            <span className={g.reviewed ? "text-text-muted" : undefined}>
              {chipLabel(g)}
              {g.offsetText && ` · ${g.offsetText}`}
              {g.reviewed && " · checked"}
            </span>
          </Button>
        );
      })}
    </div>
  );
}

/** The ids of one rendering of a decision's quote and its flagged spans (`flagSpans`),
 *  unique to it (`useId`): a chip's `aria-describedby` and its scroll find this rendering's
 *  words, never those of the queue row under an open drawer. */
export function useQuoteIds(memoryId: string): { quote: string; flags: string } {
  const own = useId();
  return { quote: `quote-${memoryId}${own}`, flags: `flag-${memoryId}${own}` };
}

/** Who said a mined decision's outcome and when, with the link to the words. A meeting
 *  decision with check flags also shows the quote's words with the flagged spans marked,
 *  then the Check flags row; one without flags shows who said it and the link alone. */
export function DecisionQuoteView({
  memoryId,
  quote,
  origin,
  flags,
}: {
  memoryId: string;
  quote: DecisionQuote;
  origin: DecisionOrigin;
  flags: DecisionCheckFlag[];
}) {
  const ids = useQuoteIds(memoryId);
  if (flags.length === 0) return <SaidBy quote={quote} origin={origin} />;
  const spans = flagSpans(ids.flags, flags, quote);
  return (
    <>
      <figure className="m-0 mt-2 text-sm">
        {quote.text && (
          <blockquote id={ids.quote} className="m-0 my-1 border-l-2 border-border pl-3 [overflow-wrap:anywhere]">
            <QuoteWords text={quote.text} spans={spans} />
          </blockquote>
        )}
        <SaidBy quote={quote} origin={origin} />
      </figure>
      <CheckFlagChips flags={flags} spans={spans} quoteId={ids.quote} />
    </>
  );
}

/** "Said Nov 3, 2026" for a meeting or chat decision, dated by when its outcome was said;
 *  "Decided Nov 3, 2026" for any other, and for an answer that names no origin. The day is
 *  UTC's, and the UTC time is in the tooltip. Nothing for a time that does not parse. */
export function DecisionDate({ madeAt, origin = "recorded" }: { madeAt: string; origin?: DecisionOrigin }) {
  const d = parseChTime(madeAt);
  if (!d) return null;
  return (
    <TipTarget tip={listTimeTitle(madeAt)} className="tabular whitespace-nowrap rounded">
      <time dateTime={d.toISOString()}>
        {ORIGIN_WORDS[origin].dated} {utcDate(madeAt)}
      </time>
    </TipTarget>
  );
}

/** Above the value of a decision whose source document was removed while a person kept it. */
export function SourceGoneBanner() {
  return (
    <Alert
      role="status"
      state="warning"
      size="small"
      text="Source gone: the document this decision was mined from was removed. A person stood behind the decision, so it stays."
    />
  );
}

// Whether a person stands behind a meeting or chat decision, and what people's reviews of
// it did. A document's or a recorded decision carries no label: its writer stands for it.

function confirmerName(c: DecisionConfirmer): string {
  return `${actorName(c.actor)}${c.participant ? " (participant)" : ""}`;
}

function others(n: number): string {
  return n ? ` and ${n} other${n === 1 ? "" : "s"}` : "";
}

/** The words of a decision's confirmation: who confirmed or edited it, a process's check,
 *  or that no one did yet and where it came from. */
export function confirmationText(origin: DecisionOrigin, c: DecisionConfirmation): string {
  if (c.marked_wrong) return `Marked wrong by ${actorName(c.marked_wrong.actor)}`;
  let text = `Unconfirmed · ${ORIGIN_WORDS[origin].from}`;
  const [first, ...rest] = c.by;
  if (c.state === "corrected" && first) {
    // The correction made the current content: whoever confirmed it after the corrector
    // did so later, so the corrector is the oldest entry.
    const editor = c.by[c.by.length - 1] ?? first;
    text = `Edited by ${confirmerName(editor)}${others(c.by.length - 1)}`;
  } else if (c.state === "confirmed" && first) {
    text = `Confirmed by ${confirmerName(first)}${others(rest.length)}`;
  } else if (c.process_checked) {
    text = "Checked by a process";
  }
  return c.needs_evidence ? `${text} · A steward asked for evidence` : text;
}

// The `degraded` notes of a read whose review records were not folded: its confirmation
// reads unconfirmed whatever the records say.
const REVIEWS_UNREAD = ["decision_trust: review_records_unread", "decision_trust: review_records_over_cap"];

function noted(degraded: readonly string[] | undefined, notes: readonly string[]): boolean {
  return (degraded ?? []).some((n) => notes.some((note) => n.startsWith(note)));
}

/** Whether the read's `degraded` notes say the decision's review records went unread. */
export function reviewsUnread(degraded: readonly string[] | undefined): boolean {
  return noted(degraded, REVIEWS_UNREAD);
}

// What a read whose reviews, or whose caller's review rights, went unread says in place of
// what it could not show: never "Unconfirmed" or an empty set of actions read as facts.
export const REVIEWS_UNREAD_LINE = "Couldn't read this decision's reviews. Reload to try again.";
export const REVIEWS_OVER_CAP_LINE =
  "This decision has more review records than Loom reads for one decision, so its confirmation can't be shown and it takes no review. Record it again with decision.record.";
export const ACTIONS_UNREAD_LINE = "Couldn't check which reviews you may make. Reload to try again.";
const ACTIONS_UNREAD = ["decision_trust: item_facts_unread", "decision_trust: roles_unread"];

/** The line a decision's review area shows for a read that could not decide it: its
 *  review records unread or past the cap (in place of the label and the actions), or the
 *  caller's review rights unread (in place of the actions); null for a whole read. */
export function reviewNotice(degraded: readonly string[] | undefined): { line: string; labelKept: boolean } | null {
  if (noted(degraded, ["decision_trust: review_records_over_cap"]))
    return { line: REVIEWS_OVER_CAP_LINE, labelKept: false };
  if (noted(degraded, ["decision_trust: review_records_unread"]))
    return { line: REVIEWS_UNREAD_LINE, labelKept: false };
  if (noted(degraded, ACTIONS_UNREAD)) return { line: ACTIONS_UNREAD_LINE, labelKept: true };
  return null;
}

/** Where a decision waits in the Review queue: its namespace and memory_key. */
export interface QueuePlace {
  namespace: string;
  memoryKey: string;
}

/** What decides whether the Review queue lists a decision. */
export interface QueueFacts {
  origin?: DecisionOrigin;
  confirmation?: DecisionConfirmation;
  status?: string | null;
  source_gone?: boolean;
}

/** The decision waits in the Review queue's Meetings and chat tab, which lists the
 *  decisions of every conversation (a meeting, a chat, an email or an issue thread), as
 *  decision.review_queue lists them: an active one that no person confirmed or marked
 *  wrong, whose conversation is still there. The list holds no other decision, so a link
 *  to one of them opens an empty list. */
export function waitsInQueue({ origin, confirmation, status, source_gone }: QueueFacts): boolean {
  return (
    isDiscussion(origin) &&
    confirmation?.state === "unconfirmed" &&
    !confirmation.marked_wrong &&
    !source_gone &&
    (!status || status === "active")
  );
}

/** The Review queue's query for one decision: the Meetings and chat tab pinned to its key,
 *  which lists it at every date. */
export function queueQuery(memoryKey: string): Record<string, string> {
  return { tab: "meetings_chat", key: memoryKey };
}

/** The confirmation of a conversation's decision (a meeting, a chat, an email or an issue
 *  thread), beside its origin; none on a rejected row, whose lifecycle badge says it, and
 *  none from a server a release behind. A read whose review records went unread says so
 *  instead of "Unconfirmed". With `queue`, the label of a decision that waits links to it
 *  in the Review queue's Meetings and chat tab of its namespace. */
export function ConfirmationLabel({
  origin,
  confirmation,
  status,
  sourceGone,
  degraded,
  queue,
}: {
  origin: DecisionOrigin;
  confirmation: DecisionConfirmation | undefined;
  status?: string | null;
  sourceGone?: boolean;
  degraded?: readonly string[];
  queue?: QueuePlace;
}) {
  if (!confirmation || status === "rejected" || !isDiscussion(origin)) return null;
  if (reviewsUnread(degraded)) return <Badge size="sm" state="warning" text="Reviews could not be read" />;
  const stands = confirmation.state !== "unconfirmed" && !confirmation.marked_wrong;
  const state = confirmation.marked_wrong ? "warning" : stands ? "success" : "neutral";
  const badge = <Badge size="sm" state={state} text={confirmationText(origin, confirmation)} />;
  if (!queue || !waitsInQueue({ origin, confirmation, status, source_gone: sourceGone })) return badge;
  return <QueueLink place={queue}>{badge}</QueueLink>;
}

/** The decision in the Review queue's Meetings and chat tab of its namespace, at every
 *  date: a plain click opens it here, switching to that namespace first (the queue lists
 *  the page's namespace), and a modified one is the browser's. */
function QueueLink({ place, children }: { place: QueuePlace; children: ReactNode }) {
  const query = queueQuery(place.memoryKey);
  return (
    <a
      href={navigationHref("admin:review_queue", query, place.namespace)}
      aria-label="Unconfirmed: review it in the Review queue"
      className="rounded no-underline"
      onClick={(e: MouseEvent) => {
        if (isModifiedClick(e)) return;
        e.preventDefault();
        const s = useStore.getState();
        if (s.identity && s.identity.namespace !== place.namespace)
          s.setIdentity({ ...s.identity, namespace: place.namespace });
        s.navigate("admin:review_queue", { query });
      }}
    >
      {children}
    </a>
  );
}

function reviewWords(r: DecisionReview, actions: Map<string, string>): string {
  const adminReopen = !r.withdraws && r.fields.includes("as_admin");
  if (r.action === "withdraw" && (actions.get(r.withdraws) === "reject" || adminReopen)) return REOPENED_WORDS;
  return REVIEW_ACTION_WORDS[r.action] ?? r.action;
}

function reviewerName(r: DecisionReview): string {
  const admin = r.fields.includes("as_admin") ? " (namespace admin)" : "";
  return `${actorName(r.actor)}${r.participant ? " (participant)" : ""}${admin}`;
}

/** One review record: what was done, by whom and when; a correction's changed fields and
 *  its text before and after; a reason and a note when the server served them. */
function ReviewLine({ review, actions }: { review: DecisionReview; actions: Map<string, string> }) {
  const correction = review.action === "correct";
  return (
    <li className="space-y-0.5">
      <div>
        <span className="font-medium">{reviewWords(review, actions)}</span> · {reviewerName(review)} ·{" "}
        <span className="text-text-muted">{listTimeTitle(review.at)}</span>
      </div>
      {correction && review.fields.length > 0 && (
        <div className="text-text-muted">Changed: {review.fields.join(", ")}</div>
      )}
      {correction && <div className="[overflow-wrap:anywhere]">Before: {review.before ?? TEXT_NOT_KEPT}</div>}
      {correction && <div className="[overflow-wrap:anywhere]">After: {review.after ?? TEXT_NOT_KEPT}</div>}
      {review.reason && <div className="[overflow-wrap:anywhere]">Reason: {review.reason}</div>}
      {review.note && <div className="[overflow-wrap:anywhere]">Note: {review.note}</div>}
    </li>
  );
}

/** The decision's review history, oldest first, read when it is opened. An answer without
 *  `reviews` (records unread or past the cap, or a server a release behind that ignored
 *  `include_reviews`) reads as a failed read, never as a decision no one reviewed; the
 *  next open reads again. */
export function ReviewHistory({ org, memoryId }: { org: string; memoryId: string }) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [reviews, setReviews] = useState<DecisionReview[] | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!open || reviews !== null || failed) return;
    let live = true;
    // Only the reviews are read: a `high` decision's value is neither sent nor audited.
    getMemoryById(org, memoryId, { include_reviews: true, omit_high_value: true })
      .then((r) => {
        if (!live) return;
        if (r.reviews) setReviews(r.reviews);
        else setFailed(true);
      })
      .catch(() => {
        if (live) setFailed(true);
      });
    return () => {
      live = false;
    };
  }, [open, org, memoryId, reviews, failed]);
  const actions = new Map((reviews ?? []).map((r) => [r.review_id, r.action]));
  return (
    <div className="mt-2 text-xs">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={id}
        onClick={() => {
          setOpen((o) => !o);
          setFailed(false);
        }}
        className="flex items-center gap-1.5 font-medium text-text-muted hover:text-text transition-colors"
      >
        <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" /> Review history
      </button>
      {open && (
        <div id={id} className="mt-1">
          {failed ? (
            <p className="m-0 text-text-muted">The review history could not be read.</p>
          ) : reviews === null ? (
            <p className="m-0 text-text-muted">Reading…</p>
          ) : reviews.length === 0 ? (
            <p className="m-0 text-text-muted">No one has reviewed this decision.</p>
          ) : (
            <ul className="m-0 list-none space-y-2 p-0">
              {reviews.map((r) => (
                <ReviewLine key={r.review_id} review={r} actions={actions} />
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}
