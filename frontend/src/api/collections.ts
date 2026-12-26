// The API client is split by plane behind the `api.ts` barrel, so a view's client rides
// in that view's chunk and the shell evaluates only the functions it calls. Importers
// still import from `api.ts`.
import { LONG_CALL_MS, post } from "../api";
import type {
  AttributionPreview,
  GrantRole,
  LabelPreview,
  LabelSettings,
  OptOutEntry,
  PersonGrouping,
  RequestOpts,
  SharedSettingsFields,
} from "../api";
import type { DocumentRulesOut } from "./knowledge";
import { COLLECTIONS_PAGE } from "../lib/collections";

// ===== Collections =====

export interface CollectionBudgetPolicy {
  daily_cost_cap_usd: number;
  daily_user_cost_cap_usd: number;
  budget_alert_inbox: string;
}

/** Change only the explicitly supplied spend policy fields of an administered collection. */
export async function setCollectionBudget(
  org: string,
  namespace: string,
  patch: Partial<CollectionBudgetPolicy>,
): Promise<CollectionBudgetPolicy & { namespace: string; changed: boolean }> {
  return post("/v1/collection.budget_set", { ...patch, org, namespace });
}

/** Mirrors `server/identity/api/models_collections.py::_CollectionEntry`. */
export interface CollectionEntry {
  namespace: string;
  /** The collection it sits in and inherits grants from; "" for a top-level one. */
  parent: string;
  /** A user's own `@me` collection: it takes no grant and is erased with its user. */
  personal: boolean;
  /** The caller's role there. */
  role: GrantRole;
  /** What it holds: its directory description; "" for none (and from a server a release behind). */
  description?: string;
  /** What it is called on screen; "" for none (then its name is shown). */
  title?: string;
  /** Live documents directly in this collection; unknown unless counts were requested. */
  document_count?: number | null;
  /** Whether the caller took it up, so the coding plugins' file hook offers its documents;
   *  null or absent states nothing. */
  in_sessions?: boolean | null;
  /** Its rules for its documents; null when it holds none or they were not read, absent
   *  from a server a release behind. */
  document_rules?: DocumentRulesOut | null;
  /** The date it is archived from, the namespaces that replace it (only those the caller
   *  reaches) and its down-rank factor; absent from a server a release behind. */
  archived_on?: string | null;
  preferred_namespaces?: string[];
  archived_down_rank_factor?: number | null;
  /** The namespaces an answer here reads when its request names none: whole to its admin,
   *  else only those the caller reaches; absent from a server a release behind. */
  assistant_default_namespaces?: string[];
  /** Its attribution opt-out list, oldest first; null unless the caller administers it. */
  attribution_opt_out?: OptOutEntry[] | null;
  /** "deny" when facet counts and group-by on its person facets are refused; null when it
   *  could not be read, absent from a server a release behind. */
  facet_person_grouping?: PersonGrouping | null;
  /** Whether people's writes into it are labelled from what their runs read; null when it
   *  could not be read, absent from a server a release behind. */
  label_person_writes?: boolean | null;
  /** The categories its mined decisions take; [] while it holds none, null when they were
   *  not read. */
  decision_categories?: string[] | null;
  /** Its label settings; null while each holds its default. */
  label_settings?: LabelSettings | null;
}

/** `collection.settings_set`'s answer: the archive as stored, the count of the call's
 *  change to the attribution opt-out list (null for none), and of its label change. */
export interface CollectionSettingsResult {
  namespace: string;
  changed: boolean;
  archived_on: string | null;
  preferred_namespaces: string[];
  archived_down_rank_factor: number | null;
  decision_categories?: string[];
  attribution_preview?: AttributionPreview | null;
  /** The labelling of people's writes as the call stored it; null when it sent none. */
  label_person_writes?: boolean | null;
  label_preview?: LabelPreview | null;
  label_settings?: LabelSettings | null;
  ignored_args?: string[];
}

/** POST /v1/collection.settings_set (ADMIN on the collection): change only the settings sent. */
export async function setCollectionSettings(
  org: string,
  namespace: string,
  values: SharedSettingsFields,
): Promise<CollectionSettingsResult> {
  return post("/v1/collection.settings_set", { ...values, org, namespace });
}

export interface CollectionListPage {
  collections: CollectionEntry[];
  next_cursor: string | null;
}

/** The collections the caller can read, by name, one page at a time. */
export async function listCollections(
  org: string,
  opts: { cursor?: string | null; limit?: number; includeDocumentCounts?: boolean } & RequestOpts = {},
): Promise<CollectionListPage> {
  const body: Record<string, unknown> = { org, limit: opts.limit ?? COLLECTIONS_PAGE };
  if (opts.cursor) body["cursor"] = opts.cursor;
  if (opts.includeDocumentCounts) body["include_document_counts"] = true;
  const r = await post<CollectionListPage>("/v1/collection.list", body, opts.signal);
  return { collections: r.collections ?? [], next_cursor: r.next_cursor ?? null };
}

export interface CollectionCreated {
  namespace: string;
  parent: string;
  /** False when the collection already existed: the caller's own by that name, or, with
   *  `deriveName`, the one the title already names under that parent. */
  created: boolean;
  /** Its title; "" for none (and from a server a release behind). */
  title?: string;
}

/** POST /v1/collection.create. With `deriveName` the server derives the name from the
 *  title and `namespace` is only what a server a release behind creates. */
export async function createCollection(
  org: string,
  namespace: string,
  opts: { parent?: string; description?: string; title?: string; deriveName?: boolean } = {},
): Promise<CollectionCreated> {
  return post("/v1/collection.create", {
    org,
    namespace,
    parent: opts.parent ?? "",
    description: opts.description ?? "",
    title: opts.title ?? "",
    derive_name: opts.deriveName ?? false,
  });
}

export interface CollectionDeleteResult {
  namespace: string;
  /** False when it was already deleted. */
  deleted: boolean;
  /** The erasure of what it held; `erasure.status` follows it. */
  erasure_id: string;
  /** `completed`, `failed` while the recovery worker retries it, or `in_progress` while
   *  another run of it is still at work. */
  erasure_status: string;
}

/** Delete a collection with what it holds: a purging erasure of its namespace, then it
 *  leaves the directory and the tree, and its children become top-level. The erasure runs
 *  inside the call, so it gets the long-call bound. */
export async function deleteCollection(org: string, namespace: string): Promise<CollectionDeleteResult> {
  return post("/v1/collection.delete", { org, namespace }, AbortSignal.timeout(LONG_CALL_MS));
}

/** POST /v1/collection.move (ADMIN): put a collection under `parent`, or "" to make it
 *  top-level. Its grants then follow the new parent's. */
export async function moveCollection(
  org: string,
  namespace: string,
  parent: string,
): Promise<{ namespace: string; parent: string; moved: boolean }> {
  return post("/v1/collection.move", { org, namespace, parent });
}
