// The API client is split by plane behind the `api.ts` barrel, so a view's client rides
// in that view's chunk and the shell evaluates only the functions it calls. Importers
// still import from `api.ts`.
import { post } from "../api";
import type { BudgetStatus, ClaimReleaseResponse, ConnectedAgentRow, Identity, RequestOpts } from "../api";
import type { PersonAlias } from "./aliases";
import type { DocumentReview, DocumentRulesOut, NextCall } from "./knowledge";

/** One row of the coding agent's own spend (`server/insights/api/models_cost.py`). */
export interface AgentSpendRow {
  model: string | null;
  turns: number;
  sessions: number;
  cost_usd: number;
  unpriced_turns: number;
}

export interface AgentSpendSummary {
  rows: AgentSpendRow[];
  total_cost_usd: number;
  total_turns: number;
  unpriced_turns: number;
}

/** POST /v1/cost.agent_summary: what the coding agents spent themselves, by model, over
 *  the last `days` (cost.summary prices what Loom spends upstream). */
export async function getAgentSpend(
  id: Pick<Identity, "org" | "namespace">,
  days: number,
  opts: RequestOpts = {},
): Promise<AgentSpendSummary> {
  return post(
    "/v1/cost.agent_summary",
    { org: id.org, namespace: id.namespace, ...lastDays(days), group_by: ["model"] },
    opts.signal,
  );
}

/** The last `days` days, today included, as the inclusive UTC dates the cost ops take. */
export function lastDays(days: number): { from_date: string; to_date: string } {
  const day = (d: Date) => d.toISOString().slice(0, 10);
  const today = new Date();
  return { from_date: day(new Date(today.getTime() - (days - 1) * 86_400_000)), to_date: day(today) };
}

// ===== Namespace usage audit =====

export type NamespaceAuditSeverity = "info" | "warning" | "critical";

/** Mirrors `server/identity/api/models.py::NamespaceAuditSummary`. */
export interface NamespaceAuditSummary {
  live_rows: number;
  live_bytes: number;
  // Bytes of content_excerpt the embedding rows carry.
  excerpt_bytes: number;
  version_rows: number;
  version_bytes: number;
  // Searchable-type embedding rows the worker gave up on with an error of their own (a row
  // still retrying, or a held or unbilled model call, is the deployment's: index_backlog).
  unembedded_rows: number;
  // Ledger counts over `window_seconds`.
  gets: number;
  searches: number;
  sets: number;
  // (gets - typed_gets) / max(searches, 1): the object-store gauge, procedure reads left out.
  get_search_ratio: number;
  // Dashboard and assistant calls in the window, left out of the counts above.
  inspector_calls: number;
  // Exact-key reads of procedures, counted in `gets` and left out of the ratio.
  // Absent from a server one release older, like the two below.
  typed_gets?: number;
  // Live rows created in the window (not copied in), and the ledger's calls for the
  // namespace in it, leaving out reports on it, inspector calls that change nothing and
  // a worker's own rows.
  written_in_window?: number;
  ledger_calls?: number;
}

/** Mirrors `NamespaceAuditFinding`. `samples` carry keys and counts only —
 *  never a value; a sampled query is its redacted shape. */
export interface NamespaceAuditFinding {
  code: string;
  severity: NamespaceAuditSeverity;
  count: number;
  // 0..1 of the population the check looked at.
  share: number;
  bytes: number;
  samples: Array<Record<string, unknown>>;
  detail: string;
  remedy: string;
  // A broken stored invariant, a pattern that may still be a legitimate design, or the
  // deployment's own state rather than anything the writer did.
  // Absent from a server one release older, like every field below it.
  kind?: "contract_violation" | "usage_heuristic" | "system_state";
  rule_version?: number;
  source_op?: string;
  // Null for a rule that reads current state rather than the ledger window.
  window_seconds?: number | null;
  population?: number | null;
  sample_limit?: number;
  // False when the cap cut the samples or they cannot name every match (hot keys
  // against all gets).
  samples_complete?: boolean;
  // The live revision of each row the samples name: identifiers only, never a value.
  evidence?: Array<{
    memory_key: string;
    memory_id: string;
    version: number;
    content_sha256: string;
    agent: string;
    user_id: string;
    session_id: string;
    memory_type: string;
    source_class: string;
    updated_at: string;
  }>;
  exceptions?: string;
  uncertainty?: string;
}

/** Mirrors `NamespaceAuditOutput`. */
export interface NamespaceAuditResult {
  org: string;
  namespace: string;
  computed_at: string;
  window_seconds: number;
  summary: NamespaceAuditSummary;
  findings: NamespaceAuditFinding[];
  // Rules that could not run (checks, summary reads, the evidence read), as "name: reason".
  skipped: string[];
  // The rules that ran and were skipped; absent from a server one release older.
  coverage?: { rules_run: string[]; rules_skipped: string[]; complete: boolean };
  // No critical finding.
  healthy: boolean;
  criticals: number;
  warnings: number;
  infos: number;
}

/** POST /v1/namespace.audit — read-only; ~14 reads, budget 3 s, so it runs
 * on a click and never on mount. */
export async function auditNamespace(
  scope: { org: string; namespace: string },
  opts: { windowSeconds?: number; sampleLimit?: number } & RequestOpts = {},
): Promise<NamespaceAuditResult> {
  return post<NamespaceAuditResult>(
    "/v1/namespace.audit",
    {
      org: scope.org,
      namespace: scope.namespace,
      ...(opts.windowSeconds ? { window_seconds: opts.windowSeconds } : {}),
      ...(opts.sampleLimit != null ? { sample_limit: opts.sampleLimit } : {}),
    },
    opts.signal,
  );
}

// ===== Mentor =====

export type MentorSeverity = "critical" | "warning" | "info";

export interface MentorHint {
  code: string;
  severity: MentorSeverity;
  text: string;
  ops: string[];
  // The counts the rule fired on — checkable, never a value. For a hint about one key or
  // one key prefix, also the name `mentor.brief` read from the request ledger for this
  // brief; for `tracker_unused`, also the names of the org's tracker sources.
  evidence: Record<string, unknown>;
  // The plane of the first of the hint's ops that has one (a `planes` name); null or absent
  // (a server a release behind) when none does.
  plane?: string | null;
}

export interface MentorPlane {
  plane: string;
  calls: number;
  // The plane exists for this namespace; null when the mentor could not tell.
  available: boolean | null;
  when: string;
  // The mentor has a rule for this plane; others are listed, never "unused".
  mentored: boolean;
}

export interface MentorAdoption {
  code: string;
  shown_sessions: number;
  followed_sessions: number;
}

export interface MentorBriefResult {
  org: string;
  namespace: string;
  agent: string;
  window_seconds: number;
  computed_at: string;
  sessions: number;
  usage: Record<string, number>;
  planes: MentorPlane[];
  hints: MentorHint[];
  adoption: MentorAdoption[];
  // The namespace's writers in the window, most active first; `agent_defaulted`
  // says the brief picked the first because the caller had no agent name.
  agents: string[];
  agent_defaulted: boolean;
  skipped: string[];
  // No warning or critical hint.
  healthy: boolean;
}

/** The store's advice to one agent, with the evidence (`mentor.brief`). An
 *  empty `agent` means the caller's own. */
export async function mentorBrief(
  scope: { org: string; namespace: string },
  opts: { agent?: string; windowSeconds?: number } & RequestOpts = {},
): Promise<MentorBriefResult> {
  return post<MentorBriefResult>(
    "/v1/mentor.brief",
    {
      org: scope.org,
      namespace: scope.namespace,
      ...(opts.agent ? { agent: opts.agent } : {}),
      ...(opts.windowSeconds ? { window_seconds: opts.windowSeconds } : {}),
    },
    opts.signal,
  );
}

// ===== Consolidations =====

export type ConsolidationStatus = "written" | "skipped" | "failed";

export interface ConsolidationRunRow {
  run_id: string;
  memory_type: string;
  /** The memories the run deleted, in no order that matches `source_memory_keys`; empty on
   *  a failed or skipped run. */
  source_memory_ids: string[];
  /** The original memory_keys that were merged. */
  source_memory_keys: string[];
  cluster_size: number;
  cluster_cohesion: number;
  output_memory_key: string;
  /** `00000000-0000-0000-0000-000000000000` when the run wrote no summary. */
  output_memory_id: string;
  llm_provider: string;
  llm_model: string;
  tokens_in: number;
  tokens_out: number;
  duration_ms: number;
  status: ConsolidationStatus;
  failure_reason: string;
  ran_at: string;
}

// ===== Namespace flags =====

/** A namespace's rule for proposals. In either mode the two thresholds mark a proposal
 *  ready to accept and `reject_after_fails` failed graded runs mark it ready to reject,
 *  which is checked first (0 never marks one). Under `auto` that count also rejects the
 *  proposal. No mode accepts one. */
export interface ProposalPolicy {
  mode: "manual" | "auto";
  min_passes: number;
  max_fails: number;
  reject_after_fails: number;
}

/** The curator modes `namespace.register` takes. */
export type CuratorMode = "off" | "findings" | "assist";

export interface NamespaceInfo {
  namespace: string;
  owner_email: string;
  description: string;
  tags: string[];
  active: boolean;
  conversation_logging_enabled?: boolean;
  /** Whether the namespace is the caller's own, where a writer sets its Record
   *  conversations switch. A server that does not answer it sends no field. */
  own?: boolean;
  /** The caller may change the settings as the owner a first write named, until someone
   *  else joins. Absent from a server a release behind. */
  completes_registration?: boolean;
  /** null/undefined = inherit the server default; false = this namespace declined
   *  to have its prompt/completion text captured. */
  capture_generation_io?: boolean | null;
  /** true and false force the extraction coverage sweep on and off; null/undefined leaves
   *  it to each ingest's density. */
  coverage_sweep?: boolean | null;
  /** false: session captures here record no user correction; true or null/undefined: they
   *  do while the server's setting is on. */
  user_corrections?: boolean | null;
  /** What the daily clean-up expires here; "" is off. A server a release behind sends no
   *  field. */
  clean_up_auto?: CleanUpAuto;
  /** The defaults (manual, 2 passed, 0 failed, never rejects) when none is stored. */
  proposal_policy?: ProposalPolicy;
  /** Whether the curator's scheduled pass reads the namespace: `off` when never set, else
   *  the stored word, which can be a mode a newer server stored. */
  curator_mode?: string | null;
  /** Whether new shared memory from a writer who is not a person waits for one: `off` when
   *  never set, else the stored word, which reads as on and can be one a newer server
   *  stored. A server that does not serve the rule sends no field. */
  review_policy?: string | null;
  /** Whether new shared memories from writers and agents wait for an admin. */
  writer_proposals?: string | null;
  writer_proposals_ready?: boolean;
  writer_proposals_exempt?: boolean;
  /** Whether only a person may change a memory a person pinned or verified: `off` when never
   *  set, else the stored word (`people`), which can be one a newer server stored. A server
   *  that does not serve the rule sends no field. */
  memory_protection?: string | null;
  /** Whether every server keeps the rule, which a turn-on waits for. Absent from a server a
   *  release behind. */
  memory_protection_ready?: boolean;
  /** What reads make of a memory whose linked code changed or is gone: `retire_removed`, which
   *  a missing value means too, `flag` or `revise`. */
  code_change_policy?: string | null;
  /** How many memories `memory_protection` covers; null when they were not counted. */
  protected_counts?: ProtectedCounts | null;
  daily_cost_cap_usd?: number;
  daily_user_cost_cap_usd?: number;
  budget_alert_inbox?: string;
  /** The task inbox the weekly reminder is posted to; "" when none is named. A server that
   *  does not serve the setting sends no field. */
  reminder_inbox?: string;
  consolidation_enabled: boolean;
  conflict_threshold: number | null;
  captured_conflict_policy?: "manual_review" | "resolver_update";
  captured_conflict_confidence?: number;
  visibility?: "private" | "public";
  requires_approval?: boolean;
  /** The stored join word and the resolved one. */
  join_policy?: "inherit" | "open" | "approval" | "closed";
  effective_join_policy?: "open" | "approval" | "closed";
  kind?: "memory" | "code" | "qa" | "bench";
  /** "restricted": only a named-namespace ADMIN token with a direct grant may update it. */
  classification?: "standard" | "restricted" | null;
  /** Its rules for its documents: the repository they describe when they name none,
   *  whether their names written as code become anchors, the protected prefixes and Agent
   *  drafts; absent from a server without them. */
  document_rules?: DocumentRulesOut | null;
  /** What a person's token is told where protection or Agent drafts do not hold its writes. */
  document_rules_note?: string;
  /** The date it is archived from ("YYYY-MM-DD"); null when none is set. */
  archived_on?: string | null;
  /** The namespaces that replace it, only those the caller reaches. */
  preferred_namespaces?: string[] | null;
  /** The factor a down-ranked search multiplies its archived hits by; null for the server's. */
  archived_down_rank_factor?: number | null;
  /** The namespaces an answer here reads when its request names none: whole to an admin,
   *  else only those the caller reaches; absent from a server a release behind. */
  assistant_default_namespaces?: string[] | null;
  /** The most namespaces one answer reads, this one included (the server's setting). */
  assistant_max_namespaces?: number | null;
  /** The attribution opt-out list, oldest first; null unless the caller administers it. */
  attribution_opt_out?: OptOutEntry[] | null;
  /** "deny" when facet counts and group-by on person facets are refused here; absent from a
   *  server that does not keep the setting. */
  facet_person_grouping?: PersonGrouping | null;
  /** Whether people's writes here are labelled from what their runs read; null when the
   *  label settings could not be read, absent from a server that does not serve it. */
  label_person_writes?: boolean | null;
  /** The categories its mined decisions take; [] while it holds none, so the defaults
   *  apply. Absent from a server a release behind. */
  decision_categories?: string[] | null;
  /** Its label settings; null while each holds its default, or when they could not be read,
   *  which `degraded` names (`namespace.get: label_settings_unread`); absent from a server a
   *  release behind. */
  label_settings?: LabelSettings | null;
  created_at: string;
  updated_at: string;
  /** What the answer could not read; absent from a complete answer. */
  degraded?: string[];
}

/** A namespace's label settings as the caller reads them: the default label's namespaces
 *  the caller reads, the others only counted. */
export interface LabelSettings {
  default_label: string[];
  default_label_hidden: number;
  working_for: string[];
  /** "admin", or "group:<id>" on a collection. */
  declassify_role: string;
  label_person_writes: boolean;
  declassify_review: boolean;
}

/** What a change of the default label or of the bots a namespace works for does to who
 *  reads it: the dry run's counts with the `preview_sha256` that confirms them, or the
 *  confirmed change's, whose hash is "". */
export interface LabelPreview {
  /** People granted on it, directly or through a group; no bot or agent. */
  grant_holders: number;
  /** Of them, those judged: every one when the change adds no namespace to the label,
   *  else one by one, the caller first, then admins, at most 200. */
  persons_judged: number;
  persons_losing: number;
  groups_losing: number;
  rows_withheld: number;
  /** Its admins who lose it and its administration, at most 20. */
  admins_losing: string[];
  admins_losing_total: number;
  caller_keeps: boolean;
  /** What the bots a `working_for` change names read there in their runs for people:
   *  the live rows under the caller's label scope, those the bots did not write, and their
   *  delegators with no grant (a lower bound when capped); null unless `working_for`
   *  changes to a non-empty list. */
  working_for_rows?: number | null;
  working_for_rows_not_by_named_bots?: number | null;
  working_for_delegators_without_grant?: number | null;
  working_for_delegators_capped?: boolean;
  preview_sha256: string;
}

/** The memories a namespace's `memory_protection` covers, each counted once. */
export interface ProtectedCounts {
  /** Pinned, by no agent. */
  pinned: number;
  /** The others a person verified, unchanged since. */
  verified: number;
}

/** A person on an attribution opt-out list, as an administrator recognizes them: the
 *  email masked to its first character and its domain. */
export interface OptOutEntry {
  hint: string;
  added_at: string;
}

/** What a change to the attribution opt-out list rewrites: the dry run's counts with the
 *  `preview_sha256` that confirms them, or the confirmed change's, whose hash is "". */
export interface AttributionPreview {
  meeting_maps: number;
  held: number;
  mirrored: boolean;
  added: number;
  removed: number;
  preview_sha256: string;
}

/** Whether reads may count or group by a namespace's person facets. */
export type PersonGrouping = "allow" | "deny";

/** The settings a namespace (`namespace.register`) and a collection
 *  (`collection.settings_set`) both take, each sent only when set, and the dry run and
 *  confirmation of a change the server previews. */
export interface SharedSettingsFields {
  /** "YYYY-MM-DD"; null clears it. */
  archived_on?: string | null;
  /** The whole list; [] clears it. */
  preferred_namespaces?: string[];
  /** The whole list; [] clears it. */
  assistant_default_namespaces?: string[];
  attribution_opt_out_add?: string[];
  attribution_opt_out_remove?: string[];
  facet_person_grouping?: PersonGrouping;
  /** The whole list; [] clears it, so the defaults apply. */
  decision_categories?: string[];
  /** The whole list; [] clears it. An org admin's, previewed. */
  default_label?: string[];
  /** The whole list; [] clears it. An org admin's, previewed. */
  working_for?: string[];
  declassify_role?: string;
  label_person_writes?: boolean;
  declassify_review?: boolean;
  dry_run?: boolean;
  preview_sha256?: string;
}
// Every shared field, which the compiler holds to the interface both ways: a field missing
// here would be dropped from each namespace save that sets it.
const SHARED_SETTINGS = Object.keys({
  archived_on: 1,
  preferred_namespaces: 1,
  assistant_default_namespaces: 1,
  attribution_opt_out_add: 1,
  attribution_opt_out_remove: 1,
  facet_person_grouping: 1,
  decision_categories: 1,
  default_label: 1,
  working_for: 1,
  declassify_role: 1,
  label_person_writes: 1,
  declassify_review: 1,
  dry_run: 1,
  preview_sha256: 1,
} satisfies Record<keyof SharedSettingsFields, 1>) as (keyof SharedSettingsFields)[];

/** The namespace's settings, null for a name with none stored. `protectedCounts` also counts
 *  the memories its protection covers, for an administrator. */
export async function getNamespace(
  id: Pick<Identity, "org" | "namespace">,
  opts: RequestOpts & { protectedCounts?: boolean } = {},
): Promise<NamespaceInfo | null> {
  const r = await post<{ found: boolean } & NamespaceInfo>(
    "/v1/namespace.get",
    { org: id.org, namespace: id.namespace, ...(opts.protectedCounts && { protected_counts: true }) },
    opts.signal,
  );
  return r.found ? r : null;
}

/** One row of `namespace.list`: a namespace of the org, as an org admin reads it. */
export interface OrgNamespace {
  namespace: string;
  kind: string;
  owner_email: string;
  description: string;
  tags: string[];
  visibility: "private" | "public";
  /** Absent from a server a release behind, which is read as standard. */
  classification?: "standard" | "restricted";
}

/** The rows of `namespace.list` one page holds at most. */
export const ORG_NAMESPACES_LIMIT = 2000;

/** POST /v1/namespace.list: the org's live namespaces, in name order, for an org admin (the
 *  server leaves out the collections and restricted namespaces it cannot read). One page:
 *  `truncated` says more namespaces follow it. */
export async function listOrgNamespaces(
  org: string,
  opts: RequestOpts = {},
): Promise<{ rows: OrgNamespace[]; truncated: boolean }> {
  return post("/v1/namespace.list", { org, limit: ORG_NAMESPACES_LIMIT }, opts.signal);
}

/** Toggle whether this namespace records conversation transcripts.
 *  When disabled, conversation.append accepts calls but stores nothing. */
export async function setConversationLogging(
  id: Pick<Identity, "org" | "namespace">,
  enabled: boolean,
): Promise<{ namespace: string; enabled: boolean }> {
  return post("/v1/conversation.set_logging", {
    org: id.org,
    namespace: id.namespace,
    enabled,
  });
}

/** What a namespace's daily clean-up expires: nothing, the memories reported as misleading,
 *  or those and the ones no agent reported using. */
export type CleanUpAuto = "" | "misleading" | "misleading_and_unused";

/** The protection rules `namespace.register` takes. */
export type MemoryProtection = "off" | "people";

/** The fields namespace.register writes. */
export interface NamespaceRegisterFields extends SharedSettingsFields {
  owner_email: string;
  description?: string;
  visibility?: "private" | "public";
  tags?: string[];
  active?: boolean;
  daily_cost_cap_usd?: number;
  daily_user_cost_cap_usd?: number;
  budget_alert_inbox?: string;
  /** Omit to keep the stored inbox; "" turns the weekly reminder off. */
  reminder_inbox?: string;
  consolidation_enabled?: boolean;
  conflict_threshold?: number | null;
  captured_conflict_policy?: "manual_review" | "resolver_update";
  captured_conflict_confidence?: number;
  requires_approval?: boolean;
  /** Omit to keep the stored value. */
  join_policy?: "inherit" | "open" | "approval" | "closed";
  capture_generation_io?: boolean | null;
  /** Omit to keep the stored choice; null returns it to each ingest's density. */
  coverage_sweep?: boolean | null;
  /** Omit to keep the stored switch. */
  user_corrections?: boolean;
  /** Omit to keep the stored choice. */
  clean_up_auto?: CleanUpAuto;
  /** Omit to keep the stored policy; it is written whole. */
  proposal_policy?: ProposalPolicy;
  /** Omit to keep the stored mode. */
  curator_mode?: CuratorMode;
  /** Omit to keep the stored rule. */
  review_policy?: "off" | "independent";
  writer_proposals?: "off" | "required";
  /** Omit to keep the stored rule. */
  memory_protection?: MemoryProtection;
  /** The repository the namespace's documents describe when they name none; "" clears it.
   *  Omit to keep the stored one. */
  document_repo?: string;
  /** Whether names written as code in its documents become anchors. Omit to keep it. */
  document_auto_anchors?: boolean;
  /** Agent drafts for documents; omit to keep the stored value. */
  document_review?: DocumentReview;
  /** The whole list of protected prefixes; omit to keep the stored list. */
  protected_prefixes?: string[];
}

export type RegisterResult = {
  writer_proposals?: string;
  registered: boolean;
  /** True when the call created the namespace; false when it wrote a registered one's
   *  settings or wrote nothing (`registered` false); absent from a server that does not
   *  answer it. */
  created?: boolean;
  namespace: string;
  updated_at: string;
  visibility?: string;
  /** The fields the server did not read (a build a release behind names the new ones). */
  ignored_args?: string[];
  /** The document rules as stored, when the call named one. */
  document_rules?: DocumentRulesOut | null;
  /** The count of the call's change to the attribution opt-out list; null for none. */
  attribution_preview?: AttributionPreview | null;
  /** The counts of the call's change of the default label or the bots it works for. */
  label_preview?: LabelPreview | null;
  /** The label settings as the call stores them, when it sends one; null while each holds
   *  its default. */
  label_settings?: LabelSettings | null;
};

/** Register or update the namespace. Doubles as the flag-flip op: a
 * re-register with a different flag value supersedes the prior row. */
export async function registerNamespace(
  id: Pick<Identity, "org" | "namespace">,
  opts: NamespaceRegisterFields,
): Promise<RegisterResult> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    owner_email: opts.owner_email,
    description: opts.description ?? "",
    visibility: opts.visibility ?? "private",
    active: opts.active ?? true,
    daily_cost_cap_usd: opts.daily_cost_cap_usd ?? 0.0,
    consolidation_enabled: opts.consolidation_enabled ?? false,
    requires_approval: opts.requires_approval ?? false,
  };
  // Omitted tags keep the stored ones; a list sent replaces them.
  if (opts.tags !== undefined) body["tags"] = opts.tags;
  if (opts.daily_user_cost_cap_usd !== undefined) {
    body["daily_user_cost_cap_usd"] = opts.daily_user_cost_cap_usd;
  }
  if (opts.budget_alert_inbox !== undefined) {
    body["budget_alert_inbox"] = opts.budget_alert_inbox;
  }
  if (opts.reminder_inbox !== undefined) {
    body["reminder_inbox"] = opts.reminder_inbox;
  }
  if (opts.conflict_threshold !== undefined) {
    body["conflict_threshold"] = opts.conflict_threshold;
  }
  if (opts.captured_conflict_policy !== undefined) {
    body["captured_conflict_policy"] = opts.captured_conflict_policy;
  }
  if (opts.captured_conflict_confidence !== undefined) {
    body["captured_conflict_confidence"] = opts.captured_conflict_confidence;
  }
  // Sent only when explicitly set. Omitting it means "unchanged" server-side, so
  // an unrelated settings save cannot silently reset a privacy choice.
  if (opts.capture_generation_io !== undefined) {
    body["capture_generation_io"] = opts.capture_generation_io;
  }
  // The same rule: omitted keeps the stored value, and a null sweep is sent as null.
  if (opts.coverage_sweep !== undefined) {
    body["coverage_sweep"] = opts.coverage_sweep;
  }
  if (opts.user_corrections !== undefined) {
    body["user_corrections"] = opts.user_corrections;
  }
  if (opts.clean_up_auto !== undefined) {
    body["clean_up_auto"] = opts.clean_up_auto;
  }
  if (opts.proposal_policy !== undefined) {
    body["proposal_policy"] = opts.proposal_policy;
  }
  if (opts.curator_mode !== undefined) {
    body["curator_mode"] = opts.curator_mode;
  }
  if (opts.review_policy !== undefined) {
    body["review_policy"] = opts.review_policy;
  }
  if (opts.writer_proposals !== undefined) {
    body["writer_proposals"] = opts.writer_proposals;
  }
  if (opts.memory_protection !== undefined) {
    body["memory_protection"] = opts.memory_protection;
  }
  if (opts.document_repo !== undefined) {
    body["document_repo"] = opts.document_repo;
  }
  if (opts.document_auto_anchors !== undefined) {
    body["document_auto_anchors"] = opts.document_auto_anchors;
  }
  if (opts.document_review !== undefined) {
    body["document_review"] = opts.document_review;
  }
  if (opts.protected_prefixes !== undefined) {
    body["protected_prefixes"] = opts.protected_prefixes;
  }
  for (const key of SHARED_SETTINGS) if (opts[key] !== undefined) body[key] = opts[key];
  return post("/v1/namespace.register", body);
}

/** Rewrite an existing namespace's row with `patch` applied. The fields the settings
 * views show are carried from `ns` (a fresh namespace.get); every setting not sent here
 * keeps its stored value server-side. */
export async function reregisterNamespace(
  id: Pick<Identity, "org" | "namespace">,
  ns: NamespaceInfo,
  patch: Partial<NamespaceRegisterFields>,
): Promise<RegisterResult> {
  return registerNamespace(id, {
    owner_email: ns.owner_email,
    description: ns.description,
    visibility: ns.visibility ?? "private",
    tags: ns.tags,
    active: ns.active,
    daily_cost_cap_usd: ns.daily_cost_cap_usd ?? 0.0,
    consolidation_enabled: ns.consolidation_enabled,
    conflict_threshold: ns.conflict_threshold,
    requires_approval: ns.requires_approval ?? false,
    capture_generation_io: ns.capture_generation_io,
    ...patch,
  });
}

/** Changing who can add shared memories must leave unrelated settings intact. */
export async function setWriterProposals(
  id: Pick<Identity, "org" | "namespace">,
  row: Pick<NamespaceInfo, "owner_email">,
  writer_proposals: NonNullable<NamespaceRegisterFields["writer_proposals"]>,
): Promise<RegisterResult> {
  return post("/v1/namespace.register", {
    org: id.org,
    namespace: id.namespace,
    owner_email: row.owner_email,
    expected_owner_email: row.owner_email,
    writer_proposals,
  });
}

/** Set the namespace's protection rule and nothing else: the server keeps each setting a call
 *  leaves out. One a release behind ignores the rule and, with ClickHouse as the memory
 *  authority, resets each setting it does not know, so a call nobody is watching first reads
 *  `memory_protection_ready`. `row`, the namespace as just read, gives the owner, which every
 *  call names, and the tags, which a server a release behind clears when a call omits them. */
export async function setMemoryProtection(
  id: Pick<Identity, "org" | "namespace">,
  row: Pick<NamespaceInfo, "owner_email" | "tags">,
  memory_protection: MemoryProtection,
): Promise<RegisterResult> {
  return post("/v1/namespace.register", {
    org: id.org,
    namespace: id.namespace,
    owner_email: row.owner_email,
    tags: row.tags,
    memory_protection,
  });
}

/** Soft-delete a namespace (sets active=false); existing memories +
 * grants stay queryable. Issue an `erasure.request` separately if the
 * data must go too. */
export async function deleteNamespace(
  id: Pick<Identity, "org" | "namespace">,
): Promise<{ deleted: boolean; namespace: string; updated_at: string }> {
  return post("/v1/namespace.delete", { org: id.org, namespace: id.namespace });
}

// ===== Consolidations =====

/** How many runs Health's consolidations section reads, the op's own default: the op has no cursor,
 *  so a read that answers this many may leave older runs out. */
export const CONSOLIDATION_RUNS_LIMIT = 50;

/** POST /v1/consolidations.list: the namespace's newest runs, across its agents and users. */
export async function listConsolidations(
  id: Pick<Identity, "org" | "namespace">,
  opts: { limit?: number } & RequestOpts = {},
): Promise<{ rows: ConsolidationRunRow[] }> {
  return post(
    "/v1/consolidations.list",
    { org: id.org, namespace: id.namespace, limit: opts.limit ?? CONSOLIDATION_RUNS_LIMIT },
    opts.signal,
  );
}

// ===== Admin: ops.health (ORG_ADMIN) =====

export interface OpsHealthCheck {
  name: string;
  status: "ok" | "warn" | "fail";
  detail: string;
  data: Record<string, unknown>;
  repair: string;
}

export interface OpsHealthResponse {
  checks: OpsHealthCheck[];
  overall: "ok" | "warn" | "fail";
}

/** The `op_mix` check's data block — create/read/update/delete counts for the window plus the two ratios that describe the shape. */
export interface OpMixData {
  window_days: number;
  counts: Record<string, number>;
  writes: number;
  reads_per_write: number | null;
  update_share: number | null;
  agents: number;
  top: { operation: string; count: number; class: string }[];
}

export async function getOpsHealth(
  id: Pick<Identity, "org" | "namespace">,
  opts: { namespace?: string | null } & RequestOpts = {},
): Promise<OpsHealthResponse> {
  const body: Record<string, unknown> = { org: id.org };
  if (opts.namespace) body["namespace"] = opts.namespace;
  return post("/v1/ops.health", body, opts.signal);
}

// ===== Admin: users =====

export interface UserNamespaceGrant {
  namespace: string;
  role: string;
  is_owner: boolean;
  granted_at: string | null;
  /** Target role the subject requested but isn't approved for yet.
   *  When non-null, an admin needs to Approve or Deny. */
  pending_role?: string | null;
}

export interface AdminUserRow {
  subject: string;
  contact_email: string;
  grants: UserNamespaceGrant[];
  is_platform_admin: boolean;
  /** An org admin of the org by its row; null where the deployment keeps no org admins,
   *  absent from a server a release behind. */
  is_org_admin?: boolean | null;
  last_active: string | null;
  has_password_auth: boolean;
  /** True for a service account's subject (`sa:…`), false with evidence of a person, null
   *  without evidence either way; absent from a server a release behind. */
  is_service_account?: boolean | null;
  /** The person's email aliases, pending and verified; absent from a server a release
   *  behind. */
  aliases?: PersonAlias[];
}

export interface AdminUsersResult {
  users: AdminUserRow[];
  total: number;
  total_pending_elevations: number;
  total_active_last_7d: number;
  platform_admins_configured: string[];
  /** How many hold a live org admin row of the org; `org.admin.remove` keeps the last one.
   *  Null or absent where the server keeps none or does not say. */
  org_admin_count?: number | null;
  /** Pass as `cursor` for the next page; null on the last. */
  next_cursor?: string | null;
  /** Inputs this server does not know (a release behind), named rather than refused. */
  ignored_args?: string[];
  /** Absent from a complete answer. `identity: restricted_unread`: the listing could not
   *  check which restricted namespaces the caller may read and lists nobody (`users` empty,
   *  `total` 0, no cursor). Any other note: part of the listing is left out. */
  degraded?: string[];
}

/** An org admin's listing of every subject with a grant or an owned namespace outside the
 *  restricted namespaces the caller cannot read, with those grants and its last activity
 *  from the audit log. */
export async function adminListUsers(
  id: Pick<Identity, "org"> & {
    namespace?: string;
    include_service_accounts?: boolean;
    limit?: number;
    cursor?: string;
  },
  opts: RequestOpts = {},
): Promise<AdminUsersResult> {
  return post(
    "/v1/admin.users",
    {
      org: id.org,
      namespace: id.namespace,
      include_service_accounts: id.include_service_accounts ?? false,
      limit: id.limit ?? 200,
      cursor: id.cursor,
    },
    opts.signal,
  );
}

/** Make or remove an org admin of `org`: the caller's own org, unless a platform admin calls.
 *  A removal of the org's last org admin is refused (`reason: "last_org_admin"`). */
export async function changeOrgAdmin(org: string, subject: string, admin: boolean): Promise<void> {
  await post(admin ? "/v1/org.admin.add" : "/v1/org.admin.remove", { org, subject });
}

// ===== Admin: bots =====

/** A bot's own quota as set (`server/core/bot_quota.py`): a null rate (and its null burst)
 *  leaves the bot the subject tier's share, a set rate comes with its burst, and a 0 daily
 *  bound sets none. */
export interface BotQuota {
  rate_per_s: number | null;
  burst: number | null;
  daily_requests: number;
  daily_cost_usd: number;
  /** Whether a quota of its own is set. */
  own: boolean;
}

/** A bot's flags as its row holds them (`server/auth/bot_flags.py`); `label` words them. */
export interface BotFlags {
  read_only: boolean;
  grants_only: boolean;
  grants_only_max_role: string;
  acting_for: string;
  require_audience: boolean;
  /** The bot that writes what this one reads ('' for none), which makes its reads recorded.
   *  Absent from a server a release behind, as is `declares_derivation`. */
  companion_writer?: string;
  /** Whether the bot declares what each of its writes was derived from. */
  declares_derivation?: boolean;
  /** Flags this build does not know, kept as saved. */
  unknown: string[];
  delegation?: string;
}

/** An identity label the bot declares, with the sources within the reader's view that map it. */
export interface BotMapping {
  label: string;
  sources: { namespace: string; name: string }[];
}

/** One registered bot of `/v1/admin/bots.list`, the fields the dashboard reads. The mappings
 *  and use are cut to the reader's view, and the roles to an org admin's: a platform admin's
 *  list every role the bot is registered with. The optional fields are absent from a server
 *  a release behind. */
export interface AdminBotRow {
  name: string;
  org: string;
  active: boolean;
  namespace_roles: string[];
  key: boolean;
  issuer: string;
  flags?: BotFlags;
  label?: string;
  audience_groups?: string[];
  reads_as?: BotMapping[];
  /** False when more sources map its labels than the answer lists. */
  reads_as_complete?: boolean;
  quota?: BotQuota;
  /** Its requests and spend over `use_window_s`; null when the ledger could not be read. */
  use?: { requests: number; cost_usd: number } | null;
  /** Whether it answered people it could not match to a Loom account in the last 30 days,
   *  within the reader's view; null when the ledger could not be read and for a bot with a
   *  role on `*`; absent from a server a release behind. */
  answers_unmapped?: boolean | null;
}

/** The answer of `/v1/admin/bots.list`; the fields beside `bots` are absent from a server a
 *  release behind. */
export interface AdminBotsPage {
  bots: AdminBotRow[];
  /** `enforced` once every replica enforces the flags a registration sets. */
  bot_flags?: "pending" | "enforced";
  use_window_s?: number;
  use_unread?: boolean;
}

/** The registered bots the caller may read: an org admin's own org, or every org a platform
 *  admin is admitted in. */
export async function adminListBots({ signal }: { signal?: AbortSignal } = {}): Promise<AdminBotsPage> {
  return post("/v1/admin/bots.list", {}, signal);
}

/** A principal a source maps a bot's label to, with how many of the source's copies hold a
 *  list naming it: `items` is null when the source's mirror holds more copies than one dry
 *  run counts. `refused` says why it admits nothing: `reads_as_person` when Loom knows it as
 *  a person, `unchecked` when its lookup failed. */
export interface BotReadsAsTarget {
  target: string;
  items: number | null;
  refused?: "reads_as_person" | "unchecked";
}

/** What one identity label of a bot reads as: each source within the reader's view that maps
 *  it, with its principals. */
export interface BotReadsAs {
  label: string;
  sources: { namespace: string; name: string; targets: BotReadsAsTarget[] }[];
}

/** The dry run of a bot's identity labels; `reads_as_complete` is false when more sources map
 *  them than the answer lists. */
export interface BotReadsAsPreview {
  reads_as: BotReadsAs[];
  reads_as_complete: boolean;
}

/** What bot `name`'s identity `labels` read as: the dry run of `/v1/admin/bots.create` (a
 *  platform admin's), which saves nothing, as `loom bot create --reads-as … --dry-run` prints
 *  it. */
export async function previewBotReadsAs(
  { org, name, labels }: { org: string; name: string; labels: string[] },
  { signal }: { signal?: AbortSignal } = {},
): Promise<BotReadsAsPreview> {
  return post("/v1/admin/bots.create", { name, org, namespace_roles: [], reads_as: labels, dry_run: true }, signal);
}

/** Disable bot `name` (a platform admin's write): its tokens are revoked and its key leaves
 *  the credential lists. `disabled` is false when no bot the caller reaches holds the name. */
export async function adminDisableBot({ name }: { name: string }): Promise<{ disabled: boolean }> {
  return post("/v1/admin/bots.disable", { name });
}

/** The bounds a quota sets; a field left out adds no bound. */
export type BotQuotaBounds = Partial<Pick<BotQuota, "rate_per_s" | "burst" | "daily_requests" | "daily_cost_usd">>;

/** Set bot `name`'s own quota in `org` (a platform admin's write), replacing the one set. */
export async function setBotQuota(org: string, name: string, bounds: BotQuotaBounds): Promise<void> {
  await post("/v1/admin/ratelimit.set", { org, subject: `sa:${name}`, ...bounds });
}

/** Remove bot `name`'s own quota in `org`: the org and subject tiers alone bound it again. */
export async function clearBotQuota(org: string, name: string): Promise<void> {
  await post("/v1/admin/ratelimit.set", { org, subject: `sa:${name}`, clear: true });
}

// ===== Erasure history =====

export interface ErasureListRow extends ErasureHoldFields {
  erasure_id: string;
  scope_type: string;
  scope_value: string;
  requester: string;
  status: "queued" | "in_progress" | "completed" | "failed";
  requested_at: string;
  completed_at: string | null;
  failure_reason: string;
  steps_completed_count: number;
  /** Rows tombstoned by this erasure that were later restored. Non-zero
   *  means "completed" status overstates what's actually erased. */
  reversals_count: number;
  /** The request's ticket id; '' when none was given (absent from a server a release behind). */
  reference?: string;
  /** A speaker erasure's counts; null for other scopes. */
  documents_rewritten?: number | null;
  turns_removed?: number | null;
  decisions_purged?: number | null;
  /** Kept decisions it removed the person from; absent from a server a release behind. */
  decisions_person_removed?: number | null;
  /** Its derived rows by kind (`document`, `memory`, `shadow`), as `ErasureStatus` answers
   *  them; absent from a server a release behind. */
  derived_erased?: Record<string, number> | null;
  derived_scrubbed?: Record<string, number> | null;
  derived_outside_scope?: number | null;
  /** Its mirror lines that count a derived row behind a mirror, each with `derived`
   *  alone: for a platform admin only. */
  mirror_lines?: SpeakerReceiptMirror[] | null;
}

/** Mirrors `server/erasure/api/erasure.py::SpeakerReceiptMirror`: a mirror line of a
 *  person receipt, included or left. */
export interface SpeakerReceiptMirror {
  code: string;
  choice: "include" | "leave";
  /** The person's documents erased there: for a platform admin only. */
  count?: number | null;
  /** The rows derived from the person's items behind the mirror that the erasure erased,
   *  scrubbed or left outside its reach, which no other figure counts: for a platform
   *  admin only. */
  derived?: number | null;
}

/** Mirrors `server/erasure/api/erasure.py::WaitingOnHold`: documents of an erasure a
 *  legal hold keeps, not erased yet. */
export interface WaitingOnHold {
  /** "H-7"; null when no active hold keeps the documents any more: their hold was
   *  released, and the release leg erases them on its next pass. */
  hold_id: string | null;
  /** The namespace of the hold and its documents. */
  namespace: string;
  documents: number;
  /** Turns of a speaker erasure the hold keeps. */
  turns: number;
}

/** The hold fields of `erasure.status` and `erasure.list`, answered to an admin of the
 *  namespaces they count only (absent otherwise, and from a server a release behind). */
export interface ErasureHoldFields {
  /** Documents the erasure skipped because a legal hold covered them, finished or not. */
  held_skipped?: number;
  /** Per hold, the documents not erased yet; absent when none waits. */
  waiting_on_holds?: WaitingOnHold[];
  /** The scope reaches namespaces whose holds the caller may not read, so both fields
   *  count only the namespaces it can read. */
  holds_partial?: boolean;
}

/** What `listErasures` throws when a replica a release behind answered a `personEmail`
 *  list: it names the field in `ignored_args` and answers every erasure the caller may
 *  see, which are not all that person's. */
export const BY_EMAIL_NOT_READY = "Not every Loom replica can find erasures by email yet; retry in a minute.";

/** One page of `erasure.list`. */
export interface ErasureListPage {
  rows: ErasureListRow[];
  next_cursor?: string | null;
  /** What a user erasure erases, the same bytes as a person receipt's; absent from a
   *  server a release behind. */
  user_erasure_sentence?: string | null;
}

/** Audit roll-up of every erasure ever issued in this org. Scoped
 *  by caller: platform/org admin sees all; others see only
 *  namespace-scoped erasures on their accessible namespaces. */
export async function listErasures(
  id: Pick<Identity, "org">,
  opts: { limit?: number; status?: ErasureListRow["status"]; personEmail?: string; cursor?: string } & RequestOpts = {},
): Promise<ErasureListPage> {
  const body: Record<string, unknown> = {
    org: id.org,
    limit: opts.limit ?? 50,
  };
  if (opts.status) body["status"] = opts.status;
  // The next page of the same list: `next_cursor` of the page before.
  if (opts.cursor) body["cursor"] = opts.cursor;
  // The speaker erasures of the person with this email (admins; the server matches its hash).
  if (opts.personEmail) body["person_email"] = opts.personEmail;
  const out = await post<ErasureListPage & { ignored_args?: string[] }>("/v1/erasure.list", body, opts.signal);
  if (opts.personEmail && out.ignored_args?.includes("person_email")) throw new Error(BY_EMAIL_NOT_READY);
  return out;
}

/** What an erasure or an export covers: one namespace, or the rows filed under one user id
 *  across the org. */
export interface ErasureScope {
  scope_type: "namespace" | "user_id";
  scope_value: string;
}

export interface ErasureStepResult {
  step: string;
  rows_affected: number;
  notes: string;
}

/** A saga's state: `server/erasure/api/erasure.py::ErasureStatus`. */
export type ErasureStatusValue = "in_progress" | "completed" | "failed";

/** Mirrors `server/erasure/api/erasure.py::ErasureRequestOutput` (the parts shown). */
export interface ErasureRequestResult extends MemoriesWrittenLeftFields {
  erasure_id: string;
  status: ErasureStatusValue;
  steps: ErasureStepResult[];
  residue_count: number;
  failure_reason: string;
}

/** Mirrors `server/erasure/api/erasure.py::MemoriesWrittenLeft`. */
export interface MemoriesWrittenLeft {
  namespace: string;
  memories: number;
}

/** For a user erasure: the memories the person wrote under their own account, deleted ones
 *  included, filed under another user id (usually '-'), so outside its scope
 *  (`server/erasure/api/erasure.py`). */
export interface MemoriesWrittenLeftFields {
  /** By namespace, at most 100; `[]` none; `null` could not be read; absent from a server
   *  a release behind. */
  memories_written_left?: MemoriesWrittenLeft[] | null;
  /** More namespaces hold such memories than the list names. */
  memories_written_left_truncated?: boolean;
}

/** POST /v1/erasure.request: runs the delete saga, which deletes every row of the scope
 *  with no restore window, and answers when it ends, or `in_progress` when another run
 *  of it is still at work. */
export async function requestErasure(
  org: string,
  scope: ErasureScope,
  requester: string,
  signal?: AbortSignal,
): Promise<ErasureRequestResult> {
  return post("/v1/erasure.request", { org, ...scope, requester }, signal);
}

/** Mirrors `server/erasure/api/erasure.py::ErasureStatusOutput` (the parts shown). */
export interface ErasureStatus extends ErasureHoldFields, MemoriesWrittenLeftFields {
  found: boolean;
  erasure_id: string;
  scope_type: string | null;
  scope_value: string | null;
  requester: string | null;
  status: ErasureStatusValue | null;
  current_step: number | null;
  requested_at: string | null;
  completed_at: string | null;
  failure_reason: string | null;
  residue_count: number;
  residue: Record<string, number>;
  verified_at: string | null;
  /** Every store the saga reached, with what it left; `null` while it runs, without a
   *  complete census and for a receipt written without it, `[]` for a withheld mirror
   *  receipt; absent from a server a release behind. */
  copies_reached?: CopyReached[] | null;
  /** For a user erasure: the organization's sources in collections no one can read now
   *  (its present state, no part of the receipt). `null` could not be read; absent from a
   *  server a release behind. */
  sources_without_reader?: SourceWithoutReader[] | null;
  /** The list above is cut: more sources exist than it names. */
  sources_without_reader_truncated?: boolean;
  /** The request's ticket id; '' when none was given. */
  reference?: string;
  /** A speaker erasure's counts (null for other scopes). */
  documents_rewritten?: number | null;
  turns_removed?: number | null;
  titles_rewritten?: number | null;
  titles_kept?: number | null;
  decisions_purged?: number | null;
  /** Kept decisions it removed the person from; absent from a server a release behind. */
  decisions_person_removed?: number | null;
  decisions_outside_scope?: number | null;
  found_after_preview?: number | null;
  name_only_not_erased?: number | null;
  deleted_documents_purged?: number | null;
  /** Listed documents whose current text no longer held the person while an older version
   *  or a deleted head did (every version purged), those no copy held any more, and those
   *  the request left out; absent from a server a release behind. */
  copies_purged?: number | null;
  already_removed?: number | null;
  left_out?: number | null;
  /** Change-history rows by the person's code-host logins written again without their text. */
  code_rows_stripped?: number | null;
  /** The upstream ids the preview matched, each as its hash. */
  matched_ids?: { kind: string; id_sha256: string; step: string }[] | null;
  /** One line per mirror the request named; `count` and `derived` for a platform admin
   *  only, who also gets a line for each mirror it did not name that counts a derived row. */
  mirror_lines?: SpeakerReceiptMirror[] | null;
  /** The source kinds whose upstream system keeps its own original. */
  upstream_holders?: string[] | null;
  /** The copies of the person's words Loom keeps no record of, which no erasure reaches. */
  held_outside?: string[] | null;
  /** The fixed words for what the erasure leaves inside a unit credited to another author. */
  unattributed?: string | null;
  /** The fixed words for what the erasure covered, for the kind of view its requester had. */
  scope_sentence?: string | null;
  /** A speaker erasure's derived rows by kind (`document`, `memory`, `shadow`): erased with
   *  every version, and kept with their earlier versions that quote the person scrubbed. A
   *  held document counts erased once its hold is released, where you administer. */
  derived_erased?: Record<string, number> | null;
  derived_scrubbed?: Record<string, number> | null;
  derived_outside_scope?: number | null;
  /** Held derived documents still waiting for their hold's release, where you administer. */
  held_derived?: { namespace: string; source_uri: string }[] | null;
  /** The same words on every person receipt. */
  held_sentence?: string | null;
  derived_line?: string | null;
  /** The namespaces its scope names, and each other one in your view where it erased or
   *  scrubbed a decision or derived row. */
  reached_namespaces?: string[] | null;
  /** The decisions and derived rows it left outside its reach and recorded so a later
   *  preview lists them (a decision found there by its key alone is counted only): 0 when
   *  it recorded none, null for a person erasure whose steps ran on a build that records
   *  no copies. And who erases them: the same words on every person receipt that answers
   *  `outside_left`. */
  outside_left?: number | null;
  outside_line?: string | null;
  /** A speaker erasure's rows its requester added from the identifier search: each one you
   *  read (500 at most), how many it kept, those erased by kind, and the namespaces its
   *  preview did not search where it erased one, under their label. */
  added_rows?: AddedOutcome[] | null;
  added_rows_total?: number | null;
  added_erased?: Record<string, number> | null;
  added_namespaces?: string[] | null;
  added_namespaces_label?: string | null;
  /** Absent from a complete answer. Each note names a part of the receipt left out, such
   *  as an added row behind a grant that could not be read: still counted, not listed. */
  degraded?: string[];
  /** What a user erasure erases, which no person erasure does: the same words on every
   *  person receipt. */
  user_erasure_sentence?: string | null;
  /** The owners of the table and push sources whose copies the erasure reached, each told
   *  the raw records it keeps are its own to erase; absent from a server a release behind. */
  owner_notices?: OwnerNotice[];
  /** The sources it reached past the notices one erasure sends, whose owners were not
   *  told; absent from a server a release behind. */
  owner_notices_cut?: number;
}

/** Mirrors `server/erasure/api/erasure.py::OwnerNotice`. */
export interface OwnerNotice {
  source: string;
  namespace: string;
  channel: "webhook" | "mail" | "none";
  state: "pending" | "enqueued" | "delivered" | "failed";
  /** Why it failed; '' otherwise. */
  reason: string;
  /** The source's copies the erasure reached; null on a receipt whose counts are withheld. */
  documents: number | null;
  raw_copy: "owner_managed";
}

/** Mirrors `server/erasure/api/erasure.py::AddedOutcome`. */
export interface AddedOutcome {
  namespace: string;
  /** A document's address, or a memory's id. */
  key: string;
  kind: string;
  /** The preview's label, or `head_clear`: a repository document whose head no longer names
   *  the person, purged below it and recorded `erased` while its current text stays. */
  label: string;
  outcome: "erased" | "units_removed" | "head_kept" | "held" | "already_removed";
  /** The outcome's fixed words, `head_clear`'s by its label: the same in the CLI. */
  words: string;
  repo_file: boolean;
  /** Beside a repository's document whose current text keeps the person's forms. */
  follow_up: string;
  /** The source a synced document came from: it holds the item upstream. */
  source: string;
}

/** Mirrors `server/erasure/api/erasure.py::CopyReachedOut`: one store an erasure reached. */
export interface CopyReached {
  /** The census key, kept for scripts; the dashboard shows `label`. */
  store: string;
  label: string;
  /** Rows or objects left; `null` when not counted (`note` says why). */
  residue: number | null;
  rows?: number | null;
  step?: string;
  /** When a copy that expires by itself is gone at the latest (UTC). */
  gone_by?: string | null;
  /** `noncurrent_days:<n>`, `no_noncurrent_expiry`, `not_versioned`, `lifecycle_unreadable`,
   *  `keys_not_listed`, `ttl`, `codes_only` or `""`. */
  note?: string;
}

/** Mirrors `server/erasure/api/erasure.py::SourceWithoutReader`. */
export interface SourceWithoutReader {
  /** The collection that holds the source. */
  namespace: string;
  name: string;
  /** As `knowledge.source.list` answers it. */
  kind: string;
}

export async function getErasureStatus(erasureId: string, opts: RequestOpts = {}): Promise<ErasureStatus> {
  return post("/v1/erasure.status", { erasure_id: erasureId }, opts.signal);
}

/** Mirrors `server/memory/api/models_crud.py::MemoryClearOutput`. */
export interface MemoryClearResult {
  /** Rows tombstoned per table; `loom.memory` is the memories. */
  rows_affected: Record<string, number>;
  total: number;
  locked_skipped: number;
}

/** POST /v1/memory.clear: tombstones every memory one agent holds in the namespace and
 *  refuses their text from then on, so no restore brings one back. The agent is sent again
 *  as the server's `confirm_subject`. */
export async function clearAgentMemories(
  id: Pick<Identity, "org" | "namespace">,
  agent: string,
  signal?: AbortSignal,
): Promise<MemoryClearResult> {
  return post("/v1/memory.clear", { org: id.org, namespace: id.namespace, agent, confirm_subject: agent }, signal);
}

/** One (token, agent) that read the namespace: `server/memory/api/models_exposure.py`. */
export interface ExposureRow {
  actor: string;
  agent: string;
  distinct_keys: number;
  calls: number;
  /** distinct_keys / the namespace's live memories. */
  fraction: number;
  first_hour: string;
  last_hour: string;
}

/** Mirrors `server/memory/api/models_exposure.py::MemoryOwnerReportOutput` (the parts shown). */
export interface OwnerReport {
  user_id: string;
  live_rows: number;
  reads: { namespace: string; agent: string; actor: string; calls: number; distinct_keys: number; last_read: string }[];
}

/** The readers an owner report lists, the most frequent first. */
export const OWNER_READS = 50;
/** The window an owner report reads, in hours: 30 days. */
export const OWNER_REPORT_HOURS = 720;

/** POST /v1/memory.owner_report: one user's memory in this namespace and who read it. */
export async function getOwnerReport(
  id: Pick<Identity, "org" | "namespace">,
  userId: string,
  opts: RequestOpts = {},
): Promise<OwnerReport> {
  return post(
    "/v1/memory.owner_report",
    { org: id.org, namespace: id.namespace, user_id: userId, since_hours: OWNER_REPORT_HOURS, limit: OWNER_READS },
    opts.signal,
  );
}

/** Mirrors `server/memory/api/models_exposure.py::ExposureSummaryOutput`. */
export interface ExposureSummary {
  /** The namespace's live memories: what `fraction` divides by. */
  namespace_rows: number;
  rows: ExposureRow[];
}

/** POST /v1/memory.exposure_summary: how many distinct memories each reader read, the
 *  `limit` widest first. */
export async function getExposureSummary(
  id: Pick<Identity, "org" | "namespace">,
  sinceHours: number,
  limit: number,
  opts: RequestOpts = {},
): Promise<ExposureSummary> {
  return post(
    "/v1/memory.exposure_summary",
    { org: id.org, namespace: id.namespace, since_hours: sinceHours, limit },
    opts.signal,
  );
}

/** One page of a section of an export: its rows, and `next`, the call that reads the
 *  section's next page (null on its last). */
export interface ErasureExportSection {
  rows: Record<string, unknown>[];
  count: number;
  truncated: boolean;
  next?: NextCall | null;
}

/** Mirrors `server/erasure/api/erasure.py::ErasureExportOutput`: one page. A first page
 *  holds every section of its scope, a continuation only the section its cursor names. */
export interface ErasureExport {
  exported_at: string;
  as_of: string;
  counts: Record<string, number>;
  ignored_args?: string[] | null;
  [section: string]: unknown;
}

/** POST /v1/erasure.export: the first page of what Loom holds for the scope (a user id,
 *  namespaces, or a person from a preview's request). */
export async function exportErasureScope(
  org: string,
  scope: { scope_type: string; scope_value: string },
  requester: string,
  signal?: AbortSignal,
): Promise<ErasureExport> {
  return post("/v1/erasure.export", { org, ...scope, requester }, signal);
}

/** A section's next page: its `next` call sent as given. */
export async function followErasureExport(org: string, call: NextCall, signal?: AbortSignal): Promise<ErasureExport> {
  return post(`/v1/${call.op}`, { org, ...call.arguments }, signal);
}

// ===== Extraction Quality =====

export interface ExtractionQualityRow {
  namespace: string;
  pending: number;
  promoted: number;
  rejected: number;
  approve_ratio: number;
}

/** Approve / reject ratio per namespace for the learnings_queue.
 *  Pass namespace='' to get the org-wide rollup. */
export async function getExtractionQuality(
  id: Pick<Identity, "org"> & { namespace?: string; source_kind?: string },
  opts: RequestOpts = {},
): Promise<{ rows: ExtractionQualityRow[] }> {
  const body: Record<string, unknown> = { org: id.org };
  if (id.namespace) body["namespace"] = id.namespace;
  body["source_kind"] = id.source_kind ?? "conversation_seeder";
  return post("/v1/learnings.quality", body, opts.signal);
}

// ===== Blacklist =====

export type PatternType = "substring" | "regex";
export type BlacklistScope = "namespace" | "org" | "global";

export interface BlacklistRow {
  pattern_id: string;
  org: string;
  namespace: string;
  pattern: string;
  pattern_type: PatternType;
  scope: BlacklistScope;
  reason: string;
  created_by: string;
  hit_count: number;
  /** Stamped on every enforcement that matches this pattern; null on
   *  patterns that have never matched. */
  last_hit_at: string | null;
  created_at: string;
}

export async function listBlacklist(
  id: Pick<Identity, "org" | "namespace">,
  opts: { scope?: BlacklistScope; limit?: number } & RequestOpts = {},
): Promise<{ rows: BlacklistRow[] }> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    limit: opts.limit || 100,
  };
  if (opts.scope) body["scope"] = opts.scope;
  return post("/v1/blacklist.list", body, opts.signal);
}

export async function addBlacklist(
  id: Pick<Identity, "org" | "namespace">,
  pattern: string,
  opts: {
    pattern_type?: PatternType;
    scope?: BlacklistScope;
    reason?: string;
    created_by?: string;
  } = {},
): Promise<{ pattern_id: string; created_at: string }> {
  return post("/v1/blacklist.add", {
    org: id.org,
    namespace: id.namespace,
    pattern,
    pattern_type: opts.pattern_type ?? "substring",
    scope: opts.scope ?? "namespace",
    reason: opts.reason ?? "",
    created_by: opts.created_by ?? "",
  });
}

export async function removeBlacklist(
  id: Pick<Identity, "org">,
  pattern_id: string,
  opts: { removed_by?: string; reason?: string } = {},
): Promise<{ removed: boolean; removed_at: string | null }> {
  return post("/v1/blacklist.remove", {
    org: id.org,
    pattern_id,
    removed_by: opts.removed_by ?? "",
    reason: opts.reason ?? "",
  });
}

// ===== History policy =====
//
// Rules over an agent's own recent history ("forbid memory.delete unless
// the caller ran memory.get on the same key within 1h"). policy.set /
// policy.delete are ADMIN; list / check / decisions are VIEWER. Wire
// shapes mirror server/identity/api/models_policy.py.

export type PolicyMode = "off" | "shadow" | "enforce";
export type PolicyEffect = "forbid" | "require";
export type PolicyDecisionKind = "allow" | "deny";

/** Condition grammar (validated server-side; kept opaque here):
 *  leaves  {op: "formerly"|"count_within"|"not_since", within: "1h",
 *           operation: string|string[], key?: "agent"|"session"|"user",
 *           success?: bool, args_equal?: {field: literal|"$args.<field>"}}
 *          count_within adds cmp: gt|gte|lt|lte|eq + value: int;
 *          not_since adds anchor: string|string[]
 *  nodes   {op: "all"|"any", of: [...]}, {op: "not", of: {...}} */
export type PolicyCondition = Record<string, unknown>;

export interface PolicyRule {
  policy_id: string;
  effect: PolicyEffect;
  actions: string[];
  /** The entries of `actions` that match no operation a call of which the rules judge;
   *  absent from a server that does not report them. */
  unjudged_actions?: string[];
  condition: PolicyCondition;
  description: string;
  enabled: boolean;
  created_by: string;
  created_at: string | null;
  updated_at: string | null;
}

export async function listPolicies(
  id: Pick<Identity, "org" | "namespace">,
  opts: { include_disabled?: boolean } & RequestOpts = {},
): Promise<{ rules: PolicyRule[]; mode: PolicyMode }> {
  return post(
    "/v1/policy.list",
    {
      org: id.org,
      namespace: id.namespace,
      include_disabled: opts.include_disabled ?? true,
    },
    opts.signal,
  );
}

export async function setPolicy(
  id: Pick<Identity, "org" | "namespace">,
  rule: {
    policy_id: string;
    effect: PolicyEffect;
    actions: string[];
    condition: PolicyCondition;
    description?: string;
    enabled?: boolean;
  },
): Promise<{ rule: PolicyRule; leaf_count: number }> {
  return post("/v1/policy.set", {
    org: id.org,
    namespace: id.namespace,
    policy_id: rule.policy_id,
    effect: rule.effect,
    actions: rule.actions,
    condition: rule.condition,
    description: rule.description ?? "",
    enabled: rule.enabled ?? true,
  });
}

export async function deletePolicy(
  id: Pick<Identity, "org" | "namespace">,
  policy_id: string,
): Promise<{ removed: boolean }> {
  return post("/v1/policy.delete", { org: id.org, namespace: id.namespace, policy_id });
}

export interface PolicyLeafResult {
  op: string;
  holds: boolean;
  value: unknown;
  error: string;
  /** Non-empty when the leaf was not evaluated (e.g. "args reference unresolved"). */
  skipped: string;
}

export interface PolicyRuleVerdict {
  policy_id: string;
  effect: string;
  /** null when a leaf errored and the rule could not be decided. */
  holds: boolean | null;
  denies: boolean;
  leaves: PolicyLeafResult[];
}

export interface PolicyCheckResponse {
  /** False when no call to the operation is judged by a namespace's rules; an answer
   *  without it is a judged one. */
  judged?: boolean;
  decision: PolicyDecisionKind;
  would_enforce: boolean;
  mode: string;
  write_shaped: boolean | null;
  determining_rules: string[];
  errors: string[];
  rules: PolicyRuleVerdict[];
  latency_ms: number;
}

/** Dry run: evaluate the stored rules (or `rules`, to test a candidate
 *  before saving) against a hypothetical call. Never blocks anything. */
export async function checkPolicy(
  id: Pick<Identity, "org" | "namespace">,
  req: {
    operation: string;
    agent?: string;
    user_id?: string;
    session_id?: string;
    args?: Record<string, unknown>;
    at?: string;
    rules?: PolicyCondition[];
  },
): Promise<PolicyCheckResponse> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    operation: req.operation,
    agent: req.agent || "-",
    user_id: req.user_id || "-",
    session_id: req.session_id || "-",
    args: req.args ?? {},
  };
  if (req.at) body["at"] = req.at;
  if (req.rules) body["rules"] = req.rules;
  return post("/v1/policy.check", body);
}

export interface PolicyDecisionRow {
  ts: string;
  agent: string;
  user_id: string;
  session_id: string;
  operation: string;
  request_id: string;
  mode: string;
  decision: string;
  enforced: boolean;
  determining_rules: string[];
  errors: string[];
  latency_ms: number;
}

export async function listPolicyDecisions(
  id: Pick<Identity, "org" | "namespace">,
  opts: { decision?: PolicyDecisionKind; limit?: number } & RequestOpts = {},
): Promise<{ rows: PolicyDecisionRow[] }> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    limit: opts.limit ?? 100,
  };
  if (opts.decision) body["decision"] = opts.decision;
  return post("/v1/policy.decisions", body, opts.signal);
}

// ===== cost rollup =====

// Shape backed by /v1/cost.summary — field names mirror the backend
// (loom.agent_cost_rollup MV). Do NOT rename here; the server controls
// these.
export type CostGroupDim =
  | "namespace"
  | "agent"
  | "day"
  | "operation"
  | "memory_key"
  | "user_id"
  | "model"
  // A caller-declared turn, the server's run and the session: each the only dimension.
  | "prompt_id"
  | "run_id"
  | "session_id"
  | "bot"
  | "source"
  | "idp_group";

/** What a summary reads beside the ledger: storage and index memory per namespace, compute per row. */
export type CostMeasure = "storage" | "index_memory" | "compute";

export interface CostRow {
  day: string | null;
  agent: string | null;
  namespace: string | null;
  user_id: string | null;
  // Grouped by model: the model whose own cost the row books ('' = no model call).
  model: string | null;
  // Grouped by bot: the bot behind the calls, by its name ('' = none recorded).
  bot?: string | null;
  // Grouped by source: its id ('' = work of no source) and name, a removed source's included
  // ('' = an id the registry no longer holds, or a source outside what the caller reads).
  source?: string | null;
  source_name?: string | null;
  // Grouped by identity-provider group: `group:<id>` ('' = a caller in no group).
  idp_group?: string | null;
  operation: string;
  ops: number;
  errors: number;
  tokens: number; // input + output combined per the MV
  embed_tokens: number;
  cost_usd: number;
  latency_p50_ms: number;
  latency_p95_ms: number;
  latency_p99_ms: number;
  // Ops that called a model with no price; by model, the ops whose calls of this model had
  // none. Absent from a server that does not count them.
  unpriced_ops?: number;
  // Estimated tokens the row's ops handed back (`response_tokens_basis`), not provider usage.
  response_tokens?: number | null;
  response_tokens_basis?: string;
  // Prompt tokens the row's model calls read from, and wrote to, a provider's prompt cache;
  // by model, that model's own. 0 on roll-up rows; absent from a server that sums none.
  cache_read_tokens?: number;
  cache_write_tokens?: number;
  // Grouped by turn, run or session: the id ('' = the undeclared group) and the turn's own
  // figures. Absent on every other grouping.
  prompt_id?: string | null;
  run_id?: string | null;
  session_id?: string | null;
  started_at?: string | null;
  calls?: number | null;
  calls_empty?: number | null;
  loom_ms?: number | null;
  provider_wait_ms?: number | null;
  first_evidence_ms?: number | null;
  top_ops?: { op: string; n: number }[] | null;
  // With measures: bytes on disk and loaded index bytes (namespace rows), CPU seconds, and
  // their cost at the deployment's unit prices (null when no measure the row holds has a price).
  storage_bytes?: number | null;
  index_memory_bytes?: number | null;
  compute_cpu_s?: number | null;
  estimated_cost_usd?: number | null;
}

/** `/v1/cost.summary`'s answer. Grouped by identity-provider group the rows overlap: the
 *  totals count each call once. */
export interface CostSummary {
  rows: CostRow[];
  total_ops: number;
  total_unpriced_ops?: number;
  total_cost_usd?: number;
  total_storage_bytes?: number | null;
  total_index_memory_bytes?: number | null;
  total_compute_cpu_s?: number | null;
  total_estimated_cost_usd?: number | null;
  // True when a measure read has a unit price: each estimated cost is an estimate at those prices.
  estimated?: boolean;
  // The first day the query log holds in the window; compute before it is not counted.
  compute_from?: string | null;
  // The request fields the server did not apply: `measures` from a server a release behind.
  ignored_args?: string[] | null;
  // The group_by values the server accepts; absent from a server that lists none.
  group_by_values?: string[];
}

export async function listCostRollup(
  id: Pick<Identity, "org" | "namespace">,
  opts: {
    days?: number;
    groupBy?: CostGroupDim[];
    orgWide?: boolean;
    // Only this op's rows; omitted, every op's.
    operation?: string;
    includeCache?: boolean;
    measures?: CostMeasure[];
  } & RequestOpts = {},
): Promise<CostSummary> {
  const body: Record<string, unknown> = {
    org: id.org,
    ...lastDays(opts.days ?? 7),
    // Always group by the dimensions we render: without group_by the
    // backend collapses to a single row with day=null / agent=null.
    group_by: opts.groupBy ?? ["day", "agent", "operation"],
    // The Usage page renders no cache savings, so it does not ask for them — the server's
    // cache statement scans the window's `args` map (about a fifth of the answer's
    // bytes).
    include_cache: opts.includeCache ?? false,
  };
  // Omit namespace for the org-wide operator view — the backend then scopes by
  // role (platform/org admin → every namespace; everyone else → their own).
  if (!opts.orgWide) body.namespace = id.namespace;
  if (opts.operation) body.operation = opts.operation;
  // The measures read every org-keyed table and the query log: sent only when asked for.
  if (opts.measures?.length) body.measures = opts.measures;
  return post("/v1/cost.summary", body, opts.signal);
}

// ===== memory.history / lineage / related (inspector wiring) =====

export interface MemoryHistoryEntry {
  // A namespace-wide history interleaves several writers' rows of the key.
  memory_id?: string;
  version: number;
  /** The version exactly, as a decimal string: the number is past 2^53. */
  version_text?: string;
  value: unknown;
  created_at: string;
  // When this version was written; `created_at` is the key's first write on every version.
  written_at?: string | null;
  tombstoned_at: string | null;
  redacted_at: string | null;
  source_trace: string;
  confidence?: number;
  content_sha256?: string;
  pinned?: boolean;
  // State a version can change with the value unchanged.
  status?: string;
  /** The stored reason of a rejected version; null where none is stored or its text is not served. */
  rejection_reason?: string | null;
  conflict_with?: string[];
  tags?: string[];
  verified_at?: string | null;
  verified_by?: string;
  verified_sha256?: string;
  lock_mode?: string;
  lock_reason?: string;
  lock_until?: string | null;
  // Who wrote the version, and its source.
  actor?: string;
  source_class?: string;
  redaction_reason?: string;
  /** `refused`: the text matches a deletion and is not returned. */
  withheld?: string | null;
  /** The record-time period the version stood for; `end` is null for the newest. */
  held_for?: { start: string; end: string | null } | null;
  /** When the retirement the version records took effect. */
  retired_at?: string | null;
  /** When the content starts to hold; null when it held from an unknown time until `valid_to`. */
  valid_from?: string | null;
  /** Where `valid_from` comes from, or would: `stated`, `anchor` or `first_write`. */
  valid_basis?: string | null;
  /** When the content stops holding; null while it still holds. */
  valid_to?: string | null;
  /** The version is a correction of a past period, written by `memory.amend`. */
  amend?: boolean;
}

/** Version-by-version timeline for a single memory key, newest first. `since` and `until`
 *  are record times that keep the versions recorded after the one and by the other, and
 *  `cursor` is the `next_cursor` of the page before, sent with the same period. A server
 *  that does not read one of the three names it in `ignored_args` and answers the newest
 *  versions: that is a failed read, not the period asked. */
export async function memoryHistory(
  id: Identity,
  memoryKey: string,
  limit: number = 10,
  period: { since?: string; until?: string; cursor?: string } = {},
  opts: RequestOpts = {},
): Promise<{ rows: MemoryHistoryEntry[]; next_cursor?: string | null }> {
  const sent = Object.fromEntries(Object.entries(period).filter(([, value]) => value));
  const out = await post<{ rows: MemoryHistoryEntry[]; next_cursor?: string | null; ignored_args?: string[] }>(
    "/v1/memory.history",
    { ...id, memory_key: memoryKey, limit, ...sent },
    opts.signal,
  );
  const ignored = (out.ignored_args ?? []).filter((name) => name in sent);
  if (ignored.length) throw new Error(`This server does not read ${ignored.join(", ")} on memory.history.`);
  return out;
}

export interface RelatedMemoryRow {
  memory_key: string;
  shared_entities: string[];
  overlap_count: number;
}

/** Memories that share entities with this one. */
export async function memoryRelated(
  id: Identity,
  memoryKey: string,
  topK: number = 5,
): Promise<{ results: RelatedMemoryRow[] }> {
  return post("/v1/memory.related", { ...id, memory_key: memoryKey, top_k: topK });
}

export interface LineageStep {
  step: string; // e.g. "extraction" | "promotion" | "consolidation"
  actor: string;
  ts: string;
  detail: string;
}

/** Trace back to the original write event + supporting learnings. */
export async function memoryLineage(id: Identity, memoryKey: string): Promise<{ steps: LineageStep[] }> {
  // Lineage is read by key alone (server/memory/app/dedup.py), so no user or session is sent.
  return post("/v1/memory.lineage", {
    org: id.org,
    namespace: id.namespace,
    agent: id.agent,
    memory_key: memoryKey,
  });
}

// ===== Deployment settings (platform admin) =====

export type SettingSource = "override" | "dashboard" | "env" | "env_file" | "settings_file" | "inferred" | "default";

/** Mirrors `server/insights/app/admin_models.py::SettingRow`. A secret's value is its length only. */
export interface SettingRow {
  name: string;
  env: string;
  value: unknown;
  default: unknown;
  source: SettingSource;
  // Takes a deployment-wide override while Loom runs; otherwise read once at startup.
  live: boolean;
  description: string;
}

/** Mirrors `SettingChange`: one recorded change, newest first in a history. */
export interface SettingChange {
  ts: string;
  actor: string;
  name: string;
  value: unknown;
  previous: unknown;
  // `override`: undo by setting `previous` back; another source was the changing
  // process's own value, undone with a reset. Null when the setting is one this build
  // lacks (the reset of a retired setting's override): nothing to undo.
  previous_source: string | null;
  cleared: boolean;
}

/** Mirrors `ClickHouseFloor`: the oldest ClickHouse replica's version against Loom's floor. */
export interface ClickHouseFloor {
  // Null when the version could not be read.
  version: string | null;
  // The oldest release Loom runs on: the version's line's patch where the floor names
  // the line, else the floor line's patch, e.g. "26.8.66.20".
  floor: string;
  // Null when the version is unread.
  admitted: boolean | null;
}

/** Mirrors `SettingsListOutput`. `clickhouse` and `notices` are absent from a server that
 *  does not report them. */
export interface SettingsList {
  settings: SettingRow[];
  clickhouse?: ClickHouseFloor | null;
  /** What holds for a value in force, by setting, whoever set it. */
  notices?: SettingWarning[];
}

/** POST /v1/admin/settings.list — every setting's value in force on the replica that answers. */
export async function adminSettingsList(opts: RequestOpts = {}): Promise<SettingsList> {
  return post<SettingsList>("/v1/admin/settings.list", {}, opts.signal);
}

/** Mirrors `SettingWarningSource`: a source a warning names. */
export interface SettingWarningSource {
  org: string;
  namespace: string;
  name: string;
  /** Seconds between the source's last two turns that ended without an error. */
  gap_seconds: number;
}

/** Mirrors `SettingWarning`: what a stored change means, or what holds while a value is in force. */
export interface SettingWarning {
  /** bound_shorter_than_turns · interval_reaches_bound · advice_unavailable ·
   *  receipts_refused_while_replica_down · fleet_not_ready. */
  code: string;
  setting: string;
  previous?: unknown;
  // As on `SettingChange`; absent or null on a warning that carries no value before.
  previous_source?: string | null;
  sources?: SettingWarningSource[];
  /** Sources outside the bound beyond the ones named. */
  more?: number;
  /** The server's sentence for the warning; empty or absent where the code says it. */
  text?: string;
}

/** A stored change: the setting's row after it (null after the reset of a setting the
 *  answering replica does not have), and its warnings (none from an older server). */
export interface SettingChanged {
  setting: SettingRow | null;
  warnings: SettingWarning[];
}

type SettingSetAnswer = { setting: SettingRow | null; warnings?: SettingWarning[] };

/** POST /v1/admin/settings.set — override a live setting, refused (409) unless `expected`
 *  is still the value in force. */
export async function adminSettingSet(name: string, value: unknown, expected: unknown): Promise<SettingChanged> {
  const out = await post<SettingSetAnswer>("/v1/admin/settings.set", { name, value, expected });
  return { setting: out.setting, warnings: out.warnings ?? [] };
}

/** POST /v1/admin/settings.set with `clear` — back to the environment's value or the default. */
export async function adminSettingReset(name: string, expected: unknown): Promise<SettingChanged> {
  const out = await post<SettingSetAnswer>("/v1/admin/settings.set", { name, clear: true, expected });
  return { setting: out.setting, warnings: out.warnings ?? [] };
}

/** POST /v1/admin/settings.history — recorded changes, newest first. */
export async function adminSettingsHistory(name = "", limit = 50, opts: RequestOpts = {}): Promise<SettingChange[]> {
  const out = await post<{ changes: SettingChange[] }>("/v1/admin/settings.history", { name, limit }, opts.signal);
  return out.changes;
}

/** Per-agent rollup over agent_events. Filters out sentinels server-side
 *  so the UI only sees real clients. Empty namespace = org-wide. */
export async function listConnectedAgents(
  id: Pick<Identity, "org"> & { namespace?: string; window_hours?: number },
  opts: RequestOpts = {},
): Promise<{ rows: ConnectedAgentRow[]; window_hours: number }> {
  const body: Record<string, unknown> = {
    org: id.org,
    window_hours: id.window_hours ?? 24,
  };
  if (id.namespace) body["namespace"] = id.namespace;
  return post("/v1/agents.connected", body, opts.signal);
}

/** Org-wide 24h LLM spend rollup (all namespaces in the org). For
 *  admin visibility into "what's this tenant burning across the
 *  whole org" without per-namespace summation. */
export async function getOrgBudgetStatus(id: Pick<Identity, "org">, opts: RequestOpts = {}): Promise<BudgetStatus> {
  return post("/v1/cost.budget_status", { org: id.org }, opts.signal);
}

export async function claimRelease(org: string, namespace: string, reason: string = ""): Promise<ClaimReleaseResponse> {
  return post<ClaimReleaseResponse>("/v1/admin/claim_release", { org, namespace, reason });
}

// ===== Read receipts =====

/** One read receipt (`server/insights/api/models_reads.py::ReceiptRow`): which item a request
 *  read, for whom and through which leg. A field an older server does not send is absent. */
export interface ReceiptRow {
  ts: string;
  receipt_id: string;
  /** "private": a mirror leg's, private work's or a reserved name's receipt, whose namespace
   *  reads "mirror" or "private". */
  store: "ordinary" | "private";
  request_id: string;
  operation: string;
  namespace: string;
  kind: string;
  item_key: string;
  version?: number | null;
  source_id?: string;
  leg?: string;
  credential_mode?: string;
  bot?: string;
  /** The reader. */
  actor?: string;
  /** The person the read was made for. */
  person?: string;
  /** The one principal the answer was addressed to; empty when the caller read for itself. */
  audience?: string[];
}

export interface AuditReadsInput {
  org: string;
  /** Unset: every namespace the caller administers in the org. */
  namespace?: string;
  /** Exact principals, at most 20. */
  actor?: string[];
  bot?: string;
  /** A subject or an email, as the reader, the person read for or a member of the audience. */
  person?: string;
  source_id?: string;
  item?: { kind: string; key: string };
  request_id?: string;
  run?: string;
  since?: string;
  until?: string;
  limit?: number;
  cursor?: string;
}

export interface AuditReadsOutput {
  rows: ReceiptRow[];
  /** The window read, as the server resolved it: a start before the receipts kept is moved up. */
  since: string;
  until: string;
  /** The call that reads the next, older page; absent on the last page. */
  next?: { op: string; arguments: AuditReadsInput } | null;
  /** The input fields the server did not read: a server a release behind names `run` and
   *  answers the receipts of every run. */
  ignored_args?: string[] | null;
}

/** POST /v1/audit.reads: one page of read receipts, newest first. A later page is read by
 *  sending the previous page's `next.arguments` as they are. */
export async function auditReads(input: AuditReadsInput, opts: RequestOpts = {}): Promise<AuditReadsOutput> {
  return post("/v1/audit.reads", input, opts.signal);
}

export interface RequestAlertsResponse {
  org: string;
  alerts: Array<{
    alert_namespace: string | null;
    requests: number;
    faults: number;
    ok: number;
    over_budget: number;
    failing: boolean;
    slow: boolean;
  }>;
  truncated: boolean;
}

export function getRequestAlerts(org: string, signal: AbortSignal): Promise<RequestAlertsResponse> {
  return post("/v1/admin/requests.alerts", { org }, signal);
}
