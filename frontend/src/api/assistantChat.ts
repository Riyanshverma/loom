// The assistant's chat: `POST /v1/assistant/chat/completions` (server/assistant/app/routes.py),
// OpenAI's chat request and its streamed chunks. Loom stores no conversation, so each turn
// sends every earlier message. A refusal before the stream starts is the request's ApiError;
// one after it starts is an error event, thrown here as an ApiError too.
import { post, request } from "../api";
import type { ReadCoverage } from "./knowledge";
import { ApiError } from "../lib/errors";
import { isRecord } from "../lib/guards";
import { observe } from "../lib/sessionProtection";

export const CHAT_PATH = "/v1/assistant/chat/completions";

/** POST JSON and answer the ok Response unread, for a body that streams. `signal` is
 *  required: a stream is bounded by its caller, not the 60 s default. The request counts as
 *  done for the progress bar and the view's call span once its headers arrive: the caller
 *  shows that the body is still coming in. */
export async function postStreaming(
  path: string,
  body: unknown,
  headers: Record<string, string>,
  signal: AbortSignal,
): Promise<Response> {
  return request("POST", path, body, signal, headers);
}

export interface ChatMessage {
  role: "user" | "assistant";
  content: string;
  /** Who said an earlier message, a label the model reads as data: the person asking, or the
   *  assistant. Absent on the question. */
  speaker?: "asker" | "assistant";
}

/** One citation of a finished answer, as the server checked it against Loom: `ref` is the
 *  memory key, document source, documentation page, code path or live operation it names. */
export interface Citation {
  kind: string;
  text: string;
  verified: boolean;
  reason: string;
  ref: string;
  /** A verified help citation's section anchor on its page; "" otherwise. */
  anchor?: string;
  // The item a verified citation matched, as its read served it: "" where the read carried
  // none, and absent from a server or a stored answer from before these fields.
  /** Its title. */
  title?: string;
  /** Its https link at its source, shown only once `displayLink` accepts it. */
  link?: string;
  /** The date to show, ISO UTC, and which one it is. */
  date?: string;
  dateKind?: "created" | "modified" | "";
  /** The namespace the read found it in. */
  namespace?: string;
  /** A verified live citation's call: its operation (`<namespace>/<live source>/<operation>`)
   *  and that operation's title ("" when the answer did not offer it), when the rows were
   *  read, how many its reply carried, and whether it answered every row. */
  operation?: string;
  operationTitle?: string;
  fetchedAt?: string;
  rowCount?: number | null;
  complete?: boolean;
  /** The quote a doc, memory or live citation ends with, as written; "" for none. A verified
   *  citation's quote is in the text of the item it matched. */
  quote?: string;
}

/** One leg of an answer's coverage (server/core/read_envelope.py): a state or reason this
 *  dashboard does not know is kept, and has no words. */
export interface CoverageLeg {
  leg: string;
  state: string;
  reason: string;
}

/** A call an answer asked for after it wrapped up, which was not sent: its op and the label
 *  its step would have had ("Searching memories"). */
export interface NotChecked {
  op: string;
  label: string;
}

/** What an answer's searches covered: one `searched` entry per distinct set of filters,
 *  and each leg of the union of their coverage blocks; and whether it wrapped up before a
 *  budget ran out, with the calls it was refused after that. */
export interface AnswerScope {
  searched: string[];
  coverage: CoverageLeg[];
  wrappedUp: boolean;
  notChecked: NotChecked[];
}

// The most entries of each list an answer's scope keeps: a bound on the lines it shows.
const MAX_SCOPE_ITEMS = 50;

/** The scope of raw `searched` entries, coverage legs, wrap-up flag and calls not checked:
 *  the strings, the legs whose `leg` and `state` are strings, a missing reason as "", and
 *  the calls whose label is a string. An event from a server before these fields reads as
 *  an empty scope that did not wrap up. */
export function scopeOf(searched: unknown, legs: unknown, wrappedUp?: unknown, notChecked?: unknown): AnswerScope {
  const listed = (v: unknown) => (Array.isArray(v) ? v : []);
  return {
    searched: listed(searched)
      .filter((s): s is string => typeof s === "string")
      .slice(0, MAX_SCOPE_ITEMS),
    coverage: listed(legs)
      .flatMap((l) =>
        isRecord(l) && typeof l.leg === "string" && typeof l.state === "string"
          ? [{ leg: l.leg, state: l.state, reason: typeof l.reason === "string" ? l.reason : "" }]
          : [],
      )
      .slice(0, MAX_SCOPE_ITEMS),
    wrappedUp: wrappedUp === true,
    notChecked: listed(notChecked)
      .flatMap((n) =>
        isRecord(n) && typeof n.label === "string"
          ? [{ op: typeof n.op === "string" ? n.op : "", label: n.label }]
          : [],
      )
      .slice(0, MAX_SCOPE_ITEMS),
  };
}

/** One step of the answer (server/assistant/domain/steps.py): the op it called ("" for the
 *  server's own, such as starting the text), whether it succeeded, who started it, how long
 *  it took, its phase and its one-line label ("Searching Issues, Wiki", "A read failed"). An
 *  `insights.query` or `knowledge.query` step also holds the statement it ran: for
 *  `insights.query` the SQL with one comment line per document set leading it, for
 *  `knowledge.query` the statement its plan compiled to; absent on any other step and from
 *  a server before the field. */
export interface Step {
  op: string;
  ok: boolean;
  origin: string;
  durationMs: number;
  phase: string;
  label: string;
  statement?: string;
}

/** A string field as it is, "" for any other value. */
const textOf = (v: unknown) => (typeof v === "string" ? v : "");

/** The steps of an event, whether the run held more than it lists, and whether the event
 *  carries a list at all (`listed`: an answer's last event leaves it out when its run could
 *  not be read, and a server that sends no steps never sends one). A step with no label, as
 *  an older server sends, is left out, and a statement that is not text is dropped. */
export function stepsOf(chunk: Record<string, unknown>): { steps: Step[]; cut: boolean; listed: boolean } {
  const raw = Array.isArray(chunk.steps) ? chunk.steps : [];
  const steps = raw.flatMap((s) =>
    isRecord(s) && typeof s.label === "string"
      ? [
          {
            op: textOf(s.op),
            ok: s.ok === true,
            origin: textOf(s.origin),
            durationMs: amountOf(s.duration_ms) ?? 0,
            phase: textOf(s.phase),
            label: s.label,
            ...(typeof s.statement === "string" && s.statement ? { statement: s.statement } : {}),
          },
        ]
      : [],
  );
  return { steps, cut: chunk.steps_cut === true, listed: Array.isArray(chunk.steps) };
}

/** How far an answer rests on what Loom holds (server/assistant/domain/support.py). */
export type Support = "supported" | "unsupported" | "unchecked" | "none";

const SUPPORTS: readonly string[] = ["supported", "unsupported", "unchecked", "none"];

/** The support the server sent; a value this dashboard does not know, or none at all,
 *  reads as unchecked. */
export function supportOf(raw: unknown): Support {
  return typeof raw === "string" && SUPPORTS.includes(raw) ? (raw as Support) : "unchecked";
}

/** What the reads behind an answer covered, as an event carries it; null for none, or one
 *  this dashboard cannot read. */
export function coverageOf(raw: unknown): ReadCoverage | null {
  return isRecord(raw) && typeof raw.complete === "boolean" && typeof raw.summary === "string"
    ? { complete: raw.complete, summary: raw.summary }
    : null;
}

/** How an answer ran, as the panel shows it (`loom.done`, server/assistant/app/completion.py):
 *  its cost, null when unknown (never 0 for unknown), how sure that cost is, and how long
 *  it took. */
export interface Completion {
  costUsd: number | null;
  costStatus: "reported" | "estimated" | "unknown";
  durationMs: number;
  /** The run a label names; absent from a completion that carries none. */
  runId?: string;
  /** Whether the answer's run takes a label (`submitAnswerFeedback`); absent from a server
   *  that does not say, which predates answer feedback. */
  feedbackRecorded?: boolean;
  /** The characters a label's note may hold then, 0 when the run takes none; absent with
   *  `feedbackRecorded`. */
  feedbackNoteChars?: number;
}

/** `v` when it is a finite number of zero or more, else null. */
export const amountOf = (v: unknown): number | null =>
  typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null;

/** A completion's run: its id when it is a non-empty string, and whether it takes a label,
 *  with the characters a note may hold, when that is a boolean; each absent otherwise. */
export function runOf(
  runId: unknown,
  recorded: unknown,
  noteChars: unknown,
): Pick<Completion, "runId" | "feedbackRecorded" | "feedbackNoteChars"> {
  return {
    ...(typeof runId === "string" && runId ? { runId } : {}),
    ...(typeof recorded === "boolean"
      ? { feedbackRecorded: recorded, feedbackNoteChars: amountOf(noteChars) ?? 0 }
      : {}),
  };
}

/** The completion `loom.done` carried; null when it holds no time. A cost with a status this
 *  dashboard does not know, or none, reads as unknown. */
export function completionOf(raw: unknown): Completion | null {
  if (!isRecord(raw)) return null;
  const durationMs = amountOf(raw.duration_ms);
  if (durationMs === null) return null;
  const cost = amountOf(raw.cost_usd);
  const status = raw.cost_status === "reported" || raw.cost_status === "estimated" ? raw.cost_status : null;
  const run = runOf(raw.run_id, raw.feedback_recorded, raw.feedback_note_chars);
  return cost !== null && status
    ? { costUsd: cost, costStatus: status, durationMs, ...run }
    : { costUsd: null, costStatus: "unknown", durationMs, ...run };
}

/** The labels an answer's run can hold; a submit also takes `retracted`, which withdraws
 *  the caller's label. */
export const ANSWER_LABELS = ["correct", "partly_correct", "wrong", "unsure"] as const;
export type AnswerLabel = (typeof ANSWER_LABELS)[number];

/** POST /v1/assistant.feedback.submit (viewer): label one answer's run, or withdraw your
 *  label with `retracted`. The label is stored under the person the session stands for and
 *  replaces their earlier one; a run the caller cannot read answers as missing.
 *  `drafts_opened` counts the review drafts a person's `wrong` holds on the items the
 *  answer cited; a server a release behind sends none. */
export async function submitAnswerFeedback(
  body: { org: string; run_id: string; label: AnswerLabel | "retracted"; note?: string },
  signal?: AbortSignal,
): Promise<{
  run_id: string;
  label: AnswerLabel | "retracted";
  labeler_kind: string;
  recorded_at: string;
  drafts_opened?: number;
}> {
  return post("/v1/assistant.feedback.submit", body, signal);
}

/** What an answer read of its namespace set: the namespaces, home first, and how many of
 *  the set it left out, never named. `read` is null from a server that sends neither, a
 *  release behind, which reads the home namespace only. */
export interface SetRead {
  read: string[] | null;
  unread: number;
}

/** What an answer asks in place of answering a question with two or more readings
 *  (`loom.citations.clarification`, server/assistant/app/clarify.py): one question, its
 *  choices in order, each a button's `label` and the whole question it asks (`value`), and
 *  the index of the recommended one. */
export interface Clarification {
  question: string;
  choices: { label: string; value: string }[];
  recommended: number;
}

/** The clarification an event carried, or a stored turn kept; null for none and for one
 *  that is malformed: no question, a choice without a label and a value, or a recommended
 *  index that names no choice. */
export function clarificationOf(raw: unknown): Clarification | null {
  if (!isRecord(raw) || typeof raw.question !== "string" || !Array.isArray(raw.choices)) return null;
  const choices = raw.choices.flatMap((c) =>
    isRecord(c) && typeof c.label === "string" && typeof c.value === "string"
      ? [{ label: c.label, value: c.value }]
      : [],
  );
  const { recommended } = raw;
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

export interface ChatHandlers {
  /** Each piece of the answer's text, in order. */
  onText: (text: string) => void;
  /** The answer's citations, checked, its support, the op and setting names it wrote that
   *  the server neither serves nor documents, what it read, what its searches covered,
   *  what its reads covered (null from a server that sends none), what it read of its
   *  namespace set, and what it asks in place of answering (null for an answer), once its
   *  text is complete. */
  onCitations?: (
    citations: Citation[],
    support: Support,
    unknownNames: string[],
    read: { steps: Step[]; cut: boolean; listed: boolean },
    scope: AnswerScope,
    coverage: ReadCoverage | null,
    set: SetRead,
    clarification?: Clarification | null,
  ) => void;
  /** What the answer has read so far, while it streams: the whole list each time. */
  onSteps?: (read: { steps: Step[]; cut: boolean; listed: boolean }) => void;
  /** The answer's text is complete and its citations are being checked (`loom.text_done`;
   *  a server that sends none goes straight to `onCitations`). */
  onTextDone?: () => void;
  /** How the answer ran, once its checks passed (`loom.done`; a server that sends none
   *  never calls it). */
  onDone?: (completion: Completion) => void;
  /** The text so far is void: a citation or name failed its check and the answer writes
   *  its text again (`loom.text_retry`); the pieces that follow are the whole answer. */
  onTextRetry?: () => void;
  /** Each chart of the answer, in order, once its checks passed (`loom.chart`; a server
   *  that sends none never calls it). */
  onChart?: (chart: Chart) => void;
  /** The charts the answer declared and left out, before `onCitations`; called only when
   *  there are some. */
  onChartsDropped?: (dropped: ChartDropped[]) => void;
}

/** The marks a chart may take (server/assistant/api/models.py). */
export const CHART_MARKS = ["bar", "line", "point", "arc"] as const;
export type ChartMark = (typeof CHART_MARKS)[number];
export const isChartMark = (v: unknown): v is ChartMark => (CHART_MARKS as readonly unknown[]).includes(v);

/** One chart an answer declared over the rows of its own query result: its title, its mark,
 *  the result columns it plots on x and y and splits into series by (`color`), the digest of
 *  the result, how many rows it plots, whether a count is at least the one shown, and its
 *  Vega-Lite spec, which `chartModel` checks before anything is drawn. */
export interface Chart {
  title: string;
  mark: ChartMark;
  x: string;
  y: string;
  color: string | null;
  receipt: string;
  points: number;
  lowerBound: boolean;
  spec: unknown;
}

/** A chart the answer declared and left out, and the server's reason. */
export interface ChartDropped {
  title: string;
  reason: string;
}

/** The chart a `loom.chart` event carries, its spec untouched; null when a field is missing
 *  or of the wrong type. */
export function chartOf(raw: unknown): Chart | null {
  if (!isRecord(raw)) return null;
  const { title, mark, x, y, color, receipt, points, lower_bound } = raw;
  if (typeof title !== "string" || !isChartMark(mark)) return null;
  if (typeof x !== "string" || typeof y !== "string" || typeof receipt !== "string") return null;
  if (!(color === undefined || color === null || typeof color === "string")) return null;
  if (typeof points !== "number" || !Number.isInteger(points) || points < 0 || typeof lower_bound !== "boolean")
    return null;
  return {
    title,
    mark,
    x,
    y,
    color: color ?? null,
    receipt,
    points,
    lowerBound: lower_bound,
    spec: raw.spec,
  };
}

/** The entries of a `charts_dropped` list whose title and reason are text; [] for any other
 *  value. */
export function droppedOf(raw: unknown): ChartDropped[] {
  return (Array.isArray(raw) ? raw : []).flatMap((d) =>
    isRecord(d) && typeof d.title === "string" && typeof d.reason === "string"
      ? [{ title: d.title, reason: d.reason }]
      : [],
  );
}

function citationOf(raw: unknown): Citation | null {
  if (!isRecord(raw) || typeof raw.text !== "string") return null;
  return {
    kind: textOf(raw.kind),
    text: raw.text,
    verified: raw.verified === true,
    reason: textOf(raw.reason),
    ref: textOf(raw.ref),
    anchor: textOf(raw.anchor),
    title: textOf(raw.title),
    link: textOf(raw.link),
    date: textOf(raw.date),
    dateKind: raw.date_kind === "created" || raw.date_kind === "modified" ? raw.date_kind : "",
    namespace: textOf(raw.namespace),
    ...(typeof raw.quote === "string" && raw.quote !== "" && { quote: raw.quote }),
    ...(raw.kind === "live" && {
      operation: textOf(raw.operation),
      operationTitle: textOf(raw.operation_title),
      fetchedAt: textOf(raw.fetched_at),
      rowCount: typeof raw.row_count === "number" ? raw.row_count : null,
      complete: raw.complete === true,
    }),
  };
}

function setReadOf(chunk: Record<string, unknown>): SetRead {
  const read = Array.isArray(chunk.namespaces_read)
    ? chunk.namespaces_read.filter((n): n is string => typeof n === "string")
    : null;
  const unread = chunk.namespaces_unread_count;
  return { read, unread: typeof unread === "number" && unread > 0 ? unread : 0 };
}

/** An error event's payload as an ApiError; `status` 0 says it came inside the stream. */
function streamError(raw: unknown, requestId: string): ApiError {
  const detail = isRecord(raw) ? raw : {};
  const message = typeof raw === "string" ? raw : typeof detail.message === "string" ? detail.message : "";
  const code = typeof detail.code === "string" ? detail.code : "";
  return new ApiError({ status: 0, code, message, detail, requestId });
}

/** The answer stopped before `[DONE]`: its connection was lost. */
const streamEnded = (requestId: string) =>
  new ApiError({ status: 0, code: "STREAM_ENDED", message: "the answer stopped before it was complete", requestId });

/** One server-sent event's data: true at `[DONE]`. */
function readEvent(data: string, on: ChatHandlers, requestId: string): boolean {
  if (data === "[DONE]") return true;
  let chunk: unknown;
  try {
    chunk = JSON.parse(data);
  } catch {
    return false; // not a chunk: nothing to show
  }
  // A marked answer's first event is the server's privacy flag, read before its text.
  observe(chunk);
  if (!isRecord(chunk)) return false;
  if (chunk.error) throw streamError(chunk.error, requestId);
  if (chunk.object === "loom.citations") {
    const dropped = droppedOf(chunk.charts_dropped);
    if (dropped.length > 0) on.onChartsDropped?.(dropped);
    const all = Array.isArray(chunk.citations) ? chunk.citations : [];
    on.onCitations?.(
      all.map(citationOf).filter((c): c is Citation => c !== null),
      supportOf(chunk.support),
      Array.isArray(chunk.unknown_names) ? chunk.unknown_names.filter((n) => typeof n === "string") : [],
      stepsOf(chunk),
      scopeOf(
        chunk.searched,
        isRecord(chunk.coverage) ? chunk.coverage.legs : undefined,
        chunk.wrapped_up,
        chunk.not_checked,
      ),
      coverageOf(chunk.coverage),
      setReadOf(chunk),
      clarificationOf(chunk.clarification),
    );
    return false;
  }
  if (chunk.object === "loom.chart") {
    const chart = chartOf(chunk.chart);
    if (chart) on.onChart?.(chart);
    return false;
  }
  if (chunk.object === "loom.step") {
    on.onSteps?.(stepsOf(chunk));
    return false;
  }
  if (chunk.object === "loom.text_done") {
    on.onTextDone?.();
    return false;
  }
  if (chunk.object === "loom.done") {
    const completion = completionOf(chunk.completion);
    if (completion) on.onDone?.(completion);
    return false;
  }
  if (chunk.object === "loom.text_retry") {
    on.onTextRetry?.();
    return false;
  }
  const choices = Array.isArray(chunk.choices) ? chunk.choices : [];
  for (const choice of choices) {
    const delta = isRecord(choice) && isRecord(choice.delta) ? choice.delta : null;
    if (delta && typeof delta.content === "string" && delta.content) on.onText(delta.content);
  }
  return false;
}

/** Ask the assistant in `namespace`, with the whole conversation in `messages` (its last is
 *  the question). `namespaces`: the namespaces it reads besides `namespace`, sent in the
 *  body's `loom` object ([] reads `namespace` alone); omitted, the server reads the
 *  namespace's default set. `clarify`: whether the answer may ask which reading of an
 *  ambiguous question is meant (`onCitations`' clarification), sent whether true or not
 *  (a server before the option ignores it). The `loom` object also asks for the
 *  correction turn, whose `loom.text_retry` the panel reads (`onTextRetry`). Resolves when
 *  the answer ends; an abort of `signal` closes the request and rejects with the abort. */
export async function streamAssistantChat(
  namespace: string,
  messages: ChatMessage[],
  on: ChatHandlers,
  signal: AbortSignal,
  { namespaces, clarify = false }: { namespaces?: string[]; clarify?: boolean } = {},
): Promise<void> {
  const r = await postStreaming(
    CHAT_PATH,
    { stream: true, messages, loom: { citation_retry: true, clarify, ...(namespaces && { namespaces }) } },
    { "X-Loom-Namespace": namespace, Accept: "text/event-stream" },
    signal,
  );
  if (!r.body) throw new ApiError({ status: r.status, message: "the answer carried no body" });
  const requestId = r.headers.get("X-Request-Id") ?? "";
  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buffered = "";
  try {
    for (;;) {
      let read: ReadableStreamReadResult<Uint8Array>;
      try {
        read = await reader.read();
      } catch (e) {
        // The caller's abort stays an abort; a connection lost mid-answer cut it short.
        if (signal.aborted) throw e;
        throw streamEnded(requestId);
      }
      const { value, done } = read;
      if (done) break;
      buffered += decoder.decode(value, { stream: true }).replace(/\r\n?/g, "\n");
      // An event ends at a blank line; its data lines join with newlines.
      for (let end = buffered.indexOf("\n\n"); end >= 0; end = buffered.indexOf("\n\n")) {
        const event = buffered.slice(0, end);
        buffered = buffered.slice(end + 2);
        const data = event
          .split("\n")
          .filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(line.startsWith("data: ") ? 6 : 5))
          .join("\n");
        if (data && readEvent(data, on, requestId)) return;
      }
    }
  } finally {
    reader.cancel().catch(() => {
      // Already closed or aborted: nothing left to release.
    });
  }
  // The server always ends with [DONE]: a stream that stops short lost its connection.
  throw streamEnded(requestId);
}
