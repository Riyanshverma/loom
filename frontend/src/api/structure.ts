// A namespace's declared structure: typed-record schemas and their records, the profile
// schema, the graph's ontology and the category registry.
import { post } from "../api";
import type { Coverage, Identity, ReadCoverage, RequestOpts } from "../api";
import { docsText } from "../lib/docsText";
import { ApiError } from "../lib/errors";
import { requireApplied } from "../lib/notApplied";
import { wait } from "../lib/wait";

type Scope = Pick<Identity, "org" | "namespace">;
const scope = (id: Scope) => ({ org: id.org, namespace: id.namespace });

// ===== Record schemas =====

export type SchemaFieldType = "string" | "number" | "integer" | "boolean";

export interface SchemaField {
  name: string;
  type: SchemaFieldType;
  required: boolean;
  /** Part of the record's identity: a newer record with the same identity supersedes it. */
  identity: boolean;
}

/** Mirrors `server/memory/api/models_records.py::SchemaLinkInput`. */
export interface SchemaLink {
  relation: string;
  address_field: string;
  title_field: string | null;
}

/** Mirrors `server/memory/api/models_records.py::MemorySchemaSummary`. */
export interface RecordSchema {
  schema_id: string;
  name: string;
  description: string;
  /** `active`, `proposed` until an admin decides, or `rejected`. */
  status: string;
  fields: SchemaField[];
  /** The link each record of the schema asserts from the item it names; null for none. */
  link?: SchemaLink | null;
}

export async function listRecordSchemas(id: Scope, opts: RequestOpts = {}): Promise<{ schemas: RecordSchema[] }> {
  // 500 is the server's cap; the answer has no truncated flag, so a longer list is cut silently.
  return post("/v1/memory_schema.list", { ...scope(id), include_proposed: true, limit: 500 }, opts.signal);
}

export async function registerRecordSchema(
  id: Scope,
  name: string,
  description: string,
  fields: SchemaField[],
): Promise<{ name: string; status: string }> {
  return post("/v1/memory_schema.register", { ...scope(id), name, description, fields });
}

export async function decideRecordSchema(
  id: Scope,
  name: string,
  decision: "approve" | "reject",
): Promise<{ status: string; updated: boolean }> {
  return post("/v1/memory_schema.approve", { ...scope(id), name, decision });
}

// ===== Typed records =====

/** Mirrors `server/memory/api/models_records.py::MemoryRecordRow`. */
export interface TypedRecord {
  record_id: string;
  memory_key: string;
  record: Record<string, unknown>;
  status: string;
  valid_at: string | null;
  valid_to: string | null;
  /** Set only by a query at a time: when the version shown was recorded. */
  recorded_at?: string | null;
  /** Set only by a query at a time: `current`, `changed` or `deleted` since. */
  since?: string | null;
  /** Set only by a query with "About the date": `stated`, or `first_write` when the record
   *  states no date. */
  valid_basis?: string | null;
}

export const RECORD_LIMIT = 100;

/** The records of a schema: the active ones, or with a time the records of then.
 *  `known_as_of` is a record time and `as_of` a world time; an answer for a time carries
 *  the past-time `coverage`, and one without it is not an answer for the time asked
 *  (`pastCoverage`). Every answer carries a block. */
export async function queryRecords(
  id: Scope,
  schemaName: string,
  opts: RequestOpts & { known_as_of?: string | null; as_of?: string | null } = {},
): Promise<{ rows: TypedRecord[]; truncated: boolean; coverage?: Coverage | ReadCoverage | null }> {
  return post(
    "/v1/memory.record.query",
    {
      ...scope(id),
      schema_name: schemaName,
      limit: RECORD_LIMIT,
      ...(opts.known_as_of ? { known_as_of: opts.known_as_of } : {}),
      ...(opts.as_of ? { as_of: opts.as_of } : {}),
    },
    opts.signal,
  );
}

export async function recordHistory(
  id: Scope,
  recordId: string,
  opts: RequestOpts = {},
): Promise<{ rows: TypedRecord[] }> {
  return post("/v1/memory.record.history", { ...scope(id), record_id: recordId }, opts.signal);
}

/** Mirrors `server/memory/api/models_records.py::MemoryRecordConflictRow`. */
export interface RecordConflict {
  memory_key: string;
  field_name: string;
  prior_value: unknown;
  incoming_value: unknown;
  /** The record the newer one superseded; its history holds what it said. */
  prior_record_id: string;
  incoming_record_id: string;
  detected_at: string | null;
}

export async function recordConflicts(
  id: Scope,
  schemaName: string,
  opts: RequestOpts = {},
): Promise<{ rows: RecordConflict[]; truncated: boolean }> {
  return post(
    "/v1/memory.record.conflicts",
    { ...scope(id), schema_name: schemaName, limit: RECORD_LIMIT },
    opts.signal,
  );
}

// ===== Profile schema =====

export interface ProfileSchema {
  found: boolean;
  json_schema: Record<string, unknown>;
  updated_by: string;
  updated_at: string | null;
}

export async function getProfileSchema(id: Scope, opts: RequestOpts = {}): Promise<ProfileSchema> {
  return post("/v1/profile_schema.get", scope(id), opts.signal);
}

export async function setProfileSchema(id: Scope, jsonSchema: Record<string, unknown>): Promise<ProfileSchema> {
  return post("/v1/profile_schema.set", { ...scope(id), json_schema: jsonSchema });
}

export async function clearProfileSchema(id: Scope): Promise<ProfileSchema> {
  return post("/v1/profile_schema.clear", scope(id));
}

// ===== Ontology =====

export type OntologyKind = "entity_type" | "relation_verb" | "attribute";

/** `seed`: Loom's vocabulary, whether or not the namespace stores a row of it; `namespace`:
 *  registered here. */
export type OntologyOrigin = "seed" | "namespace";

export type RelationAuthority = "" | "strong" | "lead";

export type RelationAttributeType = "keyword" | "enum" | "number" | "datetime" | "boolean" | "address";

export interface RelationAttribute {
  name: string;
  type: RelationAttributeType;
  /** The allowed values of an `enum` attribute; empty for any other type. */
  enum: string[];
  /** A link of the relation that leaves the attribute out is refused. */
  required: boolean;
}

/** What a relation verb says about links. A memory verb's aliases count for declared
 *  cardinality, for a closure and for the ontology notes, and a fact stated under one is
 *  stored under the verb's own form. A closure also accepts the verb's inverse, which walks
 *  the verb's facts the other way; facts stated under the inverse are not walked. The other
 *  fields apply to links only. */
export interface RelationFields {
  /** The relation's name read from the other end; "" for none. */
  inverse: string;
  /** "" (links stored as stated) or "<from type>-><to type>". */
  direction: string;
  authority_class: RelationAuthority;
  /** Endpoint types allowed at each end: item, item:<kind>, entity or entity:<kind>; [] allows any. */
  from_types: string[];
  to_types: string[];
  attributes: RelationAttribute[];
  /** Upstream spellings stored under this name. */
  aliases: string[];
}

/** Every relation field at its default: sent for a seed name, the seed relation's fields apply again. */
export const RELATION_DEFAULTS: RelationFields = {
  inverse: "",
  direction: "",
  authority_class: "",
  from_types: [],
  to_types: [],
  attributes: [],
  aliases: [],
};

export type OntologyStatus = "accepted" | "pending" | "tombstoned";

/** A code ref's state as the last check read it; `unresolved` is served to an admin only. */
export type RefState = "pending" | "current" | "renamed" | "changed" | "missing" | "unresolved";

/** The states that make a term possibly stale. */
export const STALE_STATES: ReadonlySet<RefState> = new Set(["renamed", "changed", "missing"]);

/** One code ref of an accepted term, in a repository the caller can read, with its state
 *  (`server/identity/api/models_namespace_catalog.py::_OntologyRef`). */
export interface OntologyRef {
  /** `<owner/name>:<path>[#<Symbol>]`. */
  ref: string;
  /** The same ref in id form, as `code_refs_declared` holds it. */
  declared: string;
  state: RefState;
  /** Where the code is now when it moved or was renamed, in the form of `ref`; "" otherwise. */
  now: string;
  /** A changed ref's kind of change; "" in any other state. */
  change: "" | "signature" | "members" | "columns";
  /** A stale ref's newest change commit, in full; "" otherwise. */
  commit: string;
  signature_before: string;
  signature_now: string;
  /** A members or columns change: the line of each direct member or column, before and now. */
  members_before: string[];
  members_now: string[];
  /** The ref's last confirmation; "" and null when it was never confirmed. */
  confirmed_by: string;
  confirmed_at: string | null;
  confirmed_note: string;
}

/** An entity kind's match key (`server/memory/domain/entity_kinds.py::MatchKeySpec`). */
export interface EntityMatchKey {
  name: string;
  /** An email-like contact identifier, stored as a person key; a person kind's only. */
  contact: boolean;
}

/** The approved live operation that reads an entity kind's record's current state, with
 *  the record's key as its `key_param` (`server/memory/domain/entity_kinds.py::LiveBinding`):
 *  a read of a record carries it as the call to make. */
export interface EntityLiveBinding {
  /** A live source's name in the kind's namespace. */
  registration: string;
  operation: string;
  key_param: string;
}

/** An entity kind's identity spec, on an entity type
 *  (`server/memory/domain/entity_kinds.py::EntitySpec`): patterns and field names, never a
 *  value. */
export interface EntitySpec {
  /** The RE2 pattern every key of the kind matches in full. */
  key_pattern: string;
  /** The record fields that hold display names. */
  names: string[];
  /** The verified keys records are joined by; each value is stored as a keyed hash. */
  match_keys: EntityMatchKey[];
  /** The attributes a tie between records is broken by. */
  context: string[];
  /** The other attributes that identify a record; nothing else is stored. */
  identity_attributes: string[];
  tie_rule: { context: string | null; window_s: number };
  /** The lowest name score a suggestion is made at, 0.5 to 1. */
  suggest_min_score: number;
  /** The kind's records are people. */
  person: boolean;
  /** Set through the API; null: none. A spec sent without it keeps the stored one. */
  live?: EntityLiveBinding | null;
}

/** One refusal of a spec, as a 422 lists them in `refusals`: `field` is the spec's path
 *  (`entity.key_pattern`, `entity.match_keys[0]`, …). */
export interface EntitySpecRefusal {
  field: string;
  reason: string;
  message: string;
}

export interface OntologyEntry extends Partial<RelationFields> {
  kind: OntologyKind;
  name: string;
  /** `accepted`, `pending` until an admin accepts it, or `tombstoned` (retired or rejected). */
  status: OntologyStatus;
  description: string;
  /** A relation's or attribute's `one` or `many`; "" lets the seed list decide. */
  cardinality: string;
  /** "" for a seed entry. */
  created_by: string;
  /** 1970-01-01T00:00:00Z for a seed entry. */
  updated_at: string;
  /** Unset from a server a release behind, which lists the namespace's entries only. */
  origin?: OntologyOrigin;
  /** Operational facts agents are told in full with the term. */
  usage_notes: string;
  /** The code refs in repositories the caller can read, `<owner/name>:<path>[#<Symbol>]`. */
  code_refs: string[];
  /** The same refs in id form, `<repo_id>:<path>[#<Symbol>]`, in the same order: the form a
   *  kept ref is sent back in, since two repositories can share an owner/name. */
  code_refs_declared: string[];
  /** How many refs point into repositories the caller cannot read (never named). */
  code_refs_hidden: number;
  /** Set by `marked()`, not the server: the listing could not read every repository or
   *  grant, so the hidden count may hold refs a save would read and, unsent, drop. */
  code_refs_unread: boolean;
  /** A relation verb followed as a closure. */
  transitive: boolean;
  /** Tombstoned and never accepted: restored as pending, not accepted. */
  rejected: boolean;
  /** An accepted term's readable refs with their states, in the order of `code_refs`. Unset,
   *  as the two flags below, from a server that does not follow refs. */
  refs?: OntologyRef[];
  /** A ref is renamed, changed or missing since the term was accepted or last confirmed,
   *  a ref the caller cannot read included. */
  possibly_stale?: boolean;
  /** One of those refs is in a repository the caller cannot read: a confirm by them is
   *  refused. */
  stale_hidden?: boolean;
  /** Agents are told this term when its name or code comes up. Unset from a server that
   *  does not deliver terms, which reads as not delivered. */
  delivered?: boolean;
  /** An entity type's entity kind spec; null or unset when it has none, and unset from a
   *  server that predates entity kinds. */
  entity?: EntitySpec | null;
  /** An entity type's parent type, "" for a top-level type; unset from a server that
   *  predates parent types. */
  parent_type?: string;
  /** Digest of the namespace's own row for the term, `absent` when it stores none: a save
   *  sends it back so it lands only over the term as read. Unset from a server a release
   *  behind. */
  sha256?: string;
  /** A derived rule's path and facet; null for a stored relation, or a rule this server
   *  cannot read, and unset from a server a release behind. */
  derived?: DerivedRule | null;
  /** A decision relation: links under it are written only by Loom, from decision lineage. */
  reserved: boolean;
  /** A relation of the namespace's own that shares a spelling with a decision relation, which
   *  links read as the decision relation's: on a reserved entry, the namespace's row of its
   *  name; on a namespace entry, the entry itself, named as a decision relation's inverse or
   *  listing one of their spellings as its inverse or an alias. */
  shadowed: boolean;
  /** `seed` when the namespace keeps its own copy of a seed relation's fields, which later
   *  changes to the seed then do not reach. Unset, as the four below, from a server a
   *  release behind. */
  copy_of?: "seed" | null;
  /** Hidden in this namespace: listed as tombstoned, it applies nowhere here. */
  hidden?: boolean;
  /** A seed relation: whether memory facts use its aliases and inverse here; null for any
   *  other term. */
  memory_facts?: boolean | null;
  /** The namespace chose that use itself (Use or Stop using). */
  memory_facts_own?: boolean;
  /** Problems with the term, each with how to fix it. */
  warnings?: TermWarning[];
  /** Where a file or a starter last set the term: `file:<source>[@<commit>]`, `file:` for a
   *  file applied with no label, `starter:<name>@<version>`. A write made here keeps it; ""
   *  when neither ever set the term. */
  source?: string;
}

const STARTER_SOURCE = "starter:";

/** The starter a term's `source` names, `name@version`; null for a source no starter wrote. */
export const starterOf = (source: string | undefined): string | null =>
  source?.startsWith(STARTER_SOURCE) ? source.slice(STARTER_SOURCE.length) : null;

/** The spellings Loom's decision relations hold, their names and inverses, read off a listing's
 *  reserved seed entries: links read each one as the decision relation's, whatever namespace
 *  relation lists it. */
export function decisionSpellings(entries: readonly OntologyEntry[]): ReadonlySet<string> {
  const held = entries.filter((e) => e.reserved && e.origin === "seed").flatMap((e) => [e.name, e.inverse]);
  return new Set(held.filter((s): s is string => !!s));
}

/** A problem with a term or with the vocabulary as a whole, and how to fix it
 *  (`server/identity/api/models_namespace_catalog.py::TermWarning`). */
export interface TermWarning {
  code: string;
  text: string;
}

/** Whether agents are told the namespace's terms, from a list of every accepted term
 *  (`server/identity/api/models_namespace_catalog.py::VocabularyDelivery`). */
export interface VocabularyDelivery {
  /** False when delivery is off on this server (`vocabulary_section_tokens` is 0). */
  enabled: boolean;
  /** The accepted terms with usage notes or code refs. */
  deliverable: number;
  /** How many of those are past the delivery limit and not delivered. */
  capped: number;
}

/** The team vocabulary as Structure lists it: every term, and the namespace's delivery,
 *  null from a server that does not deliver terms. */
export interface OntologyList {
  entries: OntologyEntry[];
  delivery: VocabularyDelivery | null;
  /** Problems with the vocabulary as a whole, such as more accepted entity types than
   *  extraction offers per input; none when unset. */
  warnings?: TermWarning[];
  /** The version of each labelled file the namespace last applied, latest first; empty
   *  when none was applied, they could not be read, or from a server a release behind. */
  files?: AppliedFile[];
}

/** The version of a file an apply recorded (`namespace.list_ontology`'s `files`). */
export interface AppliedFile {
  source: string;
  commit: string;
  at: string;
  by: string;
  terms_written: number;
}

/** An entry with the vocabulary fields a server before them leaves out, at their defaults,
 *  so the page reads one shape while replicas of both builds serve. */
function served(e: Partial<OntologyEntry> & Pick<OntologyEntry, "kind" | "name" | "status">): OntologyEntry {
  return {
    description: "",
    cardinality: "",
    created_by: "",
    updated_at: "",
    aliases: [],
    usage_notes: "",
    code_refs: [],
    code_refs_declared: [],
    code_refs_hidden: 0,
    code_refs_unread: false,
    transitive: false,
    rejected: false,
    reserved: false,
    shadowed: false,
    ...e,
  };
}

/** A listing answer's entries, each marked when the answer is degraded and hid some of its
 *  refs: every read whose terms the dialog can edit goes through here. */
function marked(r: { entries: OntologyEntry[]; degraded?: string[] }): OntologyEntry[] {
  const unread = Boolean(r.degraded?.length);
  return r.entries.map((e) => served({ ...e, code_refs_unread: unread && Boolean(e.code_refs_hidden) }));
}

/** Every term at every status, seed relations included, in the server's order (kind, then
 *  name), and whether agents are told them: the view filters by status. */
export async function listOntology(id: Scope, opts: RequestOpts = {}): Promise<OntologyList> {
  const r = await post<{
    entries: OntologyEntry[];
    degraded?: string[];
    delivery?: VocabularyDelivery | null;
    section_warnings?: TermWarning[];
    files?: AppliedFile[];
  }>("/v1/namespace.list_ontology", { ...scope(id), status: null }, opts.signal);
  return {
    entries: marked(r),
    delivery: r.delivery ?? null,
    warnings: r.section_warnings ?? [],
    files: r.files ?? [],
  };
}

/** The terms of every status, kind and origin whose name or alias the server folds as one
 *  of `names` (case, `-`, `_`, spaces, CamelCase and plurals), seed relations the namespace
 *  never stored included, as a register's fold check compares a new name with them all. A
 *  server that ignores `names` would answer every term: that answer throws NotAppliedError
 *  instead. */
export async function listOntologyNames(id: Scope, names: string[], opts: RequestOpts = {}): Promise<OntologyEntry[]> {
  const r = await post<{ entries: OntologyEntry[]; degraded?: string[]; ignored_args?: string[] }>(
    "/v1/namespace.list_ontology",
    { ...scope(id), status: null, names },
    opts.signal,
  );
  return marked(requireApplied("namespace.list_ontology", r, ["names"]));
}

/** What a save changes of a term; a field left out keeps the stored value. */
export interface TermChanges extends Partial<RelationFields> {
  description?: string;
  cardinality?: string;
  status?: OntologyStatus;
  usage_notes?: string;
  /** The whole list: a kept ref in its `code_refs_declared` form, a new one as typed. */
  code_refs?: string[];
  transitive?: boolean;
  /** An entity type's entity kind spec; null clears it. Left out, the stored spec stays. */
  entity?: EntitySpec | null;
  /** An entity type's parent type, "" for none. */
  parent_type?: string;
}

/** The term a save is of: the stored one, or the kind and name of a new one (`sha256`
 *  `absent`, so it is added only while no term has the name). */
export type TermKey = Pick<
  OntologyEntry,
  "kind" | "name" | "description" | "cardinality" | "status" | "sha256" | "origin"
>;

/** What a save answers: the term as stored, its digest, and `written: false` when the term
 *  already stood as sent and nothing was stored. */
export interface RegisterAnswer {
  registered: boolean;
  entry?: OntologyEntry | null;
  sha256?: string;
  written?: boolean;
  ignored_args?: string[];
}

/** Who changed a term after it was read, from a save's 409 (`ontology_entry_moved`): the
 *  digest the term holds now, which a save over the change sends, and who changed it when
 *  (both "" for a term no longer stored). */
export interface TermMoved {
  sha256: string;
  changed_by: string;
  changed_at: string;
}

/** The change a save was refused over, null for any other failure. */
export function termMoved(e: unknown): TermMoved | null {
  if (!(e instanceof ApiError) || e.status !== 409 || e.detail.reason !== "ontology_entry_moved") return null;
  const text = (v: unknown) => (typeof v === "string" ? v : "");
  const d = e.detail;
  return { sha256: text(d.current_sha256), changed_by: text(d.changed_by), changed_at: text(d.changed_at) };
}

/** How a not-applied line names each optional field a server can ignore. */
const FIELD_LABELS: Readonly<Record<string, string>> = {
  usage_notes: docsText("ui.structure.notes"),
  code_refs: docsText("ui.structure.refs"),
  transitive: docsText("ui.structure.transitive"),
  aliases: docsText("ui.structure.aliases"),
  inverse: docsText("ui.structure.relation_inverse"),
  direction: docsText("ui.structure.relation_direction"),
  authority_class: docsText("ui.structure.relation_authority"),
  from_types: docsText("ui.structure.relation_from_types"),
  to_types: docsText("ui.structure.relation_to_types"),
  attributes: docsText("ui.structure.relation_attributes"),
  entity: docsText("ui.structure.entity_kind"),
  parent_type: docsText("ui.structure.parent_type"),
};

/** POST /v1/namespace.register_ontology. The register replaces a term's description,
 *  cardinality and status with what it is sent, and stores an omitted status as accepted,
 *  so all three are always sent: the stored ones unless `changes` changes them (an edit of a
 *  pending term's notes leaves it pending). A seed relation's status is left out unless
 *  `changes` sends one or it is hidden: the register keeps its stored status, which holds
 *  whether it is hidden and whether memory facts use it, and a hidden one's `tombstoned`
 *  keeps it hidden on a server a release behind, which stores an omitted status as
 *  accepted. The other fields are sent only when changed, and a field the server ignored
 *  throws NotAppliedError (the rest was stored). The term's `sha256`, when it has one,
 *  goes as `if_match_sha256`: a term changed since it was read is refused with 409
 *  (`termMoved`), and a server a release behind saves without the check and names
 *  `if_match_sha256` in `ignored_args`, which the term dialog says. Saves of one namespace
 *  take turns, and the server waits 5 s for its turn; a busy answer is sent once more after
 *  the wait it names, since a few saves at once can queue past that. A second busy answer
 *  throws. */
export async function registerOntologyTerm(
  id: Scope,
  term: TermKey,
  changes: TermChanges = {},
): Promise<RegisterAnswer> {
  const kept = term.origin === "seed" && term.status !== "tombstoned" ? undefined : term.status;
  const { description = term.description, cardinality = term.cardinality, status = kept, ...fields } = changes;
  const sent = Object.keys(fields).filter((k) => fields[k as keyof typeof fields] !== undefined);
  const send = () =>
    post<RegisterAnswer>("/v1/namespace.register_ontology", {
      ...scope(id),
      kind: term.kind,
      name: term.name,
      description,
      cardinality,
      ...(status ? { status } : {}),
      ...fields,
      ...(term.sha256 ? { if_match_sha256: term.sha256 } : {}),
    });
  const answer = await sentTwiceIfBusy(send);
  return requireApplied("namespace.register_ontology", answer, sent, { labels: FIELD_LABELS });
}

/** A 503 `OVERLOADED` with no `reason`: load, such as another save holding the namespace's
 *  vocabulary past the server's wait, which a second can end. One with a reason, such as
 *  `rollout_incomplete`, waits for something a second does not change. */
const isLoad = (e: unknown): e is ApiError =>
  e instanceof ApiError && e.status === 503 && e.code === "OVERLOADED" && !e.detail.reason;

/** `send`'s answer, sent once more after the wait a busy answer names: changes of one
 *  namespace's vocabulary take turns, and a few at once can queue past the server's 5 s
 *  wait. Nothing was written by the busy answer, and the same digest keeps the second send
 *  off a change made during the wait. A second busy answer throws. */
async function sentTwiceIfBusy<T>(send: () => Promise<T>): Promise<T> {
  try {
    return await send();
  } catch (e) {
    if (!isLoad(e)) throw e;
    await wait(busyWaitS(e) * 1000);
    return send();
  }
}

/** What a namespace does with a seed term (`namespace.set_inherited_ontology`): follow drops
 *  its copy of the relation fields, hide and show turn it off and on here, and the
 *  memory-facts actions choose whether memory facts use a seed relation, or drop that choice
 *  (`inherit_memory_facts`). */
export type InheritedAction =
  | "follow"
  | "hide"
  | "show"
  | "use_for_memory_facts"
  | "stop_using_for_memory_facts"
  | "inherit_memory_facts";

/** What a seed term's change answers: the term after it (as it would be, on a dry run) and
 *  before it, which an Undo sends back; `written: false` when the term already stood so or
 *  on a dry run; the change in one sentence; and the spellings a memory-facts change starts
 *  or stops reading as the relation. */
export interface InheritedAnswer {
  entry: OntologyEntry;
  previous: OntologyEntry;
  written: boolean;
  consequence: string;
  folds: string[];
}

/** POST /v1/namespace.set_inherited_ontology. The term's `sha256` goes as `if_match_sha256`,
 *  so a term changed since the list was read is refused with 409 (`termMoved`); a server
 *  without the op answers as for an absent op (`isOpAbsent`). */
export async function setInherited(
  id: Scope,
  term: Pick<OntologyEntry, "kind" | "name" | "sha256">,
  action: InheritedAction,
  { dryRun = false }: { dryRun?: boolean } = {},
): Promise<InheritedAnswer> {
  const r = await sentTwiceIfBusy(() =>
    post<InheritedAnswer>("/v1/namespace.set_inherited_ontology", {
      ...scope(id),
      kind: term.kind,
      name: term.name,
      action,
      dry_run: dryRun,
      ...(term.sha256 ? { if_match_sha256: term.sha256 } : {}),
    }),
  );
  return { ...r, entry: served(r.entry), previous: served(r.previous) };
}

/** A verb stored in the namespace's facts that no relation of its vocabulary resolves, as
 *  facts store it, with the facts and memories that state it. */
export interface OntologyVerb {
  stored: string;
  facts: number;
  memories: number;
}

/** POST /v1/namespace.ontology_verbs: up to `limit` verbs outside the vocabulary, most
 *  memories first, `truncated` when there are more; and the form each of `storedFormOf` is
 *  stored as, which reads nothing. */
export async function ontologyVerbs(
  id: Scope,
  { limit = 0, storedFormOf = [] }: { limit?: number; storedFormOf?: string[] },
  opts: RequestOpts = {},
): Promise<{ verbs: OntologyVerb[]; truncated: boolean; stored_forms: Record<string, string> }> {
  return post("/v1/namespace.ontology_verbs", { ...scope(id), limit, stored_form_of: storedFormOf }, opts.signal);
}

/** What a confirmation answers: whether anything was flagged, the change commits it covers
 *  (in full), how many refs it cleared and the term's refs as they now stand. */
export interface ConfirmAnswer {
  confirmed: boolean;
  commits: string[];
  cleared: number;
  refs: OntologyRef[];
}

/** A confirmation's 503 while a check of a repository the term refers to holds it. */
export const isRepositoryBusy = (e: unknown): e is ApiError =>
  e instanceof ApiError && e.status === 503 && e.detail.reason === "repository_busy";

/** How many seconds a busy answer asks to wait. */
export const busyWaitS = (e: ApiError) => Number(e.detail.retry_after_s) || e.retryAfter || 10;

/** What the one retry of a busy confirmation tells its caller: `onBusy` when the wait
 *  starts, `onRetry` when it is over and the confirmation is sent again. `signal` ends the
 *  wait: the confirmation is not sent again, and the call rejects with the signal's reason. */
export interface ConfirmWaits {
  onBusy?: (e: ApiError) => void;
  onRetry?: () => void;
  signal?: AbortSignal;
}

/** POST /v1/namespace.confirm_ontology: records that a possibly stale term still matches its
 *  code, at `seenCommits`, the change commits the person read. A check holds a repository for
 *  one short slice at a time, so a busy answer is sent once more after the wait it names; a
 *  second busy answer throws. `signal` stops only that wait: a request already sent may have
 *  been applied, so it is never aborted. */
export async function confirmOntology(
  id: Scope,
  term: Pick<OntologyEntry, "kind" | "name">,
  seenCommits: string[],
  note: string,
  { onBusy, onRetry, signal }: ConfirmWaits = {},
): Promise<ConfirmAnswer> {
  const send = () =>
    post<ConfirmAnswer>("/v1/namespace.confirm_ontology", {
      ...scope(id),
      kind: term.kind,
      name: term.name,
      seen_commits: seenCommits,
      note,
    });
  try {
    return await send();
  } catch (e) {
    if (!isRepositoryBusy(e)) throw e;
    onBusy?.(e);
    await wait(busyWaitS(e) * 1000, signal);
    onRetry?.();
    return send();
  }
}

// ===== Delivery to agents =====

/** One term a try delivers (`_TriedEntry`): how it matched (`name`, `alias:<alias>`, or
 *  `file` for a term whose code refs point at the file), its line and the line's tokens. */
export interface TriedTerm {
  id: string;
  name: string;
  why: string;
  line: string;
  tokens: number;
}

/** A term the prompt names but does not deliver (`_SkippedEntry`). With `common_word_guard`,
 *  `why` is the key the guard held (`name` or `alias:<alias>`) and `code_only` says that no
 *  name or alias of the term matches plain prose. */
export interface SkippedTerm {
  id: string;
  name: string;
  reason: string;
  why: string;
  code_only: boolean;
}

/** The line of one term as an edit would leave it; `why` says why agents would not be told
 *  it when `delivered` is false. */
export interface TryPreview {
  line: string;
  tokens: number;
  /** `count`: the refs do not fit the budget and the line gives their number. */
  code: "full" | "count" | "none";
  file_line: string;
  file_tokens: number;
  delivered: boolean;
  why: string;
  /** The name and every alias are each one common word: only code names the term. */
  code_only: boolean;
  /** The sent refs as the server resolved them. */
  code_refs: string[];
  code_refs_declared: string[];
}

/** What `namespace.try_ontology` answers. */
export interface TryAnswer {
  matched: TriedTerm[];
  skipped: SkippedTerm[];
  /** The exact block an agent reads after the prompt, "" for none. */
  text: string;
  tokens: number;
  /** What opening the file then adds, apart from the prompt's block. */
  file_matched: TriedTerm[];
  file_text: string;
  file_tokens: number;
  /** False when delivery is off on this server. */
  enabled: boolean;
  /** How many terms the namespace delivers; 0 when none. */
  entries: number;
  capped: number;
  /** The tokens a prompt's block may use. */
  budget_tokens: number;
  preview?: TryPreview | null;
  /** With `entry`, on a seed relation: what saving it does. */
  layer_effect?: LayerEffect | null;
}

/** POST /v1/namespace.try_ontology: what agents would be told for `prompt`, as the first
 *  prompt of a session, and what opening `filePath` in `repo` (a `repo:<id>`) then adds. */
export async function tryOntology(
  id: Scope,
  { prompt, filePath, repo }: { prompt: string; filePath: string; repo: string },
  opts: RequestOpts = {},
): Promise<TryAnswer> {
  return post("/v1/namespace.try_ontology", { ...scope(id), prompt, file_path: filePath, repo }, opts.signal);
}

/** The fields of a term that make its line, and a relation's other fields, which decide the
 *  aliases it serves, as an edit leaves them; a field left out keeps the stored value. */
export interface TryTerm extends Partial<RelationFields> {
  kind: OntologyKind;
  name: string;
  /** Left out for a seed relation, which keeps its stored status, as a save does. */
  status?: OntologyStatus;
  description: string;
  usage_notes?: string;
  /** The whole list, as a save sends it: a kept ref in its id form, a new one as typed. */
  code_refs?: string[];
  transitive?: boolean;
  /** Sent when changed, so `layer_effect` says what the whole save does; a server a release
   *  behind refuses the key. */
  cardinality?: string;
  /** An entity type's parent type as the edit leaves it, which the line names; a server a
   *  release behind refuses the key. */
  parent_type?: string;
}

/** On a seed relation: whether a save keeps following the seed or makes a copy of it. */
export type LayerEffect = "follows" | "copies";

/** POST /v1/namespace.try_ontology with `entry`: the line agents would read for a term as
 *  an edit leaves it, its refs, name and aliases checked as a save checks them, and nothing
 *  saved; on a seed relation, what the save does to it (`layer_effect`, null otherwise and
 *  from a server a release behind). */
export async function previewOntologyEntry(
  id: Scope,
  entry: TryTerm,
  opts: RequestOpts = {},
): Promise<{ preview: TryPreview; budget_tokens: number; layer_effect?: LayerEffect | null }> {
  const r = await post<TryAnswer>("/v1/namespace.try_ontology", { ...scope(id), entry }, opts.signal);
  return { preview: r.preview as TryPreview, budget_tokens: r.budget_tokens, layer_effect: r.layer_effect ?? null };
}

// ===== Derived rules =====

/** One step of a derived rule's path: a stored relation followed `out` along it or `in`
 *  against it. */
export interface DerivedStep {
  relation: string;
  direction: "out" | "in";
  /** The path may also end before this step; never on the first. */
  optional: boolean;
}

/** A relation computed at read from a path of stored relations
 *  (docs/architecture/links.md#derived-rules). */
export interface DerivedRule {
  path: DerivedStep[];
  /** A facet field of the linked items returned with each derived link; "" for none. */
  project: string;
}

/** The longest path a server a release behind is sent: it names no limit. */
export const DERIVED_PATH_DEFAULT = 3;

export interface DerivedRulesRead {
  /** The derived rules of every status, by name. */
  rules: OntologyEntry[];
  /** The names of the accepted relations a step may follow, by name. */
  relations: string[];
  /** The most steps a path may have here; null from a server a release behind. */
  maxPath: number | null;
}

/** The namespace's derived rules and the relations their steps may follow, in one read of
 *  its relation verbs. */
export async function listDerivedRules(id: Scope, opts: RequestOpts = {}): Promise<DerivedRulesRead> {
  const r = await post<{ entries: OntologyEntry[]; degraded?: string[]; derived_max_path?: number | null }>(
    "/v1/namespace.list_ontology",
    { ...scope(id), kind: "relation_verb", status: null },
    opts.signal,
  );
  const entries = marked(r);
  return {
    rules: entries.filter((e) => e.derived),
    relations: entries.filter((e) => !e.derived && e.status === "accepted").map((e) => e.name),
    maxPath: r.derived_max_path ?? null,
  };
}

/** POST /v1/namespace.register_ontology with `derived`: stores the rule `name`, accepted
 *  unless `status` says otherwise. An edit sends the listed rule's `sha256` as
 *  `if_match_sha256`, so a rule changed since it was read is refused with 409
 *  (`termMoved`), and a busy answer is sent once more as a term's save is
 *  (`sentTwiceIfBusy`). A server that ignored `derived` throws NotAppliedError. */
export async function registerDerivedRule(
  id: Scope,
  name: string,
  rule: DerivedRule,
  term: { description: string; status: OntologyStatus; sha256?: string } = { description: "", status: "accepted" },
): Promise<{ registered: boolean; entry?: OntologyEntry | null; ignored_args?: string[] }> {
  const { sha256, ...fields } = term;
  const answer = await sentTwiceIfBusy(() =>
    post<{ registered: boolean; entry?: OntologyEntry | null; ignored_args?: string[] }>(
      "/v1/namespace.register_ontology",
      {
        ...scope(id),
        kind: "relation_verb",
        name,
        cardinality: "",
        ...fields,
        derived: rule,
        ...(sha256 ? { if_match_sha256: sha256 } : {}),
      },
    ),
  );
  return requireApplied("namespace.register_ontology", answer, ["derived"]);
}

// ===== Code ref suggestions =====

/** How many suggestions a code ref field offers at a step. */
const REF_SUGGESTIONS = 20;
/** The declaration kinds the symbol step suggests: the types a term most often names, the
 *  functions and constants around them, and the SQL and data-model objects (`query` is a
 *  sqlc named query). `code.outline`'s default leaves out interface, enum, type alias, trait
 *  and record, and the op takes at most 16 kinds, so the default's build, test and migration
 *  kinds (job, target, stage, fixture, statement, changeset) give way here: a ref to one is
 *  still typed in full. A union is left out too: only the GraphQL and FlatBuffers extractors
 *  record one. */
const REF_SYMBOL_KINDS = [
  "class",
  "struct",
  "interface",
  "enum",
  "type",
  "trait",
  "record",
  "function",
  "method",
  "const",
  "module",
  "table",
  "view",
  "query",
  "model",
  "macro",
];

/** The indexed paths of a code namespace under `prefix`. */
export async function refFiles(
  org: string,
  namespace: string,
  prefix: string,
  opts: RequestOpts = {},
): Promise<string[]> {
  const r = await post<{ files: { path: string }[] }>(
    "/v1/code.files",
    { org, namespace, path_prefix: prefix, limit: REF_SUGGESTIONS },
    opts.signal,
  );
  return r.files.map((f) => f.path);
}

/** The qualified names of `REF_SYMBOL_KINDS` a file of a code namespace defines, each once,
 *  in source order: the outline lists each overload, and a ref names them all with one
 *  symbol. */
export async function refSymbols(
  org: string,
  namespace: string,
  path: string,
  opts: RequestOpts = {},
): Promise<string[]> {
  const r = await post<{ entries: { qualified_name: string }[] }>(
    "/v1/code.outline",
    { org, namespace, path, kinds: REF_SYMBOL_KINDS },
    opts.signal,
  );
  return [...new Set(r.entries.map((e) => e.qualified_name))];
}

// ===== Categories =====

export interface Category {
  category_id: string;
  name: string;
  description: string;
  item_count: number;
}

export async function listCategories(id: Scope, opts: RequestOpts = {}): Promise<Category[]> {
  const r = await post<{ categories: Category[] }>("/v1/namespace.list_categories", scope(id), opts.signal);
  return r.categories;
}

/** `embedded: false` when the embedder failed: the category is stored, but category
 *  search cannot find it until it is registered again. `ifMatchSha256` is the guard:
 *  `absent` refuses a name that is registered, a hash refuses a description other than the
 *  one read, each with 409 `PRECONDITION_FAILED`. `written: false` when the category
 *  already held this description. A server that predates the guard names it in
 *  `ignored_args` and replaces the category. */
export async function registerCategory(
  id: Scope,
  name: string,
  description: string,
  ifMatchSha256?: string,
): Promise<{ category_id: string; embedded: boolean; written?: boolean; ignored_args?: string[] }> {
  return post("/v1/namespace.register_category", {
    ...scope(id),
    name,
    description,
    ...(ifMatchSha256 ? { if_match_sha256: ifMatchSha256 } : {}),
  });
}

/** Remove a category no memory is filed under, at the SHA-256 of the description read.
 *  `removed: false` when no live category has the name. A 409 `PRECONDITION_FAILED` says why
 *  it stays (`categoryKept`). */
export async function removeCategory(
  id: Scope,
  name: string,
  ifMatchSha256: string,
): Promise<{ removed: boolean; category_id: string }> {
  return post("/v1/namespace.remove_category", { ...scope(id), name, if_match_sha256: ifMatchSha256 });
}

/** Why a removal left the category in place, from its 409: memories are filed under it
 *  (`in_use`, with how many), or its description changed since it was read (`moved`). Null
 *  for any other failure. */
export function categoryKept(e: unknown): { in_use: number } | "moved" | null {
  if (!(e instanceof ApiError) || e.status !== 409) return null;
  if (e.detail.reason === "category_moved") return "moved";
  if (e.detail.reason !== "category_in_use") return null;
  return { in_use: typeof e.detail.item_count === "number" ? e.detail.item_count : 0 };
}

/** The formats a vocabulary file is written in. */
export type OntologyFileFormat = "yaml" | "json";

/** A vocabulary file as `namespace.export_ontology` answers it: the loom-ontology/1
 *  document, how many terms it holds and what it leaves out, code refs in repositories the
 *  caller cannot read (counted, never named) and terms this server cannot read
 *  (`kind/name`). */
export interface OntologyExport {
  document: string;
  format: OntologyFileFormat;
  terms: number;
  partial: { code_refs_hidden: number; unreadable: string[] };
}

/** POST /v1/namespace.export_ontology: the namespace's vocabulary as a file, with each
 *  term's meta when `withMeta`; a server without the op answers as for an absent op
 *  (`isOpAbsent`). */
export async function exportOntology(
  id: Scope,
  { format, withMeta }: { format: OntologyFileFormat; withMeta: boolean },
): Promise<OntologyExport> {
  return post("/v1/namespace.export_ontology", { ...scope(id), format, with_meta: withMeta });
}

/** What applying a file does to one term (`namespace.plan_ontology`'s rows). */
export type PlanAction =
  | "same"
  | "add"
  | "change"
  | "kept"
  | "conflict"
  | "retire"
  | "follow"
  | "hide"
  | "show"
  | "refused"
  | "untouched";

/** A field whose versions differ: in the base, in Loom, in the file and as written. */
export interface PlanField {
  field: string;
  base?: unknown;
  loom?: unknown;
  file?: unknown;
  result?: unknown;
  conflict?: boolean;
}

export interface PlanRow {
  kind: OntologyKind;
  name: string;
  action: PlanAction;
  /** Why a conflict is one: `changed_in_loom`, `both_added` or `changed_since_preview`. */
  cause?: string;
  by?: string;
  at?: string | null;
  fields?: PlanField[];
  consequence?: string;
  sha256: string;
  refusal?: { reason: string; field: string; text: string } | null;
  /** What writing the row as planned does to the count of accepted entity types. */
  type_delta?: number;
}

export interface TermRef {
  kind: OntologyKind;
  name: string;
}

/** A plan of a loom-ontology/1 file: one row per term, and what an apply sends to write
 *  exactly it (`expect`). */
export interface OntologyPlan {
  rows: PlanRow[];
  totals: Record<string, number>;
  plan_sha256: string;
  expect: { kind: OntologyKind; name: string; sha256: string }[];
  scope_mismatch?: string | null;
  first_types?: string | null;
  types_accepted?: number;
  offered_per_input?: number;
  /** The starter planned, as `name@version`; null for a document. */
  version?: string | null;
}

/** What an apply wrote: the plan it applied, the term rows stored, the refused terms
 *  `on_refusal: "skip"` left out, and the starter every stored row records as its source
 *  ("" for none, another source or several starters). */
export interface OntologyApplied extends OntologyPlan {
  applied: { written: number; skipped: TermRef[]; starter?: string };
}

/** What a plan or an apply of a file or a starter is sent: a document, or a starter as
 *  `name` or `name@version`. No `source` is sent from here: the file record is for a file a
 *  repository keeps, applied by its workflow or `loom ontology apply`. */
export interface PlanRequest {
  document?: string;
  format?: OntologyFileFormat;
  starter?: string;
  base?: string;
  mode?: "create_update" | "create_only";
  prune?: boolean;
  retarget?: boolean;
  takeFile?: TermRef[];
  keepLoom?: TermRef[];
  only?: TermRef[];
  keepSource?: boolean;
  onRefusal?: "stop" | "skip";
  status?: "accepted" | "pending";
}

function planBody(id: Scope, r: PlanRequest) {
  return {
    ...scope(id),
    ...(r.starter ? { starter: r.starter } : { document: r.document, format: r.format }),
    ...(r.base !== undefined ? { base: r.base } : {}),
    ...(r.mode ? { mode: r.mode } : {}),
    ...(r.prune ? { prune: true } : {}),
    ...(r.retarget ? { retarget: true } : {}),
    ...(r.takeFile?.length ? { take_file: r.takeFile } : {}),
    ...(r.keepLoom?.length ? { keep_loom: r.keepLoom } : {}),
    ...(r.only ? { only: r.only } : {}),
    ...(r.keepSource ? { keep_source: true } : {}),
    ...(r.onRefusal ? { on_refusal: r.onRefusal } : {}),
    ...(r.status ? { status: r.status } : {}),
  };
}

/** POST /v1/namespace.plan_ontology: what applying the file would change, term by term;
 *  writes nothing, so a viewer may call it. */
export async function planOntology(id: Scope, r: PlanRequest, opts: RequestOpts = {}): Promise<OntologyPlan> {
  return post("/v1/namespace.plan_ontology", planBody(id, r), opts.signal);
}

/** POST /v1/namespace.apply_ontology with the plan's `expect`, so it writes exactly what the
 *  plan previewed; a term changed since is a 422 `plan_refused` row `changed_since_preview`.
 *  With no `expect` it writes what the server plans now. `keepalive`: sent as the page goes,
 *  and allowed to finish after it. */
export async function applyOntology(
  id: Scope,
  r: PlanRequest,
  expect: OntologyPlan["expect"] | undefined,
  opts: { keepalive?: boolean } = {},
): Promise<OntologyApplied> {
  return post("/v1/namespace.apply_ontology", { ...planBody(id, r), expect }, undefined, opts);
}

/** A term of a starter vocabulary; `follow: "seed"` for a seed relation it puts in use for
 *  memory facts. */
export interface StarterTerm {
  kind: OntologyKind;
  name: string;
  description: string;
  aliases: string[];
  follow: "" | "seed";
}

/** One version of a starter vocabulary (`namespace.list_ontology_starters`), with Loom's
 *  words for it and the newest version Loom ships. */
export interface OntologyStarter {
  name: string;
  version: number;
  latest: number;
  title: string;
  summary: string;
  terms: StarterTerm[];
}

/** POST /v1/namespace.list_ontology_starters: the starter vocabularies a plan takes as
 *  `starter`; a server without the op answers as for an absent op (`isOpAbsent`). */
export async function listStarters(org: string, opts: RequestOpts = {}): Promise<OntologyStarter[]> {
  const answer = await post<{ starters: OntologyStarter[] }>(
    "/v1/namespace.list_ontology_starters",
    { org },
    opts.signal,
  );
  return answer.starters;
}
