import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Select } from "@clickhouse/click-ui/Select";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  RELATION_DEFAULTS,
  listOntologyNames,
  ontologyVerbs,
  registerOntologyTerm,
  setInherited,
  termMoved,
  type OntologyEntry,
  type OntologyKind,
  type OntologyRef,
  type OntologyStatus,
  type RelationAttribute,
  type RelationAttributeType,
  type RelationAuthority,
  type RelationFields,
  type TermChanges,
  type TermMoved,
  type TryTerm,
  type VocabularyDelivery,
} from "../api/structure";
import { docsText, type DocsTextKey } from "../lib/docsText";
import { firstFieldError, humanizeError, refusalLine } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { fmtInt } from "../lib/format";
import { isRecord } from "../lib/guards";
import { useMounted } from "../lib/hooks";
import { NotAppliedError } from "../lib/notApplied";
import { entriesMax } from "../lib/ontologyRefusals";
import { isOpAbsent } from "../lib/opAbsent";
import { sharedCodeRepos } from "../lib/sharedReads";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { Alert, SectionHeading, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { described, fieldError } from "../components/ui/fieldError";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { refParts, refStateLine } from "../views/structure/CodeRefChip";
import { CodeRefField, type RefRepo, refRepos } from "../views/structure/CodeRefField";
import { LinePreview, type PreviewAsk, useLinePreview, whyWords } from "../views/structure/LinePreview";
import { MovedNotice } from "../views/structure/MovedNotice";
import { NOTE_MAX, NoteCount } from "../views/structure/NoteCount";
import { liveChildren } from "../views/structure/SubtypesDialog";
import { subtreeOf, treeOrder } from "../views/structure/treeOrder";

const t = docsText;

/** A kind as a label ("Entity type") and as a word in a sentence ("entity type"). */
export const kindLabel = (kind: OntologyKind) => t(`ui.structure.kind.${kind}`);
const kindWord = (kind: OntologyKind) => kindLabel(kind).toLowerCase();

/** The status a term's badge and messages name: a hidden seed term reads Hidden, a
 *  tombstoned term never accepted Rejected, any other Retired. */
export function statusWord(e: Pick<OntologyEntry, "status" | "rejected" | "hidden">): string {
  if (e.hidden) return t("ui.structure.status.hidden");
  if (e.status !== "tombstoned") return t(`ui.structure.status.${e.status}`);
  return t(e.rejected ? "ui.structure.status.rejected" : "ui.structure.status.retired");
}

/** A term's key in the page: `<kind>/<name>`. */
export const termKey = (e: Pick<OntologyEntry, "kind" | "name">) => `${e.kind}/${e.name}`;

/** The live subtypes a `type_has_children` refusal names; none for any other failure. */
const refusedChildren = (e: unknown): string[] =>
  e instanceof ApiError && e.detail.reason === "type_has_children" && Array.isArray(e.detail.children)
    ? (e.detail.children as string[])
    : [];

/** The register's limits (server/identity/domain/vocabulary.py, models_namespace_catalog.py). */
const DESCRIPTION_MAX = 4000;
const DESCRIPTION_READ = 160;
const ALIASES_MAX = 16;
const CODE_REFS_MAX = 8;
/** How long typing pauses before the name is checked against the folded names. */
const NAME_WAIT_MS = 300;

const KINDS: OntologyKind[] = ["entity_type", "relation_verb", "attribute"];
const AUTHORITY: [RelationAuthority, DocsTextKey][] = [
  ["", "ui.structure.relation_authority_policy"],
  ["lead", "ui.structure.relation_authority_lead"],
  ["strong", "ui.structure.relation_authority_strong"],
];
const CARDINALITY: [string, DocsTextKey][] = [
  ["", "ui.structure.relation_cardinality_seed"],
  ["one", "ui.structure.relation_cardinality_one"],
  ["many", "ui.structure.relation_cardinality_many"],
];
const ATTRIBUTE_TYPES: RelationAttributeType[] = ["keyword", "enum", "number", "datetime", "boolean", "address"];
// A Select item's value cannot be empty: the form's "" travels as this.
const NONE = "-";
// An entity type name may be any text, NONE included: a parent type's item value carries this
// prefix, which NONE does not, so a type named "-" stays a choice.
const PARENT = "type:";
// The endpoint types a direction offers when its end allows any.
const ANY_END = ["item", "entity"];
// The shortest endpoint type the wire takes (`item`).
const ENDPOINT_MIN = 4;
const RELATION_FIELDS = Object.keys(RELATION_DEFAULTS) as (keyof RelationFields)[];
// The order a name check names the terms it found in: the ones a register would refuse first.
const STATUS_ORDER: Record<OntologyStatus, number> = { accepted: 0, pending: 1, tombstoned: 2 };

const list = (text: string) =>
  text
    .split(",")
    .map((v) => v.trim())
    .filter(Boolean);
const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);
const lower = (s: string) => s.toLowerCase();

/** The editable fields of a term: the stored ones, or a new term's defaults. */
interface TermForm extends RelationFields {
  kind: OntologyKind;
  name: string;
  description: string;
  cardinality: string;
  status: OntologyStatus;
  usage_notes: string;
  transitive: boolean;
  /** An entity type's parent type, "" for a top-level type. */
  parent_type: string;
}

function formOf(entry: OntologyEntry | null, verb: string | null): TermForm {
  return {
    ...RELATION_DEFAULTS,
    kind: entry?.kind ?? (verb ? "relation_verb" : "entity_type"),
    name: entry?.name ?? "",
    description: entry?.description ?? "",
    cardinality: entry?.cardinality ?? "",
    status: entry?.status ?? "accepted",
    usage_notes: entry?.usage_notes ?? "",
    transitive: entry?.transitive ?? false,
    parent_type: entry?.parent_type ?? "",
    inverse: entry?.inverse ?? "",
    direction: entry?.direction ?? "",
    authority_class: entry?.authority_class ?? "",
    from_types: entry?.from_types ?? [],
    to_types: entry?.to_types ?? [],
    attributes: (entry?.attributes ?? []).map((a) => ({ ...a, enum: [...a.enum] })),
    aliases: entry?.aliases ?? [],
  };
}

/** One code ref of the form: the text its field shows and, while that text is still the
 *  stored ref's display form, the id form a save sends it back in (D1: two repositories can
 *  share an owner/name). */
interface FormRef {
  key: number;
  text: string;
  stored: { shown: string; declared: string } | null;
}

const sentRef = (r: FormRef) => (r.stored && r.text === r.stored.shown ? r.stored.declared : r.text.trim());

/** A moved ref's new place in id form: its repository's id, and the path and symbol of `now`. */
function idFormOf(declared: string, now: string): string {
  const { path, symbol } = refParts(now);
  return `${refParts(declared).repo}:${path}${symbol ? `#${symbol}` : ""}`;
}

/** The choices of a direction's end: the types its end allows, else any item or entity, and
 *  the value stored when it is none of those. */
function endChoices(types: string[], current: string): string[] {
  const choices = types.length ? types : ANY_END;
  return current && !choices.includes(current) ? [...choices, current] : choices;
}

/** Where a refused save shows its words: a field, a code ref (by its form key), the list of
 *  refs, or the dialog's error line. */
interface Refused {
  name?: string;
  status?: string;
  description?: string;
  aliases?: string;
  parent?: string;
  refs?: string;
  ref?: Record<number, string>;
  line?: string;
}

const str = (v: unknown) => (typeof v === "string" || typeof v === "number" ? String(v) : "");
const names = (v: unknown) => (Array.isArray(v) ? v.map(str).join(", ") : "");

/** The field words of each `ref_syntax` sub-reason (`detail.detail`). */
const REF_SYNTAX: Record<string, DocsTextKey> = {
  empty: "ui.structure.ref.empty",
  no_path: "ui.structure.ref.no_path",
  colon_in_path: "ui.structure.ref.colon_in_path",
  hash_in_symbol: "ui.structure.ref.hash_in_symbol",
  path_escape: "ui.structure.ref.path_escape",
};

/** The field words of the other ref refusals that fill their parts in one template. */
const REF_REASONS: Record<string, DocsTextKey> = {
  ref_repository_unknown: "ui.structure.ref.repository_unknown",
  ref_not_indexed: "ui.structure.ref.not_indexed",
  ref_path_missing: "ui.structure.ref.path_missing",
  ref_symbol_ambiguous: "ui.structure.ref.symbol_ambiguous",
};

/** A code ref refusal's field words, built from the detail's parts (never the message), or
 *  null for a reason this dialog does not word. */
function refWords(d: Record<string, unknown>): string | null {
  const parts = {
    path: str(d.path),
    repo: str(d.repo),
    head: str(d.head),
    symbol: str(d.symbol),
    n: str(d.n),
    names: names(d.names),
    readable: names(d.readable),
  };
  const reason = str(d.reason);
  if (reason === "ref_syntax") {
    const key = REF_SYNTAX[str(d.detail)];
    return key ? t(key) : null;
  }
  if (reason === "ref_repository_required")
    return t(
      parts.readable ? "ui.structure.ref.repository_required_readable" : "ui.structure.ref.repository_required",
      parts,
    );
  if (reason === "ref_repository_ambiguous") {
    const candidates = (Array.isArray(d.candidates) ? d.candidates : []).filter(isRecord);
    const ids = candidates.map((c) => `${str(c.id)} (${str(c.remote)})`).join(", ");
    return t("ui.structure.ref.repository_ambiguous", { ...parts, candidates: ids });
  }
  if (reason === "ref_symbol_missing")
    return t(parts.names ? "ui.structure.ref.symbol_missing" : "ui.structure.ref.symbol_missing_none", parts);
  const key = REF_REASONS[reason];
  return key ? t(key, parts) : null;
}

/** What a stored ref's field says of its state; nothing while it is current, and a missing
 *  ref's words are its field's error. */
function refNote(r: OntologyRef): string | undefined {
  if (r.state === "current" || r.state === "missing") return undefined;
  if (r.state === "renamed" && r.now) return t("ui.structure.ref_renamed", { now: r.now });
  // Editing other fields leaves a kept ref's row as it is: the dialog says so before a save.
  if (r.state === "changed") return t("ui.structure.ref_changed", { state: refStateLine(r) });
  return refStateLine(r);
}

/** "At most 8 code refs.", with the refs the caller cannot read when there are some. */
const refsMax = (hidden: number) =>
  hidden > 0 ? t("ui.structure.refs_max_hidden", { h: fmtInt(hidden) }) : t("ui.structure.refs_max");

/** How a name or alias that folds as `other`'s is said. With no fold here, the name or an
 *  alias of `other` is named only when it is the text as written, in any case; otherwise the
 *  words say what holds either way: the two match the same words. */
function heldBy(text: string, other: Pick<OntologyEntry, "name" | "aliases">): "name" | "alias" | "fold" {
  if (lower(other.name) === lower(text)) return "name";
  return (other.aliases ?? []).some((a) => lower(a) === lower(text)) ? "alias" : "fold";
}

/** The words of a name already used by `other`, with its status. */
function takenWords(name: string, other: OntologyEntry): string {
  const words = { name, kind: kindWord(other.kind), other: other.name, status: statusWord(other) };
  return heldBy(name, other) === "alias" ? t("ui.structure.taken_alias", words) : t("ui.structure.taken_fold", words);
}

/** Any of the seven relation fields away from its default: the register reads a relation
 *  verb with none as a memory verb (`RelationDef.has_relation_fields`). */
const hasRelationFields = (f: Partial<RelationFields>) =>
  RELATION_FIELDS.some((k) => !same(f[k] ?? RELATION_DEFAULTS[k], RELATION_DEFAULTS[k]));

/** Whether a relation's fields hold a value still being typed that the wire refuses with no
 *  reason, an endpoint type shorter than any or an attribute with no name yet: a save of the
 *  form is refused for it, so no line is asked until it is written out. */
const beingTyped = (f: RelationFields) =>
  [...f.from_types, ...f.to_types].some((v) => v.length < ENDPOINT_MIN) || f.attributes.some((a) => !a.name);

/** The form relation spellings are compared in (server/identity/domain/relations.py::fold). */
const foldSpelling = (s: string) =>
  s
    .trim()
    .toLowerCase()
    .replace(/[\s-]+/g, "_");

/** Whether `relation` spells `name` as its name, its inverse or one of its aliases. */
function spells(relation: OntologyEntry, name: string): boolean {
  const key = foldSpelling(name);
  return [relation.name, relation.inverse ?? "", ...(relation.aliases ?? [])].some(
    (s) => s !== "" && foldSpelling(s) === key,
  );
}

/** The words of a new relation name that `relation` already spells, with its status. */
function spelledWords(name: string, relation: OntologyEntry): string {
  if (!relation.inverse || foldSpelling(relation.inverse) !== foldSpelling(name)) return takenWords(name, relation);
  const words = { name, kind: kindWord(relation.kind), other: relation.name, status: statusWord(relation) };
  return t("ui.structure.taken_inverse", words);
}

/** Whether `a` sorts after `b` in the order the server delivers terms in: kind, then name. */
const after = (a: Pick<OntologyEntry, "kind" | "name">, b: Pick<OntologyEntry, "kind" | "name">) =>
  a.kind === b.kind ? a.name > b.name : a.kind > b.kind;

/** Whether `term` is past the delivery limit, which a register's answer does not check (it
 *  needs every term of the namespace). The server delivers the first terms in kind and name
 *  order, so while some are past the limit (`delivery.capped`), a term that sorts after the
 *  last one the list marks delivered is past it too. */
export function pastCap(
  term: Pick<OntologyEntry, "kind" | "name">,
  entries: readonly OntologyEntry[],
  delivery: VocabularyDelivery | null,
): boolean {
  if (!delivery?.capped) return false;
  let last: OntologyEntry | undefined;
  for (const e of entries) if (e.delivered && (!last || after(e, last))) last = e;
  return last !== undefined && after(term, last);
}

/** Why a saved term the save's answer says agents are not told is not, by the rule the server
 *  applies: its status, then its notes and refs, else delivery is off. */
function notDeliveredWhy(e: OntologyEntry): string {
  if (e.status !== "accepted") return e.status === "pending" ? "pending" : "retired";
  if (!e.usage_notes && !e.code_refs.length && !e.code_refs_hidden) return "no_notes_or_refs";
  return "delivery_off";
}

/** A save's toast: a term left possibly stale says how to clear the flag; else whether agents
 *  are told it, and why not, a term the answer says is delivered but that is past the limit
 *  (`capped`) included. A server that does not deliver terms says neither. */
function savedWords(name: string, saved: OntologyEntry | null | undefined, capped: boolean): string {
  if (saved?.possibly_stale) return t("ui.structure.saved_stale", { name });
  if (saved?.delivered === undefined) return t("ui.structure.saved", { name });
  const why = saved.delivered ? (capped ? "over_cap" : "") : notDeliveredWhy(saved);
  if (!why) return t("ui.structure.saved_delivered", { name });
  return t("ui.structure.saved_not_delivered", { name, why: whyWords(why) });
}

/**
 * Settings → Structure: one term's dialog, for every kind. In create mode (`entry` null, from
 * Add term) a Kind select and the name come first, and a name already used is refused
 * before the save; in edit mode the name is fixed. "What agents see" (description, usage
 * notes, aliases, code refs) comes before "Graph rules", a relation's fields.
 *
 * A save sends the description, cardinality and status, the stored ones unless changed (the
 * register stores an omitted status as accepted, so an edit of a pending term's notes keeps
 * it pending only because its status is sent), and only the other fields the person
 * changed: a kept code ref in its id form, a new one as typed. A refusal shows on its field,
 * built from the refusal's parts, and the focus moves there so the words are read; a server
 * that ignored a field keeps the dialog open and the list is read again, as the rest was
 * stored. In edit mode the name is fixed, and the server checks it only when a save accepts
 * a term never accepted, so its refusal shows on Status. Under the fields, the line an agent
 * reads is rendered by the server from the fields of a save that make it, which the server
 * checks as a save's: a refusal shows on its field as a save's does, without moving the
 * focus, and is said once. A save lands only over the term as the dialog opened it: one
 * someone changed since is refused, and the form stays under a notice of who changed it,
 * what changed, and the choice to save over it or reload it (`MovedNotice`).
 */
export function TermDialog({
  scope,
  entry,
  entries,
  delivery = null,
  verb = null,
  onClose,
  onSaved,
  onOpenOther,
  onSubtypes,
  onCloseAutoFocus,
}: {
  scope: { org: string; namespace: string };
  /** The term edited; null to add one. */
  entry: OntologyEntry | null;
  /** The page's list, every status: a new name is checked against it. */
  entries: readonly OntologyEntry[];
  /** The list's delivery, null from a server that does not deliver terms: a save's toast
   *  tells from it whether the term is past the delivery limit (`pastCap`). */
  delivery?: VocabularyDelivery | null;
  /** Adding a relation for a verb facts store outside the vocabulary, as they store it. */
  verb?: string | null;
  onClose: () => void;
  /** The list is read again; `saved` is the term as a save stored it, when it answered one. */
  onSaved: (saved?: OntologyEntry | null) => void;
  /** Opens the term a new name already belongs to, or this term as read again after a
   *  change, in place of this dialog. */
  onOpenOther: (other: OntologyEntry) => void;
  /** Retired on an entity type with live subtypes, by the list or by the server's refusal:
   *  the page asks what becomes of them (`SubtypesDialog`) in place of this dialog, which
   *  saves nothing. */
  onSubtypes: (entry: OntologyEntry, children: string[]) => void;
  onCloseAutoFocus?: (e: Event) => void;
}) {
  const id = useId();
  const mounted = useMounted();
  const creating = entry === null;
  // The term as loaded, which a save compares the form against.
  const [loaded] = useState<TermForm>(() => formOf(entry, verb));
  const [form, setForm] = useState(loaded);
  // The comma-separated fields as typed, parsed on save.
  const [fromTypes, setFromTypes] = useState(loaded.from_types.join(", "));
  const [toTypes, setToTypes] = useState(loaded.to_types.join(", "));
  const [aliases, setAliases] = useState(loaded.aliases.join(", "));
  const [values, setValues] = useState(loaded.attributes.map((a) => a.enum.join(", ")));
  const nextRef = useRef(0);
  const [refs, setRefs] = useState<FormRef[]>(() =>
    (entry?.code_refs ?? []).map((shown, i) => ({
      key: nextRef.current++,
      text: shown,
      stored: { shown, declared: entry?.code_refs_declared[i] ?? shown },
    })),
  );
  const [repos, setRepos] = useState<RefRepo[]>([]);
  const [refused, setRefused] = useState<Refused>({});
  // The line preview's server refused `cardinality` or `parent_type` (a release behind): later
  // asks leave both out.
  const [tryOld, setTryOld] = useState(false);
  const [busy, setBusy] = useState(false);
  // The digest a save sends: the term's as listed, `absent` for a new term; Save mine over
  // it takes the one the term holds now.
  const sha = useRef(entry ? entry.sha256 : "absent");
  // A save refused because the term changed after the dialog opened, and the term as read
  // again: undefined while that read runs, null when it failed.
  const [moved, setMoved] = useState<{ by: TermMoved; now: OntologyEntry | null | undefined } | null>(null);
  const hidden = entry?.code_refs_hidden ?? 0;
  // The stored refs as the last check followed them, by id form: a ref left as stored shows its own.
  const [followedRefs] = useState(() => new Map((entry?.refs ?? []).map((r) => [r.declared, r])));
  const followedOf = (r: FormRef) =>
    r.stored && r.text === r.stored.shown ? followedRefs.get(r.stored.declared) : undefined;
  // A ref whose code was removed is removed or replaced before a save, where the refs show.
  const missing = entry?.code_refs_unread ? -1 : refs.findIndex((r) => followedOf(r)?.state === "missing");
  const missingWords = (i: number) => t("ui.structure.ref_missing", { n: String(i + 1) });
  const kind = form.kind;
  const parentChanged = kind === "entity_type" && form.parent_type !== loaded.parent_type;
  // A seed term: register keeps its status (it is hidden or shown from its row), except a
  // pending copy's, which it accepts; a copy follows the seed again through its own action.
  const seed = entry?.origin === "seed";
  const statusShown = !seed || entry.status === "pending";
  const followsSeed = seed && entry.copy_of === "seed" && entry.status === "accepted";
  const edit = (patch: Partial<TermForm>) => setForm((f) => ({ ...f, ...patch }));
  const editAttribute = (i: number, patch: Partial<RelationAttribute>) =>
    edit({ attributes: form.attributes.map((a, j) => (j === i ? { ...a, ...patch } : a)) });
  /** A relation's seven fields as the form holds them, the comma-separated ones parsed. */
  const relationFields = (): RelationFields => ({
    inverse: form.inverse.trim(),
    direction: form.direction,
    authority_class: form.authority_class,
    from_types: list(fromTypes),
    to_types: list(toTypes),
    attributes: form.attributes.map((a, i) => ({ ...a, enum: a.type === "enum" ? list(values[i] ?? "") : [] })),
    aliases: list(aliases),
  });

  useEffect(() => {
    let live = true;
    sharedCodeRepos(scope.org)
      .then((rows) => live && setRepos(refRepos(rows)))
      // No repository list: the ref fields suggest nothing, and the save still checks.
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, [scope.org]);

  // Create mode: the exact name within the kind from the page's list, at once, and the
  // folded name or alias of any stored term, from the server after a pause. A failed or
  // not-applied answer adds no message: the exact check still holds, and the register
  // refuses a folded collision with an accepted term (a server a release behind does not).
  const name = form.name.trim();
  // The term a save stored while the server ignored some of its fields: a retry saves that
  // term again, so the name check skips it.
  const [ownKey, setOwnKey] = useState<string | null>(null);
  const [folded, setFolded] = useState<{ name: string; found: OntologyEntry[] } | null>(null);
  useEffect(() => {
    if (!creating || !name) return;
    const ctl = new AbortController();
    const wait = window.setTimeout(() => {
      listOntologyNames(scope, [name], { signal: ctl.signal })
        .then((found) =>
          setFolded({ name, found: [...found].sort((a, b) => STATUS_ORDER[a.status] - STATUS_ORDER[b.status]) }),
        )
        .catch(() => undefined);
    }, NAME_WAIT_MS);
    return () => {
      window.clearTimeout(wait);
      ctl.abort();
    };
  }, [creating, name, scope]);
  // Adding a relation for a stored verb: the form the typed name is stored as, after a pause.
  const [storedAs, setStoredAs] = useState<{ name: string; form: string } | null>(null);
  useEffect(() => {
    if (!verb || !creating || !name) return;
    const ctl = new AbortController();
    const wait = window.setTimeout(() => {
      ontologyVerbs(scope, { storedFormOf: [name] }, { signal: ctl.signal })
        .then((r) => setStoredAs({ name, form: r.stored_forms[name] ?? "" }))
        // No answer: the note on the verb still holds, and nothing is refused.
        .catch(() => undefined);
    }, NAME_WAIT_MS);
    return () => {
      window.clearTimeout(wait);
      ctl.abort();
    };
  }, [verb, creating, name, scope]);
  const notOwn = (e: OntologyEntry) => termKey(e) !== ownKey;
  const exact = creating ? entries.find((e) => e.kind === kind && e.name === name && notOwn(e)) : undefined;
  // A register refuses a new relation with a relation field set when another relation with
  // fields, a seed relation the namespace never stored included, has its name as a name, an
  // inverse or an alias (`relations._alias_conflict`); the page's list holds every relation,
  // the seed ones too. Without a relation field it is a memory verb, which that check skips.
  const spelledBy =
    creating && kind === "relation_verb" && hasRelationFields(relationFields())
      ? entries.find(
          (e) => e.kind === "relation_verb" && e.name !== name && !e.hidden && hasRelationFields(e) && spells(e, name),
        )
      : undefined;
  // A seed term hidden here applies nowhere here, so it holds no name.
  const foldedOther = folded?.name === name ? (folded.found.find((e) => notOwn(e) && !e.hidden) ?? null) : null;
  const taken = !creating
    ? null
    : exact
      ? {
          other: exact,
          words: t("ui.structure.taken", {
            name,
            kind: t(`ui.structure.kind_article.${kind}`),
            status: statusWord(exact),
          }),
        }
      : spelledBy
        ? { other: spelledBy, words: spelledWords(name, spelledBy) }
        : foldedOther && { other: foldedOther, words: takenWords(name, foldedOther) };

  // A stored description longer than the bound (written before it) is sent back unchanged.
  const descriptionLong = form.description.length > DESCRIPTION_MAX && form.description !== loaded.description;
  const longWords = t("ui.structure.description_long", { n: String(form.description.length) });
  const blocked = !creating
    ? null
    : !name
      ? t("ui.structure.name_needed")
      : taken
        ? t(
            // A decision relation is never hidden, so only another name frees it.
            taken.other.origin === "seed" && taken.other !== exact
              ? taken.other.reserved
                ? "ui.structure.taken_reason_reserved"
                : "ui.structure.taken_reason_inherited"
              : "ui.structure.taken_reason",
            {
              other: taken.other.name,
              namespace: scope.namespace,
            },
          )
        : null;

  // The refs written so far, in order: a save refuses a blank one on its field first, and the
  // line an agent reads leaves it out.
  const written = refs.filter((r) => r.text.trim());
  const refKeys = written.map((r) => r.key);

  /** The fields of a save that the line is asked of: the description always; the status
   *  where the Status select shows (left out, a seed relation keeps its stored one, so a
   *  save over a hide made since the dialog opened is refused as changed, not as a show);
   *  the usage notes, code refs, aliases and transitive, which make the line an agent reads,
   *  only when the person changed them; and a relation's other fields the person changed,
   *  which decide the aliases it serves (with every one at its default, a seed relation's).
   *  So the line shows what a save stores, and refuses what a save would. */
  const checkedChanges = (): Omit<TryTerm, "kind" | "name"> => {
    const out: Omit<TryTerm, "kind" | "name"> = { description: form.description };
    if (statusShown) out.status = form.status;
    if (form.usage_notes !== loaded.usage_notes) out.usage_notes = form.usage_notes;
    const sentRefs = written.map(sentRef);
    if (!same(sentRefs, entry?.code_refs_declared ?? [])) out.code_refs = sentRefs;
    // A relation's aliases are one of its relation fields, sent with the others below.
    if (kind === "entity_type" && !same(list(aliases), loaded.aliases)) out.aliases = list(aliases);
    // A server a release behind refuses the keys: once it did, the line is asked without them.
    if (form.cardinality !== loaded.cardinality && !tryOld) out.cardinality = form.cardinality;
    if (parentChanged && !tryOld) out.parent_type = form.parent_type;
    if (kind !== "relation_verb") return out;
    if (form.transitive !== loaded.transitive) out.transitive = form.transitive;
    const fields = relationFields();
    for (const k of RELATION_FIELDS) if (!same(fields[k], loaded[k])) Object.assign(out, { [k]: fields[k] });
    return out;
  };

  /** Every field a save sends: the checked ones, the cardinality and a changed parent type. */
  const changes = (): TermChanges => ({
    ...checkedChanges(),
    cardinality: form.cardinality,
    ...(parentChanged ? { parent_type: form.parent_type } : {}),
  });

  /** Where a refusal of `sent` shows: its field, else the dialog's line. `sentKeys` are the
   *  form keys of the refs `sent` holds, in order. */
  const refusalOf = (e: unknown, sent: TermChanges, sentKeys: readonly number[]): Refused => {
    if (!(e instanceof ApiError) || e.status !== 422) return { line: humanizeError(e) };
    // The wire bounds the aliases, with no reason: a save counts them before it sends, the
    // line asks of them as typed.
    if ((sent.aliases?.length ?? 0) > ALIASES_MAX) return { aliases: t("ui.structure.aliases_max") };
    const d = e.detail;
    const index = typeof d.index === "number" ? d.index : 0;
    const at = sentKeys[index - 1];
    const words = at === undefined ? null : refWords(d);
    if (at !== undefined && words) return { ref: { [at]: words } };
    const other = str(d.other);
    const otherKind = KINDS.find((k) => k === d.other_kind);
    if (d.reason === "description_too_long")
      return { description: t("ui.structure.description_long", { n: str(d.count) }) };
    // The server's words name the chain, or the subtypes a move to pending leaves above
    // accepted ones (a retire asks what becomes of them instead).
    if (d.field === "parent_type") return { parent: refusalLine(e) };
    if (d.reason === "type_has_children") return { status: refusalLine(e) };
    if (d.reason === "code_refs_max") return { refs: refsMax(Number(d.hidden) || 0) };
    const full = entriesMax(e, scope.namespace);
    if (full) return { line: full };
    if (d.reason === "relation_fields_on_kind" && kind === "entity_type" && sent.aliases)
      return { aliases: t("ui.structure.aliases_older_server") };
    if ((d.reason === "alias_taken" || d.reason === "name_taken") && other && otherKind) {
      const listed = entries.find((x) => x.kind === otherKind && x.name === other);
      const holder = { name: other, aliases: listed?.aliases ?? [] };
      // The server names the alias: one the term serves after the save, which the save need
      // not have sent (a relation that follows the seed serves the seed's). An older server
      // names none and refuses only a sent alias, at its index.
      const alias = /^aliases\[(\d+)\]$/.exec(str(d.field));
      const written = alias ? str(d.alias) || (sent.aliases?.[Number(alias[1])] ?? "") : "";
      if (alias && written) {
        const held = heldBy(written, holder);
        const key =
          held === "name"
            ? "ui.structure.alias_name"
            : held === "alias"
              ? "ui.structure.alias_alias"
              : "ui.structure.alias_fold";
        return { aliases: t(key, { alias: written, kind: kindWord(otherKind), other }) };
      }
      // A name the server refused: the register compares it with accepted terms only.
      const words = { name: form.name, kind: kindWord(otherKind), other, status: t("ui.structure.status.accepted") };
      const text = t(d.reason === "alias_taken" ? "ui.structure.taken_alias" : "ui.structure.taken_fold", words);
      // In edit mode the name is fixed: the register checks it as the save accepts the term.
      return creating ? { name: text } : { status: text };
    }
    return { line: humanizeError(e) };
  };

  /** The field a refusal shows on: its control's id (after the dialog's), its label and its
   *  words; null for the dialog's line. */
  const fieldOf = (r: Refused): { control: string; label: string; words: string } | null => {
    if (r.name) return { control: "name", label: t("ui.structure.name"), words: r.name };
    if (r.status) return { control: "status", label: t("ui.structure.status"), words: r.status };
    if (r.description) return { control: "description", label: t("ui.structure.description"), words: r.description };
    if (r.aliases) return { control: "aliases", label: t("ui.structure.aliases"), words: r.aliases };
    if (r.parent) return { control: "parent", label: t("ui.structure.parent_type"), words: r.parent };
    if (r.refs) return { control: "ref-add", label: t("ui.structure.refs"), words: r.refs };
    for (const [i, x] of refs.entries()) {
      const words = r.ref?.[x.key];
      if (words) return { control: `ref-${x.key}`, label: t("ui.structure.ref", { n: String(i + 1) }), words };
    }
    return null;
  };

  // The line an agent reads, asked of the fields of a save its checks read. Its refusal of a
  // field is placed as a save's would be; one that names no field is the line's own failure.
  // A taken name is not asked of: the server would render the term that holds it.
  const ask: PreviewAsk | null = name && !taken ? { entry: { kind, name, ...checkedChanges() }, refKeys } : null;
  const typing = kind === "relation_verb" && beingTyped(relationFields());
  const preview = useLinePreview(
    scope,
    ask,
    (e, a) => {
      const at = firstFieldError(e)
        ?.loc.filter((part) => part !== "body")
        .join(".");
      if (at === "entry.cardinality" || at === "entry.parent_type") {
        setTryOld(true);
        return {};
      }
      const r = refusalOf(e, a.entry, a.refKeys);
      return r.line === undefined ? r : null;
    },
    typing,
  );
  // What a save does to a seed relation, while the line answers the form as it stands and
  // counts every changed field.
  const layerWords =
    seed && preview.layerEffect && !(tryOld && form.cardinality !== loaded.cardinality)
      ? t(preview.layerEffect === "follows" ? "ui.structure.layer_follows" : "ui.structure.layer_copies", {
          namespace: scope.namespace,
        })
      : null;
  const checked: Refused = preview.refused ?? {};
  const checkedField = preview.refused && fieldOf(preview.refused);
  const fixField = taken ? t("ui.structure.name") : checkedField?.label;
  const refsError = refused.refs ?? checked.refs;
  const statusError = refused.status ?? checked.status;

  // Focus after Add code ref goes to the new field; after Remove code ref N, to the field
  // that takes its place, else the one before, else Add code ref; after a refusal on a
  // field, to that field, so its words are read with it (the dialog's line is an alert).
  const focusNext = useRef<string | null>(null);
  useEffect(() => {
    if (focusNext.current) document.getElementById(focusNext.current)?.focus();
    focusNext.current = null;
  }, [refs, refused]);
  const refId = (r: FormRef) => `${id}ref-${r.key}`;
  /** Shows a refusal, and moves the focus to the control it names. */
  const refuse = (r: Refused) => {
    const field = fieldOf(r);
    focusNext.current = field && `${id}${field.control}`;
    setRefused(r);
  };

  /** Shows who changed the term, and reads it as it is now for Before / Now. */
  const readMoved = (by: TermMoved) => {
    const termName = creating ? name : loaded.name;
    setMoved({ by, now: undefined });
    listOntologyNames(scope, [termName])
      .then((found) => found.find((x) => x.kind === kind && x.name === termName) ?? null)
      .catch(() => null)
      .then((now) => {
        if (mounted.current) setMoved((m) => m && { ...m, now });
      });
  };
  // A retire of a type, which the page asks about when live types name it as their parent.
  const retiring =
    !creating && kind === "entity_type" && form.status === "tombstoned" && loaded.status !== "tombstoned";
  const askSubtypes = (children: string[]) => {
    if (!entry) return;
    onSubtypes(entry, children);
    onClose();
  };
  const save = async (sent: TermChanges) => {
    setBusy(true);
    setRefused({});
    setMoved(null);
    const term = { ...loaded, kind, name: creating ? name : loaded.name, sha256: sha.current, origin: entry?.origin };
    try {
      const answer = await registerOntologyTerm(scope, term, sent);
      if (!mounted.current) return;
      // A server a release behind saves without comparing the digest, so the save may have
      // landed over a change made after the dialog opened: the person is told.
      if (answer.ignored_args?.includes("if_match_sha256")) toast(t("ui.structure.saved_unchecked"), "info");
      // The term already stood so, as after the retry of a save that landed.
      else if (answer.written === false) toast(t("ui.structure.unchanged", { name: term.name }), "info");
      else toast(savedWords(term.name, answer.entry, pastCap(term, entries, delivery)), "ok");
      onSaved(answer.entry);
      onClose();
    } catch (e) {
      if (!mounted.current) return;
      const by = termMoved(e);
      if (by) readMoved(by);
      else if (e instanceof NotAppliedError && e.fields.every((f) => f === "parent_type")) {
        // The rest was stored, and no retry can store the parent type before the upgrade.
        toast(t("ui.structure.parent_not_saved"), "info");
        onSaved();
        onClose();
      } else if (e instanceof NotAppliedError) {
        // The rest was stored: the list shows it, and the dialog stays for another try.
        if (creating) setOwnKey(termKey(term));
        onSaved();
        setRefused({ line: e.message });
      } else if (retiring && refusedChildren(e).length > 0) {
        // a list read before a subtype was added
        askSubtypes(refusedChildren(e));
      } else refuse(refusalOf(e, sent, refKeys));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  const submit = () => {
    if (busy || blocked || descriptionLong || missing >= 0) return;
    const children = retiring ? liveChildren(entries, loaded.name) : [];
    if (children.length > 0) return askSubtypes(children);
    const sent = changes();
    const blank = refs.find((r) => !r.text.trim());
    if (blank) return refuse({ ref: { [blank.key]: t("ui.structure.ref.empty") } });
    if ((sent.aliases?.length ?? 0) > ALIASES_MAX) return refuse({ aliases: t("ui.structure.aliases_max") });
    void save(sent);
  };
  const followSeed = async () => {
    const confirmed = await confirmAction({
      title: `${t("ui.structure.relation_follow_seed")}?`,
      message: t("ui.structure.relation_follow_seed_confirm", { name: loaded.name }),
      confirmLabel: t("ui.structure.relation_follow_seed"),
    });
    if (!confirmed || !entry) return;
    setBusy(true);
    setRefused({});
    setMoved(null);
    try {
      const answer = await setInherited(scope, { ...entry, sha256: sha.current }, "follow");
      if (!mounted.current) return;
      toast(
        answer.written
          ? t("ui.structure.inherited_done.follow", { name: entry.name, namespace: scope.namespace })
          : t("ui.structure.unchanged", { name: entry.name }),
        answer.written ? "ok" : "info",
      );
      onSaved(answer.entry);
      onClose();
    } catch (e) {
      if (!mounted.current) return;
      const by = termMoved(e);
      if (by) readMoved(by);
      else setRefused({ line: isOpAbsent(e) ? t("ui.structure.inherited_unsupported") : humanizeError(e) });
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  const addRef = () => {
    const added = { key: nextRef.current++, text: "", stored: null };
    focusNext.current = refId(added);
    setRefs((all) => [...all, added]);
  };
  const removeRef = (i: number) => {
    const next = refs[i + 1] ?? refs[i - 1];
    focusNext.current = next ? refId(next) : `${id}ref-add`;
    setRefs((all) => all.filter((_, j) => j !== i));
  };
  // A renamed ref takes the place its code is now, sent in id form as a kept ref is.
  const moveRef = (r: FormRef, now: string) => {
    focusNext.current = refId(r);
    setRefs((all) =>
      all.map((x) =>
        x.key === r.key && x.stored
          ? { ...x, text: now, stored: { shown: now, declared: idFormOf(x.stored.declared, now) } }
          : x,
      ),
    );
  };
  const editRef = (key: number, text: string) => {
    setRefs((all) => all.map((r) => (r.key === key ? { ...r, text } : r)));
    if (refused.ref?.[key]) setRefused(({ ref: _, ...rest }) => rest);
  };
  const refsFull = refs.length + hidden >= CODE_REFS_MAX;

  const [start, end] = form.direction ? form.direction.split("->") : ["", ""];
  const fromChoices = endChoices(list(fromTypes), start);
  const toChoices = endChoices(list(toTypes), end);
  const descriptionCount = t(
    form.description.length > DESCRIPTION_READ
      ? "ui.structure.description_count_cut"
      : "ui.structure.description_count",
    { n: String(form.description.length) },
  );
  // The accepted entity types the parent type can be, in tree order: never the type itself or
  // one below it. A stored parent type not among them (a pending one) stays a choice.
  const below = subtreeOf(entries, creating ? name : loaded.name);
  const parents = treeOrder(entries.filter((x) => x.kind === "entity_type" && x.status === "accepted"))
    .map((p) => p.entry)
    .filter((x) => !below.has(x.name));
  const parentChoices: [string, string][] = parents.map((x) => [
    x.name,
    x.parent_type ? t("ui.structure.parent_option", { name: x.name, parent: x.parent_type }) : x.name,
  ]);
  if (form.parent_type && !parents.some((x) => x.name === form.parent_type))
    parentChoices.push([form.parent_type, form.parent_type]);
  const parentError = refused.parent ?? checked.parent;
  // A seed term is hidden from its row, never retired.
  const statusChoices: [OntologyStatus, string][] = [
    ["accepted", t("ui.structure.status.accepted")],
    ["pending", t("ui.structure.status.pending")],
    ...(seed
      ? []
      : ([["tombstoned", t(entry?.rejected ? "ui.structure.status.rejected" : "ui.structure.status.retired")]] as [
          OntologyStatus,
          string,
        ][])),
  ];
  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={
        creating
          ? t("ui.structure.title_add")
          : t("ui.structure.title_edit", { kind: kindLabel(kind), name: loaded.name })
      }
      className="w-full max-w-[640px]"
      onOpenAutoFocus={(e) => {
        e.preventDefault();
        document.getElementById(`${id}${creating ? "name" : "description"}`)?.focus();
      }}
      // An open suggestion list takes Escape for itself (CodeRefField), so the dialog stays.
      onEscapeKeyDown={(e) => {
        const at = document.activeElement;
        if (at?.getAttribute("role") === "combobox" && at.getAttribute("aria-expanded") === "true") e.preventDefault();
      }}
      onCloseAutoFocus={onCloseAutoFocus}
    >
      <form
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <div className="space-y-4">
          {creating && (
            <>
              <div className="w-56">
                <Select
                  value={kind}
                  onSelect={(v) => edit({ kind: v as OntologyKind })}
                  triggerProps={{ "aria-label": t("ui.structure.kind") }}
                >
                  {KINDS.map((k) => (
                    <Select.Item key={k} value={k}>
                      {kindLabel(k)}
                    </Select.Item>
                  ))}
                </Select>
              </div>
              <div className="flex flex-wrap items-end gap-2">
                <div className="min-w-0 flex-1">
                  <TextField
                    id={`${id}name`}
                    label={t("ui.structure.name")}
                    value={form.name}
                    onChange={(value) => {
                      edit({ name: value });
                      if (refused.name) setRefused(({ name: _, ...rest }) => rest);
                    }}
                    maxLength={200}
                    {...fieldError(`${id}name-error`, taken?.words ?? refused.name ?? checked.name)}
                  />
                </div>
                {taken && (
                  <Button type="secondary" htmlType="button" onClick={() => onOpenOther(taken.other)}>
                    {t("ui.structure.taken_open", { other: taken.other.name })}
                  </Button>
                )}
              </div>
              {verb && (
                <p className="m-0 text-xs text-text-muted">{t("ui.structure.verbs.stored_as", { stored: verb })}</p>
              )}
              {verb && storedAs?.name === name && storedAs.form && storedAs.form !== verb && (
                <p className="m-0 text-xs text-warning">
                  {t("ui.structure.verbs.stored_other", { form: storedAs.form, stored: verb })}
                </p>
              )}
            </>
          )}
          <section className="space-y-4">
            <SectionHeading label={t("ui.structure.agents_see")} level={3} />
            <div>
              <TextAreaField
                id={`${id}description`}
                label={t("ui.structure.description")}
                value={form.description}
                onChange={(description) => {
                  edit({ description });
                  if (refused.description) setRefused(({ description: _, ...rest }) => rest);
                }}
                rows={3}
                {...described(
                  `${id}description-hint ${id}description-count`,
                  fieldError(
                    `${id}description-error`,
                    descriptionLong ? longWords : (refused.description ?? checked.description),
                  ),
                )}
              />
              <p id={`${id}description-hint`} className="mt-1.5 text-xs text-text-muted">
                {t("ui.structure.description_hint")}
              </p>
              <p id={`${id}description-count`} className="m-0 text-xs text-text-muted tabular-nums">
                {descriptionCount}
              </p>
            </div>
            <div>
              <TextAreaField
                id={`${id}notes`}
                label={t("ui.structure.notes")}
                value={form.usage_notes}
                onChange={(usage_notes) => edit({ usage_notes })}
                rows={3}
                maxLength={NOTE_MAX}
                aria-describedby={`${id}notes-hint ${id}notes-count`}
              />
              <p id={`${id}notes-hint`} className="mt-1.5 text-xs text-text-muted">
                {t("ui.structure.notes_hint")}
              </p>
              <NoteCount id={`${id}notes-count`} length={form.usage_notes.length} />
            </div>
            {kind !== "attribute" && (
              <div>
                <TextField
                  id={`${id}aliases`}
                  label={t("ui.structure.aliases")}
                  value={aliases}
                  onChange={(text) => {
                    setAliases(text);
                    if (refused.aliases) setRefused(({ aliases: _, ...rest }) => rest);
                  }}
                  {...described(
                    `${id}aliases-help`,
                    fieldError(`${id}aliases-error`, refused.aliases ?? checked.aliases),
                  )}
                />
                <p id={`${id}aliases-help`} className="mt-1.5 text-xs text-text-muted">
                  {t(
                    kind === "entity_type" ? "ui.structure.aliases_help_entity" : "ui.structure.aliases_help_relation",
                  )}
                </p>
              </div>
            )}
            {kind === "entity_type" && (
              <div>
                <Select
                  id={`${id}parent`}
                  label={t("ui.structure.parent_type")}
                  value={form.parent_type ? PARENT + form.parent_type : NONE}
                  onSelect={(v) => {
                    edit({ parent_type: v === NONE ? "" : v.slice(PARENT.length) });
                    if (refused.parent) setRefused(({ parent: _, ...rest }) => rest);
                  }}
                  showSearch
                  error={parentError ? <span id={`${id}parent-error`}>{parentError}</span> : undefined}
                  triggerProps={{
                    "aria-invalid": parentError ? true : undefined,
                    "aria-describedby": `${id}parent-help${parentError ? ` ${id}parent-error` : ""}`,
                  }}
                >
                  <Select.Item value={NONE}>{t("ui.structure.parent_none")}</Select.Item>
                  {parentChoices.map(([name, label]) => (
                    <Select.Item key={name} value={PARENT + name}>
                      {label}
                    </Select.Item>
                  ))}
                </Select>
                <p id={`${id}parent-help`} className="mt-1.5 text-xs text-text-muted">
                  {t(parents.length ? "ui.structure.parent_help" : "ui.structure.parent_empty")}
                </p>
              </div>
            )}
            <fieldset className="space-y-2">
              <legend className="mb-1 text-sm text-text">{t("ui.structure.refs")}</legend>
              {/* No ref fields: a save would send only the refs shown, and drop the rest. */}
              {entry?.code_refs_unread ? (
                <p className="m-0 text-xs text-text-muted">{t("ui.structure.refs_unread")}</p>
              ) : (
                <>
                  {refs.map((r, i) => {
                    const followed = followedOf(r);
                    return (
                      <CodeRefField
                        key={r.key}
                        id={refId(r)}
                        n={i + 1}
                        value={r.text}
                        error={
                          refused.ref?.[r.key] ??
                          (followed?.state === "missing" ? missingWords(i) : undefined) ??
                          checked.ref?.[r.key]
                        }
                        note={followed && refNote(followed)}
                        action={
                          followed?.state === "renamed" &&
                          followed.now && (
                            <Button
                              type="secondary"
                              htmlType="button"
                              aria-label={t("ui.structure.ref_use_now_named", { n: String(i + 1) })}
                              onClick={() => moveRef(r, followed.now)}
                            >
                              {t("ui.structure.ref_use_now")}
                            </Button>
                          )
                        }
                        org={scope.org}
                        repos={repos}
                        onChange={(text) => editRef(r.key, text)}
                        onRemove={() => removeRef(i)}
                      />
                    );
                  })}
                  {refsError && (
                    <p id={`${id}refs-error`} className="m-0 text-xs text-danger">
                      {refsError}
                    </p>
                  )}
                  {/* A refusal of the list takes the focus here, and its words are read with it. */}
                  <Unavailable reason={refsFull ? refsMax(hidden) : null}>
                    <Button
                      type="secondary"
                      htmlType="button"
                      id={`${id}ref-add`}
                      iconLeft="plus"
                      aria-describedby={refsError ? `${id}refs-error` : undefined}
                      onClick={addRef}
                    >
                      {t("ui.structure.ref_add")}
                    </Button>
                  </Unavailable>
                </>
              )}
            </fieldset>
          </section>
          {statusShown ? (
            <div className="w-56">
              <Select
                id={`${id}status`}
                value={form.status}
                onSelect={(v) => {
                  edit({ status: v as OntologyStatus });
                  if (refused.status) setRefused(({ status: _, ...rest }) => rest);
                }}
                error={statusError ? <span id={`${id}status-error`}>{statusError}</span> : undefined}
                triggerProps={{
                  "aria-label": t("ui.structure.status"),
                  "aria-invalid": statusError ? true : undefined,
                  "aria-describedby": statusError ? `${id}status-error` : undefined,
                }}
              >
                {statusChoices.map(([value, label]) => (
                  <Select.Item key={value} value={value}>
                    {label}
                  </Select.Item>
                ))}
              </Select>
            </div>
          ) : (
            <p className="m-0 text-sm text-text-muted">{t("ui.structure.seed_line", { namespace: scope.namespace })}</p>
          )}
          {kind === "relation_verb" && (
            <section className="space-y-4">
              <SectionHeading label={t("ui.structure.graph_rules")} level={3} />
              <div className="flex flex-wrap gap-2">
                <div className="w-44">
                  <Select
                    value={form.cardinality || NONE}
                    onSelect={(v) => edit({ cardinality: v === NONE ? "" : v })}
                    triggerProps={{ "aria-label": t("ui.structure.relation_cardinality") }}
                  >
                    {CARDINALITY.map(([value, label]) => (
                      <Select.Item key={label} value={value || NONE}>
                        {t(label)}
                      </Select.Item>
                    ))}
                  </Select>
                </div>
                <div className="w-56">
                  <Select
                    value={form.authority_class || NONE}
                    onSelect={(v) => edit({ authority_class: (v === NONE ? "" : v) as RelationAuthority })}
                    triggerProps={{ "aria-label": t("ui.structure.relation_authority") }}
                  >
                    {AUTHORITY.map(([value, label]) => (
                      <Select.Item key={label} value={value || NONE}>
                        {t(label)}
                      </Select.Item>
                    ))}
                  </Select>
                </div>
              </div>
              <div>
                <Checkbox
                  label={t("ui.structure.transitive")}
                  checked={form.transitive}
                  onCheckedChange={(c) => edit({ transitive: c === true })}
                  aria-describedby={`${id}transitive-help`}
                />
                <p id={`${id}transitive-help`} className="mt-1.5 text-xs text-text-muted">
                  {t("ui.structure.transitive_help")}
                </p>
              </div>
              <div>
                <TextField
                  id={`${id}inverse`}
                  label={t("ui.structure.relation_inverse")}
                  value={form.inverse}
                  onChange={(inverse) => edit({ inverse })}
                  aria-describedby={`${id}inverse-help`}
                  maxLength={64}
                />
                <p id={`${id}inverse-help`} className="mt-1.5 text-xs text-text-muted">
                  {t("ui.structure.relation_inverse_help")}
                </p>
              </div>
              {(["from", "to"] as const).map((side) => (
                <TextField
                  key={side}
                  id={`${id}${side}-types`}
                  label={t(side === "from" ? "ui.structure.relation_from_types" : "ui.structure.relation_to_types")}
                  value={side === "from" ? fromTypes : toTypes}
                  onChange={side === "from" ? setFromTypes : setToTypes}
                  aria-describedby={`${id}types-help`}
                />
              ))}
              <p id={`${id}types-help`} className="-mt-2 text-xs text-text-muted">
                {t("ui.structure.relation_types_help")}
              </p>
              <div>
                <div className="flex flex-wrap gap-2">
                  <div className="w-56">
                    <Select
                      value={start || NONE}
                      onSelect={(v) => edit({ direction: v === NONE ? "" : `${v}->${end || toChoices[0]}` })}
                      triggerProps={{
                        "aria-label": t("ui.structure.relation_direction_from"),
                        "aria-describedby": `${id}direction-help`,
                      }}
                    >
                      <Select.Item value={NONE}>{t("ui.structure.relation_as_stated")}</Select.Item>
                      {fromChoices.map((c) => (
                        <Select.Item key={c} value={c}>
                          {c}
                        </Select.Item>
                      ))}
                    </Select>
                  </div>
                  <div className="w-56">
                    <Select
                      value={end || NONE}
                      disabled={!start}
                      onSelect={(v) => edit({ direction: `${start}->${v}` })}
                      triggerProps={{ "aria-label": t("ui.structure.relation_direction_to") }}
                    >
                      {!start && <Select.Item value={NONE}>{t("ui.structure.relation_as_stated")}</Select.Item>}
                      {toChoices.map((c) => (
                        <Select.Item key={c} value={c}>
                          {c}
                        </Select.Item>
                      ))}
                    </Select>
                  </div>
                </div>
                <p id={`${id}direction-help`} className="mt-1.5 text-xs text-text-muted">
                  {t("ui.structure.relation_direction_help")}
                </p>
              </div>
              <fieldset className="space-y-2">
                <legend className="text-sm">{t("ui.structure.relation_attributes")}</legend>
                {form.attributes.map((a, i) => {
                  const n = String(i + 1);
                  return (
                    <div key={i} className="flex flex-wrap items-end gap-2">
                      <TextField
                        id={`${id}attribute-${i}`}
                        label={t("ui.structure.relation_attribute_name", { n })}
                        value={a.name}
                        onChange={(value) => editAttribute(i, { name: value })}
                        maxLength={64}
                      />
                      <div className="w-36">
                        <Select
                          value={a.type}
                          onSelect={(v) => editAttribute(i, { type: v as RelationAttributeType })}
                          triggerProps={{ "aria-label": t("ui.structure.relation_attribute_type", { n }) }}
                        >
                          {ATTRIBUTE_TYPES.map((type) => (
                            <Select.Item key={type} value={type}>
                              {type}
                            </Select.Item>
                          ))}
                        </Select>
                      </div>
                      {a.type === "enum" && (
                        <TextField
                          id={`${id}attribute-${i}-values`}
                          label={t("ui.structure.relation_attribute_values", { n })}
                          value={values[i] ?? ""}
                          onChange={(v) => setValues((all) => all.map((old, j) => (j === i ? v : old)))}
                        />
                      )}
                      <Checkbox
                        label={t("ui.structure.relation_attribute_required")}
                        checked={a.required}
                        onCheckedChange={(c) => editAttribute(i, { required: c === true })}
                      />
                      <Button
                        type="empty"
                        htmlType="button"
                        aria-label={t("ui.structure.relation_attribute_remove", { n })}
                        onClick={() => {
                          edit({ attributes: form.attributes.filter((_, j) => j !== i) });
                          setValues((all) => all.filter((_, j) => j !== i));
                        }}
                      >
                        {t("ui.structure.relation_attribute_remove_short")}
                      </Button>
                    </div>
                  );
                })}
                <Button
                  type="secondary"
                  htmlType="button"
                  onClick={() => {
                    edit({
                      attributes: [...form.attributes, { name: "", type: "keyword", enum: [], required: false }],
                    });
                    setValues((all) => [...all, ""]);
                  }}
                >
                  {t("ui.structure.relation_attribute_add")}
                </Button>
              </fieldset>
              {seed && (
                <p className="text-sm text-text-muted">
                  {t("ui.structure.relation_seed_copy", { namespace: scope.namespace })}
                </p>
              )}
            </section>
          )}
          {/* The line's refusal of a field, said once as it lands there: the text changes only
              when another refusal does, so editing another field says nothing again. */}
          <span className="sr-only" aria-live="polite">
            {checkedField &&
              t("ui.structure.preview.checked", { field: checkedField.label, words: checkedField.words })}
          </span>
          <LinePreview state={preview} name={name} kind={kind} fix={fixField?.toLowerCase() ?? null} />
          {moved && (
            <MovedNotice
              name={creating ? name : loaded.name}
              moved={moved.by}
              opened={entry}
              now={moved.now}
              status={statusWord}
              busy={busy}
              onSaveMine={() => {
                sha.current = moved.by.sha256;
                submit();
              }}
              onReload={() => (moved.now ? onOpenOther(moved.now) : readMoved(moved.by))}
            />
          )}
          {refused.line && <Alert role="alert" state="danger" text={refused.line} />}
        </div>
        <ModalFooter>
          {followsSeed && (
            <Button type="secondary" htmlType="button" onClick={() => void followSeed()} disabled={busy}>
              {t("ui.structure.relation_follow_seed")}
            </Button>
          )}
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          {layerWords && (
            <p id={`${id}layer`} className="m-0 self-center text-xs text-text-muted">
              {layerWords}
            </p>
          )}
          <Unavailable
            reason={blocked ?? (descriptionLong ? longWords : null) ?? (missing >= 0 ? missingWords(missing) : null)}
          >
            <BusyButton
              type="primary"
              htmlType="submit"
              busy={busy}
              aria-describedby={layerWords ? `${id}layer` : undefined}
            >
              {t("ui.structure.save")}
            </BusyButton>
          </Unavailable>
        </ModalFooter>
      </form>
    </Modal>
  );
}
