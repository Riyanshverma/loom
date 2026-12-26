import {
  applyOntology,
  exportOntology,
  type OntologyApplied,
  type OntologyPlan,
  type PlanRequest,
  type PlanRow,
  planOntology,
  type TermRef,
} from "../api/structure";
import { docsText } from "./docsText";
import { ApiError } from "./errors";
import { fmtInt } from "./format";
import { wait } from "./wait";

/** A term of a loom-ontology/1 document, as `namespace.export_ontology` writes it: a field
 *  left out is at its default (`status` accepted, `parent_type` none). */
export type DocTerm = Record<string, unknown> & { kind: string; name: string };

/** The wait before a lease-busy apply goes once more. */
const LEASE_RETRY_MS = 1000;

/** A plan an in-memory apply would not send: its first refused or conflicting row. */
export class TermsRefused extends Error {
  readonly row: PlanRow;
  constructor(row: PlanRow) {
    super(row.refusal?.text ?? row.name);
    this.row = row;
  }
}

const blocking = (rows: readonly PlanRow[]) => rows.find((r) => r.action === "refused" || r.action === "conflict");

/** The rows a 422 `plan_refused` names, as the apply planned them; null for any other failure. */
export function refusedRows(err: unknown): PlanRow[] | null {
  return err instanceof ApiError && err.detail.reason === "plan_refused" && Array.isArray(err.detail.rows)
    ? (err.detail.rows as PlanRow[])
    : null;
}

/** A busy parse or an empty `ontology.file` bucket: the wait it names, in seconds; null for
 *  any other failure. */
export function fileBusySeconds(err: unknown): number | null {
  if (!(err instanceof ApiError)) return null;
  const busy = err.status === 429 || (err.status === 503 && err.detail.reason === "parse_busy");
  return busy ? Number(err.detail.retry_after_s) || err.retryAfter || 1 : null;
}

/** Another save of the namespace's vocabulary held its claim past the server's wait: a 503
 *  OVERLOADED with no reason, where a busy parse and an unfinished rollout name theirs. */
export const leaseBusy = (err: unknown) =>
  err instanceof ApiError && err.status === 503 && err.code === "OVERLOADED" && !err.detail.reason;

/** `applyOntology`, sent once more after 1 s when another save held the vocabulary's claim. */
export async function applyRetried(
  id: { org: string; namespace: string },
  request: PlanRequest,
  expect: OntologyPlan["expect"],
): Promise<OntologyApplied> {
  try {
    return await applyOntology(id, request, expect);
  } catch (err) {
    if (!leaseBusy(err)) throw err;
    await wait(LEASE_RETRY_MS);
    return await applyOntology(id, request, expect);
  }
}

/**
 * One apply of the listed terms, each edited from its exported fields (`edit`), with
 * `only` naming them, the plan's `expect`, and each term's recorded source kept
 * (`keep_source`): the Structure page's multi-term actions (Accept service too, a retire
 * with its subtypes). A plan holding a refused or conflicting row throws `TermsRefused`
 * and writes nothing; a lease-busy apply goes once more after 1 s.
 */
export async function applyTerms(
  id: { org: string; namespace: string },
  keys: readonly TermRef[],
  edit: (term: DocTerm) => DocTerm,
): Promise<OntologyApplied> {
  const exported = await exportOntology(id, { format: "json", withMeta: false });
  const doc = JSON.parse(exported.document) as { terms?: DocTerm[] };
  const listed = new Set(keys.map((k) => `${k.kind}/${k.name}`));
  const terms = (doc.terms ?? []).filter((t) => listed.has(`${t.kind}/${t.name}`)).map(edit);
  const request: PlanRequest = {
    document: JSON.stringify({ ...doc, terms }),
    format: "json",
    only: [...keys],
    keepSource: true,
  };
  const plan = await planOntology(id, request);
  const refused = blocking(plan.rows);
  if (refused) throw new TermsRefused(refused);
  return applyRetried(id, request, plan.expect);
}

/** A write refused past the namespace's live terms, in place of the server's words, which
 *  name the setting; null for any other failure, and for a file whose terms name too many
 *  new code refs (`field` code_refs), whose count is of those terms. */
export function entriesMax(err: unknown, namespace: string): string | null {
  if (!(err instanceof ApiError) || err.detail.reason !== "ontology_entries_max" || err.detail.field) return null;
  return docsText("ui.structure.review.entries_max", { namespace, n: fmtInt(Number(err.detail.count) || 0) });
}

/** The toast of an in-memory apply that failed, or null for a failure `toastError` words:
 *  a refused row's text, a term changed after the list was read, a busy bucket or parse,
 *  or another save that kept the vocabulary's claim. */
export function termsFailure(err: unknown, namespace: string): string | null {
  const row = err instanceof TermsRefused ? err.row : blocking(refusedRows(err) ?? []);
  if (row) {
    if (row.cause === "changed_since_preview") return docsText("ui.structure.review.changed_row", { name: row.name });
    return row.refusal?.text ?? docsText("ui.structure.review.changed_row", { name: row.name });
  }
  const s = fileBusySeconds(err);
  if (s !== null) return docsText("ui.structure.review.changes_busy", { namespace, s: fmtInt(s) });
  if (leaseBusy(err)) return docsText("ui.structure.review.lease_busy", { namespace });
  return entriesMax(err, namespace);
}
