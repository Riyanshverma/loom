import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Link } from "@clickhouse/click-ui/Link";
import {
  decideOntologyDraft,
  saveNamespaceGuide,
  type NamespaceTune,
  type TuneApplyResult,
  type TuneApplyStatus,
  type TuneCodeSkip,
  type TuneProposal,
} from "../../../api";
import { categoryKept, removeCategory, termMoved } from "../../../api/structure";
import { confirmAction } from "../../../components/ConfirmDialog";
import { CopyButton } from "../../../components/CopyButton";
import { toast, toastError, toastErrorLine, toastWithId } from "../../../components/Toast";
import { Unavailable } from "../../../components/ui";
import { GuideDialog } from "../../../flows/GuideDialog";
import { TuneApplyDialog, tuneApplies } from "../../../flows/TuneApplyDialog";
import { announceAssistant } from "../../../lib/assistantDockRuntime";
import { useNamespaceRoleRead } from "../../../lib/namespaceRole";
import { callReason } from "../../../lib/callReason";
import { canCall } from "../../../lib/canCall";
import { humanizeError, ROLLOUT_LINE } from "../../../lib/errorWords";
import { useStore } from "../../../lib/state";
import { movedWords } from "../../structure/MovedNotice";
import { draftName, ReviewChanges } from "../ReviewChanges";
import { holdSettler } from "./cardStore";
import * as held from "./heldRejects";

/** "Read again to apply": a card restored from History shows what was read then, so a draft
 *  is applied only from a read made now. */
export const staleReason = (readAt: number | undefined) =>
  `Read again to apply; this read is from ${readAt ? new Date(readAt).toLocaleString() : "an earlier visit"}.`;

/** What `namespace.tune_apply` answered for a draft, as the card says it. */
const STATUS_WORDS: Record<TuneApplyStatus, string> = {
  applied: "Applied",
  noop: "Already in place",
  refused: "Refused: it changed since the drafts were read",
  not_proposed: "No longer proposed",
  not_applicable: "Not applied from this card",
  failed: "Failed",
};

/** What the card says for each cause of drafting nothing, or less, from code. */
const CODE_SKIPPED: Record<TuneCodeSkip["reason"], (repo: string) => string> = {
  rollout_incomplete: () => ROLLOUT_LINE,
  no_repository: () =>
    "No repository is indexed for this namespace. Add one with Add repository on the Repositories page.",
  not_indexed: (repo) => `${repo} is not indexed yet; its drafts come after its first index.`,
  repository_unknown: (repo) => `${repo} is not a repository you can read.`,
  all_taken: () =>
    "Every name the code suggests is already registered (see Retired and rejected in Structure for rejected ones).",
  none_qualify: () =>
    "No domain type qualifies: tables, views, models, messages, or types used from 5 or more places outside tests.",
};

/** What the card says once a server a release behind stored an ontology draft's write
 *  without its precondition (`if_match_sha256` in `ignored_args`). */
const UNCHECKED = "Saved. The server that answered is older and did not check for a change since the drafts were read.";

const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/**
 * The tune card's body: the drafts namespace.tune returned, each with the person's own
 * control. A guide or category draft has a tick box; "Apply selected" opens the review of
 * the ticked drafts, and its confirm sends them, by id, in one namespace.tune_apply (a
 * writer's). Each draft then shows what the answer said in place of its tick box: an applied
 * guide draft is undone by saving the guide it replaced and an applied category draft by
 * removing the category, each the write the answer names, and one that changed since the
 * read offers to read the drafts again. A guide draft also opens in the guide editor on top
 * of the guide read now. An
 * ontology draft, from memories or from code, has a tick box too, and Accept and Reject,
 * each the draft's own namespace.register_ontology write (an admin's), one draft or the
 * ticked ones at a time. An accept is sent at once; a reject is held while its Undo toast
 * shows (`heldRejects`), and sent when the toast leaves, before the card is read again, or
 * when the card goes away. Either write is refused once the namespace stores an entry of the
 * drafted name: the draft then shows who changed it and when, and "Refresh drafts", in place
 * of its buttons. The rejects still held as the page goes are sent as one
 * namespace.apply_ontology per namespace (`heldRejects`): it keeps the entry of a name
 * stored since the drafts were read, where the reject's register is refused. Any other
 * draft is copied, and its "How to apply" says who applies it. The assistant applies
 * nothing. The controls write to the namespace the drafts were read in and follow the
 * person's role there, not in the header's. The outcomes are this card's state: a read
 * again starts without them, and they are not stored with the conversation.
 */
export function TuneBody({
  tune,
  turnId,
  fresh,
  readAt,
  onReadAgain,
}: {
  tune: NamespaceTune;
  /** The card's turn, whose reads send the rejects held here first. */
  turnId: string;
  fresh: boolean;
  readAt?: number;
  /** The card's own "Read again". */
  onReadAgain: () => void;
}) {
  const identity = useStore((s) => s.identity);
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(tune.namespace);
  const [guideDraft, setGuideDraft] = useState<TuneProposal | null>(null);
  const [ticked, setTicked] = useState<ReadonlySet<string>>(new Set());
  const [reviewing, setReviewing] = useState(false);
  const [outcomes, setOutcomes] = useState<Record<string, TuneApplyResult>>({});
  const [undone, setUndone] = useState<ReadonlySet<string>>(new Set());
  const [decided, setDecided] = useState<Record<string, "Accepted" | "Rejected">>({});
  // The drafts whose write was refused over an entry stored since the read, each with the
  // sentence that says who changed it and when.
  const [moved, setMoved] = useState<Record<string, string>>({});
  // The drafts whose Accept or Reject is in flight: each locks only its own buttons.
  const [deciding, setDeciding] = useState<ReadonlySet<string>>(new Set());
  // What a bulk accept says as it goes and when it ends.
  const [bulkSaid, setBulkSaid] = useState("");
  // The held rejects a read of the card is sending first.
  const [sending, setSending] = useState(0);
  const reasonId = useId();
  const ids = useId();
  // The draft whose outcome takes the focus its removed Accept or Reject button had.
  const focusOutcome = useRef<string | null>(null);
  // The control an Undo hands the focus to: a draft's Reject, or Reject selected.
  const focusAfterUndo = useRef<string | null>(null);
  // One settle at a time: a read that asks while one runs waits for it, then for any
  // reject held since.
  const settling = useRef<Promise<void>>(Promise.resolve());

  useEffect(() => {
    const settle = () => {
      settling.current = settling.current.then(async () => {
        const batches = held.heldOf(turnId);
        const k = batches.reduce((n, b) => n + b.drafts.length, 0);
        if (k === 0) return;
        setSending(k);
        for (const b of batches) await held.send(b);
        setSending(0);
      });
      return settling.current;
    };
    const unregister = holdSettler(turnId, settle);
    return () => {
      unregister();
      // The card goes away: its held rejects are sent and their toasts removed.
      for (const b of held.heldOf(turnId)) void held.send(b);
    };
  }, [turnId]);

  useLayoutEffect(() => {
    if (!focusAfterUndo.current) return;
    document.getElementById(focusAfterUndo.current)?.focus();
    focusAfterUndo.current = null;
  });
  if (!identity) return null;
  const scope = { org: identity.org, namespace: tune.namespace };
  const stale = fresh ? null : staleReason(readAt);
  const applyReason = stale ?? callReason("namespace.tune_apply", roleRead, whoami, tune.namespace);
  const guideReason = stale ?? callReason("namespace.guide_set", roleRead, whoami, tune.namespace);
  const removeReason = stale ?? callReason("namespace.remove_category", roleRead, whoami, tune.namespace);
  const ontologyReason = stale ?? callReason("namespace.register_ontology", roleRead, whoami, tune.namespace);

  const applicable = tune.proposals.filter(tuneApplies);
  // A draft has its tick box until it has an outcome; a failed one can be sent again.
  const tickable = (p: TuneProposal) => !outcomes[p.id] || outcomes[p.id].status === "failed";
  const selected = applyReason ? [] : applicable.filter((p) => ticked.has(p.id) && tickable(p));
  // The ontology drafts still to decide, and the ticked ones.
  const undecided = tune.proposals.filter((p) => p.reject && !decided[p.id] && !moved[p.id]);
  const chosen = ontologyReason ? [] : undecided.filter((p) => ticked.has(p.id) && !deciding.has(p.id));
  const codeSkipped = tune.code_skipped ?? [];
  // Each code_skipped entry has its own `code: ` line in skipped, worded for the CLI and agents,
  // which the card's words replace. A `code: ` line past those (a note on what was read, or the
  // code section's failed read) cannot be told apart from them, so then every line is listed.
  const codeLines = tune.skipped.filter((s) => s.startsWith("code: "));
  const listed =
    codeLines.length === codeSkipped.length ? tune.skipped.filter((s) => !s.startsWith("code: ")) : tune.skipped;
  const codeIgnored = (tune.ignored_args ?? []).includes("sources");

  const tick = (id: string, on: boolean) =>
    setTicked((was) => {
      const next = new Set(was);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });
  const untick = (drafts: TuneProposal[]) =>
    setTicked((was) => new Set([...was].filter((id) => !drafts.some((p) => p.id === id))));
  const undecide = (drafts: TuneProposal[]) =>
    setDecided((was) => Object.fromEntries(Object.entries(was).filter(([id]) => !drafts.some((p) => p.id === id))));

  const applied = (results: TuneApplyResult[]) => {
    setOutcomes((was) => ({ ...was, ...Object.fromEntries(results.map((r) => [r.id, r])) }));
    setTicked(new Set());
    setReviewing(false);
    // The outcomes land in the card while the focus goes back to "Apply selected".
    const title = (id: string) => applicable.find((p) => p.id === id)?.title ?? id;
    announceAssistant(results.map((r) => `${title(r.id)}: ${STATUS_WORDS[r.status]}`).join(". "));
  };

  const undo = async (p: TuneProposal, expectedRevision: number) => {
    const ok = await confirmAction({
      title: "Restore the guide as it was before this draft?",
      confirmLabel: "Restore",
    });
    if (!ok) return;
    try {
      // The summary is left out, so the guide keeps the one it has.
      const r = await saveNamespaceGuide(scope.org, scope.namespace, {
        content: p.current,
        expected_revision: expectedRevision,
        note: "Undo of an applied tune draft",
      });
      if (r.conflict) {
        toast("The guide changed since the draft was applied. Open the guide to merge.", "info");
        return;
      }
      setUndone((was) => new Set(was).add(p.id));
      toast("Guide restored", "ok");
    } catch (e) {
      toastError("Restoring the guide failed", e);
    }
  };

  /** The undo of an applied category draft: the removal its answer names, at the digest of
   *  the description the draft registered. A category that is already gone is undone too. */
  const undoCategory = async (p: TuneProposal, digest: string) => {
    const name = draftName(p);
    const ok = await confirmAction({
      title: `Remove the category ${name} this draft registered?`,
      confirmLabel: "Remove",
    });
    if (!ok) return;
    try {
      const r = await removeCategory(scope, name, digest);
      setUndone((was) => new Set(was).add(p.id));
      toast(r.removed ? "Category removed" : "The category was already removed", "ok");
    } catch (e) {
      const kept = categoryKept(e);
      if (kept === "moved") toast(`${name} changed since the draft was applied; it was not removed.`, "info");
      else if (kept) {
        const n = kept.in_use;
        toast(
          `${count(n, "memory", "memories")} ${n === 1 ? "is" : "are"} filed under ${name} now; it was not removed.`,
          "info",
        );
      } else toastError("Removing the category failed", e);
    }
  };

  /** The sentence for a write refused because the namespace stored the name after the drafts
   *  were read, which the draft then shows in place of its buttons; null for any other
   *  failure. */
  const refusedOverChange = (p: TuneProposal, e: unknown): string | null => {
    const change = termMoved(e);
    if (!change) return null;
    const words = movedWords("ui.tune.moved", change, draftName(p));
    setMoved((was) => ({ ...was, [p.id]: words }));
    untick([p]);
    return words;
  };

  /** A write a server a release behind stored without the precondition: the person is told,
   *  once for the writes of one run. */
  const sayUnchecked = (answer: { ignored_args?: string[] }) => {
    if (answer.ignored_args?.includes("if_match_sha256")) toast(UNCHECKED, "info", { key: "tune-unchecked" });
  };

  /** Accept one draft; with `bulk` its failure is the bulk status's to say. Null once
   *  accepted, else the failure's words. */
  const accept = async (p: TuneProposal, bulk = false): Promise<string | null> => {
    // No reject held for this name is sent after it.
    held.release(held.draftKey(p));
    setDeciding((was) => new Set(was).add(p.id));
    try {
      sayUnchecked(await decideOntologyDraft(p.apply));
      if (!bulk) focusOutcome.current = p.id;
      setDecided((was) => ({ ...was, [p.id]: "Accepted" }));
      untick([p]);
      announceAssistant(`${draftName(p)}: Accepted`);
      return null;
    } catch (e) {
      const changed = refusedOverChange(p, e);
      if (changed) {
        if (!bulk) focusOutcome.current = p.id;
        announceAssistant(changed);
        return changed;
      }
      if (!bulk) toastError("Accepting the draft failed", e);
      return humanizeError(e, { bare: true });
    } finally {
      setDeciding((was) => {
        const next = new Set(was);
        next.delete(p.id);
        return next;
      });
    }
  };

  /** Accept the ticked drafts one at a time; the focus stays on Accept selected. */
  const acceptChosen = async () => {
    const drafts = chosen;
    // Every draft of the run is in flight from the start, not only the one being sent: the
    // drafts still queued leave the selection and lock their buttons, so neither a second
    // Accept selected nor a Reject selected reaches a draft this run will register.
    setDeciding((was) => new Set([...was, ...drafts.map((p) => p.id)]));
    const failed: string[] = [];
    let done = 0;
    for (const p of drafts) {
      setBulkSaid(`Accepted ${done} of ${drafts.length}…`);
      const words = await accept(p, true);
      if (words === null) done++;
      else failed.push(`${draftName(p)}: ${words}`);
    }
    setBulkSaid(
      failed.length === 0
        ? `Accepted ${drafts.length}.`
        : `Accepted ${done} of ${drafts.length}; ${failed.length} failed: ${failed.join("; ")}`,
    );
  };

  /** Reject `drafts`: each shows Rejected at once, and the writes wait for the Undo toast
   *  to leave. `bulk`: the focus stays on Reject selected, and Undo ticks them again. */
  const reject = (drafts: TuneProposal[], bulk: boolean) => {
    for (const p of drafts) held.release(held.draftKey(p));
    if (!bulk) focusOutcome.current = drafts[0].id;
    setDecided((was) => ({ ...was, ...Object.fromEntries(drafts.map((p) => [p.id, "Rejected" as const])) }));
    untick(drafts);
    const batch: held.HeldBatch = {
      turnId,
      drafts: [...drafts],
      toastId: 0,
      failed: (p, e) => {
        undecide([p]);
        const changed = refusedOverChange(p, e);
        if (changed) toastWithId(changed, "info", e);
        else toastErrorLine(`Rejecting ${draftName(p)} failed: ${humanizeError(e, { bare: true })}`, e);
      },
      landed: (_p, answer) => sayUnchecked(answer),
    };
    held.hold(batch);
    const said = drafts.length === 1 ? `Rejected ${draftName(drafts[0])}.` : `Rejected ${drafts.length} drafts.`;
    batch.toastId = toast(said, "ok", {
      action: {
        label: "Undo",
        run: () => {
          const back = held.undo(batch);
          if (!back) return;
          undecide(back);
          if (bulk) setTicked((was) => new Set([...was, ...back.map((p) => p.id)]));
          focusAfterUndo.current = bulk ? `${ids}-reject-chosen` : `${ids}-reject-${back[0]?.id}`;
        },
      },
      onLeave: () => void held.send(batch),
    });
    announceAssistant(drafts.map((p) => `${draftName(p)}: Rejected`).join(". "));
  };

  const ontologyActions = (p: TuneProposal) =>
    decided[p.id] || moved[p.id] ? (
      <div className="space-y-1">
        <p
          className="text-sm font-medium text-text"
          data-testid="tune-outcome"
          tabIndex={-1}
          ref={(el) => {
            // Only when the focus was left nowhere: a person who moved on keeps their place.
            const lost = !document.activeElement || document.activeElement === document.body;
            if (el && focusOutcome.current === p.id && lost) el.focus();
            if (el && focusOutcome.current === p.id) focusOutcome.current = null;
          }}
        >
          {moved[p.id] ?? `${draftName(p)}: ${decided[p.id]}`}
        </p>
        {moved[p.id] && (
          <Button type="secondary" htmlType="button" onClick={onReadAgain}>
            Refresh drafts
          </Button>
        )}
      </div>
    ) : (
      <div className="flex flex-wrap items-start gap-3">
        <div className="min-w-0 max-w-full [overflow-wrap:anywhere]">
          <Checkbox
            label={`Select ${draftName(p)}`}
            checked={!ontologyReason && ticked.has(p.id)}
            disabled={!!ontologyReason || deciding.has(p.id)}
            aria-describedby={ontologyReason ? `${ids}-why` : undefined}
            onCheckedChange={(c) => tick(p.id, c === true)}
          />
        </div>
        <Unavailable reason={ontologyReason}>
          <Button
            type="secondary"
            htmlType="button"
            disabled={deciding.has(p.id)}
            aria-label={`Accept ${draftName(p)}`}
            onClick={() => void accept(p)}
          >
            Accept
          </Button>
        </Unavailable>
        <Unavailable reason={ontologyReason}>
          <Button
            type="secondary"
            htmlType="button"
            id={`${ids}-reject-${p.id}`}
            disabled={deciding.has(p.id)}
            aria-label={`Reject ${draftName(p)}`}
            onClick={() => reject([p], false)}
          >
            Reject
          </Button>
        </Unavailable>
      </div>
    );

  const outcome = (p: TuneProposal) => {
    const r = outcomes[p.id];
    if (!r) return null;
    const changed = r.status === "refused" || r.status === "not_proposed";
    // An applied draft answers one undo: the guide's write, or a category's removal.
    const undoable = r.status === "applied" && !undone.has(p.id);
    const undoOf = undoable ? r.undo : null;
    const removalOf = undoable ? r.undo_category : null;
    const undoIt = undoOf
      ? () => undo(p, undoOf.expected_revision)
      : removalOf
        ? () => undoCategory(p, removalOf.if_match_sha256)
        : null;
    return (
      <div className="space-y-1" data-testid="tune-outcome" data-status={r.status}>
        <p className="text-sm font-medium text-text">{undone.has(p.id) ? "Undone" : STATUS_WORDS[r.status]}</p>
        {r.detail && <p className="text-xs text-text-muted break-words">{r.detail}</p>}
        {undoIt && (
          <Unavailable reason={undoOf ? guideReason : removeReason}>
            <Button type="secondary" htmlType="button" onClick={() => void undoIt()} aria-label={`Undo ${p.title}`}>
              Undo
            </Button>
          </Unavailable>
        )}
        {changed && (
          <Button type="secondary" htmlType="button" onClick={onReadAgain}>
            Refresh drafts
          </Button>
        )}
      </div>
    );
  };

  const actions = (p: TuneProposal) => {
    const a = p.apply;
    if (p.reject) return ontologyActions(p);
    if (!tuneApplies(p) && !((a.via ?? "op") === "op" && a.op === "namespace.guide_set"))
      return <CopyButton text={JSON.stringify(a.args, null, 2)} label="Copy the change" className="self-start" />;
    return (
      <div className="flex flex-wrap items-start gap-3">
        {tuneApplies(p) && outcome(p)}
        {tuneApplies(p) && tickable(p) && (
          // A title carries a tag or prefix of any length: its label wraps inside a word
          // where the docked panel is at its narrowest.
          <div className="min-w-0 max-w-full [overflow-wrap:anywhere]">
            <Checkbox
              label={p.title}
              checked={!applyReason && ticked.has(p.id)}
              disabled={!!applyReason}
              aria-describedby={applyReason ? reasonId : undefined}
              onCheckedChange={(c) => tick(p.id, c === true)}
            />
          </div>
        )}
        {a.op === "namespace.guide_set" && (
          <Unavailable reason={guideReason}>
            <Button type="secondary" htmlType="button" onClick={() => setGuideDraft(p)}>
              Review in the guide editor
            </Button>
          </Unavailable>
        )}
      </div>
    );
  };

  const nobody = (k: number) => ontologyReason ?? (k === 0 ? "No draft is ticked." : null);
  return (
    <>
      {(codeIgnored || codeSkipped.length > 0) && (
        <div className="space-y-1 text-sm text-text-muted" data-testid="tune-code-skipped">
          {codeIgnored && <p>This server does not draft from code yet.</p>}
          {codeSkipped.map((s) => (
            <p key={`${s.reason}:${s.repo}`}>
              {CODE_SKIPPED[s.reason]?.(s.repo) ?? s.reason}
              {s.reason === "no_repository" && (
                <>
                  {" "}
                  <Link component="button" type="button" size="sm" onClick={() => useStore.getState().navigate("code")}>
                    Open Repositories
                  </Link>
                </>
              )}
            </p>
          ))}
        </div>
      )}
      {/* Kept once every draft is decided: Reject selected keeps the focus a bulk reject left on it. */}
      {tune.proposals.some((p) => p.reject) && (
        <div className="flex flex-wrap items-center gap-3" data-testid="tune-ontology-bulk">
          <Unavailable reason={ontologyReason ?? (undecided.length === 0 ? "Every draft is decided." : null)}>
            <Button
              type="secondary"
              htmlType="button"
              onClick={() => setTicked((was) => new Set([...was, ...undecided.map((p) => p.id)]))}
            >
              {`Select all (${undecided.length})`}
            </Button>
          </Unavailable>
          <Unavailable reason={nobody(chosen.length)}>
            <Button type="secondary" htmlType="button" onClick={() => void acceptChosen()}>
              {`Accept selected (${chosen.length})`}
            </Button>
          </Unavailable>
          <Unavailable reason={nobody(chosen.length)}>
            <Button type="secondary" htmlType="button" id={`${ids}-reject-chosen`} onClick={() => reject(chosen, true)}>
              {`Reject selected (${chosen.length})`}
            </Button>
          </Unavailable>
          <p className="text-xs text-text-muted" role="status">
            {sending > 0 ? `Sending ${count(sending, "reject")}…` : bulkSaid}
          </p>
        </div>
      )}
      <ReviewChanges tune={tune} actions={actions} skipped={listed} />
      {/* The disabled tick boxes are described by the same reason their buttons show. */}
      {ontologyReason && undecided.length > 0 && (
        <span id={`${ids}-why`} className="sr-only">
          {ontologyReason}
        </span>
      )}
      {applicable.length > 0 && (
        <div>
          {applyReason && (
            <span id={reasonId} className="sr-only">
              {applyReason}
            </span>
          )}
          {/* Never disabled: with nothing ticked it keeps the focus the dialog hands back
              after an apply. Secondary: the panel's one primary is the composer's Ask. */}
          <Unavailable reason={applyReason ?? (selected.length === 0 ? "No draft is ticked." : null)}>
            <Button type="secondary" htmlType="button" onClick={() => setReviewing(true)}>
              {`Apply selected (${selected.length})`}
            </Button>
          </Unavailable>
        </div>
      )}
      {reviewing && selected.length > 0 && (
        <TuneApplyDialog
          org={scope.org}
          namespace={scope.namespace}
          drafts={selected}
          onApplied={applied}
          onClose={() => setReviewing(false)}
        />
      )}
      {guideDraft && (
        <GuideDialog
          open
          onOpenChange={(v) => {
            if (!v) setGuideDraft(null);
          }}
          org={scope.org}
          namespace={scope.namespace}
          canEdit={canCall("namespace.guide_set", roleRead.role, whoami)}
          editReason={callReason("namespace.guide_set", roleRead, whoami, tune.namespace)}
          initialContent={String(guideDraft.apply.args.content ?? guideDraft.proposed)}
          baseRevision={
            typeof guideDraft.apply.args.expected_revision === "number"
              ? guideDraft.apply.args.expected_revision
              : undefined
          }
          initialNote={String(guideDraft.apply.args.note ?? "")}
          onSaved={() => setGuideDraft(null)}
        />
      )}
    </>
  );
}
