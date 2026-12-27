/**
 * The Loom assistant, asked as the client's token: `stream` yields an answer as it is
 * written (`loom.assistant.ask`, the op, returns one whole). It sends
 * `POST /v1/assistant/chat/completions`;
 * the server checks each citation the answer writes against Loom, as the caller, when
 * the answer ends. An answer that began is never resent: asking again is a new answer,
 * with its own spend. `namespaces` names more namespaces for the answer to read beside its
 * own, `audience` the reader it is written for: the answer reads only what that reader
 * may also read, `live: false` runs no live operation, and `charts: false` offers the
 * answer no chart. `citationRetry: true` gives a citation or name that fails its check one
 * correction turn, which voids the text yielded so far (`textRetry`), and
 * `requireQuotes: true` refuses an answer whose doc, memory or live citation carries no
 * verified quote. With `clarify: true` an answer to a question with two or more readings
 * may ask which one is meant, in place of answering (`answer.clarification`).
 *
 *     for await (const event of loom.assistant.stream({ namespace, question })) {
 *       if (event.type === "text") process.stdout.write(event.text);
 *       else if (event.type === "answer") console.log(event.answer.citations.filter((c) => c.verified));
 *     }
 *
 * `feedback` labels an answer's run (`answer.runId`) once its completion says it takes one
 * (`answer.completion.feedbackRecorded`).
 */

import {
  BackendUnavailable,
  classed,
  errorFromResponse,
  LoomError,
  NETWORK_ERROR_CODE,
  TimeoutError,
} from "./errors.js";
import { AUDIENCE_HEADER, missingFields, notAppliedError } from "./not-applied.js";
import { HEADER_TEXT } from "./runtime.js";
import { type SessionCapture, SessionProtectionUnavailable } from "./session-protection.js";
import { ASSISTANT_ROUTE, type Transport } from "./transport.js";

const FEEDBACK_OP = "assistant.feedback.submit";
/** How long one read of an answer waits by default: the answer is silent while one tool
 * call runs, and Node's fetch cuts a body read that waits longer than this anyway. */
export const DEFAULT_READ_TIMEOUT_MS = 300_000;
/** The fields of the request's `loom` object, each with the field of the answer only a
 *  server that applied it sends. */
const APPLIED: Readonly<Record<string, string>> = {
  namespaces: "namespaces_read",
  audience: "audience",
  live: "live",
};
/** The citation kinds that carry a quote: under `requireQuotes`, one of them without a quote
 *  shows the server did not apply the option. */
const QUOTED_KINDS: ReadonlySet<string> = new Set(["doc", "memory", "live"]);

/** One citation the answer wrote, whether Loom verified it, and why not. A verified
 *  citation also carries what the item of the read it matched holds; each such field is
 *  empty where the read carried none, and from an older server. */
export interface AssistantCitation {
  kind: "memory" | "doc" | "help" | "code" | "sql" | "live" | string;
  text: string;
  verified: boolean;
  reason: string;
  /** The memory key, document source, documentation page, code path or live operation it
   *  names ('' for sql). */
  ref: string;
  /** A verified help citation's section anchor on its page; '' otherwise. */
  anchor: string;
  /** The cited item's title; for a decision, the title of the source its quote is from. */
  title: string;
  /** The item's https link at its source; for a decision, its quote's link, at the quote's
   *  offset when the read places the quote on the recording it opens. */
  link: string;
  /** The date to show, ISO UTC: the modified date (for a decision, its said time), else the created one. */
  date: string;
  /** Which date `date` is: `created`, `modified` (for a decision, its said time), or '' for none. */
  dateKind: "created" | "modified" | "";
  /** When the item last changed at its source, ISO UTC; for a decision, its `decision.saidAt`. */
  modifiedAt: string;
  /** When the item was created at its source, ISO UTC. */
  createdAt: string;
  /** When its source last confirmed the copy current, ISO UTC. */
  syncedAt: string;
  /** The item's lifecycle status, such as `current` or `archived`. */
  status: string;
  /** How far readers may rely on the item's source, as graded. */
  authority: string;
  /** True when the read covered the cited item completely; for live, when the call answered
   *  every row. */
  complete: boolean;
  /** Where the cited passage sits in its item (its locator); null for none. */
  origin: Record<string, unknown> | null;
  /** The namespace the read found the item in. */
  namespace: string;
  /** The name of the source that wrote the item (for live, the live source it ran on), and
   *  its kind. */
  source: string;
  sourceKind: string;
  /** `chat` or `meeting` when the cited document is a discussion; '' otherwise. */
  discussion: "chat" | "meeting" | "";
  /** A discussion's topic as its store names it, such as a channel; '' when none. */
  topic: string;
  /** The item's tags, at most 20. */
  tags: string[];
  /** The passage of the cited item that a provider citation points at, else the start of its text, at most 200 characters. */
  snippet: string;
  /** For sql: the digest of the statement an insights.query read ran; '' for a knowledge.query read. */
  sqlDigest: string;
  /** For sql: the document sets an insights.query statement read, in name order; empty for a knowledge.query read. */
  docSets: AssistantCitationDocSet[];
  /** For live: the operation, as `<namespace>/<live source>/<operation>`; for a part of a
   *  composite read, `<namespace>/composite/<name>#<part>`. */
  operation: string;
  /** For live: the operation's title, when the answer offered the operation; '' otherwise. */
  operationTitle: string;
  /** For live: the digest of the operation and its bound parameters; for a part of a
   *  composite read, the composite's approved digest, which covers no parameters. */
  parameterDigest: string;
  /** For live: when the live source read the rows, ISO UTC; '' otherwise. */
  fetchedAt: string;
  /** For live: how many rows the call's reply carried; null otherwise. */
  rowCount: number | null;
  /** The quote a doc, memory or live citation ends with, as written; '' for none. A verified
   *  citation's quote is in the text of the item it matched. */
  quote: string;
  /** For a citation of a decision, where it came from, its quote, who decided it and owns
   *  it, and the line to show; null for any other, and from an older server. Its `title`,
   *  `link` and `date` are then the quote's source title, its link at the quote's offset
   *  and when it was said. */
  decision: CitationDecision | null;
}

/** The decision a verified memory citation names, as the read it matched served it. A text
 *  field the read did not carry is ''. */
export interface CitationDecision {
  /** Where the decision came from: `meeting`, `chat`, `document` or `recorded`. */
  origin: string;
  /** The title of the source the decision's quote is from, on one line. */
  sourceTitle: string;
  /** Who said the decision's quote, as the source labels them. */
  speaker: string;
  /** When the quote was said, else when the decision was made, ISO UTC. */
  saidAt: string;
  /** Milliseconds into the recording where the quote starts; null for none. */
  offsetMs: number | null;
  /** The recording file `offsetMs` counts from, 1-based, when there are several; 0 for one
   *  file or none, and for file 1 when only a search hit gives the quote. */
  recordingFile: number;
  /** Who made the decision, as its row names them. */
  decisionMaker: string;
  /** How the decision maker is known: `stated`, `field`, `asserted`, `reviewed` or `self`;
   *  `field` and `asserted` are leads no person confirmed. '' with no decision maker. */
  decisionMakerBasis: string;
  /** Whether the decision maker resolved to a person the reader can read; the line quotes a
   *  name that did not. */
  decisionMakerResolved: boolean;
  /** Who carries the decision out, as its row names them. */
  owner: string;
  /** How the owner is known: `stated`, `field`, `asserted` or `reviewed`; `field` and
   *  `asserted` are leads no person confirmed. '' with no owner. */
  ownerBasis: string;
  /** Whether the owner resolved to a person the reader can read; the line quotes a name that
   *  did not. */
  ownerResolved: boolean;
  /** The memory version the citation names, as a decimal string. */
  version: string;
  /** The line every client shows; each name and title in it is folded to NFKC, without
   *  double quotes, semicolons or their look-alikes, and cut to 80 characters. */
  line: string;
}

/** One document set a sql citation's statement read: every filter of the set as the op
 *  applied it (empty or false when not sent), and what the answer reported the set held. */
export interface AssistantCitationDocSet {
  /** The statement read it as `docs_<name>`. */
  name: string;
  /** The literal text its documents hold (`contains`); '' for none. */
  predicate: string;
  /** True when `predicate` matched whole identifiers only. */
  containsWhole: boolean;
  /** The words its documents hold (`query`); '' for none. */
  query: string;
  /** With `query`: any word kept a document, or all of them. */
  match: "any" | "all";
  /** The tags its documents carry: one of them, or each with `tagsEvery`. */
  tags: string[];
  /** True when its documents carry every tag of `tags`. */
  tagsEvery: boolean;
  /** The address prefixes its documents start with (`uri_prefix`). */
  prefix: string[];
  /** The sources its documents came from; empty for all. */
  sources: string[];
  /** The kinds of source its documents came from; empty for all. */
  kinds: string[];
  /** The dates its documents fall between, ISO UTC ('' for no bound), by the `modified` or
   *  `created` date; null for no date filter. */
  window: { since: string; until: string; date: "modified" | "created" } | null;
  /** How many documents it held. */
  documents: number;
  /** True when more documents matched than it held. */
  truncated: boolean;
  /** Why it held fewer: `cap` or `deadline`; '' when it held every match. */
  cut: string;
}

/** How far an answer rests on what Loom holds: `supported`, `unsupported`, `unchecked` or
 *  `none`, as docs/architecture/assistant.md#support defines them; a value this SDK does
 *  not know, or none from an older server, reads as `unchecked`. */
export type AssistantSupport = "supported" | "unsupported" | "unchecked" | "none";

/** One step of the answer. */
export interface AssistantStep {
  /** The op it called; "" for a step the server took itself, such as starting the text. */
  op: string;
  ok: boolean;
  /** Who started it: `host_context`, `model_tool` or `host`. */
  origin: string;
  durationMs: number;
  /** Such as `searching`, `reading` or `answering`. */
  phase: string;
  /** One line of at most 80 characters, such as "Searching Issues, Wiki" or "A read failed". */
  label: string;
  /** The statement an `insights.query` or `knowledge.query` step ran: for `insights.query`
   *  the SQL with one comment line per document set leading it, for `knowledge.query` the
   *  statement its plan compiled to; '' on any other step and from an older server. */
  statement: string;
}

/** The tokens of an answer's model turns, summed: input read uncached, output, input read
 *  from and written to the provider's cache, and reasoning (null unless every turn reported
 *  a count). */
export interface AssistantUsage {
  input: number;
  output: number;
  cacheRead: number;
  cacheWrite: number;
  reasoning: number | null;
}

/** How an answer ran. `costUsd` is null when the cost is unknown, never 0 for unknown;
 *  `costStatus` says how sure it is (a value this SDK does not know reads as `unknown`).
 *  `effortApplied`: a model turn was sent with a reasoning effort (false from an older server).
 *  `outcome` is what a client does with the answer: `ok`, `ok_partial`, `ok_unsupported`,
 *  `no_answer` or `needs_choice`. */
export interface AssistantCompletion {
  costUsd: number | null;
  costStatus: "reported" | "estimated" | "unknown";
  /** From the answer's start to its end. */
  durationMs: number;
  /** From the request's arrival to the answer's start. */
  queueMs: number;
  usage: AssistantUsage;
  /** The answer's model turns. */
  steps: number;
  toolCalls: number;
  runId: string;
  model: string;
  requestId: string;
  effortApplied: boolean;
  outcome: string;
  /** Whether the request's turn key was checked: false when the server could not check it
   *  and answered anyway; absent when the request sent no key or the server reads none. */
  turnKeyChecked?: boolean;
  /** Whether the run takes a label (`feedback`); absent from a server that does not say,
   *  which predates answer feedback. */
  feedbackRecorded?: boolean;
  /** The characters a label's note may hold then, 0 when the run takes none; absent with
   *  `feedbackRecorded`. */
  feedbackNoteChars?: number;
}

/** A call the answer asked for after it wrapped up, which was not sent: its op and the label
 *  its step would have had, such as "Searching memories". */
export interface AssistantNotChecked {
  op: string;
  label: string;
}

/** What an answer did with the earlier turns sent in `history` to fit the server's history
 *  budget: the turns the model read, whole or cut (`read`), those left out, and how many of
 *  those read were cut. The counts cover the turns that hold text; one with none is dropped
 *  and in no count. */
export interface AssistantHistoryUsed {
  read: number;
  leftOut: number;
  cut: number;
}

/** One chart the answer declared over the rows of one of its own query results: its title
 *  (ending " (lower bound)" when a count it plots is at least the one shown), its mark,
 *  the result columns on `x` and `y` and the one that splits the rows into series (`color`,
 *  null for one series), the digest of the result it plots (`receipt`), how many rows it
 *  plots (`points`), and `spec`, a Vega-Lite v5 spec whose inline values are those rows,
 *  unchanged. */
export interface AssistantChart {
  title: string;
  mark: "bar" | "line" | "point" | "arc" | (string & {});
  x: string;
  y: string;
  color: string | null;
  receipt: string;
  points: number;
  lowerBound: boolean;
  spec: Record<string, unknown>;
}

/** A chart the answer declared and left out: its title and the reason, such as
 *  `unknown_receipt`, `missing_column` or `too_many_points`. */
export interface ChartDropped {
  title: string;
  reason: string;
}

/** What an answer asks in place of answering a question with two or more readings: one
 *  `question`, its `choices` in order, each a short `label` and the whole question it asks
 *  (`value`, to send as the next question when the person picks it), and the index of the
 *  recommended one. */
export interface AssistantClarification {
  question: string;
  choices: { label: string; value: string }[];
  recommended: number;
}

/** The whole answer; `runId` is the `run_id` of its ledger rows. */
export interface AssistantAnswer {
  text: string;
  runId: string;
  model: string;
  citations: AssistantCitation[];
  support: AssistantSupport;
  promptTokens: number;
  completionTokens: number;
  /** Op and LOOM_* names the answer wrote that the server neither serves nor documents. */
  unknownNames: string[];
  /** What it did, oldest first, each with its label: every step, the server's own (`origin`
   *  `host`) included, so a streamed answer that made no call still has its answering step.
   *  [] only from an older server, whose steps carry no label. Keep those with
   *  `origin !== "host"` for the calls alone. */
  steps: AssistantStep[];
  /** `steps` lists only the run's first steps. */
  stepsCut: boolean;
  /** What its searches covered, one entry per distinct set of filters, such as "all sources"
   *  or "team-wiki (kind wiki; created since 2026-01-01)"; [] from an older server. */
  searched: string[];
  /** The union of its searches' coverage blocks (`complete`, `legs`, `sources`, `summary` and
   *  the rest); null when it made no search that reports one, and from an older server. */
  coverage: Record<string, unknown> | null;
  /** How it ran; null from an older server. */
  completion: AssistantCompletion | null;
  /** The options sent that the server did not read, such as `loom.colour`; the answer stands
   *  without them. A server that predates options sends no completion, so with `completion`
   *  null the options sent may not have been read. */
  ignoredArgs: string[];
  /** The answer was asked to finish from what it held before a budget ran out, so its
   *  reading stopped early; false from an older server. */
  wrappedUp: boolean;
  /** The calls it asked for after that, which were not sent; [] from an older server. */
  notChecked: AssistantNotChecked[];
  /** What it did with the earlier turns to fit its history budget; null from a server that
   *  predates fitting, which reads no `name` or `speaker` and refuses a history over its
   *  context bound. */
  historyUsed: AssistantHistoryUsed | null;
  /** The namespaces it read: its own first, then each one of its set (those named, or
   *  its namespace's default answer set) its caller (and its audience) may read; [] from
   *  an older server. */
  namespacesRead: string[];
  /** How many namespaces of its set it left out, never which. */
  namespacesUnreadCount: number;
  /** The audience it was written for, as the server reads it (stripped and lower-cased);
   *  '' for none. */
  audience: string;
  /** The `live` option it applied; null when none was sent. */
  live: boolean | null;
  /** The charts it declared over its own query results, in the order it declared them;
   *  [] from an older server and with `charts: false`. The text is the same either way. */
  charts: AssistantChart[];
  /** The charts it left out, each with why; [] from an older server. */
  chartsDropped: ChartDropped[];
  /** Why the outbound screen withheld an answer written for an audience wider than its
   *  asker, with no text, citation or chart: `block` (it held what the org keeps out of
   *  shared conversations) or `unavailable` (the screen could not run); '' when it did
   *  not, and from an older server. */
  screenWithheld: string;
  /** Under `clarify: true`, what the answer asks in place of answering a question with two
   *  or more readings; its `text` is then the question with the numbered choices, its
   *  `support` `none`. null for an answer, for one that is malformed, and from a server
   *  that predates the option. */
  clarification: AssistantClarification | null;
}

/** A label on an answer's run; `retracted` withdraws the caller's label. */
export type AnswerLabel = "correct" | "partly_correct" | "wrong" | "unsure" | "retracted";

/** What `feedback` answers: the label stored, whether a person or automation gave it, when,
 *  and what it opened for the namespace's maintainers. */
export interface AnswerFeedback {
  run_id: string;
  label: AnswerLabel;
  labeler_kind: string;
  recorded_at: string;
  /** The review drafts (open knowledge reports on the items the answer cited) the label
   *  holds, filed now or by an earlier send of it; 0 for any label but a person's `wrong`,
   *  and absent from an older server. */
  drafts_opened?: number;
  /** True when the label waits for the admins of the answer's namespace as an answer report
   *  (a person's thumbs-down with a note); absent from an older server. */
  answer_report?: boolean;
}

/** `textRetry`: the text yielded so far is void, and the answer writes it again; the
 *  answer's text holds only what follows. */
export type AssistantEvent =
  { type: "text"; text: string } | { type: "textRetry" } | { type: "answer"; answer: AssistantAnswer };

/** One earlier turn. `name` (at most 64 characters) and `speaker` (`asker`, `person` or `bot`
 *  for a user turn, `assistant` for an assistant one) are labels the model reads as data,
 *  never identity or authority. */
export interface AssistantTurn {
  role: "user" | "assistant";
  content: string;
  name?: string;
  speaker?: "asker" | "person" | "bot" | "assistant";
}

export interface AskInput {
  /** The namespace the answer reads; the token's default namespace when absent. */
  namespace?: string;
  question: string;
  /** The earlier turns, oldest first. The server fits them into a budget counted in UTF-8
   *  bytes, keeping the first user turn and the newest whole ones (`historyUsed`). */
  history?: AssistantTurn[];
  /** About how many characters the answer should be: a hint the model is told, never a cut. */
  answerChars?: number;
  /** The client's key for this question, 1 to 128 of A-Z, a-z, 0-9, `.`, `_`, `:` and `-`. A
   *  second request with it while the answer runs, or within the server's window after it
   *  completed, throws `AnswerAlreadyStarted` with that answer's `runId`. */
  turnKey?: string;
  /** Lowers the history budget, in UTF-8 bytes, not characters (at least 1,000). */
  historyBudgetChars?: number;
  /** How hard the model reasons, where its provider takes an effort; absent uses the
   *  deployment's effort, and a request may ask more or less. */
  effort?: "low" | "medium" | "high";
  /** More namespaces to read beside `namespace`; one the caller cannot read is left out
   *  and counted. Absent reads the namespace's default answer set, and [] the namespace
   *  alone. A server that did not read them throws `NotAppliedError` once the answer
   *  ends, in place of the answer. */
  namespaces?: string[];
  /** The reader the answer is written for (`group:<id>`, `everyone`, `public` or
   *  `user:<person>`): it reads only what that reader may read too. Sent in the
   *  `X-Loom-Audience` header as well as the body, so it must be printable ASCII: for a
   *  person whose address is not, send `user:<handle>`. A server that did not apply it
   *  throws `NotAppliedError` once the answer ends. */
  audience?: string;
  /** `false` runs no live operation. A server that did not apply it throws
   *  `NotAppliedError` once the answer ends. */
  live?: boolean;
  /** `false` offers the answer no chart; charts are on by default, so only `false` is sent. */
  charts?: boolean;
  /** `true` gives a citation or name that fails its check one correction turn, which the
   *  server runs only when asked: a `textRetry` event voids the text yielded before it. */
  citationRetry?: boolean;
  /** `true` refuses an answer whose doc, memory or live citation carries no verified quote.
   *  A server that did not apply it (such a citation without a quote) throws
   *  `NotAppliedError` once the answer ends. */
  requireQuotes?: boolean;
  /** `true` lets an answer to a question with two or more readings ask which one is meant,
   *  in place of answering (`answer.clarification`); off by default, so only `true` is sent.
   *  A server that predates the option answers as usual. */
  clarify?: boolean;
  signal?: AbortSignal;
  /** How long the request, and then each read, waits for data (`DEFAULT_READ_TIMEOUT_MS`). */
  readTimeoutMs?: number;
  /** Contributing conversations retained for an automatic invocation. */
  capture?: SessionCapture;
}

/** The methods bound to a transport; `LoomClient` merges them into `loom.assistant`. */
export interface AssistantChat {
  /** Each piece of the answer's text as it is written, then the answer. A refusal, or a failure after the answer began, throws its typed error. */
  stream(input: AskInput): AsyncGenerator<AssistantEvent, void, undefined>;
  /** Label one answer by its run id. The label is stored under the person the token stands
   *  for (or acts for), replaces the caller's earlier label on the run, and a run the caller
   *  cannot read answers 404. `org` defaults to the token's. */
  feedback(runId: string, label: AnswerLabel, opts?: { note?: string; org?: string }): Promise<AnswerFeedback>;
}

export function assistantChat(transport: Transport): AssistantChat {
  async function* stream(input: AskInput): AsyncGenerator<AssistantEvent, void, undefined> {
    // The audience rides a header too, which carries printable ASCII alone: one it cannot
    // carry is refused before anything is sent.
    if (input.audience && !(HEADER_TEXT.test(input.audience) && input.audience === input.audience.trim()))
      throw classed(
        new LoomError(
          `${ASSISTANT_ROUTE}: not sent: audience must be printable ASCII text with no space at either end`,
          { op: ASSISTANT_ROUTE },
        ),
        "input",
        false,
      );
    const options: Record<string, unknown> = {
      ...(input.answerChars === undefined ? {} : { answer_chars: input.answerChars }),
      ...(input.turnKey === undefined ? {} : { turn_key: input.turnKey }),
      ...(input.historyBudgetChars === undefined ? {} : { history_budget_chars: input.historyBudgetChars }),
      ...(input.effort ? { effort: input.effort } : {}),
      ...(input.namespaces === undefined ? {} : { namespaces: [...input.namespaces] }),
      ...(input.audience ? { audience: input.audience } : {}),
      ...(input.live === undefined ? {} : { live: input.live }),
      ...(input.charts === false ? { charts: false } : {}),
      ...(input.citationRetry ? { citation_retry: true } : {}),
      ...(input.requireQuotes ? { require_quotes: true } : {}),
      ...(input.clarify ? { clarify: true } : {}),
    };
    const body = {
      stream: true,
      messages: [...(input.history ?? []), { role: "user", content: input.question }],
      ...(Object.keys(options).length === 0 ? {} : { loom: options }),
    };
    const headers: Record<string, string> = input.namespace ? { "X-Loom-Namespace": input.namespace } : {};
    // In the header too: a server a release behind skips the `loom` object and would answer
    // for the caller alone, but refuses an audience header before it answers.
    if (input.audience) headers[AUDIENCE_HEADER] = input.audience;
    // One signal for the request: the caller's abort, or no data for `ms`.
    const ms = input.readTimeoutMs ?? DEFAULT_READ_TIMEOUT_MS;
    const cut = new AbortController();
    let idle = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    // Armed while the request or a read waits; held while the caller handles an event.
    const pause = () => clearTimeout(timer);
    const touch = () => {
      pause();
      timer = setTimeout(() => {
        idle = true;
        cut.abort();
      }, ms);
    };
    const onAbort = () => cut.abort();
    input.signal?.addEventListener("abort", onAbort, { once: true });
    if (input.signal?.aborted) cut.abort();
    let requestId = "";
    // An abort the idle timer made is a timeout, not the caller's.
    const timedOut = (e: unknown) =>
      idle
        ? classed(
            new TimeoutError(`${ASSISTANT_ROUTE}: no data within ${ms} ms`, {
              op: ASSISTANT_ROUTE,
              cause: e,
              requestId,
            }),
            "dependency",
            false,
          )
        : e;
    try {
      touch();
      let res: Response;
      try {
        res = await transport.stream(ASSISTANT_ROUTE, body, { headers, signal: cut.signal, capture: input.capture });
      } catch (e) {
        throw timedOut(e);
      }
      requestId = res.headers.get("X-Request-Id") ?? "";
      const answer: AssistantAnswer = {
        text: "",
        runId: "",
        model: "",
        citations: [],
        support: "unchecked",
        promptTokens: 0,
        completionTokens: 0,
        unknownNames: [],
        steps: [],
        stepsCut: false,
        searched: [],
        coverage: null,
        completion: null,
        ignoredArgs: [],
        wrappedUp: false,
        notChecked: [],
        historyUsed: null,
        namespacesRead: [],
        namespacesUnreadCount: 0,
        audience: "",
        live: null,
        charts: [],
        chartsDropped: [],
        screenWithheld: "",
        clarification: null,
      };
      // What the answer echoed of what it read, as the server sent it.
      const echo: Record<string, unknown> = {};
      let complete = false;
      try {
        for await (const data of events(res, transport.baseUrl, requestId, cut.signal, touch)) {
          if (data === "[DONE]") {
            complete = true;
            continue;
          }
          if (complete) continue;
          const event = parse(data);
          if (!event) continue;
          if (isObject(event.error)) {
            const error = event.error;
            // A build that sent no status: the answer failed upstream, as a 503.
            throw errorFromResponse(ASSISTANT_ROUTE, count(error.status) || 503, { detail: error }, requestId);
          }
          const text = fold(event, answer, echo);
          const retried = event.object === "loom.text_retry";
          if (text || retried) {
            pause();
            yield retried ? { type: "textRetry" } : { type: "text", text };
            touch();
          }
        }
      } catch (e) {
        throw timedOut(e);
      }
      if (!answer.runId)
        throw new LoomError(`${ASSISTANT_ROUTE}: the stream ended before the answer began`, { requestId });
      if (!complete) throw new LoomError(`${ASSISTANT_ROUTE}: the stream ended before completion`, { requestId });
      const missing = missingFields(APPLIED, options, echo, false);
      if (input.requireQuotes && answer.citations.some((c) => QUOTED_KINDS.has(c.kind) && !c.quote))
        missing.push("require_quotes");
      if (missing.length) throw notAppliedError(ASSISTANT_ROUTE, missing, false, { requestId });
      pause();
      yield { type: "answer", answer };
    } finally {
      clearTimeout(timer);
      input.signal?.removeEventListener("abort", onAbort);
    }
  }

  async function feedback(
    runId: string,
    label: AnswerLabel,
    opts: { note?: string; org?: string } = {},
  ): Promise<AnswerFeedback> {
    const body: Record<string, unknown> = {
      org: opts.org ?? transport.tokenClaims()?.org ?? "",
      run_id: runId,
      label,
    };
    if (opts.note) body.note = opts.note;
    return transport.post<AnswerFeedback>(FEEDBACK_OP, body);
  }

  return { stream, feedback };
}

/** Each server-sent event's `data`, as the body arrives. */
async function* events(
  res: Response,
  baseUrl: string,
  requestId: string,
  signal: AbortSignal | undefined,
  touch: () => void,
): AsyncGenerator<string> {
  const reader = res.body?.getReader();
  if (!reader) return;
  const decoder = new TextDecoder();
  let buffered = "";
  let skipLF = false;
  let fields: string[] = [];
  try {
    for (;;) {
      let chunk: ReadableStreamReadResult<Uint8Array>;
      try {
        chunk = await reader.read();
        touch();
      } catch (e) {
        if (e instanceof SessionProtectionUnavailable) throw e;
        if (signal?.aborted) {
          const aborted = new LoomError(`${ASSISTANT_ROUTE}: aborted by caller`, {
            op: ASSISTANT_ROUTE,
            cause: e,
            requestId,
          });
          throw classed(aborted, "input", false);
        }
        const cut = new BackendUnavailable(`${ASSISTANT_ROUTE}: response from ${baseUrl} cut off`, {
          op: ASSISTANT_ROUTE,
          cause: e,
          requestId,
          code: NETWORK_ERROR_CODE,
        });
        throw classed(cut, "dependency", false);
      }
      for (const character of decoder.decode(chunk.value, { stream: !chunk.done })) {
        if (skipLF) {
          skipLF = false;
          if (character === "\n") continue;
        }
        if (character !== "\r" && character !== "\n") {
          buffered += character;
          continue;
        }
        skipLF = character === "\r";
        const line = buffered;
        buffered = "";
        if (!line) {
          if (fields.length) yield fields.join("\n");
          fields = [];
        } else if (line === "data") fields.push("");
        else if (line.startsWith("data:")) {
          const value = line.slice(5);
          fields.push(value.startsWith(" ") ? value.slice(1) : value);
        }
      }
      if (chunk.done) return;
    }
  } finally {
    // A caller that stops reading closes the answer: the server stops it too.
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

function parse(data: string): Record<string, unknown> | undefined {
  try {
    const value: unknown = JSON.parse(data);
    return isObject(value) ? value : undefined;
  } catch {
    return undefined;
  }
}

/** A text the server sent; '' for none. */
function text(v: unknown): string {
  return String(v ?? "");
}

/** The items of a list the server sent, as text; [] for anything else. */
function texts(v: unknown): string[] {
  return Array.isArray(v) ? v.map(String) : [];
}

/** A count the server sent, or 0 when it is not one. */
function count(v: unknown): number {
  const n = Math.trunc(Number(v ?? 0));
  return Number.isFinite(n) ? n : 0;
}

function isObject(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

const SUPPORTS: readonly string[] = ["supported", "unsupported", "unchecked", "none"];

/** The support the server sent; a value this SDK does not know, or none, reads as unchecked. */
function supportOf(v: unknown): AssistantSupport {
  return typeof v === "string" && SUPPORTS.includes(v) ? (v as AssistantSupport) : "unchecked";
}

/** One citation as the server sent it; a field an older server leaves out reads as empty. */
function citationOf(c: Record<string, unknown>): AssistantCitation {
  return {
    kind: text(c.kind),
    text: text(c.text),
    verified: c.verified === true,
    reason: text(c.reason),
    ref: text(c.ref),
    anchor: text(c.anchor),
    title: text(c.title),
    link: text(c.link),
    date: text(c.date),
    dateKind: c.date_kind === "created" || c.date_kind === "modified" ? c.date_kind : "",
    modifiedAt: text(c.modified_at),
    createdAt: text(c.created_at),
    syncedAt: text(c.synced_at),
    status: text(c.status),
    authority: text(c.authority),
    complete: c.complete === true,
    origin: isObject(c.origin) ? c.origin : null,
    namespace: text(c.namespace),
    source: text(c.source),
    sourceKind: text(c.source_kind),
    discussion: c.discussion === "chat" || c.discussion === "meeting" ? c.discussion : "",
    topic: text(c.topic),
    tags: texts(c.tags),
    snippet: text(c.snippet),
    sqlDigest: text(c.sql_digest),
    docSets: (Array.isArray(c.doc_sets) ? c.doc_sets : []).filter(isObject).map(docSetOf),
    operation: text(c.operation),
    operationTitle: text(c.operation_title),
    parameterDigest: text(c.parameter_digest),
    fetchedAt: text(c.fetched_at),
    rowCount: typeof c.row_count === "number" && Number.isInteger(c.row_count) ? c.row_count : null,
    decision: isObject(c.decision) ? decisionOf(c.decision) : null,
    quote: text(c.quote),
  };
}

/** One document set of a sql citation as the server sent it. */
function docSetOf(d: Record<string, unknown>): AssistantCitationDocSet {
  const window: AssistantCitationDocSet["window"] = isObject(d.window)
    ? {
        since: text(d.window.since),
        until: text(d.window.until),
        date: d.window.date === "created" ? "created" : "modified",
      }
    : null;
  return {
    name: text(d.name),
    predicate: text(d.predicate),
    containsWhole: d.contains_whole === true,
    query: text(d.query),
    match: d.match === "all" ? "all" : "any",
    tags: texts(d.tags),
    tagsEvery: d.tags_every === true,
    prefix: texts(d.prefix),
    sources: texts(d.sources),
    kinds: texts(d.kinds),
    window,
    documents: count(d.documents),
    truncated: d.truncated === true,
    cut: text(d.cut),
  };
}

/** A citation's decision as the server sent it; a field it leaves out reads as empty, and an
 *  offset that is no whole count of milliseconds as null. */
function decisionOf(d: Record<string, unknown>): CitationDecision {
  return {
    origin: text(d.origin),
    sourceTitle: text(d.source_title),
    speaker: text(d.speaker),
    saidAt: text(d.said_at),
    offsetMs: typeof d.offset_ms === "number" && Number.isInteger(d.offset_ms) && d.offset_ms >= 0 ? d.offset_ms : null,
    recordingFile: count(d.recording_file),
    decisionMaker: text(d.decision_maker),
    decisionMakerBasis: text(d.decision_maker_basis),
    decisionMakerResolved: d.decision_maker_resolved === true,
    owner: text(d.owner),
    ownerBasis: text(d.owner_basis),
    ownerResolved: d.owner_resolved === true,
    version: text(d.version),
    line: text(d.line),
  };
}

/** A chart as the server sent it; null when it is malformed. */
function chartOf(c: Record<string, unknown>): AssistantChart | null {
  const { title, mark, x, y, color, receipt, points, spec } = c;
  if (
    typeof title !== "string" ||
    typeof mark !== "string" ||
    typeof x !== "string" ||
    typeof y !== "string" ||
    typeof receipt !== "string" ||
    !(color === null || color === undefined || typeof color === "string") ||
    typeof points !== "number" ||
    !Number.isInteger(points) ||
    !isObject(spec)
  )
    return null;
  return { title, mark, x, y, color: color ?? null, receipt, points, lowerBound: c.lower_bound === true, spec };
}

/** The clarification `loom.citations` carried; null for none and for one that is malformed:
 *  no question, a choice without a label and a value, or a recommended index that names no
 *  choice. */
function clarificationOf(raw: unknown): AssistantClarification | null {
  if (!isObject(raw) || typeof raw.question !== "string" || !Array.isArray(raw.choices)) return null;
  const choices = raw.choices.flatMap((c) =>
    isObject(c) && typeof c.label === "string" && typeof c.value === "string"
      ? [{ label: c.label, value: c.value }]
      : [],
  );
  const recommended = raw.recommended;
  if (
    choices.length === 0 ||
    choices.length !== raw.choices.length ||
    typeof recommended !== "number" ||
    !Number.isInteger(recommended) ||
    recommended < 0 ||
    recommended >= choices.length
  )
    return null;
  return { question: raw.question, choices, recommended };
}

/** A number the server sent, or null when it is none. */
function numberOrNull(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

/** The completion `loom.done` carried; null when it holds none. */
function completionOf(raw: unknown): AssistantCompletion | null {
  if (!isObject(raw)) return null;
  const usage = isObject(raw.usage) ? raw.usage : {};
  const cost = numberOrNull(raw.cost_usd);
  const known = cost !== null && (raw.cost_status === "reported" || raw.cost_status === "estimated");
  return {
    costUsd: known ? cost : null,
    costStatus: known ? (raw.cost_status as "reported" | "estimated") : "unknown",
    durationMs: count(raw.duration_ms),
    queueMs: count(raw.queue_ms),
    usage: {
      input: count(usage.input),
      output: count(usage.output),
      cacheRead: count(usage.cache_read),
      cacheWrite: count(usage.cache_write),
      reasoning: numberOrNull(usage.reasoning),
    },
    steps: count(raw.steps),
    toolCalls: count(raw.tool_calls),
    runId: String(raw.run_id ?? ""),
    model: String(raw.model ?? ""),
    requestId: String(raw.request_id ?? ""),
    effortApplied: raw.effort_applied === true,
    outcome: String(raw.outcome ?? ""),
    ...(typeof raw.turn_key_checked === "boolean" ? { turnKeyChecked: raw.turn_key_checked } : {}),
    ...(typeof raw.feedback_recorded === "boolean"
      ? { feedbackRecorded: raw.feedback_recorded, feedbackNoteChars: count(raw.feedback_note_chars) }
      : {}),
  };
}

/** Fold one chunk into `answer`, and what it echoes of what it read into `echo`; the text
 *  it adds. Any other `loom.*` event, such as one a newer server sends, adds nothing and
 *  changes nothing. */
function fold(event: Record<string, unknown>, answer: AssistantAnswer, echo: Record<string, unknown>): string {
  if (event.object === "loom.citations") {
    answer.citations = (Array.isArray(event.citations) ? event.citations : []).filter(isObject).map(citationOf);
    answer.support = supportOf(event.support);
    answer.unknownNames = (Array.isArray(event.unknown_names) ? event.unknown_names : []).map(String);
    answer.steps = (Array.isArray(event.steps) ? event.steps : []).filter(isObject).flatMap((s) =>
      typeof s.label === "string"
        ? [
            {
              op: String(s.op ?? ""),
              ok: s.ok === true,
              origin: String(s.origin ?? ""),
              durationMs: count(s.duration_ms),
              phase: String(s.phase ?? ""),
              label: s.label,
              statement: typeof s.statement === "string" ? s.statement : "",
            },
          ]
        : [],
    );
    answer.stepsCut = event.steps_cut === true;
    answer.searched = (Array.isArray(event.searched) ? event.searched : []).filter(
      (s): s is string => typeof s === "string",
    );
    answer.coverage = isObject(event.coverage) ? event.coverage : null;
    answer.wrappedUp = event.wrapped_up === true;
    answer.notChecked = (Array.isArray(event.not_checked) ? event.not_checked : [])
      .filter(isObject)
      .flatMap((n) => (typeof n.label === "string" ? [{ op: String(n.op ?? ""), label: n.label }] : []));
    const used = event.history_used;
    answer.historyUsed = isObject(used)
      ? { read: count(used.read), leftOut: count(used.left_out), cut: count(used.cut) }
      : null;
    for (const key of ["namespaces_read", "namespaces_unread_count", "audience", "live"])
      if (key in event) echo[key] = event[key];
    answer.namespacesRead = (Array.isArray(event.namespaces_read) ? event.namespaces_read : []).map(String);
    answer.namespacesUnreadCount = count(event.namespaces_unread_count);
    answer.audience = String(event.audience ?? "");
    answer.live = typeof event.live === "boolean" ? event.live : null;
    answer.chartsDropped = (Array.isArray(event.charts_dropped) ? event.charts_dropped : [])
      .filter(isObject)
      .flatMap((d) =>
        typeof d.title === "string" && typeof d.reason === "string" ? [{ title: d.title, reason: d.reason }] : [],
      );
    answer.clarification = clarificationOf(event.clarification);
    return "";
  }
  // One chart per event, in the order the answer declared them; a malformed one is skipped.
  if (event.object === "loom.chart") {
    const chart = isObject(event.chart) ? chartOf(event.chart) : null;
    if (chart) answer.charts.push(chart);
    return "";
  }
  // How the answer ran, which the answer carries: no event of its own.
  if (event.object === "loom.done") {
    answer.completion = completionOf(event.completion);
    answer.ignoredArgs = (Array.isArray(event.ignored_args) ? event.ignored_args : []).map(String);
    answer.screenWithheld = typeof event.screen_withheld === "string" ? event.screen_withheld : "";
    return "";
  }
  if (event.object === "loom.text_retry") {
    // The answer's text starts again: no earlier piece is part of it.
    answer.text = "";
    return "";
  }
  // The steps so far while the answer streams, which the answer carries; the end of its
  // text; or an event this SDK does not know.
  if (typeof event.object === "string" && event.object.startsWith("loom.")) return "";
  answer.runId ||= String(event.id ?? "");
  answer.model ||= String(event.model ?? "");
  if (isObject(event.usage)) {
    answer.promptTokens = count(event.usage.prompt_tokens);
    answer.completionTokens = count(event.usage.completion_tokens);
  }
  let text = "";
  for (const choice of Array.isArray(event.choices) ? event.choices : []) {
    const delta = isObject(choice) ? choice.delta : undefined;
    if (isObject(delta) && typeof delta.content === "string") text += delta.content;
  }
  answer.text += text;
  return text;
}
