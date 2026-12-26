// The Review queue's Meetings and chat tab reads: the decisions of meetings and threads that wait
// for a person, and those marked wrong. Mirrors DecisionReviewQueueInput and
// DecisionReviewQueueOutput in server/memory/api/models_decision.py; imported by path, so it
// rides in the Review queue's chunk.
import {
  post,
  type DecisionCheckFlag,
  type DecisionConfirmation,
  type DecisionOrigin,
  type DecisionQuote,
} from "../api";
import type { LowConfidenceSpan } from "../lib/discussion";

/** The meeting or thread a queued decision was mined from. Its title, topic and
 *  link are '' when the caller may not read the document's namespace. */
export interface QueueItem {
  title: string;
  topic: string;
  item_time: string | null;
  source_uri: string;
  source_name: string;
  link: string;
}

/** A queued decision's outcome quote: the served quote, its check-flag spans and
 *  low-confidence spans counted from its first character, and the turns before and after it
 *  ('' without a turn map, or in a namespace the caller may not read). */
export interface QueueQuote extends DecisionQuote {
  check_spans: [number, number][];
  low_confidence_spans: LowConfidenceSpan[];
  turn_before: string;
  turn_after: string;
}

/** One decision that waits for a person (or, in the Marked wrong view, whose mark stands). */
export interface QueueRow {
  memory_id: string;
  namespace: string;
  memory_key: string;
  /** '' | low | medium | high. A `high` decision's hash, outcome and scenario are '', and
   *  each review naming the hash is refused (`sensitive`): its drawer serves them. */
  sensitivity: string;
  /** What decision.review's Confirm names; '' for a `high` decision. */
  content_sha256: string;
  version: number;
  outcome: string;
  category: string;
  scenario: string;
  origin: DecisionOrigin;
  confirmation: DecisionConfirmation;
  check_flags: DecisionCheckFlag[];
  item: QueueItem;
  quote: QueueQuote | null;
  /** The edge's other supporting quotes, at most 5. */
  more_quotes_count: number;
  /** Those quotes, served with `include_quotes`. */
  more_quotes: DecisionQuote[];
  review_actions: string[];
  review_refusals: Record<string, string>;
  review_refusal_text: Record<string, string>;
  caller_participant: boolean;
  caller_review: string;
  /** How to use the decision: follow it, validate it as a lead or recheck its source, with
   *  the reasons. Set on every row; absent from an earlier server. */
  use_guidance?: { next_step: string; reasons: string[]; review?: string };
}

export interface ReviewQueuePage {
  rows: QueueRow[];
  /** About: rows the review records read confirmed are dropped from a page. */
  total: number;
  participant_items: number;
  /** On an empty first page with a window: how many wait outside it. */
  older_total: number;
  next_cursor: string;
  degraded?: string[];
}

/** The filters of decision.review_queue; an unset one is not sent. */
export interface ReviewQueueFilters {
  origin?: "meeting" | "chat";
  source?: string;
  hasCheckFlags?: boolean;
  needsEvidence?: boolean;
  participantMine?: boolean;
  /** 0 lists every date; the server's default is 30. */
  windowDays?: number;
  sourceUri?: string;
  memoryKey?: string;
  markedWrong?: boolean;
  includeQuotes?: boolean;
  limit?: number;
  cursor?: string;
}

/** The decisions of meetings and threads of the namespace that wait for a person, newest
 *  meeting or conversation first; with `markedWrong`, the decisions whose mark stands, newest mark first.
 *  A cursor is replayed with the filters it was made with. */
export async function listReviewQueue(
  id: { org: string; namespace: string },
  f: ReviewQueueFilters,
  opts: { signal?: AbortSignal } = {},
): Promise<ReviewQueuePage> {
  const body: Record<string, unknown> = { org: id.org, namespace: id.namespace };
  const fields: [string, unknown][] = [
    ["origin", f.origin],
    ["source", f.source || undefined],
    ["has_check_flags", f.hasCheckFlags],
    ["needs_evidence", f.needsEvidence],
    ["participant_mine", f.participantMine || undefined],
    ["window_days", f.windowDays],
    ["source_uri", f.sourceUri || undefined],
    ["memory_key", f.memoryKey || undefined],
    ["marked_wrong", f.markedWrong || undefined],
    ["include_quotes", f.includeQuotes || undefined],
    ["limit", f.limit],
    ["cursor", f.cursor || undefined],
  ];
  for (const [name, value] of fields) if (value !== undefined) body[name] = value;
  return post<ReviewQueuePage>("/v1/decision.review_queue", body, opts.signal);
}
