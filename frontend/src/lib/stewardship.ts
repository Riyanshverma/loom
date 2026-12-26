import type { KnowledgeCoverage } from "../api/knowledge";
import type { ItemTarget, StewardshipItem } from "../api/stewardship";
import { ApiError } from "./errors";
import { errorLine } from "./errorWords";
import { fmtInt } from "./format";
import { isOpAbsent } from "./opAbsent";

// The words of stewardship, one place for the Review queue's tab and the item dialog.

/** The maximum number of schedules to request in one read. */
export const STEWARDSHIP_LIMIT = 500;

export type ReviewGroups = { known: ReadonlyMap<string, boolean>; complete: boolean };

/** List groups already named in this namespace, including any we should no longer offer. */
export function reviewGroups(items: readonly StewardshipItem[]): ReadonlyMap<string, boolean> {
  const groups = new Map<string, boolean>();
  for (const { steward, problem } of items) {
    if (steward?.startsWith("group:")) groups.set(steward, problem !== "group_inactive");
  }
  return groups;
}

/** A schedule needs a key that memory.get can reopen for one writer. */
export function memoryReviewIssue(key: string, agent: string | undefined): string | null {
  if (!key) return "A review needs a memory key. This memory has none.";
  if (key.startsWith("chunk:")) return "This key opens a passage. Choose the original memory for review.";
  if (agent === "*") return "The name “*” can match any writer. Choose a memory with a specific writer.";
  return null;
}

/** One label per state the server sends (`views/admin/Stewardship.test.tsx` checks them
 *  against the generated SDK's values). */
export const STATE_LABEL: Record<string, string> = {
  missing: "Item unavailable",
  never_reviewed: "No review recorded",
  out_of_date: "Changed since review",
  correction_requested: "Correction requested",
  needs_evidence: "Needs evidence",
  overdue: "Overdue",
  due: "Due soon",
  current: "Up to date",
};

/** One label per problem the server sends: what keeps the named steward from acting. */
export const PROBLEM_LABEL: Record<string, string> = {
  unassigned: "No steward",
  steward_revoked: "Steward's sign-in is revoked",
  steward_no_grant: "Steward has no writer grant",
  group_inactive: "Group inactive",
};

/** One label per result a review records. */
export const RESULT_LABEL: Record<string, string> = {
  confirmed: "Confirmed",
  correction_requested: "Correction requested",
  needs_evidence: "Needs evidence",
};
export const resultLabel = (result: string) => RESULT_LABEL[result] ?? result;

/** How a state is drawn. A state is about attention, never about truth: what waits on a
 *  person warns, what is coming is information, and nothing reads as failed or as passed. */
const STATE_TONE: Record<string, "neutral" | "info" | "warning"> = {
  missing: "neutral",
  never_reviewed: "neutral",
  out_of_date: "warning",
  correction_requested: "warning",
  needs_evidence: "warning",
  overdue: "warning",
  due: "info",
  current: "neutral",
};
export const stateTone = (state: string) => STATE_TONE[state] ?? "neutral";

/** The mark of a document whose text was stored again after its last review under the
 *  reviewed content hash. It stands beside the state's label and never replaces it: the
 *  review is still the review of these words. */
export const REWRITTEN_SINCE = "Text stored again since the review";
export const REWRITTEN_SINCE_WHY =
  "This document's text was stored again after the review and its content hash is the same: the words are the same, and at most spacing, line breaks or Unicode form differ. The review stands.";

/** The states the register filters by, in the order the server lists them. */
export const FILTER_STATES = ["out_of_date", "overdue", "due", "current"] as const;

export const NEEDS_PERSON = "A review needs an authenticated person.";

/** A value this build has no words for is shown as the server sends it. */
export const stateLabel = (state: string) => STATE_LABEL[state] ?? state;
export const problemLabel = (problem: string) => PROBLEM_LABEL[problem] ?? problem;

/** Why an item reads as unavailable: the server names no single cause. */
export const UNAVAILABLE_WHY =
  "The memory was deleted, renamed, replaced by another, marked as wrong or sensitive, or grew past 16 KiB.";
export const DOCUMENT_UNAVAILABLE_WHY =
  "The document was deleted or moved, was written again by one user, or is stored without a content hash.";

/** The name an item is shown under: a memory's key, a document's address. */
export const targetName = (target: ItemTarget) => (target.kind === "document" ? target.uri : target.key);

/** A key may have both a default writer and an unnamed writer. */
export const reviewWriter = (agent: string) => (agent === "-" ? "the default writer" : agent || "an unnamed writer");

/** What a review of a document covers, under the text. */
export const DOCUMENT_REVIEW_COVERS =
  "A review covers the title and the extracted text shown here. An edit to spacing or line breaks alone keeps the review.";

/** What the extraction left out of a document's text, or null when it read all of it: a
 *  reviewer of a partial text is told so. */
export function coverageLine(coverage: KnowledgeCoverage | null | undefined): string | null {
  if (!coverage) return null;
  const { total, extracted, unit } = coverage;
  const counted = typeof total === "number" && typeof extracted === "number";
  const lost = coverage.lost ?? [];
  if (!(counted && extracted < total) && !coverage.failed?.length && lost.length === 0) return null;
  const read = counted
    ? `The extraction read ${fmtInt(extracted)} of ${fmtInt(total)} ${unit || "units"}`
    : "The extraction did not read the whole file";
  return `${read}${lost.length ? `; not kept: ${lost.join(", ")}` : ""}. The text shown is what was read.`;
}

export const ABSENT = "Stewardship is not available on this deployment yet.";

/** The days between reviews the server accepts for an item under stewardship. */
export const MIN_DAYS = 30;
export const MAX_DAYS = 730;
export const DAYS_RANGE = `Enter a whole number from ${MIN_DAYS} to ${MAX_DAYS}.`;

/** A steward or an assigner as a person reads it: a group as `group <id>`, as a grant shows
 *  it, and an account an erasure removed without its name. A steward is an account or a
 *  group, so these are the only two spellings. */
export function stewardName(subject: string): string {
  if (subject === "<erased>") return "a removed account";
  return subject.startsWith("group:") ? `group ${subject.slice(6)}` : subject;
}

const sentence = (text: string) => {
  const said = text.trim().replace(/\.$/, "");
  return `${said.charAt(0).toUpperCase()}${said.slice(1)}.`;
};

/** Where a refused assignment is said: beside the field it is about, or over the form. */
export interface AssignRefusal {
  field: "steward" | "interval" | null;
  text: string;
}

/** A refused assignment in the dashboard's words. A 422 about the steward or the interval
 *  goes beside that field; a memory that is not live, a deployment without stewardship and
 *  every other refusal (a sensitive or oversized memory, the namespace's ceiling, a rollout
 *  in progress, a role the server refuses) go over the form. `groups` is false for the
 *  fallback steward, which is a person: its line does not suggest a group. `document` says
 *  the target is a document. A mirror can serve a copy the namespace does not own. */
export function assignRefusal(e: unknown, groups = true, document = false): AssignRefusal {
  if (!(e instanceof ApiError)) return { field: null, text: errorLine(e) };
  if (e.code === "RESOURCE_NOT_FOUND")
    return {
      field: null,
      text: document
        ? "Choose a shared document stored in this namespace. This one may be unavailable, personal or stored only in a source mirror."
        : "This memory is not live any more, so it takes no steward. It may have been deleted, renamed or replaced.",
    };
  if (isOpAbsent(e)) return { field: null, text: ABSENT };
  if (e.status !== 422) return { field: null, text: errorLine(e) };
  const said = e.serverMessage;
  const named = /^(steward|review_every_days): (.+)$/s.exec(said);
  if (named) return { field: named[1] === "steward" ? "steward" : "interval", text: sentence(named[2]) };
  // The server's line names the call that grants; the dashboard names the place.
  const ungranted = /^(.+) holds no writer or admin grant on /.exec(said);
  if (ungranted)
    return {
      field: "steward",
      text: `${ungranted[1]} holds no writer or admin grant on this namespace. Grant one under Members${groups ? ", or name a group" : ""}.`,
    };
  const revoked = /^(.+) cannot sign in; name another steward$/.exec(said);
  if (revoked) return { field: "steward", text: `${revoked[1]} cannot sign in. Name another steward.` };
  if (/^a steward is a Loom account or a group; |^group .+ is not a live group/.test(said))
    return { field: "steward", text: sentence(said) };
  return { field: null, text: errorLine(e) };
}
