import { Suspense, lazy, useCallback, useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { CopyButton } from "../../components/CopyButton";
import { IconButton } from "../../components/IconButton";
import { toast, toastError, toastErrorLine } from "../../components/Toast";
import { Alert, Chip, Unavailable } from "../../components/ui";
import { GatedIconButton } from "../../components/ui/GatedIconButton";
import { fieldError } from "../../components/ui/fieldError";
import { type AnswerLabel, type Completion, submitAnswerFeedback } from "../../api/assistantChat";
import { chatOff, useDock } from "../../lib/assistantDock";
import { announceAssistant } from "../../lib/assistantDockRuntime";
import { fmtDuration } from "../../lib/duration";
import { ApiError } from "../../lib/errors";
import { fmtCount } from "../../lib/format";
import { useStore } from "../../lib/state";
import { usd } from "../../lib/usd";
import { ANSWER_READ_HOME_ONLY, ANSWER_SET_UNREAD, homeKind } from "../../lib/answerSetWords";
import { AnswerText, citationKey, citationNumbers, numberedCitations } from "./AnswerText";
import { CodeBlock } from "./CodeBlock";
import {
  CITE_SOURCES,
  ask,
  cancelEdit,
  choose,
  draftEdited,
  editLast,
  lastAskedOf,
  latestStep,
  readSteps,
  retry,
  sentQuestion,
  setFeedback,
  stop,
  useChat,
  type Turn,
} from "./chatStore";
import { AnswerSetPicker } from "./AnswerSetPicker";
import { ChoiceButtons } from "./ChoiceButtons";
import type { Sent } from "./FeedbackDialog";
import { Sources } from "./Sources";
import { MAX_MESSAGE_CHARS, contextLength, pageContext, withContext } from "./pageContext";

/** Where the chats are kept, said once under an empty chat; History says more. */
export const KEPT_HERE = "Chats are kept in this browser for 30 days.";

// A starter's card and its reads: a chunk of their own, loaded when a conversation shows one.
const Card = lazy(() => import("./cards/Card").then((m) => ({ default: m.Card })));
// An answer's charts and the lines for those it left out: one chunk, loaded when an answer
// holds either.
const AnswerChart = lazy(() => import("./AnswerChart").then((m) => ({ default: m.AnswerChart })));
const DroppedCharts = lazy(() => import("./AnswerChart").then((m) => ({ default: m.DroppedCharts })));

/** What a turn says of charts its stored copy left out to fit. */
const notKeptLine = (n: number) =>
  n === 1 ? "1 chart was not kept in this browser." : `${n} charts were not kept in this browser.`;

// The feedback dialog: a chunk of its own, loaded on a thumbs-down.
const FeedbackDialog = lazy(() => import("./FeedbackDialog").then((m) => ({ default: m.FeedbackDialog })));

/** Whether Retry is offered on a turn that is the last one: an answer that ended, was
 *  stopped, or failed in a way the same question sent again may pass. */
const retryOffered = (t: Turn) =>
  t.state === "done" || t.state === "stopped" || ((t.state === "failed" || t.state === "refused") && !!t.retryable);

/** What an answer cost and how long it took: "Cost $0.0123 · Took 4s", the cost marked
 *  "(estimated)" when part of it is, and "Cost unknown" when Loom could not price it. */
function completionLine(c: Completion): string {
  const cost =
    c.costUsd === null ? "Cost unknown" : `Cost ${usd(c.costUsd)}${c.costStatus === "estimated" ? " (estimated)" : ""}`;
  return `${cost} · Took ${fmtDuration(c.durationMs)}`;
}

/** "What it read (n)"'s list: the labels of the answer's steps, a disclosure under it once
 *  it ends, opened by the answer's cost and time. A step that failed is muted, not an
 *  error: the answer may still stand. An `insights.query` or `knowledge.query` step shows
 *  the statement it ran under its label, as written, in a box of capped height that
 *  scrolls, with its copy button outside the box; nothing here runs it again. */
function StepsList({ turn, open, id }: { turn: Turn; open: boolean; id: string }) {
  const steps = readSteps(turn);
  return (
    <div id={id} hidden={!open}>
      {turn.completion && <p className="mt-1 text-xs text-text-muted">{completionLine(turn.completion)}</p>}
      <ol className="mt-1 space-y-0.5 text-xs" data-testid="assistant-steps">
        {steps.map((step, i) => (
          // A step's words repeat when the answer made one call twice: keyed by place.
          <li key={i} className={step.ok ? "text-text" : "text-text-muted"} data-ok={step.ok ? "" : undefined}>
            {step.label}
            {step.statement && (
              <div className="mt-1 space-y-1">
                {/* Each name holds the step's place: an answer can run several statements. */}
                <CopyButton
                  text={step.statement}
                  label="Copy statement"
                  ariaLabel={`Copy statement of step ${i + 1}`}
                  className=""
                />
                <section
                  aria-label={`Statement of step ${i + 1}`}
                  // biome-ignore lint/a11y/noNoninteractiveTabindex: the statement scrolls in this box, and the keyboard scrolls it only once it has focus
                  tabIndex={0}
                  data-testid="assistant-step-statement-region"
                  className="max-h-80 overflow-auto rounded-lg"
                >
                  <CodeBlock testId="assistant-step-statement">{step.statement}</CodeBlock>
                </section>
              </div>
            )}
          </li>
        ))}
        {turn.stepsCut && <li className="text-text-muted">and more</li>}
      </ol>
    </div>
  );
}

/** Copy, as a small icon button: it copies the stored answer, Markdown and markers as
 *  written, and says "Copied" (or that the browser refused) for two seconds. */
function CopyAnswer({ text, answer }: { text: string; answer: number }) {
  const [state, setState] = useState<"idle" | "done" | "failed">("idle");
  useEffect(() => {
    if (state === "idle") return;
    const t = setTimeout(() => setState("idle"), 2000);
    return () => clearTimeout(t);
  }, [state]);
  return (
    <IconButton
      icon={state === "done" ? "check" : "copy"}
      label={`Copy answer ${answer}`}
      tooltip={state === "done" ? "Copied" : state === "failed" ? "Copy failed: select the text" : "Copy"}
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setState("done");
          announceAssistant("Copied");
        } catch {
          setState("failed");
          announceAssistant("Copy failed: select the text");
        }
      }}
    />
  );
}

/** The run a label names and the characters its note may hold. */
interface LabelledRun {
  runId: string;
  noteChars: number;
}

/** The run of an answer that takes a label: one that ended, whose run the server says it
 *  recorded. A turn from a server that predates labels, or whose record was not kept, has
 *  none, so no thumb is offered that can only fail. With the chat off a conversation is
 *  read-only and keeps no label, so none is offered there either. */
function labelledRun(turn: Turn): LabelledRun | null {
  const c = turn.completion;
  return !chatOff() && turn.state === "done" && c?.runId && c.feedbackRecorded === true
    ? { runId: c.runId, noteChars: c.feedbackNoteChars ?? 0 }
    : null;
}

const CANT_TAKE = "This answer can't take feedback.";

/** The bound a refusal for the note's length names (the setting was lowered since the
 *  answer); null for any other failure. */
function noteLimitOf(e: unknown): number | null {
  if (!(e instanceof ApiError) || e.status !== 422 || e.detail.reason !== "note_too_long") return null;
  return typeof e.detail.limit === "number" ? e.detail.limit : null;
}

/** Every failure but the note's length: a run the server no longer holds has its own line;
 *  any other is said in the server's words with the request id, so a refusal a retry
 *  cannot fix says why. */
function failFeedback(e: unknown): void {
  if (e instanceof ApiError && e.status === 404 && e.code === "RESOURCE_NOT_FOUND") toastErrorLine(CANT_TAKE, e);
  else toastError("Not recorded", e);
}

/** What a stored label says, with how many cited items a Wrong flagged for review. */
function sentWords(label: AnswerLabel | "retracted", drafts: number): string {
  if (label === "retracted") return "Label removed.";
  return drafts > 0 ? `Sent. ${fmtCount(drafts, "cited item")} flagged for review.` : "Sent.";
}

/** The thumbs under an answer that takes a label. A thumbs-up stores `correct`; a
 *  thumbs-down stores `unsure` before the dialog opens, so closing it keeps that label.
 *  Pressing the pressed thumbs-up withdraws the label; pressing the pressed thumbs-down
 *  reopens the dialog and sends nothing, since a send replaces the stored label and its
 *  note. Only their own save stops them: a label names the run, so whatever keeps a
 *  question from being asked does not. */
function AnswerThumbs({
  turn,
  run,
  org,
  namespace,
  answer,
}: {
  turn: Turn;
  run: LabelledRun;
  org: string;
  namespace: string;
  answer: number;
}) {
  const [busy, setBusy] = useState(false);
  // The label the dialog opened over: null on a first thumbs-down, the stored one on a re-press.
  const [dialog, setDialog] = useState<{ reopened: AnswerLabel | null } | null>(null);
  const down = turn.feedback !== undefined && turn.feedback !== "correct";
  const send = async (label: AnswerLabel | "retracted", note = ""): Promise<Sent> => {
    setBusy(true);
    try {
      const out = await submitAnswerFeedback({ org, run_id: run.runId, label, ...(note ? { note } : {}) });
      setFeedback(run.runId, label === "retracted" ? null : label);
      // A thumb pressed with no note says it was stored by staying pressed.
      if (note || (label !== "correct" && label !== "unsure")) toast(sentWords(label, out.drafts_opened ?? 0));
      return { ok: true };
    } catch (e) {
      const noteLimit = noteLimitOf(e);
      if (noteLimit !== null) return { ok: false, noteLimit };
      failFeedback(e);
      return { ok: false };
    } finally {
      setBusy(false);
    }
  };
  const reason = busy ? "Saving…" : null;
  return (
    <>
      <GatedIconButton
        icon="thumbs-up"
        label={`Good answer, answer ${answer}`}
        tooltip="Good answer"
        aria-pressed={turn.feedback === "correct"}
        reason={reason}
        onClick={() => void send(turn.feedback === "correct" ? "retracted" : "correct")}
      />
      <GatedIconButton
        icon="thumbs-down"
        label={`Bad answer, answer ${answer}`}
        tooltip="Bad answer"
        aria-pressed={down}
        reason={reason}
        onClick={async () => {
          if (down) setDialog({ reopened: turn.feedback ?? null });
          else if ((await send("unsure")).ok) setDialog({ reopened: null });
        }}
      />
      {dialog && (
        <Suspense fallback={null}>
          <FeedbackDialog
            turn={turn}
            org={org}
            namespace={namespace}
            noteChars={run.noteChars}
            reopened={dialog.reopened}
            onSend={async (label, note) => {
              const sent = await send(label, note);
              if (sent.ok) setDialog(null);
              return sent;
            }}
            onRemove={async () => {
              if ((await send("retracted")).ok) setDialog(null);
            }}
            onClose={() => setDialog(null)}
          />
        </Suspense>
      )}
    </>
  );
}

/** One finished answer's row under it: "What it read" at the start, the thumbs, Copy and
 *  Ask again at the end, then the steps the disclosure shows. An answer that read nothing
 *  has its cost and time in the row itself. */
function AnswerActions({
  turn,
  answer,
  canCopy,
  askAgain,
  blocked,
  org,
  namespace,
}: {
  turn: Turn;
  answer: number;
  canCopy: boolean;
  /** Ask again, offered on the last turn; absent elsewhere. */
  askAgain?: () => void;
  /** Why nothing can be asked now: it holds Ask again, never the thumbs. */
  blocked: string | null;
  org: string;
  namespace: string;
}) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const read = readSteps(turn).length;
  const steps = turn.state === "done" && read > 0;
  const ran = turn.state === "done" && !steps ? turn.completion : undefined;
  const run = labelledRun(turn);
  if (!steps && !ran && !canCopy && !askAgain && !run) return null;
  return (
    <div className="mt-1">
      <div className="flex flex-wrap items-center gap-1">
        {steps && (
          <Button
            type="empty"
            htmlType="button"
            iconRight={open ? "chevron-up" : "chevron-down"}
            aria-expanded={open}
            aria-controls={id}
            onClick={() => setOpen((v) => !v)}
          >
            {`What it read (${read}${turn.stepsCut ? "+" : ""})`}
          </Button>
        )}
        {ran && <span className="text-xs text-text-muted">{completionLine(ran)}</span>}
        <span className="ml-auto inline-flex items-center gap-1">
          {run && <AnswerThumbs turn={turn} run={run} org={org} namespace={namespace} answer={answer} />}
          {canCopy && <CopyAnswer text={turn.answer} answer={answer} />}
          {askAgain && (
            <GatedIconButton
              icon="refresh"
              label={`Ask again, answer ${answer}`}
              tooltip="Ask again"
              reason={blocked}
              onClick={askAgain}
            />
          )}
        </span>
      </div>
      {steps && <StepsList turn={turn} open={open} id={id} />}
    </div>
  );
}

/**
 * The assistant's chat: the conversation the panel shows and the question field. The
 * conversation and its answer live in the chat store (./chatStore.ts), so closing the
 * panel, a change of its mode or a navigation never stops an answer; the question being
 * typed is the panel's (lib/assistantDock.ts). `blocked` says why nothing can be asked now.
 */
export function AssistantChat({
  namespace,
  blocked,
  composer = true,
}: {
  namespace: string;
  blocked: string | null;
  /** False where nothing can be asked (the chat off, not set up or failing): no field. */
  composer?: boolean;
}) {
  const turns = useChat((s) => s.turns);
  const trimmed = useChat((s) => s.trimmed);
  const answering = useChat((s) => s.answering);
  const checkingSources = useChat((s) => s.checkingSources);
  const choosing = useChat((s) => s.choosing);
  const editing = useChat((s) => s.editing);
  // Kept only for an owner, in a browser that lets it save.
  const saved = useChat((s) => !!s.owner && !s.storageOff);
  const draft = useDock((s) => s.draft);
  const focusField = useDock((s) => s.focusField);
  const view = useStore((s) => s.view);
  const org = useStore((s) => s.identity?.org ?? "");
  const item = useDock((s) => s.item);
  const pageOff = useDock((s) => s.pageOff);
  const context = pageContext(view, item, pageOff);
  const field = useRef<HTMLTextAreaElement>(null);
  // The last turn, when it can be asked again or edited (nothing answering).
  const last = useChat(lastAskedOf);
  // A turn put back waits for Try again: no Ask again, Edit or "Ask again with sources"
  // replaces its words meanwhile. While nothing can be asked, Edit is off too (Ask again
  // shows, unavailable, with the reason).
  const waiting = useChat((s) => !!s.refused?.replace);
  const editable = !blocked && !waiting;
  // An edit holds while its turn is the last one: a turn another tab finished since ends it,
  // and Ask then asks a new question.
  const edited = editing && last?.id === editing.id ? last : null;
  // The same trimmed question `ask` sends, after its context line (and the sources' line an
  // edit asks with); past the route's length it says so on the field.
  const limit = MAX_MESSAGE_CHARS - contextLength(context) - (edited && editing?.withSources ? CITE_SOURCES.length : 0);
  const tooLong =
    draft.trim().length > limit ? `A question is at most ${limit.toLocaleString("en-US")} characters.` : null;
  // The button pressed goes once the answer starts: the focus goes to the question field.
  const askAgain = (t: Turn, withSources?: boolean) => {
    if (blocked) return;
    retry(t.id, namespace, { withSources });
    field.current?.focus();
  };
  const edit = () => {
    if (editLast()) field.current?.focus();
  };
  const choiceFocused = useCallback(() => useChat.setState({ choosing: null }), []);

  // The shell asks for the field's focus on an open the person started.
  useEffect(() => {
    if (!focusField || !field.current) return;
    field.current.focus();
    useDock.setState({ focusField: false });
  }, [focusField]);
  // The Stop button unmounts once the text is complete: a focus on it goes back to the
  // question field.
  const stoppable = answering && !checkingSources;
  const wasStoppable = useRef(stoppable);
  useEffect(() => {
    if (wasStoppable.current && !stoppable && document.activeElement === document.body) field.current?.focus();
    wasStoppable.current = stoppable;
  }, [stoppable]);

  const send = () => {
    const question = draft.trim();
    if (!question || question.length > limit || answering || blocked) return;
    const asked = { context, item: context ? item : null };
    // An edit answers its turn again.
    if (edited)
      ask(question, namespace, asked, null, {
        replace: edited.id,
        fromField: true,
        ...(editing?.withSources ? { withSources: true } : {}),
      });
    else ask(question, namespace, asked);
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    // Enter asks, Shift+Enter starts a new line; an input method's Enter commits its text.
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      send();
    }
  };

  const sendBlocked =
    blocked ??
    (checkingSources
      ? "Loom is checking the answer's sources."
      : answering
        ? "An answer is still coming in."
        : !draft.trim()
          ? "Type a question."
          : tooLong);
  const error = fieldError("assistant-question-error", tooLong);
  return (
    // No min-h-0: the question form keeps its height inside the panel, the starters above
    // giving way first; the transcript's size containment leaves its turns out of that floor.
    <div className="flex flex-col flex-1">
      <div className="flex-1 min-h-0 overflow-y-auto px-4 py-3 [contain:size]" data-testid="assistant-transcript">
        <div className="assistant-column space-y-4">
          {trimmed && <p className="text-xs text-text-muted">Earlier turns were not kept.</p>}
          {turns.length > 0 && (
            <ol className="space-y-4" aria-label="Conversation">
              {turns.map((t, i) => {
                // What the turn offers: Copy on a finished answer; Ask again (Retry inside
                // a failure's alert) and "Ask again with sources" on the last one, outside
                // an edit. With the chat off a stored conversation is read-only: nothing
                // asks again.
                const again = !chatOff() && last?.id === t.id && !edited && !waiting;
                const canCopy = t.state === "done" && !!t.answer.trim();
                const canRetry = again && retryOffered(t);
                const canAskWithSources =
                  again &&
                  !t.withSources &&
                  withContext(sentQuestion(t.question, true), t.context).length <= MAX_MESSAGE_CHARS;
                // The citations are numbered as the search's card numbers them; a number
                // links to its Sources row once the answer is done and its check has ended.
                const listed = t.state === "done" && checkingSources !== t.id;
                const numbers = citationNumbers(t.answer);
                const rows = new Set(listed ? (t.citations ?? []).map((c) => citationKey(c.text)) : []);
                const rowPrefix = `assistant-${t.id}-source`;
                // A clarification shows its question as the answer and its choices as buttons,
                // never the numbered list the answer's text holds for the history.
                const asked = t.clarification;
                const questionId = `assistant-${t.id}-clarification`;
                return (
                  <li key={t.id} className="space-y-2">
                    <div className="rounded-lg bg-surface-2 p-3">
                      <div className="flex items-center justify-between gap-2">
                        <p className="section-label">You</p>
                        {last?.id === t.id && edited?.id !== t.id && !draft && editable && (
                          <IconButton icon="pencil" size="sm" label="Edit question" onClick={edit} />
                        )}
                      </div>
                      <p className="text-sm text-text whitespace-pre-wrap break-words">{t.question}</p>
                      {(t.context || t.withSources) && (
                        <div className="mt-2 flex flex-wrap gap-2">
                          {t.context && <Chip label={`Includes: ${t.context.chip}`} />}
                          {t.withSources && <Chip label="With sources" />}
                        </div>
                      )}
                    </div>
                    {t.card && (
                      <Suspense fallback={null}>
                        <Card turn={t} />
                      </Suspense>
                    )}
                    {t.state !== "card" && (
                      <div className="px-3" aria-busy={t.state === "answering" || undefined}>
                        <p className="section-label">Ask AI</p>
                        {asked ? (
                          <>
                            <p id={questionId} className="text-sm text-text whitespace-pre-wrap break-words">
                              {asked.question}
                            </p>
                            <ChoiceButtons
                              clarification={asked}
                              labelledBy={questionId}
                              disabled={!again || !!blocked}
                              focus={choosing === t.id}
                              focused={choiceFocused}
                              onChoose={(value) => choose(t.id, value, namespace)}
                            />
                          </>
                        ) : (
                          t.answer && <AnswerText text={t.answer} cite={numberedCitations(numbers, rows, rowPrefix)} />
                        )}
                        {t.charts?.length ? (
                          <Suspense fallback={null}>
                            {t.charts.map((c, k) => (
                              // An answer's charts never change order: keyed by place.
                              <AnswerChart key={k} chart={c} />
                            ))}
                          </Suspense>
                        ) : null}
                        {t.state === "done" && t.chartsDropped?.length ? (
                          <Suspense fallback={null}>
                            <DroppedCharts dropped={t.chartsDropped} />
                          </Suspense>
                        ) : null}
                        {t.chartsNotKept ? (
                          <p className="mt-1 text-xs text-text-muted">{notKeptLine(t.chartsNotKept)}</p>
                        ) : null}
                        {/* The working line: the latest step while the answer reads, never blank. */}
                        {t.state === "answering" && (!t.answer || latestStep(t)) && (
                          <p className={t.answer ? "text-xs text-text-muted" : "text-sm text-text-muted"}>
                            {latestStep(t) ?? "Answering…"}
                          </p>
                        )}
                        {/* The label's slot: one line while the answer's sources are checked. */}
                        {t.state === "done" && checkingSources === t.id && (
                          <p className="mt-2 text-xs text-text-muted">Checking sources…</p>
                        )}
                        {listed && (
                          <Sources
                            citations={t.citations ?? []}
                            support={t.support}
                            checkLost={t.checkLost}
                            unknownNames={t.unknownNames ?? []}
                            scope={t.scope}
                            coverage={t.coverage}
                            answer={i + 1}
                            blocked={blocked}
                            askAgain={canAskWithSources ? () => askAgain(t, true) : undefined}
                            numbers={numbers}
                            idPrefix={rowPrefix}
                            namespace={namespace}
                            clarifying={!!asked}
                          />
                        )}
                        {/* What the answer's namespace set left unread, never named. */}
                        {listed && (t.unreadCount ?? 0) > 0 && (
                          <p className="mt-2 text-xs text-text-muted">{ANSWER_SET_UNREAD}</p>
                        )}
                        {listed && t.homeOnly && (
                          <p className="mt-2 text-xs text-text-muted">{ANSWER_READ_HOME_ONLY(homeKind(namespace))}</p>
                        )}
                        {t.state === "stopped" && <p className="text-xs text-text-muted mt-1">Stopped.</p>}
                        {t.error && (
                          <div className="mt-2">
                            <Alert
                              role="alert"
                              state="danger"
                              size="small"
                              text={
                                <span className="flex flex-col items-start gap-2">
                                  <span>{t.error}</span>
                                  {canRetry && (
                                    <Unavailable reason={blocked}>
                                      <Button
                                        type="secondary"
                                        htmlType="button"
                                        iconLeft="refresh"
                                        onClick={() => askAgain(t)}
                                      >
                                        Retry
                                      </Button>
                                    </Unavailable>
                                  )}
                                </span>
                              }
                            />
                          </div>
                        )}
                        <AnswerActions
                          turn={t}
                          answer={i + 1}
                          canCopy={canCopy}
                          askAgain={canRetry && !t.error ? () => askAgain(t) : undefined}
                          blocked={blocked}
                          org={org}
                          namespace={namespace}
                        />
                      </div>
                    )}
                  </li>
                );
              })}
            </ol>
          )}
        </div>
      </div>
      {/* With the chat off, not set up or failing nothing can be asked: the panel is its
          starters. */}
      {composer && !chatOff() && (
        <form
          className="px-4 py-3 border-t border-border shrink-0"
          aria-label="Ask AI"
          onSubmit={(e) => {
            e.preventDefault();
            send();
          }}
        >
          <div className="assistant-column space-y-2">
            {/* The namespaces the answer reads, while it can ask, then the page the question
                names. */}
            {(!blocked || context) && (
              <div className="flex min-w-0 flex-wrap items-center gap-2" data-testid="assistant-chip-row">
                {!blocked && <AnswerSetPicker home={namespace} />}
                {context && (
                  <span className="contents" data-testid="assistant-page-chip">
                    <Chip
                      label={`Includes: ${context.chip}`}
                      tip="Your question names this page; × leaves it out"
                      removeLabel="Don't include this page"
                      onRemove={() => {
                        useDock.setState({ pageOff: true, item: null });
                        field.current?.focus();
                      }}
                    />
                  </span>
                )}
              </div>
            )}
            {edited && (
              <div className="flex flex-wrap items-center gap-2" data-testid="assistant-editing">
                <p className="text-xs text-text-muted">
                  {editing?.withSources
                    ? "Editing your last question: Ask replaces its answer, asking with sources."
                    : "Editing your last question: Ask replaces its answer."}
                </p>
                <Button
                  type="secondary"
                  htmlType="button"
                  onClick={() => {
                    cancelEdit();
                    field.current?.focus();
                  }}
                >
                  Cancel edit
                </Button>
              </div>
            )}
            <TextAreaField
              ref={field}
              id="assistant-question"
              label="Question"
              placeholder={turns.length === 0 ? "Ask about this namespace" : "Ask a follow-up"}
              rows={3}
              value={draft}
              onChange={(v) => {
                useDock.setState({ draft: v });
                draftEdited();
              }}
              onKeyDown={onKeyDown}
              {...error}
            />
            <div className="flex flex-wrap items-center justify-end gap-2">
              {stoppable && (
                <Button type="secondary" htmlType="button" onClick={stop}>
                  Stop
                </Button>
              )}
              <Unavailable reason={sendBlocked}>
                <Button type="primary" htmlType="submit">
                  Ask
                </Button>
              </Unavailable>
            </div>
            {turns.length === 0 && saved && <p className="text-xs text-text-muted">{KEPT_HERE}</p>}
          </div>
        </form>
      )}
    </div>
  );
}
