import { memo, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  allowBoth,
  confirmDisagreement,
  declareAppliesTo,
  listDefinitionDisputes,
  listDefinitions,
  NotADefinition,
  type DefinitionClaim,
  type DefinitionDispute,
  type DefinitionDisputes,
  type DefinitionEntry,
  type DefinitionList,
} from "../../api/definitions";
import { removeAllowlist } from "../../api/review";
import { useIdentity, useStore } from "../../lib/state";
import { useAbortableEffect } from "../../lib/hooks";
import { callReason } from "../../lib/callReason";
import { ApiError, isPublicationPending } from "../../lib/errors";
import { errorLine, toastCommitted } from "../../lib/errorWords";
import { fmtInt } from "../../lib/format";
import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { isOpAbsent } from "../../lib/opAbsent";
import {
  definitionsAtLine,
  NO_DEFINITIONS_THEN,
  NOT_ANSWERED,
  RETURN_TO_TODAY,
  TODAYS_NAMES,
  WITHHELD_WORDS,
} from "../../lib/pastTimeWords";
import { kindLabel, stateLabel, stateTone } from "../../lib/reportWords";
import { useRowNav } from "../../lib/useRowNav";
import { MORE_SHOWN, useShowMore } from "../../lib/useShowMore";
import { Alert, fieldError, LoadingSkeleton, Panel, SectionHeading, Unavailable } from "../../components/ui";
import { focusInMain, ListState } from "../../components/ui/ListState";
import { ProposedOperations } from "./ProposedOperations";
import { queueReadSignal } from "./queueReadSignal";
import { ReviewItemLinks } from "./ReviewItemLinks";
import { ListTime } from "../../components/ui/ListTime";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { RowMenu } from "../../components/ui/RowMenu";
import { SkeletonCard, TableSkeleton } from "../../components/Skeleton";
import { confirmAction } from "../../components/ConfirmDialog";
import { DateRange, type DayRange } from "../../components/DateRange";
import { appliesTo } from "../../components/GuidanceLabel";
import { PastTimeControl, usePastTime } from "../../components/PastTimeControl";
import { toast, toastError } from "../../components/Toast";
import { ReportProblemButton } from "../../flows/ReportProblemButton";

/** Why a shared definition lapsed and what brings it back, by the server's reason. A reason
 *  this build does not hold shows as lapsed with no line. */
const LAPSE: Record<string, { why: string; next: string }> = {
  not_namespace_wide: {
    why: "It was shared from a memory other than the namespace-wide definition under its key.",
    next: "Stop sharing it, then share the namespace-wide definition.",
  },
  no_term: {
    why: "The shared text has no term, or its aliases are not a list of names.",
    next: "Give the definition a term and write any aliases as a list of names, then share it again.",
  },
  gone: {
    why: "Its definition was deleted.",
    next: "Restore it from Memories → Recently deleted. If its text is refused, write the definition in other words under the same key.",
  },
  superseded: {
    why: "Its definition was retired in favour of another memory.",
    next: "Restore it (the Auto-resolved tab lists what Loom retired), or stop sharing it.",
  },
  conflicted: {
    why: "Its definition is marked as conflicting with another memory.",
    next: "Resolve it on the Conflicts tab.",
  },
  duplicate: {
    why: "Its definition is marked as a duplicate of another memory.",
    next: "Settle it on the Duplicates tab.",
  },
  not_active: { why: "Its definition was rejected or replaced.", next: "Write the definition again." },
  expired: { why: "Its definition is past its expiry.", next: "Write it again with no expiry." },
  ended: { why: "Its definition is past the end of its validity.", next: "Write it again with no end date." },
  changed: {
    why: "Its definition was edited after it was shared.",
    next: "Open it and share the edited text, or revert the edit.",
  },
  sensitive: {
    why: "Its definition reads as sensitive.",
    next: "Correct its sensitivity label, or edit out the sensitive text and share it again.",
  },
};

// The memory drawer finds no memory for a definition that is deleted or past its expiry, so a
// row with one of these reasons has no open button.
const NO_DRAWER = new Set(["gone", "expired"]);

const HEADERS = [
  { label: "Term" },
  { label: "Status" },
  { label: "Served by another definition" },
  { label: "Shared", width: "110px" },
];
// With a menu column, for an answer where more than one definition serves a row's names.
const HEADERS_WITH_MENU = [...HEADERS, { label: <span className="sr-only">Actions</span>, width: "56px" }];

// One empty list for every render before the first answer: the memos key on it.
const NONE: DefinitionEntry[] = [];

/** How the list's rows are told apart, and each one's open button found. */
const ROWS = {
  key: (d: DefinitionEntry) => d.memory_key,
  rows: (box: HTMLDivElement | null): Array<[string, HTMLElement]> =>
    [...(box?.querySelectorAll<HTMLElement>("[data-row-open]") ?? [])].map((el) => [el.dataset.key ?? "", el]),
};

/** A definition that serves some of an entry's names: its key, its term when the same answer
 *  lists it, whether another listed definition has that term (`keyed`: the key then follows
 *  the term), and the names as their definition writes them. */
interface Winner {
  key: string;
  term: string | null;
  keyed: boolean;
  names: string[];
}

function winnersOf(entry: DefinitionEntry, terms: Map<string, string | null>, repeated: Set<string>): Winner[] {
  const names = new Map<string, string[]>();
  for (const { name, winner } of entry.lost) names.set(winner, [...(names.get(winner) ?? []), name]);
  return [...names].map(([key, held]) => {
    const term = terms.get(key) ?? null;
    return { key, term, keyed: term !== null && repeated.has(term), names: held };
  });
}

/** What a control calls a definition: its term, followed by its key where another listed
 *  definition has the same term, or its key when it has no term. */
const nameOf = (key: string, term: string | null, keyed: boolean) =>
  term === null ? key : keyed ? `${term} (${key})` : term;

/** The key after a term that another listed definition has too. */
const keyAfter = ({ key, keyed }: Winner) => keyed && <span className="font-mono text-xs"> ({key})</span>;

const servedBy = (names: string[]) =>
  `${names.map((n) => `"${n}"`).join(", ")} ${names.length === 1 ? "is" : "are"} served by`;

/** A definition's status badge and, under it, what the status asks of the reader. With
 *  `then` the list is of a record time: a lapsed row says why and not what brings it back,
 *  which is advice about today, and a row with no verdict is a copy whose text matches a
 *  deletion, shown by the withheld words with no badge. A memo over the entry, which is the
 *  same object between reads: Click UI's Badge measures its text on every render. */
const Status = memo(function Status({
  entry,
  ceiling,
  then,
}: {
  entry: DefinitionEntry;
  ceiling: number;
  then: boolean;
}) {
  if (entry.capped)
    return (
      <div className="min-w-0">
        <Badge text="Not checked" state="neutral" size="sm" />
        <div className="text-xs text-text-muted">Only the {fmtInt(ceiling)} most recently shared are checked.</div>
      </div>
    );
  if (entry.verdict === "governed") return <Badge text="Governed" state="success" size="sm" />;
  if (then && entry.verdict === null) return <span className="text-xs text-text-muted">{WITHHELD_WORDS}</span>;
  const lapse = LAPSE[entry.lapse_reason ?? ""];
  return (
    <div className="min-w-0">
      <Badge text="Lapsed" state="warning" size="sm" />
      {lapse && <div className="text-xs text-text-muted">{then ? lapse.why : `${lapse.why} ${lapse.next}`}</div>}
    </div>
  );
});

/** The names another definition serves. One winner is a link that opens it; several are
 *  plain lines, opened from the row's menu, so a row holds one action beside its term. */
function Served({ winners, onOpen }: { winners: Winner[]; onOpen: (key: string) => void }) {
  if (winners.length === 0) return <span className="text-text-muted">—</span>;
  if (winners.length === 1) {
    const [winner] = winners;
    const { key, term, keyed, names } = winner;
    return (
      <span>
        {servedBy(names)}{" "}
        <Link
          component="button"
          type="button"
          size="sm"
          weight={term === null ? "mono" : undefined}
          aria-label={`Open ${nameOf(key, term, keyed)}`}
          onClick={() => onOpen(key)}
        >
          {term ?? key}
          {keyAfter(winner)}
        </Link>
      </span>
    );
  }
  return (
    <div className="min-w-0">
      {winners.map((winner) => (
        <div key={winner.key}>
          {servedBy(winner.names)} {winner.term ?? <span className="font-mono text-xs">{winner.key}</span>}
          {keyAfter(winner)}
        </div>
      ))}
    </div>
  );
}

// A definition's text past this many characters is cut, the rest behind "Show all".
const LONG_BODY = 600;
// One empty list for every claim the server sent no reports for: the chips' memo keys on it.
const NO_REPORTS: NonNullable<DefinitionClaim["reports"]> = [];

/** A claim's text, whole: a long one is cut until the reader asks for all of it. */
function ClaimBody({ body }: { body: string | null }) {
  const [all, setAll] = useState(false);
  const id = useId();
  if (body === null)
    return (
      <p className="m-0 mt-2 text-xs text-text-muted">It has no text field, so it is compared by its whole value.</p>
    );
  const long = body.length > LONG_BODY;
  return (
    <div className="mt-2 min-w-0">
      <p id={id} className="m-0 whitespace-pre-wrap text-sm wrap-anywhere">
        {long && !all ? `${body.slice(0, LONG_BODY).trimEnd()}…` : body}
      </p>
      {long && (
        <Button
          type="empty"
          htmlType="button"
          aria-expanded={all}
          aria-controls={id}
          className="mt-0.5"
          onClick={() => setAll((v) => !v)}
        >
          {all ? "Show less" : "Show all"}
        </Button>
      )}
    </div>
  );
}

/** A claim's open problem reports as the server served them to the caller, one chip each
 *  with its kind and state. A memo over the claim's list, which is the same object between
 *  reads: Click UI's Badge measures its text on every render. */
const ClaimReports = memo(function ClaimReports({
  reports,
  more,
}: {
  reports: NonNullable<DefinitionClaim["reports"]>;
  more: boolean;
}) {
  if (reports.length === 0) return null;
  return (
    <ul aria-label="Open problem reports" className="m-0 mt-2 flex list-none flex-wrap items-center gap-1 p-0">
      {reports.map((r) => (
        <li key={r.report_id}>
          <Badge text={`${kindLabel(r.kind)} · ${stateLabel(r.state)}`} state={stateTone(r.state)} size="sm" />
        </li>
      ))}
      {more && <li className="text-xs text-text-muted">More reports</li>}
    </ul>
  );
});

/** One definition that holds a disputed name: its key, its names as written, its text, what
 *  it applies to with the reason given for it (or that its stored scope is not valid), who
 *  wrote it and from what, its open problem reports, and the buttons that open it, declare
 *  what it applies to and report a problem with it. No claim is marked as the right one.
 *  `setReason` is why the caller cannot edit a definition; `onReported` hears the report
 *  dialog close. */
function Claim({
  claim,
  setReason,
  onOpen,
  onScope,
  onReported,
}: {
  claim: DefinitionClaim;
  setReason: string | null;
  onOpen: (key: string) => void;
  onScope: (claim: DefinitionClaim) => void;
  onReported: () => void;
}) {
  const { org, namespace } = useIdentity();
  return (
    <li className="flex min-w-0 flex-col rounded-sm border border-border p-3">
      <div className="break-all font-mono text-xs text-text-muted">{claim.memory_key}</div>
      <div className="mt-1 text-sm wrap-anywhere">
        {claim.term}
        {claim.aliases.length > 0 && <span className="text-text-muted"> · {claim.aliases.join(" · ")}</span>}
      </div>
      <ClaimBody body={claim.body} />
      {claim.applies_to_invalid ? (
        <div className="mt-2 text-xs text-text-muted wrap-anywhere">Scope not valid</div>
      ) : (
        <>
          <div className="mt-2 text-xs text-text-muted wrap-anywhere">Applies to: {appliesTo(claim.applies_to)}</div>
          {claim.applies_to?.note && (
            <div className="mt-1 text-xs text-text-muted wrap-anywhere">Reason: {claim.applies_to.note}</div>
          )}
        </>
      )}
      {claim.actor && (
        <div className="mt-1 text-xs text-text-muted wrap-anywhere">
          Written by {claim.actor}
          {claim.source_class && ` · ${claim.source_class}`}
        </div>
      )}
      {claim.source_resource_id && (
        <div className="mt-1 text-xs text-text-muted wrap-anywhere">Source: {claim.source_resource_id}</div>
      )}
      <ClaimReports reports={claim.reports ?? NO_REPORTS} more={claim.reports_incomplete === true} />
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <Button
          type="secondary"
          htmlType="button"
          aria-label={`Open ${claim.memory_key}`}
          onClick={() => onOpen(claim.memory_key)}
        >
          Open
        </Button>
        <Unavailable reason={setReason}>
          <Button
            type="secondary"
            htmlType="button"
            aria-label={`Applies to… ${claim.memory_key}`}
            onClick={() => onScope(claim)}
          >
            Applies to…
          </Button>
        </Unavailable>
        {/* The definition saved for the whole namespace, at the text on screen: the dialog
            reads the row's exact version and files nothing when it holds another text. */}
        <ReportProblemButton
          place={{ org, namespace }}
          target={{ kind: "memory", key: claim.memory_key, agent: "-" }}
          read={{ write: { kind: "memory", sha256: claim.content_sha256 } }}
          onClosed={onReported}
        />
      </div>
    </li>
  );
}

// The longest team or product name the server reads, in characters: a longer one would be
// saved and then read as not declared.
const APPLIES_TO_MAX = 64;
const TOO_LONG = `Use at most ${fmtInt(APPLIES_TO_MAX)} characters.`;
// The longest reason the server reads, in characters.
const NOTE_MAX = 500;
const NOTE_TOO_LONG = `Use at most ${fmtInt(NOTE_MAX)} characters.`;
const BACKWARDS = "The end date is before the start date.";
const NOT_SHOWN = "The scope stored on this definition is not valid and is not shown. Saving replaces it.";
const MOVED = "This definition changed after the list was read, so nothing was saved. Close this and open it again.";
const GOVERNED =
  "This definition is governed. Saving edits it, so it stops being governed until an admin shares it again.";
const MAY_BE_GOVERNED =
  "Saving edits this definition. If it is governed, it stops being governed until an admin shares it again.";

/** The definition is not the one the claim was read from: edited since, or no longer an object. */
const moved = (e: unknown) =>
  e instanceof NotADefinition || (e instanceof ApiError && e.status === 409 && e.code === "PRECONDITION_FAILED");

/**
 * The dialog that declares the team, the product and the period a definition applies to,
 * with the reason. It starts on what the claim declares, and empty for a claim whose stored
 * scope is not valid. Save writes them into the definition's stored value under the hash the
 * claim was read with, which is an edit of the definition: `governed` says before Save
 * whether that ends its governed status (true), leaves none to end (false) or cannot be
 * told (null: the shared list is not read). A saved change bumps the store's version, so both
 * sections read again.
 */
function AppliesToDialog({
  claim,
  governed,
  onClose,
}: {
  claim: DefinitionClaim;
  governed: boolean | null;
  onClose: () => void;
}) {
  const identity = useIdentity();
  const bumpMemoriesVersion = useStore((s) => s.bumpMemoriesVersion);
  const id = useId();
  const stored = claim.applies_to_invalid ? undefined : claim.applies_to;
  const [team, setTeam] = useState(stored?.team ?? "");
  const [product, setProduct] = useState(stored?.product ?? "");
  const [period, setPeriod] = useState<DayRange>({
    from: stored?.effective_from ?? "",
    to: stored?.effective_to ?? "",
  });
  const [note, setNote] = useState(stored?.note ?? "");
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);
  const tooLong = (name: string) => (name.trim().length > APPLIES_TO_MAX ? TOO_LONG : null);
  // Two days written `YYYY-MM-DD` order as text.
  const backwards = period.from && period.to && period.to < period.from ? BACKWARDS : null;
  const noteTooLong = note.trim().length > NOTE_MAX ? NOTE_TOO_LONG : null;

  const save = async () => {
    if (busy || tooLong(team) || tooLong(product) || backwards || noteTooLong) return;
    setBusy(true);
    setRefusal(null);
    try {
      await declareAppliesTo(identity, claim, {
        team: team.trim(),
        product: product.trim(),
        effective_from: period.from,
        effective_to: period.to,
        note: note.trim(),
      });
      toast("Saved", "ok");
    } catch (e) {
      // Saved, with only lists and search behind: closed as after a success, not sent again.
      if (!isPublicationPending(e)) {
        setRefusal(moved(e) ? MOVED : `Couldn't save what it applies to: ${errorLine(e)}`);
        setBusy(false);
        // The list behind the dialog shows the definition as it was: read it again.
        if (moved(e)) bumpMemoriesVersion();
        return;
      }
      toastCommitted(e);
    }
    bumpMemoriesVersion();
    onClose();
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title="What this definition applies to"
      description="Two definitions of one name are shown as alternatives when both name a different team, both name a different product, or both give periods that share no day. Leave a field empty to declare nothing for it."
      className="w-full max-w-[520px]"
    >
      <form
        noValidate
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
      >
        <div className="break-all font-mono text-xs text-text-muted">{claim.memory_key}</div>
        {claim.applies_to_invalid && <Alert state="warning" text={NOT_SHOWN} />}
        <TextField
          id={`${id}team`}
          label="Team"
          value={team}
          onChange={setTeam}
          {...fieldError(`${id}team-error`, tooLong(team))}
        />
        <TextField
          id={`${id}product`}
          label="Product"
          value={product}
          onChange={setProduct}
          {...fieldError(`${id}product-error`, tooLong(product))}
        />
        <DateRange label="Period" value={period} onChange={setPeriod} error={backwards} />
        <TextField
          id={`${id}note`}
          label="Reason"
          value={note}
          onChange={setNote}
          {...fieldError(`${id}note-error`, noteTooLong)}
        />
        {governed !== false && <Alert state="warning" text={governed ? GOVERNED : MAY_BE_GOVERNED} />}
        {refusal && <Alert role="alert" state="danger" text={refusal} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" loading={busy}>
            Save
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

// `resolved: false` carries no cause, so the message names each one an admin can meet.
const NOT_RECORDED =
  "Not recorded: this server does not record it for definitions, a definition is gone, or the two were once marked as a conflict. After a conflict, declare what each applies to, or edit or delete one.";
const EDITED =
  "A definition changed after the list was read, so nothing was recorded. Close this and decide on the text as it reads now.";

/** What an admin records about the two definitions of a name: that both apply, or that
 *  they disagree. */
type Decision = "allow" | "confirm";
const DECISIONS = {
  allow: {
    send: allowBoth,
    title: "Allow both definitions",
    description:
      "Records that both definitions apply as they read now. An edit to either one ends the decision, and the name needs review again.",
    missing: "Say why both apply.",
    submit: "Allow both",
  },
  confirm: {
    send: confirmDisagreement,
    title: "Confirm the disagreement",
    description:
      "Records that you looked and the two definitions disagree as they read now. It prefers neither and settles nothing. An edit to either one ends it, and the name needs review again.",
    missing: "Say why they disagree.",
    submit: "Confirm disagreement",
  },
};

/**
 * The dialog in which an admin records a decision about the two definitions of a name, with
 * the reason. The decision is sent under the hash each claim was read with, so it is about
 * the two texts on screen. A recorded decision is reported to `onRecorded`; a refused one
 * stays open with what happened, and `onRefused` reads the list behind it again.
 */
function DecisionDialog({
  decision,
  claims: [first, second],
  onRecorded,
  onRefused,
  onClose,
}: {
  decision: Decision;
  claims: [DefinitionClaim, DefinitionClaim];
  onRecorded: () => void;
  onRefused: () => void;
  onClose: () => void;
}) {
  const words = DECISIONS[decision];
  const identity = useIdentity();
  const id = useId();
  const [reason, setReason] = useState("");
  // Shown once a save was tried without one.
  const [missing, setMissing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState<string | null>(null);

  const save = async () => {
    if (busy) return;
    const why = reason.trim();
    setMissing(!why);
    if (!why) return;
    setBusy(true);
    setRefusal(null);
    try {
      if (await words.send(identity, first, second, why)) {
        toast("Recorded", "ok");
        onRecorded();
        onClose();
        return;
      }
      setRefusal(NOT_RECORDED);
      onRefused();
    } catch (e) {
      setRefusal(moved(e) ? EDITED : `Couldn't record it: ${errorLine(e)}`);
      // The list behind the dialog shows a definition as it was: read it again.
      if (moved(e)) onRefused();
    }
    setBusy(false);
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={words.title}
      description={words.description}
      className="w-full max-w-[520px]"
    >
      <form
        noValidate
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
      >
        <div className="break-all font-mono text-xs text-text-muted">
          {first.memory_key}
          <br />
          {second.memory_key}
        </div>
        <TextField
          id={`${id}reason`}
          label="Reason"
          value={reason}
          onChange={setReason}
          {...fieldError(`${id}reason-error`, missing && !reason.trim() ? words.missing : null)}
        />
        {refusal && <Alert role="alert" state="danger" text={refusal} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" loading={busy}>
            {words.submit}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

/** What a dispute's state asks of the reader: nothing when its definitions are alternatives
 *  or an admin allowed them, and nothing new when an admin confirmed that they disagree.
 *  Any other state, one this build does not hold and none (a server that tells none apart)
 *  need review. */
type Standing = "alternatives" | "allowed" | "confirmed" | "review";
const standingOf = ({ state }: DefinitionDispute): Standing =>
  state === "alternatives" || state === "allowed" || state === "confirmed" ? state : "review";
// Those that need review first, then the confirmed disagreements, then the settled names.
const ORDER: Record<Standing, number> = { review: 0, confirmed: 1, alternatives: 2, allowed: 2 };

const BADGES = {
  alternatives: <Badge text="Alternatives" state="neutral" size="sm" />,
  allowed: <Badge text="Allowed" state="success" size="sm" />,
  // Never "Confirmed" alone, which reads as approval of a definition.
  confirmed: <Badge text="Disagreement confirmed" state="warning" size="sm" />,
  review: <Badge text="Disputed" state="warning" size="sm" />,
};

/** A dispute's badge. A memo over the standing: Click UI's Badge measures its text on every render. */
const StateBadge = memo(function StateBadge({ standing }: { standing: Standing }) {
  return BADGES[standing];
});

/** What withdrawing the record of a decision asks first, and how its button is named. */
const WITHDRAWALS: Record<Decision, { title: string; removed: string; label: (a: string, b: string) => string }> = {
  allow: {
    title: "Withdraw this decision?",
    removed: "The record that both definitions apply is removed",
    label: (a, b) => `Withdraw the decision that ${a} and ${b} both apply`,
  },
  confirm: {
    title: "Withdraw this confirmation?",
    removed: "The record that the two definitions disagree is removed",
    label: (a, b) => `Withdraw the confirmation of ${a} and ${b}`,
  },
};

/** The pair a recorded decision is about, and whether the decision still holds. */
type Recorded = { memory_key_a: string; memory_key_b: string; current: boolean };

/** The decisions recorded for a dispute's definitions, one line each: who allowed the pair
 *  or confirmed that it disagrees, and why, or that a definition changed since. A pair is
 *  named where the dispute holds more than one. Each line carries Withdraw, which asks
 *  first and then removes its record (`withdrawReason` is why the caller cannot);
 *  `onWithdrawn` hears of a removed one, with the button that was pressed. */
function Decisions({
  dispute,
  withdrawReason,
  onWithdrawn,
}: {
  dispute: DefinitionDispute;
  withdrawReason: string | null;
  onWithdrawn: (button: HTMLElement) => void;
}) {
  const identity = useIdentity();
  const exceptions = dispute.exceptions ?? [];
  const confirmations = dispute.confirmations ?? [];
  if (exceptions.length + confirmations.length === 0) return null;
  const named = dispute.claims.length > 2;
  const withdraw = async (
    decision: Decision,
    { memory_key_a, memory_key_b, current }: Recorded,
    button: HTMLElement,
  ) => {
    const { title, removed } = WITHDRAWALS[decision];
    // Removing a record sends its name to review only when the record still holds and a
    // recorded decision holds the name's state. What the definitions apply to holds
    // alternatives, whatever is recorded, and a name in review needs it already.
    const standing = standingOf(dispute);
    const toReview = current && (standing === "allowed" || standing === "confirmed");
    const sure = await confirmAction({
      title,
      message: toReview ? `${removed}, and the name needs review again.` : `${removed}.`,
      confirmLabel: "Withdraw",
      danger: true,
    });
    if (!sure) return;
    try {
      // The pair alone names the record, whichever decision it holds.
      await removeAllowlist({ org: identity.org, namespace: identity.namespace }, memory_key_a, memory_key_b);
      toast("Withdrawn", "ok");
      onWithdrawn(button);
    } catch (e) {
      toastError("Couldn't withdraw it", e);
    }
  };
  const withdrawButton = (decision: Decision, record: Recorded) => (
    <Unavailable reason={withdrawReason}>
      <Button
        type="empty"
        htmlType="button"
        aria-label={WITHDRAWALS[decision].label(record.memory_key_a, record.memory_key_b)}
        onClick={(e) => void withdraw(decision, record, e.currentTarget)}
      >
        Withdraw
      </Button>
    </Unavailable>
  );
  return (
    <div className="mb-3 space-y-1 text-xs text-text-muted wrap-anywhere">
      {confirmations.map((c) => (
        <p key={`confirmed ${c.memory_key_a} ${c.memory_key_b}`} className="m-0">
          {c.current ? "Disagreement confirmed" : "Changed since it was confirmed"}
          {named && (
            <span className="font-mono">
              {" "}
              ({c.memory_key_a}, {c.memory_key_b})
            </span>
          )}
          . Confirmed by {c.confirmed_by} <ListTime time={c.confirmed_at} />: {c.reason} {withdrawButton("confirm", c)}
        </p>
      ))}
      {exceptions.map((e) => (
        <p key={`${e.memory_key_a} ${e.memory_key_b}`} className="m-0">
          {e.current ? "Both apply" : "Changed since it was allowed"}
          {named && (
            <span className="font-mono">
              {" "}
              ({e.memory_key_a}, {e.memory_key_b})
            </span>
          )}
          . Allowed by {e.allowed_by} <ListTime time={e.allowed_at} />: {e.reason} {withdrawButton("allow", e)}
        </p>
      ))}
    </div>
  );
}

const plural = (n: number, one: string, many: string) => `${fmtInt(n)} ${n === 1 ? one : many}`;

/**
 * The names whose current definitions differ, above the shared list: one panel per dispute,
 * those that need review first, its definitions side by side in key order. Read when the
 * panel opens and after every change the drawer or the Applies to dialog makes. `reason` is
 * why the caller cannot read it; with one the section shows it and reads nothing. A server
 * without the read shows no section. `setReason` is why the caller cannot edit a definition,
 * and `governed` says whether the definition under a key is governed (null: not known).
 * `onAnswered` gets the store's version each read that answered, or failed, was started at.
 *
 * A name that needs review and holds exactly two definitions offers Allow both, an admin's
 * decision that both apply, and Confirm disagreement, an admin's record that they disagree
 * (`allowReason` is why the caller cannot record either); the list is read again after
 * each, and `onDecided` hears of each recorded decision. A name whose disagreement is
 * confirmed still offers Allow both. With more definitions the name says what settles it
 * instead. `withdrawReason` is why the caller cannot withdraw a recorded decision; after a
 * withdrawal the list is read again and `onDecided` hears of it too, and the focus the
 * removed line held goes to the first button of its name.
 *
 * Each definition shows the open problem reports the server served this caller and takes a
 * new one; the list is read again when the report dialog closes. A read whose reports
 * could not be read says so under the list, with a retry.
 *
 * `term` filters the read to the one name it holds: a line above the list says so, with
 * the button that drops it (`onClearTerm`). A server that did not apply the filter
 * answered every name, and the line says that instead.
 *
 * The read takes no time. With `todays` the list under it is of a record time, and a line
 * under the heading says these names and definitions are today's.
 */
function DisputesSection({
  reason,
  setReason,
  allowReason,
  withdrawReason,
  governed,
  onOpen,
  onAnswered,
  onDecided,
  term,
  onClearTerm,
  todays = false,
}: {
  reason: string | null;
  setReason: string | null;
  allowReason: string | null;
  withdrawReason: string | null;
  governed: (key: string) => boolean | null;
  onOpen: (key: string) => void;
  onAnswered: (version: number) => void;
  onDecided?: () => void;
  term: string | null;
  onClearTerm?: () => void;
  todays?: boolean;
}) {
  const identity = useIdentity();
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  const [read, setRead] = useState<DefinitionDisputes | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [absent, setAbsent] = useState(false);
  const [reload, setReload] = useState(0);
  // The claim whose Applies to dialog is open.
  const [scoping, setScoping] = useState<DefinitionClaim | null>(null);
  // The decision whose dialog is open, and the two claims it is about.
  const [deciding, setDeciding] = useState<{
    decision: Decision;
    claims: [DefinitionClaim, DefinitionClaim];
  } | null>(null);
  const heading = useId();
  // Those that need review first; each group keeps the server's order.
  const disputes = useMemo(
    () => [...(read?.disputes ?? [])].sort((a, b) => ORDER[standingOf(a)] - ORDER[standingOf(b)]),
    [read],
  );
  const readAgain = () => setReload((n) => n + 1);
  // A decision recorded or withdrawn: the names are read again, and the host counts again.
  const decided = () => {
    readAgain();
    onDecided?.();
  };
  // The name the list on screen was read for.
  const readFor = useRef(term);
  const section = useRef<HTMLElement>(null);
  // The name a decision was withdrawn from (its panel's label) and the Withdraw button
  // pressed, kept because an answer asked for earlier still draws it. The read that removes
  // the button drops the focus it held to the page: that focus goes to the first button
  // left in the name's panel, or to the page's heading when the name is not drawn.
  const withdrawn = useRef<{ from: string; button: HTMLElement } | null>(null);
  useLayoutEffect(() => {
    const pending = withdrawn.current;
    if (pending === null || pending.button.isConnected) return;
    withdrawn.current = null;
    if (document.activeElement !== document.body) return;
    const panels = [...(section.current?.querySelectorAll<HTMLElement>("section[aria-label]") ?? [])];
    focusInMain(
      panels.find((p) => p.getAttribute("aria-label") === pending.from)?.querySelector<HTMLElement>("button") ?? null,
    );
  });

  useAbortableEffect(
    (signal, live) => {
      if (reason) {
        // What is held may be another role's answer.
        setRead(null);
        return;
      }
      setError(null);
      if (readFor.current !== term) {
        // What is held answers another name.
        readFor.current = term;
        setRead(null);
      }
      listDefinitionDisputes(
        { org: identity.org, namespace: identity.namespace },
        { term, signal: queueReadSignal(signal) },
      )
        .then((r) => live() && setRead(r))
        .catch((e) => live() && (isOpAbsent(e) ? setAbsent(true) : setError(e)))
        .finally(() => live() && onAnswered(memoriesVersion));
    },
    [identity.org, identity.namespace, reload, memoriesVersion, reason, term],
  );

  if (absent) return null;
  const found = read?.disputes.length ?? 0;
  // A server that filters by no name names the field it did not apply.
  const unfiltered = !!term && !!read?.ignored_args?.includes("term");
  const noneOfTerm = !!term && !unfiltered && !error && read !== null && found === 0;
  return (
    <section ref={section} aria-labelledby={heading} className="mb-6">
      <SectionHeading
        id={heading}
        label="Names with definitions that differ"
        level={2}
        caption={found > 0 ? `${fmtInt(found)} found` : undefined}
      />
      {todays && !reason && <p className="m-0 mb-2 text-sm text-text-muted">{TODAYS_NAMES}</p>}
      {term && !reason && (
        <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
          <p className="m-0 min-w-0 wrap-anywhere" role="status">
            {unfiltered ? (
              "This server did not apply the name filter."
            ) : noneOfTerm ? (
              `No definitions of "${term}" differ.`
            ) : (
              <>
                Name: <span className="font-mono">{term}</span>
              </>
            )}
          </p>
          <Link component="button" type="button" size="sm" onClick={onClearTerm}>
            Clear the name filter
          </Link>
        </div>
      )}
      {reason ? (
        <p className="m-0 text-sm text-text-muted">{reason}</p>
      ) : error ? (
        <ListState kind="error" things="names with definitions that differ" error={error} onRetry={readAgain} />
      ) : read === null ? (
        <LoadingSkeleton label="Loading names with definitions that differ">
          <SkeletonCard />
        </LoadingSkeleton>
      ) : (
        <>
          {noneOfTerm ? null : found === 0 ? (
            <p className="m-0 text-sm text-text-muted">
              {read.compared === 0
                ? "No definitions were compared."
                : `No name has definitions that differ, among ${fmtInt(read.compared)} compared.`}
            </p>
          ) : (
            <div className="space-y-3">
              {disputes.map((d) => (
                <Panel
                  key={d.names[0]}
                  as="section"
                  aria-label={d.names.join(", ")}
                  header={
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                      <div className="min-w-0 font-mono text-sm wrap-anywhere">{d.names.join(" · ")}</div>
                      <StateBadge standing={standingOf(d)} />
                    </div>
                  }
                >
                  <Decisions
                    dispute={d}
                    withdrawReason={withdrawReason}
                    onWithdrawn={(button) => {
                      decided();
                      withdrawn.current = { from: d.names.join(", "), button };
                    }}
                  />
                  <ul className="m-0 grid list-none grid-cols-1 gap-3 p-0 md:grid-cols-2">
                    {d.claims.map((c) => (
                      <Claim
                        key={c.memory_key}
                        claim={c}
                        setReason={setReason}
                        onOpen={onOpen}
                        onScope={setScoping}
                        onReported={readAgain}
                      />
                    ))}
                  </ul>
                  {(standingOf(d) === "review" || standingOf(d) === "confirmed") &&
                    (d.claims.length === 2 ? (
                      <div className="mt-3 flex flex-wrap gap-2">
                        <Unavailable reason={allowReason}>
                          <Button
                            type="secondary"
                            htmlType="button"
                            aria-label={`Allow both… ${d.names.join(", ")}`}
                            onClick={() => setDeciding({ decision: "allow", claims: [d.claims[0], d.claims[1]] })}
                          >
                            Allow both…
                          </Button>
                        </Unavailable>
                        {standingOf(d) === "review" && (
                          <Unavailable reason={allowReason}>
                            <Button
                              type="secondary"
                              htmlType="button"
                              aria-label={`Confirm disagreement… ${d.names.join(", ")}`}
                              onClick={() => setDeciding({ decision: "confirm", claims: [d.claims[0], d.claims[1]] })}
                            >
                              Confirm disagreement…
                            </Button>
                          </Unavailable>
                        )}
                      </div>
                    ) : standingOf(d) === "confirmed" ? null : (
                      <p className="m-0 mt-3 text-xs text-text-muted">
                        More than two definitions hold this name: declare what each applies to, or correct them.
                      </p>
                    ))}
                </Panel>
              ))}
            </div>
          )}
          {read.reports_unread && (
            <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
              <p className="m-0" role="status">
                Problem reports could not be read.
              </p>
              <Link component="button" type="button" size="sm" onClick={readAgain}>
                Read them again
              </Link>
            </div>
          )}
          <div className="mt-2 space-y-1 text-xs text-text-muted">
            <p className="m-0">
              Compared: definitions saved for the whole namespace under a definition key. A definition an agent saved
              under its own name is not compared.
            </p>
            {found > 0 && (
              <>
                <p className="m-0">
                  A name leaves this list when its definitions say the same: edit or delete one of them.
                </p>
                <p className="m-0">
                  Definitions meant for different teams, products or periods are alternatives once each says which it
                  applies to.
                </p>
                <p className="m-0">
                  An admin can allow two definitions that both apply. The decision holds until either one is edited or
                  it is withdrawn.
                </p>
              </>
            )}
            {read.capped && (
              <p className="m-0">
                {plural(read.compared, "definition", "definitions")} compared; more exist that were not.
              </p>
            )}
            {read.skipped > 0 && (
              <p className="m-0">
                {plural(read.skipped, "definition was", "definitions were")} not compared: no term, aliases that are not
                a list of names, names too long to compare, or a high sensitivity label.
              </p>
            )}
            {read.unread_names.length > 0 && (
              <p className="m-0">
                Too much text to read at once, so these names were not compared:{" "}
                <span className="font-mono wrap-anywhere">{read.unread_names.join(" · ")}</span>
              </p>
            )}
          </div>
        </>
      )}
      {/* Outside the read's states: a read that fails behind the open dialog keeps it, with what was typed. */}
      {scoping && (
        <AppliesToDialog claim={scoping} governed={governed(scoping.memory_key)} onClose={() => setScoping(null)} />
      )}
      {deciding && (
        <DecisionDialog
          decision={deciding.decision}
          claims={deciding.claims}
          onRecorded={decided}
          onRefused={readAgain}
          onClose={() => setDeciding(null)}
        />
      )}
    </section>
  );
}

/**
 * Definitions: for an admin, the operations proposed from proven queries
 * (`ProposedOperations`), then the names whose current definitions differ, then the
 * namespace's shared definitions, the most recently shared first, each with whether it is
 * governed, why a lapsed one lapsed and what brings it back, and the names another definition
 * serves. A row or a differing definition opens in the memory drawer, where an admin edits it,
 * shares it or stops sharing it; besides an admin's review of a proposed operation, the
 * panel's one write is what a differing definition applies to, which a writer declares in a
 * dialog. A row whose definition is deleted or past its expiry has no drawer to open: its line
 * says what brings it back.
 *
 * `listReason` is why the caller cannot read the list (the role it needs, or that the role is
 * not known yet); with one the list shows it and reads nothing. The differing names are a
 * viewer's read with their own reason; when the two reasons are one, one line says it.
 * `onDecided` hears of each decision an admin records or withdraws, which the Review queue
 * counts again.
 * `term` is the name the differing names are filtered to, and `onClearTerm` drops it; the
 * list of shared definitions is not filtered.
 *
 * A caller who reads the list can read it as recorded at another time, kept in the address
 * (`?known_as_of=`) with the time the memory drawer's History reads at. The list is then
 * the one shared then and the panel takes no edit: each edit control stays in view with the
 * reason to return to today. The differing names stay today's and say so, and no proposed
 * operation is shown. An answer for a time that carries no coverage is today's list: none of
 * it is shown.
 */
export function DefinitionsPanel({
  listReason,
  onDecided,
  term = null,
  onClearTerm,
}: {
  listReason: string | null;
  onDecided?: () => void;
  term?: string | null;
  onClearTerm?: () => void;
}) {
  const identity = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const inspectedMemoryKey = useStore((s) => s.inspectedMemoryKey);
  // Bumped by every write the memory drawer makes, and by the header's New memory and New
  // document: the list is read again.
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  // The differing names are a viewer's read: gated here, apart from the list's admin read.
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(identity.namespace);
  const disputesReason = callReason("memory.definitions.disputes", roleRead, whoami, identity.namespace);
  // Declaring what a definition applies to is an edit of it: a writer's.
  const setReason = callReason("memory.set", roleRead, whoami, identity.namespace);
  // Recording that two definitions both apply, or that they disagree, is an admin's decision.
  const allowReason = callReason("conflicts.resolve", roleRead, whoami, identity.namespace);
  const withdrawReason = callReason("conflicts.allowlist_remove", roleRead, whoami, identity.namespace);
  // The operations proposed from proven queries are private drafts an admin approves.
  const reviewReason = callReason("learnings.review", roleRead, whoami, identity.namespace);
  // The record time the list is read at; a caller who cannot read the list has none.
  const [time, setTime] = usePastTime();
  const at = listReason ? null : time.knownAsOf;
  // While the list is of then, every edit is off, whatever the caller's role.
  const readOnly = at === null ? null : RETURN_TO_TODAY;
  // The last answer and the last failure, each with the time it answers. Compared in
  // render, so neither is drawn under another time while the next read is out.
  const [held, setHeld] = useState<{ at: string | null; list: DefinitionList } | null>(null);
  const list = held !== null && held.at === at ? held.list : null;
  const [failed, setFailed] = useState<{ at: string | null; error: unknown } | null>(null);
  const error = failed !== null && failed.at === at ? failed.error : null;
  const [reload, setReload] = useState(0);
  // The read asked for, and the one the rows on screen answer. Compared in render, so a
  // change and the drawer's close that land in one update find the list being read.
  const asked = `${reload}/${memoriesVersion}/${at ?? ""}`;
  const [answered, setAnswered] = useState<string | null>(null);
  const reading = !listReason && answered !== asked;
  // The same for the differing names, whose section reports the version it answered at.
  const [compared, setCompared] = useState<number | null>(null);
  const comparing = !disputesReason && compared !== memoriesVersion;
  const panel = useRef<HTMLDivElement>(null);
  const timeBox = useRef<HTMLDivElement>(null);

  useAbortableEffect(
    (signal, live) => {
      if (listReason) {
        // The next read is the first again: what is held may be another role's answer.
        setAnswered(null);
        return;
      }
      setFailed(null);
      listDefinitions(
        { org: identity.org, namespace: identity.namespace },
        { signal: queueReadSignal(signal), known_as_of: at },
      )
        .then((r) => {
          if (!live()) return;
          // An answer for a time without coverage is today's list, from a server that did
          // not read the time: none of it is kept.
          if (at !== null && !r.coverage) setFailed({ at, error: NOT_ANSWERED });
          else setHeld({ at, list: r });
        })
        .catch((e) => live() && setFailed({ at, error: e }))
        .finally(() => live() && setAnswered(asked));
    },
    [identity.org, identity.namespace, reload, memoriesVersion, listReason, at],
  );

  // Today is drawn only while a time is chosen, so pressing it removes the button that
  // held the focus: the time field takes it. Not under the open drawer, whose History has
  // its own Today: the drawer keeps the focus.
  const wasAt = useRef(at);
  useEffect(() => {
    const before = wasAt.current;
    wasAt.current = at;
    if (before !== null && at === null && !inspectedMemoryKey && document.activeElement === document.body)
      timeBox.current?.querySelector("input")?.focus();
  }, [at]);

  const definitions = list?.definitions ?? NONE;
  const {
    shown,
    list: box,
    moreLabel,
    showMore,
  } = useShowMore<DefinitionEntry, HTMLDivElement>(definitions, MORE_SHOWN, ROWS, null, () => panel.current);
  // The terms are one tab stop, as every row list (lib/useRowNav).
  const nav = useRowNav({ enabled: !inspectedMemoryKey && shown.length > 0 });
  const terms = useMemo(() => new Map(definitions.map((d) => [d.memory_key, d.term])), [definitions]);
  // The terms more than one listed definition has, as written: their rows show the key too.
  const repeated = useMemo(() => {
    const seen = new Set<string>();
    const again = new Set<string>();
    for (const { term } of definitions) {
      if (term === null) continue;
      if (seen.has(term)) again.add(term);
      seen.add(term);
    }
    return again;
  }, [definitions]);
  const menus = useMemo(
    () => definitions.some((d) => winnersOf(d, terms, repeated).length > 1),
    [definitions, terms, repeated],
  );
  // Whether the definition under a key is governed, as the shared list on screen says; null
  // when it does not say: the list is not read, is the list of another time, or holds the
  // key unchecked or not at all while more are shared than it lists.
  const governed = (key: string) => {
    if (listReason || at !== null || error || list === null) return null;
    const entry = definitions.find((d) => d.memory_key === key);
    if (!entry) return list.count > definitions.length ? null : false;
    return entry.capped ? null : entry.verdict === "governed";
  };

  // The row whose control opened the drawer. Once the drawer is closed and both sections are
  // read, a control that is gone (a winner's link, the menu, the row itself, a differing
  // definition's button) left the focus on the page: it goes to that row's term, or to the
  // panel when the row is not drawn.
  const opener = useRef<string | null>(null);
  const open = (row: string, key: string) => {
    opener.current = row;
    inspect(key, { agent: "-" });
  };
  useEffect(() => {
    const row = opener.current;
    if (row === null || inspectedMemoryKey || reading || comparing) return;
    opener.current = null;
    if (document.activeElement !== document.body) return;
    (ROWS.rows(box.current).find(([key]) => key === row)?.[1] ?? panel.current)?.focus();
  }, [inspectedMemoryKey, reading, comparing]);

  // One wrapper in every state, so the focus a closed drawer leaves it survives any answer.
  return (
    <div ref={panel} tabIndex={-1} className="outline-none">
      {listReason === null && (
        <div className="mb-4 space-y-2" ref={timeBox}>
          <PastTimeControl
            recordOnly
            time={time}
            onChange={setTime}
            coverage={at !== null && !error ? (list?.coverage ?? null) : null}
          />
          {at !== null && <Alert role="status" state="info" size="small" text={definitionsAtLine(at)} />}
        </div>
      )}
      {listReason !== null && listReason === disputesReason ? (
        <p className="m-0 text-sm text-text-muted">{listReason}</p>
      ) : (
        <>
          {/* Today's drafts: none is offered while the list is of another time. */}
          {reviewReason === null && at === null && (
            <ProposedOperations scope={{ org: identity.org, namespace: identity.namespace }} onDecided={onDecided} />
          )}
          <DisputesSection
            reason={disputesReason}
            setReason={readOnly ?? setReason}
            allowReason={readOnly ?? allowReason}
            withdrawReason={readOnly ?? withdrawReason}
            governed={governed}
            onOpen={(key) => open(key, key)}
            onAnswered={setCompared}
            onDecided={onDecided}
            term={term}
            onClearTerm={onClearTerm}
            todays={at !== null}
          />
          <SectionHeading
            label="Shared definitions"
            level={2}
            caption={
              listReason || list === null
                ? undefined
                : list.count <= list.ceiling
                  ? `${fmtInt(list.count)} shared`
                  : `${fmtInt(list.ceiling)} of ${fmtInt(list.count)} checked`
            }
          />
          {listReason ? (
            <p className="m-0 text-sm text-text-muted">{listReason}</p>
          ) : error ? (
            <ListState kind="error" things="shared definitions" error={error} onRetry={() => setReload((n) => n + 1)} />
          ) : list?.definitions.length === 0 ? (
            <ListState
              kind="empty"
              icon="book"
              title="No shared definitions"
              actions={at === null && <ReviewItemLinks memoriesOnly />}
              description={
                at !== null
                  ? NO_DEFINITIONS_THEN
                  : "An admin can open a namespace definition, such as definition/active-customer, and choose Share with every agent here from its menu. Definitions kept by one agent stay out of this list."
              }
            />
          ) : (
            <>
              <div ref={nav}>
                <div ref={box}>
                  <Table
                    aria-label="Shared definitions"
                    aria-busy={list === null || reading || undefined}
                    noDataMessage={list === null ? <TableSkeleton label="Loading shared definitions" /> : undefined}
                    size="sm"
                    headers={menus ? HEADERS_WITH_MENU : HEADERS}
                    rows={shown.map((d) => {
                      const keyed = d.term !== null && repeated.has(d.term);
                      const winners = winnersOf(d, terms, repeated);
                      return {
                        id: d.memory_key,
                        items: [
                          {
                            label: (
                              <div className="min-w-0">
                                {NO_DRAWER.has(d.lapse_reason ?? "") ? (
                                  <div className={d.term === null ? "truncate font-mono text-xs" : "truncate"}>
                                    {d.term ?? d.memory_key}
                                  </div>
                                ) : (
                                  <Link
                                    component="button"
                                    type="button"
                                    data-row-open=""
                                    data-key={d.memory_key}
                                    size="sm"
                                    weight={d.term === null ? "mono" : undefined}
                                    className="min-w-0 max-w-full truncate text-left"
                                    aria-label={keyed ? nameOf(d.memory_key, d.term, keyed) : undefined}
                                    onClick={() => open(d.memory_key, d.memory_key)}
                                  >
                                    {d.term ?? d.memory_key}
                                  </Link>
                                )}
                                {keyed && (
                                  <div className="break-all font-mono text-xs text-text-muted">{d.memory_key}</div>
                                )}
                                {d.aliases.length > 0 && (
                                  <div className="line-clamp-2 break-words text-xs text-text-muted">
                                    {d.aliases.join(" · ")}
                                  </div>
                                )}
                              </div>
                            ),
                            overflowMode: "wrap",
                          },
                          {
                            label: <Status entry={d} ceiling={list?.ceiling ?? 0} then={at !== null} />,
                            overflowMode: "wrap",
                          },
                          {
                            label: <Served winners={winners} onOpen={(key) => open(d.memory_key, key)} />,
                            overflowMode: "wrap",
                          },
                          { label: <ListTime time={d.promoted_at} quiet className="text-text-muted" /> },
                          ...(menus
                            ? [
                                {
                                  label: winners.length > 1 && (
                                    <RowMenu
                                      name={nameOf(d.memory_key, d.term, keyed)}
                                      items={winners.map((w) => ({
                                        label: `Open ${nameOf(w.key, w.term, w.keyed)}`,
                                        onSelect: () => open(d.memory_key, w.key),
                                      }))}
                                    />
                                  ),
                                },
                              ]
                            : []),
                        ],
                      };
                    })}
                  />
                </div>
              </div>
              {moreLabel && (
                <Button type="secondary" htmlType="button" className="mt-3" onClick={showMore}>
                  {moreLabel}
                </Button>
              )}
              {list !== null && list.count > list.definitions.length && (
                <p className="mt-2 text-xs text-text-muted">
                  The {fmtInt(list.definitions.length)} most recently shared are listed.
                </p>
              )}
            </>
          )}
        </>
      )}
    </div>
  );
}
