import type { DecisionOrigin } from "../api";

// The dashboard's words for a decision by where it came from. `chat` covers Slack threads
// and channel-days alike, so its words name neither.

export interface OriginWords {
  /** The badge beside the decision's type. */
  badge: string;
  /** The word before the decision's date: a meeting or chat decision is dated by when its
   *  outcome was said. */
  dated: "Said" | "Decided";
  /** What an unconfirmed decision's label says of where it came from. */
  from: string;
  /** What Confirm says: a meeting or chat confirm says the conversation decided it, as
   *  written, not that the person agrees. */
  confirmTip: string;
  /** What the Mark as wrong dialog asks: what a mark does for a decision from here. */
  markWrong: string;
}

const CONFIRM_RIGHT = "Confirm this decision is right, as written.";

/** The origins of a decision a conversation made: a meeting, a chat, an email thread or an
 *  issue thread. Such a decision is reviewed in the queue, corrected through Edit and
 *  confirm…, and a participant may ask to remove it. */
export const DISCUSSION_ORIGINS: readonly DecisionOrigin[] = ["meeting", "chat", "email", "issue"];

export function isDiscussion(origin: DecisionOrigin | null | undefined): boolean {
  return !!origin && DISCUSSION_ORIGINS.includes(origin);
}

export const ORIGIN_WORDS: Record<DecisionOrigin, OriginWords> = {
  meeting: {
    badge: "From a meeting transcript",
    dated: "Said",
    from: "from a meeting",
    confirmTip: "Confirm the meeting decided this, as written. It doesn't mean you agree.",
    markWrong:
      "Mark this decision as wrong? It leaves search, and Loom will not mine it again from this quote in this transcript. You or a namespace admin can reopen it from the decision.",
  },
  chat: {
    badge: "From Slack",
    dated: "Said",
    from: "from Slack",
    confirmTip: "Confirm the Slack conversation decided this, as written. It doesn't mean you agree.",
    markWrong:
      "Mark this decision as wrong? It leaves search, and Loom will not mine it again from this quote in this Slack conversation. You or a namespace admin can reopen it from the decision.",
  },
  email: {
    badge: "From an email thread",
    dated: "Said",
    from: "from an email thread",
    confirmTip: "Confirm the email thread decided this, as written. It doesn't mean you agree.",
    markWrong:
      "Mark this decision as wrong? It leaves search, and Loom will not mine it again from this quote in this email thread. You or a namespace admin can reopen it from the decision.",
  },
  issue: {
    badge: "From an issue thread",
    dated: "Said",
    from: "from an issue thread",
    confirmTip: "Confirm the issue thread decided this, as written. It doesn't mean you agree.",
    markWrong:
      "Mark this decision as wrong? It leaves search, and Loom will not mine it again from this quote in this issue thread. You or a namespace admin can reopen it from the decision.",
  },
  document: {
    badge: "From a document",
    dated: "Decided",
    from: "from a document",
    confirmTip: CONFIRM_RIGHT,
    markWrong:
      "Mark this decision as wrong? It leaves search, and Loom will not mine it again from this quote in this document. You or a namespace admin can reopen it from the decision.",
  },
  recorded: {
    badge: "Recorded",
    dated: "Decided",
    from: "recorded",
    confirmTip: CONFIRM_RIGHT,
    markWrong:
      "Mark this decision as wrong? It leaves search. You or a namespace admin can reopen it from the decision.",
  },
};

/** What a review record did, as the decision's review history words it. A withdraw of a
 *  mark reads "Reopened". */
export const REVIEW_ACTION_WORDS: Record<string, string> = {
  confirm: "Confirmed",
  correct: "Corrected",
  reject: "Marked wrong",
  withdraw: "Withdrew",
  cleared: "Cleared",
  process_checked: "Checked",
  needs_evidence: "Asked for evidence",
};
export const REOPENED_WORDS = "Reopened";
/** The words of a correction's text no longer kept (deleted, or past the retention window). */
export const TEXT_NOT_KEPT = "Text no longer kept";
