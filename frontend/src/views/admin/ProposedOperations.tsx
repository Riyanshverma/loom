/**
 * Proposed operations: the statement shapes a live source's proven queries ran often enough,
 * by enough people, each a private draft a namespace admin approves into the source's spec
 * as a named operation. The section is drawn for an admin only, and only while a draft is
 * pending or the read failed. Approving runs the spec's golden check on the source, up to
 * 60 s, under the long bound; a call that ends without an answer reads the drafts again
 * before it says anything, since the server may have finished it: a draft gone from them
 * is no longer pending, which another admin's decision would also explain.
 */
import { useId, useState } from "react";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { LONG_CALL_MS } from "../../api";
import { listLearnings, reviewLearning, type LearningEntry } from "../../api/conversations";
import { Alert, Panel, SectionHeading, Summary, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListState } from "../../components/ui/ListState";
import { toast, type ToastKind } from "../../components/Toast";
import { refusalLine } from "../../lib/errorWords";
import { ApiError, isLostConnection } from "../../lib/errors";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { queueReadSignal } from "./queueReadSignal";

export const LIVE_OPERATION = "live_operation";
// The drafts one read lists; the worker proposes few shapes per source.
const READ = 50;
export const APPROVE_CHECKING = "Checking the operation against the live source, up to 60 s";
export const MAY_STILL_RUN = "The approval may still be running. Reload in a minute before you approve again.";
export const GOLDEN_LINE = "Approving adds these golden parameters, from the newest kept run:";
export const NO_GOLDEN =
  "No golden parameters can be read for this draft, so it cannot be approved: its live source is gone, or no kept run of this shape that you can read remains.";
// A proposed operation sets no audience: the Live tab's words for one without.
const AUDIENCE_LINE = "Every reader of this namespace can run it.";

// The Live tab's words module is not imported: it would split its own imports into chunks
// the shell's preload list names, past the boot budget.

/** A call that ended without an answer: cancelled, timed out or cut off. */
function unanswered(e: unknown): boolean {
  if (e instanceof ApiError) return false;
  const name = typeof e === "object" && e !== null && "name" in e ? String(e.name) : "";
  return name === "AbortError" || name === "TimeoutError" || (e instanceof Error && isLostConnection(e.message));
}

/** A parameter as the Live tab's operations table shows one with no bounds. */
const paramText = (p: Param) => `${p.name}: ${p.type}${p.required ? ", required" : ""}`;

/** A proposed operation's parameter: its name and type, each required. */
interface Param {
  name: string;
  type: string;
  required: boolean;
}

/** A draft's proposed value as the server serves it; a field it lacks reads as empty.
 *  `golden`: the golden parameters its approval adds, which the server reads from the
 *  shape's newest kept run; null when none remains. */
interface Proposal {
  registration: string;
  id: string;
  title: string;
  sql: string;
  params: Param[];
  golden: Record<string, unknown> | null;
  runs: number;
  principals: number;
  windowDays: number;
}

const record = (v: unknown): Record<string, unknown> =>
  v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
const text = (v: unknown) => (typeof v === "string" ? v : "");
const count = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : 0);

function proposalOf(row: LearningEntry): Proposal {
  const value = record(row.proposed_value);
  const op = record(value.operation);
  return {
    registration: text(value.registration),
    id: text(op.id),
    title: text(op.title),
    sql: text(op.sql),
    params: (Array.isArray(op.params) ? op.params : []).map(record).map((p) => ({
      name: text(p.name),
      type: text(p.type),
      required: p.required === true,
    })),
    golden: row.content_sha256 ? record(value.golden_params) : null,
    runs: count(value.runs),
    principals: count(value.principals),
    windowDays: count(value.window_days),
  };
}

/** A golden parameter's value as JSON: a string quoted, a number or a list as is. */
const goldenText = (v: unknown) => JSON.stringify(v) ?? String(v);

const plural = (n: number, one: string, many: string) => `${fmtInt(n)} ${n === 1 ? one : many}`;

/** The pending drafts of the namespace, as one read answers them. */
const readDrafts = (scope: { org: string; namespace: string }, signal?: AbortSignal) =>
  listLearnings(scope, "pending", READ, LIVE_OPERATION, { signal }).then((r) =>
    (r.rows ?? []).filter((row) => row.source_kind === LIVE_OPERATION),
  );

/**
 * One draft: its live source, its operation's id and title, who may run it, its parameters
 * and the golden parameters its approval adds, its statement behind a toggle, and how often
 * it ran. Approve sends the hash the server listed with those golden parameters, so a newer
 * run's are refused, and the refusal reads the drafts again to show them; with none to add
 * it is unavailable. It keeps the focus while the check runs, and Reject ignores a press
 * meanwhile. `reread` reads the drafts again and answers them, or null when the read
 * failed; `onDecided` hears of each decision written.
 */
function ProposedOperation({
  row,
  scope,
  reread,
  onDecided,
}: {
  row: LearningEntry;
  scope: { org: string; namespace: string };
  reread: () => Promise<LearningEntry[] | null>;
  onDecided: () => void;
}) {
  const ids = useId();
  const mounted = useMounted();
  const p = proposalOf(row);
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);

  const decided = (word: string, kind: ToastKind = "ok") => {
    toast(word, kind);
    onDecided();
  };

  const approve = async () => {
    if (busy) return;
    setBusy("approve");
    setError(null);
    try {
      await reviewLearning(scope, row.candidate_id, "promote", "", row.content_sha256, undefined, {
        signal: AbortSignal.timeout(LONG_CALL_MS),
      });
      if (!mounted.current) return;
      decided(`Approved ${p.id}`);
    } catch (e) {
      if (!mounted.current) return;
      if (unanswered(e)) {
        // The server may have finished: a draft gone from the drafts read again was
        // decided, by this approval or by another admin's review meanwhile.
        const now = await reread();
        if (now !== null && !now.some((r) => r.candidate_id === row.candidate_id)) {
          decided(`${p.id} is no longer pending`, "info");
          return;
        }
        if (mounted.current) setError(MAY_STILL_RUN);
        return;
      }
      // A newer run changed the golden parameters: the row reads them and their hash
      // again, so the next Approve sends what it shows.
      if (e instanceof ApiError && e.status === 409) await reread();
      if (mounted.current) setError(refusalLine(e));
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  const reject = async () => {
    if (busy) return;
    setBusy("reject");
    setError(null);
    try {
      await reviewLearning(scope, row.candidate_id, "reject", reason);
      if (mounted.current) decided(`Rejected ${p.id}`);
    } catch (e) {
      if (mounted.current) setError(refusalLine(e));
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  return (
    <Panel
      as="section"
      aria-label={p.id || row.candidate_id}
      header={
        <div className="min-w-0">
          <div className="font-mono text-sm wrap-anywhere">{p.id || row.candidate_id}</div>
          {p.title && <div className="text-sm wrap-anywhere">{p.title}</div>}
        </div>
      }
    >
      <div className="space-y-2 text-sm">
        <p className="m-0">
          {"Live source: "}
          <span className="font-mono wrap-anywhere">{p.registration}</span>
        </p>
        <p className="m-0">{AUDIENCE_LINE}</p>
        <p className="m-0 text-text-muted">
          {`Run ${plural(p.runs, "time", "times")} by ${plural(p.principals, "person", "people")}` +
            (p.windowDays > 0 ? ` in ${plural(p.windowDays, "day", "days")}.` : ".")}
        </p>
        {p.params.length > 0 ? (
          <ul aria-label={`Parameters of ${p.id}`} className="m-0 list-disc pl-5 font-mono text-xs">
            {p.params.map((param) => (
              <li key={param.name} className="wrap-anywhere">
                {paramText(param)}
              </li>
            ))}
          </ul>
        ) : (
          <p className="m-0 text-text-muted">No parameters.</p>
        )}
        {p.golden === null ? (
          <p className="m-0 text-text-muted">{NO_GOLDEN}</p>
        ) : (
          p.params.length > 0 && (
            <>
              <p className="m-0 text-text-muted">{GOLDEN_LINE}</p>
              <ul aria-label={`Golden parameters of ${p.id}`} className="m-0 list-disc pl-5 font-mono text-xs">
                {p.params.map((param) => (
                  <li key={param.name} className="wrap-anywhere">
                    {`${param.name} = ${goldenText(p.golden?.[param.name])}`}
                  </li>
                ))}
              </ul>
            </>
          )
        )}
        <details>
          <Summary>Statement</Summary>
          <pre className="mt-2 mb-0 overflow-x-auto whitespace-pre-wrap break-words font-mono text-xs">{p.sql}</pre>
        </details>
        <TextAreaField
          id={`${ids}-reason`}
          label="Reason for a rejection"
          value={reason}
          onChange={setReason}
          placeholder="Optional — recorded in the audit trail"
          rows={2}
        />
        {/* Mounted before it has text, so the line is announced. */}
        <div role="status" className="text-text-muted">
          {busy === "approve" ? APPROVE_CHECKING : ""}
        </div>
        {error && <Alert role="alert" state="danger" text={error} />}
        <div className="flex flex-wrap items-center justify-end gap-2">
          <BusyButton type="secondary" htmlType="button" iconLeft="cross" busy={busy !== null} onClick={reject}>
            Reject
          </BusyButton>
          {/* With no golden parameters to add, the server refuses the approval. */}
          <Unavailable reason={p.golden === null ? NO_GOLDEN : null}>
            <BusyButton type="primary" htmlType="button" iconLeft="check" busy={busy !== null} onClick={approve}>
              Approve
            </BusyButton>
          </Unavailable>
        </div>
      </div>
    </Panel>
  );
}

/**
 * The section, read when it mounts and again after each decision. `scope` is the namespace
 * it reads; `onDecided` hears of each approval or rejection, which the Review queue counts
 * again. A server without the read shows no section.
 */
export function ProposedOperations({
  scope,
  onDecided,
}: {
  scope: { org: string; namespace: string };
  onDecided?: () => void;
}) {
  const heading = useId();
  const [rows, setRows] = useState<LearningEntry[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [absent, setAbsent] = useState(false);
  const [reload, setReload] = useState(0);

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      readDrafts(scope, queueReadSignal(signal))
        .then((r) => live() && setRows(r))
        .catch((e) => live() && (isOpAbsent(e) ? setAbsent(true) : setError(e)));
    },
    [scope.org, scope.namespace, reload],
  );

  const reread = async () => {
    try {
      const now = await readDrafts(scope);
      setRows(now);
      return now;
    } catch {
      return null;
    }
  };

  if (absent || (!error && !rows?.length)) return null;
  return (
    <section aria-labelledby={heading} className="mb-6">
      <SectionHeading
        id={heading}
        label="Proposed operations"
        level={2}
        caption={rows?.length ? `${fmtInt(rows.length)} pending` : undefined}
      />
      <p className="m-0 mb-2 text-sm text-text-muted">
        Statement shapes people ran often through proven queries on a live source. Approving adds the operation to the
        source's approved spec as it is proposed; to rename its parameters or change its words, approve it, then set an
        edited spec on the Live tab.
      </p>
      {error ? (
        <ListState kind="error" things="proposed operations" error={error} onRetry={() => setReload((n) => n + 1)} />
      ) : (
        <div className="space-y-3">
          {(rows ?? []).map((row) => (
            <ProposedOperation
              key={row.candidate_id}
              row={row}
              scope={scope}
              reread={reread}
              onDecided={() => {
                setReload((n) => n + 1);
                onDecided?.();
              }}
            />
          ))}
        </div>
      )}
      {rows?.length === READ && (
        <p className="m-0 mt-2 text-xs text-text-muted">The {fmtInt(READ)} newest are listed.</p>
      )}
    </section>
  );
}
