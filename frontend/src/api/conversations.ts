// The API client is split by plane behind the `api.ts` barrel, so a view's client rides
// in that view's chunk and the shell evaluates only the functions it calls. Importers
// still import from `api.ts`.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

// ===== Conversations =====

export type ChatRole = "user" | "assistant" | "system" | "tool";

export interface ConversationHit {
  thread_id: string;
  msg_id: string;
  // Who spoke. Absent from a previous build's answer during a rolling upgrade.
  said?: "user" | "assistant";
  // Up to 200 characters centred on the first match; a cut end reads "…".
  content_excerpt: string;
  ts: string;
  namespace?: string; // populated on cross-namespace search
  // session:<id>#<n>, which conversation.get reads around. Absent from a previous build's
  // answer, whose hit opens its thread instead.
  ref?: string;
  title?: string;
  // Who wrote the session: "" when it is the caller, else the writer's name. Absent from a
  // previous build's answer.
  by?: string;
  // "evidence": a turn kept for memories from a session that was not recorded, so it has
  // no thread to open. Absent from a previous build's answer during a rolling upgrade.
  source?: "conversation" | "evidence";
  // Whether the caller may delete the hit's whole session. Absent from a previous build's
  // answer, which hides the delete.
  deletable?: boolean;
}

/** What conversation.search answers. A previous build answers neither note. */
export interface ConversationSearchAnswer {
  hits: ConversationHit[];
  /** One sentence saying why `hits` is empty. */
  empty_note?: string;
  /** More turns matched the words than one search scores: older matches were left out. */
  lexical_truncated?: boolean;
  /** The arguments the server did not apply: a previous build names `phrase` and `mine`. */
  ignored_args?: string[];
}

export type SearchScope = "this" | "all_mine";

/** Searched under the server's default mode, which fuses the words and meaning rankings. */
export async function searchConversations(
  id: Identity,
  query: string,
  opts: {
    /** Keep only the turns that hold this exact phrase. */
    phrase?: string;
    /** Only the sessions the caller wrote. */
    mine?: boolean;
    thread_id?: string;
    role?: ChatRole;
    top_k?: number;
    namespace_scope?: SearchScope;
    agent?: string;
  } = {},
): Promise<ConversationSearchAnswer> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    // Operator browse spans every agent's threads by default ("*"); an
    // explicit agent narrows to one.
    agent: opts.agent ?? "*",
    query,
    top_k: opts.top_k || 50,
    // Server default is "all_mine" (cross-namespace fan-out).
    ...(opts.namespace_scope ? { namespace_scope: opts.namespace_scope } : {}),
  };
  if (opts.phrase) body["phrase"] = opts.phrase;
  if (opts.mine) body["mine"] = true;
  if (opts.thread_id) body["thread_id"] = opts.thread_id;
  if (opts.role) body["role"] = opts.role;
  return post<ConversationSearchAnswer>("/v1/conversation.search", body);
}

export interface ConversationThreadSummary {
  thread_id: string;
  agent: string;
  msg_count: number;
  first_seen: string;
  last_seen: string;
  last_role: string;
  last_content_excerpt: string;
  title?: string;
}

export interface ConversationMessage {
  msg_id: string;
  /** The turn's writer; a thread read with agent "*" holds several. */
  agent: string;
  /** Who wrote the turn: "" for the caller, else the writer's name. Absent from a previous
   *  build's answer. */
  by?: string;
  role: ChatRole;
  content: string;
  ts: string;
  reasoning?: string;
  tokens?: number;
  run_id?: string;
  user_id?: string;
  metadata?: Record<string, unknown>;
}

export interface ConversationThreadDetail {
  found: boolean;
  thread_id: string;
  title: string;
  agent: string;
  msg_count: number;
  created_at: string | null;
  updated_at: string | null;
  messages: ConversationMessage[];
  /** The conversation.list cursor for the turns after these; absent at the end. */
  next_cursor?: string | null;
  /** Whether the caller may delete this session; absent from a previous build's answer. */
  deletable?: boolean;
}

/** Fetch one thread with its full message list, for the Conversations
 *  preview dialog. The server caps at 1000 messages per call. */
export async function getConversationThread(
  id: Pick<Identity, "org" | "namespace">,
  agent: string,
  thread_id: string,
  opts: { limit?: number } & RequestOpts = {},
): Promise<ConversationThreadDetail> {
  return post(
    "/v1/conversation.get",
    {
      org: id.org,
      namespace: id.namespace,
      agent,
      thread_id,
      include_messages: true,
      limit: opts.limit ?? 200,
    },
    opts.signal,
  );
}

/** One turn of a ref read. */
export interface SessionTurn {
  /** session:<id>#<n>: the turn's place in its session, as a search hit names it. */
  ref: string;
  said: "user" | "assistant";
  ts: string;
  /** Who wrote the turn: empty when it is the caller, else the writer's name. */
  by: string;
  content: string;
  /** The turn was longer than the read returns, and `content` is cut. */
  truncated: boolean;
}

/** What conversation.get answers for a `ref`: the hit's turn and its neighbours. */
export interface ConversationWindow {
  /** False when the ref's turn cannot be read: deleted, out of the caller's reach or held. */
  found: boolean;
  /** The ref's session. */
  thread_id: string;
  title: string;
  /** Where the turns come from: a recorded conversation, or the turns kept for memories. */
  source: "conversation" | "evidence" | "";
  /** The namespace the session was read in. */
  namespace: string;
  turns: SessionTurn[];
  /** Whether the caller may delete this session. */
  deletable: boolean;
}

/** POST /v1/conversation.get with a search hit's `ref`: its turn and `window` turns on each
 *  side (the server's default when unset), every agent's. The server looks for the session
 *  in the addressed namespace, then in the caller's others. */
export async function getConversationWindow(
  id: Pick<Identity, "org" | "namespace">,
  ref: string,
  opts: { window?: number } & RequestOpts = {},
): Promise<ConversationWindow> {
  return post(
    "/v1/conversation.get",
    {
      org: id.org,
      namespace: id.namespace,
      agent: "*",
      ref,
      ...(opts.window !== undefined ? { window: opts.window } : {}),
    },
    opts.signal,
  );
}

/** Cursor-paginated walk of one thread's messages. Pairs with
 *  conversation.get (which returns the first window); drives the
 *  Inspector dialog's "Load more" affordance on long threads. */
export async function listConversationMessages(
  id: Pick<Identity, "org" | "namespace">,
  agent: string,
  thread_id: string,
  opts: { cursor?: string | null; limit?: number } & RequestOpts = {},
): Promise<{ rows: ConversationMessage[]; next_cursor: string | null }> {
  const body: Record<string, unknown> = {
    org: id.org,
    namespace: id.namespace,
    agent,
    thread_id,
    limit: opts.limit ?? 100,
  };
  if (opts.cursor) body.cursor = opts.cursor;
  return post("/v1/conversation.list", body, opts.signal);
}

// The largest `offset` conversation.threads serves (its `le`); a larger one is a 422.
export const THREADS_MAX_OFFSET = 100_000;

/** Recent threads on a namespace. Drives the Sessions view's default
 *  landing surface so users with no query have somewhere to click. */
export async function listConversationThreads(
  id: Pick<Identity, "org" | "namespace">,
  opts: { agent?: string; window_days?: number; limit?: number; offset?: number; fields?: string[] } & RequestOpts = {},
): Promise<{ threads: ConversationThreadSummary[]; ignored_args?: string[] }> {
  // A server a release behind ignores `offset` and names it in ignored_args.
  return post(
    "/v1/conversation.threads",
    {
      org: id.org,
      namespace: id.namespace,
      agent: opts.agent ?? "*",
      window_days: opts.window_days ?? 30,
      limit: opts.limit ?? 20,
      ...(opts.offset ? { offset: opts.offset } : {}),
      ...(opts.fields ? { fields: opts.fields } : {}),
    },
    opts.signal,
  );
}

// ===== Learnings =====

export type LearningStatus = "pending" | "promoted" | "rejected";
export type ReviewDecision = "promote" | "reject" | "rewrite";
/** What a review decided. A rewritten curator draft is listed under the status `rejected`. */
export type ReviewOutcome = "promoted" | "rejected" | "rewritten";

export interface LearningEntry {
  candidate_id: string;
  memory_key: string;
  memory_type: string;
  proposed_value: unknown;
  // Supporters behind the candidate; for `assistant_turn`, the distinct end users.
  supporter_count: number;
  // `assistant_turn` rows: distinct sessions that stated the rule. Absent from a
  // server a release behind.
  supporter_sessions?: number;
  // `assistant_turn` rows: distinct principals that wrote the supporter rows; one
  // token can send many user_ids. Absent from a server a release behind.
  supporter_writers?: number;
  confidence_avg: number;
  supporters: string[];
  rationale: string;
  // Which producer filed it; `assistant_turn` is a rule a bot stated about itself.
  source_kind?: string;
  // What the candidate rests on, by its producer; for a `curator_draft` that answers a
  // missing-knowledge report, `report:` and the report's id.
  source_resource_id?: string;
  // The agent an `assistant_turn` rule is for, and the agent the fact of an accepted
  // `curator_draft` is stored under; "" otherwise.
  agent?: string;
  // `curator_draft` rows, and pending `live_operation` rows whose `proposed_value` carries
  // the golden parameters an approval adds: the server's hash of `proposed_value`, echoed
  // as `approvedSha256` to accept the draft; "" otherwise.
  content_sha256?: string;
  status: LearningStatus;
  proposed_at: string;
  decided_at: string | null;
  decided_by: string;
  decision_reason: string;
  // What was decided, "" while pending: `rewritten` for a curator draft whose reviewer
  // wrote the fact in their own text. Absent from a server a release behind.
  decision?: "" | ReviewOutcome;
  // The fact a rewritten curator draft left; "" otherwise.
  memory_id?: string;
}

export async function listLearnings(
  id: Pick<Identity, "org" | "namespace">,
  status: LearningStatus = "pending",
  limit: number = 50,
  // One producer's candidates only, such as `live_operation`; unset reads every producer.
  sourceKind?: string,
  opts: RequestOpts = {},
): Promise<{ rows: LearningEntry[] }> {
  return post<{ rows: LearningEntry[] }>(
    "/v1/learnings.list",
    {
      org: id.org,
      namespace: id.namespace,
      status,
      limit,
      ...(sourceKind ? { source_kind: sourceKind } : {}),
    },
    opts.signal,
  );
}

export async function reviewLearning(
  id: Pick<Identity, "org" | "namespace">,
  candidate_id: string,
  decision: ReviewDecision,
  reason: string = "",
  // To accept or rewrite a curator draft, or to approve a proposed live operation: the
  // `content_sha256` its list row served.
  approvedSha256?: string,
  // To rewrite a curator draft: the reviewer's own text of the fact.
  value?: string,
  // `signal`: a promotion that runs a live source's golden check takes a longer bound.
  opts: RequestOpts = {},
): Promise<{
  candidate_id: string;
  new_status: LearningStatus;
  promoted_to_shared: boolean;
  decided_at: string;
  /** What was decided, and after a rewrite the fact written. A server one release behind
   *  sends neither. */
  decision?: ReviewOutcome;
  memory_id?: string;
  /** For an accepted curator draft that answers a problem report: the report's id. A server
   *  one release behind sends none. */
  report_id?: string;
}> {
  return post(
    "/v1/learnings.review",
    {
      org: id.org,
      namespace: id.namespace,
      candidate_id,
      decision,
      reason,
      ...(approvedSha256 ? { approved_sha256: approvedSha256 } : {}),
      ...(value ? { value } : {}),
    },
    opts.signal,
  );
}

/** POST /v1/conversation.create: a thread row for a thread built by appends only, which
 *  conversation.update cannot title (it answers `updated: false`). */
export async function createThreadRow(
  id: Pick<Identity, "org" | "namespace">,
  agent: string,
  threadId: string,
  title: string,
): Promise<{ thread_id: string }> {
  return post("/v1/conversation.create", { org: id.org, namespace: id.namespace, agent, thread_id: threadId, title });
}

/** POST /v1/conversation.update: a thread's new title. */
export async function renameThread(
  id: Pick<Identity, "org" | "namespace">,
  agent: string,
  threadId: string,
  title: string,
): Promise<{ updated: boolean }> {
  return post("/v1/conversation.update", { org: id.org, namespace: id.namespace, agent, thread_id: threadId, title });
}

/** What conversation.delete answers. A previous build answers neither `status` nor
 *  `deleted_at`. */
export interface ThreadDeleted {
  total: number;
  /** "in_progress" or "failed": the delete has not finished, and Loom retries it. */
  status?: "in_progress" | "completed" | "failed";
  deleted_at?: string | null;
  erasure_id?: string;
}

/** POST /v1/conversation.delete: deletes the session for good, every agent's turns, when the
 *  caller is an admin of the namespace or wrote all of it (403 when they wrote part of it,
 *  404 when none). It sends `thread_id`, which every build reads, and the server asks for
 *  the id again as its confirmation. */
export async function deleteThread(
  id: Pick<Identity, "org" | "namespace">,
  agent: string,
  threadId: string,
): Promise<ThreadDeleted> {
  return post("/v1/conversation.delete", {
    org: id.org,
    namespace: id.namespace,
    agent,
    thread_id: threadId,
    confirm_thread_id: threadId,
  });
}
