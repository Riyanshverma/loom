// The tune card's rejects, held while their Undo toast is on screen. A toast with an action
// has no clock (components/Toast.tsx), so a reject is held for the toast's lifetime and never
// a timer's, and Undo is true for as long as it shows. A draft names no stored entry, so no
// later write could undo a sent reject: it is held instead. Each batch is settled once: by
// Undo, which sends nothing, or by the first of these: its toast leaving, a read of its card
// and the card going away, which send it one write at a time, and the page going away, which
// sends each namespace's held rejects as one write. A later decision of a name drops it from
// every batch, so no held reject is sent after it.
import { decideOntologyDraft, type TuneApply, type TuneProposal } from "../../../api";
import { applyOntology } from "../../../api/structure";
import { dismissToast } from "../../../components/Toast";

export interface HeldBatch {
  /** The card's turn: a read of the card sends its batches first. */
  turnId: string;
  /** Read again as the batch is sent: a decision made meanwhile takes its draft out. A draft
   *  leaves once its write landed, so a read of the card waits for it until then. */
  drafts: TuneProposal[];
  toastId: number;
  /** A write that failed: its draft gets its buttons back. */
  failed: (p: TuneProposal, e: unknown) => void;
  /** A write the server answered, with its answer. A reject sent as the page goes tells
   *  nobody: the page is gone. */
  landed?: (p: TuneProposal, answer: { ignored_args?: string[] }) => void;
  /** Its send, once started: a later send, and a read of its card, wait for it. */
  sending?: Promise<void>;
}

/** Every batch held or being sent; a batch leaves once settled. */
const batches = new Set<HeldBatch>();

/** The name a draft decides, in the namespace it was read in. */
export function draftKey(p: TuneProposal): string {
  const a = p.apply.args;
  return JSON.stringify([a.org, a.namespace, a.kind, a.name]);
}

export function hold(batch: HeldBatch): void {
  batches.add(batch);
}

/** The batches turn `turnId` holds or is sending. */
export const heldOf = (turnId: string) => [...batches].filter((b) => b.turnId === turnId);

/** The draft of `key` is decided again: no batch sends its reject any more. */
export function release(key: string): void {
  for (const b of batches) b.drafts = b.drafts.filter((p) => draftKey(p) !== key);
}

/** Undo: the batch is dropped unsent; its drafts, or null when it was settled already. */
export function undo(batch: HeldBatch): TuneProposal[] | null {
  if (batch.sending || !batches.delete(batch)) return null;
  return batch.drafts;
}

/** Send `batch`'s rejects, one at a time, and remove its toast. A batch already being sent
 *  answers that send, and one dropped by Undo or the page going sends nothing. */
export function send(batch: HeldBatch): Promise<void> {
  if (!batch.sending && batches.has(batch)) {
    batch.sending = sendEach(batch);
    // Set first: the toast's `onLeave` sends the batch again, which answers this send.
    dismissToast(batch.toastId);
  }
  return batch.sending ?? Promise.resolve();
}

async function sendEach(batch: HeldBatch): Promise<void> {
  try {
    while (batch.drafts.length > 0) {
      const p = batch.drafts[0];
      try {
        if (p.reject) batch.landed?.(p, await decideOntologyDraft(p.reject));
      } catch (e) {
        batch.failed(p, e);
      }
      batch.drafts = batch.drafts.filter((d) => d !== p);
    }
  } finally {
    batches.delete(batch);
  }
}

// A page's keepalive requests share 64 KiB of body.
const KEEPALIVE_BYTES = 64 * 1024;
// An apply's body besides its terms: the scope, the options and the dashboard's `consumer`.
const APPLY_BYTES = 512;

type DocTerm = Record<string, unknown>;

/** A draft's reject as a term of a loom-ontology/1 document: retired, with the drafted
 *  description and code refs, the row its register would store. */
function retiredTerm({ args }: TuneApply): DocTerm {
  return {
    kind: args.kind,
    name: args.name,
    status: "retired",
    description: args.description,
    code_refs: args.code_refs,
  };
}

/** The page is going: each namespace's held rejects are sent as one keepalive
 *  `namespace.apply_ontology`, in order until the keepalive budget is used, and their toasts
 *  are removed, so a page restored from the back-forward cache shows no Undo for writes
 *  already sent. A page that is gone runs no code to send a register per draft one after
 *  another, and registers started at once would queue for the namespace's vocabulary claim,
 *  each past 5 seconds refused: one apply takes the claim once. `create_only` keeps a name
 *  stored since the drafts were read, as a reject's `if_match_sha256: "absent"` refuses it,
 *  `on_refusal: skip` keeps a refused term from stopping the others, and `keep_source`
 *  leaves each row's source as a register does. A reject not sent or refused costs its
 *  draft coming back on the next read. */
function sendOnPageHide(): void {
  const byScope = new Map<string, { org: string; namespace: string; terms: DocTerm[] }>();
  for (const batch of batches) {
    // A batch being sent goes on as it is.
    if (batch.sending) continue;
    batches.delete(batch);
    dismissToast(batch.toastId);
    for (const p of batch.drafts) {
      if (!p.reject) continue;
      const { org, namespace } = p.reject.args as { org: string; namespace: string };
      const key = JSON.stringify([org, namespace]);
      const scope = byScope.get(key) ?? { org, namespace, terms: [] };
      byScope.set(key, scope);
      scope.terms.push(retiredTerm(p.reject));
    }
  }
  let room = KEEPALIVE_BYTES;
  for (const { org, namespace, terms } of byScope.values()) {
    room -= APPLY_BYTES;
    const sent: DocTerm[] = [];
    for (const term of terms) {
      // The term as the body carries it: JSON text inside the document's string.
      room -= new Blob([JSON.stringify(JSON.stringify(term))]).size;
      if (room < 0) break;
      sent.push(term);
    }
    if (sent.length > 0) {
      const document = JSON.stringify({ format: "loom-ontology/1", terms: sent });
      const request = { document, format: "json", mode: "create_only", onRefusal: "skip", keepSource: true } as const;
      applyOntology({ org, namespace }, request, undefined, { keepalive: true }).catch(() => {
        // The page is gone: a draft not rejected comes back on the next read.
      });
    }
    if (room < 0) return;
  }
}

window.addEventListener("pagehide", sendOnPageHide);
