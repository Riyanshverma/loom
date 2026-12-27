import { type ReactNode, useEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Link } from "@clickhouse/click-ui/Link";
import {
  namespaceWorklist,
  WORKLIST_MAX_LIMIT,
  type NamespaceWorklist,
  type WorklistEntry,
  type WorklistItem,
  type WorklistKind,
  type WorklistNotListed,
} from "../../../api";
import { answerLabelWords } from "../../../api/answerFeedback";
import { reviewQuery as reviewDraftQuery } from "../../../api/documentDrafts";
import { listTasks } from "../../../api/tasks";
import { AgentBadge, NameBadge } from "../../../components/AgentBadge";
import { SectionHeading, Unavailable } from "../../../components/ui";
import { BusyButton } from "../../../components/ui/BusyButton";
import { DegradedNotes } from "../../../components/ui/DegradedNotes";
import { ListTime } from "../../../components/ui/ListTime";
import { ROLE_LOADING } from "../../../lib/callReason";
import { outcomeWords, usd, waitingWords } from "../../../lib/corrections";
import { fmtInt, sentenceCase } from "../../../lib/format";
import { docsText } from "../../../lib/docsText";
import { useAbortableEffect } from "../../../lib/hooks";
import { MINING_GROUP, MINING_PENDING_NOTICE, WAITING_HEADING } from "../../../lib/knowledgeSources";
import { learningSource } from "../../../lib/learningWords";
import { kindLabel as reportKindLabel, stateLabel as reportStateLabel } from "../../../lib/reportWords";
import { isNamespaceAdmin } from "../../../lib/role";
import { invalidateShared, shared } from "../../../lib/sharedReads";
import { useStore, type View } from "../../../lib/state";
import { problemLabel, stateLabel, stewardName } from "../../../lib/stewardship";
import { useLastPageFocus } from "../../../lib/useLastPageFocus";
import { OPEN_STATUSES } from "../../../lib/tasks";
import { stateWord } from "../../../lib/trust";
import { type ShowMoreRows, useShowMore } from "../../../lib/useShowMore";
import {
  LIST_ALL,
  listAllName,
  NOTHING_IN_WHAT_WAS_READ,
  openSuiteName,
  REST_UNREAD,
  RETRY,
  retryName,
  showing,
  showingFirst,
  SUITE_DRAFTS,
  totalWords,
  WAITING_FOR_REVIEW,
} from "../../../lib/worklistWords";
import { reviewQuery, revisionState } from "../../skills/revision";
import type { LastCorrectionRead } from "./lastCorrection";
import { CardKey, useCardLinked } from "./linked";
import { useCardSection } from "./section";

/**
 * The worklist card's body: what `namespace.worklist` lists as waiting for a person's
 * decision, one section per kind that holds a waiting thing, in the answer's order. A
 * memory row names its key, its writer and its steward, and says how often its key was
 * served and how the runs it was served to were graded; an entry, which is not a memory
 * row, names its label, its state and since when it waits. Every number is a field of the
 * answer: the card adds, subtracts and compares none, and shows a null as words, never 0.
 * Neither carries a value. A conflict, a fact whose evidence changed or a stale
 * verification opens in the memory drawer under the writer's identity; a proposal, a
 * review and a disputed definition open their address in the Review queue, a report opens
 * the queue's Reports tab at the report, a drafted answer opens its Learnings tab at the
 * candidate and any other learning the tab, a duplicate opens the Duplicates tab, a meeting
 * or chat decision opens the Meetings and chat tab at the decision, a skill draft opens
 * its skill's page on Changes, a suite whose draft cases
 * wait opens on Regression suites, a correction opens its record on the queue's
 * Corrections tab, a possibly stale section opens its document in the Library at the
 * section's callout, a possibly stale term opens Settings → Structure at its row, and a
 * misleading memory opens Memories → Clean up at its row. A kind the answer did not read
 * for the caller is one line with no number. Under the sections one line names the newest
 * correction the card's read found, where it found the kind listed. The card settles
 * nothing: it links to where a person does.
 *
 * What the answer left out stands first, in the server's notes, and an answer with a note
 * never reads as empty. A kind that holds more than the card read says how many of it show
 * and offers List all, one read of that kind alone at the op's largest limit: its answer
 * replaces the section's rows and is kept in the section, never with the conversation, whose
 * stored card is bounded.
 */

/** Where an entry opens: the page, its query and the link's accessible name, and the
 *  `data-focus-key` the arrival focuses when the page draws it. */
interface EntryLink {
  view: View;
  query: Record<string, string>;
  name: string;
  arriveFocus?: string;
}

/** A kind the card knows: its section's heading, where a memory row's key opens, where
 *  an entry opens (null for an entry with no address), an entry's name when it is not
 *  its label, an entry's label in words when the label is a wire word, its state in words
 *  and a fact shown before the state. An entry named otherwise shows its label after the
 *  state. A question is named by its text (`questionText`), which the section reads once
 *  per inbox. A kind added later shows by its words, with rows that open nothing, until it
 *  is named here. `namespace` is the one the worklist was read in. */
interface KindSpec {
  label: string;
  opens?: "drawer" | "proposal" | "duplicate";
  link?: (entry: WorklistEntry, namespace: string) => EntryLink | null;
  name?: (entry: WorklistEntry) => string;
  questionText?: boolean;
  labelWords?: (label: string) => string;
  stateWords?: (state: string) => string;
  fact?: (entry: WorklistEntry) => string | null;
}

/** A dispute's state in words. `suspected` reads as the Definitions tab's badge for a name
 *  that needs a decision; a state a later server answers shows as its own word. */
const DISPUTE_STATE: Record<string, string> = {
  suspected: "Needs review",
  confirmed: "Disagreement confirmed",
};

/** Where a meeting or chat decision was taken, in the Meetings and chat tab's words; an
 *  origin a later server answers shows as its own word. */
const DISCUSSION_ORIGIN: Record<string, string> = {
  meeting: "From a meeting",
  chat: "From a Slack conversation",
};

/** What happened to the document a fact cites, in words; a state a later server answers
 *  shows as its own words. */
const EVIDENCE_STATE: Record<string, string> = {
  source_changed: "Source changed",
  source_gone: "Source gone",
};

/** A memory row's state in words; null for a row that carries none. */
const itemState = (state: string | undefined): string | null =>
  state ? (Object.hasOwn(EVIDENCE_STATE, state) ? EVIDENCE_STATE[state] : kindWords(state)) : null;

/** Why an extractor version's links serve as leads, in words; a state a later server
 *  answers shows as its own words. */
const AUDIT_STATE: Record<string, string> = {
  too_few_labels: "Too few labels",
  below_floor: "Below the precision floor",
  undecided: "Undecided",
};

/** The source and extractor of an `extractor_audit_due` entry's `<source>/<id>@<version>`;
 *  null for a reference of another form. */
export function auditRef(ref: string): { source: string; extractor: string } | null {
  const at = ref.lastIndexOf("@");
  const slash = at < 0 ? -1 : ref.lastIndexOf("/", at);
  if (slash <= 0 || at <= slash + 1) return null;
  return { source: ref.slice(0, slash), extractor: ref.slice(slash + 1, at) };
}

/** The address of one correction's record: the Review queue's Corrections tab at it. */
const correctionQuery = (id: string) => ({ tab: "corrections", correction: id });

const KINDS: Record<string, KindSpec> = {
  // A Slack channel a source's follow item found that waits for its notice, or a read one
  // that waits for the notice that names decision mining: the Library's document sources,
  // where an admin confirms it in the source's details.
  channel_pending_notice: {
    label: WAITING_HEADING,
    link: (e) => ({
      view: "knowledge",
      query: { sources: "open" },
      name: `Open Document sources to confirm ${e.label} of ${e.target_key}`,
    }),
    stateWords: (state) => (state === MINING_PENDING_NOTICE ? MINING_GROUP : "Waiting for its notice"),
    fact: (e) => `source ${e.target_key}`,
  },
  // A public Slack channel a source's propose item offered: the same place, where an admin
  // confirms it, then a person adds the app.
  channel_proposed: {
    label: "Channels proposed by name",
    link: (e) => ({
      view: "knowledge",
      query: { sources: "open" },
      name: `Open Document sources to confirm ${e.label} of ${e.target_key}`,
    }),
    stateWords: () => "Proposed",
    fact: (e) => `source ${e.target_key}`,
  },
  conflict: { label: "Conflicts", opens: "drawer" },
  correction: {
    label: "Corrections",
    // The correction's record, where its plan is accepted or rejected and a stopped one
    // is cancelled.
    link: (e) =>
      e.ref
        ? {
            view: "admin:review_queue",
            query: correctionQuery(e.ref),
            name: `Open the correction ${e.ref} in the Review queue`,
          }
        : null,
    // A correction is named by its id; its label holds a partly applied plan's counts.
    name: (e) => e.ref,
    // The Corrections tab's words for a correction that stopped and for a plan's state.
    stateWords: waitingWords,
  },
  curator_draft: {
    // The Review queue's words for them, and its Learnings tab at the candidate: the
    // address the Curator tab's list of drafted answers opens.
    label: "Drafted answers",
    link: (e) =>
      e.ref
        ? {
            view: "admin:review_queue",
            query: { tab: "learnings", candidate: e.ref },
            name: `Open the drafted answer ${e.label} in the Review queue`,
          }
        : null,
    stateWords: () => WAITING_FOR_REVIEW,
  },
  definition_dispute: {
    label: "Disputed definitions",
    // The Definitions tab, its differing names filtered to the dispute's first name.
    link: (e) => ({
      view: "admin:review_queue",
      query: { tab: "definitions", term: e.target_key },
      name: `Open the definitions of ${e.label} in the Review queue`,
    }),
    stateWords: (state) => (Object.hasOwn(DISPUTE_STATE, state) ? DISPUTE_STATE[state] : kindWords(state)),
  },
  discussion_decision: {
    label: "Meeting and chat decisions",
    // The Meetings and chat tab pinned to the decision's key, whatever its date.
    link: (e) => ({
      view: "admin:review_queue",
      query: { tab: "meetings_chat", key: e.target_key },
      name: `Open the decision ${e.label} in the Review queue`,
    }),
    stateWords: (state) => (Object.hasOwn(DISCUSSION_ORIGIN, state) ? DISCUSSION_ORIGIN[state] : kindWords(state)),
  },
  // A row stored as a duplicate: the Duplicates tab holds its pair and settles it.
  duplicate: { label: "Duplicates", opens: "duplicate" },
  evidence_changed: { label: "Evidence changed", opens: "drawer" },
  // A source extractor version whose links serve as leads: the Review queue's Link audits
  // tab with it picked, where an admin labels its samples.
  extractor_audit_due: {
    label: "Extractor audits",
    link: (e) => {
      const audit = auditRef(e.ref ?? "");
      return audit
        ? {
            view: "admin:review_queue",
            query: { tab: "link_audits", audit_source: audit.source, audit_extractor: audit.extractor },
            name: `Audit ${audit.extractor} of ${audit.source} in the Review queue`,
          }
        : null;
    },
    stateWords: (state) => (Object.hasOwn(AUDIT_STATE, state) ? AUDIT_STATE[state] : kindWords(state)),
  },
  // Rows a run derived that stay hidden behind the namespaces it read, or one run's
  // Declared complete writes: the Review queue's Labelled outputs tab, where the caller
  // declassifies them or marks the run reviewed.
  labelled_output: {
    label: "Labelled outputs",
    link: (e) => ({
      view: "admin:review_queue",
      query: { tab: "labelled" },
      name: `Open the labelled outputs of ${e.ref ? `run ${e.ref}` : "no run"} in ${e.target_key} in the Review queue`,
    }),
    name: (e) => (e.ref ? `run ${e.ref}` : "no run"),
    fact: (e) => `${e.target_kind === "declared_complete" ? "declared complete" : "labelled rows"} in ${e.target_key}`,
    stateWords: () => WAITING_FOR_REVIEW,
  },
  learning: {
    label: "Learnings",
    // The Learnings tab, which lists every producer's candidates; only a drafted answer's
    // review opens at its candidate.
    link: (e) => ({
      view: "admin:review_queue",
      query: { tab: "learnings" },
      name: `Open the learning ${e.label} in the Review queue`,
    }),
    // The state is the producer, in the Learnings tab's words.
    stateWords: learningSource,
  },
  live_operation: {
    label: "Proposed operations",
    // The Definitions tab, whose Proposed operations section shows each one with the
    // golden parameters its approval adds.
    link: (e) => ({
      view: "admin:review_queue",
      query: { tab: "definitions" },
      name: `Open the proposed operation ${e.label} in the Review queue`,
    }),
    stateWords: () => WAITING_FOR_REVIEW,
  },
  names_replaced: {
    label: "Names something from a replaced decision",
    // The list under the upstream changes, whose rows open the memory where a person settles it.
    link: (e) => ({
      view: "admin:review_queue",
      query: { tab: "upstream" },
      name: `Open ${e.label} in the Review queue`,
    }),
  },
  misleading_memory: {
    label: "Misleading memories",
    // Memories → Clean up at the memory, by its id as well: two writers can hold one key.
    link: (e) => ({
      view: "clean-up",
      query: { clean_up_key: e.target_key, clean_up_id: e.ref },
      name: `Open ${e.label} in Clean up`,
      arriveFocus: `clean-up:misleading:${e.ref}`,
    }),
    stateWords: () => WAITING_FOR_REVIEW,
  },
  proposal: { label: "Proposals", opens: "proposal" },
  // A question an agent asked a person: the Tasks page at it, in its inbox, where a writer
  // answers it.
  question: {
    label: "Questions",
    // Named by its text, which the entry does not carry, with its inbox after the state.
    questionText: true,
    link: (e) =>
      e.ref
        ? { view: "tasks", query: { inbox: e.label, task: e.ref }, name: `Open the question in ${e.label} on Tasks` }
        : null,
  },
  report: {
    label: "Reports",
    // The Reports tab at the report, where an admin takes, resolves or dismisses it.
    link: (e) =>
      e.ref
        ? {
            view: "admin:review_queue",
            query: { tab: "reports", report: e.ref },
            // The name holds the link's visible text, the report's kind in words.
            name: `Open the ${reportKindLabel(e.label).toLowerCase()} report${
              e.target_key ? ` about ${e.target_key}` : ""
            } in the Review queue`,
          }
        : null,
    // The Reports tab's words for a report's kind and state.
    labelWords: reportKindLabel,
    stateWords: reportStateLabel,
  },
  answer_report: {
    label: "Answer reports",
    // The Reports tab's Answers view at the answer, where an admin reads the note and
    // closes the report. Its key is the answer's run id.
    link: (e) => ({
      view: "admin:review_queue",
      query: { tab: "reports", reports_view: "answers", answer_run: e.target_key },
      // The name holds the link's visible text, the label in words.
      name: `Open the ${answerLabelWords(e.label).toLowerCase()} label on this answer in the Review queue`,
    }),
    labelWords: answerLabelWords,
    stateWords: () => "Waiting for an admin",
  },
  review: {
    label: "Reviews",
    // The Stewardship tab at the item. `target_agent`, not `agent`: the Runs page owns that key.
    link: (e) => ({
      view: "admin:review_queue",
      query: {
        tab: "stewardship",
        target_kind: e.target_kind,
        target_key: e.target_key,
        target_agent: e.agent,
      },
      name: `Open ${e.label} in the Review queue`,
    }),
    stateWords: stateLabel,
  },
  skill_draft: {
    label: "Skill drafts",
    // The skill's page on Changes at the draft's revision, where it is read and decided:
    // the address the Review queue's Skills tab opens.
    link: (e, namespace) =>
      e.revision === null
        ? null
        : {
            view: "skills",
            query: reviewQuery(namespace, e.target_key, e.revision),
            name: `Open the draft of ${e.label} on its Changes tab`,
          },
    // The Skills page's word for a draft.
    stateWords: (state) => revisionState(state).label,
    fact: (e) => (e.revision === null ? null : `revision ${e.revision}`),
  },
  stale_section: {
    label: docsText("ui.worklist.stale_section"),
    // The document in the Library, at the callout of the section's mark.
    link: (e) => ({
      view: "knowledge",
      query: { doc: e.target_key, mark: e.ref },
      name: docsText("ui.worklist.open_section", { section: e.label, uri: e.target_key }),
    }),
    // The worst state of the mark's open anchors.
    stateWords: stateWord,
  },
  document_draft: {
    label: docsText("ui.review.tab"),
    // The Library's review of the draft, over its document.
    link: (e, namespace) =>
      e.ref
        ? {
            view: "knowledge",
            query: reviewDraftQuery(namespace, e.target_key, e.ref),
            name: docsText("ui.review.worklist_link", { uri: e.label }),
          }
        : null,
  },
  stale_term: {
    label: docsText("ui.worklist.stale_term"),
    // Settings → Structure filtered to possibly stale terms, at the term's row, which the
    // arrival focuses once the page draws it.
    link: (e) => ({
      view: "setup",
      query: { tab: "structure", term: e.target_key, filter: "stale" },
      name: docsText("ui.worklist.open_term", { term: e.label }),
      arriveFocus: `term:${e.target_key}`,
    }),
    // The worst state of the term's stale refs.
    stateWords: stateWord,
  },
  stale_verification: { label: "Stale verifications", opens: "drawer" },
  suite_draft: {
    label: SUITE_DRAFTS,
    // The suite on Regression suites, where an admin takes or dismisses its drafts. The
    // query holds the suite alone: the card lists the suites of the namespace it read.
    link: (e) => (e.ref ? { view: "admin:suites", query: { suite: e.ref }, name: openSuiteName(e.ref) } : null),
    // A suite is named by its name; its label holds how many of its drafts wait.
    name: (e) => e.ref,
    stateWords: () => WAITING_FOR_REVIEW,
  },
  upstream_changed: {
    label: "Upstream changes",
    // The Upstream changes tab, showing the changed upstream alone, where a person settles.
    link: (e) =>
      e.upstream
        ? {
            view: "admin:review_queue",
            query: { tab: "upstream", upstream: e.upstream.key },
            name: `Open the changes to ${e.upstream.key} in the Review queue`,
          }
        : null,
  },
  entity_suggestion: {
    label: "Entity suggestions",
    // The Entity suggestions tab, where a namespace admin decides each pair.
    link: () => ({
      view: "admin:review_queue",
      query: { tab: "entity_suggestions" },
      name: "Open the entity suggestions in the Review queue",
    }),
    // An entry is an entity kind, labelled by its name, with its open suggestions.
    stateWords: () => "Waiting for a namespace admin",
    fact: (e) => (e.open_count === undefined ? null : `${e.open_count} open`),
  },
  // A memory two or more people said is wrong in sessions that were served it.
  user_contradicted: { label: "Contradicted by the user", opens: "drawer" },
};

const specOf = (kind: string): KindSpec | null => (Object.hasOwn(KINDS, kind) ? KINDS[kind] : null);

/** A wire name as words; a name of underscores alone shows as it is. */
export const kindWords = (kind: string) => sentenceCase(kind.replace(/_/g, " ").trim()) || kind;

/** A kind's heading: the card's label for a kind it knows, else the kind's words. */
export const worklistKindLabel = (kind: string) => specOf(kind)?.label ?? kindWords(kind);

const openQueue = (query: Record<string, string>) => useStore.getState().navigate("admin:review_queue", { query });

/** Opens an entry's address: a Library document through the store, which opens it once the
 *  page lists it; a draft's review, and any other address, by a navigation, whose `doc`
 *  opens the document the same way. */
function openLink({ view, query, arriveFocus }: EntryLink) {
  const store = useStore.getState();
  if (view === "knowledge" && query.doc && !query.draft) store.openDocument(query.doc, { mark: query.mark });
  else store.navigate(view, arriveFocus ? { query, arriveFocus } : { query });
}

/** The rows a kind shows at rest: the count the assistant's connection lists, so the card
 *  and an answer show the same head of a kind. "Show the other N listed" shows the rest of
 *  a kind the card read whole; List all reads the rest of one it did not. */
const FIRST_ROWS = 5;

/** One row of a kind: a memory row, keyed by its id, or an entry, keyed by its whole
 *  address (a memory and a document can share a key). */
type KindRow = { key: string; item: WorklistItem } | { key: string; entry: WorklistEntry };

const ROWS: ShowMoreRows<KindRow> = {
  key: (row) => row.key,
  rows: (list) =>
    [...(list?.querySelectorAll<HTMLElement>("li[data-row]") ?? [])].map((li) => [
      li.dataset.row ?? "",
      li.querySelector<HTMLElement>("button") ?? li,
    ]),
};

/** An answer's list field; a missing one, or one that is not a list, is empty. */
const listOf = <T,>(value: T[] | undefined): T[] => (Array.isArray(value) ? value : []);

/** The rows an answer lists of one kind: its memory rows, else its entries. */
function rowsOf(answer: NamespaceWorklist, kind: string): KindRow[] {
  const items = answer.items.filter((i) => i.kind === kind);
  if (items.length > 0) return items.map((item) => ({ key: item.memory_id, item }));
  return listOf(answer.entries)
    .filter((e) => e.kind === kind)
    .map((entry) => ({
      // An `upstream_changed` row has an entry per upstream and relation it rests on.
      key: JSON.stringify([
        entry.kind,
        entry.target_kind,
        entry.ref,
        entry.agent,
        entry.target_key,
        entry.upstream?.key,
        entry.upstream?.relation,
      ]),
      entry,
    }));
}

/** The window an answer's served counts cover, in words. */
const periodOf = (answer: NamespaceWorklist) => `the last ${answer.window_days} days`;

/** Who looks after a row, in the Stewardship tab's words; null for an answer without the
 *  field. An empty steward is "none", and a null one was not read. */
function stewardLine(
  row: Pick<WorklistItem, "steward" | "responsible" | "steward_problem">,
  answer: NamespaceWorklist,
): string | null {
  const { steward, responsible, steward_problem: problem } = row;
  if (steward === undefined) return null;
  if (steward === null) return "Steward: not available";
  if (steward === "") {
    const fallback = answer.fallback_steward;
    return fallback && !answer.fallback_problem
      ? `No steward; the namespace's fallback is ${stewardName(fallback)}`
      : "No steward";
  }
  const said = [`Steward ${stewardName(steward)}`];
  if (problem) said.push(problemLabel(problem));
  if (!responsible) said.push("nobody can act");
  else if (responsible !== steward) said.push(`falls to ${stewardName(responsible)}`);
  return said.join(" · ");
}

/** The runs a row's key was served to, by whether the answer could read them; null for
 *  an answer that says nothing of runs. A number the server did not read is words. */
function runsPart(item: WorklistItem, evidence: NamespaceWorklist["runs_evidence"]): string | null {
  if (evidence === "not_recorded") return "runs: not recorded";
  if (evidence === "unavailable") return "runs: not available";
  const { runs, grades, runs_readable: readable, runs_examined: examined } = item;
  if (evidence !== "recorded" || runs == null) return null;
  if (runs === 0) return "no run";
  const count = `${runs.toLocaleString()} ${runs === 1 ? "run" : "runs"}`;
  if (!grades || readable == null || examined == null) return count;
  const said = [
    `${count}: ${grades.pass.toLocaleString()} passed, ${grades.fail.toLocaleString()} failed, ${grades.ungraded.toLocaleString()} ungraded of ${readable.toLocaleString()} readable here`,
  ];
  if (item.runs_sampled) said.push(`(newest ${examined.toLocaleString()} examined)`);
  if (readable !== examined)
    said.push(
      `· ${readable.toLocaleString()} of ${examined.toLocaleString()} examined runs are stored in this namespace`,
    );
  return said.join(" ");
}

/** `namespace` is the conversation's, which the rows were read in: the link to the admin's
 *  page shows only to an admin of it. `blocked` is why the card's read cannot run for the
 *  person now, which List all shows as its reason. */
export function WorklistBody({
  result,
  namespace,
  blocked,
}: {
  result: NamespaceWorklist & LastCorrectionRead;
  namespace: string;
  blocked: string | null;
}) {
  const whoami = useStore((s) => s.whoami);
  const mine = useStore((s) => s.myNamespaces);
  const linked = useCardLinked();
  const admin = isNamespaceAdmin(whoami, mine, namespace);
  const waiting = result.kinds.filter((k) => k.total > 0);
  const notListed = listOf(result.not_listed);
  const notes = listOf(result.degraded);
  return (
    <div className="space-y-3">
      <DegradedNotes notes={notes} />
      {waiting.length === 0 ? (
        <p className="text-sm text-text-muted" role="status">
          {/* A kind that was not read, or a note, is never an empty namespace. */}
          {notListed.length > 0
            ? "Nothing waits in the kinds you can list."
            : notes.length > 0
              ? NOTHING_IN_WHAT_WAS_READ
              : "Nothing waits for a decision in this namespace."}
        </p>
      ) : (
        <>
          {!result.served_recorded && (
            <p className="text-xs text-text-muted">
              No agent read is recorded in this namespace in {periodOf(result)}; the order is by last write.
            </p>
          )}
          {waiting.map((k) => (
            <KindSection
              key={k.kind}
              kind={k}
              namespace={namespace}
              answer={result}
              shownNotes={notes}
              blocked={blocked}
            />
          ))}
          {/* What each number counts, with the server's own sentence on what it covers. */}
          <div className="space-y-0.5 text-xs text-text-muted leading-relaxed" data-legend>
            <p>Served counts reads that returned the key. {result.served_covers}</p>
            <p>
              Runs counts the runs those reads belonged to; passed, failed and ungraded are the grades of the runs
              stored in this namespace. {result.graded_covers}
            </p>
            <p>Used and harm are what agents reported about the row itself, over all time.</p>
          </div>
        </>
      )}
      <LastCorrection read={result} admin={admin} />
      {notListed.map((k) => (
        <NotListedLine key={k.kind} kind={k} />
      ))}
      {admin ? (
        linked && (
          <Link component="button" type="button" size="sm" onClick={() => openQueue({ tab: "conflicts" })}>
            Open in Review queue
          </Link>
        )
      ) : (
        <p className="text-xs text-text-muted">
          A namespace admin resolves conflicts and decides proposals in the Review queue.
        </p>
      )}
    </div>
  );
}

/** The newest correction the card's read found: where it stands, how many of its plan's
 *  changes are published, what it cost and when it last changed. An admin's read lists
 *  the namespace's corrections and anyone else's their own, and the words say which.
 *  Nothing is shown for a read that did not ask: the kind was not listed for the caller.
 *  On a linked card the line opens the correction's record. */
function LastCorrection({ read, admin }: { read: LastCorrectionRead; admin: boolean }) {
  const linked = useCardLinked();
  const row = read.last_correction;
  if (read.last_correction_unread)
    return (
      <p className="text-xs text-text-muted" data-last-correction>
        Last correction: could not be read.
      </p>
    );
  if (row === undefined) return null;
  if (row === null)
    return (
      <p className="text-xs text-text-muted" data-last-correction>
        {admin ? "No correction has run." : "You have opened no correction."}
      </p>
    );
  const outcome = outcomeWords(row, true);
  const applied = row.applied_items ?? 0;
  return (
    <p className="text-xs text-text-muted tabular" data-last-correction>
      {admin ? "Last correction" : "Your last correction"}:{" "}
      {linked ? (
        <Link
          component="button"
          type="button"
          size="sm"
          className="min-h-9 pointer-coarse:min-h-11"
          onClick={() => openQueue(correctionQuery(row.correction_id))}
          // The name holds the link's visible text: the outcome is what the line is for.
          aria-label={`${outcome}: open the correction ${row.correction_id} in the Review queue`}
        >
          {outcome}
        </Link>
      ) : (
        outcome
      )}
      {applied > 0 && ` · ${fmtInt(applied)} of ${fmtInt(row.plan_items ?? 0)} published`}
      {!!row.cost_usd && row.cost_usd > 0 && ` · ${usd(row.cost_usd)}`} · changed <ListTime time={row.updated_at} />
    </p>
  );
}

/** A kind the answer did not read for the caller, with no number: nothing says whether
 *  anything of it waits. The card's Read again is the retry. */
function NotListedLine({ kind: k }: { kind: WorklistNotListed }) {
  return (
    <p className="text-xs text-text-muted" data-not-listed={k.kind}>
      {worklistKindLabel(k.kind)}:{" "}
      {k.cause === "role" ? `not shown to your role (needs ${k.listing_role}).` : "could not be read."}
    </p>
  );
}

/** What stands beside a kind's heading: its count, or its floor in words when the kind's
 *  read stopped at a scan cap. How many of it show is the line under its rows. */
function countOf(k: WorklistKind): { count?: number; caption?: string } {
  return k.capped ? { caption: totalWords(k) } : { count: k.total };
}

/** The text of the questions `asked` names (an inbox and a task id each), by task id: one
 *  `task.list` per inbox of its open questions for the caller, as the worklist lists them,
 *  shared for 30 s by every section that asks. An inbox whose read misses a question, as
 *  one asked since the shared read was made, is read once more past the cache. A read in
 *  flight is not stopped when the section leaves, since another may have joined it: its
 *  late answer is dropped. A question no read finds, or whose read fails, keeps its inbox
 *  as its name. */
function useQuestionTexts(
  org: string,
  namespace: string,
  asked: readonly { inbox: string; ref: string }[],
): ReadonlyMap<string, string> {
  const [texts, setTexts] = useState<ReadonlyMap<string, string>>(new Map());
  const key = asked.map((q) => `${q.inbox}\t${q.ref}`).join("\n");
  useAbortableEffect(
    async (_signal, live) => {
      if (!key) return;
      const refs = new Map<string, string[]>();
      for (const line of key.split("\n")) {
        const [inbox, ref] = line.split("\t");
        refs.set(inbox, [...(refs.get(inbox) ?? []), ref]);
      }
      const read = (inbox: string, fresh: boolean) => {
        // The slash ends the inbox, so the key is no prefix of another inbox's.
        const cached = `question-text:${org}/${namespace}/${inbox}/`;
        if (fresh) invalidateShared(cached);
        return shared(cached, 30_000, () =>
          listTasks(
            { org, namespace },
            {
              inbox,
              kinds: ["question"],
              statuses: [...OPEN_STATUSES],
              forMe: true,
              // The most the worklist lists of a kind, in its order: a question's priority is
              // fixed, so the queue order is the oldest first, as the worklist's.
              limit: WORKLIST_MAX_LIMIT,
              fields: ["task_id", "title"],
            },
          ),
        );
      };
      const found = new Map<string, string>();
      const readAll = async (inboxes: string[], fresh: boolean) => {
        const reads = await Promise.allSettled(inboxes.map((inbox) => read(inbox, fresh)));
        // The inboxes whose read answered without one of their questions.
        return inboxes.filter((inbox, n) => {
          const r = reads[n];
          if (r.status === "rejected") return false;
          for (const t of r.value.tasks) if (t.title) found.set(t.task_id, t.title);
          return (refs.get(inbox) ?? []).some((ref) => !found.has(ref));
        });
      };
      const missed = await readAll([...refs.keys()], false);
      if (!live()) return;
      setTexts(new Map(found));
      if (missed.length === 0) return;
      await readAll(missed, true);
      if (live()) setTexts(new Map(found));
    },
    [org, namespace, key],
  );
  return texts;
}

/** One kind's section. A kind the card read whole shows its first rows and the rest on
 *  request. A kind that holds more than the card read (`truncated`) says how many of it
 *  show beside List all, which reads that kind alone in the scope the card's answer names:
 *  the answer that lands replaces the section's entry, rows and the fields a row reads from
 *  its answer, and a read that fails replaces nothing. The read is the section's own state
 *  and is stopped when the section leaves. */
export function KindSection({
  kind: first,
  namespace,
  answer: firstAnswer,
  shownNotes,
  blocked,
}: {
  kind: WorklistKind;
  namespace: string;
  /** The card's answer: a row reads the fallback steward and the run evidence from it. */
  answer: NamespaceWorklist;
  /** The notes the card already shows above its sections. */
  shownNotes: string[];
  blocked: string | null;
}) {
  const { prefix, level } = useCardSection();
  // The List all answer that holds the kind, once one landed.
  const [all, setAll] = useState<NamespaceWorklist | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const reading = useRef<AbortController | null>(null);
  useEffect(() => () => reading.current?.abort(), []);
  const answer = all ?? firstAnswer;
  const k = all?.kinds.find((x) => x.kind === first.kind) ?? first;
  const rows = rowsOf(answer, k.kind);
  const spec = specOf(k.kind);
  const texts = useQuestionTexts(
    answer.org,
    namespace,
    spec?.questionText
      ? rows.flatMap((r) => ("entry" in r && r.entry.ref ? [{ inbox: r.entry.label, ref: r.entry.ref }] : []))
      : [],
  );
  const label = worklistKindLabel(k.kind);
  const id = `${prefix}-worklist-${k.kind}`;
  // With no served read recorded, a count of 0 is not the row's own.
  const served = answer.served_recorded ? periodOf(answer) : null;
  const more = useShowMore(rows, FIRST_ROWS, ROWS);
  // List all, or Retry, stands under the rows until an answer lands.
  const offered = k.truncated && all === null;
  // The five-row fold opens where List all cannot bring the rest: a failed read, or a
  // reason that is settled. A role still loading keeps the fold, so a card restored at
  // page load does not draw every row and fold back when the role lands.
  const open = failed || (blocked !== null && blocked !== ROLE_LOADING);
  const shown = !k.truncated && all === null ? more.shown : offered && !open ? rows.slice(0, FIRST_ROWS) : rows;
  // A landed read removes the button, which held the focus: the first row it added takes
  // it, else the last row, else the heading. A failed read keeps the button and the focus.
  const markShown = useLastPageFocus({
    loading: busy,
    more: offered,
    rows: () => ROWS.rows(more.list.current),
    fallback: () => document.getElementById(id),
  });
  const listAll = () => {
    if (reading.current) return;
    const mine = new AbortController();
    reading.current = mine;
    markShown(shown.map((row) => row.key));
    setBusy(true);
    const settle = (landed: NamespaceWorklist | null) => {
      // The section left, or the card was read again: a late answer draws nothing.
      if (mine.signal.aborted) return;
      reading.current = null;
      if (landed) setAll(landed);
      setFailed(landed === null);
      setBusy(false);
    };
    namespaceWorklist(
      { org: firstAnswer.org, namespace: firstAnswer.namespace },
      { kinds: [k.kind], limit: WORKLIST_MAX_LIMIT, signal: mine.signal },
    ).then(
      (full) => {
        // An answer that did not read the kind, or does not hold it, replaces nothing.
        const read =
          Array.isArray(full?.kinds) &&
          Array.isArray(full.items) &&
          full.kinds.some((x) => x.kind === k.kind) &&
          !listOf(full.not_listed).some((x) => x.kind === k.kind);
        settle(read ? full : null);
      },
      () => settle(null),
    );
  };
  const total = totalWords(k);
  return (
    <section aria-labelledby={id} className="space-y-1.5" data-kind={k.kind}>
      <SectionHeading id={id} level={level} label={label} {...countOf(k)} focusable />
      <p className="text-xs text-text-muted">{k.reason}</p>
      {/* What the List all answer left out, where the card does not already say it. */}
      {all !== null && <DegradedNotes notes={listOf(all.degraded).filter((note) => !shownNotes.includes(note))} />}
      <ul ref={more.list} className="space-y-1.5" aria-label={label}>
        {shown.map((row) =>
          "item" in row ? (
            <Row
              key={row.key}
              rowKey={row.key}
              item={row.item}
              opens={spec?.opens ?? null}
              answer={answer}
              served={served}
            />
          ) : (
            <EntryRow
              key={row.key}
              rowKey={row.key}
              entry={row.entry}
              spec={spec}
              namespace={namespace}
              answer={answer}
              title={spec?.questionText ? texts.get(row.entry.ref) : undefined}
            />
          ),
        )}
      </ul>
      {!k.truncated && all === null && more.moreLabel && (
        <Link component="button" type="button" size="sm" onClick={more.showMore}>
          Show the other {rows.length - shown.length} listed
        </Link>
      )}
      {k.truncated && (
        <div className="flex flex-wrap items-center gap-x-3 text-xs text-text-muted" data-cut>
          <p role="status">
            {offered
              ? `${showing(shown.length, total)}${failed ? `. ${REST_UNREAD}` : ""}`
              : showingFirst(shown.length, total)}
          </p>
          {offered && (
            <Unavailable reason={blocked}>
              <BusyButton
                busy={busy}
                type="empty"
                htmlType="button"
                aria-label={failed ? retryName(label) : listAllName(label)}
                onClick={listAll}
              >
                {failed ? RETRY : LIST_ALL}
              </BusyButton>
            </Unavailable>
          )}
        </div>
      )}
    </section>
  );
}

function Row({
  rowKey,
  item,
  opens,
  answer,
  served,
}: {
  rowKey: string;
  item: WorklistItem;
  /** Where the key opens; null for a kind the card does not know. */
  opens: KindSpec["opens"] | null;
  answer: NamespaceWorklist;
  /** The window the served count covers, in words; null when no served read is recorded. */
  served: string | null;
}) {
  const inspect = useStore((s) => s.inspect);
  const linked = useCardLinked();
  // A proposal opens at its key on the Proposals tab, a duplicate on the Duplicates tab.
  const queued: { query: Record<string, string>; name: string } | null =
    opens === "proposal"
      ? {
          query: { tab: "proposals", key: item.memory_key },
          name: `Open proposal ${item.memory_key} in the Review queue`,
        }
      : opens === "duplicate"
        ? { query: { tab: "duplicates" }, name: `Open the duplicate ${item.memory_key} in the Review queue` }
        : null;
  const total = answer.served_total;
  // The window's numbers, which are the key's: its served reads, then the runs they
  // belonged to.
  const windowed: ReactNode[] = [];
  if (served !== null) {
    const to = `to ${item.served_agents.toLocaleString()} ${item.served_agents === 1 ? "agent" : "agents"}`;
    windowed.push(
      item.served_count === 0
        ? `No agent read in ${served}`
        : total == null
          ? `Served ${item.served_count.toLocaleString()}× ${to} in ${served}`
          : `Served ${item.served_count.toLocaleString()}× ${to}, of the namespace's ${total.toLocaleString()} reads in ${served}`,
    );
  }
  const runs = runsPart(item, answer.runs_evidence);
  if (runs !== null) windowed.push(runs);
  const steward = stewardLine(item, answer);
  // What the kind found on the row: it starts the line that holds the row's own facts.
  const state = itemState(item.state);
  const found: ReactNode[] = state === null ? [] : [state];
  // The row's own numbers, over all time.
  const facts: ReactNode[] = [];
  if (item.used_count > 0 || item.harm_count > 0)
    facts.push(
      `used ${item.used_count.toLocaleString()}×, harm ${item.harm_count.toLocaleString()}× (this row, all time)`,
    );
  facts.push(
    <>
      last written <ListTime time={item.updated_at} />
    </>,
  );
  // Every kind's item carries who verified the row; it is this kind's reason to wait.
  if (item.kind === "stale_verification" && item.verified_by)
    facts.push(
      <>
        verified by {item.verified_by} <ListTime time={item.verified_at} />
      </>,
    );
  return (
    // The row takes the focus when "Show the other N listed" or List all added it and it
    // holds no link.
    <li className="text-sm" data-row={rowKey} tabIndex={-1}>
      <div className="flex flex-wrap items-center gap-x-2">
        {opens === "drawer" ? (
          // Opened under its whole writer identity: memory.get reads a row by it, and a key
          // may have a live copy under another.
          <CardKey
            memoryKey={item.memory_key}
            onInspect={(k) => inspect(k, { agent: item.agent, userId: item.user_id, sessionId: item.session_id })}
          />
        ) : queued && linked ? (
          <Link
            component="button"
            type="button"
            size="sm"
            className="min-h-9 max-w-full pointer-coarse:min-h-11"
            onClick={() => openQueue(queued.query)}
            aria-label={queued.name}
          >
            <span className="font-mono text-xs break-all text-left">{item.memory_key}</span>
          </Link>
        ) : (
          <span className="font-mono text-xs break-all text-text">{item.memory_key}</span>
        )}
        {linked && !!item.runs && (
          // The drawer opens under the row's writer identity on the section that lists
          // the runs the person may read; the section makes its own read.
          <Link
            component="button"
            type="button"
            size="sm"
            className="min-h-9 pointer-coarse:min-h-11"
            onClick={() => {
              useStore.setState({ inspectedSection: "served" });
              inspect(item.memory_key, { agent: item.agent, userId: item.user_id, sessionId: item.session_id });
            }}
            aria-label={`Runs ${item.memory_key} was served to`}
          >
            Runs
          </Link>
        )}
        <AgentBadge agent={item.agent} />
        {item.user_id !== "-" && <NameBadge name={`user ${item.user_id}`} />}
        {item.session_id !== "-" && <NameBadge name={`session ${item.session_id}`} />}
        {item.sensitivity === "high" && <Badge text="high sensitivity" state="neutral" size="sm" />}
      </div>
      {steward !== null && (
        <p className="text-xs text-text-muted break-all" data-steward>
          {steward}
        </p>
      )}
      {/* The version is a nanosecond stamp a JavaScript number cannot hold exactly: the row's
          writer tells two copies of a key apart. An answer that says nothing of the
          namespace's reads or of runs keeps its numbers on one line. */}
      {total == null && answer.runs_evidence == null ? (
        <Facts facts={[...found, ...windowed, ...facts]} />
      ) : (
        <>
          {windowed.length > 0 && <Facts facts={windowed} />}
          <Facts facts={[...found, ...facts]} />
        </>
      )}
    </li>
  );
}

/** One line of a row's facts, a middle dot between two. */
function Facts({ facts }: { facts: ReactNode[] }) {
  return (
    <p className="text-xs text-text-muted tabular">
      {facts.map((fact, i) => (
        <span key={i}>
          {i > 0 && " · "}
          {fact}
        </span>
      ))}
    </p>
  );
}

/** A waiting thing that is not a memory row: its label, then its key when the label does
 *  not hold it, its agent, the fact its kind names, its state in words and since when
 *  it waits. A kind that names its entries otherwise shows that name, and the label, when
 *  it holds one, after the state. It shows no count and no value, and a revision number
 *  only for a kind that names one. */
function EntryRow({
  rowKey,
  entry,
  spec,
  namespace,
  answer,
  title,
}: {
  rowKey: string;
  entry: WorklistEntry;
  spec: KindSpec | null;
  namespace: string;
  answer: NamespaceWorklist;
  /** The text of the task the entry names, once its section read it. */
  title?: string;
}) {
  const linked = useCardLinked();
  // Stewardship addresses a memory or a document: an entry of another target has no line.
  const steward =
    entry.target_kind === "memory" || entry.target_kind === "document" ? stewardLine(entry, answer) : null;
  const link = spec?.link?.(entry, namespace) ?? null;
  const fact = spec?.fact?.(entry) ?? null;
  const named = title ?? spec?.name?.(entry);
  const label = named ?? spec?.labelWords?.(entry.label) ?? entry.label;
  return (
    <li className="text-sm" data-row={rowKey} tabIndex={-1}>
      <div className="flex flex-wrap items-center gap-x-2">
        {link && linked ? (
          <Link
            component="button"
            type="button"
            size="sm"
            className="min-h-9 max-w-full pointer-coarse:min-h-11"
            onClick={() => openLink(link)}
            // The name holds the visible text, a title too.
            aria-label={title ? `${link.name}: ${title}` : link.name}
          >
            <span className={`${title ? "break-words" : "break-all"} text-left`}>{label}</span>
          </Link>
        ) : (
          <span className={`${title ? "break-words" : "break-all"} text-text`}>{label}</span>
        )}
        {/* A label that holds the key, as a dispute's names hold the first, says it already.
            A label that is a wire word, as a report's kind is, is never the key. A task's id
            tells a person nothing. */}
        {!!entry.target_key &&
          named === undefined &&
          !spec?.questionText &&
          (!!spec?.labelWords || !entry.label.includes(entry.target_key)) && (
            <span className="font-mono text-xs break-all text-text-muted">{entry.target_key}</span>
          )}
        {!!entry.agent && entry.agent !== "-" && <AgentBadge agent={entry.agent} />}
      </div>
      {steward !== null && (
        <p className="text-xs text-text-muted break-all" data-steward>
          {steward}
        </p>
      )}
      <p className="text-xs text-text-muted tabular">
        {fact !== null && `${fact} · `}
        {spec?.stateWords?.(entry.state) ?? kindWords(entry.state)}
        {named !== undefined && !!entry.label && ` · ${entry.label}`} · waiting since{" "}
        <ListTime time={entry.waiting_since} />
      </p>
    </li>
  );
}
