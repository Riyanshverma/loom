// The Assistant page's reads: namespace.inventory, memory.inspect, knowledge.inspect,
// namespace.tune, namespace.worklist and namespace.findings_history. All six are VIEWER
// and read-only; namespace.tune's one draft that calls a model, entity types, is asked
// for only when an admin turns it on in the tune card. The types mirror their server
// models. Its writes are namespace.tune_apply (WRITER), sent from the tune card's
// dialog; namespace.register_ontology (ADMIN), an ontology draft's Accept or Reject; and
// namespace.apply_ontology (ADMIN, api/structure.ts), one per namespace for the rejects
// still held as the page goes (`heldRejects`): it keeps the entry of a name stored since
// the drafts were read, where the reject's register is refused.
import { post } from "../api";
import type { RequestOpts } from "../api";

type Scope = { org: string; namespace: string };

// ===== namespace.inventory (server/identity/api/models_inventory.py) =====

export type InventoryPlane = "memories" | "records" | "documents" | "runs" | "integrations";
export type InventoryPopulationName = "members" | "agents" | "authors" | "subjects";

export interface InventorySection {
  plane: InventoryPlane;
  /** null when the section was not counted; `reason` says why. */
  count: number | null;
  latest_at: string | null;
  complete: boolean;
  reason: string;
}

export interface InventoryPopulation {
  population: InventoryPopulationName;
  total: number | null;
  top: Array<{ name: string; rows: number }>;
  complete: boolean;
  reason: string;
}

export interface NamespaceInventory {
  scope: {
    org: string;
    namespace: string;
    read_scope: "namespace" | "own_user" | "own_session";
    user_id: string | null;
    session_id: string | null;
  };
  sections: InventorySection[];
  populations: InventoryPopulation[];
  capabilities: Array<{ name: "llm" | "embedder"; enabled: boolean }>;
  computed_at: string;
}

export async function namespaceInventory(scope: Scope, opts: RequestOpts = {}): Promise<NamespaceInventory> {
  return post<NamespaceInventory>(
    "/v1/namespace.inventory",
    { org: scope.org, namespace: scope.namespace },
    opts.signal,
  );
}

// ===== memory.inspect (server/memory/api/models_inspect.py) =====

export type InspectSubject = "user" | "agent" | "session";

export interface InspectCount {
  name: string;
  rows: number;
}

export interface InspectRow {
  memory_key: string;
  memory_id: string;
  version: number;
  /** Empty when no hash is served for the row (a high-sensitivity one, a large value). */
  content_sha256: string;
  memory_type: string;
  status: string;
  source_class: string;
  agent: string;
  user_id: string;
  session_id: string;
  actor: string;
  updated_at: string;
  sensitivity: string;
  versions: number;
  excerpt: string;
}

export interface InspectView {
  definition: string;
  /** The exact column, read scope and op the definition names in words. */
  refs?: string[];
  live_rows: number;
  by_type: InspectCount[];
  by_status: InspectCount[];
  by_source_class: InspectCount[];
  top_tags: InspectCount[];
  categories: InspectCount[];
  first_updated_at: string | null;
  last_updated_at: string | null;
  newest: InspectRow[];
  complete: boolean;
}

export interface MemoryInspection {
  org: string;
  namespace: string;
  subject: InspectSubject;
  id: string;
  computed_at: string;
  /** The rows the subject wrote (or that are filed under it). */
  own: InspectView;
  /** Every other live row of the namespace; `definition` says who reads them. */
  others: InspectView;
  activity: {
    window_seconds: number;
    calls: Array<{ operation: string; calls: number; succeeded: number }>;
    first_at: string | null;
    last_at: string | null;
    gap: string;
  };
  settings: {
    guide_revision: number;
    guide_summary: string;
    categories_registered: number;
    extraction_policy: string | null;
    extraction_policy_unavailable: string;
    extraction_instructions: string;
    /** The exact op and argument `extraction_instructions` names in words. */
    extraction_instructions_refs?: string[];
  };
  skipped: string[];
}

export async function inspectMemories(
  scope: Scope,
  subject: InspectSubject,
  id: string,
  opts: RequestOpts = {},
): Promise<MemoryInspection> {
  return post<MemoryInspection>(
    "/v1/memory.inspect",
    { org: scope.org, namespace: scope.namespace, subject, id },
    opts.signal,
  );
}

// ===== namespace.tune (server/identity/api/models_namespace_tune.py) =====

export type TuneTarget =
  | "extraction_instructions.request"
  | "namespace.category"
  | "namespace.guide"
  | "namespace.ontology"
  | "settings.knowledge_chunking"
  | "settings.document_extractors_json";

/** A cited row (server/identity/api/models_findings.py::FindingEvidence). */
export interface TuneEvidenceRef {
  memory_key: string;
  memory_id: string;
  version: number;
  /** Empty when no hash is served for the row (a high-sensitivity one). */
  content_sha256: string;
  agent: string;
  user_id: string;
  session_id: string;
  memory_type: string;
  source_class: string;
  updated_at: string;
}

export interface TuneProposal {
  id: string;
  target: TuneTarget;
  scope: string;
  title: string;
  rationale: string;
  current: string;
  current_revision: number | null;
  proposed: string;
  evidence: {
    finding_codes: string[];
    supporting_count: number;
    supporting: TuneEvidenceRef[];
    /** Rows the change must keep working for: for extraction instructions at least this
     *  many rows the drafted checks did not flag, for a category the tagged rows another
     *  category already holds; for a chunking draft the sampled documents it does not flag,
     *  for an extractor route the documents of its formats extracted whole; null when not
     *  read, or for a guide. */
    counter_count: number | null;
    /** For a document draft, the source_uri of documents or sources that show the problem,
     *  at most the sample limit; `supporting_count` counts them all. */
    documents?: string[];
    /** For an entity type drafted from code, the definitions that name it, which its code
     *  refs point at; `supporting_count` counts them. Absent from a server a release behind. */
    code_symbols?: TuneCodeSymbol[];
    /** The drafted name is a common word: a prompt names it to agents only as code. */
    code_only?: boolean;
  };
  affected_agents: string[];
  /** null when the namespace's writers were not read: their read failed, or `sources` is code alone. */
  affected_agents_total: number | null;
  effect: "future";
  historical: string;
  apply: TuneApply;
  /** Further writes the change needs, in order after `apply`. */
  apply_also?: TuneApply[];
  /** For an ontology draft, the write that declines it: the name registered as tombstoned,
   *  which no later draft proposes again; absent or null for other drafts. */
  reject?: TuneApply | null;
  /** The deterministic before/after a chunking draft rests on; null for other drafts. */
  preview?: { before: ChunkStats; after: ChunkStats } | null;
  limits: string;
  /** Each exact name the text says in words (an op, setting, command, code or field). */
  refs?: string[];
}

/** One definition an entity type drafted from code names (server: TuneCodeSymbol). */
export interface TuneCodeSymbol {
  /** The repository, as owner/name. */
  repo: string;
  path: string;
  qualified_name: string;
  kind: string;
  /** The definitions outside tests that use it. */
  uses: number;
}

/** Why drafting from code drafted nothing, or less (server: TuneCodeSkip). */
export interface TuneCodeSkip {
  reason: "rollout_incomplete" | "no_repository" | "repository_unknown" | "not_indexed" | "all_taken" | "none_qualify";
  /** The repository the cause names; "" when none. */
  repo: string;
}

/** Where namespace.tune drafts from: the namespace's memories, and the domain types in the
 *  code index of its repositories. */
export type TuneSource = "memories" | "code";

/** The ordinary write that would apply a proposal (server: TuneApply). */
export interface TuneApply {
  /** A Loom op; for `via` admin_route the admin endpoint (`settings.set` is
   *  POST /v1/admin/settings.set); for `environment` the variable. */
  op: string;
  /** Absent from a server a release behind, which drafts only ops. */
  via?: "op" | "admin_route" | "environment";
  args: Record<string, unknown>;
  /** False when `args` is not the whole call: for the extraction-instructions draft each
   *  writer merges it into its own memory.set_from_messages requests; for an extractor
   *  route each placeholder is filled in with the URL its setting names. */
  args_complete: boolean;
  required_role: string;
  guard: string;
}

/** A document sample's content class cut at one window and stride share, in the
 *  embedder's tokens (server: ChunkStats). */
export interface ChunkStats {
  /** The class, window and stride share are absent from a server a release behind. */
  content_class?: string;
  window_tokens?: number;
  stride_share?: number;
  chunks: number;
  min_chars: number;
  median_chars: number;
  p90_chars: number;
  max_chars: number;
  sections: number;
  sections_cut: number;
  max_input_tokens: number;
}

/** The namespace's documents read and classed in process, those of the class with the
 *  most re-chunked at its current window (server: ChunkingSample): no model, nothing
 *  written, no text returned. `current` measures that class; `classes` counts the sampled
 *  documents of each. */
export interface ChunkingSample {
  cap: number;
  population: number | null;
  documents: number;
  unread: number;
  load_cap: number;
  embedder_model: string;
  input_token_limit?: number | null;
  /** Absent from a server a release behind. */
  classes?: Record<string, number>;
  current: ChunkStats;
}

export interface NamespaceTune {
  org: string;
  namespace: string;
  computed_at: string;
  proposals: TuneProposal[];
  guide_revision: number | null;
  categories_registered: number | null;
  extraction_policy: string | null;
  extraction_policy_unavailable: string;
  /** null when the namespace has no live document or the sample could not be read;
   *  absent from a server a release behind. */
  chunking?: ChunkingSample | null;
  skipped: string[];
  /** Each cause of drafting nothing, or less, from code; absent from a server a release behind. */
  code_skipped?: TuneCodeSkip[];
  model_used: boolean;
  /** The inputs the server did not read: `sources` from a server that drafts from memories only. */
  ignored_args?: string[];
}

/** The inputs the tune card reads its drafts with. `applyTune` sends the same object, so the
 *  server computes again the drafts the person saw; the card has no control that changes
 *  them. Its entity type control changes only the ontology drafts, which apply never
 *  computes: each is decided with its own write. */
export const TUNE_INPUTS = { min_rows: 5, max_category_proposals: 5 } as const;

/** `draftEntityTypes` also drafts entity types: one model call, for an admin of the
 *  namespace, under its spend cap. `sources`, sent only when given, says where the drafts
 *  come from; the server's default is the memories alone. */
export async function tuneNamespace(
  scope: Scope,
  opts: RequestOpts & { draftEntityTypes?: boolean; sources?: TuneSource[] } = {},
): Promise<NamespaceTune> {
  return post<NamespaceTune>(
    "/v1/namespace.tune",
    {
      org: scope.org,
      namespace: scope.namespace,
      ...TUNE_INPUTS,
      ...(opts.draftEntityTypes ? { draft_entity_types: true } : {}),
      ...(opts.sources ? { sources: opts.sources } : {}),
    },
    opts.signal,
  );
}

/** An ontology draft's own write, its `apply` (accepted) or its `reject` (tombstoned), sent
 *  as namespace.tune drafted it to POST /v1/namespace.register_ontology, an admin's op.
 *  Both carry `if_match_sha256: "absent"`: once the namespace stores an entry of the drafted
 *  kind and name the write is refused with 409 (`termMoved`), and a server a release behind
 *  stores it without the check and names `if_match_sha256` in `ignored_args`. The rejects
 *  held as the page goes are sent as one `namespace.apply_ontology` instead (`heldRejects`). */
export async function decideOntologyDraft(write: TuneApply): Promise<{ registered: boolean; ignored_args?: string[] }> {
  return post("/v1/namespace.register_ontology", write.args);
}

// ===== namespace.tune_apply (server/identity/api/models_namespace_tune.py) =====

export type TuneApplyStatus = "applied" | "noop" | "refused" | "not_proposed" | "not_applicable" | "failed";

/** What happened to one selected draft (server: TuneApplyResult). */
export interface TuneApplyResult {
  id: string;
  target: TuneTarget;
  status: TuneApplyStatus;
  code: string;
  /** What happened in words, or "". It holds no guide text and no category description. */
  detail: string;
  revision: number | null;
  /** For an applied guide draft, the guarded write that puts the guide back: its
   *  `expected_revision` is the revision the draft wrote. */
  undo: { op: string; restore_revision: number; expected_revision: number } | null;
  /** For an applied category draft, the guarded removal that takes it back, sent with the
   *  draft's name; absent from a server that does not answer it. */
  undo_category?: { op: string; if_match_sha256: string } | null;
}

/** Apply the drafts a person selected, each named by its id: the body carries no value and
 *  no argument, and the server writes only a draft it still proposes. One result per
 *  proposal, in the order sent. A call sent again with the same `idempotencyKey` answers
 *  what the first one did. */
export async function applyTune(
  scope: Scope,
  proposals: ReadonlyArray<Pick<TuneProposal, "target" | "id" | "current_revision">>,
  idempotencyKey: string,
): Promise<{ results: TuneApplyResult[] }> {
  return post(
    "/v1/namespace.tune_apply",
    {
      org: scope.org,
      namespace: scope.namespace,
      proposals: proposals.map((p) => ({ target: p.target, id: p.id, current_revision: p.current_revision })),
      ...TUNE_INPUTS,
    },
    undefined,
    { idempotencyKey },
  );
}

// ===== namespace.worklist (server/identity/api/models_worklist.py) =====

export interface WorklistKind {
  /** `conflict`, `stale_verification`, `review`, `proposal`, or a kind added later. */
  kind: string;
  /** Everything of the kind that waits, listed or not. */
  total: number;
  truncated: boolean;
  reason: string;
  settle_op: string;
  settle_role: string;
  /** The lowest role that may list the kind. */
  listing_role?: string;
  /** True when the kind's read stopped at a scan cap: `total` is a floor. */
  capped?: boolean;
}

/** One waiting row under one kind; a key with several live copies lists each copy. */
export interface WorklistItem {
  kind: string;
  memory_key: string;
  memory_id: string;
  version: number;
  agent: string;
  user_id: string;
  session_id: string;
  source_class: string;
  sensitivity: string;
  updated_at: string;
  /** Retrieval reads over the window that returned any live copy of the row's key; the
   *  copies of a key share the count. */
  served_count: number;
  served_agents: number;
  last_served_at: string | null;
  /** The row's own all-time totals, not its key's. */
  used_count: number;
  harm_count: number;
  /** `human:<subject>` or `process:<subject>`; empty when nobody verified the row. */
  verified_by: string;
  verified_at: string | null;
  /** What the kind found on the row: `source_changed` or `source_gone` for changed
   *  evidence, empty for every other kind, absent from a server a release behind. */
  state?: string;
  /** The steward named for the row's key, the account that should act and what keeps the
   *  steward from acting: empty for none, null when the stewards could not be read, absent
   *  from a server a release behind. */
  steward?: string | null;
  responsible?: string | null;
  steward_problem?: string | null;
  /** The distinct runs the key was served to over the window; null unless the answer's
   *  `runs_evidence` is `recorded`, as the four below are. */
  runs?: number | null;
  /** The newest of those runs whose run rows were looked for. */
  runs_examined?: number | null;
  /** The examined runs stored in this namespace, which the three grades sum to. */
  runs_readable?: number | null;
  grades?: { pass: number; fail: number; ungraded: number } | null;
  /** True when fewer runs were examined than the key was served to. */
  runs_sampled?: boolean | null;
}

/** One waiting thing that is not a memory row. It carries no value or text of the thing it
 *  names, and no count but an entity kind's open suggestions. */
export interface WorklistEntry {
  kind: string;
  /** What waits: `memory`, `document`, `definition`, `skill`, `suite`, `report`,
   *  `correction`, or a target added later. */
  target_kind: string;
  target_key: string;
  /** `-` when the target has no agent. */
  agent: string;
  /** The id the settling operation takes; empty when the target's key is the address. */
  ref: string;
  revision: number | null;
  /** The kind's own state word. */
  state: string;
  /** The short name a list shows. */
  label: string;
  waiting_since: string;
  /** As on an item, for a target that is a memory or a document; empty for any other. */
  steward?: string | null;
  responsible?: string | null;
  steward_problem?: string | null;
  /** Under `upstream_changed`, the changed upstream the row rests on and the link's
   *  relation: one row resting on two upstreams, or on one by two relations, is two
   *  entries with one `ref`. Absent under every other kind. */
  upstream?: { key: string; relation: string };
  /** Under `entity_suggestion`, the entity kind's open suggestions. Absent under every other
   *  kind. */
  open_count?: number;
}

/** A kind that was not read for the caller. It has no total: nothing here says whether
 *  anything of the kind waits. */
export interface WorklistNotListed {
  kind: string;
  /** `role`: the kind's listing role is above the caller's. `unavailable`: its read failed. */
  cause: string;
  listing_role: string;
  /** The error code of the failed read; empty when the cause is the role. */
  code: string;
}

export interface NamespaceWorklist {
  org: string;
  namespace: string;
  computed_at: string;
  window_days: number;
  /** One per kind read for the caller, in a fixed order, with a total of 0 when nothing
   *  waits. */
  kinds: WorklistKind[];
  items: WorklistItem[];
  /** The listed things that are not memory rows, kinds in the order of `kinds`. A server a
   *  release behind sends none of the next three. */
  entries?: WorklistEntry[];
  /** The kinds that were not read for the caller, in the fixed order. */
  not_listed?: WorklistNotListed[];
  unknown_kinds?: string[];
  /** False when the namespace recorded no served read in the window: every count is 0 and
   *  the order is by last write. */
  served_recorded: boolean;
  served_covers: string;
  /** Every served read the namespace recorded in the window, of any key. A server a
   *  release behind sends none of the fields below. */
  served_total?: number | null;
  /** Whether the items' run numbers could be read: `recorded`, `not_recorded` or
   *  `unavailable`. */
  runs_evidence?: string | null;
  /** What a grade on an item says and which runs were graded. */
  graded_covers?: string;
  /** The namespace's fallback steward and what keeps it from acting: empty for none, null
   *  when the stewards could not be read. */
  fallback_steward?: string | null;
  fallback_problem?: string | null;
  /** What the answer left out, one note each; absent when nothing was noted. */
  degraded?: string[];
}

/** The largest `limit` the op takes: what listing a kind in full asks for. */
export const WORKLIST_MAX_LIMIT = 100;

/** Served reads over the op's 30 days. With neither option the op's defaults apply: 10 rows
 *  of each kind. `limit` is the rows of each listed kind, and `kinds` names the kinds whose
 *  rows are listed; every kind is counted either way. */
export async function namespaceWorklist(
  scope: Scope,
  opts: RequestOpts & { limit?: number; kinds?: string[] } = {},
): Promise<NamespaceWorklist> {
  return post<NamespaceWorklist>(
    "/v1/namespace.worklist",
    {
      org: scope.org,
      namespace: scope.namespace,
      ...(opts.limit === undefined ? {} : { limit: opts.limit }),
      ...(opts.kinds === undefined ? {} : { kinds: opts.kinds }),
    },
    opts.signal,
  );
}

// ===== namespace.findings_history (server/identity/api/models_findings_history.py) =====

/** One code the answered days counted. */
export interface StoredFindingCode {
  /** `<source>.<code>`: the key every list and map of the answer names it by. */
  key: string;
  /** `audit`, `validate` or `worklist`. */
  source: string;
  code: string;
  /** Empty for a worklist kind. */
  severity: string;
  /** The server's sentence for the code; empty for a code it does not know. */
  meaning: string;
  rule_version: number;
}

/** One stored day: the counts of the newest pass that started on it. */
export interface StoredFindingDay {
  /** The UTC date, `YYYY-MM-DD`. */
  day: string;
  computed_at: string;
  /** False when the pass skipped a rule or a report. */
  complete: boolean;
  /** Each key counted above zero. A key of `codes` that is neither here nor in `not_run`
   *  counted zero on this day. */
  counts: Record<string, number>;
  /** The keys whose rule did not run on this day: not counted. */
  not_run: string[];
  rules_skipped: string[];
  /** The keys counted higher than on the previous stored day, under the same rule version. */
  rose: string[];
  /** The keys counted on this day and the previous stored day under different rule versions. */
  rule_changed: string[];
}

export interface NamespaceFindingsHistory {
  org: string;
  namespace: string;
  window_days: number;
  /** Whether a count is stored from now on; it says nothing about the days already stored. */
  scheduled: boolean;
  cadence_seconds: number;
  codes: StoredFindingCode[];
  /** The stored days of the window, newest first; a day with no stored count is absent. */
  days: StoredFindingDay[];
  /** The stored keys of worklist kinds whose count the caller is not shown: named, with no count. */
  not_shown: string[];
}

/** The windows the audit card offers for the stored counts, in days, and the op's default. */
export const FINDINGS_HISTORY_WINDOWS = [30, 90] as const;
export const FINDINGS_HISTORY_DEFAULT_DAYS = 30;

/** The stored counts of the `days` that end today; with none given, the op's default window. */
export async function namespaceFindingsHistory(
  scope: Scope,
  opts: RequestOpts & { days?: number } = {},
): Promise<NamespaceFindingsHistory> {
  return post<NamespaceFindingsHistory>(
    "/v1/namespace.findings_history",
    { org: scope.org, namespace: scope.namespace, ...(opts.days === undefined ? {} : { days: opts.days }) },
    opts.signal,
  );
}

// ===== knowledge.inspect (server/knowledge/api/models_inspect.py) =====

export type FindingKind = "contract_violation" | "usage_heuristic" | "system_state";

export interface DocumentCount {
  name: string;
  live: number;
  deleted: number;
}

export interface DocumentChunks {
  live: number;
  searchable: number;
  unembedded: number;
  other_model: number;
  versions: number;
  min_chars: number;
  median_chars: number;
  max_chars: number;
  models: string[];
}

export interface DecisionStage {
  total: number;
  /** A person's confirmation at the current content. */
  confirmed: number;
  /** Pinned, with no person's confirmation; absent from a server a release behind. */
  pinned?: number;
  /** The rest: confirmed + pinned + unconfirmed = total. */
  unconfirmed: number;
  /** Of the unconfirmed, those a service account checked; absent from a server a release
   *  behind. */
  process_checked?: number;
  source_changed: number;
  outcome_known: number;
}

export interface DocumentDecisions {
  decided: DecisionStage;
  proposed: DecisionStage;
}

export interface ExtractionCoverage {
  unit: string;
  total: number;
  extracted: number;
  failed: number;
  lost: string[];
  complete: boolean;
}

export interface IngestJob {
  ingestion_id: string;
  state: string;
  stage: string;
  attempts: number;
  error_code: string;
  failure_class: string;
  queued_at: string;
  updated_at: string;
  ended_at: string | null;
  next_attempt_at: string | null;
  stalled: boolean;
}

export interface SourceJobs {
  source_uri: string;
  jobs: number;
  open_jobs: number;
  open_ingestion_id: string;
  latest: IngestJob;
  current: IngestJob;
  replaced: boolean;
}

export interface InspectDocument {
  source_uri: string;
  title: string;
  format: string;
  source_scheme: string;
  version: number;
  revision: number;
  ingestion_id: string;
  ingested_at: string;
  /** null when the read failed: not none. */
  retired_versions: number | null;
  chunks: DocumentChunks | null;
  decisions: DocumentDecisions | null;
  /** null for a text write, which no extractor read. */
  extraction: ExtractionCoverage | null;
  jobs: SourceJobs | null;
}

interface FindingFields {
  code: string;
  kind: FindingKind;
  severity: "info" | "warning";
  rule_version: number;
  source_op: string;
  count: number;
  share: number;
  population: number | null;
  sample_limit: number;
  samples: string[];
  samples_complete: boolean;
  detail: string;
  remedy: string;
  /** Each exact name the text says in words (an op, setting, command, code or field). */
  refs?: string[];
  exceptions: string;
  uncertainty: string;
}

/** One place a document-check finding names: a document and a section of it. */
export interface FindingSection {
  source_uri: string;
  /** The section's address; "(preamble)" above the first heading, "" the whole document. */
  section: string;
  /** What is wrong there, in one line. */
  detail: string;
  /** The link's 1-based line; 0 when the finding has none. */
  line: number;
  /** near_duplicate_sections: the group of near-identical sections, from 1; absent or 0 otherwise. */
  group?: number;
  /** near_duplicate_sections: the group's text is in 5 or more documents, listed once and not counted. */
  boilerplate?: boolean;
}

/** One repository and kind whose marks were mostly confirmed rather than fixed. */
export interface LowPrecision {
  repo: string;
  dimension: "channel" | "change_kind";
  value: string;
  /** Closes by a text or anchor change over those and confirms, 0 to 1. */
  precision: number;
  closed: number;
  remedy: string;
}

export interface DocumentFinding extends FindingFields {
  ingested: number;
  ingested_samples: string[];
  /** The document check's places, in order; absent from a server without the check. */
  sections?: FindingSection[];
  /** Pass with `finding` as `sample_cursor` for the next places; null when none remain. */
  next_sample_cursor?: string | null;
  repositories?: LowPrecision[];
}

/** The live anchors of one state and channel. */
export interface AnchorStateCount {
  state: string;
  channel: string;
  anchors: number;
  /** Of them, the ones that track code. */
  tracking: number;
}

/** The namespace's anchors and open marks; a count is null when its read failed. */
export interface AnchorTotals {
  anchored_documents: number | null;
  anchors: AnchorStateCount[];
  open_marks: number | null;
  /** By cause and state ("code.changed": 3). */
  open_marks_by_state: Record<string, number>;
}

export interface IngestFinding extends FindingFields {
  ingestion_ids: string[];
  without_document: number;
}

export interface MemoryFindingRef {
  code: string;
  kind: string;
  severity: string;
  rule_version: number;
  source_op: string;
  count: number;
  share: number;
  detail: string;
  remedy: string;
}

/** A namespace's postings, the stored term counts of each chunk: how far the worker that
 *  fills them is. `none`: the worker has not looked at the namespace yet. A search ranks
 *  the namespace from them once they are complete, and from chunk text until then. */
export interface PostingsState {
  state: "none" | "filling" | "complete";
  /** Chunk rows of the postings, one a chunk that holds postings, of the versions not retired. */
  chunk_rows: number;
  /** Chunks search ranks: live, with text and a vector under the server's embedding model. */
  rankable_chunks: number;
  checked_at: string | null;
  filled_by_last_check: number;
  orphans_found_by_last_check: number;
  /** Set until the worker deletes the postings for a requested reset. */
  reset_requested_at: string | null;
}

/** Decisions the cascade handled after their documents were removed. */
export interface CascadeCounts {
  retired: number;
  deleted: number;
  kept: number;
}

/** A section the server could not read is null (or empty) and named in `skipped`. */
export interface KnowledgeInspection {
  org: string;
  namespace: string;
  computed_at: string;
  documents: {
    live: number | null;
    deleted: number | null;
    newest_ingested_at: string | null;
    by_format: DocumentCount[];
    by_source_scheme: DocumentCount[];
    earlier_revisions: number | null;
    unnumbered: number | null;
    retired_versions: number | null;
  };
  chunks: {
    embedder_model: string;
    live: number | null;
    searchable: number | null;
    unembedded: number | null;
    by_model: Array<{ model: string; live: number; embedded: number }>;
  };
  /** Absent from a replica that does not report it during a rolling upgrade. */
  postings?: PostingsState | null;
  /** `refs`: the exact field, citation format, command, op and tag the definition names. */
  decisions: { definition: string; refs?: string[]; all_documents: DocumentDecisions | null };
  listed: InspectDocument[];
  listed_complete: boolean;
  findings: DocumentFinding[];
  coverage: { rules_run: string[]; rules_skipped: string[]; complete: boolean };
  ingestions: {
    sources: number | null;
    without_document: number | null;
    replaced: number | null;
    pending: number | null;
    processing: number | null;
    stalled: number | null;
    ready: number | null;
    partial: number | null;
    failed: number | null;
    cancelled: number | null;
    oldest_open_queued_at: string | null;
    worker_enabled: boolean;
    extractor_configured: boolean | null;
    without_document_listed: SourceJobs[];
  };
  extraction: { documents: number | null; incomplete: number | null; lost: DocumentCount[] };
  ingest_findings: IngestFinding[];
  memory_findings: MemoryFindingRef[];
  /** Absent from a server that does not report anchors. */
  anchors?: AnchorTotals;
  /** The decisions the cascade retired, deleted for good and kept after their document was
   *  removed; null when unread, absent from a server a release behind. */
  cascade?: CascadeCounts | null;
  skipped: string[];
  /** Inputs this server does not know (a release behind), named rather than refused. */
  ignored_args?: string[];
}

export async function inspectKnowledge(scope: Scope, opts: RequestOpts = {}): Promise<KnowledgeInspection> {
  return post<KnowledgeInspection>(
    "/v1/knowledge.inspect",
    { org: scope.org, namespace: scope.namespace },
    opts.signal,
  );
}
