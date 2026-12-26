import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import type { DecisionCheckFlag, DecisionConfirmation, DecisionOrigin } from "../api";
import { readDecision } from "../api/decisions";
import { reviewDecision, type CorrectedFields, type ReviewAction } from "../api/decisionReview";
import { chipLabel, flagGroups } from "../lib/checkFlags";
import { ORIGIN_WORDS, isDiscussion } from "../lib/decisionWords";
import { ApiError } from "../lib/errors";
import { navigationHref } from "../lib/state";
import { CopyButton } from "./CopyButton";
import { queueQuery, reviewNotice, waitsInQueue } from "./DecisionTrust";
import { toast, toastError } from "./Toast";
import { Modal, ModalFooter } from "./ui/Modal";
import { Alert, Unavailable } from "./ui";

// A person's review of a decision: Confirm, Edit and confirm…, Mark as wrong…, and
// Withdraw my confirmation (Reopen on a decision marked wrong). What the caller may do,
// and why an action is closed to them, is the server's (`review_actions`,
// `review_refusals`, `review_refusal_text`): the dashboard keeps no refusal sentence of its own.

const ORDER: readonly ReviewAction[] = ["confirm", "correct", "reject", "withdraw"];
const LABELS: Record<ReviewAction, string> = {
  confirm: "Confirm",
  correct: "Edit and confirm…",
  reject: "Mark as wrong…",
  withdraw: "Withdraw my confirmation",
};
const ICONS = { confirm: "check", correct: "pencil", reject: "cross", withdraw: "cross" } as const;
export const CHANGED_LINE = "Someone changed this decision since you opened it. Reload it to review the current text.";
export const WITHDRAWN = "Confirmation withdrawn.";
// A correction's withdraw keeps the edit, and names how the drawer changes it: Edit and
// confirm… on a conversation's decision, the drawer's own Edit elsewhere.
export const WITHDRAWN_EDIT_STAYS = {
  discussion: "Confirmation withdrawn. Your edit stays; use Edit and confirm… to change it.",
  other: "Confirmation withdrawn. Your edit stays; use Edit to change it.",
} as const;
export const WITHDRAW_EDIT_STAYS = "Withdraw my confirmation (your edit stays)";
export const MARKED_WRONG = "Marked as wrong.";
export const REOPENED = "Decision reopened.";
export const REOPENED_AS_ADMIN = "Decision reopened as namespace admin.";
export const REOPEN = "Reopen";
export const COPY_LINK = "Copy link to this decision";
const REASON_MAX = 500;
export const RECORD_UNREAD = "Couldn't read this decision's record. Reload to try again.";

export interface ReviewFields {
  review_actions?: string[];
  review_refusals?: Record<string, string>;
  review_refusal_text?: Record<string, string>;
  caller_review?: string;
  degraded?: string[];
  confirmation?: DecisionConfirmation;
  source_gone?: boolean;
  check_flags?: DecisionCheckFlag[];
}

/** What Confirm asks first when words of the decision wait to be checked: "Confirming
 *  marks 2 check flags as checked: 18 · number, Russia · name. Check them against the quote
 *  and the recording first."; '' when none waits, and Confirm sends at once. */
export function confirmFlagsLine(flags: DecisionCheckFlag[] | undefined): string {
  const open = flagGroups(flags ?? []).filter((g) => !g.reviewed);
  if (open.length === 0) return "";
  const n = open.length === 1 ? "1 check flag" : `${open.length} check flags`;
  return `Confirming marks ${n} as checked: ${open.map(chipLabel).join(", ")}. Check them against the quote and the recording first.`;
}

/** The link to the decision a person who can edit there opens, in its namespace: while it
 *  waits (`waitsInQueue`), the Review queue's Meetings and chat tab pinned to it, which lists
 *  it at every date; otherwise the Memories page with it open, which reads it in any state. */
export function decisionLink(namespace: string, memoryKey: string, waits: boolean): string {
  const path = waits
    ? navigationHref("admin:review_queue", queueQuery(memoryKey), namespace)
    : navigationHref("memories", { memory: memoryKey }, namespace);
  return typeof window === "undefined" ? path : new URL(path, window.location.origin).toString();
}

/** The review actions of one decision, from a read that serves them; nothing from a server
 *  a release behind. A read that could not decide them says so in their place. `onReviewed`
 *  reads the decision again after a review, sent or refused. `compact` (a list's row): the
 *  actions the caller may take as buttons, and why the others are closed as one line of the
 *  server's sentences, never a disabled button per action. */
export function DecisionReviewActions({
  org,
  namespace,
  memoryId,
  memoryKey,
  origin,
  status,
  contentSha256,
  fields,
  onReviewed,
  compact = false,
}: {
  org: string;
  namespace: string;
  memoryId: string;
  memoryKey: string;
  origin: DecisionOrigin;
  status?: string | null;
  contentSha256: string;
  fields: ReviewFields;
  onReviewed: () => void;
  compact?: boolean;
}) {
  const [busy, setBusy] = useState(false);
  const [marking, setMarking] = useState(false);
  const [editing, setEditing] = useState(false);
  const [confirming, setConfirming] = useState(false);
  if (!fields.review_actions) return null;
  const notice = reviewNotice(fields.degraded);
  if (notice) return <p className="mt-2 mb-0 text-xs text-text-muted">{notice.line}</p>;
  const offered = new Set(fields.review_actions);
  const discussion = isDiscussion(origin);
  // A document-origin or recorded decision keeps the drawer's own Edit, which changes
  // every part of the value; Edit and confirm… is for a conversation's decisions only.
  const shown = ORDER.filter(
    (a) =>
      (a !== "correct" || discussion) &&
      (offered.has(a) || (fields.review_refusals?.[a] && fields.review_refusal_text?.[a])),
  );
  // A participant who may not edit sends the decision to someone who can.
  const writerRequired = (["correct", "reject"] as const).some(
    (a) => fields.review_refusals?.[a] === "writer_required",
  );
  const copyLink = discussion && writerRequired;
  if (shown.length === 0 && !copyLink) return null;
  const rejected = status === "rejected";
  const waits = waitsInQueue({ origin, status, confirmation: fields.confirmation, source_gone: fields.source_gone });

  const send = async (action: ReviewAction, opts: { fields?: CorrectedFields; reason?: string } = {}) => {
    if (busy) return false;
    setBusy(true);
    let sent = false;
    try {
      const hashed = action !== "withdraw";
      const r = await reviewDecision({ org, namespace }, memoryId, action, {
        ifMatch: hashed ? contentSha256 : undefined,
        ...opts,
      });
      sent = true;
      const undo = { action: { label: "Undo", run: () => void send("withdraw") } };
      const participant = r.participant ? " (participant)" : "";
      if (action === "withdraw") {
        if (r.reopened) toast(r.as_admin ? REOPENED_AS_ADMIN : REOPENED, "ok");
        else if (fields.caller_review === "correct")
          toast(WITHDRAWN_EDIT_STAYS[discussion ? "discussion" : "other"], "ok");
        else toast(WITHDRAWN, "ok");
      } else if (action === "reject") toast(MARKED_WRONG, "ok", undo);
      else if (r.actor?.startsWith("process:")) toast("Checked by a process.", "ok");
      // No Undo after an edit: a withdraw takes back the confirmation, never the edit.
      else if (action === "correct") toast(`Edited and confirmed. Shown as confirmed by you${participant}.`, "ok");
      else toast(`Confirmed. Shown as confirmed by you${participant}.`, "ok", undo);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) toast(CHANGED_LINE, "info");
      else toastError(`${failedLabel(action, rejected)} failed`, e);
    } finally {
      setBusy(false);
    }
    onReviewed();
    return sent;
  };

  const label = (action: ReviewAction) => {
    if (action !== "withdraw") return LABELS[action];
    if (rejected) return REOPEN;
    return fields.caller_review === "correct" ? WITHDRAW_EDIT_STAYS : LABELS.withdraw;
  };
  const flagsLine = confirmFlagsLine(fields.check_flags);
  const open = (action: ReviewAction) => {
    if (action === "reject") setMarking(true);
    else if (action === "correct") setEditing(true);
    else if (action === "confirm" && flagsLine) setConfirming(true);
    else void send(action);
  };

  const button = (action: ReviewAction) => (
    <Button
      type={action === "confirm" ? "primary" : action === "reject" ? "danger" : "secondary"}
      htmlType="button"
      iconLeft={ICONS[action]}
      disabled={busy}
      onClick={() => open(action)}
    >
      {label(action)}
    </Button>
  );
  const after = (
    <>
      {copyLink && <CopyButton text={() => decisionLink(namespace, memoryKey, waits)} label={COPY_LINK} />}
      {confirming && (
        <Modal open onOpenChange={(v) => !v && setConfirming(false)} title="Confirm" className="max-w-[520px]">
          <p className="m-0 text-sm">{flagsLine}</p>
          <ModalFooter>
            <Button type="secondary" htmlType="button" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
            <Button
              type="primary"
              htmlType="button"
              disabled={busy}
              onClick={async () => {
                if (await send("confirm")) setConfirming(false);
              }}
            >
              Confirm
            </Button>
          </ModalFooter>
        </Modal>
      )}
      {marking && (
        <MarkWrongDialog
          origin={origin}
          busy={busy}
          onClose={() => setMarking(false)}
          onMark={async (reason) => {
            if (await send("reject", { reason })) setMarking(false);
          }}
        />
      )}
      {editing && (
        <EditDialog
          org={org}
          namespace={namespace}
          memoryKey={memoryKey}
          busy={busy}
          onClose={() => setEditing(false)}
          onSave={async (changed) => {
            if (await send("correct", { fields: changed })) setEditing(false);
          }}
        />
      )}
    </>
  );

  if (compact) {
    const refused = [...new Set(shown.filter((a) => !offered.has(a)).map((a) => fields.review_refusal_text?.[a]))];
    return (
      <div className="mt-2 flex flex-wrap items-center gap-2">
        {shown
          .filter((a) => offered.has(a))
          .map((action) =>
            action === "confirm" ? (
              <Unavailable key={action} tip={ORIGIN_WORDS[origin].confirmTip}>
                {button(action)}
              </Unavailable>
            ) : (
              <span key={action}>{button(action)}</span>
            ),
          )}
        {refused.length > 0 && <p className="m-0 text-xs text-text-muted">{refused.join(" ")}</p>}
        {after}
      </div>
    );
  }

  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      {shown.map((action) => (
        // A refused action's tooltip is the served sentence alone: what a confirm means is
        // for someone who can make one.
        <Unavailable
          key={action}
          reason={offered.has(action) ? null : fields.review_refusal_text?.[action]}
          tip={action === "confirm" && offered.has(action) ? ORIGIN_WORDS[origin].confirmTip : undefined}
        >
          {button(action)}
        </Unavailable>
      ))}
      {after}
    </div>
  );
}

function failedLabel(action: ReviewAction, rejected: boolean): string {
  if (action === "withdraw") return rejected ? "Reopen" : "Withdraw";
  if (action === "correct") return "Edit";
  if (action === "reject") return "Mark as wrong";
  return "Confirm";
}

/** The Mark as wrong dialog: what a mark does for a decision from `origin`, and an optional
 *  reason kept on the review record. */
function MarkWrongDialog({
  origin,
  busy,
  onClose,
  onMark,
}: {
  origin: DecisionOrigin;
  busy: boolean;
  onClose: () => void;
  onMark: (reason: string) => Promise<void>;
}) {
  const [reason, setReason] = useState("");
  return (
    <Modal open onOpenChange={(v) => !v && onClose()} title="Mark as wrong" className="max-w-[520px]">
      <div className="space-y-3 text-sm">
        <p className="m-0">{ORIGIN_WORDS[origin].markWrong}</p>
        <TextAreaField
          id="decision-mark-wrong-reason"
          label="Reason (optional, shown to writers of this namespace)"
          value={reason}
          onChange={setReason}
          rows={3}
          maxLength={REASON_MAX}
          disabled={busy}
        />
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Cancel
        </Button>
        <Button type="danger" htmlType="button" disabled={busy} onClick={() => void onMark(reason.trim())}>
          Mark as wrong
        </Button>
      </ModalFooter>
    </Modal>
  );
}

interface Draft {
  outcome: string;
  reasoning: string;
  alternatives: string;
}

/** The fields of `draft` that differ from `was`, trimmed; alternatives one per line. */
export function changedFields(was: Draft, draft: Draft): CorrectedFields {
  const out: CorrectedFields = {};
  const outcome = draft.outcome.trim();
  const reasoning = draft.reasoning.trim();
  if (outcome && outcome !== was.outcome.trim()) out.outcome = outcome;
  if (reasoning && reasoning !== was.reasoning.trim()) out.reasoning = reasoning;
  const lines = (t: string) =>
    t
      .split("\n")
      .map((l) => l.trim())
      .filter(Boolean);
  const alternatives = lines(draft.alternatives);
  if (alternatives.join("\n") !== lines(was.alternatives).join("\n")) out.alternatives = alternatives;
  return out;
}

/** Edit and confirm…: the decision's outcome, reasoning and alternatives as its record
 *  holds them, read when the editor opens; Save and confirm sends only the fields changed.
 *  The category and scenario stay: a new key is a new decision. */
function EditDialog({
  org,
  namespace,
  memoryKey,
  busy,
  onClose,
  onSave,
}: {
  org: string;
  namespace: string;
  memoryKey: string;
  busy: boolean;
  onClose: () => void;
  onSave: (changed: CorrectedFields) => Promise<void>;
}) {
  const [was, setWas] = useState<Draft | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    const unread = () => live && setError(RECORD_UNREAD);
    readDecision({ org, namespace }, memoryKey).then((d) => {
      if (!live) return;
      if (!d) return unread();
      const read = {
        outcome: d.outcome,
        reasoning: d.reasoning,
        alternatives: (d.alternatives ?? []).join("\n"),
      };
      setWas(read);
      setDraft(read);
    }, unread);
    return () => {
      live = false;
    };
  }, [org, namespace, memoryKey]);
  const changed = was && draft ? changedFields(was, draft) : {};
  const nothing = Object.keys(changed).length === 0;
  const set = (name: keyof Draft) => (value: string) => setDraft((d) => (d ? { ...d, [name]: value } : d));
  return (
    <Modal open onOpenChange={(v) => !v && onClose()} title="Edit and confirm" className="max-w-[600px]">
      <div className="space-y-3 text-sm">
        {error && <Alert role="alert" state="danger" text={error} />}
        {draft && (
          <>
            <TextAreaField
              id="decision-edit-outcome"
              label="Outcome"
              value={draft.outcome}
              onChange={set("outcome")}
              rows={2}
              maxLength={1000}
              disabled={busy}
            />
            <TextAreaField
              id="decision-edit-reasoning"
              label="Reasoning"
              value={draft.reasoning}
              onChange={set("reasoning")}
              rows={3}
              maxLength={4000}
              disabled={busy}
            />
            <TextAreaField
              id="decision-edit-alternatives"
              label="Alternatives (one per line)"
              value={draft.alternatives}
              onChange={set("alternatives")}
              rows={3}
              disabled={busy}
            />
          </>
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Cancel
        </Button>
        <Unavailable reason={draft && nothing ? "Change the outcome, reasoning or alternatives first." : null}>
          <Button
            type="primary"
            htmlType="button"
            disabled={busy || !draft || nothing}
            onClick={() => void onSave(changed)}
          >
            Save and confirm
          </Button>
        </Unavailable>
      </ModalFooter>
    </Modal>
  );
}
