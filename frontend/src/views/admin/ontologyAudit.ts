// A team vocabulary term's audit rows as sentences, and the term the Audit log's address
// names. Pure. `loom audit term` (sdk/python/loom/cli_audit_terms.py) words the same rows
// alike; tests/fixtures/ontology_audit_rows.json holds the cases for both.

import type { OntologyKind } from "../../api/structure";
import { docsText } from "../../lib/docsText";
import { isRecord } from "../../lib/guards";

const REGISTER = "namespace.register_ontology";
const CONFIRM = "namespace.confirm_ontology";
const SET_INHERITED = "namespace.set_inherited_ontology";
const APPLY = "namespace.apply_ontology";

/** What an apply did to one term, by its action; the others are worded as a register's. */
const APPLIED: Record<string, string> = {
  follow: "Followed the seed's {name} again",
  hide: "Hid {name}",
  show: "Showed {name} again",
  retire: "Retired {term}",
};

/** An apply's row: a written term's, as a set_inherited or register row words what it did,
 *  then its source; or the apply's summary, which names no term (kind "-"). */
function appliedSentence(text: (k: string) => string, subject: Record<string, unknown>, term: string): string {
  const sourceClass = text("source_class");
  const starter = text("starter");
  if (text("kind") === "-") {
    const n = typeof subject["written"] === "number" ? subject["written"] : 0;
    const terms = `${n} term${n === 1 ? "" : "s"}`;
    if (sourceClass === "file") return `Applied a file: ${terms} written`;
    if (sourceClass === "starter") return `Added starter ${starter}: ${terms} written`;
    if (n && subject["accepted"] === n) return starter ? `Accepted ${terms} from ${starter}` : `Accepted ${terms}`;
    return `Changed ${terms}`;
  }
  const moved = APPLIED[text("action")];
  // '' before: the apply created the term
  const before = text("status_before") ? { status: text("status_before") } : null;
  const said = moved
    ? moved.replace("{name}", text("name")).replace("{term}", term)
    : `${registerVerb(before, { status: subject["status_after"] })} ${term}`;
  if (sourceClass === "file") {
    const commit = text("commit");
    return `${said} from a file${commit ? ` at ${commit.slice(0, 12)}` : ""}`;
  }
  return sourceClass === "starter" ? `${said} from starter ${starter}` : said;
}

/** What a set_inherited_ontology row did to a seed relation, by action, and what its dry
 *  run previewed. */
const INHERITED: Record<string, [string, string]> = {
  hide: ["Hid {name} in {namespace}", "hiding {name} in {namespace}"],
  show: ["Showed {name} again in {namespace}", "showing {name} again in {namespace}"],
  follow: ["Followed the seed's {name} again", "following the seed's {name} again"],
  use_for_memory_facts: ["Started using {name} for memory facts", "using {name} for memory facts"],
  stop_using_for_memory_facts: ["Stopped using {name} for memory facts", "stopping {name}'s use for memory facts"],
  inherit_memory_facts: [
    "Inherited {name}'s memory-facts use from the seed again",
    "inheriting {name}'s memory-facts use from the seed again",
  ],
};

function inheritedSentence(text: (k: string) => string, subject: Record<string, unknown>): string {
  const fill = (s: string) => s.replace("{name}", text("name")).replace("{namespace}", text("namespace"));
  const [done, doing] = INHERITED[text("action")] ?? ["Changed {name}", "{name}"];
  if (subject["dry_run"] === true) return `Previewed ${fill(doing)}`;
  if (subject["written"] === false) return fill("{name} already had that state in {namespace}: nothing changed");
  return fill(done);
}

/** The kinds `audit.list` takes as `term_kind`. */
const KINDS: readonly string[] = ["entity_type", "relation_verb", "attribute"] satisfies OntologyKind[];
const isKind = (kind: string): kind is OntologyKind => KINDS.includes(kind);
/** `audit.list`'s `term_name` max_length, which counts code points, as Python's len does. */
const NAME_MAX = 200;

/** The term an address names as `<kind>/<name>`, split at the first `/`, since an entity
 *  type's name may hold one; null for no term, a kind the wire does not take, or a name
 *  `audit.list` refuses (empty or over 200 characters). */
export function parseTerm(raw: string | null): { kind: OntologyKind; name: string } | null {
  const at = raw?.indexOf("/") ?? -1;
  if (!raw || at <= 0) return null;
  const kind = raw.slice(0, at);
  const name = raw.slice(at + 1);
  return isKind(kind) && name && [...name].length <= NAME_MAX ? { kind, name } : null;
}

/** "customer (entity type)": the kind as Structure names it, lower-cased in a sentence, the
 *  words `loom audit term` prints (cli_ontology.py `KIND_WORD`). */
export function termWords(kind: string, name: string): string {
  return `${name} (${isKind(kind) ? docsText(`ui.structure.kind.${kind}`).toLowerCase() : kind})`;
}

/** What a register did, from the term's status before and after it; `before` is null for a
 *  name no entry held. */
function registerVerb(before: unknown, after: unknown): string {
  const entry: Record<string, unknown> = isRecord(after) ? after : {};
  const was = (isRecord(before) ? before["status"] : null) ?? null; // null: no entry before the write
  const now = entry["status"];
  // The server's verdict: a term never accepted is rejected, a draft rejected from Tune
  // among them, which is stored retired with no entry before it. A row an earlier build
  // wrote has none, and there a term retired from pending or from no entry reads as rejected.
  if (now === "tombstoned" && was !== now)
    return (entry["rejected"] ?? (was === null || was === "pending")) ? "Rejected" : "Retired";
  if (was === null) return "Added";
  if (was === now) return "Changed";
  if (was === "tombstoned") return "Restored";
  return was === "pending" && now === "accepted" ? "Accepted" : "Changed";
}

/** What an ontology audit row says happened to its term ("Added customer (entity type)");
 *  null for a row of another event. */
export function ontologySentence(eventType: string, subject: Record<string, unknown>): string | null {
  const text = (k: string) => (typeof subject[k] === "string" ? (subject[k] as string) : "");
  const term = termWords(text("kind"), text("name"));
  // Every successful call writes its row, one that found nothing stale and wrote nothing too.
  if (eventType === CONFIRM)
    return subject["cleared"] ? `Confirmed ${term} still holds` : `Checked ${term}: nothing was stale`;
  if (eventType === REGISTER) {
    // A save of the term as it stood writes nothing but its row; a row an earlier build wrote
    // has no `written`, and its save wrote.
    if (subject["written"] === false) return `Saved ${term}: nothing changed`;
    return `${registerVerb(subject["before"], subject["after"])} ${term}`;
  }
  if (eventType === SET_INHERITED) return inheritedSentence(text, subject);
  if (eventType === APPLY) return appliedSentence(text, subject, term);
  return null;
}
