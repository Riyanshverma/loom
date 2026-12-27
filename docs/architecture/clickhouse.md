# ClickHouse

Durable Loom state lives in ClickHouse, except document bytes in an optional
S3-compatible bucket and, under the Postgres memory authority, the Postgres tables: live
memory, knowledge state and the records beside them. The bucket is used with
`LOOM_DOCUMENT_OBJECT_STORE=s3`. ClickHouse holds projections of the live memory and
knowledge state Postgres holds; [storage authority](storage-authority.md#the-tables)
lists every Postgres table. Loom's ClickHouse databases are `loom` and `loom_telemetry`.
The canonical ClickHouse schema is [`schemas/schema.sql`](../../schemas/schema.sql),
dumped from a server with every migration applied; the Postgres schema is the journal in
`schemas/pg_migrations/`. The generated [schema reference](../reference/schema.md) lists
every ClickHouse table with its engine, keys, TTL and indexes. This page covers the
table families, how Loom uses engines, indexes and views, and how migrations run.

## Goals and non-goals

| Goals                                                                                     | Non-goals                                                                                                                                                 |
| ----------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| One engine for every plane (ClickHouse authority), so a read never joins across stores.   | Cross-table transactions. A primary row lands first; derived rows follow.                                                                                 |
| Every row names its tenant, writer (`actor`) and content (`content_sha256`).              | Transaction-time history on every table. The version mirrors, which a past-time read reads, cover `loom.memory`, `loom.shared` and `loom.memory_records`. |
| Mutable state as append-only versions: a write is an INSERT, a read is deterministic.     | In-place updates on the request path. Updates are new versions or batched background folds.                                                               |
| Nothing that holds memory content expires unless its writer or the operator asked for it. | Default retention on facts, documents, conversations or the graph.                                                                                        |
| Every table classified for erasure.                                                       | A compliance guarantee.                                                                                                                                   |

## Table families

"Written by" names the code or [worker](../reference/workers.md) that inserts rows.
Retention is in [Partitioning and TTL](#partitioning-and-ttl).

| Family                       | Main tables                                                                                                                                                                                                                                                                                                     | Written by                                                                                                                                     |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| Memory facts                 | `memory`, `memory_versions`, `shared`, `shared_versions`, `working_memory`                                                                                                                                                                                                                                      | `memory.set`, `memory.bulk_set`, lifecycle ops, `working_memory.*`; `memory_versions_mv` fills the history                                     |
| Memory embeddings            | `memory_embeddings`, `memory_reinforcement`, `memory_term_freq`, `memory_doc_stats`, `memory_spelling_freq`                                                                                                                                                                                                     | The same write paths (`build_embedding_row`); `embedding_worker` fills stubs; `usage_fold`; refreshable views for BM25 and the spelling counts |
| Evidence and chunks          | `memory_evidence`, `memory_chunks`, `memory_chunk_sources`, `memory_belief_sources`, `session_summaries`, `derived_facts`                                                                                                                                                                                       | `set_from_messages` projections, consolidation                                                                                                 |
| Records and taxonomy         | `memory_records`, `memory_record_versions`, `memory_record_fields`, `memory_record_conflicts`, `memory_schemas`, `memory_schema_fields`, `categories`, `memory_categories`                                                                                                                                      | `memory.record.*`, `namespace.*`, category assignment                                                                                          |
| Write-path state             | `memory_extraction_queue`, `memory_projection_failures`, `memory_drops`, `blacklist`, `blacklist_version`, `conflict_allowlist`, `learnings_queue`, `consolidation_runs`, `memory_ask_precedents`                                                                                                               | Deferred extraction, fail-open projections, `blacklist.*`, `conflicts.resolve`, `memory.consolidate`, `memory.ask`                             |
| Knowledge                    | `documents`, `document_blobs` (uploaded originals), `chunks`, `chunk_supersessions`, `chunk_term_freq`, `chunk_terms` (the postings), `chunk_vectors` (the index table)                                                                                                                                         | `knowledge.add`; `chunk_term_freq_mv`, `chunk_context_term_freq_mv`, `chunk_terms_mv`                                                          |
| Conversations                | `conversations`, `conversation_threads`, `conversation_embeddings`                                                                                                                                                                                                                                              | `conversation.*`; `conversation_titler`, `conversation_embed_repair`                                                                           |
| Entity graph                 | `entity_edges`, `entity_degree`, `entity_triples`, `entity_edge_memories`, `entity_edge_rows`, `entity_triple_memories`, `entity_triple_rows`, `entity_type_rows`, `entity_vectors`, `entity_summaries`, `entity_canonical_map`, `entity_name_keys`, `entity_decisions`, `entity_communities`, `operator_edges` | The `memory.set` after-write projection, `entity_extractor`, `entity_communities`; `entity_degree_mv`                                          |
| Code index                   | `code_files`, `code_chunks`, `code_symbols`, `code_edges`, `code_pr_history` and the other `code_*` tables                                                                                                                                                                                                      | `code_ingest`, the `code_scip_*` workers, `code_pr_history`, `code_embed_recovery`, `code_summary`, `code_graph_stats`                         |
| Tracker                      | `qa_sources`, `qa_item_embeddings`, `qa_link_candidates`, `qa_test_daily`, `qa_rollup_days`, `qa_fail_hours`                                                                                                                                                                                                    | `tracker.source.add`, `tracker_embed`, `tracker_links`, `tracker_test_daily`                                                                   |
| Runs, tasks, briefs          | `agent_runs`, `run_state`, `agent_turn_usage`, `session_outcomes_by_user`, `procedure_runs`, `tasks`, `task_events`, `task_leases`, `agent_run_claims`, `task_inboxes`, `session_briefs`, `session_brief_marks`, `context_blobs` and neighbours                                                                 | `run.*`, `task.*` / `inbox.*`, `session.brief_*`, `context.offload`, `reflection_distill`                                                      |
| Namespaces, auth, governance | `namespaces`, `namespace_grants`, `namespace_policies`, `namespace_types`, `namespace_snapshots`, `namespace_calibration_*`, `service_accounts`, `user_state`, `revoked_tokens`, `signing_keys`, `auth_attempts`, `runtime_overrides`, `oauth_state`, `idempotency`, `policy_decisions` and neighbours          | `namespace.*`, `grants.*`, sign-up and claim flows, `recalibration`, the idempotency cache                                                     |
| Telemetry, audit, cost       | `events`, `agent_events`, `agent_cost_rollup_daily`, `audit_log`, `audit_checkpoints`, `search_trace_log`, `write_trace`, `memory_exposures`, `read_receipts`, `memory_usage_events`, `memory_usage_totals`, `memory_served_daily`, `code_search_trace`, `worker_status` and neighbours                         | The events stream, the op ledger, `observability/audit.py`, `audit_verifier`, the supervisor                                                   |
| Service levels               | `loom_telemetry.sli_minute` (its own database: telemetry Loom derives from its tables lives outside `loom`)                                                                                                                                                                                                     | `sli_minute_refresh`, once a minute over the `agent_events` request rows with an SLO class                                                     |
| Erasure                      | `erasure_requests`, `erasure_reversals`                                                                                                                                                                                                                                                                         | `erasure.request`, `erasure_recovery`, `memory.restore`                                                                                        |
| Provider caches              | `embedding_cache`, `llm_response_cache`                                                                                                                                                                                                                                                                         | The embedder and LLM client wrappers                                                                                                           |

**Why the SLI rollup has its own database.** `loom` holds what Loom serves; derived
operational telemetry stays outside it, so a dashboard or alert user gets `SELECT ON
loom_telemetry.*` without any grant on the database that holds memory, and the rollup can
be paused (`SYSTEM STOP VIEW` / `SYSTEM START VIEW` on its refresh), truncated and
refolded, or given its own retention without touching `loom`. A refold is `SYSTEM STOP
VIEW loom_telemetry.sli_minute_refresh`, `TRUNCATE TABLE loom_telemetry.sli_minute` (its
sentinel goes with it), then `SYSTEM START VIEW`; stopping first matters, since a refresh
that commits after the truncate writes a new sentinel and the refold never starts. It
reads the last 31 days of the ledger only, an hour per refresh, so it takes about 12 hours
and `loom.sli.rollup_lag_s` shows how far it is; a deployment that wants the longer
history backs `loom_telemetry` up too. Do not drop the view: migration 045 is journaled as
applied, so nothing recreates it. The cost is one more database: the setup SQL grants the
migrating user `CURRENT GRANTS ON loom_telemetry.*`, and preflight names that grant when
it is missing.

**State outside ClickHouse.** Under the Postgres memory authority, Postgres holds the
tables [storage authority](storage-authority.md#the-tables) lists. Uploaded document
originals are rows of `document_blobs`, addressed per namespace by SHA-256
(`server/knowledge/store/blobs.py`); with `LOOM_DOCUMENT_OBJECT_STORE=s3` each row is
the catalog entry of an object in an S3-compatible bucket, which holds the bytes
([knowledge](../features/knowledge.md#where-originals-are-stored)). The token signing
keys (`signing_keys`), sign-in attempt counts (`auth_attempts`) and admin runtime overrides
of rate limits, latency budgets and live settings (`runtime_overrides`), all three kept in
Postgres instead under the Postgres authority, graph-walk marks (`graph_projections`: the
projections in flight and each namespace's last graph write, kept in Postgres instead under
the Postgres authority), the write keys (`namespace_write_keys`: when a namespace's identity
decisions last changed, and on ClickHouse alone its last write) and, on ClickHouse alone,
the supervisor lease are in ClickHouse too, so a new Loom pointed at this ClickHouse (and
its Postgres, under the Postgres memory authority), and the document bucket while rows name
objects in it, gets every feature back. On the filesystem: the code plane's git mirrors
under `var/code_repos`, a cache of the remotes ClickHouse records that a host without them
re-clones. The root secrets are in the env: `LOOM_SEALING_SECRET` (or a key manager's
`LOOM_SEALING_KMS_KEY`), which seals the signing keys, the audit key and stored
credentials, and `LOOM_JWT_SECRET`, which signs tokens. Process caches and file locks are
listed in [system overview](system-overview.md#deployment-topology).

## Conventions every table follows

- **Identity prefix.** Tenant rows lead the sort key with the identity tuple, and every
  read filters on it, so the primary index prunes other tenants' granules first. A
  per-namespace erasure, snapshot or retention override is one key range, not a scan.

  | Column       | Meaning                               | Default |
  | ------------ | ------------------------------------- | ------- |
  | `org`        | Tenant boundary; required             | —       |
  | `namespace`  | Unit of sharing and grants; required  | —       |
  | `agent`      | Writer agent; required on memory rows | —       |
  | `user_id`    | End user the row is about             | `'-'`   |
  | `session_id` | Session the row came from             | `'-'`   |

  `'-'` means "not applicable" and is stored; `'*'` is a read-time wildcard, never
  stored. Tables that are not per agent (code index, tasks, namespace config) key on
  `(org, namespace, …)` or `(org, inbox, …)`. Memory tables add `run_id`. The server
  stamps `actor` and `source_class` on memory writes
  ([system overview](system-overview.md#the-identity-tuple)).

- **`LowCardinality(String)`** for `org`, `namespace`, `agent`, model names, statuses and
  event kinds.
- **Append, then collapse.** Mutable state is a `ReplacingMergeTree`; writers insert a new
  row with a higher version and reads use `FINAL`. Mutations stay off the request path.
- **Waited inserts.** A write that a later read depends on is sent with
  `wait_for_async_insert = 1`, so it is written when the insert returns: committed
  (`async_insert = 0`, the client's session default) or batched
  ([batched inserts](#batched-inserts)). Fire-and-forget telemetry and an op's audit row are
  sent with `async_insert = 1, wait_for_async_insert = 0`.
- **Times are UTC.** `DateTime` columns carry no zone of their own, so the server
  client and the migration runner pin `session_timezone = 'UTC'` and bind aware params
  in UTC: a server whose `<timezone>` is something else reads and writes the same
  instants.
- **Retries never duplicate.** An insert carries an `insert_deduplication_token` from
  the batch and a per-batch nonce (`insert_dedup_token`), so a retry after a dropped socket
  lands the batch once. An async insert is deduplicated by that token only, never by
  content, so two identical rows in one flush window both land. The token takes the
  deduplication switch of the mode its statement is sent in (`dedup_settings`): an insert
  given batched settings under a lease, or into a table whose writes carry unknown
  columns, is sent synchronously and deduplicated as a synchronous one. A caller that
  passes its own token names the row's identity instead, so two writers of one row land it
  once: `conversation.save_message` writes a new transcript row this way. An
  `INSERT … SELECT` whose retry selects again what is left, such as a page of a source's
  link retraction, is sent with no token (`execute(dedup=False)`): ClickHouse names each
  block of a tokened insert by its index, so a retry after an attempt that committed some
  blocks would drop as many of its own, whatever they hold. The retraction's retry starts
  at the page a cut attempt was in, and its link statement writes again the tombstones
  that attempt committed on the page, so their end rows land even when the view's block
  was lost ([writing links](links.md#writing-links)).

### Batched inserts

A committed insert makes one part, so a table written on every request makes parts at
the request rate, and merges fall behind ("too many parts"). The rows written on every
request or by every process on a short interval are batched inserts, sent with
`async_insert = 1, wait_for_async_insert = 1` (`server/core/ch_writes.py`). They fall in
two groups:

- **Switched by `ch_batched_inserts`** (`batched_insert_settings`): `audit_log` (but for an
  op's audit row, below), the `conversations` turns of `conversation.append` and
  `conversation.compact`'s summary turn, the turn `conversation.save_message` rewrites when
  deduplication dropped its first write, the `conversation_embeddings` rows
  (`conversation.append`, `conversation.save_message`, `conversation.compact`; under the
  width rule below), the `agent_events` flush, `memory_webhook_outbox`, `memory_evidence`,
  `memory_belief_sources`, `policy_decisions`, `operator_edges` and a brief deletion's
  `session_briefs` row (with the `session_brief_revisions` row its view writes). A brief
  save is committed (`mirrored_insert_settings`): it inserts under the brief's claim,
  which it holds until the insert is answered. `memory_webhook_attempts` stays committed:
  one worker writes it twice a pass, one insert after the other, so batching would save no
  parts.
- **Waited async inserts either way** (`async_insert_settings`): `auth_attempts`, the policy
  witness's `agent_events` and `memory_exposures` rows, `memory_projection_failures`, the
  graph Undo markers, the `namespace_write_marks` flush, the usage-event flush, the
  carry-acknowledgement publish and withdraw, every waited entity-graph insert
  (`memory.set`, `memory.bulk_set`; `graph_insert_settings` with `wait=True`) and the
  `entity_edge_rows` and `entity_triple_rows` row links those writes send before their edges
  and triples, `memory.bulk_set`'s `entity_type_rows`, a follow plan's successor inserts
  (`entity_triple_memories`, `entity_triple_rows`, `entity_triples`), the
  `memory_served_daily` rows of an agent read, the `read_receipts` row of a catch-up
  position ([catch-up cursors](read-receipts.md#catch-up-cursors)), and the read batch's
  sender, which sends the `read_receipts` and `memory_exposures` rows of each half second
  per process in one insert a table and so holds one connection whatever the read rate
  ([read receipts](read-receipts.md#cost)).

ClickHouse collects the concurrent inserts into one table in one part per partition and
answers each once those parts are written. On return the row is as durable and as visible as
a committed insert's, and a caller's next insert lands in a later part, so the order of one
caller's writes holds. The buffer is ClickHouse's, so a Loom process that stops loses
nothing it acknowledged. A flush that fails as a whole fails every insert waiting on it; a
retry of any of them lands once, under its own token. Each insert waits between
`ch_batched_insert_wait_min_ms` (writes are sparse) and `ch_batched_insert_wait_max_ms`
(under load) for others to join it, and holds its pooled connection for the wait. The insert
sends `async_insert_use_adaptive_busy_timeout = 1` so these bounds hold whatever the server
profile sets; with it off, every flush waits the full maximum. Under steady load a table
gets about 1000 / `ch_batched_insert_wait_max_ms` parts a second per ClickHouse node, insert
shape (ClickHouse keeps one buffer per column list and settings) and partition written: more
when a buffer fills before the wait ends, at most one per insert when writes are sparse:
inserts further apart than `ch_batched_insert_wait_min_ms` make one part each. The insert
also sends `async_insert_max_query_number = 10000`, so at high rates the window, not
ClickHouse's default of 450 statements, decides the flush.

Two windows: the usage-event flusher and shutdown drain, the write-mark flush, the
`memory_served_daily` rows and the read batch's sender wait up to
`ch_batched_insert_background_wait_max_ms` (200 ms, ClickHouse's own default), so they
collect more rows per part. Every other batched or waited async insert waits at most
`ch_batched_insert_wait_max_ms` (50 ms), the `agent_events` timer flush included
(`flush_now` waits for a flush in flight), and so does a usage-event flush a request makes
because the buffer is full. The two windows are two insert shapes, so they fill separate
buffers.

ClickHouse's own target is about one insert, one part, a second per table, with 1,000 rows
or more per insert. These windows stay well short of it; they cut the part rate from one per
insert to the rate above. Batching trades latency for parts: each waited insert adds up to
its window, and holds its pooled connection meanwhile. A sustained R_request request-path
and R_background background batched inserts a second therefore hold at least R_request ×
`ch_batched_insert_wait_max_ms` / 1000 + R_background ×
`ch_batched_insert_background_wait_max_ms` / 1000 connections: 100 `conversation.append` a
second, two batched inserts each, hold at least 100 × 2 × 50 / 1000 = 10. That is a lower
bound: a waiting insert holds its connection for the window and then the flush and part
write, which queue up and grow under load. A `memory.set` waits on its audit row, the outbox
row in a webhook namespace and `carry_acks` on a carried write. A revision that names two or
more entities also waits on its entity-graph projection, whose two legs run side by side:
the `entity_edge_rows` links when the write's result names its row, then the `entity_edges`
and `entity_edge_memories` inserts; and the `entity_triple_rows` links, then the
`entity_triples` and `entity_triple_memories` inserts. A first write projects after its
answer. `memory.set_from_messages` waits on about ten. The entity-graph inserts are waited
async inserts, so `ch_batched_inserts = false` leaves them holding connections: a process
taking mostly memory or bulk writes sizes its pool for them either way, or lowers
`ch_batched_insert_wait_max_ms`. One process taking 200 writes a second, two batched inserts
each (`bench/write_rate.py --target client`), refused 3,367 of 12,000 writes with 503
`OVERLOADED` at `ch_pool_maxsize = 20`, the formula's bound, and none at 40 or 64; that is
one run on one host, so read it as an order of magnitude. Size `ch_pool_maxsize` at three
times the bound or more, plus the process's other statements: the default 64 holds three
times the bound for about 300 request-path batched inserts a second, with about 20
connections left for other statements. A process above that rate either raises
`ch_pool_maxsize` or sets `ch_batched_inserts = false`; lowering
`ch_batched_insert_wait_max_ms` also frees connections
([troubleshooting](../operations/troubleshooting.md)).

`ch_batched_inserts` (live, on by default) switches batching off for the first group
above: off, those inserts are committed, one part each. The second group waits on the
same bounds either way, and fire-and-forget inserts are unchanged. Turn it off
(`LOOM_CH_BATCHED_INSERTS=false`) on a process whose write rate exhausts the pool as
above and whose pool cannot grow, or on a deployment with little traffic where latency
matters more than parts: with writes too sparse to share a part, each insert still waits
`ch_batched_insert_wait_min_ms`.

An op's audit row, which the transport writes after the handler (`audit.emit_unawaited`),
takes a waited insert's window but is sent with `wait_for_async_insert = 0`
(`unawaited_insert_settings`), whatever `ch_batched_inserts` says. ClickHouse answers once
the row is in its queue, so the call holds its connection for the send alone and does not
wait for the flush, and the row lands when a waited one would. A flush that fails loses the
row with no error to the call; ClickHouse records it in `system.asynchronous_insert_log`.
chDB has no queue, so Loom Lite writes the row in a task after the answer
([Loom Lite](loom-lite.md)).

The `memory_exposures` row a read writes after its answer joins the read batch
(`server/memory/app/read_batch.py`): the process's sender sends the rows of each half second
in one insert, so no read waits for its row or holds a connection for it. A row lands about
half a second after its answer, later when the process stalls or the store is slow, so
nothing orders it before an erasure the caller asks for next: a row that lands between the
erasure's delete and its residue census fails the erasure, which completes when run again,
and one that lands after the census stays until the next erasure of its scope or the table's
TTL. The hourly roll-up that `memory.exposure_summary` reads
(`memory_exposure_breadth_hourly_refresh`) takes only rows at least ten seconds old, so a
row that lands within ten seconds of its read reaches it. A read that a `breadth_within`
rule counts writes its row before its answer instead (the policy witness above).

ClickHouse keys the async buffer by table, statement shape, settings and user, so one
flush can hold rows from several orgs, and one row that fails (a vector of the wrong
width, code 190) fails the flush for every caller in it. An embedding row is batched only
when its coded width equals `embedding_dim`, and a `conversation_embeddings` row whose
shared flush failed with code 190 is sent again, committed; the other batched tables
carry no coded vector.

These tables stay committed:

- **Version rows** of `memory`, `memory_embeddings`, `shared`, `session_summaries` and
  `entity_summaries`: their fenced `INSERT … SELECT FROM input()` ([rolling
  upgrades](rolling-upgrades.md)) cannot be buffered. Under the Postgres authority the
  `memory` and `memory_embeddings` rows of committed writes are batched by Loom instead:
  each process sends every commit queued since its last flush in one committed insert per
  table, at most 1000 / `pg_publish_interval_ms` a second, a part for each partition its
  rows span ([publication](storage-authority.md#publication)).
- **`entity_canonical_map`, `user_state`, `namespace_visits`** (partitioned by `org`) and
  **`working_memory`** (by `org` and `namespace`): a shared flush still makes a part per
  partition, and one that spans more than `max_partitions_per_insert_block` partitions would
  fail every insert waiting on it. So would one of the vector index tables
  (`chunk_vectors`, `memory_vectors`, the [class graph tables](#the-class-graph-tables)),
  partitioned by namespace and model: each of their committed inserts spans at most 100
  partitions.
- **`memory_ask_precedents`**: a precedent's answer quotes memory content, and it is written
  after the request returns, where no erasure waits for it. A batch wait would widen the
  window in which a precedent lands after an erasure removed its sources.
- **Rows with a `Quantized`-coded vector** (`entity_vectors`, `memory_chunks`): the codec
  refuses a vector of another width when the part is written (code 190), so one
  mis-sized row would fail every other insert in its flush.
- **A `conversation_embeddings` row that could be mis-sized**
  (`embedding_insert_settings`): the row is batched when the column is plain, or when it
  is coded at the served model's `embedding_dim` and the vector has that width (an empty
  vector is padded to it). Without a reading of the column, or while the width the
  column was coded at differs from `embedding_dim` (a model change before its rebuild,
  or a rebuild this process has not read yet), the row is committed. A batched row
  whose flush another process's stale-width row failed is sent again, committed.
- **A write whose token names the row's identity** (`conversation.save_message`): a
  replicated table keeps the tokens of committed and of buffered inserts apart, so every
  writer of one identity sends it the same way.

## Engines and why

| Engine                                             | Used for                                                                                                                                                                                                                                                                          | Why                                                                                   |
| -------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| `ReplacingMergeTree(version)`                      | Mutable rows: `memory`, `memory_embeddings`, `shared`, `working_memory`, the `code_*` index, tasks, config                                                                                                                                                                        | An update is an INSERT of a whole row; `FINAL` keeps the newest per key. No locks.    |
| `ReplacingMergeTree(created_at)` or `(updated_at)` | Rows written once per key: `memory_evidence`, `memory_chunks`, caches, `idempotency`, `namespaces`                                                                                                                                                                                | The same collapse, versioned by the row's own timestamp.                              |
| `ReplacingMergeTree` with no version               | `memory_versions`, `code_symbol_ids`, `code_symbol_names`                                                                                                                                                                                                                         | `version` or the full identity is in the sort key, so only exact re-inserts collapse. |
| `MergeTree`                                        | Append-only logs: `events`, `agent_events`, `audit_log`, `conversations`, `task_events`, `entity_edges`, traces                                                                                                                                                                   | Rows are facts about a moment.                                                        |
| `SummingMergeTree`                                 | Counters: `entity_degree`, `memory_usage_totals`, `memory_served_daily`, `code_unit_signal`                                                                                                                                                                                       | A counter is an INSERT of a delta, never a read-modify-write.                         |
| `AggregatingMergeTree`                             | Non-additive rollups: `memory_term_freq`, `memory_spelling_freq`, `chunk_term_freq`, `code_term_freq`, `session_term_freq`, `agent_cost_rollup_daily`, `memory_exposure_breadth_hourly`, `query_nodes`, `namespace_write_marks`, `subject_last_seen`, `loom_telemetry.sli_minute` | Partial aggregate states (a distinct count cannot be summed), finished with `-Merge`. |
| `KeeperMap`                                        | `control_state`, the migration lock `loom._migration_lock` (and, outside the Postgres authority, `task_leases`, `agent_run_claims`, `oauth_signin_state`, `upstream_budgets_km`, the `workers_supervisor` lease, the claims and the compiler-tier `scip_entry:*` keys)            | Linearizable compare-and-swap across processes.                                       |

**One `keeper_map_path_prefix` per deployment.** The KeeperMap paths are fixed in the
migrations (`/loom/migration_lock`, `/loom/instances`, `/loom/control_state`,
`/loom/task_leases`, `/loom/agent_run_claims`, `/loom/graph_projections`,
`/loom/namespace_write_keys`), and
ClickHouse puts them under the server's `keeper_map_path_prefix`. Two deployments whose
ClickHouse servers share a Keeper and a prefix share these keys: one migration lock and,
under ClickHouse-only, one workers lease and every claim between them. Give each deployment
its own prefix.

**Why `ReplacingMergeTree` for mutable state.** `ALTER … UPDATE` rewrites whole parts
asynchronously with no read-your-write guarantee. Lightweight `UPDATE` writes patch parts
that every later read must apply, and switches off the quantized-codes read
([vector storage](#vector-storage)). A version row is one INSERT, visible to the next
`FINAL` read, with its history in the mirror. The price is the write rule below and the
`FINAL` cost, which the identity prefix keeps to one tenant's granules.

On the memory tables `version` is a wall-clock nanosecond stamp
(`server/memory/store/rows.py`, `next_version`), so two replicas' versions compare, at the cost
of bounded clock skew. Configuration tables version on `updated_at`, `created_at` or
`version`.

## The FINAL write rule

An update, tombstone, restore, touch, lock or promotion is an INSERT of a complete row
with a higher `version`. **A version row must carry every persisted column.** ClickHouse
fills an omitted column with its DDL default, and under `FINAL` that default replaces the
real value for every reader. Use the builders in `server/memory/store/rows.py`:

| Builder                                                 | Table                                   | Behaviour                                                                                                                          |
| ------------------------------------------------------- | --------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `build_memory_version_row(existing, **changes)`         | `memory`                                | Copies every column in `MEMORY_PERSISTED_COLS`, applies the changes, keeps the stored `value` bytes.                               |
| `build_revision_row(existing, new)`                     | `memory`                                | A new value over the live row: carries usage, lineage, identity, lock and expiry; resets `REVISION_RESETS`; keeps the attestation. |
| `build_first_version_row(new, now=…)`                   | `memory`                                | Completes a first write with the DDL defaults (`FIRST_VERSION_DEFAULTS`), so every first version passes the insert funnel's check. |
| `insert_memory_versions(rows)` (`inserts.py`)           | `memory`                                | The only `loom.memory` insert: refuses a row missing a persisted column or naming an unknown one, then inserts committed.          |
| `build_embedding_row(**columns)`                        | `memory_embeddings`                     | Full row from `EMBEDDING_PERSISTED_COLS` defaults; an unknown column raises; fills `content_excerpt_lemma` and a fresh `version`.  |
| `build_session_summary_row`, `build_entity_summary_row` | `session_summaries`, `entity_summaries` | The same pattern.                                                                                                                  |

A new column goes into the builder's column set and every projection that feeds it, in
the same change. `MATERIALIZED` columns (`content_excerpt_lc`, `content_excerpt_stem`,
`value_preview`, `value_len`) must not appear in an insert. Other versioned tables
(`namespaces`, `code_summaries`) read the full row before re-inserting it.

A document's source link and source date are stored once, in `metadata` on
`loom.documents` and `doc_metadata` on `loom.chunks`, and three `MATERIALIZED` columns
read them there:

| Column                       | Reads                                                                                                                          |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `loom.documents.source_link` | the `source_link` key of `metadata`; `''` for none                                                                             |
| `loom.documents.dated_at`    | the `source_modified_at` key of `metadata` as a UTC time from 1970-01-01 up to 2100-01-01; any other value reads `ingested_at` |
| `loom.chunks.dated_at`       | the same over `doc_metadata` and the chunk's `ingested_at`                                                                     |

`dated_at` holds a document's date: its source date when it has one, else its write
time. A value in the metadata that is no time, or one outside the range, never fails an
insert. No sort key, partition key or TTL names the columns. One bloom filter skip index,
`source_link_bloom` (migration 440), names `source_link`, so `knowledge.source.locate`
finds the documents that store a link without reading every granule of the namespace
([check a link](document-sources.md#check-a-link)). A part written
before the columns existed computes them on read until a merge writes them
([rolling upgrades](rolling-upgrades.md#the-rules), the rule on a document's source
link and source date).

Two query rules keep `FINAL` correct. The first holds for the fact leg's head test too,
which reads without it ([the fact leg's head test](#the-fact-legs-head-test)):

- Filter identity columns in `PREWHERE` or before `FINAL`; keep row-state predicates
  (`tombstoned_at`, `status`, expiry, validity) in `WHERE` after `FINAL`. A state
  predicate before the collapse drops the tombstone and brings back the version under it.
- Never alias an expression with the name of a column it filters on
  (`SELECT toString(memory_id) AS memory_id … WHERE memory_id IN …`). The `WHERE` resolves
  to the alias and silently matches nothing. `tests/unit/test_sql_alias_shadow.py` fails
  the build on this pattern.

A read of several memory keys (`memory.bulk_get` and every caller of
`get_many_by_keys`) locates the heads under `FINAL` and fetches them by
`(memory_id, version)` without it, which is two statements and not one snapshot. A key
rewritten while the read runs is returned at the version the read last located: a
located version the fetch does not return is located again, at most three times
(`server/memory/store/relocate.py`). With `LOOM_CH_READ_YOUR_WRITES` on (the default)
that locate reads with sequential consistency ([read-your-writes](#read-your-writes)),
so a replica that trails does not name an older head, or none, for a live key. A key
deleted meanwhile is left out, and a key rewritten before every fetch answers 503
`BACKEND_UNAVAILABLE`.

Four page reads locate and fetch the same way and do not locate again: `memory.list` by
recency, `conflicts.list`, `memory.related` and the newest rows of `memory.inspect`. The
fetch names the located version, so a key written again while the read runs is served at
the version the read located. A located version the fetch does not return is left out of
the answer: it was merged away under a newer version of its key, or erased, between the
two statements, or, for `conflicts.list` and `memory.related`, which do not read with
sequential consistency, and for `memory.inspect`, which does only when the Postgres
authority's barrier sends it to sequential reads (a delivery owed, a write within the
window, or a Postgres that does not answer; [storage authority](storage-authority.md)),
the fetch ran on a replica that does not hold it yet
([read-your-writes](#read-your-writes)). The next read lists a key that is still live
at its head. What a caller pages by comes from the located rows: `rows_read` and
`truncated` of `memory.list` and `next_before_version` of `conflicts.list` count a row
that was left out, so a page can hold fewer rows than its limit and the next page starts
where the located one ended. `conflicts.list` and `memory.inspect` do not fetch a high
row's value and list every high row they located; `memory.list` fetches a high row's
preview with the page's and leaves the row out like any other.

## Content hashes

`content_sha256` on `loom.memory` is the SHA-256 of the value's canonical JSON. It is used
for:

- **Optimistic concurrency.** `memory.set` and `memory.update_by_id` accept
  `if_match_sha256`; a mismatch answers 409 `PRECONDITION_FAILED`. The hash rides
  `memory.get`, `memory.get_by_id` and `memory.set` responses.
- **Attestation binding.** `verified_sha256` records the bytes someone attested. A
  revision keeps `verified_by` and `verified_at`, but the hashes no longer match, so
  readers derive "stale" from the pair. `confirmed_at`, when somebody last said that the
  bytes are still true, goes with the bytes: a revision that changes them clears it.
- **Audit.** Every write that creates or changes memory leaves one hash-only
  `audit_log` row (key, id, hash, actor, source class, verdict; never the value, and no
  hash of a `high` row's value).

A code chunk's id is a UUIDv5 over its path, scope and content hash, so an unchanged chunk
re-ingests to the same row.

## Sort keys

After the identity prefix, a sort key serves the table's dominant read:

| Table               | `ORDER BY`                                                                         | Read it serves                                                                                      |
| ------------------- | ---------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| `memory`            | `(org, namespace, agent, user_id, session_id, memory_key)`                         | Point reads by key; the collapse unit is one key per identity.                                      |
| `memory_embeddings` | `(org, namespace, agent, user_id, session_id, scope, embedding_model, memory_key)` | Vector legs for one identity and one model; two models' vectors are separate rows.                  |
| `memory_versions`   | `(org, namespace, agent, user_id, session_id, memory_key, version)`                | History of one key; `version` in the key keeps every row.                                           |
| `code_chunks`       | `(org, namespace, embedding_model, path, chunk_id)`                                | All chunks of a path, for re-ingest diffs and file reads.                                           |
| `code_edges`        | `(org, namespace, tier, to_symbol_id, edge_kind, from_symbol_id, path, line)`      | "Who calls X" is a key range. Projections `by_from` and `by_path` serve callees and per-file reads. |
| `code_symbols`      | `(org, namespace, tier, qualified_name, symbol_id)`                                | Definition by qualified name; `code_symbol_names_mv` and `code_symbol_ids_mv` re-key it.            |
| `entity_edges`      | `(org, namespace, entity_a, entity_b)`                                             | Neighbours of an entity.                                                                            |
| `task_events`       | `(org, inbox, seq)`                                                                | An inbox's events in order.                                                                         |

A read of `memory` by a memory id or a key name alone narrows the sort key only to the
namespace, so `FINAL` merges every head of the namespace. The heads behind a set of ids or
key names can be read in two steps instead: the sort keys of the stored versions that match,
without `FINAL` (`final_reads.keys_holding` builds that term), then the heads of those keys
under `FINAL`. With the keys in `PREWHERE`, as in `dedup.canonical_rows_by_ids`,
`dedup.superseded_successors` and `heads_sql` in `server/memory/store/sql.py`, `FINAL`
merges only those keys' rows and reads the other columns only in the granules they sit in.
`heads_sql` serves the `graph_relink` worker's reads of a page of rows and the write path's
judgement the worker calls on a page with candidates. A key's head can carry another id than
an older version of that key, so a condition on ids is tested again after `FINAL`. A write
keeps one `FINAL` read (`final_sql`) for its own few rows: two steps measured slower for
them in a small namespace, the chain read included.

Sort and partition keys are `CREATE`-only. A migration that changes one declares
`-- loom: rebuild-if-empty <table>` above the full `CREATE TABLE`. The runner swaps an
empty table for its twin and refuses a table with rows, naming
`scripts/ops/table_rebuild.py` (twin, copy, `EXCHANGE TABLES`) (`server/core/schema/table_rebuild.py`).

### The live-chunk predicate

A chunk of `loom.chunks` is live when its `doc_superseded_at` is NULL and its ingestion
`(org, namespace, embedding_model, source_uri, doc_version)` has no row in
`loom.chunk_supersessions`, which holds one row per retired ingestion under that same
sort key. Every reader of `loom.chunks` takes the test from
`server/knowledge/domain/live_chunks.py`, in one of two forms:

- **Scoped**, `live_chunk_sql(...)`: the subquery over `loom.chunk_supersessions` names
  the org and the namespaces the statement reads, and the embedding model when the
  statement reads one model.

  ```sql
  doc_superseded_at IS NULL
  AND (namespace, source_uri, doc_version) NOT IN (
    SELECT namespace, source_uri, doc_version
    FROM loom.chunk_supersessions
    WHERE org = {org:String} AND namespace IN {nss:Array(String)}
      AND embedding_model = {model:String})
  ```

  Its `WHERE` is a prefix of the table's sort key, so the statement reads the retired
  ingestions of its own namespaces and no other tenant's. Every statement that reads the
  chunks of named namespaces uses this form: the search legs, `knowledge.list`,
  `knowledge.get`, `knowledge.inspect`, `knowledge.restore`, the lexical statistics, the
  source reads and the writes that retire an ingestion. The parameters are the ones the
  statement already binds for its own `org`, namespace and model terms. A statement that
  computes its namespaces names that set instead (`namespace_set`, a `WITH` name): the
  integrity census (`server/observability/integrity_census.py`, handed the builder by
  `server/wiring.py`) reads the chunks of the candidate namespaces of one slice of an
  org's memory keys a step.

  The tuple compares the columns of the ingestion key that the scope leaves free.
  ClickHouse hashes the tuple for every chunk the statement reads, and a column that
  the statement's own `WHERE` and the subquery's hold to the same bound value is equal
  on both sides, so it is left out:

  | Scope of the statement          | Tuple                                                   | Readers                                                                   |
  | ------------------------------- | ------------------------------------------------------- | ------------------------------------------------------------------------- |
  | One namespace, one model        | `(source_uri, doc_version)`                             | A search at a past time, the vector index build, a document's chunks      |
  | Several namespaces, one model   | `(namespace, source_uri, doc_version)`                  | The search legs, the lexical statistics, the postings report              |
  | One namespace, every model      | `(embedding_model, source_uri, doc_version)`            | `knowledge.inspect`, `knowledge.restore`, the counts, the retiring writes |
  | Several namespaces, every model | `(namespace, embedding_model, source_uri, doc_version)` | `knowledge.list`, the integrity census                                    |

  A statement names several namespaces when it binds them as a list or computes them,
  whatever the list holds. A read at a past time (`live_chunk_at_sql`) follows the same
  rule; one that names its documents narrows the subquery by address and still compares
  the address. `tests/unit/test_live_chunk_scope.py` examines the statements of the
  request paths it drives and those of the index build, the postings report and the
  integrity census, and fails when one of them leaves out a column that its chunk read
  and its subquery do not hold to one value. It examines no other statement: a new
  reader of live chunks is added to it.

- **Unscoped**, `LIVE_CHUNK_SQL_ALL`: the tuple is the whole key and the subquery reads
  every retired ingestion. One statement uses it, which reads every namespace at once:
  the orphan-graph statement of the erasure health check
  (`server/erasure/store/health.py`). `tests/unit/test_live_chunk_scope.py` fails when
  another module of the server uses it.

## Partitioning and TTL

Most time-series tables are `PARTITION BY toYYYYMM(<time column>)`. Tenant directory tables
(`namespaces`, `namespace_grants`, `service_accounts`, `user_state`, …) are partitioned by
`org`; `working_memory` and `shared` by `(org, namespace)`. Small tables read whole
(`code_pr_history`, `code_pr_reviews`) have no partition key.

`code_chunks` has no partition key. A partition per repository index would give every
namespace parts that never merge with another's: at thousands of indexed namespaces each
erasure mutation would walk thousands of parts, and an insert block could span at most
`max_partitions_per_insert_block` (100) namespaces. A read or a purge of one index selects
its rows by the sort key, which leads with `(org, namespace)`. The two text indexes keep one
index granule per part, so the posting lists of a merged part cover every namespace in it;
the lexical leg, the literal leg and `code.grep` read the granules the sort key selects for
the namespace, and with 2,400 namespaces in one part they read about the bytes they read
with 100.

`chunk_vectors` is partitioned by `(org, namespace, embedding_model)`, so a part holds one
namespace's vectors of one model, and an erasure removes a namespace by `DROP PARTITION`
([where there is a vector index](#where-there-is-a-vector-index-and-why-not-elsewhere)).

**Under the Postgres authority** the runner creates the three memory tables (`memory`,
`memory_versions`, `memory_embeddings`) and every tenant-partitioned table but the index
tables with no partition key: it drops the `PARTITION BY` line of their `CREATE TABLE`
(`server/core/schema/partition_layout.py`). Each process publishes its commits to the
memory tables in batched inserts ([publication](storage-authority.md#publication)), and an
update keeps its key's `created_at`, so a monthly table takes a part for every month a
batch touches. A partition per org or namespace holds parts no merge joins with another
tenant's, and an org's erasure mutation walks every partition. Reads select their rows by
the sort key, which leads with `(org, namespace)`, and `FINAL` merges a key's rows across
partitions either way. Each of these statements is `CREATE TABLE IF NOT EXISTS`, so only
a database that lacks the table runs it: a deployment that already has the tables keeps
their partitions, and no migration rebuilds them (`tests/unit/test_partition_layout.py`).
Under the ClickHouse authority, on a server or on chDB, the tables keep the partitions
`schemas/schema.sql` shows.

**No table deletes memory content by default.** Facts, embeddings, documents, chunks,
conversations and the graph have no TTL. They leave only by an explicit delete, a
writer-set expiry (`ttl_seconds`, applied by `memory_expiry_sweep` per the row's
`on_expire`) or erasure. Tables with a schema TTL hold telemetry, caches or runner state:

| Window     | Tables                                                                                                                                                                     |
| ---------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 60 minutes | `code_search_memo`                                                                                                                                                         |
| 3 days     | `memory_webhook_outbox`, `memory_webhook_attempts`                                                                                                                         |
| 7 days     | `llm_response_cache`, `code_scip_parts`, `code_paths_parts`                                                                                                                |
| 30 days    | `events`, `embedding_cache`, `memory_drops`, `memory_extraction_queue`, `memory_ask_precedents`, `worker_status`, `write_trace`, `code_scip_batches`, `code_paths_batches` |
| 90 days    | `erasure_requests`, `oauth_state`, `policy_decisions`                                                                                                                      |
| 180 days   | `search_trace_log`, `memory_exposures`, `memory_exposure_breadth_hourly`, `consolidation_runs`, `code_search_trace`, `code_search_outcome`                                 |
| 400 days   | `loom_telemetry.sli_minute`                                                                                                                                                |
| 5 years    | `erasure_reversals`                                                                                                                                                        |
| other      | `idempotency` (at `expires_at`), `revoked_tokens` (10 days past token expiry), `context_blobs` (1 day past `expires_at`)                                                   |

Operators can add retention to `audit_log`, `agent_events`, `memory`, `memory_embeddings`,
`conversations`, `chunks` and `documents` with `LOOM_RETENTION_<TABLE>_DAYS`, and tiering
with `LOOM_TIERING_<TABLE>_WARM_DAYS` plus `LOOM_TIERING_WARM_VOLUME_NAME`. Per-namespace
`retention_days` or `warm_days` overrides become a `multiIf` in the same TTL expression
(`server/storage/retention_overrides.py`), and every row records its own
([retention stamps](#retention-stamps)). Audit deletion uses only its dedicated
`LOOM_RETENTION_AUDIT_LOG_DAYS`; namespace `warm_days` can still tier audit rows.
A warm tier moves a part once every row in it is past the window, so on the unpartitioned
memory tables of a Postgres-mode deployment, whose merged parts mix ages, it moves few.
The memory window reaches `memory_versions` too, as `created_at + N days` with no warm
tier, so a key's version history leaves with the key
([retention and erasure](../features/memory/retention-and-erasure.md#configured-retention)).
The windows of `memory_embeddings` and `chunks` reach their vector index tables and those
tables' staging tables the same way, with no warm tier, so a graph never moves to the warm
volume ([the index build](#the-index-row-is-written-first)).
`LOOM_RETENTION_MEMORY_USAGE_EVENTS_DAYS` gives `memory_usage_events` one window for every
namespace, with no stamps and no warm tier, and its readers count credits by it
([the usage ledger](../features/memory/retention-and-erasure.md#the-usage-ledger)).
The worker leader applies them at boot and
`retention_reconcile` keeps them in step, skipping unchanged tables because each
`MODIFY TTL` is a mutation. When the last window on a table is cleared, the same pass
issues `ALTER TABLE … REMOVE TTL`; none of these tables has a schema TTL. Every window
defaults to 0 (off).

The read receipts (`read_receipts`, `read_receipts_private`) take one window for every
namespace the same way, `retention_read_receipts_days`, which defaults to 190 days
([read receipts](read-receipts.md#retention)).

A TTL deletes in a merge that rewrites the parts holding expired rows, and a partition
takes one at most every `merge_with_ttl_timeout`. `agent_events`, `agent_events_private`
and `memory_usage_events` set it to a day (4 hours is the default): their monthly
partitions are the largest, and a month whose rows expire over 30 days takes about 30
rewrites rather than about 180. An expired row stays up to a day. `live_handles` sets
it to 900 s, so a part whose rows are all past their TTL drops within 15 minutes
([live handles](live-broker.md#reply-shares-and-handles)).

### Retention stamps

A `multiIf` with a branch per namespace grows with the namespaces that set a window, and
past about 2,600 of them the `MODIFY TTL` passes `max_query_size`. So every row of the
tables under namespace retention (all of them but `audit_log`) carries its retention as
columns: `retention_days` and `warm_days` from its namespace, `org_retention_days` from its
org's default in `loom.org_retention`, a Postgres table under the Postgres memory authority.
`ch.insert` stamps each batch through the seam in `server/core/retention_stamps.py`, which
`server/wiring.py` fills with `server/identity/app/retention_stamp.py`: one keyed read of
`loom.namespaces` and one of `loom.org_retention` per batch on a miss, from Postgres under
that authority, cached per process for `namespace_retention_cache_ttl_s`, an entry aging
from the start of its read. A read that fails fails the insert: a row stamped 0 would follow
the table default. A block that holds a pooled Postgres connection through a stamped insert
(a memory send's refusal-lock transaction, `refusals.publication`) reads its stamps before
it takes the connection (`retention_stamps.read_ahead`): the stamper reads Postgres, and a
read inside the block waits for a second connection. An insert outside `ch.insert` sets the
stamps of its target or copies within one `(org, namespace)`, and
`tests/unit/test_retention_stamp_census.py` lists each one; `memory_versions_mv` copies them
from `memory`.

A ClickHouse-only deployment keeps the clauses that dispatch on `(org, namespace)`, so a
change reaches existing rows at the next pass. Under the Postgres memory authority
(`retention_state.stamped_clauses`), where a namespace's retention reaches only
`agent_events`, `agent_events_private` and `conversations`, a table's clause reads the
stamps once the `retention_backfill` worker has set every row's stamps from the directory:
per (table, stamp) it walks the Postgres `loom.namespaces` and `loom.org_retention` in key
ranges, one `ALTER … UPDATE` per range that matches only rows whose stamp differs, and
records the range in flight and its progress in `loom.retention_backfills`. It starts once
no older build is live, and an older build that joins later sends every table back to the
clause that names each namespace and the walk back to its start: a walk counts only if it
started after that build's last heartbeat. Until the walk finishes again, that clause names
each org default after the namespaces, so the rows of an org's namespaces keep the org's
days. The clause that reads the stamps is then the same size for any number of namespaces:
the row's own days, else its org's, else the table's, `greatest` with a hold list of
`cityHash64` entries carrying a lengthened namespace's or org's new days until its restamp
(at most 2,000 of each, about 116 KB with the whole statement). Admission answers 503 past
them, checked and written under one deployment-wide claim; a list that grew past them during
the backfill keeps the table on the clause that names each namespace until its restamps
empty it.

The `retention_restamp` worker writes each change onto the rows written before it, from the
ledger in `loom.retention_restamps`: a namespace or org default is pending on a table while
its `retention_changed_at` is later than the change the table last restamped. A run starts
at most once per `retention_restamp_interval_s` per table (a hold run more often,
`retention_hold_restamp_interval_s`), waits out the cache cap plus one insert's deadline
after each change, and takes the orgs in turn. A restamp matches only rows whose stamp
differs from the new value. On a lightweight-update server older than ClickHouse 26.12 it is
an `UPDATE … SET` that writes a patch part, under a guard of half the table's
`max_uncompressed_bytes_in_patches`, and the `patch_fold` worker folds the patches into
their parts within one backup interval. Elsewhere it is a tagged `ALTER … UPDATE` looked for
at the next pass, one run per `retention_restamp_rewrite_interval_s`: on a server without
lightweight updates, from 26.12, which refuses a lightweight update of a column a TTL reads
because a patch part does not recalculate TTL, on a table without the block-number columns a
patch part names its rows by ([migrations](../development/migrations.md#runner-directives)),
and on `memory_embeddings`, `chunks` and `chunk_ivf`, where a patch part turns off the
codes-first vector read. `ch.insert` refuses to start an attempt for a batch whose stamps
were read longer ago than the cache cap, so the delay covers every stamp of the old value.
`loom.retention_tables` holds each table's recorded default and run times. The restamp
writes no patch part into a table while a native backup of its table group runs, nor into a
partition with a part that an unfinished mutation other than a fold has still to do, which a
fold of the patch would wait behind. `BACKUP` copies no patch part, so
[`loom backup run`](../operations/backup-and-recovery.md#patch-parts) folds and probes a
group's tables before it backs them up.

A metadata-only `MODIFY TTL` leaves each part's recorded expiry as it was, so a namespace
whose window was shortened keeps rows that automatic TTL merges do not pick.
`namespace.register` sets `retention_lowered_at` on such a change, and the
`retention_recalc` worker (`server/erasure/workers/retention_recalc.py`) follows it on each
table once the reconcile pass has put the lowering in the table's TTL. It records the start
of a round in `loom.retention_restamps`, submits `MATERIALIZE TTL IN PARTITION ID` for each
partition holding the namespaces' rows, and at later passes counts only a recalculation
created after that start, since the command text is the same on every run. When every
partition has one that finished, it records the lowerings as covered. No pass waits on a
mutation. A lowered table default (`LOOM_RETENTION_<TABLE>_DAYS`) starts the same over
every partition of the table, in either mode. On a table whose clause reads the stamps, a
lowering counts once its restamp is done. `materialize_ttl_recalculate_only = 1` on these
tables makes each recalculation a rewrite of each part's `ttl.txt`, with the rows left
to the next TTL merge.

### Merges and skip indexes

A part count that keeps rising almost always means merges are failing. A skip index a merge
cannot build fails every merge of that table until inserts get `TOO_MANY_PARTS`. Loom keeps
such indexes out of merges with `exclude_materialize_skip_indexes_on_merge`: inserted parts
still build the index, merged parts do without it. The three text indexes on
`memory_embeddings`' excerpt columns stay in merges, so every part an insert or a merge
writes carries them; a part written before migration 275 gets them from the out-of-band
build ([upgrades](../operations/upgrades.md#memory-searchs-text-indexes)). The
`clickhouse_parts` check of `ops.health` (`_clickhouse_parts_check`) reads
`system.part_log` for failed `MergeParts` events in the last quarter hour and reports the
error code and this repair; the exception's text stays in `system.part_log`. For the same
reason memory-content tables carry no rows TTL. The runbook is in
[troubleshooting](../operations/troubleshooting.md).

On `chunks` the two text indexes, `content_text` and `context_text`, follow
`LOOM_KNOWLEDGE_TEXT_INDEX_MERGES`. Off (the default), the exclusion names both, so a
merged part carries neither and a literal filter (`contains`, `match: "all"`) scans it.
On, it names neither, so merges build both and the filter reads the index on every part.
The setting covers both indexes or neither: one that a merge cannot build fails every
merge either way. `loom migrate` adds or removes the two names after the files
(`server/core/schema/chunks_text_index_merges.py`) and keeps every other index the
exclusion names, in its place. A run that is not dry sends one `ALTER TABLE … MODIFY
SETTING` only when the value changes, a metadata change that applies from the next merge
whichever build wrote the parts; a dry run prints it. It sends no `MATERIALIZE`: the
parts merged before the change are built out of band
([upgrades](../operations/upgrades.md#text-indexes-on-document-chunks-through-merges)).
Every process sets the same value, or each `loom migrate` flips the table. A merge that
fails on one of the two text indexes is repaired by turning the setting off and running
`loom migrate`, not by editing the exclusion: the next run would set it back. Another
`chunks` index is excluded by hand as on any table, and every run keeps it.

The statements over `chunks` that go through `lexical.text_index_settings` read a text
index as a skip index only (`query_plan_direct_read_from_text_index = 0`). A direct read
answers the filter from the index's posting lists and can drop rows under
`ORDER BY … LIMIT`; the skip-index read keeps the gain of skipping the granules no posting
names and reads the rows of the rest.

The lexical leg of code.search and its candidate count turn the direct read on for
`code_chunks` (`server/code/store/index/search.py`), with `use_skip_indexes_if_final`,
without which a `FINAL` read uses no skip index and reads every part's `lexemes`, and
`use_skip_indexes_if_final_exact_mode`: for each range the index keeps, ClickHouse also
reads the other parts' rows of the same keys, so `FINAL` keeps each key's newest version and
the lookups decide on it. A key's versions can hold different `lexemes`, since a chunk
restored after a tombstone is written again with fresh ones, and without exact mode a part
holding only a newer version that matches no token is skipped, and `FINAL` keeps an older
one that does. Their lookups name no tokenizer, since ClickHouse 26.8 reads only such a
lookup from the index. `tests/unit/test_code_text_index.py` compares the rows and counts of
both with the skip-index read's over versions spread across parts with and without the
index, a restore with new `lexemes` among them, with more matches than the `LIMIT`, and
checks that neither serves an older version beside a part that holds only the newer one, as
both do with exact mode off.

`memory_embeddings` also names `embedding_hnsw_idx` in
`exclude_materialize_skip_indexes_on_merge`, an index no migration declares. The setting
does nothing unless an operator adds a vector index of that name by hand, and then keeps
merges from rebuilding its graph, so no migration resets it.

## The write → derive loop

A write inserts its primary rows and returns. Everything else is derived afterwards, by one
of three mechanisms:

1. **Insert-time materialized views** run inside the source INSERT: `memory_versions_mv`
   copies every `memory` row into `memory_versions`, and `memory_usage_totals_mv` and
   `entity_degree_mv` fold their source rows into totals. `memory_served_daily` takes
   no view: an agent read inserts its counts there directly, apart from
   `memory_usage_events`, whose totals the usage fold turns into ranking, so a served read
   never moves the reinforcement signal.
2. **Refreshable materialized views** (`REFRESH EVERY 1 MINUTE APPEND`) append rows newer
   than their high-water mark: BM25 statistics, the daily cost rollup, hourly exposure
   breadth, last seen per subject, the request SLIs per minute. The marks of the SLI rollup
   and the cost rollup are `agent_events.ingested_at`, when ClickHouse took the row, so a
   delayed flush is not skipped. The cost rollup keeps one mark per month, in a row that
   sorts into that month's partition and commits with the rows it vouches for.
3. **Workers** poll for rows that need work and write new versions: stub embeddings
   (`embedding_worker`, `code_embed_recovery`), entities (`entity_extractor`), usage folds
   (`usage_fold`), deferred extraction (`extraction_queue`, `observe_extract`), failed
   projections (`projection_repair`), orphaned vectors (`orphan_vector_reconcile`), expiry
   (`memory_expiry_sweep`) and TTLs (`retention_reconcile`).

There is no queue service. A queue is a table whose rows carry their state:
`memory_extraction_queue` rows move `pending → running → done | failed` (or `held` until a
model-call hold ends) as versions; an embedding row with `embedding_dim = 0` is a stub
waiting for a vector; a `memory_projection_failures` row is a projection to replay. Read
paths filter unfinished rows out.

```mermaid
flowchart LR
  W["memory.set / bulk_set"] --> M[(memory)]
  W --> E[(memory_embeddings)]
  M -- "memory_versions_mv" --> MV[(memory_versions)]
  E -- "refresh 1 min" --> BM[(memory_term_freq<br/>memory_doc_stats<br/>memory_spelling_freq)]
  W --> AU[(audit_log)]
  E -. "stub dim=0" .-> EW[embedding_worker]
  EW --> E
  W -. "after-write task" .-> G[(entity_edges<br/>entity_triples)]
  G -- "entity_degree_mv" --> DEG[(entity_degree)]
  U[(memory_usage_events)] -- "memory_usage_totals_mv" --> UT[(memory_usage_totals)]
  UT --> UF[usage_fold]
  UF --> R[(memory_reinforcement)]
  UT -. "read with memory" .-> M
```

**Why derive.** A `memory.set` that awaited its graph projection, BM25 update and audit
fan-out would pay each round trip and fail when any failed. The response path keeps only
what the caller's next read needs: the `memory` row, its `memory_embeddings` row, the
same-key supersession and the audit receipt. Under ClickHouse alone, a new key's
`memory_embeddings` row follows the answer with its verdict ([a verdict reached after the
answer](../features/memory/conflicts-and-refusal.md#a-verdict-reached-after-the-answer)).
Projections are fail-open (`memory/app/after_write.py`), and a graph walk of the same
namespace in the same process waits for the graph projection and for that verdict
(`after_write.settle`). A derived table lags its source by seconds; the BM25 legs merge that
lag themselves.

An embedding row may land under the refresh watermark when its version is more than 5 s
old once it is in (half the views' 10 s lag). A long embed or judge, or slow inserts, do
that. Its own write folds such a row into the BM25 tables and the spelling counts after the
response (`after_write.index_late_rows`), so a slow write does not also wait on the fold's
inserts.

## The memory_versions mirror

Merges discard superseded `memory` rows, so the RMT table is not a history.
`memory_versions_mv` copies every inserted `memory` row into `memory_versions`, which keeps
each version. `memory.history`, `memory.redact`, `namespace.rollback` and the usage fold
read it; the erasure saga deletes from it. A new `memory` column goes into
`memory_versions` and the view's `SELECT` in the same migration;
`tests/unit/test_memory_versions_schema.py` compares the column lists.

The `memory` insert pins `deduplicate_blocks_in_dependent_materialized_views = 1`
(`mirrored_insert_settings`), so the server's profile and `compatibility` level do not
decide what a retry does. A retried insert carries the token of its first attempt: `memory`
drops the block as a duplicate and still passes it to its views, and each view's target,
`memory_versions` and `memory_code_link_queue`, deduplicates it within the
`non_replicated_deduplication_window` every table declares
(`tests/unit/test_table_settings.py`). A retry writes the history row an earlier attempt
failed to write and writes no row twice. At 0 the targets do not deduplicate the block, and
each retry adds a row to both (`tests/integration/test_mirror_retry.py`). A profile that
holds the setting read-only at 0 fails the insert, so memory writes fail until the
constraint is lifted; a profile that holds it read-only at 1 accepts the insert.

## The shared_versions mirror

`loom.shared` holds one current row a key, so a promote over a key and a demote replace
what the namespace shared before. `shared_versions_mv` copies every inserted `shared`
row into `shared_versions`, a `ReplacingMergeTree` sorted by
`(org, namespace, memory_key, version)`: one row a version, and an insert sent twice
leaves one. The `shared` insert pins `deduplicate_blocks_in_dependent_materialized_views
= 1`, as the `memory` insert does, so a retried promote writes the history row once. The
view copies a row whichever build inserted it; rows written before the table existed are
not copied, so the history of a namespace's shared copies starts at its first row there.

A search at a past record time reads it
([past-time reads](../features/memory/past-time-reads.md)): one aggregate statement
gives each key's row at the time asked and its newest row, a second the current row of
each key in `loom.shared`, and a third the text of the copies served. A copy is served
only when the current row of its key is the history's newest row, so a row an erasure
retired or deleted in place is served at no time. The table holds memory content: the
erasure step `shared_versions.delete` deletes its rows, `memory.redact` scrubs a
promoted version's copies in it, and the retirement of a copy whose source was erased
deletes the key's older rows from it. It has no TTL: a demote keeps the history of the
copy it retires. A new `shared` column goes into `shared_versions` and the view's
`SELECT` in the same migration; `tests/unit/test_shared_versions_schema.py` compares the
column lists.

## Materialized views

| View                                                                                                                                       | Kind                            | From → to                                             |
| ------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------- | ----------------------------------------------------- |
| `memory_versions_mv`                                                                                                                       | insert-time                     | `memory` → `memory_versions`                          |
| `shared_versions_mv`                                                                                                                       | insert-time                     | `shared` → `shared_versions`                          |
| `memory_record_versions_mv`                                                                                                                | insert-time                     | `memory_records` → `memory_record_versions`           |
| `memory_usage_totals_mv`                                                                                                                   | insert-time                     | `memory_usage_events` → `memory_usage_totals`         |
| `entity_degree_mv`                                                                                                                         | insert-time                     | `entity_edges` → `entity_degree`                      |
| `session_brief_revisions_mv`                                                                                                               | insert-time                     | `session_briefs` → `session_brief_revisions`          |
| `chunk_terms_mv`                                                                                                                           | insert-time                     | `chunks` → `chunk_terms` ([postings](#postings))      |
| `conversation_term_freq_mv`, `evidence_term_freq_mv`                                                                                       | insert-time                     | Session search statistics                             |
| `chunk_term_freq_mv`, `chunk_context_term_freq_mv`, `code_term_freq_mv`, `code_doc_stats_mv`, `code_symbol_ids_mv`, `code_symbol_names_mv` | insert-time                     | Chunk and code-index statistics and lookups           |
| `memory_term_freq_refresh`, `memory_doc_stats_refresh`                                                                                     | `REFRESH EVERY 1 MINUTE APPEND` | `memory_embeddings` → BM25 statistics                 |
| `memory_spelling_freq_refresh`                                                                                                             | `REFRESH EVERY 1 MINUTE APPEND` | `memory_embeddings` → `memory_spelling_freq`          |
| `agent_cost_rollup_refresh`                                                                                                                | `REFRESH EVERY 1 MINUTE APPEND` | `agent_events` → `agent_cost_rollup_daily`            |
| `memory_exposure_breadth_hourly_refresh`                                                                                                   | `REFRESH EVERY 1 MINUTE APPEND` | `memory_exposures` → `memory_exposure_breadth_hourly` |
| `subject_last_seen_refresh`                                                                                                                | `REFRESH EVERY 1 MINUTE APPEND` | `agent_events` → `subject_last_seen`                  |
| `loom_telemetry.sli_minute_refresh`                                                                                                        | `REFRESH EVERY 1 MINUTE APPEND` | `agent_events` → `loom_telemetry.sli_minute`          |
| `code_term_df_refresh`                                                                                                                     | `REFRESH AFTER 1 HOUR`          | `code_term_freq`, `code_doc_stats` → `code_term_df`   |

**Insert-time or refreshable.** An insert-time view writes one part per source insert. That
suits a low-rate source or a target read back in the same request (`memory_versions`). A
high-rate source uses a refreshable view that appends one part a minute. The BM25 rollups
keep their mark in a sentinel row (`org = ''`, `namespace = ''`, `term = ''`) carrying
`max(version)` and read only rows at least ten seconds old. They lag a write by about a
minute, and `memory.search` merges the newer source rows (`LOOM_MEMORY_SEARCH_BM25_LIVE_TAIL`,
on), so BM25 scores are exact.

**The code term snapshot.** `code_term_df_refresh` replaces `code_term_df` whole, so it is
the one refresh whose cost follows the size of the index, not the rows written since
the last pass. The snapshot holds one row with `org = ''` and `namespace = ''` whose `term`
is a hash of the active parts (name and row count) of `code_term_freq` and
`code_doc_stats` at the refresh that computed it, read from part metadata. Every insert,
merge, mutation and delete gives a part a name not used before, so a refresh that finds
the same hash writes the stored rows back and merges no `uniqExact` state; any other
refresh rebuilds the table. On an index of 620,000 chunks a rebuild reads 719 MiB of
states and the unchanged pass reads the snapshot's 62 MiB. The hour counts from the end
of a refresh: a document frequency is at most one hour and one refresh old, and a refresh
that outlasts the hour is followed by an hour without one.

**The events stream.** `loom.events` carries budget violations only:
`server/observability/events_stream.py` queues them and writes one committed insert per
flush. Every other telemetry writer (audit rows, exposures, search traces, query nodes,
code-search outcomes) inserts into its own table directly; no view fans `events` out. The
op ledger (`agent_events`) is queued the same way, and each flush is a batched insert
(`server/observability/events.py`), so the flushes of every process share parts. A failed
flush never fails a request; a crash loses the queue.

## Vector storage

- The vector columns of `CODED_TABLES` are `Array(BFloat16)`, coded with `Quantized` or
  plain depending on the install (the Quantized codes bullet below says which).
  Loom's migrations code no other vector column; a table named in `LOOM_CODE_VECTOR_TABLES`
  keeps the layout and width it was created with. `chunks.embedding` is created plain:
  it holds the vectors of access mirrors' and derived shadows' chunks alone, every other
  document vector being in `chunk_ivf`. An install created before keeps it coded
  (`CODED_BEFORE`), its writes take the coded width, until
  `scripts/ops/vector_codec_rebuild.py --plain` rebuilds it plain. `entity_vectors.entity_embedding` keeps
  `LZ4` because its vectors repeat. Coded, it keeps the `LZ4` after `Quantized` only where
  `allow_suspicious_codecs` can be on; where it is held at 0, as on a ClickHouse Cloud
  service by default, the column is stored without it. How to add the chain back is in
  [recommended settings](../operations/deployment.md#recommended-clickhouse-settings).
  Query vectors bind as `Array(Float32)`. A memory carries up to two vectors (value and
  key), so at 3072 dimensions up to 12 KiB of vectors. clickhouse-connect formats a bound
  list element by element in Python, 3.5 ms for 3,072 floats, on every statement that binds
  it. Each embed a `memory.search` makes is therefore a `QueryVector` (`server/core/ch.py`):
  the client builds its parameter text once, on the first statement that binds it, byte for
  byte what the driver would build, and sends that text with every statement.
- **One search reads a vector-similarity (HNSW) index.** Search is a `cosineDistance` scan
  over the rows the identity predicates leave: exact, or codes first and rescored where
  codes-first reads (below) apply. The bytes a read scans therefore grow with namespace
  size, not corpus size. One table, `chunk_vectors`, declares such an index; writes and
  the index build fill it for a namespace whose graph is asked for
  ([the index row is written first](#the-index-row-is-written-first)), and the vector leg of
  an unfiltered document search reads it once the build has verified it
  ([a search through the index](#a-search-through-the-index)). Every other search scans.
  [Where there is a vector index, and why not elsewhere](#where-there-is-a-vector-index-and-why-not-elsewhere)
  has its layout and the measurements.
- **Quantized codes.** A fresh install creates the vector columns of
  `CODED_TABLES` (`server/core/schema/vector_codec_ddl.py`) with `CODEC(Quantized('rabitq', <dim>, 0))`
  where `enable_quantized_codec` is on, or Loom's ClickHouse user may turn it on. The runner
  rewrites the `CREATE` at apply time ([Gated ClickHouse settings](#gated-clickhouse-settings)).
  On a server that holds `enable_quantized_codec` at 0, a fresh install creates the plain
  layout, and `scripts/ops/vector_codec_rebuild.py` applies the codec once the setting is on.
  ClickHouse Cloud holds the setting read-only at its default 0 until the operator enables
  it for the service with a settings-profile override; it then reads 1, still read-only,
  and coded tables work. An existing table moves with the same tool. With
  `LOOM_VECTOR_CODEC_REQUIRED` on, a migration run refuses before any statement while new
  vector tables would be created plain.
- **Codes-first reads.** When a column is coded and its table has no patch parts, reads
  send `vector_search_use_quantized_codes = 1` (`LOOM_VECTOR_SEARCH_QUANTIZED_CODES`): a
  pass over the codes keeps `LIMIT ×` the multiplier of the column's vector class
  (`LOOM_VECTOR_CODES_FIRST_MULTIPLIER_<CLASS>`, `server/core/vectors/index/classes.py`)
  candidates, at least `LOOM_VECTOR_SEARCH_QUANTIZED_MIN_SHORTLIST` (90), and rescores them
  at full precision: a read with a short `LIMIT` sends a larger multiplier, since a few
  rescored rows lose exact top hits. A leg that sends its own shortlist (the code cards, the
  tracker's nearest read) keeps it. Coding and patch parts are re-probed every
  `LOOM_VECTOR_CODES_STATE_PROBE_SECONDS`; a failed probe reads as "not patch-free". Every
  release Loom runs on knows the setting, so it is sent without a probe of the replicas. The
  memory fact leg follows its own patch-parts probe (every
  `LOOM_MEMORY_EMBEDDINGS_PATCH_PARTS_PROBE_SECONDS`) and reads exact when
  `LOOM_VECTOR_METHOD_DEFAULT_MEMORY` is `exact` or `LOOM_VECTOR_SEARCH_QUANTIZED_CODES` is
  false. `scripts/ops/vector_codes_recall.py` measures each codes-first read on a live
  install: it reads the cell's largest namespaces exact and codes-first and passes a read
  when each of at least 20 probes keeps at least 0.95 of the exact top hits and their mean
  is at least 0.99 ([running it](../operations/deployment.md#measure-codes-first-recall)).
- **Fixed-length placeholders.** Rows awaiting an embedding store zero vectors with
  `embedding_dim = 0` (`server/core/vectors/placeholders.py`). A plain `chunks.embedding`
  stores an empty array instead, padded only where the column is read as coded
  (`placeholders.PAD_WHEN_CODED`). Every vector leg filters
  `embedding_dim > 0`. A minmax index on `embedding_dim` lets the `embedding_worker`'s
  scan for stubs skip every granule without a stub.
- **No in-place updates on vector tables.** Write, fold, reject and tombstone paths write
  new versions; reinforcement lives in `memory_reinforcement`. A lightweight `UPDATE` on
  `memory_embeddings` would leave a patch part, and the patch-parts probe keeps
  codes-first reads off for the whole table until it merges.
- **One model per row.** `embedding_model` is in the sort key, so a search compares only
  its own model's vectors. `loom reembed` regenerates vectors after a model change
  (`--in-database` uses `aiEmbed`).

**Query shape.** ClickHouse pushes a top-k into the codes-first scan only for the plan
`Limit → Sorting → Expression → [Filter] → ReadFromMergeTree` with one ascending sort key
that is a bare distance call. `ORDER BY 1 - cosineDistance(…) DESC`, a second sort key,
`LIMIT n BY`, a window function or a `JOIN` fall back to a full scan silently. Vector
queries order by a bare distance alias and compute similarity in Python. The chunk leg
reads candidates with no `FINAL` or `JOIN`, then looks them up by primary key under
`FINAL`. The entity and date anchor pool has two statements. Read exact, it is one
read whose sort is the distance and then the row order, with one LIMIT, so rows that hold
one value are taken in row order and the sort keeps no more rows than the pool has. A
second sort key is not a shape the codes serve, so codes first an inner read ranks by the
distance alone and the outer read puts the rows it took in row order where they tie. That
pool holds the rows the codes kept, as on every codes-first read: of rows that hold one
value any number can be missing, wherever they rank.
`tests/unit/test_vector_search_query_shape.py` guards the shape. A
`knowledge.search` ordered by date (`order: "recent"`) therefore runs no vector leg: its
one statement sorts the lexical matches by `dated_at` with `LIMIT 1 BY` the document
version, over the two lower-case text columns, the chunk keys and `dated_at`. ClickHouse
copies the vector literal for every `{q:Array(Float32)}` placeholder, so the fact leg
binds it once, as `query_vector` in its `value_distance` column. `distance` and the key
distance read those aliases. On 21k rows of 3,072-dim vectors in one part, one
placeholder cost 44.9 ms of CPU and two cost 48.4 ms.
`test_the_fact_statement_names_the_query_vector_once` in
`tests/unit/test_memory_search_service.py` guards the one placeholder.

### The fact leg's head test

The fact leg reads each row's newest version without `FINAL`, which merges the namespace's
parts in sort-key order: where a namespace's versions spread over many parts, that merge
costs more than the distances. The leg tests each row against a set of every identity's
128-bit hash (`sipHash128`) with the highest version of its rows, read over the identity
columns the read tests and grouped by the hash (`fact_sql.head_test_sql`). The codes plan
stays as it is, under a step that builds the set. The statement sends
`enable_shared_storage_snapshot_in_query = 1`, so the set and the read take one snapshot of
the table's parts, and a revision written meanwhile is in both or in neither.

The statement sends `use_query_condition_cache = 0`. The cache skips granules by part name,
and the filter holds sets that subqueries build (the head test among them), whose rows
change while the parts do not.

Two cases differ from `FINAL`:

- Of two identities with one hash, only the one with the higher newest version is read: the
  other drops out of the leg, and no superseded row passes. The set holds the rows of the
  namespace and its readable shadows, so a writer that writes two such identities hides only
  a row of its own; to hide another writer's row it needs an identity with that row's hash.
- Rows that tie on the newest version all pass until a merge folds them, where `FINAL`
  keeps the later insert. The `WHERE` tests each copy, and the leg keeps the better ranked
  hit. Two metadata copies of one read row written at once tie, and so can a status mirror
  that serves a row again, written at read + 1 too; a retire, or a mirror that hides a row,
  is written above any such copy and never ties.

Medians of the reduced fact read, the 360 nearest active rows of the scope by the bare
distance, on 3,072-dim vectors after two warm-up runs, which returned the same rows as
`FINAL` in each case:

| Keys    | Rows superseded | Parts                 | Codes | Head test | `FINAL` |
| ------- | --------------- | --------------------- | ----- | --------- | ------- |
| 113,447 | 29%             | 150                   | off   | 220 ms    | 484 ms  |
| 80,000  | none            | 14                    | off   | 102 ms    | 139 ms  |
| 340,000 | none            | 63 over 13 partitions | off   | 363 ms    | 480 ms  |
| 340,000 | none            | 13, one a partition   | off   | 320 ms    | 337 ms  |
| 340,000 | none            | 63 over 13 partitions | on    | 290 ms    | 300 ms  |
| 340,000 | none            | 13, one a partition   | on    | 236 ms    | 169 ms  |
| 23,520  | 40%             | 28 over 6 partitions  | on    | 92 ms     | 103 ms  |

Measured on ClickHouse 26.12 on every layout above but the 63-part one, the reduced read
returned the same rows with the cache off as with it on, its median at most 4 ms higher; the
table's medians were measured with the cache on.

The set reads the identity columns of every version the identity tests select: alone, it
took 39 to 61 ms and 30 to 34 MiB at 340,000 rows, and grows with the rows it reads. Where
every partition is one part, `FINAL` merges one part per partition, and the set costs more
than that merge. Without the codes, the head test held 13% to 37% of `FINAL`'s memory.
bm25_hybrid's neighbour read (`_nearest_within_sql`) holds the head test twice: with the
codes it took 463 ms against 346 ms under `FINAL` on the 13-part layout, 583 against 680 ms
on 63 parts and 173 against 225 ms on the 23,520-key namespace, with the same rows.
`tests/unit/test_fact_leg_dedup.py` runs the statement on clickhouse-local over versions in
parts of their own.

### Vector classes

Every vector column belongs to a vector class, and a vector search method is chosen per
class and scope of a namespace, among `exact`, `codes_first`, `hnsw` and `ivf`. The
classes, the methods each serves, their slots in the state tables and what the set and
status ops read and write are in [vector index methods](vector-index-methods.md).

### Where there is a vector index, and why not elsewhere

`chunk_vectors`, the index table for document vectors, declares a `vector_similarity`
index, and so do `memory_vectors`, the one for memory search documents
([the memory vector index](#the-memory-vector-index)), and each class's `<class>_hnsw`
([the class graph tables](#the-class-graph-tables)). This section describes
`chunk_vectors`; the others follow its layout. A row is a chunk's key, its identity
columns, its `created_at` and retention stamps, and a copy of its vector from `chunks`.
A write inserts a chunk's row
there when the namespace's document vector search method is `hnsw`
([the index row is written first](#the-index-row-is-written-first)), and the index
build copies the chunks that were there before.
No namespace has that method unless a row of `chunk_vector_state` says so. A document
search reads the table only for the keys of its nearest chunks
([a search through the index](#a-search-through-the-index)): every row a search returns
is read from `chunks`. `memory_embeddings`, the code and the conversation tables declare
no vector index of their own, for the four measured reasons that follow the layout.

**A table of its own.** A part of `chunks` holds many namespaces, so a namespace read
there is a primary-key filter that removes rows of the part, and ClickHouse then scans
the ranges the filter keeps instead of searching the graph (the first reason below). An
index on `chunks` would also build a graph over every namespace's vectors.

**One partition per `(org, namespace, embedding_model)`.** ClickHouse's documentation
names three ways a filter beside a vector search is evaluated. A filter on a
partition-key column prunes partitions before the index is searched. A filter the
primary key evaluates, when it removes a row of a part, makes ClickHouse search the
surviving ranges exactly. Any other filter is applied to the rows the index returned,
which can leave fewer rows than the `LIMIT`. The tenant and the model are the filters
every vector read carries, so they are the partition key and a part's graph holds one
namespace's vectors of one model. A partition per namespace is a layout only a table
with few namespaces can hold (the second reason below), which is the other reason the
index is not on `chunks`.

ClickHouse's part limits bound the number of namespaces the table can hold. Each
`(org, namespace, embedding_model)` that holds a row is a partition with at least one
active part and one graph, merges never join parts of two partitions, and ClickHouse
refuses inserts into a table with more than `max_parts_in_total` active parts (100,000
by default). Ten thousand namespaces in the table are at least ten thousand parts and
leave each partition about ten parts between merges. An insert block that
spans more than `max_partitions_per_insert_block` partitions (100 by default) is
refused. A namespace erasure's read of `_partition_id` is pruned to the namespace's
partitions; a user erasure's read and its census count read `user_id` in every part the
org holds in the table.

**Plain `MergeTree`.** ClickHouse accepts a vector index on a `MergeTree` or
`ReplicatedMergeTree` table and refuses it on the other engines of the family unless a
table setting allows it. The sort key ends in `doc_version`, so each version of a chunk
is its own row and the table needs no `FINAL`, under which a graph returns superseded
versions (the third reason below).

**The index follows the width the deployment stores.** The migration file declares
`vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128)` with
`GRANULARITY 100000000`, ClickHouse's default, which is one graph per part. When the
runner applies the statement it replaces the dimension and the quantization
(`server/core/schema/vector_index_ddl.py`); the file stays byte-identical. The dimension
is the width the coded tables are created with, or `LOOM_EMBEDDING_DIM` on a plain
layout. A plain deployment whose model was chosen in the dashboard at another width gets
an index of the configured width; the publication of its next embedding rebuild declares
it for the active width. The quantization is `b1`, one bit per dimension, from 3,072 dimensions where the
width is a multiple of 8, which ClickHouse requires of `b1`, and `i8` for every other
width. ClickHouse refuses an insert that builds the graph and carries a vector of
another width, or an empty one, with code 117 and stores no row of it.
`scripts/ops/dump_schema.py` keeps the one declared index of each index table in
`schemas/schema.sql` and removes every other `vector_similarity` index from the dump,
so an index an operator added by hand never reaches the file.

**Uncompressed vectors in small granules.** The column is `Array(BFloat16) CODEC(NONE)`,
so a read decompresses nothing. `index_granularity` is 16 because ClickHouse schedules
the read of a candidate row by its granule: 8,192 rows of 3,072-wide vectors are about
50 MB, and 16 rows about 98 KB.

**Identity without provenance.** A row carries `org`, `namespace`, `agent`, `user_id` and
`session_id`, which is what erasure and tenant scoping filter on. It carries no `actor`
or `source_class`: the row is a copy of a `chunks` row's vector, and the `chunks` row
holds the provenance.

**Erasure drops partitions, and an embedding change empties the table.** A row delete
would leave parts with deleted rows, and ClickHouse does not use the vector index of
such a part until a merge or a mutation rewrites it. The `chunk_vectors.drop` step
therefore drops whole partitions ([Deletes and mutations](#deletes-and-mutations)). At
the publication of an embedding rebuild the table is truncated and its index is declared
for the active model's width
([provider reconfiguration](provider-reconfiguration.md#publication-primitives)).

**A scan reads on several threads.** Where no index is read, a vector-ranked statement
scans the rows of its namespace or scope. ClickHouse gives each reading thread at least
`merge_tree_min_rows_for_concurrent_read` rows, 163,840 by default, so a scan of fewer
rows reads on one thread however many cores the server has. Every vector-ranked statement
therefore sends that setting from `vector_scan_concurrent_read_min_rows` (1,024; `0` sends
none, `server/core/vectors/search_settings.py`). On 100,000 vectors of 3,072 dimensions
(`BFloat16` under the `rabitq` codec, 256 rows a granule, read with `FINAL`, as
`loom.memory_embeddings` keeps them) at `max_threads = 8`, the exact scan's median server
time fell from 465 ms to 86 ms and the codes-first read's from 118 ms to 30 ms, while the
ClickHouse CPU time of each read rose by 28%, from 465 ms to 594 ms and from 119 ms to
152 ms (`bench/vector_concurrent_read.py`). ClickHouse also gives a query no more threads
than it has GiB of free memory (`max_threads_min_free_memory_per_thread`), so a server
short of memory reads on fewer.

The threads split the rows, not the ranking: a read returns the same rows, except among
rows tied on distance at its `LIMIT`, such as the chunks of two copies of one text. Which
of those it keeps depends on how the threads split the read and can change from one call
to the next, as on a read of a scope past 163,840 rows.

### The index row is written first

An index is only as good as its completeness: a live chunk with no row in
`chunk_vectors` is a chunk no index search can find, and nothing in an answer would say
so. The rule is therefore on the write side. For a namespace whose graph is asked for,
every statement that makes a chunk live writes the chunk's index row before it
(`server/knowledge/app/chunk_writes.py`):

| What makes a chunk live                                             | Its index rows, written first                                                               |
| ------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| a batch insert (`knowledge.add`, `upsert`, `bulk_add`, an ingest)   | one insert of the batch's rows of the serving document model at the index's width           |
| a move's copy into the namespace                                    | one `INSERT INTO loom.chunk_vectors SELECT … FROM loom.chunks` over the rows the copy reads |
| a restore, which deletes the supersession rows of a retired version | one `INSERT … SELECT` of the version's rows the index lacks; run again, it inserts nothing  |

`tests/unit/test_chunk_insert_sites.py` lists every such statement under `server/` and
fails on one that is not reached through that module.

A move's copy gives every live ingestion of the document's revision one version. Two
writes of a source that raced leave two such ingestions until the overtaken one is
retired, so a chunk both hold is one key where the copy goes. The key's index row holds
the vector of the newer ingestion, the one that stays live where the chunks came from.

**A failed index insert fails the write**, before `chunks` holds anything, with a
retryable 503 (`BACKEND_UNAVAILABLE`): "The namespace's vector index could not be
written. Retry, or set the namespace's document vector search method to brute_force." A
write that went on without its index row would leave a live chunk out of the index. A
chunk statement that fails after its index insert leaves an index row with no live
chunk. Retiring and deleting chunks write nothing to the table, so it holds such rows
anyway, and a reader of the table checks each row against `chunks`.

**The insert builds no graph.** Every insert into the table carries
`materialize_skip_indexes_on_insert = 0`. ClickHouse then writes the part without its
skip indexes, builds them when a merge rewrites the part, and searches a part without a
graph exactly. On ClickHouse 26.4 and 26.11, 200 rows of 3,072-wide vectors inserted
with the setting made a part with 0 bytes of index, and the merge of two such parts
made one with a graph; the same insert without the setting made a part with its graph.
The index insert is thus the same kind of statement as the chunk insert beside it.

**An index row has the index's width.** Rows of another model, or of another width than
the index's, get no index row: a partition holds one model, and a part that holds a
vector of another width cannot be merged into a part with a graph. On 26.4 and 26.11 an
insert with the setting accepted 8-wide vectors under an index declared for 16, and
every merge of the parts it wrote failed with code 117. The width is therefore the one
the index is declared for, read from `system.data_skipping_indices` and kept with the
state, not the serving model's. On a plain deployment whose model was chosen at another
width than the configured one, a write takes no index row until an embedding rebuild
declares the index for the active width.

**The state table.** `chunk_vector_state` (`ReplacingMergeTree(written_at)`, sorted by
`(org, namespace, slot)`) holds at most seven rows per namespace, five for the vector
index and two for the [postings](#postings):

| Slot          | Says                                                                                                                                                                                                | Written by                                                                                                                 |
| ------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `method`      | the namespace's documents method (`exact`, `codes_first`, `hnsw` or `ivf`), or `default`                                                                                                            | `knowledge.vector_search_set`                                                                                              |
| `reset`       | the index must be built again from an empty partition, with the reason                                                                                                                              | the erasure step, a write, move or restore that an erasure overtook, the embedding rebuild's publication, `loom reconcile` |
| `build`       | what the index build did, and when its last fill statement started                                                                                                                                  | the index build (`knowledge_vector_index`)                                                                                 |
| `purge`       | the index must be built again at its next audit: a writer deleted chunks whose vector copies it holds                                                                                               | the document purge, when its caller asks for the copies to go now                                                          |
| `purge_due`   | the index must be built again at the first audit after the purge window's close, `due_at`                                                                                                           | the document purge, which joins the window                                                                                 |
| `terms`       | whether the namespace's postings are complete (`filling` or `complete`), with the reset it answered, the sweep's cursor, the start of its last fill statement, and its last check's time and counts | the postings fill (`knowledge_chunk_terms`)                                                                                |
| `terms_reset` | the postings must be deleted and written again                                                                                                                                                      | `loom lexical-postings-reset`; the postings fill reads it                                                                  |

Each slot has one kind of writer, so no writer overwrites another's fact, and
`tests/unit/test_vector_index_state.py` holds the list of callers. `written_at` is the
row's version: the newest row of a slot wins. Every state row is written by an
`INSERT … SELECT` that names its version, the later of `now64(3)`, which is the clock
of the ClickHouse replica that runs the statement, and one millisecond after the slot's
newest row, which the statement reads with `select_sequential_consistency`. Where that
read sees every acknowledged insert ([read-your-writes](#read-your-writes): Cloud and a
single server), the resets of a namespace therefore order as they were written whatever
the replicas' clocks: an erasure's second `reset` replaces its first even when a replica
whose clock is behind runs it. Rows of two slots written on two replicas order by those
replicas' clocks. A row left to the column's default is dropped when the same fact is
written a second time: the table deduplicates identical inserted blocks, and on 26.4 and 26.11, of three
identical inserts that left `written_at` to its default one row landed, and of three
that selected `now64(3)` all three did. The method
is not a column of `namespaces`: many writers insert whole rows there, and a build one
release behind would write the column back to its default.

A process reads an org's state rows with one `FINAL` statement and keeps them 30 s
(`server/core/vectors/index/state.py`), with the set of namespaces whose method
is `hnsw` computed at that read, so a write to a namespace with no method costs a
dictionary lookup and the unchanged chunk insert. An org that has such a namespace also
reads the declared index's width then, and keeps it as long. The state is rows in
ClickHouse; a process that loses its cache reads them again. A state that cannot be
read means no index: the writer writes no index row. The process that took a
`knowledge.vector_search_set` drops its copy of the org's state, so its next write and
search read the rows. Two processes whose caches differ
in age disagree about a changed method for at most 30 s, and a write that started under
the older cache ends within the write time limit (`LOOM_CH_TIMEOUT_WRITE_S`, 60 s by
default). A chunk written in the 90 s after a method row changes can therefore lack its
index row under the defaults, and so can one written in the 90 s after an embedding
rebuild declares the index for another width. So can a chunk written while its process
could not read the state, and a chunk whose index row went in before a partition drop
and whose chunk row after it. An index is whole only once those chunks have been copied
into it.

Under the Postgres authority the state is a row of Postgres's `loom.chunk_vector_state`
instead, one row per slot updated in place (`server/core/vectors/index/pg_state.py`), and no
process reads or writes the ClickHouse table but a namespace erasure's delete and the boot's
one-time step `state_copied:chunk_vector_state`, which copies the rows a ClickHouse-only
deployment left. A write is one `INSERT … ON CONFLICT DO UPDATE`: Postgres locks the slot's
row and decides the version, a reset's condition, the times a build row keeps and a purge
window's close on its latest committed version, and a version is a whole millisecond of
Postgres's clock, at least one after the held row's. The read an org's writes and searches
keep 30 s holds each row's namespace, slot and value alone. A state Postgres cannot answer
is a state that cannot be read: no index, never a read of the ClickHouse table. The memory
index's state, `memory_vector_state`, stays in ClickHouse in both modes.

The state then sits in one store and the partitions it describes in the other, and a restore
rewinds only one of them. So after a restore of either store, once the erasures ran again,
`loom reconcile` resets every document index, `hnsw` and `ivf`, in one statement, with the
reason `restore`: no restored `ready` row vouches for partitions, or a generation of
centroids, that changed after the point, and searches scan until each index is built again.
The reset is written over an erasure's `drop: pending` reset too, which a Postgres restore
between a user erasure's two resets brings back while ClickHouse records the step as done.
Every server and worker is stopped. An `hnsw` build drops every partition of the namespace
before it copies the chunks again, as that drop would, and an `ivf` build, which waits while
that reset stands, trains again on the copy rows the erasure left
([backup and recovery](../operations/backup-and-recovery.md)).

**Setting the method.** `knowledge.vector_search_set`
(`server/knowledge/app/vector_search_option.py`) writes the `method` row, for a
namespace admin ([vector index methods](vector-index-methods.md#setting-a-method)). For
`hnsw` it first checks that the deployment can serve the index and refuses with one
sentence, writing nothing, when it cannot: a ClickHouse replica runs a release older
than 26.8.66.20 or its release cannot be read, the namespace is an access mirror or a
code store, or chunks expire by a deployment or a namespace retention; and it refuses a
graph whose loaded bytes, with the deployment's ready graphs, would pass the vector
index memory budget or the org's share of it ([the memory
budget](#the-vector-index-memory-budget)). A build that would wait for a slot is no
refusal. A fact that cannot be read refuses. A row that newly names `hnsw`, a change of
method and a set of `hnsw` over a `failed` build first write the `build` row `queued`,
then the `method` row, and one that queues `hnsw` writes a `reset` (reason `set`) before
both; the index build begins on its next pass. Two sets that run at once can each pass
the budget; the build's own check still bounds what is served.
`knowledge.vector_search_status` reads the same facts and asks the search's own plan
whether a search that sets only its query reads the index now, for the rows that search
asks its vector leg for ([document vector
search](../features/document-vector-search.md)).

**A reset, not a row delete, is how an erasure reaches the index.** The
`chunk_vectors.drop` step of a user erasure waits until no statement that copies chunks
into the index and may have read the user's chunks can still commit. Then, for each
namespace it drops, it writes a `reset`, drops the partitions and writes a second
`reset`. Such a fill statement is stopped
after 100 s, and a `build` row records when the last one started (`fill_started_at` in
its `detail`, stamped before the statement begins), so the wait is what is left of
120 s since then, computed by ClickHouse from
its own clock, and nothing when no `build` row holds a fill start of the last two
minutes. The step finds its namespaces by the user's rows in the
index, and a fill statement in flight may have read the user's chunks into a namespace
whose index holds none of them yet. So the wait is on the fill starts of every
namespace of the org, before that read: a statement that began before the
erasure reached `chunks` has then committed and its namespace is found, and one that
began later copies no chunk of the user. That is the step's one wait for a fill, 120 s
at most. Between the first `reset` and the drop the step waits 35.25 s more, the state
cache period and a search's longest candidate read: a search that read the state before
that `reset` may still read the index, and a dropped partition would answer it with
none of the other users' chunks. The user's own chunks are superseded by then, so no
search returns one in that time. A
fill statement that commits after the drop holds no vector of the user, and a build that
overlapped the drop names an older `reset` than the newest, so it starts again from an
empty partition. The first `reset` says the drop is to come and
the second that it is done: a saga that stopped between them finds the namespace by the
first when it resumes. No other request but `loom reconcile`'s restore reset (above) is
written over a drop that is to come: the others leave the namespace out, since the
erasure's second `reset` is later than any they would have written. A namespace erasure
waits what is left of 120 s since the last fill start of its own namespaces, drops their
partitions and then deletes the namespace's state rows. A write, a move or a restore
that an erasure overtook deletes or retires its chunks and then reads the state again,
not from its cache, because its index rows went in first. Where the namespace's method
is `hnsw` it writes a `reset`. Where the namespace has no index, because the erasure
deleted its state rows or its method was turned off and the build has written `off`, it
drops the namespace's partitions of `chunk_vectors`, which no search reads and no build
would empty. It then
reads the state once more and writes a `reset` when the method was turned on while the
drop ran, or when the state cannot be read: the drop removed rows of that index. Where
the method was turned off and the build has not written `off` yet, it drops nothing: a
search that read the method as `hnsw` may still read the index, and the build's pass
drops the partitions once none does. It writes a `reset` there, so an index whose
method is turned on again before that drop is built again from an empty partition. A
reset
removes nothing `chunks` does not still hold. The
publication of an embedding rebuild writes a `reset` for every namespace whose method is
`hnsw`, after it empties the table.

**The index build.** One worker, `knowledge_vector_index`, runs every 60 s
(`server/knowledge/app/vector_index_build.py`). It is the only writer of the `build`
slot and the only one that copies a namespace's live chunks into `chunk_vectors`; a move
and a restore copy the rows of the chunks they make live. A build fills and checks a
staging table of the same columns, keys and index, `chunk_vectors_staging`, which no
search reads; on the index table, which searches read, it issues the catch-up's and the
audit's `INSERT`, `REPLACE PARTITION` from the staging table and `DROP PARTITION ID`,
and nothing else: no row delete, no mutation and no `OPTIMIZE`. Rows leave the index
table one by one only by the TTL of `chunks`, which both tables share: an index row
carries its chunk's `created_at`, a revision copy gives the chunk and its index row one
time, and in a namespace whose chunks expire neither the build nor a restore's fill
copies a chunk past its expiry, and the build builds the index again when its audit
counts rows more than twice `merge_with_ttl_timeout` past it, the old graph serving
until the new one moves in. ClickHouse picks a partition's TTL merge at most every
`merge_with_ttl_timeout`, and on the index table that merge builds the merged part's
graph, which can take as long again: a row that waits less may be in a merge that runs.
A part `REPLACE PARTITION` moves keeps the TTL it was written under, and the rows that
expired while its build ran wait for its TTL merge: the audit begins no such build
until the parts are twice `merge_with_ttl_timeout` and an audit period old, or it would
begin one after every build that runs longer than that. A `MATERIALIZE TTL` on
these tables records each part's expiry and rewrites no part
(`materialize_ttl_recalculate_only`), so it builds no graph again. The staging table's
merges leave the graph out, so its TTL drops only a part whose every row expired
(`ttl_only_drop_parts`): the rows that expire during a build move in with their part,
and the index table's TTL merge removes them. A pass reads the state table once, one row
per namespace with every age computed by ClickHouse from its own clock. With no
namespace whose graph is asked for that read is the whole pass, and once an hour a read
of the table's partition metadata.

The worker runs one index engine that any source table can use
(`server/core/vectors/index/`). The engine takes an `IndexSpec`: a plane's index and
state tables, the state table's migration and its worker. It renders every state
statement for the spec's state table. The build reaches the plane through
a `Plane`: the spec, an `IndexStore` with the statements on the source and index tables
(`server/knowledge/store/vector_index.py` for documents), `BuildHooks` with the
erasure steps, the embedder's model and the worker's pass context, and the plane's
own rules: the rows of a fill statement, the spare keys of a search, the key's parse
and the dead-row bound.

A `build` row says `queued`, `building`, `held`, `ready`, `failed` or `off`, and its
`detail` names the `reset`, the model and the width it is of. Each row of a graph's
build names `hnsw` too; a row that drops a graph, and `off`, name none. A namespace's
graph is asked for when its `method` row says `hnsw`, or when it has no override (no
`method` row, or `default`) and holds a reset and a `build` row of a graph's build
(`domain.asks_graph`); the build builds the second kind only while the documents default
is `hnsw`, and otherwise drops its graph and writes `off`. A set of `default` over
another method writes that reset and a `queued` row naming `hnsw` while the documents
default is `hnsw`, and so does the build's discovery
([below](#graphs-of-the-class-default)). An erasure of the namespace's state deletes the
reset with the build row, so a build row a pass wrote behind it asks for nothing, and the
build drops what it left. A namespace whose graph is asked for is built
from an empty staging table when it has no build, when its build names another reset than
the newest, another model than the serving one or another width than the declared
index's, when a process below the state table's migration beat since the build was last
vouched for, when a key is in the partition twice, and when dead rows pass their bound.
A reset whose drop is still to come belongs to an erasure: the build waits for the
erasure's second `reset`. No build moves while a process below the staging table's
migration (`IndexSpec.staging_migration`) is live. For documents that is the migration
that creates the staging table, and such a process builds in the index table itself. A
ready index is still vouched for meanwhile, and its audit begins no build: a worn index
is built again at its first audit after the gate. A purge request waits for the gate
unaudited: each pass vouches for the index, finds the request again and skips the
audit, and the first pass after the gate begins the build. For memory the staging
table's migration is the key leg's, which adds `leg` to it and is the state table's
migration too: such a process builds through the staging table without `leg`, and the
build waits and vouches for nothing, as it does while any process below the state
table's migration is live. The steps,
each resumed from the `build` row by whichever process runs the next pass, each logged
at info when the row first names it:

1. Take a build slot ([the memory budget](#the-vector-index-memory-budget)), then write
   `building`, and nothing more in that turn. Without a free slot the build writes
   `queued` once and waits; the oldest queued build takes the next free slot. Only a
   first build, of an index with no row or one that is `off` or `queued`, takes a slot
   here: a build begun again from a `building`, `held`, `ready` or `failed` row begins
   at once. A rebuild of a worn index whose stamp is fresh keeps that index serving: the
   row keeps its graph's figures and its stamp, and each pass vouches for it as for a
   ready index, reading its parts into those figures, which writers' parts move on,
   until the build reaches its swap or is an audit period old, whichever comes first.
   Every other build serves the scan.
2. Once 35.25 s have passed since that write and 120 s since the last fill start the
   row holds, drop the namespace's partitions of the staging table, and of the index
   table all but those of a graph that keeps serving. The 35.25 s are the state cache
   period and a search's longest candidate read: a search that read the `ready` row the
   write replaced may read the index that long, and a partition dropped sooner would
   answer it empty or half filled.
3. Fill: copy the namespace's live chunks of the serving model at the index's width
   into the staging table, in batches of about 40,000 chunk rows along `source_uri`,
   with one `INSERT INTO loom.chunk_vectors_staging SELECT … FROM loom.chunk_ivf` each,
   at the `background` traffic class's priority. The statement picks on `loom.chunks`
   the live chunks whose keys the table lacks and takes each one's vector from its row
   of the coded copy `loom.chunk_ivf`, joined on the key: a chunk stores no vector of
   its own once its copy holds it. No vector passes through the server and the part is
   written without its graph. A batch
   ends on an address, and the statement carries a row limit of one batch, so a document
   with more chunks than a batch is copied by several statements over the same range
   before the cursor moves. Before each statement the worker reads the state again,
   which ends the walk on a newer reset or a changed method, and writes the cursor and
   the fill start.
4. Merge: wait until each partition of the staging table is one part, or its part count
   has not fallen for 600 s. The table merges a partition that took no insert for a
   minute into one part (`min_age_to_force_merge_seconds`), and its merges build no
   graph (`exclude_materialize_skip_indexes_on_merge`), so a graph is built once, on the
   part a search will read. Then weigh the graphs by the block model of those parts,
   beside the graph a rebuild keeps serving, against the memory budget and the org's
   share; past either the build is `held` with the setting it would pass, keeps its
   staging rows and asks ClickHouse for no graph.
5. Materialize: send
   `ALTER TABLE loom.chunk_vectors_staging MATERIALIZE INDEX embedding_hnsw IN PARTITION ID`
   for each partition, a mutation ClickHouse runs in the background, and read on each
   pass each partition's mutations created since the build dropped its staging rows (a
   time read from ClickHouse's clock, which stamps a mutation, whichever store holds the
   state), then whether every part holds its graph. Both are one statement, so the
   replica that answers reports its own mutations beside its own parts, and the
   mutations are a scalar subquery, which ClickHouse runs before the outer query reads
   the parts: a mutation that ends between the two reads is seen under way, not done
   beside a part it had not built yet.
   The row records each partition asked, with the ids of its mutations listed, all done,
   when it was asked. A mutation that ClickHouse killed, which it flags or, on a
   MergeTree table, drops from `system.mutations` so that an asked partition lists none
   but those, or whose attempt still fails an hour after the mutation was created, fails
   the build with `materialize_failed`; ClickHouse tries an earlier failed attempt
   again. A partition whose parts lack their graph with none of its mutations under way,
   never sent or left without a graph by a later merge, is sent again; a partition whose
   parts all hold theirs is not, and leaves the record: ClickHouse also drops a finished
   mutation from the list once the table keeps `finished_mutations_to_keep` newer ones,
   which is no kill.
6. Verify: the loaded bytes of every ready graph and these, beside the graph a rebuild
   keeps serving, fit the memory budget, and the org's fit its share; otherwise the
   build is `held` with the setting it would pass, because a graph the cache cannot keep
   is loaded again by every read. Before the first read of the graphs the check measures
   the cache's growth while one candidate read loads them, and keeps it in place of the
   model when the two agree. Recall holds: 30 stored vectors of the staging table are
   searched through its graphs by the candidate statement and by the exact scan of the
   coded copy without codes over the keys the staging table holds, the vector's own chunk
   left out, and recall@10 reaches 0.95; otherwise the build is `failed` with
   `recall_check_failed` and the value, the audit log records
   `vector_index.build_failed`, and its staging rows are dropped. A rebuild of a worn
   index whose stamp was fresh keeps that index's graph serving for an audit period from
   the build's start; after any other failed build the namespace's searches scan. The
   check reads what a search reads: of each vector's 160 candidates it keeps the 20
   nearest keys that are not retired. Chunks at one distance from the vector, as the
   copies of one text under many addresses are, order by key in the candidates and in
   the exact scan, so a tie is broken the same way in both. Of more such chunks than a
   read has candidates the graph returns some and the exact scan names others, so the
   check compares the distances as well: an exact neighbour nearer than the farthest of
   them is found by its key, and any other kept key that is no farther than the farthest
   counts for one of the neighbours at that distance. The exact scan names a key once,
   at its nearest row: `loom.chunk_ivf` can hold a key in two live rows, and the staging
   table holds it once. A check scores one sample, drawn when it starts. A pass whose budget
   runs out between two sampled vectors writes the keys still to search and what the
   others found into the `build` row, and the next pass goes on with those keys while
   the staging table holds every one of them; otherwise the check starts again with a
   new sample.
7. Replace: a rebuild that kept a graph serving first writes the row with the scan
   serving and waits 35.25 s, the state cache period and a search's longest candidate
   read: a search that read the row before may read that graph that long, and the
   staging table lacks the rows writers copied into the index table after the fill.
   Then, with the state still asking for the build, write the row with a fill start, so
   an erasure's drop waits the swap out; move each partition of the staging table into
   the index table with
   `ALTER TABLE loom.chunk_vectors REPLACE PARTITION ID … FROM loom.chunk_vectors_staging`,
   which swaps a partition's parts at once, graphs and all, drop the index table's
   partitions of the namespace that the staging table has none for, and drop the
   staging rows. No search reads the index from the swap to the `ready` row. A pass that
   finds the `build` row moved on since it read it moves nothing: another pass swapped
   first. A staging table that no longer holds every partition the check passed, under
   a row no pass moved on, lost one with no swap, as when the retention TTL of the
   memory index's staging table expires every row of a partition: the build goes back to
   the fill, and the graphs a partition lacks and the check run again.
8. Catch up: once the state cache period and a write's time limit (90 s under the
   defaults) have passed since the later of the method row and the swap, walk the
   namespace again and copy into the index table what a write left out, until one walk
   copies nothing: a write that began before the swap may have put its row in a
   partition the swap replaced. The `build` row holds the copied count a walk began
   with, so whether a walk copied rows is read from the row: a walk that a pass's budget
   cut, or that a pass ended in the middle of, goes on from its cursor in the next pass,
   and one whose row counts a copied row is followed by another from the first address.
   A fill's rows are added to the row at its next write, so the rows of a fill whose
   pass ended before that write are not counted: a walk whose every fill ended so reads
   as one that copied nothing. The walk also counts the index: for each batch of
   addresses the rows, the distinct keys and the dead rows, and after the last address
   that holds a chunk every row that follows. No statement counts a whole partition.
   Every key is in the partition once (the walk's rows equal its distinct keys);
   otherwise the build starts again. Then the build writes `ready` with the index
   serving, and the audit log records `vector_index.method_serving` with the recall
   and why the build began, as `loom.vector_index.builds` counts it: a reset's reason
   (`set`, or `auto` for a graph the discovery queued), or `worn`, `stale` or another
   reason a build begins again for with no reset.

A build that failed is left as it is until a newer `reset`: the index itself fell short.
The graph a rebuild kept serving, under way, held or failed, serves for an audit period
from the build's start: no pass audits it meanwhile, so its searches then turn to the
scan, and its build swaps only 35.25 s after that. A held build takes its checks again
on every pass that has budget left at its turn, because the room the other namespaces'
graphs take and the budget change with no reset of this namespace. A pass whose budget
an earlier turn used, or that could not read the budget, leaves the row as it is. While
the graphs do not fit, the row says `held`, the staging rows stay and no search reads
them; once they fit, the build goes on from the phase it was held in. The check counts
every ready graph of both index tables, one whose turn comes later in the pass among
them, every graph a build or a move keeps serving, and every index that has been ready and is
catching up from a stale stamp: that one keeps its graph and says `ready` again without
the checks. So of two indexes that fit only apart the first to reach its checks is
`ready` and the other `held`. A `building` or `held` row, or one failed for the index
cache, that a build of the release before the staging tables wrote begins again in the
staging table, once no process of that release is live; a row that release failed for
the recall check stays failed until a newer `reset`. The hourly pass drops the staging
rows of every namespace whose build is not between its drop and its swap.

A namespace with no live chunk of the serving model builds an empty, `ready` index.

**The candidate statement** reads `chunk_vectors` under `org`, `namespace IN` and
`embedding_model`, ordered by `cosineDistance(embedding, …)`, with
`vector_search_with_rescoring = 1`. Its `WHERE` holds partition-key columns only, so
ClickHouse filters nothing after the graph and cannot return a short page for a reason
the caller cannot see. The distance is exact: the graph's candidates are rescored from
the table's own full-precision column. A version listed in `chunk_supersessions` is
flagged in the select list, not filtered. The settings travel beside the statement
text: ClickHouse 26.4 refuses a bound parameter in a `SETTINGS` clause. On 26.4 and
26.11, with 6,000 synthetic 3,072-wide vectors merged into one part, the plan read the
`embedding_hnsw` index with the flag in the select list, and the recall check through
the graph returned 1.0.

The recall check reads the candidate statement as a subquery and keeps, in the outer
query, the nearest keys that are not retired, each once, without the sampled vector's
own chunk. The filter runs on the rows the statement returned, after its `LIMIT`: on
both releases, over 6,400 such vectors in one part, the plan kept the inner `LIMIT` of
160 and read the same index, and the outer query returned the keys the flagged rows
give in the same order.

The build's own reads search for a vector the index stores. They name it by its key,
and the statement takes the vector as a scalar subquery of `chunk_vectors`, which
ClickHouse evaluates before it reads the graph, so no stored vector passes through the
server. On both releases, over 6,000 vectors in one part, the plan of the candidate
statement and of the recall check's statement with that reference read the
`embedding_hnsw` index (137 of 375 granules). The subquery is an aggregate, so on a
table that holds no row of the key it gives an empty vector and ClickHouse can analyze
the statement there. A key that left the index since it was sampled fails the
statement at the first row it compares, because a stored vector and an empty one differ
in size, and the namespace's turn with it. The next pass counts the keys the check kept
that the index holds, and draws a new sample when one is gone.

**The stamp.** A `ready` row is written again on every pass that verified the index, and
a row written in the last ten minutes is what says the index is whole. It says so of the
reset, the model and the width it names, for a namespace whose graph is asked for. A reset
takes a version above every row of its slot, so one written while a pass counts or
checks, before that pass's `ready` row or after it, is newer than the reset the row
names: the row then vouches for nothing, and the next pass builds from an empty
partition, or waits while the reset is an erasure's with its drop to come. A `ready` row
written after the method was turned off stands beside a method that is not `hnsw` until
the pass drops the partitions and writes `off`. A pass verifies a fresh `ready` row
without reading the age of the `method` row, so the build relies on one rule of the
method's writer, `knowledge.vector_search_set`: a `method` row that newly says `hnsw` is
written after a `reset` and a `queued` `build` row of the namespace, never before them
and never without them. The reset is then newer than the one any `ready` row names, that
of a pass which read the index before the set and stamps it after included, and the
queued row replaces any `ready` row written before it, so no pass after the two rows
finds the method `hnsw` beside a row it would stamp, and the pass that reads them begins
the build from an empty partition. The rule covers two cases. A method set to `hnsw`
again before the drop finds an index that lacks the chunks written while the method was
off. A namespace erasure that deletes the state rows while a pass is at its checks
leaves that pass's `ready` row behind until the hourly sweep deletes it. With no `reset`
row left the namespace's newest reset reads as none, which is what the row of a build
begun before any reset names, so a `method` row written alone inside the ten minutes
would stand beside a row that vouches for a dropped partition. A pass verifies a ready
index in this order. A process below the state table's migration writes chunks with no
index row and erases without the partition drop, so while one is live (`loom.instances`,
which keeps a stopped process for an hour) the pass writes no stamp, and an index it
beat after is built again once it is gone. A row older than ten minutes goes back to the
catch-up walk before it says `ready` again. The pass then reads the parts and the
rescoring estimate and runs one candidate read with a stored vector on every replica of
`LOOM_CH_CLUSTER` (`clusterAllReplicas`) under a 60 s limit, which loads the graphs on
each, and writes the row with each replica that answered under `warm` in its `detail`:
when the read returned, by that replica's clock (`nowInBlock64`, since `now64` is the
statement's start), and whether a search's cache miss marked it cold since. Once the
pass's budget is spent the read is not sent, since it waits for the slowest replica and
the indexes after it still need their stamps: the row keeps its entries, with the cache
misses marked. A read that fails on the index itself, not at its time limit or on a
ClickHouse that is busy or not reached (`ch_errors.retry_may_pass`), marks every
replica's entry cold, so searches take the scan rather than a graph read that fails, and
the index keeps its stamp. A search reads the graph only while every replica has such an
entry newer than its own start (`replicas`, from each replica's uptime, read again every
5 s behind the list a process holds, which serves until the new one lands, 7 s from its
own read at most), so a replica that restarts reads cold until a pass warms it again,
and one that does not answer leaves every graph cold. Each pass first reads which replicas a
search's read of the index table missed the vector index cache on in the last 160 s, the
pass interval and its budget (`system.query_log`, a read that finished or failed while
it ran, leaving out the worker's own reads), and marks them cold, and it warms the cold
indexes first, the most searched in the last hour first. A pass that cannot read the
fleet, the state or the parts writes no stamp, and neither does one that was stopped or
whose process no longer holds a fresh worker lease: it writes no `build` row and drops
no partition.

A ready index is stamped by one pass and read at the start of the next, so the pass
deadline (420 s) and the interval together are shorter than a stamp stays fresh, by the
longest statement a turn may start. The indexes whose stamp is fresh take their turn
first. The fill (100 s), a count (120 s) and a read of the graph (60 s) each run under
their own limit in ClickHouse and in the server, whose client otherwise drops a
statement at its class deadline.

**The audit.** Once an hour a ready index is compared with `chunks`. Live chunks with
no index row are copied at once and counted in the row's `detail` (`missing`): the
count should be zero, and the audit bounds any hole to an hour. The count is of every
row the `build` row counted since the audit before it (step 4), so it holds what the
catch-up of an index whose stamp went stale copied in the walks before the one that
found nothing. Dead rows, index rows
whose chunk is no longer live, are counted (`dead`); the index is built again when they
pass 20% of the partition, or when any exists and the build has been ready for seven
days. A vector of a ready index therefore leaves the table within seven days of its
chunk being retired or deleted, and at once after an erasure's reset; a `failed` build
keeps its rows until a newer `reset` or until the method is turned off. The audit
counts the index as the catch-up walk does, one batch of addresses at a time. An audit
that finds nothing missing issues no insert.

**Turning off, and partitions with no owner.** For a namespace whose method is
`brute_force`, once the method row is 90 s old and no fill statement can still commit,
the pass drops the namespace's partitions and writes `off`. The 90 s are the state
cache period and a write's time limit, and never less than the 35.25 s a search that
read the method as `hnsw` may still read the index. A move of a document namespace to
a scan or to clusters keeps the graph serving until its recall check passes, and its
partitions are dropped only from that `ready` row
([moves](vector-index-methods.md#moves-to-a-scan-or-to-clusters)); the memory index
checks no move. Once an hour one read of the index table's namespaces finds those that
hold index rows, each with whether it holds a `method` row. The pass drops the
partitions of each that holds none, and deletes a `build` row that has no `method` row
beside it: what a build left that wrote after an erasure deleted the namespace's state.
It drops too the index partitions of every document namespace among them whose `build`
row is an `ivf` build's own, 90 s old: no graph a search reads is there.

**Turning the index off for the deployment.**
`LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES=0` is the switch, a live setting, and it turns
the memory index off too.
A process that has read it writes no index row and reads no index, whatever a `method`
row says, and `hnsw` is refused. The index build then takes each namespace whose
method is `hnsw` in two turns. The first writes a `building` row, which vouches for
nothing, so a search in a process that has not read the setting yet stops reading the
index within its cache period. The second, once that row is 90 s old and no fill
statement can still commit, drops the namespace's partitions and writes `off`. The
`method` rows stay. A process that had not read the setting can write an index row
after the drop, so the hourly pass drops the partitions of these namespaces again
while the setting is 0. With the setting above 0 again the build finds `off` beside
`hnsw` and builds each index from an empty partition.

**Times.** Every time in a `build` row's `detail` (`started_at`, `dropped_at`,
`fill_started_at`, `ready_at`, `audited_at`) is written by ClickHouse from its own clock
in the statement that inserts the row, and that statement carries over the times of the
row it replaces, which it reads with sequential consistency. A fill start is therefore
the time of the replica that ran the insert, and no writer loses a fill start another
copy of the worker stamped. Under the Postgres authority Postgres stamps them from its
own clock in the statement that writes the row, and the one time a build reads from
ClickHouse's clock is the bound of its graph mutations (step 5). Two passes that overlap
are harmless: the fill copies only rows the index lacks, a drop of an empty partition
does nothing, and a row two fills both inserted fails the uniqueness check.

| Bound                                         | Value                    | Where                                  |
| --------------------------------------------- | ------------------------ | -------------------------------------- |
| the wait from a fill start to a drop          | 120 s                    | `FILL_TIME_LIMIT_SECONDS`              |
| the wait from a build's begin to its drop     | 35.25 s                  | `SEARCH_HOLD_SECONDS`                  |
| a fill statement's own time limit             | 100 s                    | `FILL_SECONDS`                         |
| rows one fill statement copies                | at most 40,000           | `FILL_BATCH_ROWS`                      |
| rescoring estimate under which a read goes on | 40,000 rows              | `RESCORING_BOUND_ROWS`                 |
| recall@10 a build must reach                  | 0.95                     | `RECALL_FLOOR`                         |
| the wait for the staging table's merges       | 600 s without a fall     | `MERGE_SETTLE_SECONDS`                 |
| a graphs' mutation attempt that fails a build | an hour after creation   | `MATERIALIZE_FAIL_SECONDS`             |
| stamp freshness                               | 10 minutes               | `STAMP_FRESH_SECONDS`                  |
| audit                                         | hourly                   | `AUDIT_SECONDS`                        |
| dead rows that start a build                  | 20%, or any after 7 days | `DEAD_ROWS_SHARE`, `DEAD_ROWS_SECONDS` |
| the budget while its setting is unset         | 80% of the index cache   | `DEFAULT_CACHE_SHARE` (`budget.py`)    |
| work a pass starts                            | in its first 100 s       | `PASS_BUDGET_SECONDS`                  |
| pass deadline                                 | 420 s                    | `MAX_PASS_SECONDS`                     |

The constants are in `server/core/vectors/index/domain.py` and the build's module; the
batch size, the spare keys and the dead-row bound are the document index's, in
`server/knowledge/domain/vector_index.py`. The batch size, the rescoring bound and the
recall floor are provisional until they are measured on a corpus of production size.

#### Graphs of the class default

A document namespace with no `method` override follows the documents default. While that
is `hnsw`, the index worker's discovery (`server/knowledge/app/vector_index_discovery.py`)
asks for the graph of each namespace that a scan no longer serves as fast, with no admin
step. It runs in each pass of the document index worker, after the upgrade step and
before the build, at most once an hour for each org, and reads:

1. `NAMESPACE_SIZES`: the org's namespaces, but access mirrors, code stores and derived
   shadows, which take no graph, with at least
   `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS` chunk rows of the serving model, one
   `GROUP BY` under a 30 s limit. A pass begins org turns for 20 s, so the count of its
   last turn ends within the 50 s the build's pass plans for the work before it; the
   turn's other statements run under the store's timeouts, so a large org's turn can
   end later. It counts every version, so it can only overcount.
2. The org's state, with sequential consistency: a namespace qualifies when it follows
   the class default, no graph of it is asked for, and its `build` row is none, `off`
   or a `queued` row that asks for nothing.
3. `NAMESPACES_PAST`: of those, the namespaces with that many live visible chunks, each
   with its count, the count the upgrade step uses.
4. The sync state of each active source of those namespaces: a namespace whose every
   source has recorded its first full listing (`first_full_at`) has settled, and so has
   one with no source. A state that cannot be read settles none: the turn queues
   nothing and writes no org row, so the org's earlier row keeps its lists, and the org
   takes its turn again five minutes later, as one whose turn failed does.
5. The memory budget, as a set of `hnsw` weighs it (`budget.weigh`: the graphs a search
   may load, summed over the deployment and the org), and the org's state again, of
   every index (`INDEX_SPECS`, `org_build_states`): each of its graphs asked for that
   loads nothing yet, not ready, never ready before and keeping no graph serving, as a
   graph queued in an earlier hour is until its build is ready, counts as a set of it is
   priced: a document graph at the loaded bytes of its live chunks, which
   `NAMESPACES_PAST` counts for those namespaces too, a memory graph and a graph of the
   classes code, conversations, entities, tracker and other at the rows its build
   copies. A build that failed its own check loads nothing until a newer reset, so it
   counts nothing; a `held` one waits for room, and counts. Each settled namespace's
   graph is priced as a document graph is, at the index table's declared width, the
   largest namespace first, and one that fits counts against the budget for the next. A
   graph that would pass the budget or the org's share is not queued, so the org's own
   graphs leave none to fill a staging copy only to wait `held` at the build's
   admission. Another org's graphs count once they load, so its build can still take the
   room first, and the admission decides.

For each settled namespace whose graph fits it writes a reset with the reason `auto`,
then a `queued` `build` row that names `hnsw` and the scan that serves meanwhile, as a
set of `hnsw` does; the build begins for the reset's reason, `auto`, and counts it, and
the audit row of its first ready graph names it. Last it writes the org's
`discovery/documents` row, whose age paces the next run and whose detail lists, up to
1,000 each, the namespaces past the minimum still waiting for a source (`waiting`) and
those whose graph does not fit (`over_budget`). The cached state reads those lists, so a
status or a search of a namespace that follows the default costs no count: one the
lists name reads phase `queued`, reason `backfill_pending` or `over_budget`, and every
other one with no graph asked for reads `below_minimum`, reason `below_min_size`, which
a search names in `vector_index_skipped`. An access mirror, a code store or a derived
shadow gets no such graph and reads `queued`, reason `default_not_built`, which no
search names.

The discovery waits until every live server runs `domain.DEFAULT_GRAPH_MIGRATION`
(`461_vector_default_graph_gate.sql`, which has no statement) and for the org's upgrade
marker, which first keeps each namespace from before the staging build on its scan, and
does nothing while the documents default is not `hnsw` or every index is turned off. The
due orgs take their turns oldest row first, an org with no row before any other, and an
org whose turn failed waits five minutes, then takes its turn after the others, so one
whose count keeps failing never spends a pass before them. A server below that migration
reads only a `method` row that says `hnsw` as asking for a graph, writes no index row of
the graph of a namespace with no override and turns it off. A search reads such a graph
only once its row vouches for it after the newest beat of a server below that migration
(`state.Verified.below_ms`), as it reads any graph only after the beat of a server below
the index's migration, so it reads none that misses that server's chunks once its cached
beats are read again, and the build begins such a graph again once that beat is newer
than its row (`build.Pass.below_ms`). While one is live, the build of a newer server
turns such a graph off too (`build._default_asked`), and a set of `default` that queues
or keeps one, or of another method over one, answers `rollout_incomplete`. The pass
reads the processes once (`instances.read_below_both`): the newest beats below the
index's migration and below the latest of its gates, and the lowest schema version of a
live process below that gate, answer whether one below each gate is live. When the
documents default moves off `hnsw`, the build turns off every graph of a namespace with
no override through the drop of
[the steps above](#the-index-row-is-written-first).

### The vector index memory budget

Every graph of the deployment counts against one budget
(`server/core/vectors/index/budget.py`): `vector_index_memory_budget_bytes` of each
replica's vector index cache, or 80% of `vector_similarity_index_cache_size` while the
setting is unset. A budget that cannot be read, a cache size of 0 among them, builds
nothing and refuses `hnsw`. A budget of `0` is the rollback switch: no write copies a
vector into an index, no search reads one, and the builds drop every partition.

A graph counts at its loaded bytes, the bytes the cache holds for it, never at
`secondary_indices_uncompressed_bytes`: that is a serialized form without the free room
of the graph library's allocator, and no constant factor turns one into the other across
sizes. The model (`server/core/vectors/index/arena.py`) is that allocator's: a part's
graph keeps its quantized vectors and its nodes in two arenas whose blocks double from 8
MiB to 512 MiB, an item never spans two blocks, and the cache counts what the vector
blocks reserve, what the node blocks reserve less a 16-byte head each, 8 bytes a vector
and a fixed overhead a graph: 12,488 bytes at `i8`, 1,736 at `b1`. A vector is its
quantized width rounded up to 8 bytes; a node is 276 bytes on average at 32
connections, not rounded. On ClickHouse 26.11 the model matched the cache's growth
within 32 bytes from 10,000 to 300,000 rows at 64, 256 and 1,024 dimensions (`i8`), and
at 30,000 and 200,000 rows of 3,072 dimensions (`b1`); `bench/vector_loaded_bytes.py`
measures it again at 200,000, 1,000,000 and 3,000,000 rows on a ClickHouse you start
for it. The check before a build's first recall read measures the growth on the
replica the read reached (`budget.observe`, comparing `VectorSimilarityIndexCacheBytes`
before and after by host) and keeps it, with the part sizes it was measured on, while
it lies within 0.8 to 1.25 times the model; a growth outside that band is another
load's or an eviction's, keeps the model and is counted
(`loom.vector_index.loaded_bytes_disagreed_total`). A merge that changes the parts
sends the count back to the model. A held build's row records each new figure, so a
growth refused once is not measured again as nothing after the graph is cached.

The room (`budget.Room`) is the loaded bytes of every graph a search may load, in both
index tables: each ready index, each that has been ready and is catching up, and each
graph a build keeps serving, as its `build` row last recorded them. A build past its
admission adds its own graphs beside the one it keeps serving, since both stay loaded
until the swap. A build replaces its own figure, never adds it twice.
Past the budget the setting it names is `vector_index_memory_budget_bytes`; past
`vector_index_memory_org_share_max` of it for the build's org, the share's. Only that
org's builds are held, and its status names only the setting. Each index's pass weighs
its builds against the other index's graphs as it read them when it began, and the
document and memory passes run apart, so the budget is a bound each pass keeps, not
one the two keep together: they can pass it by the graphs the other index's pass
calls ready meanwhile. The next pass of each counts those graphs and holds every new
build until there is room.

The builds in flight are counted over the deployment's `build` rows: a `building` row of
an index that has never been ready holds a slot. A build that begins with nothing to
drop (no row, `off` or `queued`) waits `queued` past `vector_index_builds_in_flight`, or
`vector_index_builds_in_flight_per_org` for its org, and the pass takes queued builds
oldest first by `queued_at`, after the ready, catching up, building and held ones. A
held build that fits again goes on to its recall check only in a free slot; with none
free it stays held, and its row names the bound in flight. The bound holds per pass:
each index's pass counts the rows it read when it began, and the document and memory
passes run apart, so each can take the last slot. A rebuild of an index whose partitions
hold copies of rows (ready, held or failed) takes no slot and can pass the bound: it
answers a purge, an erasure or a stale or worn index, and is never kept waiting, so the
copies of a purged row outlive the purge request by at most an audit period and the
waits before the drop.

An index that has been ready keeps its room past the budget and keeps serving: the
gauge `loom.vector_index.budget_used_bytes` passes `loom.vector_index.budget_bytes`, and
every new build is held until there is room.

`budget.admit` weighs one build against the budget, its org's share and the builds in
flight at once, for a caller that begins a build itself; it raises when the budget or
the orgs that take work cannot be read. The set op asks `budget.weigh` alone, for the
figures its dry run states and its refusal reads: a build that waits for a slot is no
refusal. It sends one statement for each index table, whose answer is three sums (of
the deployment, the build's org and its namespace) and no namespace's row; computing
them reads every row of the state table.

A status reports the loaded bytes a namespace's `build` row records as its own, and
the block model of the namespace's parts otherwise: a row that a build of the release
before this one wrote holds no `loaded_by`, and one it failed for the index cache sums
every org's graphs.

The part counts (`budget.part_room`) answer whether more active parts fit one index
table within `vector_index_part_budget` and, on a managed service, whose migrations
ledger is a `Shared` table, every table together within four times it. A count that
cannot be read raises. No build of this release calls them, so the setting alone bounds
nothing.

### A search through the index

The vector leg of a document search (`hybrid_search` in
`server/knowledge/app/search.py`) ranks each namespace by its method: the scan's
statement on `chunks` for `exact` and `codes_first`, one statement for each, the graph for
`hnsw` and the clusters for `ivf` ([clusters of the coded
copy](#clusters-of-the-coded-copy)). A namespace a scan ranks reads its complete coded copy
in place of `chunks` where the request carries no filter but `shared_only` and needs no
more candidates than the ceiling, named as the copy's scan reads. The methods come from one
read of the org's slots (`methods.method_from`), so a state that cannot be read costs one
statement and one warning whatever the number of namespaces, and ranks each by its scan. A
scan is named as it reads: `codes_first` reads full precision, and is named `exact`, while
`LOOM_VECTOR_SEARCH_QUANTIZED_CODES` is false or `chunks` holds patch parts. A namespace
with no `method` row takes `LOOM_VECTOR_METHOD_DEFAULT_DOCUMENTS`; one whose method is
`hnsw` and whose graph is not built is ranked by the scan its column takes
(`codes_first` on a coded column, else `exact`). A build begins only for a namespace
whose `method` row says `hnsw`, so a namespace whose `hnsw` comes from the default alone
is ranked by that scan and named in no reason: no graph is planned for it. The read plan
(`vector_index_read.plan`) reads a graph under rules that keep the answer what the scan
would give, or say that it is not. The index proposes keys with exact distances,
`chunks` decides what is returned, and a search the index cannot answer in full is
answered by the scan, with the reason in the answer. The lexical and exact-key legs, the
access-mirror passes and the Postgres authority's filter after the statement read
`chunks` and never the index.

**Which index is read.** The state a search decides on is the org's state rows, each
namespace's ages computed by ClickHouse's clock, and the age of the newest beat of a
process below the state table's migration. A process reads the beat once for every org
and each org's rows once beside it, and keeps them 30 s
(`state.verified_states`): the rows are dropped with the beat, so no
search decides on a state older than that. The rows are read with sequential
consistency, so a `building` row or a `reset` another replica took before the read is
in it, which is what the 35.25 s wait before a drop relies on. Under the Postgres
authority the rows and their ages are Postgres's, and a read sees every write committed
before it.
The read is only for an org that has a namespace whose graph is asked for: any other
search costs the state read a write already shares. The rule is one function,
`IndexState.refusal` (`server/core/vectors/index/domain.py`): the graph is asked for; the
`build` row says `ready` and names the newest reset, the request's model and the query
vector's width, with no erasure's drop to come; and the row was written in the last ten
minutes and after that beat. The ages grow with the time since the read, so a stamp that
goes stale inside the cache period stops being trusted then. A state or a fleet that the
search cannot read is no index.

**Which request reads one.** A request that sends `brute_force` ranks every namespace by
the exact scan, whatever its method. One that reads a past record time, or hidden
chunks, which no graph holds, ranks a graph namespace by its scan. So does one whose
candidate count, `max(60, ⌈LOOM_VECTOR_HNSW_RESCORE_MULTIPLIER × LIMIT⌉)` for the vector
statement's `LIMIT` (8 by default), passes `LOOM_VECTOR_INDEX_CANDIDATE_CEILING`
(1,000). Every graph read sends its own `LIMIT` as
`max_limit_for_vector_search_queries`, above which ClickHouse scans the partition and
does not say so; the build's own reads of 160 candidates send theirs too, whatever the
ceiling.

A filter is never put on the graph's statement: ClickHouse applies it to the rows the
graph returned, which gives a short page of the wrong rows, and a source prefix is a
sort-key range, for which it scans the surviving ranges and does not open the graph. The
filters of a request are `search._filters`: `tags` and `exclude_tags`, `since_seconds`,
the document's date or creation time, the source filter (`sources`, `kinds`),
`uri_prefix`, `session_ids`, `source_classes`, `formats`, `block_types`, `match: "all"`,
`contains`, `facets`, the link filters (`linked_to`, `not_linked`) and the read of shared
documents only. The plan counts the rows they keep of each graph namespace
(`vector_index.filter_matches`, a count of every chunk version under them that stops at a
quarter second and is kept a minute for the same filters, values and `since_seconds`)
against the rows the build counted, a share of at most 1. Below
`LOOM_VECTOR_FILTER_POSTFILTER_MIN_SHARE` (0.3), or when the count fails, the namespace is
ranked by its scan, named `filtered`. A count that stops early undercounts, which only
sends more reads to the scan. At or above it the graph read asks for
`LOOM_VECTOR_FILTER_FETCH_MULTIPLIER` (10) times its candidates, at most the ceiling. A
filtered read the ceiling cuts, and whose page the graph serves, is named in `applied`:
`field` `candidates`, the candidates it wanted and the ceiling it asked for, and `setting`
`vector_index_candidate_ceiling`. The keyed read below applies the leg's whole `WHERE`,
its filters included, so a filter added later only costs recall until the count is taught
it. The label removals a request does not hold filter the same way, and are counted first,
by the same count under the label condition of the namespace's own rows: under the cut, or
when the count fails, the namespace is ranked by its scan, named `permission`, and its
filters are not counted. A read the removals alone widen and the ceiling cuts names no
entry in `applied`: it would tell the reader that a row of the namespace is hidden from
it, finer than `permission` says. The filter count of a namespace they narrow runs under
that condition too, so the share it plans on is what both leave. The count is of chunk
rows, the graph's own unit; the label summary's estimates count the heads of every
labelled table, and one document is many chunk rows. When the summary could not be read,
or the org holds more removals than `LOOM_LABEL_REMOVALS_MAX`, there is no entry to count:
the graph read takes every row as kept and asks for the candidates it would with no
removal, so its rescoring estimate is unchanged; the label predicate hides each row that
carries an entry the request does not hold, and a page it leaves short takes the refill
below, then falls back. The filter count runs under that predicate too, so a row the
request cannot read never decides which path ranks the namespace. Removals whose count
leaves every row are read the same way. The status of an index plans without the reader's
removals, so it says what the namespace serves whoever asks. The copies of an assigned
source that are withheld are left out by a term the plan cannot count, so a namespace that
holds a withheld source is scanned while it does.

The plan also refuses a set of graph reads whose rescoring estimates reach the
rescoring bound. The build records each estimate for a read of 160 candidates, and
ClickHouse rescores a granule for each candidate, so the search multiplies the sum by
its own candidate count over 160: 2.25 times at the default hybrid leg of 360
candidates, 6.25 times at 1,000. The product is exact for a part whose graph caps the
count and high for a part with no graph, so it errs towards the scan.

**The read** is two statements for each group of the request's graph namespaces that
ask for one candidate count under one fallback, beside the scan of its other
namespaces:

1. The candidate statement, with `LIMIT` the candidate count,
   `hnsw_candidate_list_size_for_search = max(LOOM_VECTOR_HNSW_EF_SEARCH, count)` (256
   by default), `max_limit_for_vector_search_queries` the same count, and
   `LOOM_VECTOR_INDEX_READ_TIMEOUT_MS` as its limit in ClickHouse
   (`timeout_overflow_mode = 'throw'`). The server waits 0.25 s longer, so ClickHouse's
   limit ends a slow read; either time-out is answered by the scan as `cold`.
2. In the server: the rows flagged retired and a key's second row are dropped, and the
   nearest `LIMIT + 10` keys are kept, divided by the share of rows the plan expects a
   filtered read's filters to keep. ClickHouse returns the candidates nearest first, so
   this is one pass over at most the ceiling's short rows. The statement cannot do it:
   the page's completeness below needs the count of rows the graph returned, and a
   filter or a `LIMIT BY` beside the graph read is the shape ClickHouse scans for.
3. The keyed read of `chunks` (`source_candidates.chunks_at`, 64 keys a statement):
   the hit columns under the leg's own scope, which is the org, these namespaces, the
   model, `embedding_dim > 0` and the live-chunk predicate, at exactly those keys.
4. Each row takes its distance from step 1; the rows are ordered by distance, then by
   key, and cut to `LIMIT`. A filtered read whose page is short reads the rest of its
   candidates the same way.

The page is whole when it holds `LIMIT` rows, or when the candidate statement returned
fewer rows than it was asked for and every unflagged key was read. When `LIMIT` live
rows are among the nearest candidates, every live chunk nearer than the last of them is
among those candidates too, so an index row whose chunk was retired or deleted costs a
spare key or a fallback and never a silent miss. A candidate statement that returns
fewer rows than it was asked for, and fewer than the builds counted when they last
vouched for the indexes (`rows` in each `build` row's `detail`), is no page:
`chunk_vectors` loses rows only by a partition drop, a build's swap or a TTL merge of
rows past their expiry, so such an index is empty, being built again or lost rows the
next pass records. A filtered read whose page is short asks the graph once more at the
ceiling, when the rows its namespaces rescore there stay under the rescoring bound, and
reads every key of that answer the first read did not, so no chunk the first read found
is served ahead of a nearer one only the refill returned; still short, or with no such
refill, its namespaces are ranked by their scan, named `filtered` (or `permission` when
only label removals filter it), and their indexes are read again by the next search.
Otherwise, and when either statement fails or passes its limit, the scan runs for those
namespaces and the process leaves their indexes alone for 30 s. The two lists merge by
distance: both tables store a chunk's vector as `Array(BFloat16)`, so both statements
compute the same cosine distance for a key.

Tenant isolation does not rest on the index. The candidate statement is scoped by the
token's org and the namespaces the gate admitted, both partition-key columns, and the
keyed read applies the leg's scope again on `chunks`: only its rows are returned. A
wrong or stale index row can cost recall or a fallback; it cannot add a row.

| The namespace's method is `hnsw` and                                                     | Ranked by | `vector_index_skipped` | `degraded` |
| ---------------------------------------------------------------------------------------- | --------- | ---------------------- | ---------- |
| the build is not `ready`, or is of another reset, model or width                         | the scan  | `building`             | no         |
| the indexes' rescoring estimates reach the bound                                         | the scan  | `merging`              | no         |
| the request reads hidden chunks, or a source of the namespace is withheld                | the scan  | `filtered`             | no         |
| the request's filters keep under the share, or their count fails                         | the scan  | `filtered`             | no         |
| a filtered read's page is short at the ceiling                                           | the scan  | `filtered`             | no         |
| the label removals the request does not hold leave under the share, or their count fails | the scan  | `permission`           | no         |
| the request asks for more candidates than the ceiling                                    | the scan  | `page_size`            | no         |
| the request reads a past record time                                                     | the scan  | `version_resolved`     | no         |
| the request sent `brute_force`                                                           | exact     | `requested`            | no         |
| the stamp is stale or older than a beat below the migration                              | the scan  | `unverified`           | note       |
| the search's read of the state or of the fleet fails                                     | the scan  | `unverified`           | note       |
| a replica has not loaded the graphs since it started, or missed them since               | the scan  | `cold`                 | no         |
| the candidate statement passed its time limit                                            | the scan  | `cold`                 | no         |
| a statement failed, or the page is not whole                                             | the scan  | `failed`               | note       |
| this process saw such a failure or time-out in the last 30 s                             | the scan  | the same               | the same   |
| both statements returned a whole page                                                    | the index | none                   | no         |

A namespace with no `method` override that follows the documents default, `hnsw`, is
ranked by its scan until its graph is asked for: `below_min_size` in
`vector_index_skipped` while the build's discovery has not found it past
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`, and no reason while it waits for a source's
first full listing or for room in the memory budget. Once a reset and a `build` row that
names `hnsw` ask for the graph (`domain.asks_graph`), the rows above apply.

A `brute_force` request names every namespace `requested`, whatever its method. When the
state read a write shares fails, no namespace's method can be read: the search ranks each
by its scan and names none in `vector_index_skipped`. The deployment that turned its
indexes off (`LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES` at 0) does the same for every
namespace whose method is `hnsw`; one whose `method` row says `ivf` keeps its clustered
read.

`knowledge.search` and `search.query` answer `vector_methods` (`brute_force` for either
scan, of `chunks` or of a coded copy, `hnsw`, `ivf`, or more than one across a request's
namespaces), `vector_index_skipped` and `coverage.legs[].vector` (each namespace with
the path that ranked it, `exact`, `codes_first`, `hnsw` or `ivf`, and its reason), from
a record the leg keeps for the request (`vector_index_read.reporting`). The record is by
namespace, and a later leg over a namespace replaces the earlier one: a search that
fetches a deeper page of the same namespaces serves that page alone. The note is
`knowledge: vector_index_fallback (<reason>)`, recorded without counting against a
provider: one namespace's index does not mark the deployment. Another caller of the leg
gets the same read and keeps no record. A search reads a graph only once every replica
has loaded it since it started (`server/core/vectors/index/warm.py`): the build's own
read of each ready graph on every replica, under its 60 s limit, loads it. A search that
missed the cache on a replica, one that passed its time limit included, has the next
pass mark that replica cold and warm it again in the same row write, so only a replica
that warm-up does not reach stays cold. A graph read that still passes
`LOOM_VECTOR_INDEX_READ_TIMEOUT_MS` is answered by the scan, named `cold` in
`vector_index_skipped` and in the leg's `coverage.legs[].tier`, and recorded as
`out_vector_fallback` on the request's `loom.agent_events` row. `cold` is the plan's
last reason, decided only for a graph every other row of the table leaves to the read,
with the cold graphs counted towards the rescoring bound: a graph the request could not
read when warm keeps that other row's reason. A process one release
behind ranks a graph namespace of a filtered or past-time request, or one the caller's
label removals narrow, by its scan, named `filtered`: it names neither `permission` nor
`version_resolved`.

| Bound                                  | Value           | Where                                                          |
| -------------------------------------- | --------------- | -------------------------------------------------------------- |
| candidates for each row of the page    | 8, at least 60  | `LOOM_VECTOR_HNSW_RESCORE_MULTIPLIER`, `CANDIDATE_FLOOR`       |
| candidates above which a request scans | 1,000           | `LOOM_VECTOR_INDEX_CANDIDATE_CEILING`                          |
| the graph's candidate list             | 256             | `LOOM_VECTOR_HNSW_EF_SEARCH`                                   |
| share a filtered graph read must keep  | 0.3             | `LOOM_VECTOR_FILTER_POSTFILTER_MIN_SHARE`                      |
| a filtered read's candidates           | 10 times        | `LOOM_VECTOR_FILTER_FETCH_MULTIPLIER`                          |
| spare keys the keyed read takes        | 10              | `CANDIDATE_SPARE_KEYS`                                         |
| the candidate statement's time limit   | 1 s, 0.1 to 5 s | `LOOM_VECTOR_INDEX_READ_TIMEOUT_MS`, `SEARCH_READ_MAX_SECONDS` |
| the filter count's time limit          | 0.25 s          | `FILTER_COUNT_SECONDS`                                         |
| how long a failed index is left alone  | 30 s            | `INDEX_SKIP_SECONDS`                                           |

The spare keys are provisional, as the rescoring bound is.

A `vector_similarity` index is one HNSW graph per part. It does not fit the reads of the
memory, code and conversation tables, for four reasons. Unless a paragraph says otherwise, the figures come from ClickHouse 26.9
with 1M synthetic 1536-dimension vectors in tables shaped like `memory_embeddings` (its
sort key, `ReplacingMergeTree`, `index_granularity = 256`, one merged part per
partition), an index built as
`vector_similarity('hnsw', 'cosineDistance', 1536, 'bf16', 16, 128)`, and 30 queries per
filter; the command is in `bench/vector_index_vs_exact.py`.

**A tenant read never uses it.** ClickHouse searches the graph only when the primary-key
condition keeps every granule of the part. Every Loom vector read filters on
`(org, namespace)`, the prefix of every vector table's sort key. In every vector table
but `chunk_vectors` a part holds many tenants (`memory_embeddings` is
partitioned by month), so the read takes the tenant's granules and sorts them exactly: no index search
runs (`ProfileEvents['USearchSearchCount'] = 0`) and the read costs what the plain table
costs.
MiB read and p50 per query, every read under `FINAL`:

| Tenant share | Rows | Exact scan        | With the index    | Codes-first, LIMIT 60 |
| ------------ | ---- | ----------------- | ----------------- | --------------------- |
| 50%          | 500k | 1,478 MiB, 141 ms | 1,478 MiB, 140 ms | 134 MiB, 55 ms        |
| 10%          | 100k | 295 MiB, 491 ms   | 295 MiB, 476 ms   | 49 MiB, 44 ms         |
| 1%           | 10k  | 30 MiB, 57 ms     | 30 MiB, 55 ms     | 21 MiB, 18 ms         |
| 0.1%         | 1k   | 3.2 MiB, 12 ms    | 3.2 MiB, 13 ms    | 3.4 MiB, 9 ms         |

Compare the bytes: the 10% tenant's read was slower than the 50% tenant's in both runs,
so the milliseconds do not rank by size. The `vector_search_filter_strategy`,
`vector_search_index_fetch_multiplier` and `hnsw_candidate_list_size_for_search`
settings change nothing here: the index is never opened. The codes-first column reads
the fact leg's 60 rows at codes multiplier 1 (the leg's default is 3); recall@10 of those
60 rows against the exact top 10 was 0.95-1.00.

**Where it does run, a selective filter loses recall.** With a predicate outside the sort
key the graph runs first and the predicate drops its candidates afterwards. recall@10
against the exact answer, by `vector_search_index_fetch_multiplier`:

| Rows the filter admits | x1    | x10   | x100  |
| ---------------------- | ----- | ----- | ----- |
| all                    | 0.783 | 0.783 | 0.783 |
| 10%                    | 0.200 | 0.820 | 0.933 |
| 1%                     | 0.080 | 0.163 | 0.723 |

The unfiltered row is this graph's own recall on this data at
`hnsw_candidate_list_size_for_search = 256` (0.847 at 1024). A partition per tenant
makes the index run for tenant reads: the 50% tenant's read under `FINAL` then takes
76 ms instead of 141 ms, at recall@10 0.757, and the 10% and 1% tenants get 0.747 and
0.843. A partition per namespace is not a layout a table with thousands of namespaces can
hold, which rules it out for `memory_embeddings` and `code_chunks`.

**Under `FINAL` it serves superseded versions.** The graph returns rows of every version
before `FINAL` collapses them, so a key's newest version or tombstone loses to an older
row. `bench/ann_final_staleness.py` (30k keys, 3 versions each, 18 parts, 128
dimensions, 5 queries) on 26.9: recall@10 0.38 with 6.2 of 10 rows stale, against 1.00
and none for the `prefilter` arm, which leaves the index unused. Its `reread` arm, which
takes candidate keys from the graph and reads them again under `FINAL` with skip indexes
off, removes the stale rows (recall 0.90-0.98) and takes twice as long as `prefilter`
(37-39 ms against 20 ms), so the index then costs more than the scan it replaces.

**It doubles storage and slows writes.** The graph took 2.27 GiB beside 2.25 GiB of table
data. Copying the 1M rows into the indexed table took 135-166 s over two runs, against
17-51 s into a coded table without an index. With
`exclude_materialize_skip_indexes_on_merge` naming the index, a merged part carries no
graph at all; without it every merge rebuilds the graph. A graph also has to stay
in the vector similarity index cache, or a read loads it from disk. On this server
(`vector_similarity_index_cache_size` 5 GiB, `SLRU`), once the partitioned table's
graphs had been loaded, all 30 reads of the single-part graph missed the cache
(`VectorSimilarityIndexCacheMisses`), reloaded it and took 4.8 s instead of 9 ms.

The codes-first read is what cuts a large namespace's scan instead: at 100k rows and more it
reads 6-11x fewer bytes than the exact scan, inside the tenant's granules. An index becomes
worth revisiting when ClickHouse searches it within the primary-key ranges a read selects
and serves only each row's newest version.

### The memory vector index

`memory_vectors` is the index table of `memory_embeddings`, with its state in
`memory_vector_state` (`server/memory/domain/vector_index.py`). It shares the document
index's build, its state slots and its checks (`server/core/vectors/index/`); what
differs is below. Memory search reads it for a scope whose method is `hnsw`
([vector methods of memory scopes](memory-architecture.md#vector-methods-of-memory-scopes)).

**One partition per `(org, namespace, embedding_model, scope)`.** A search reads either a
namespace's own rows or its shared rows, so each scope has its own graph. One build
of the namespace fills both, under the namespace's `build` row. A row is the 7-tuple
`(scope, agent, user_id, session_id, memory_key, version, leg)`, its `created_at` and a
copy of a vector: the version's value vector (`leg` `value`), or its key vector (`key`).
Every version is its own row, so the table needs no `FINAL`.

**Two legs.** A version whose key vector has the build's width gets a key row beside its
value row, so the graph holds both vectors the fact statement scores a memory by, and
its build checks recall on each. The graph folds a key's two rows into one candidate at
the nearer of their distances, and the keyed read orders the candidates by the value
distance, as the scan does: a key row adds a row to a page only where the read missed
that memory's value row, never one the scan's order leaves out. The cost: key rows
double a graph's rows and the vector bytes its fill reads and writes, and take up to
half of each read's candidates. So a read asks for twice the candidates a read of value
rows would, clamped to `LOOM_VECTOR_INDEX_CANDIDATE_CEILING`, and a statement of more
rows than half the ceiling, which a read of half key rows could not fill, is scanned
(`page_size`: a pool above 125 at the defaults). Writes send key rows once every live
process runs migration 450 (`instances.fleet_at_cached`,
[rolling upgrades](rolling-upgrades.md)), which is also the index's migration: no build
begins while a process below it is live, so a build's walk always copies both legs. The
recall check samples both legs, at least ten rows of each the staging table holds,
scores each one against the exact scan of its own source column, and passes a graph
only when each leg reaches the floor; the `build` row keeps each leg's recall under
`checked_recall_legs`.

**The row predicate.** A row goes in for a `memory_embeddings` version that has no
tombstone, a status an unfiltered search serves, a type it reads, and the model and the
width the namespace's `build` row names. A stub (no vector yet) gets none, and a version
with no key vector of that width gets no key row. The index
rows of a batch are inserted before the batch itself, in blocks of at most 100
partitions, at the three statements that insert search documents, from the state of
each org read before the write takes any lock
(`tests/unit/test_memory_vector_insert_sites.py`). A failed index insert fails the
write before any search document goes in.

**Dead rows and their bound.** An index row that is not the servable head of its key is
dead: a revised version, the version under a tombstone, a key the store no longer
holds. The audit counts them one batch of keys at a time. The index is built again from
an empty partition when it holds more dead rows than live ones, or a row twice. There
is no age bound: a dead row is the vector of a version `memory_embeddings` still holds,
so it holds nothing its source does not. A namespace rebuilds after about as many
indexed revisions as it holds heads.

**How content leaves.** A row leaves `memory_embeddings` in one of four ways, and its
copy follows each (`tests/unit/test_memory_vector_delete_sites.py`):

- The user and namespace erasure sagas drop the partitions in the step
  `memory_vectors.drop`, by the two-reset drop of `chunk_vectors.drop`. A user erasure
  drops every namespace that holds a row of the user in the index or in `memory`: a
  summary or a shared copy of the user's memories is a search document of another
  identity in those namespaces.
- A redaction and the refusal cleanup of an orphan vector delete rows and then write a
  `purge` row. The build's next audit builds the index again when a purge row is newer
  than the build's start, so a deleted version leaves the index within one audit
  period plus the rebuild, and requests that pile up before an audit cost one rebuild.
  A failed index, which is never audited, is built again for such a row once its build
  is an audit period old. A namespace with no `method` row in the writer's cached
  state takes no purge row: no writer copies a row into it.
  No search serves a deleted version meanwhile: a search takes its rows from
  `memory_embeddings`. The start, not the drop, is the line, because a write may copy a
  vector between the drop and the row that stamps it.
- The decision purge (`decision_purge.delete_embeddings`) deletes a purged decision's
  rows and then joins the namespace's purge window, or writes a `purge` row when its
  caller asks for the copies to go now. The first windowed request writes a `purge_due`
  row whose `due_at` is 12 hours later (`PURGE_WINDOW_SECONDS`), or the caller's
  `due_by` when that is sooner; a later request writes nothing while a window newer
  than the build's start closes in time, or a `purge` row is pending. A request that
  cannot read the state writes a `purge` row, so a window that closed unanswered is never
  moved later. The first audit after `due_at` builds the index again, once for every
  purge of the window, so a copy leaves at worst about 13.5 hours after its request: the
  window, an audit period and the rebuild. The document purge joins the window of
  `chunk_vector_state` the same way; under the Postgres authority its `purge` and
  `purge_due` rows are Postgres's, which the build's audit reads.
- The retention TTL of `memory_embeddings` has a twin on `memory_vectors`, with the same
  window, the same namespace overrides and no warm tier, so the graphs stay on the hot
  volume, and another on `memory_vectors_staging`: a part keeps the TTL facts it was
  written under when the build moves it into the index table, and a TTL merge selects a
  part by them. The staging table's TTL drops only whole parts, as the documents' does.
  An index row carries its source row's retention stamps. Under the Postgres authority
  neither table has a TTL.

A tombstone keeps the row's version and its vector in `memory_embeddings`, so it needs
no change in the index: the audit counts the copy dead.

**Which namespaces get an index.** A namespace whose `method` row says `hnsw`, which
`knowledge.vector_search_set` writes for the `memory` class; the worker
`memory_vector_index` writes no such row. Migration 450 writes `default` over each one
written in the worker's name by a build of the memory index that chose its own
namespaces ([upgrades](../operations/upgrades.md#memory-search-reads-its-graphs)). Its build takes a build slot and
counts against the same memory budget as the document index's, since both index tables
share ClickHouse's index cache, and the partitions are bounded by what that budget
holds. A budget of `0` turns both indexes off and drops every partition. An operator
turns the memory index off alone by writing `brute_force` over its `method` rows
([upgrade procedure](../operations/upgrades.md#upgrade-procedure), step 26): the build
then drops each partition, as for a document namespace set to `brute_force`.

### The memory chunk index

`memory_chunk_vectors` is the index table of `memory_chunks`, with its staging table
`memory_chunk_vectors_staging` (migration 458, `server/memory/domain/chunk_vector_index.py`,
`server/memory/store/chunk_vector_index.py`). It shares the memory index's build, worker
and state table; what differs is below. The chunk leg of a memory search reads it for a
namespace whose memory method is `hnsw`
([vector methods of memory scopes](memory-architecture.md#vector-methods-of-memory-scopes)).

**One partition per `(org, namespace, embedding_model)`.** A row is a chunk's identity
(`agent`, `user_id`, `session_id`), its key `(session_id, chunk_index, content_sha256)`,
its `created_at` and a copy of its vector. `memory_chunks` is a
`ReplacingMergeTree(created_at)`, so `created_at` is a chunk row's version, and the
4-tuple of the key and the version names one row: the table needs no `FINAL`. The sort
key is the source's, which a build's walk reads in ranges.

**Its state follows the memory index's.** The two indexes share `memory_vector_state`:
the chunk index reads the namespace's bare `method` and `reset` rows, which
`knowledge.vector_search_set`, an erasure and a provider rebuild write for both, and keeps
its own `build/memory/chunks`, `purge/memory/chunks` and `purge_due/memory/chunks` rows
(`IndexSpec.own_slots`). Its gate is migration 458: no chunk build begins or vouches
while a process below it is live. The worker `memory_vector_index` runs the chunk
index's turns and the memory index's in one pass and budget, each pass the other one
first, so neither waits behind the other's builds for more than a pass. The chunk
index's outcomes are named `chunks.<outcome>`.

**The row predicate.** A row goes in for a `memory_chunks` row with no tombstone and a
vector of the model and the width the namespace's chunk `build` row names. Every chunk
insert goes through `refusals.insert_content_rows`, which sends the index rows of the
batch before the batch, inside the same publication, in blocks of at most 100
partitions; a failed index insert fails the write before any chunk goes in. A chunk with
no vector gets none.

**Dead rows and their bound.** An index row whose 4-tuple is not a live chunk row's is
dead: a chunk written again at a later `created_at`, a chunk under a tombstone, a key the
table no longer holds. A tombstone, a relabel and a restore write the chunk again at its
own `created_at`, the later insert winning the tie, so a relabel or a restore takes a
second index row of the same key. The audit counts both kinds, and the index is built
again from an empty partition when its dead rows and the rows beyond the first of a key
pass half its rows.

**How content leaves.** `memory_chunks` keeps no retention window, and neither do the
index tables. The user and namespace erasure sagas drop the partitions in the step
`memory_chunk_vectors.drop`, after `memory_chunks.tombstone`. A user erasure drops them
by the two-reset drop of `memory_vectors.drop`, in every namespace that holds a chunk row
of the user in the index or a row of theirs in `memory`, since the chunks of no user
under their memories and of a summary of them leave with theirs. A namespace erasure
waits out the chunk build's fill and drops the namespace's partitions before
`memory_vectors.drop`, which then deletes the state the two indexes keep: the wait reads
the chunk index's `build` row. A redaction's chunk delete, a decision purge and a label
erasure each request the chunk index's purge after their delete, as the memory index's
are requested: a rebuild that begins before the delete would copy the rows again.

### The coded copy of document vectors

`chunk_ivf` holds one narrow row for each version of a chunk that carries a vector (an
`embedding_dim` above 0 and a vector of that length): the chunk's key, its identity
columns, its label columns, its hidden flag, its retention stamps and its vector, which
the migrator stores under the `Quantized` codec at the declared width
([vector storage](#vector-storage)). It is where the `documents` class's vectors are
read, and from migration 441 on where they are stored: `chunks` keeps the vectors of an
access mirror's and a derived shadow's chunks alone. A namespace whose method is `ivf`
is read through its clusters
([clusters of the coded copy](#clusters-of-the-coded-copy)). The codec refuses a vector
of another width (code 190), so a chunk stored without a vector has no copy row. A
derived shadow's chunks have none either: a search scans a shadow's chunks beside
whatever reads its target ([labels](labels.md#storing-a-labelled-write)).

The table sorts by `(org, namespace, embedding_model, set_id, cid, source_uri,
chunk_idx, doc_version)` in granules of 256 rows, and bloom indexes on `user_id`,
`source_uri` and `embed_input_sha256` serve the keyed deletes. It is partitioned by
`part_key`, which no writer sends: its default puts a namespace with no band (`band` 0)
in one of 64 partitions it shares with other namespaces, and a namespace with a band in
the 8 partitions from it (`band + cid % 8`), so the number of tenants adds no partition.
A row of a clustered namespace carries its cluster id (`cid`, 1 or more) and the
namespace's band; every other row is in the fresh tier (`cid` 0, `band` 0), which every
clustered read probes. Every write leaves `set_id` at 0.
`tests/unit/test_schema_baseline.py` fails on a table whose partition default places
each tenant in its own partition, unless it is one of a bounded number of buckets.

**The copy row is written first.** Every statement that writes chunk rows writes their
copy rows before their index rows and the chunks
(`server/knowledge/app/chunk_writes.py`). A restore writes none: a retired version keeps
its copy rows until the retired-version purge deletes them with its chunks.

| What writes chunk rows                                  | Its copy rows, written first                                                                           |
| ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| a batch insert                                          | one insert of the batch's rows that carry a vector                                                     |
| a move's copy, a re-flag, a rewrite of a version's tags | one `INSERT INTO loom.chunk_ivf SELECT …` over the chunk rows the chunk copy reads that carry a vector |

A failed copy statement fails the write before the index or `chunks` holds anything,
with a retryable 503 (`BACKEND_UNAVAILABLE`): "The write stopped before any chunk was
stored: the vector copy of its namespace could not be written. Retry the write." A write
that went on would leave a live chunk out of the copy. A chunk statement that fails
after its copy statement leaves copy rows with no live chunk, as it leaves index rows.

**The vector is stored in the copy.** Every chunk write takes its copy rows, with no
gate: before it applies migration 441, the runner copies the rows each namespace's copy
lacks (`prechecks.copy_backfill_complete`), and the build before it, which serves beside
it during a rolling upgrade, writes and erases the copy too. Once every live replica of
every deployment runs migration 441 (`chunk_writes.vectors_dropped`, read through
`instances.fleet_at_cached` at every write), a chunk row of a
namespace whose vector is in the copy (`vector_copy.drops_vector`: every namespace but
an access mirror and a derived shadow) stores an empty `embedding` beside its
`embedding_dim`, and a copy of chunks takes the vectors of its copy and index rows from
the copy rows of the chunks it copies (`vector_copy.keyed_copy_sql`). An access
mirror's chunks keep their vectors for its per-item read, and a derived shadow's for its
scans, since it has no copy. A fresh install creates `chunks.embedding` plain; on one
still coded, the empty array is padded to the coded width once a probe or a refused
insert read it (`placeholders.PAD_WHEN_CODED`), and
`scripts/ops/vector_codec_rebuild.py --plain` rebuilds the column plain.

**The clear pass.** The rows written before migration 441 keep their vectors until the
`chunk_vector_clear` worker empties them, once every live replica runs the migration and
while `chunks.embedding` is plain: a pass reads the partitions that still hold such a
vector from the arrays' sizes alone (`chunk_vector_clear.PENDING`), and sends the
`ALTER TABLE loom.chunks UPDATE embedding = []` of the oldest one, not waited for, only
while the table has no other unfinished mutation, so an erasure's delete waits behind at
most one partition, and only once the last clear has been finished for longer than the
document purge's and the retired-version purge's intervals, so each of them, which ends
a pass that meets a mutation of the table, runs a pass between two clears. A pass that
finds none left reads again an hour later.

**Removal.** Rows leave by lightweight deletes, never by a partition drop, since a
partition holds other namespaces' rows. `chunks.delete_versions` deletes a version's
copy rows after its chunks and before its postings; the retired-version purge and the
document purge delete them after the chunks they delete; an erasure's
`chunk_ivf.recentre` step deletes a namespace's rows, or a user's by `user_id`, after
`chunk_terms.erase`, under the legal-hold filter, and again when a hold is released.
Retention gives the table the TTL of `chunks` (`LOOM_RETENTION_CHUNKS_DAYS` and each
namespace's `retention_days`), with no warm tier. A restamp rewrites the stamp columns
by `ALTER UPDATE` and never writes a patch part, which would turn off a codes-first read
of the table, and no statement updates the vector.
At an embedding rebuild's publication the table is published at the new width with a
copy row of every chunk vector the rebuild wrote, each in the fresh tier: each page of
the `chunks` rebuild writes the copy rows of its new vectors into the copy's twin
(`provider_copy_twin.write_copy_page`), which the verification counts against them
([provider reconfiguration](provider-reconfiguration.md#rebuild-staging)).
`vector_centroids` is published empty beside it, and the namespaces' `generation`,
`copy/documents`, `maintenance` and `recentre` state rows are cleared, so each clustered
namespace trains again and no split plan or recorded cluster names an id of the old
copy. Last, after the views are bound again, the live chunk rows of the new model in the
namespaces whose vectors are in the copy are counted (`vector_copy_state.recount`), eight
state writes at a time and for at most `provider_rebuild_backend.RECOUNT_SECONDS`, since
writers stay drained until the rebuild ends; the daily count writes any row it left. A
page of the `chunks` rebuild, once every live replica runs migration 441, stages its
chunks without the vectors its copy rows hold, as a live write stores them, so the
published `chunks` holds no second copy of them. A rollback to a build without the table empties it and deletes the same
four slots' rows
([rollback](../operations/upgrades.md#rollback)).

### Reads of a chunk's vector

The reads that take a chunk's vector take it from the copy, for every namespace but a
derived shadow: from migration 441 on, every namespace's copy is complete.

| Read                                      | From the copy                                                                                                                                                                                                                                                                                                                          |
| ----------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| the vector leg's scan                     | every scan the leg ranks itself (at a past time, filtered, brute-force, literal, of hidden chunks, the rewrite leg's, which measures its second distance on the copy row too, and the audience count's) ranks the copy rows codes first, as the scan of `chunks` ranks (`vector_copy.ranked`), then reads the hits' rows at their keys |
| the rewrite leg's distance from the query | on the index, cluster and copy pages, read from the copy row at each hit's key beside the hit's row (`vector_copy.distances`)                                                                                                                                                                                                          |
| the lexical leg's exact distances         | read at the page's keys, 64 a statement, beside the read of their rows (`vector_copy.distances`); a key with no copy row orders last                                                                                                                                                                                                   |
| the lexical and exact-key tie groups      | rank the copy rows of the group's chunk keys (`lexical.nearest`)                                                                                                                                                                                                                                                                       |
| a write's stored-vector lookup            | by the write's addresses and by the namespace-wide probe (`vector_copy.vectors_by_input`)                                                                                                                                                                                                                                              |
| the near-duplicate check                  | joins the copy rows to the chunks it compares, by key                                                                                                                                                                                                                                                                                  |
| the `hnsw` build's recall check           | its exact neighbours of a stored vector (`vector_index.EXACT_NEIGHBOURS`)                                                                                                                                                                                                                                                              |

A scan applies its scope to the copy rows themselves where they carry every column it
reads: the label columns, the hidden flag, the user, the session and the address, which
the filters on the user (`shared_only`), the sessions, the address prefixes and the links
read. Their liveness, now or at a past time, reads `loom.chunk_supersessions` as the
chunks' does (`live_copy_sql`, `live_copy_at_sql`). A scan with a filter on a column the
copy does not carry (a tag, a date, a source, the text) ranks the copy rows of the chunk
keys its scope selects, and so does a tie group, whose keys are one exact score's
candidates (`lexical.ranked_sql` with `keyed`). ClickHouse holds those keys in memory,
and the set of keys prunes the copy's granules through its sort key and its bloom index
on `source_uri`, so the scope's chunks are read once. Over one namespace at a past time,
with 64-value vectors, the keyed form used 145 MiB in 0.71 s over 1,000,000 chunk rows
and 663 MiB in 16.6 s over 10,000,000, and the copy rows' own scope 4.6 MiB in 0.13 s and
8.5 MiB in 1.1 s. So a scan's keyed form holds 1,000,000 keys at most
(`vector_copy.KEYED_ROWS`): a count of the chunk rows its scope selects, which stops one
row past the bound, is sent first, and the sets the scope's own terms build (the retired
ingestions, the withheld sources) are not bounded. A filter that keeps more is a broad
one: the scan ranks the copy rows under the rest of its scope, 16 times as many as it
returns with its spare rows, and keeps those whose chunks the filter holds, reading the
window's keys a page's keyed reads at a time until it holds enough, then the hit columns
of those alone. When that leaves fewer rows than it returns, the scan ranks the keys the
filter keeps a run at a time (`vector_copy.ranked_in_runs`), in the order of the chunks'
sort key, by namespace and then by address. A statement reads the namespace and address
of the 1,000,000th chunk row the filter keeps past the run before, reading the rows in
that order and stopping there, and the run ends at that address, so it takes at most one
address's rows past the bound; then the run is ranked in the keyed form under its range
of the sort key, which prunes the granules of both tables, and its nearest rows are
merged with those of the runs before. Over 10,000,000 one-chunk documents of one
namespace, each run's end took at most 35 MiB and 161 ms (89 MiB before the table's
parts merged), and the eleven of the cut 1.4 s, where one statement that counted the
rows at every address to cut every run took 361 MiB and 6.7 s. So no statement holds
more than a run's keys, and the filter's chunks are read twice, once to cut the runs and
once across their rankings.

A scan's ranking takes ten rows past its page (`CANDIDATE_SPARE_KEYS`), as the copy's
page does, and reads the chunk row of each at its key under the scan's scope; the
audience count reads the key alone. A key the copy holds twice (a rewrite, an
assignment or a split inserts its row again before the delete of the first one applies)
is read once, and a copy row whose chunk the scope does not hold (an erasure deleted the
chunk before its copy row) is left out. A page still short while the ranking returned
every row it asked for ranks 16 times as many rows once more, and reads the chunk rows
only of the keys the first ranking did not return; a broad filter's scan sends that
ranking a run at a time, with no window first, since a deeper window would most likely
fall short as well. A page that ranking leaves short too, while it returned every row it
asked for, is served short, with `knowledge: copy_page_short` in `degraded`: the copy's
nearest rows are then of chunks the scope no longer holds, such as those of an erasure
stopped between its chunk and copy steps, and each deeper ranking would read 16 times as
many chunk rows.

The copy is ranked codes first where its own column carries the codec, with the same
BFloat16 values the chunks held. A derived shadow has no copy. A scan, those of the
namespaces whose rows it reads only to count them as withheld from the caller's audience
included, ranks the copy rows and, beside them, the chunks of the readable shadows,
merged by distance; a tie group and the near-duplicate check read a readable shadow's
chunks beside the copy the same way. The scan that answers a failed or short read of an
index, the clusters or a whole copy ranks the copy rows too. A failed statement of a
read of the copy fails that read, as a failed statement on `chunks` does
([failure and recovery](failure-and-recovery.md#known-limits)). An access mirror's
per-item read ranks its chunks' own vectors. The copies of a revision's vectors into the
copy or the index read them from the copy rows of the chunk rows they pick
(`vector_copy.keyed_copy_sql`), joined at the chunk's own width; the index's fill takes
no chunk an erasure stamped, a stamp the copy rows do not carry. The clear pass's count
reads only the arrays' sizes (`notEmpty(embedding)`, which ClickHouse reads from their
offsets).
`tests/unit/test_chunk_vector_reads.py` lists each statement that names the column, one
composed of fragments included, and each distance from it that a keyed read of the chunk
rows (`source_candidates.chunks_at`) takes as a column: the rewrite leg's
(`query_distance_column`) and the lexical leg's.

### Clusters of the coded copy

A namespace whose `method` row says `ivf` is read through its coded copy: one candidate
statement over the clusters nearest the query, codes first, then the keyed read of the
hits on `chunks` that an index read makes. Below the class's scan threshold
(`LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS`) the copy is read whole, as one cluster.

**Centroids.** `vector_centroids` (migration 363) holds each generation of a scope's
centroids, sorted by `(org, namespace, vector_class, scope, embedding_model, generation,
cid)`: a unit `Array(Float32)` stored with no codec, the rows the cluster held at
training, the sample seed and `trained_at`. A generation is written whole by one insert
and never changed. The namespace's `generation` state row names the one that serves,
`<generation>:<token>`, with its band, probes, codes multiplier and fresh tier rows in
its detail, and `trained_at`, when a build named it, which a re-centre and a split
keep. A process loads a generation once per row value and keeps it
(`knowledge.ivf_routers`: 600 s, at most 1 GiB), for its reads' routing and its writes'
assignment: the reads and writes that miss together share one load, which reads the
centroids as RowBinary straight into a matrix. The token is drawn by the serve that
writes the row: an erasure of a namespace deletes its state rows with its generations,
and its next build numbers from 1 again, under another token, so no process routes or
assigns by the generation 1 it loaded before the erasure. Any other build numbers its
generation above every one the namespace's builds used, which each `build` row carries
to the next.

**The build** is a turn of the `knowledge_vector_index` worker's pass for each such
namespace, after the `hnsw` turns over the same state read and inside the same pass
budget (`server/knowledge/app/vector_ivf_build.py`). Its `build` row
(`detail.method = "ivf"`) goes `clustering`, `verifying`, then `ready` or `failed`, or
waits `queued` for a slot of `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT`. Its phases:

| Phase     | What it does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| --------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `train`   | Mini-batch spherical k-means, in a thread, on a hash sample of 76 rows a cluster read as RowBinary into float16 rows, for `rows / LOOM_VECTOR_IVF_TARGET_CLUSTER_ROWS` clusters, at most 32,768 (`router`) and at most what a 1 GiB float16 sample holds (`sample_memory`). It begins with at least 60 s of the pass's budget left. Its k-means++ seeds take at most half the time left, its first step runs whatever the time, and its other steps stop at the pass's deadline; the exact last step runs only when it ends before the deadline. The sample and the seeds are drawn under the generation's number. A first training numbers its clusters above every id the copy holds; a namespace clustered already keeps its ids and moves each centroid to the mean of up to 76 of the rows left in it, sampled by their key's hash at about 152 of each cluster's rows, so a granule with no sampled row is not read for its vectors, and one with no rows left is read as one cluster.                                                                    |
| `fill`    | Goes on: the copy holds every row of the namespace. A namespace with no generation is `ready` as one cluster.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `rewrite` | Moves the rows of no cluster of the generation (the fresh tier, and the ids of a generation that failed) into their cluster, a batch along a cursor in the table's key order (set, cluster, address, chunk, version), so a batch reads about its own rows of each part: 4,096 rows, fewer past 1,024 dimensions so a batch holds at most 4,194,304 vector values. It inserts each again, then deletes the former rows of consecutive batches together, by literal key and former `cid`, each delete as full as 512 KiB of keys sent as form fields allows, which ClickHouse applies after it answers: each delete is a mutation every part of the table takes. No batch begins while 8 of the namespace's deletes are unapplied: `system.mutations` finds them by a tag term each one carries. Once no row is left, a generation k-means trained is written again under a new number with the same ids, under the clusters lease, each centroid at the mean of up to 76 rows its id holds, which `verify` checks; a retrain's centroids are such means already. |
| `verify`  | Begins once every delete of the rewrite is applied: until then a moved row is read under both clusters. Then recall@10 of the clustered read, routed and clamped as a search reads it (`ivf.probe_ids`) and asking for the candidates a search of the default page asks for (160), on 30 stored vectors, picked by their key's hash, against an exact scan of the copy. A check the pass's budget cuts keeps its keys and the exact neighbours it scanned in the `build` row and goes on in the next pass. Below 0.95 it doubles the codes multiplier up to 100, then the probes while the fresh tier and the largest clusters of twice the probes stay within the threshold; past both it fails.                                                                                                                                                                                                                                                                                                                                                               |

The rewrite reads the unapplied deletes before each batch, and the check once a turn,
and neither waits on them: a build that waits for them keeps its row, the count in its
detail and the status's `detail` sentence, and fails (`deletes_unapplied`, counted in
`loom_vector_index_failed_builds_total` for `LoomVectorBuildFailed`) once it has waited
an hour. A turn stopped between a batch's insert and the delete of its former rows, or
before ClickHouse applied that delete, leaves its saved cursor behind rows it moved: the
next turn reads them again, inserts none whose key the generation's clusters hold
already, and deletes their former rows. A training stamps its start on the `build` row
and reads the state again before its sample and before its writes, as a fill batch
does, and so do the writes that serve or fail a build and the fill's writes of its
`copy/documents` row that follow no batch, so an erasure of the namespace waits them out
and a reset since drops what they would write.

A check that passes names the generation in the `generation` row and writes the build
`ready`; the generations below are deleted once no search can still route by them
(`SEARCH_HOLD_SECONDS` after the row). A check that fails writes `failed`
(`recall_check_failed`, counted in `loom_vector_index_failed_builds_total` for
`LoomVectorBuildFailed`) and leaves the `generation` row as it was: a namespace that
served a generation, which passed its own check, keeps it, and one that served none is
read as one cluster. The failed generation is deleted once no search can still route
by it, and the serving one never is; a failed build begins again a day after its last
write, on a new sample. A namespace below the threshold is `ready` with
`reason: one_cluster`, and an hourly look begins the build again once it has grown past
it. No build runs while a process below migration 363 is
live, nor with the memory budget at `0`.

**Partitions.** A namespace asks for a band at its first training: the lowest of 64, 72,
80, ... that no namespace holds and whose partitions hold no active part, while every
band and the new one keep their 8 partitions within `LOOM_VECTOR_INDEX_PART_BUDGET`
(`budget.allocate_band`). With no room it stays in its shared bucket, and its
`table/documents` row names the setting that held it.

**Writes.** A chunk write assigns each row of a namespace with a serving generation its
nearest centroid, in a thread: the rows' conversion goes 64 rows a step, so the event
loop waits a few milliseconds at most. Any other row goes into the fresh tier.

**The read.** The query's `max(LOOM_VECTOR_IVF_PROBES, the build's probes)` nearest
clusters by cosine, kept nearest first while the fresh tier and their rows stay within
the threshold (`ivf.clamp`); the fresh tier and every emptied cluster are always read.
The statement reads codes first, rescoring `max(LOOM_VECTOR_IVF_CODES_MULTIPLIER, the
build's)` times its candidates, under the request's label scope, within the time limit
of a clustered read (`SEARCH_READ_SECONDS`, one second). A clamp is named in the
answer's `applied` (`field: "probes"`, `setting: "vector_method_threshold_documents"`).
A failed statement, one past its limit, or a page short of rows the clusters still held
is answered by the scan, and the process skips the namespace's clustered read for 30 s.
A process's cached state says `ready` until it reads the state again, while an embedding
rebuild's publication empties the copy, which then holds only the rows written since.
So the `copy/documents` rows of the namespaces whose read came back with fewer
candidates than it asked for are read again, in one statement, and each that no longer
says its copy of the query's model is complete is scanned as `building`, with no skip.
A request with any filter, hidden chunks, a past record time, `brute_force: true` or more
candidates than the ceiling is scanned: the clusters' statement applies no filter. So is
a namespace that holds a withheld copy or rows the caller's label condition leaves out,
named `filtered`: the probed clusters are the query's nearest whatever the caller may
read in them.

**Upkeep.** Every change of a namespace's clusters runs under its clusters lease
(`vector_ivf:<org>:<namespace>`, `server/knowledge/app/vector_ivf_maintenance.py`): an
erasure's re-centre, a split, an assignment, and the build's training, rewrite and
serve, so none of them writes a row or a centroid back across another's delete. The
same worker pass, after the builds and the copy count, which leave it the last 20 s of
the pass's budget, counts each namespace whose clusters are settled (an `ivf` build
`ready` or `failed`, or an `hnsw` namespace, with a serving generation) once an hour into its `maintenance` state row (`fresh_rows`, `oversized`),
which the status reads. It reads the namespace's state rows and its build again under
the lease, so a build begun earlier in the same pass is left alone, and first re-centres
the clusters a purge recorded (below);
`loom.vector_ivf.fresh_rows` reports the largest fresh tier counted. The rows of no
cluster of the serving generation are moved into their nearest cluster once they reach
`LOOM_VECTOR_IVF_TARGET_CLUSTER_ROWS`, as the build's rewrite moves them. Up to 4
clusters past twice that target split in one generation:

1. the `maintenance` row says `split`, phase `copying`, with each (cluster, new id)
   pair and the generation to come;
2. 2-means on a sample of 4,096 rows of each cluster gives two centres, and the rows
   nearer the second are copied under a new id above every id the copy holds, inside
   ClickHouse, with their set, label columns, band and stamps as stored; a cluster
   whose live rows all fall on one side is not split, its copies are deleted, and the
   count leaves it out until it holds more rows than it did then (`unsplit` on the
   row), so the next oversized clusters take the 4 places; the row then names only the
   pairs split;
3. the new generation is written whole, each split cluster at the mean of the rows it
   keeps and each new one at the mean of its rows, and the `generation` row switches to
   it while it still names the generation the split began from;
4. the row says `switched`; `SEARCH_HOLD_SECONDS` later the copied rows are deleted from
   the cluster they left, by literal key, 10,000 keys a page; a pass whose budget ends
   writes the last key it deleted on the row, and the next goes on after it. The last
   delete waits until every replica applied it, and the deletes of a table apply in
   order, so every page before it is applied too. Then the generations below are
   deleted, and the row is cleared.

Until the switch reads route by the generation before, whose clusters hold every row;
after it a key read under both ids is read once. A split that stopped before the switch
deletes its copies and its generation; one that stopped after goes on with the pairs the
row names, also once a writer outside the lease named a generation without the new ids
(an erasure of the release before empties the `generation` row): its deletes may have
begun, so its copies, which a read of the copy as one cluster scans, stay. A count that
begins a split stamps `counted_at` on the row, as one that splits nothing does. An
erasure's re-centre inside the hold takes a split cluster's mean with the rows it copied
out, so once their deletes are applied each split cluster is re-centred from the rows it
holds. A split under way goes on whatever the state of the build or the method of the
namespace; a build trains, rewrites its rows and serves only once it has ended, since
its rewrite would move the split's copies back. Each split is counted in
`loom.vector_ivf.splits`. A split and an assignment keep each row's band, so a namespace
with no band keeps every row in its shared bucket.

**Erasure.** A build batch that writes copy rows first stamps `fill_started_at` on its
`build` row and reads the state again, and stops at a newer reset. The
`chunk_ivf.recentre` step waits out every fill of the index builds that began before
`chunks.supersede` ended. Then, for each namespace that
holds an erased row, under its clusters lease (60 s at most, or the step fails and runs
again): each cluster of the serving generation that holds an erased row moves to the
mean of its rows left, read while the erased rows are still there and leaving them out,
and a new generation with the same ids is written whole and named; a cluster with no row
left becomes an emptied one, which every read probes. Every other generation is deleted
next, among them any a training sampled before the erasure, so a build under way trains
again; only then are the erased rows deleted. A user erasure does the same for each
namespace whose `ivf` build is under way and where the user wrote a document, though it
holds no copy row of the user, and the generation delete is sent only to a namespace
that holds a generation other than the serving one. A step that stops anywhere finds the
erased rows again and runs the same sequence, or finds none. Each centroid a generation
serves with is a mean of rows its id holds: a training's last mean step takes each
sample row by the centroids before it while a copy row takes its nearest final one, so
the build moves a training's centroids to the means of their clusters' rows before the
generation serves, and a re-centre and a split take their
means by id; the `generation` row names such a generation in its `of_members` key. So
re-centring each cluster an erased row was in leaves no centroid computed from it, and
the clusters it did not touch keep theirs. A generation the row does not name so, which
a build before those means served, has every cluster moved by its first re-centre, by an
erasure, the upkeep, a split's end or the re-verify, which reads every row of the copy;
so can an erasure of a user whose rows are in most clusters, or the clusters a purge
recorded. Every re-centre therefore reads its clusters in id order, a statement per
batch, and a hold of the clusters lease starts no means statement after its first 240 s:
it writes the clusters it moved as a generation, and the next hold goes on after them.
An erasure's or a re-verify's next hold does so while the row names the generation the
one before wrote, and starts over once another writer named one; the upkeep clears from
the record (below) the clusters it moved and moves the rest at its next pass; a split's
end names on its plan how far it went. A re-centre of every cluster names on the row how
far it went (`members_to`), so the next hold, whoever takes it, goes on after it, the
first hold of each run of an erasure aside (below), and the generation it ends is
stamped `recentred_at` from its first hold. An erasure takes holds until the re-centre
ends, and deletes its rows in the hold that ends it. The erasure reaches the clusters
through the copy rows they hold, so a copy row deleted outside the lease (a version the
retired-version purge or the document purge removes, or a write's own chunks of a
document an erasure removed) records its cluster first: before and after the delete, the
clusters its rows hold are added to the namespace's `recentre` state row, under a lease
of their own (`vector_recentre:<org>:<namespace>`,
`server/knowledge/store/vector_recentre.py`), and a delete that cannot record deletes
nothing. A copy under the clusters lease can read a row before such a delete masks it
and commit after: a split's copy, an assignment batch and a rewrite batch read the rows
they copied from again once committed, and delete, on every replica, the copies of those
gone; the delete, which waits until every replica applied it, reads its rows again, and
records the clusters of any still held and deletes again, so one of the two reads
follows both the copy and the mask. These reads, and every read of the centroids, are
sequentially consistent: a copy or a generation committed on another replica just before
is seen. A user erasure re-centres every recorded cluster of the org's namespaces too,
and a namespace erasure under a legal hold those of its namespaces, by the serving
model; the upkeep re-centres those of each settled namespace before its count. Each then
clears the clusters it moved, but one recorded again after its read, and none while the
serving generation is stored under another model than the embedder's, as after a change
of model until the build that replaces it serves. In a namespace where the erasure
deletes nothing, it deletes only the generation that re-centre replaced, so a build
under way there keeps its progress, and clears the record only once the namespace holds
no other generation: a build's generation may hold a mean taken with a purged row, and
the upkeep re-centres those clusters once it serves. The copy's retention TTL, the
chunks' window, deletes rows with no lease and records nothing, so a centroid may hold
the vector of a row the TTL took: a user erasure therefore moves every cluster of each
namespace that serves a generation and holds a document of the user, the erased rows
left out, and a namespace erasure under a legal hold moves every cluster of its
namespaces. Such an erasure goes on, at the first hold of a run of its step, only from
the holds of its own saga, which the row names (`members_by`, a digest of the saga and
the rows it erases): another writer's mean may hold a vector of the erasure's that the
TTL took since, and a writer that moves a cluster such a re-centre covers drops the
name. A namespace where its own re-centre ended (`recentred_by`), where no other writer
moved a cluster since and none of its rows is left, is not moved again: no centroid
holds one. So no centroid keeps the vector of a row an erasure reaches; a user whose
documents the documents' own retention took as well leaves nothing for an erasure to
find. The means are read a statement per batch of clusters holding at most 1,000,000
rows by the generation's counts, whose sort key leads to those clusters' granules alone.
Each re-centre is counted in `loom.vector_ivf.recentres`. A namespace erasure with no
legal hold deletes the namespace's rows, every generation of its centroids and its
`generation` and `maintenance` rows under the lease, then the clusters it read from its
`recentre` row, and `vector_centroids.delete` deletes the centroids again. The clusters
an earlier release's copy back-fill trained and no read serves, for a namespace whose
method is not `ivf`, are not re-centred: for each namespace the user step touches, the
step deletes their centroids, with no hold's filter, as a centroid belongs to no
document, and then forgets them: the copy's row loses its generation, then a
`generation` row is emptied but for the ids, so the copy is read as one cluster
(`vector_copy_state.trained_namespaces`, `forget_clusters`). A saga that stops between
the two finds the same namespaces again, since their rows still name the generation.
Under a legal hold, a namespace erasure re-centres every cluster from the rows the hold
keeps, and so does the release that later deletes the held documents' rows, so the
namespace census leaves a held namespace's centroids out.

`loom erasure-re-verify --completed-since … --resume` re-centres, for a saga whose
copy step a build before this one ran (`chunk_ivf.delete` in its `steps_completed`,
where this build's step is `chunk_ivf.recentre`), every cluster of each clustered copy
whose `trained_at` (or
`recentred_at`, which such a run stamps) is older than the saga's census, and each
cluster that still holds a row of the saga's scope written before it. It runs one
namespace at a time under that namespace's clusters lease and takes no slot of
`LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT`: the slots are counted from the builds' state rows
within an index worker's pass, and a command writes none.

### The class graph tables

The classes `code`, `conversations`, `entities`, `tracker` and `other` each have one
graph table, `<class>_hnsw`, its staging table `<class>_hnsw_staging` and a state table
`<class>_vector_state`, created by migration 454 (`server/core/vectors/index/classes.py`).
One graph table holds the copies of every base table of its class, and a class's worker
`<class>_vector_index` builds them with the document index's build, state slots and
checks (`server/memory/app/class_index_build.py`, `server/core/vectors/index/class_store.py`).

| Base table (column)                       | Class           | Key                                             | Rows held                            | Scope           |
| ----------------------------------------- | --------------- | ----------------------------------------------- | ------------------------------------ | --------------- |
| `code_chunks` (`embedding`)               | `code`          | `path`, `chunk_id`                              | every live row of `loom.code_chunks` | `''`            |
| `code_summaries` (`embedding`)            | `code`          | `scope_path`                                    | file cards with a summary            | `''`            |
| `conversation_embeddings` (`embedding`)   | `conversations` | `thread_id`, `msg_id`                           | user and assistant turns             | `agent:<agent>` |
| `session_summaries` (`summary_embedding`) | `conversations` | `agent`, `user_id`, `session_id`                | every live digest                    | `agent:<agent>` |
| `entity_vectors` (`entity_embedding`)     | `entities`      | `agent`, `user_id`, `entity_text`, `memory_key` | every live edge                      | `''`            |
| `qa_item_embeddings` (`embedding`)        | `tracker`       | `kind`, `number`                                | every live item                      | `''`            |
| `categories` (`embedding`)                | `other`         | `name`                                          | every live category                  | `''`            |

A label's own chunk table (`LOOM_CODE_VECTOR_TABLES`), `code_chunks_prefix`,
`code_answers` (the answer cache), `entity_summaries` (read only for the entities a query
names) and `query_nodes` stay on their scan (`classes.UNINDEXED` says why). An answer
cached in one code namespace that quoted the memories of another is deleted with that
other namespace, and a copy in the asking namespace's graph would stay behind it.

**One partition per `(org, namespace, embedding_model, base, scope)`.** `base` names the
base table, so a read of one base table searches graphs of its rows alone. A
conversation's rows go to their agent's scope, `agent:<agent>`; every other row goes to
the namespace-wide scope `''`. One build of a namespace fills every base table and scope
of the class, under the namespace's `build` row. Its fill copies a batch of a base table
in one `INSERT … SELECT`, which may span at most 100 partitions, so a batch of the
conversation tables ends before the first key of its 101st agent's scope
(`class_store.batch_end_sql`).

**A key that sorts as its base row does.** A row carries `item_key`, the base row's key
columns after `(org, namespace, embedding_model)`, each written as hexadecimal and joined
by `.`: a `String` as the hex of its bytes, a `UInt64` as 16 hex digits, a `UUID` in the
order ClickHouse sorts UUIDs in. So `item_key` sorts as the base table's sort key does:
the build walks each base table by primary-key ranges and finds the range of the graph
table that holds the same rows. A row also carries the base row's version (its
`version`, or the milliseconds or seconds of its time column), its identity columns
(`'-'` for those the base table lacks) and a copy of its vector, `Array(BFloat16)`.

**The index row is written first.** A writer of a base table sends the index rows of
its batch before the batch, once the namespace's method for the class is `hnsw` and its
`build` row names a model and a width (`class_index.write_rows`,
`tests/unit/test_class_index_insert_sites.py`); a failed index insert fails the write.
The insert is committed and builds no graph, as the document index's is, in blocks of at
most 100 partitions: a shared [batched insert](#batched-inserts) flush could join more
partitions than one insert may span, and fail every insert waiting on it. A merge of a
partition's parts builds the graph of the part it writes. A version row that copies a
stored row (a saved-message mark, a turn handed to another agent's copy) and a tombstone
send none: the next audit counts the copy that names a row no longer live.

**A search proposes keys, and the base row decides.** A read of a scope whose method is
`hnsw` asks the graph for candidates, as a document search does, and runs its own
statement, with every filter and `FINAL`, over the base rows of those keys
(`class_index.nearest`). A page shorter than asked, while the graph had more to give,
asks for four times as many candidates, up to `LOOM_VECTOR_INDEX_CANDIDATE_CEILING`,
while the share of the candidates the page kept says the ceiling's would fill it; else
it scans. A read that narrows the scope with filters of its own (a path prefix, a kind,
a wall, a set of sessions, a thread, a role, a writer list, a label), that spans scopes
(every agent of a conversation, several namespaces of an entity boost), or that asks for
more rows than the ceiling scans, as does a read of a graph that is not built, not
loaded on every replica, or failed a read in the last 30 seconds.

A read of one user's rows reads the graph: the session-digest leg (one agent's
partition) and the entity boost (the namespace's) keep the asking user's rows alone,
which is every row of a personal namespace. In a scope many users share, the first page
keeps a small share of the candidates, so the read sends one candidate read and one
keyed read before its scan. A read of named sessions alone (`conversation.search`)
counts as the whole scope: it leaves out only turns appended under the thread id `''`
or `-`.

**The recall check stays within a partition.** The build samples staged rows and
scores the graph's neighbours of each against an exact scan of the same base table and
scope, in the staging table.

**Dead rows and their bound.** A copy whose base row is no longer live at its version is
dead, and a key held twice counts as dead once. The audit counts them; the index is
built again when they pass a share of its rows, or once any has been there for a build
ready for seven days.

**How content leaves.** A namespace erasure drops every partition of the five graph
tables, their staging tables and the state rows in the step `class_vectors.drop`. A user
erasure drops the entity index of every namespace that holds an entity row or a memory
row of the user (`class_vectors.drop_entities`, before `memory.retire`, since an entity
row of another user can name a memory key of the user) and the conversation index of
every namespace that holds a turn or a digest of the user
(`class_vectors.drop_conversations`, after `conversations.tombstone`). A save writes no
index row, so the copy of a turn written unowned and saved by the user names no user:
`class_vectors.mark_conversations`, before `conversations.tombstone`, asks for the index
of each namespace where a turn names the user, or where the user saved a message and the
state holds a `method` or `build` row, to be dropped, and the drop step reads those
requests. A session erasure drops the conversation index of the session's namespace when
it holds a turn of the session (`class_vectors.drop_conversations`, after
`conversations.tombstone`), and the namespace's conversation reads scan until the build
has filled it again. A user or session erasure deletes the `build` row of each namespace
whose index it drops with the partitions: the row's cursor and recall sample are keys of
base rows, which encode key columns such as a user id or an entity's text, and the build
begins again with no row. The code, tracker and other indexes copy no row of a person,
and no row that the erasure of another namespace deletes. At the publication of an
embedding rebuild the tables are emptied and declared for the new width.

**Which namespaces get an index.** One whose `method` row in the class's state table
says `hnsw`, which a namespace admin writes with `knowledge.vector_search_set` after a
dry run priced the graph by the rows its build copies
([upgrades](../operations/upgrades.md#class-graph-indexes)); a class default of `hnsw`
builds no graph. An agent's conversations scope takes a scan alone, since one build
fills every agent's partition of the namespace. The builds take build slots and count
against the vector index memory budget beside the document and memory indexes, and a
budget of `0` turns them off and drops every partition. No class build begins, and no
set queues one, while a process below migration 454 is live
([rolling upgrades rule 913](rolling-upgrades.md#the-rules)).

## Text indexes and lexical search

| Table               | Index                           | Indexed expression      | Tokenizer         | Merged parts                               |
| ------------------- | ------------------------------- | ----------------------- | ----------------- | ------------------------------------------ |
| `chunks`            | `content_text`                  | `content_lc`            | `splitByNonAlpha` | with `LOOM_KNOWLEDGE_TEXT_INDEX_MERGES` on |
| `chunks`            | `context_text`                  | `context_lc`            | `splitByNonAlpha` | with `LOOM_KNOWLEDGE_TEXT_INDEX_MERGES` on |
| `code_chunks`       | `idx_code_chunks_content_ng`    | `lower(content)`        | `ngrams(3)`       | yes                                        |
| `code_chunks`       | `idx_code_chunks_lexeme_tokens` | `lexemes`               | `splitByString`   | yes                                        |
| `conversations`     | `content_text`                  | `lowerUTF8(content)`    | `splitByNonAlpha` | yes                                        |
| `memory_embeddings` | `content_excerpt_text`          | `content_excerpt_lc`    | `splitByNonAlpha` | yes                                        |
| `memory_embeddings` | `content_excerpt_stem_text`     | `content_excerpt_stem`  | `splitByNonAlpha` | yes                                        |
| `memory_embeddings` | `content_excerpt_lemma_text`    | `content_excerpt_lemma` | `splitByNonAlpha` | yes                                        |
| `memory_evidence`   | `content_lc_text`               | `content_lc`            | `splitByNonAlpha` | yes                                        |

All nine use `GRANULARITY 100000000`: one granule per part, a per-part posting list.

The `conversations` index serves `conversation.search`'s words ranking
(`server/knowledge/store/session_lexical.py`). It is on the expression `lowerUTF8(content)`,
so every predicate spells that expression: `hasAnyTokens(lowerUTF8(content), …)` keeps
the turns holding any of the query's rare words, `hasAllTokens` those holding all of its
words or a phrase's words, and `match(lowerUTF8(content), …)` then checks the phrase. The
ranking reads with `query_plan_direct_read_from_text_index = 0`, since it also reads the
text it scores; the per-partition count of the candidate cap reads with it on, from the
index alone. `memory_evidence.content_lc_text` indexes the kept evidence turns the same way.
Parts written before an index existed are read by scan until
`scripts/ops/materialize_partitions.py` builds it
([upgrades](../operations/upgrades.md#session-searchs-word-indexes-and-statistics)).

The words ranking scores with `loom.session_term_freq`, an `AggregatingMergeTree` keyed
`(org, namespace, corpus, term_hash, month)` that two views fill on insert: per namespace,
corpus (recorded conversations, kept evidence) and month, a `uniqCombined64(12)` state of
the distinct turns holding each term, and on term 0 the turn count and summed length. A
term is keyed by its `cityHash64`, so the table holds no words. `uniqCombined64(12)` is
exact while small and then a fixed 3 KiB sketch with about 1.6% relative error, which
moves an IDF by about 0.016; `uniqExact` would hold every turn key of a namespace of
billions of turns. A search sums only the months inside the namespace's retention window
and caches each answer for `LOOM_KNOWLEDGE_BM25_CORPUS_TTL_S` seconds, as the chunk
statistics below are.

`memory_embeddings` indexes each of `content_excerpt_lc`, `content_excerpt_stem` and
`content_excerpt_lemma`, because `memory.search`'s lexical pool
(`server/memory/store/lexical_pool.py`) ORs a word match over the three: ClickHouse
combines the three indexes over that disjunction, where an index on one alone would keep
every granule. The pool ranks the rows that hold one of the query's words other than a
stop word by how many of its words they hold, reading no vector, then reads the page's
rows above the score at its cut by key and the rows at that score nearest first, codes
first where that read applies. Each pool statement reads the skip indexes under `FINAL` in
exact mode (`use_skip_indexes_if_final_exact_mode = 1`), which keeps every granule that
holds a newer version of a kept row, and keeps the text index's direct read off. The fact
statement of `search_mode: "lexical"` and of `bm25_hybrid` ORs a `memory_key` or cosine
disjunct into its word match, which no index serves: its `hasAnyTokens` runs on the
lowercase columns after the key prefix narrows the read. `content_excerpt_stem` is
`MATERIALIZED` (`stem(…, 'en')`), and `content_excerpt_lemma` is filled by
`build_embedding_row` with the query side's lemmatizer, so no server-side dictionary is
needed. The lexical legs match lowercase, stem and lemma forms; `bm25_hybrid` computes
Okapi BM25 in SQL from the statistics tables.

`memory.search`'s query spelling (`server/memory/store/query_spellings.py`) reads
`memory_spelling_freq`: per org, namespace, lowercase word and spelling, a
`uniqCombined(14)` state over the identities of the served rows whose excerpt writes that
spelling as a whole word of four or more letters. A whole-namespace lookup is one read by
the key prefix `(org, namespace, word)` that merges each spelling's states, so its cost
follows the spellings of the query's words and not the rows of the namespace. A state counts
a key once however often it is folded: every version of a key inserts its search row again,
and the late-row fold (`bm25_stats.index_late_rows`) can read a row the refresh already
folded. Like the BM25 statistics, the counts keep rows that left the read set until `loom
lexical-stats-rebuild` folds the namespace again, and a user erasure folds the user's
namespaces again. The roll-up has no user or session column, so a narrowed lookup counts the
caller's own rows of `memory_embeddings` instead.

`knowledge.search` ranks its lexical leg with three numbers for each namespace it
reads: the count of live chunks, their mean length, and each query term's document
frequency. The count and the mean are one aggregate over `loom.chunks.doc_len`, which
reads no text. `doc_len` is a `MATERIALIZED` column: the number of words of the
chunk's lower-cased context and text ([the word split](#the-word-split)), the length
the ranked statement scores with. ClickHouse computes it on every insert, whichever
build sent the row, and a copy made with `SELECT *` (a moved document, a rebuilt
vector column) computes it again. A part written before the column existed computes it
on read, from the two text columns, until a merge writes it. A length stored before
migration 460 counts a run of a script written without spaces as one word until
`ALTER TABLE loom.chunks MATERIALIZE COLUMN doc_len` writes it again. The document
frequencies are merged from the `chunk_term_freq` states.

Each server process caches a namespace's count and mean length, and each term's
document frequency in a namespace, for `LOOM_KNOWLEDGE_BM25_CORPUS_TTL_S` seconds. The
count and the mean are read when the namespace is first searched and a frequency when
its term is first used, so on a corpus that is changing each number is at most one such
period old and their ages differ by up to it. A frequency above the count it is scored
against counts as the count, so a term's weight stays positive: it scores as a term found
in every chunk. The frequencies keep superseded chunks until `loom lexical-stats-rebuild`
runs, so after deletes a common term can hold that weight for longer than the period. A
namespace with no chunk is not cached: the search after its first upload reads it again.
The cache is bounded, the oldest entries leave first, and it holds nothing another replica
needs: a process that restarts reads the numbers again.

The frequency cache keeps 50,000 entries, one for each namespace and term. A search with
more pairs of namespace and term than that, such as six terms over 10,000 namespaces,
would push out its own entries, so it is not cached: its frequencies are summed in
ClickHouse on each search, in one statement that returns one row a term. A term longer
than 64 characters is not cached either and is read on each search.

The `code_chunks` 3-gram index answers substring grep: it narrows granules and the exact
`position()` or `match()` predicate decides. The query must carry a
`lower(content) LIKE '%…%'` guard; a literal under three characters cannot use it.

Skip indexes prune the rest: `bloom_filter` on `tags`, `entities`, `files`, `concepts`,
`memory_id`, `content_sha256`; `ngrambf_v1` on `memory_key` and code symbol names; `minmax`
on `valid_to`, `invalid_at`, `version`, `embedding_dim`; `set` on `status` and
`memory_type`. A read of `loom.memory` by a large set of keys, such as the page statement
of `decision.review_queue`, sets `ignore_data_skipping_indices = 'memory_key_ngram'`: the
sort key already narrows it, and checking each key against each granule's ngram filter
took seconds for 75,000 keys.

### The word split

Memory and knowledge keyword search split a text into words one way on the write side
and on the query side (`server/core/bm25.py`). A word is a run of the characters
`splitByNonAlpha` keeps, which splits at ASCII whitespace and punctuation other than
`~`, except in a run that holds a character of a script written without spaces between
words: Thai, Lao, Myanmar, Khmer, and Chinese and Japanese with the kana, CJK punctuation
and fullwidth forms they are written with (`bm25.UNSPACED_BLOCKS`). ICU's word break
iterator splits such a run into the words its dictionaries find, and a segment that
holds no letter or digit is no word, so `使用ClickHouse存储数据。` is `使用`, `ClickHouse`,
`存储` and `数据`. Korean puts spaces between words and is split as Latin text is: a
particle stays joined to its noun (`서울에서`).

- **Write side.** `bm25.words_sql(x)` splits by `splitByNonAlpha` and replaces each run
  that matches the class with `tokens(run, 'icu', 'en')`, only in a row that is not
  ASCII and holds a character of the class. It is the split of the four views that count
  terms (`memory_term_freq_refresh`, `chunk_term_freq_mv`, `chunk_context_term_freq_mv`
  and `chunk_terms_mv`), of `loom lexical-stats-rebuild` and of `chunks.unspaced_words`.
  That `MATERIALIZED` column stores the words of a chunk whose context or text holds a
  character of the class, and [] for any other chunk. The knowledge statements read a
  chunk's words from it, or split the runs of a chunk it holds none for
  (`lexical.WORDS`), and `chunks.doc_len` counts those words.
- **Query side.** `bm25.query_tokens` splits with icu4py, a wheel that bundles ICU (MIT,
  with ICU under the Unicode licence) for Linux on glibc and musl, macOS and Windows;
  the server image and Loom Lite install it from the lock. It finds the words
  ClickHouse's `icu` tokenizer finds: none differed over 296,000 words of Chinese,
  Japanese, Korean, Thai, Lao, Khmer and Myanmar text on 26.8 and 26.12, nor over
  942,000 words of Chinese, Japanese and Korean text in chDB 26.12 on Linux aarch64.
  `tests/unit/test_word_split.py` holds the two splits to each other on clickhouse-local
  and `tests/unit/test_chdb.py` in chDB; `tests/integration/test_unspaced_words.py` runs
  on the oldest release too, and the Lite smoke (`scripts/gates/lite_smoke.py`) finds a
  Chinese document by a word inside it on each platform Lite installs on.
  `memory.search`'s lexical, hybrid and rrf arm scores the lemmas of a query's words in
  ASCII letters, its words that hold a letter or digit outside ASCII, Korean and
  Cyrillic as well as these scripts, and every word of a run of these scripts, a Latin
  word written against one included, which the lemmas' word boundary does not find
  (`lexical.non_ascii_words`): `使用ClickHouse存储` scores `使用`, `clickhouse` and `存储`. Its
  lexical pool takes `recall.query_words` with such a run split into its words
  (`bm25.joined_words`). `bm25_hybrid` and `knowledge.search` score `query_tokens`.
- **Text indexes.** The indexes split by `splitByNonAlpha` and hold a whole run, so a
  word found inside one is no index token. A statement tests such a word as a substring
  (`bm25.holds_any_sql`, `arrayExists` over `position`, which takes any number of words
  where `multiSearchAny` refuses more than 255): memory's lexical and `bm25_hybrid`
  predicates and its lexical pool test it against `e.content_excerpt_lc`, and
  knowledge's token guard against the two lower-case columns. A substring test prunes no
  granule, so a knowledge text ranking with such a word reads the text columns of its
  namespaces whole; a ranking from postings reads its terms' ranges as for any word.
  Memory's lexical and `bm25_hybrid` predicates OR a key or cosine test that no index
  serves in any case. For such a word the lexical pool's `ranked` and `level_nearest`
  statements read the excerpts of every row of the namespace under FINAL; for a query of
  Latin words the text indexes prune them. `match: "all"` and the date-ordered read of
  `order: "recent"` keep a chunk for such a word only when its words hold it, as the
  ranked leg does.
- **Cost.** ICU runs only on rows that hold such a character: about 75 µs per KB of
  Chinese text on the insert (96 MB in 7.3 s on two threads). The gate adds 0.1 s per
  million ASCII rows of 290 bytes, and 0.9 s per million rows of European text with
  accents. A read that split the text would pay about the same: over 77,000 chunks of
  Chinese documentation, 100 MB of text, the mirror candidates stream would take 6.3 s of
  CPU for any query, an English one included, and the text ranking 6.4 s for `的研究`, whose
  particle `的` 72,000 of the chunks hold. Reading `unspaced_words`, the text ranking,
  `match: "all"`, the date-ordered read and the mirror stream take 0.15 to 0.48 s for
  `研究`, `的研究` and `搜索`, and the text ranking 0.28 s for `deploy`. Over a million memory
  excerpts of 316 bytes on average, half of them Chinese, on 26.12, the lexical pool
  reads every row for `研究`, which 1% of the rows hold inside a longer run: `ranked` reads
  941 MiB in 1.2 s and 2.4 s of CPU, and `level_nearest` 1.6 GiB in 1.7 s and 3.1 s of
  CPU. For `deploy`, a Latin word every granule holds there, the two read as many rows in
  1.0 s and 1.5 s; a rarer Latin word reads the granules its index keeps. The column
  takes about as many compressed bytes as the text it splits (46 MB beside the text's 47
  MB), the uncompressed words a statement reads are about three times the text, and an
  insert of such text takes about 10% longer. On the query side icu4py adds 14 ms to the
  import, 11 MB of memory and about 0.09 ms to a 320-character Chinese query; its wheel
  installs 43 MB, 33 MB of it ICU's data.
- **Rows split before.** Migration 460 changes the four views' select and the
  expression of `doc_len`, and adds `unspaced_words`, which is metadata only.
  ClickHouse splits every row inserted after it, whichever build sent it; a document
  frequency folded, a posting written and a `doc_len` stored before it keep whole runs
  until the operator rebuilds them ([rolling upgrades](rolling-upgrades.md), rule 925;
  [upgrades](../operations/upgrades.md#keyword-search-in-chinese-japanese-and-thai)). A
  part written before it computes `unspaced_words` on read, and so splits its chunks of
  these scripts at each read that names them, until a merge or `MATERIALIZE COLUMN`
  stores the column.

The session plane (`conversation.search`, `loom.session_term_freq`, the `conversations`
and `memory_evidence` indexes) keeps whole runs on both sides (`bm25.run_tokens`).

A Latin word written against such a run with no space (`使用ClickHouse`) is a word of the
frequencies and the postings, but a statement that looks a Latin word up in the text
indexes, which hold the whole run, misses it when the query writes the word on its own.
The knowledge text ranking's token guard does, and so do the terms of `match: "all"`,
which filter every leg whatever the ranking, the text term of `order: "recent"`, and
memory's lexical and `bm25_hybrid` predicates and its lexical pool, whose substring test
carries only the words of these scripts. So `knowledge.search` with `query: "ClickHouse"`
and `match: "all"` keeps no chunk `使用ClickHouse存储数据`, and `memory.search` in lexical mode
does not return an excerpt `使用ClickHouse存储` for `ClickHouse`. The ranked leg of a
namespace whose postings are complete finds it, with `match: "any"`. A query that writes
the word against such text as well finds the row: a statement that ORs the query's words
finds it by a word of the script, and `match: "all"` looks each word of that run up among
the chunk's words, the Latin one too (`search_match.joined_tokens`), so `使用ClickHouse存储`
keeps the chunk `使用ClickHouse存储数据。` and drops `使用Redis存储`.

### Rank, then read rows

The ranked lexical leg of `knowledge.search` sends a ranking statement and a row read,
and a third statement only when a tie group runs past the ranked rows. A namespace whose
[postings](#postings) are complete is ranked from them, and any other from the chunks'
text. Both rankings score with one BM25 expression, the same idfs and the same mean
length, so a chunk's score has the same bits under either.

**The text ranking** reads the two lower-case text columns, `unspaced_words`, the key
columns and the columns the request filters on. It takes a chunk's words once as `words`
(`lexical.WORDS`), keeps the chunks in which a query token has a positive count
(`hasAny(words, tokens)`), scores them with BM25 and returns the first `2 × top_k` keys
by score, then key: the key `(namespace, source_uri, chunk_idx, doc_version)`, the score
and the score's 64 bits. `chunks` is a plain MergeTree, so one key can hold several
rows: `LIMIT 1 BY` the key, after the order, keeps the best-scored row of each, and a
key takes one place. With a `LIMIT BY` between the order and the limit ClickHouse sorts
every candidate and not the first `2 × top_k`, so the statement's memory grows with the
candidates of the query's words, by one key and one score for each. It names no vector
and no `content`. A candidate is decided on the words the score counts, so no candidate
scores 0. Beside that test a token guard lets the text indexes skip the parts and
granules that hold no query token: `hasAnyTokens` over each of the two columns, joined
by `OR`, with the query's tokens as the indexes split them (`lexical.index_tokens`).
Neither index alone can rule a granule out of an `OR` over two columns; the plan's
`<Combined skip indexes>` step joins their answers and skips the granules both rule out.
The indexes' tokenizer splits at every ASCII byte that is not a letter or a digit, so it
also splits at `~`, at the control bytes and at DEL, where the `splitByNonAlpha`
function the score uses does not: `head~1` is guarded by `head` and `1`. A chunk whose
words hold a token holds each of its pieces as an index token, so the guard keeps every
candidate but one: a Latin word written against a run of a script written without spaces
(`使用ClickHouse`), which is a word while the indexes hold the whole run ([the word
split](#the-word-split)). A query token made only of those bytes has no piece, and the
statement then carries no guard. A word found inside a run of a script written without
spaces is no index token: the guard ORs a substring test of those words over the two
columns ([the word split](#the-word-split)). The statement that orders a tie group
carries the same guard.

**The row read** fetches the hit's columns and `cosineDistance(embedding, query)` at
exact keys, at most 64 a statement, under the same filters as the ranking. It returns
one row of each key (`LIMIT 1 BY` the key), so a key that holds several rows takes no
other key's place under the statement's limit. It decides
what is returned: a chunk retired between the two statements returns no row and is
dropped, and no other version stands in. Each key reads the granule that holds it, so
the vectors read are bounded by the page and not by the namespace.

**The page rule** says which keys are read. Two rows tie when their score bits are
equal, and ties are ordered by distance, which the ranking does not read. With `G` the
returned rows that share the score of the row at position `top_k`:

1. The row after position `top_k` has another score, or there is none: the page is the
   first `top_k` keys.
2. The cut splits `G`, and `G` ends inside the returned rows: the rows of `G` are read
   as well, and the nearest of them by `(distance, key)` fill its places.
3. `G` runs to the end of a full `2 × top_k` rows, so more of it may follow: one
   statement selects the candidates whose score has exactly those bits and orders them
   by the bare distance, with `LIMIT` the places `G` fills. That is the shape the
   codes-first scan serves ([query shape](#vector-storage)), so the order inside `G` is
   exact when `G` is no larger than that scan's short list and the short list's order
   otherwise; without the codes-first read the statement scans the group's full vectors
   and the order is exact. A `LIMIT 1 BY` between the order and the limit is not that
   shape, so this statement returns rows: a key that holds several rows among the
   nearest of `G` fills its places once, and the page is shorter by the repeats. A
   statement over the coded copy, where a key's row written again before the delete of
   the first applied ranks twice, reads `CANDIDATE_SPARE_KEYS` rows past the places,
   and each key keeps its nearest row.

The hits return sorted by score descending, then distance, then key. Each ranked page
adds one to `loom.knowledge.lexical_tie_group` under `resolution`: `none` (case 1),
`rows` (case 2) or `shortlist` (case 3).

**The postings ranking** reads `chunk_terms` alone. It selects the rows of the query's
terms in the request's namespaces and groups them by `(version_id, chunk_idx)`:
`maxIf(term_count, term = …)` is each query term's count in the chunk, in the query's
order, `any(doc_len)` is the chunk's length, and the BM25 expression is the text
ranking's. It returns the first `2 × top_k` ids by score, then id, with the score and
its 64 bits. A term is one range of the primary key in each namespace, so the
statement reads about as many rows as the query's terms have postings, plus the
granules at the ends of each range in each part, and no column of `chunks`. A chunk has
a posting for a word exactly when the text ranking counts the word in it, so both
rankings hold the same candidates. A query token longer than 128 bytes has no posting,
and both rankings drop it. Retired versions are left out by
`version_id NOT IN (SELECT version_id FROM chunk_supersessions …)` over the namespaces'
retirements under the request's model, 8 bytes a retired version. `shared_only` is the
posting's `shared` flag, and a search without `include_hidden` reads only postings whose
`hidden` flag is 0, so a chunk whose text the original hid takes no place of the ranked
ids. Any other filter of the request (tags, a source prefix, dates,
a source whose copies are withheld) is a key set inside the statement:
`(version_id, chunk_idx) IN (SELECT sipHash64(namespace, source_uri, doc_version),
chunk_idx FROM chunks WHERE …)` under the request's whole scope, which reads the key
columns and the filter's columns of `chunks`: never its vectors, and its lower-case text
columns only for `match: "all"` and `contains`. A
source prefix narrows that key set to a key range of `chunks`; the postings read is
still the namespace's ranges of the query's terms.

**The key read** turns the ranked ids into keys: one statement reads the chunk rows
(`term = ''`) of those ids and returns `(namespace, source_uri, chunk_idx,
doc_version)` for each. The row read then runs at those keys under the request's scope,
as after the text ranking, and `chunks` decides what is returned: an id whose chunk is
stored under another model, was retired since the ranking, or is gone returns no row.
The tie group's statement (case 3) takes its candidates from the same aggregate with
`HAVING` the group's score bits, as an `IN` subquery on
`(sipHash64(namespace, source_uri, doc_version), chunk_idx)`.

**The windows.** The first window is `2 × top_k` ids. When every id the page needs has a
row, the page is decided from that window: one ranking, one key read and one row read.
Otherwise every id of the window is read and the ids without a row are skipped; while
the rows found do not decide a full page and the last window was full, the next window
is read after the last id of the one before, by keyset on
`(score bits, version_id, chunk_idx)`, twice as large each time. A search reads five
windows at most, `62 × top_k` ids. Past that the page is returned short,
`loom.knowledge.lexical_page_short` counts it and the answer lists
`knowledge: lexical_page_short` in `degraded`, outside provider health: it is a state of
the namespace's postings. The retired-version purge removes the postings of the versions
it deletes before their retirement rows ([deletes and mutations](#deletes-and-mutations)),
so a purged version is never ranked. A retention that drops chunks and a build that
predates the table leave postings: the ids of those versions are ranked and skipped
until the [postings fill](#postings) removes them, at most 500 versions of a namespace
every two minutes, and 1,000 a pass over the deployment. The text ranking is never sent
for a namespace ranked from postings.

**Pruned scoring.** A namespace of at least `LOOM_KNOWLEDGE_BM25_PRUNE_MIN_CHUNKS` live
chunks, as the corpus statistics count them, is ranked from the postings that can reach
each window, and the window holds the rows of the ranking that scores every posting, bit
for bit (`server/knowledge/domain/bm25_prune.py`). A term's weight is below
`(k1 + 1) × idf`. Before each window a _seed_ scores exactly, under the request's
filters, the chunks of the first `16 × depth` postings in key order of the rarest terms,
until their postings reach that many, where `depth` counts the rows of the windows so
far. The score at `depth` among them, `θ`, is at most the window's last score. The terms
whose bounds sum below `θ` cannot bring a chunk into the window alone; each other term
has a floor, `θ` less the bounds of every other term, and the candidates are the chunks
that hold one of those terms at a weight of at least its floor: an `IN` subquery on
`(version_id, chunk_idx)`, which the primary key uses to skip granules. A skipped term's
postings are still read in the granules that hold a candidate, to score it, so the saving
is the granules of its range that hold none. The window keeps the rows that score at
least `θ` less a margin of 10⁻⁶ of the bounds' sum, and the tie group's statement reads
under the same candidates. A seed branch reads one term's range in one namespace in key
order with `max_block_size` set to the sample's size, so it stops about one block past
the sample in each part. The frequencies come from `chunk_term_freq` and are kept with
the idfs. A corpus read that fails prunes nothing: the ranking scores every posting,
which returns the same rows.

**Capped scoring.** A term the pruned ranking needs that holds more than
`LOOM_KNOWLEDGE_BM25_CAPPED_BLOCKS_MAX` blocks of 128 postings in a namespace is not read
whole. One statement reads, for each term past that cap, the key below which it holds
that many postings; the least of a namespace's keys is its horizon, and that window and
every later one of the search rank the postings below it. `version_id` is a hash of the
document version, so the chunks below a horizon are an even sample of the namespace's,
and the page ranks that sample. The answer's `coverage` names the documents leg `partial`
with the reason `lexical_capped` and `lexical: capped`, `degraded` lists
`knowledge: lexical_capped`, and `loom.search.lexical_capped` counts the request once. A
window after the one that read the horizons sends no seed: it ranks below them alone.

**Which ranking.** A namespace is ranked from postings when its `terms` row says
`complete` ([state](#postings)), as the process's 30 s cache of the org's state holds
it, and it holds at least as many chunk rows of versions not retired as live chunks with
a vector. Both counts are read by the statement that reads the corpus statistics, once
per `LOOM_KNOWLEDGE_BM25_CORPUS_TTL_S`. The comparison is one-sided: chunk rows beyond
the chunks (a posting whose chunk is gone) rank ids the row read drops. A state that
cannot be read ranks from text. So does a search at a past time: the postings ranking
leaves out every version retired by now. A request over several namespaces ranks each
by its own ranking and merges the two pages by score, then distance, then key.
`loom.knowledge.lexical_rank` counts the namespaces ranked under `method`: `postings` or
`text`. The answer names the same methods in `lexical_methods`, and in
`tie_shortlisted_legs` the leg whose tie group at the page's cut was ordered through
the short list (case 3), when a chunk of that group is on the page served: of two
merged pages, the group of one can fall below the cut. The leg records its page for the
request, as the vector leg records its method.

**One version of an address.** A write stores a new version's chunks, and with them
their postings, before its document row and the retirement of the older version, so for
a moment both versions rank. Neither ranking decides which is served: the page passes
through the serving check ([knowledge search](storage-authority.md#knowledge-search)),
which keeps the head's version under the Postgres authority and, under the ClickHouse
authority, the passages of the highest `doc_version` of each `(namespace, source_uri)`
among the ranked hits. A newest-version term in the ranking and row-read statements is
not used: it costs every search, covers this leg alone, and returns no passage of an
address whose ranking ran before the new version's postings and whose row read ran after
them. The page is not built a second time when a row read comes back short either: that
adds statements and leaves the window open for a faster row read. A page whose ranking
ran before a replacement's postings and whose row read ran after the retirement holds no
passage of that document.

**A hybrid search reads rows after fusion.** In hybrid mode each leg returns
`max(3 × page, 20)` hits and fusion keeps a page of them, so the lexical leg of a hybrid
search (`rows_after_fusion` on the legs' query) sends no row read. Its hits are keys
and scores in the leg's order:

- A key whose score no other ranked key has is ordered by the score, and no column of
  it is read. Keys that share a score are ordered by distance: one read at their keys
  selects `cosineDistance(embedding, query)` and no text, for the groups inside the list
  and for a group the cut splits inside the ranked rows (case 2). A group ordered by its
  own statement (case 3) keeps the distances that statement returned.
- A namespace ranked from its postings still asks `chunks` which ranked keys the
  request's scope holds, by a read at the keys that selects no vector and no text.

Fusion scores by rank and orders by `(score DESC, distance, key)`
(`search.fuse_rrf`). A lexical hit that another leg returned takes that leg's row; one
no other leg returned stays without a row. When the page's cut falls inside a group of
equal fused scores, the distances its hits lack are read at their keys, alone. The
[serving check](storage-authority.md#knowledge-search) then judges the page, so a hit
it leaves out is never read. Last, the hit columns of the page's remaining lexical hits
are read at their keys, 64 a statement, under the request's whole scope and filters
(`LegPools.read` in `server/knowledge/app/search_legs.py`): the stored text is read
only for hits of the page, and a vector at most once a hit. The serving check judges
the page again once the rows hold their revisions. A hit whose row that read does not
return, or that the check then leaves out, gives its place to the next fused hit, which
the check judges before its row is read. The read runs three rounds at most, each one
read of rows and one judgement; a hit whose row is still unread after them leaves the
page, which is served short. A search of the lexical leg alone reads its
page's rows as described above. So does the lexical leg of a hybrid search over a
namespace with assigned sources: that search ranks its pools again beside the sources'
copies, by the distance of every pooled hit (`source_ranking.rank`).

**The exact-key leg** takes the same three steps over its own statements
(`lexical_leg.keys_page`). Its score is the number of the query's keys a chunk holds:

- The ranking keeps the chunks under the request's filters whose `keys` hold one of the
  query's (`hasAny`, which the `keys` bloom index prunes by granule) and returns the
  first `2 × top_k` keys by `length(arrayIntersect(keys, query keys))`, then key, one
  row a key. It reads `keys`, the key columns and the columns the request filters on:
  no vector and no text.
- The row read fetches the hit's columns, the exact distance and the keys matched at the
  page's keys, as above.
- The page rule is the one above, with that count in place of the score bits. In
  case 3 one statement keeps the chunks that hold exactly the group's count and orders
  them by the bare distance, with `LIMIT` the places the group fills and 10 spare rows
  for a key whose copy row is stored twice. Its short list is 10 rows for each row of
  the leg's page, whatever part of the page the group fills, at least the codes-first
  read's own floor and the statement's `LIMIT`, and at most 1,000 rows for each place
  the group fills, a cap of Loom's own set at ClickHouse's largest multiplier: on 5,000
  chunks of one key with vectors of 3,072 dimensions around five centres, a multiplier
  of 3 kept 0.84 of the nearest 20, 6 kept 0.95 and 10 kept every one
  (`tests/integration/test_keys_leg_ch.py`).

A search sends one ranking and at most one group statement for the leg, whatever the
number of query keys. Each of its pages adds one to `loom.knowledge.keys_tie_group`
under the same `resolution`, and the answer names `keys` in `tie_shortlisted_legs` when
the leg's group was ordered through the short list. The leg's hits carry their rows in
a hybrid search too: most of its chunks tie on the count, and the distance that orders
them is read with the row.

**Two rankings.** The text ranking is the read of a namespace whose postings are not
complete: one that holds chunks stored before the table until the fill has written
their postings, and one that was reset. It can be removed once no namespace is searched
before it is `complete`.

### Postings

`chunk_terms` holds each chunk's term counts, one row a term, written by the
materialized view `chunk_terms_mv` inside the chunk's insert. The ranked lexical leg
ranks a namespace from it once the namespace's postings are complete
([above](#rank-then-read-rows)).

**The rows.** A chunk with text and a vector, in a namespace that is not an access
list's, writes one _term row_ for each distinct word of 3 to 128 bytes of its context and
text, split and lower-cased as the ranking splits them (`bm25.words_sql(lowerUTF8(…))`,
[the word split](#the-word-split)), and one _chunk row_ whose `term` is `''`. A term row
carries the word's count in the chunk (`term_count`), the chunk's length in words of any
length (`doc_len`), `shared`, 1 when the chunk's `user_id` is `-`, and the chunk's
`hidden` ([hidden text](living-documents.md#exclusion)). The chunk row carries the
chunk's `source_uri`, `doc_version` and `user_id`, which are empty on a term row. It maps
a posting's id back to the chunk's key, lets a user erasure find a user's postings
without `chunks`, and says that the chunk's postings exist. The columns are not named
`tf` and `dl`: the BM25 expression binds those names in its lambdas.

**The key** is `(org, namespace, term, version_id, chunk_idx)`: the rows of one term in
one namespace are one range, in the order of the chunks they belong to. `version_id` is
`sipHash64(namespace, source_uri, doc_version)`, 8 bytes in place of the address, and
`chunk_supersessions` materializes the same expression as `version_id`, so a retired
version is named by the id its postings carry. The expression is one SQL constant
(`server/knowledge/domain/chunk_terms.py`) beside the view's select, and
`tests/unit/test_chunk_terms_view.py` holds the migration to both. Two versions of one
namespace share an id with a probability of about `V² / 2⁶⁵` for `V` versions:
`3 × 10⁻⁸` at one million versions and `3 × 10⁻⁴` at one hundred million. Two versions
that share an id share their rows: for a chunk index both hold, the table keeps one
row a term and one chunk row. The key holds no embedding model: the table is a
`ReplacingMergeTree`, and a chunk written again under another model replaces its rows.
It has no TTL. A posting leaves when its chunk does.

**Partitions and granularity.** The table is partitioned by
`cityHash64(org, namespace) % 16`: sixteen partitions whatever the number of tenants, so
a mutation walks sixteen. A read that names `org` and `namespace IN (…)` is not pruned
by the hash (the partition condition of its plan is `true`); it skips the parts whose
minimum and maximum of `org` and `namespace` exclude it, and the primary key does the
rest. `index_granularity` is 1,024 and cannot be altered after the table is created. It
was chosen on 52.8 million posting rows of 300,000 synthetic chunks in one namespace,
with a BM25 aggregate over the rows of a six-word query's terms, grouped by
`(version_id, chunk_idx)`, for a query at the mean of the matched rows (600,815) and one
at the 95th percentile (1,123,272). CPU is the median of 15 interleaved runs, in
nanoseconds a matched row:

| `index_granularity` | One part, mean query | One part, p95 query | 47 parts, mean query | 47 parts, p95 query | Rows read by 1,000 keys of one term (one part, 47 parts) | Primary key and marks (one part) |
| ------------------- | -------------------- | ------------------- | -------------------- | ------------------- | -------------------------------------------------------- | -------------------------------- |
| 256                 | 608.9                | 352.3               | 910.7                | 584.9               | 176,128 and 187,904                                      | 2.2 MiB and 2.2 MiB              |
| 1,024               | 477.5                | 327.0               | 859.0                | 577.5               | 295,936 and 335,872                                      | 581 KiB and 580 KiB              |
| 8,192               | 429.2                | 315.3               | 858.0                | 537.4               | 303,104 and 770,048                                      | 74 KiB and 114 KiB               |

Averaged over the four cases, 8,192 is the cheapest, 1,024 costs 4.7% more and 256
costs 14.8% more; 1,024 is the smallest within a tenth of the cheapest. On one merged
part alone it costs 11.3% more than 8,192 for the mean query. On 47 unmerged parts,
8,192 reads 3,072,000 rows for the mean query's 600,815 matched rows, where 1,024 reads
883,712.

**The insert.** Both statements that insert into `chunks`, the typed insert and a
move's `INSERT … SELECT`, send `deduplicate_blocks_in_dependent_materialized_views = 1`
with their deduplication token (`mirrored_insert_settings`, `server/core/ch_writes.py`).
A retried block that `chunks` drops as a duplicate still reaches the view, and
`chunk_terms` deduplicates it within its own window: a retry completes a view write
that failed and stores no posting twice. A view write that ClickHouse refuses fails
the insert, after the chunk's part is committed, and the caller sees the error. The
view counts a word by its ordinal at its last occurrence, so every array it builds is
as long as the chunk's words. One insert of 20,000 synthetic chunks of about 175
terms each wrote 3.5 million posting rows; the view peaked at 611 MiB and added 10.5
CPU-seconds to the insert's 9.2. A chunk stored before the table existed has no
postings until the fill writes them. No statement updates the text of a stored chunk, so a posting never
describes a text its chunk no longer holds (`tests/unit/test_chunk_terms_writes.py`).

**Deletes** remove term rows first and chunk rows last, in two statements, and send the
second only once a count finds no term row left by the first, so a chunk row stays for
as long as a term row of its chunk is stored. The second names every row of the same
chunks, so it also removes the term rows of a chunk written after the count
([deletes and mutations](#deletes-and-mutations)).

**The fill.** The view writes the postings of a chunk inserted after it. One worker,
`knowledge_chunk_terms` (`server/knowledge/workers/chunk_terms.py`), writes the others,
says when a namespace's postings are complete, and removes the postings of chunks that
are gone. A pass starts 60 s after the last one ended, 10 s after one that stopped with
postings left to write (`LOOM_KNOWLEDGE_CHUNK_TERMS_BEHIND_INTERVAL_SECONDS`), and
starts no batch after its first 50 s. It keeps its state
in the `terms` row of the namespace ([the state table](#where-there-is-a-vector-index-and-why-not-elsewhere)): a namespace
with no row is not complete. A pass takes every namespace that holds a chunk of the
serving model the view would write, those with no row first, then those still filling,
then the complete ones, the largest first in each. With no such namespace, a pass is
one read. That read counts the chunks of every namespace, so it reads the columns the
view filters on of every chunk row of the deployment, once a pass, under the 120 s limit
of the sweep's reads; the pass deadline is 420 s, which covers that read, the 50 s, and
the count and the fill of the last batch at their limits.

A _sweep_ walks the namespace's chunks along `(source_uri, chunk_idx)`, 20,000 chunk
rows a batch. It counts the chunks of a batch the view would write, retired versions
included, that hold no chunk row. It compares them with the stored chunk rows of the
batch's versions alone, so the set a count builds does not grow with the namespace.
Only a batch that lacks some is filled, by one
`INSERT INTO loom.chunk_terms SELECT` of the view's own select over those chunks, under
`max_execution_time = 120`. No text passes through the process, and the statement sent
again writes nothing. Before each fill statement the worker writes the row with the
cursor and the fill's start, the clock of the replica that runs the insert. A sweep
that filled nothing is a clean check: the row says `complete`, no sooner than 120 s
after the last fill started, read from the row as it is then and not as the pass first
read it. A sweep that filled something leaves `filling`, and the next pass sweeps
again. A namespace written after the view is therefore complete after one sweep that
inserts nothing, and one written before it after two. A complete namespace is swept
again every hour, and at once when a process below the table's migration has sent a
heartbeat since its last check
([rolling upgrades](rolling-upgrades.md#the-rules)); what such a sweep fills
is counted as a hole. Two processes that sweep one namespace at once write the same
rows, which a merge makes one, and a stopped process resumes from the cursor. A pass
reads a namespace again before each `terms` row it writes, and writes none for a
namespace that holds no chunk and no row of either slot: a namespace erasure that ran
since the pass read its namespaces deleted them, and the row would stay after it.

At the end of a sweep the worker reads the version ids of the namespace's chunk rows
whose version holds no chunk the view would write, and keeps up to 500 in the row. It
deletes an id once a second read, at least 120 s later, still finds it: one statement
does not read `chunks` and `chunk_terms` at one instant, so a chunk written during a
read can show its postings and not its chunk. The deletes are those of
`delete_version_ids`, term rows first. A pass sends at most four of them, and none
while a mutation of the table is unfinished. This is how the postings leave of chunks
that a retention dropped or a build that deletes no posting removed.

A `terms_reset` row newer than the one the `terms` row names asks for the namespace's
postings again. `loom lexical-postings-reset --org <org> --namespace <ns>` writes that
row and deletes nothing; it refuses a namespace that holds no chunk and no postings,
whose row would stay after the namespace's erasure. The pass that reads it writes
`filling` and nothing else. A pass at
least 60 s later deletes the namespace's postings as a namespace erasure does and
sweeps from the start. A process stopped between the delete and the sweep finds the
same row and deletes again, and so does the pass after a delete that a chunk written
during it kept from removing every row.

**Reading the state.** One statement (`postings` in
`server/knowledge/store/chunk_terms.py`) answers, for a namespace or for every namespace
of an org, the `terms` row's state (`none` with no row), the time and the two counts of
its last check, the time of a reset the worker has not deleted for yet, and the two
counts a search compares ([which ranking](#rank-then-read-rows)): the namespace's chunk
rows of the versions not retired, and its rankable chunks, the live chunks with text
and a vector under the serving model. Both are built from the fragments the search's
corpus read is built from, so the two statements count alike; this one leaves out an
access list's namespace, which holds no postings and is never complete, and also
answers a namespace that holds no chunk. The check's time is answered only from a row
that holds the check's counts: the row of a sweep under way or of a reset keeps the
time and not the counts, and reads as no check. It reads the key columns of the chunk
rows and the filter columns of `chunks` with the length of each text, and no text.
`knowledge.inspect` returns it as `postings` and reports `lexical_ranks_from_text` for
a namespace of more than 100,000 rankable chunks that a search ranks from text: the
rule is one function (`text_ranking_reason` in
`server/knowledge/domain/chunk_terms.py`) that the search and the report both call, and
the finding says which of its two reasons holds. The report reads the state and the
counts at each call and the search keeps them, the state for 30 s and the counts for
the corpus statistics' time to live, so the search can follow the report by that long.
`loom lexical-postings-status --org <org>` prints a line a namespace, the largest
first, under the 120 s limit of the sweep's reads. The chunk rows are fewer than the
rankable chunks while a fill runs, and more by the postings of chunks search no longer
ranks: those of a chunk that is gone until the fill removes them, those of another
embedding model, those of a superseded version until it is retired, and a row a second
fill wrote until a merge.

A part of `chunks` written before `doc_len` computes the length at each read. When an
active part stores no `doc_len` and the table has no unfinished mutation, a pass sends
`ALTER TABLE loom.chunks MATERIALIZE COLUMN doc_len` once and does not wait for it.

**The fill and an erasure.** A fill statement that read a chunk before `chunks.supersede`
stamped or deleted it could write the chunk's postings after the erasure deleted them. The
`chunk_terms.erase` step therefore reads the newest fill start in the `terms` rows of its
scope, the named namespaces or every namespace of the org for a user, and waits what is left
of 130 s since then before it deletes: the statement's 120 s limit, 5 s between the row's
write and the statement's start, and 5 s for ClickHouse to stop the statement. The statement
holds itself to that start: it carries ClickHouse's clock as the worker read it before it
wrote the row, plus 5 s, and refuses to start later. One that would start later, sent again
after a network error or held behind other statements, writes nothing, and the next pass
fills the batch from the cursor. Under the Postgres authority the row's fill start is
Postgres's clock and the step reads its age by Postgres's clock, so each bound compares
times of one clock, and the row is written after the read that bounds the statement. A fill
statement that starts after `chunks.supersede` ended reads no erased chunk: its select skips
a stamped chunk as the view does. `tests/integration/test_chunk_terms_worker_ch.py` runs an
erasure against a fill whose rows land late.

Filling 300,000 chunks of one namespace, 439 MB of text, took 15 fill statements that
wrote 65.0 million rows in 149 s and 166 CPU-seconds, the longest 11 s, with a peak of
778 MiB. The check that follows, 15 counts over the columns the view filters on and the
namespace's chunk rows, 16 reads of a batch's end and one read of the orphans, took
1.0 s with a peak of 14 MiB. At that size the versions of a batch lie in every granule
of the namespace's chunk rows, so a count reads all of them; it reads fewer once they
fill more granules than a batch has versions. The read of every namespace took 41 ms
on that table: it read 300,000 rows and 5.4 MB, the filter's columns and the size of
each text, not the text.

## Deletes and mutations

Loom deletes memory by writing a tombstone version (`tombstoned_at` set, every other column
carried). It is visible to the next `FINAL` read, keeps prior versions in `memory_versions`.
Only a removal that recorded no permanent refusal has a restore window: an automatic
retirement, or a version withdrawn by `memory.delete_version` with `withdraw_version`.
Physical removal is for erasure, documents removed for privacy and the decisions mined from
them, stale vector caches, runner state, the supersession rows `knowledge.restore` removes,
the retired chunk versions of imported documents, an instance transfer's stored bundle and
older versions, the audit chain's markers of removed receipts once expiry covers their
windows, the lineage links `assert_lineage_links` erases, the entity records a catalogue
retired longer ago than `knowledge_entity_catalog_history_days`, and the triples of one
adapter, with their memory links, that `facts.expire_by_adapter` expires.

- **`knowledge.restore`** runs a lightweight `DELETE FROM loom.chunk_supersessions` for the
  rows one delete wrote: the document's `source_uri`, the ingestions of its revision and
  the `superseded_at` the delete stamped on its row (`server/knowledge/store/restore.py`).
  The chunks then read as live through
  [the live-chunk predicate](#the-live-chunk-predicate), on builds N-1 and N alike. No
  materialized view writes the table, and a row another retirement wrote stays. When it
  takes itself back under an erasure that may cover the document, it also deletes the one
  `loom.documents` row it wrote (by its `version`), so the erasure leaves no copy of the
  content.

- **The retired-version purge** (`knowledge_retired_purge`,
  `server/knowledge/workers/retired_purge.py`) deletes the chunk rows of the replaced
  versions of documents of class `imported`, and the turn maps of the revisions those
  documents no longer serve. Hourly, it walks
  `loom.chunk_supersessions FINAL` by its sort key from the pass cursor, 5,000 rows a
  read, for the versions retired longer ago than
  `knowledge_retired_version_purge_seconds`. For each `(org, namespace)` of a batch it
  reads `loom.documents FINAL` at the batch's addresses and keeps the versions of every
  document that has no row, has a `source_class` other than `imported`, was deleted
  less than 90 days ago (the time `knowledge.restore` reaches plus a day), or was
  written in the ten minutes before the pass began. The last rule covers a
  `knowledge.restore` that lands between the two reads: it stamps the document's row
  with its clock, removes the supersession rows of the delete it undoes and then
  writes the row, so the version the walk read as retired is live under a row stamped
  inside that time. For each of the other documents the same read answers its revision
  and whether its row is a delete. Before any chunk of the namespace's batch, the pass
  reads the revisions `loom.discussion_turns` holds at those addresses
  (`SELECT DISTINCT source_uri, revision`, no `FINAL`) and deletes the maps of every
  revision below the document's, and of the document's own revision when its row is a
  delete past the restore window, waiting for every replica:

  ```sql
  DELETE FROM loom.discussion_turns
  WHERE org = {org:String} AND namespace = {namespace:String}
    AND (source_uri, revision) IN {pairs:Array(Tuple(String, UInt64))}
  ```

  The maps are judged on that one read: a revision above it was written since and
  stays, and a document deleted after it, which `knowledge.restore` can still bring
  back, keeps the map of its last revision. They go before the chunks because the walk
  reads an address again only while retired chunks are left there. For the retired
  versions of those documents it then runs a lightweight delete of their chunks, waiting
  for every replica (`lightweight_deletes_sync = 2`):

  ```sql
  DELETE FROM loom.chunks
  WHERE org = {org:String} AND namespace = {namespace:String}
    AND (embedding_model, source_uri, doc_version) IN {rows:Array(Tuple(String, String, UInt64))}
  ```

  then runs the same delete on `loom.chunk_ivf`, the coded copy of their vectors, then
  deletes the postings of the same versions (Postings, below), then runs the same
  delete on `loom.chunk_supersessions`. Chunks go first: a supersession row removed
  while its chunks or their copies are readable would make them live through
  [the live-chunk predicate](#the-live-chunk-predicate). The supersession rows go last:
  the [postings ranking](#rank-then-read-rows) leaves out the versions the table lists,
  so a version whose postings are stored is not ranked while its row is. A pass that
  stops between two of the statements leaves the supersession rows, and a later pass
  reads them and sends the four deletes again. When term rows of one statement's
  versions are stored after their delete, the supersession rows of those versions stay
  as well and the pass record counts them under `postings_kept`. A namespace that holds
  no posting, which the pass reads once a batch, is sent no delete of postings: each is
  a mutation that visits every part of `chunk_terms`. The predicate names the
  embedding model, so a version stored under another model at the same address stays;
  a posting names no model, so the postings of such a version go with the first
  model's rows, and the [postings fill](#postings) writes those of a chunk the serving
  model still holds again at its next check. A list of addresses or versions is cut to
  64 KiB a statement.

  A pass is bounded three ways. After it reads a batch and before it deletes any of it,
  it reads `system.mutations` and ends while a mutation of `chunks`, `chunk_ivf`,
  `chunk_supersessions` or `discussion_turns` is unfinished, and, until it has sent a
  delete of postings that is not waited for, while one of `chunk_terms` is. After that
  delete the postings are left out of the read: its mutation would end the pass that
  sent it. It sends at most 16 lists across every namespace: each delete of turn maps
  is one, and so is each list of versions, which sends one delete each to `chunks`,
  `chunk_ivf` and `chunk_supersessions`, and up to two to `chunk_terms`. A pass whose lists run out
  among a batch's turn maps keeps its cursor before the batch, and the next pass deletes
  the rest of the maps and then the chunks. It
  starts no batch past 80% of its deadline. The cursor is the last key whose deletes
  were sent, kept on the pass's `worker_status` row, and the start of the table once the
  walk is done. After a pass that stopped at its delete statements or its deadline, the
  next one starts `knowledge_retired_purge_behind_interval_seconds` (300) later instead
  of an hour later; a pass that an unfinished mutation ended waits the hour. With the
  setting at 0 the pass sends no statement. The pass record counts the maps it deleted
  under `turn_maps_purged`.

  The deletes mask rows: every read stops returning them at once, and their bytes leave
  when a merge rewrites the part or when the next compaction pass (`erasure_reclaim`)
  applies the deleted mask of `loom.chunks`, which it does once every
  `LOOM_ERASURE_COMPACTION_INTERVAL_HOURS`. In a namespace whose vector search method is
  `hnsw`, the `chunk_vectors` rows of a purged version stay: the candidate statement no
  longer flags them retired, the keyed read of `chunks` finds no row for them, and each
  costs a spare key or a fallback to the scan until the index's audit, which counts
  them as dead rows, builds the index again
  ([a search through the index](#a-search-through-the-index)).

- **Postings** (`chunk_terms`) are removed by lightweight deletes, term rows before
  chunk rows. A term row carries no writer, so the chunk row is what a user erasure and
  its census find a chunk's words by. Every delete therefore reads its term rows back:
  after the delete of term rows it counts the term rows of the same predicate, and it
  deletes the chunk rows only when the count is zero. The count reads the namespace's
  term ranges once, as the delete does, so it runs under the delete's deadline,
  `LOOM_CH_TIMEOUT_DDL_S`, and under the read deadline when that is 0. The second
  delete names every row of the predicate, not the chunk rows alone. A mutation
  reaches the parts stored when it is
  created, so a chunk written after the first delete has its term rows in a part that
  delete never reaches: written before the count, the count finds them and the chunk
  rows stay; written after it, the second delete removes them with their chunk row;
  written after the second delete, both kinds stay and the census counts the chunk row.
  One case leaves term rows with no chunk row: a second delete removed after it reached
  the part that holds the chunk row of a chunk written after the count, and before a
  part that holds term rows of that chunk. An erasure of their namespace deletes those
  term rows, and an erasure of their writer does not find them.
  The second delete reads the namespace's term ranges as the first does. A delete of
  term rows that did not apply leaves
  the chunk rows in place: the wait on `system.mutations` returns for a mutation that
  was removed before it ran as it does for one that finished, and the count tells the
  two apart. `chunks.delete_versions`, which removes a write's own chunks when an
  erasure removed their document meanwhile, and a move's copy that did not land, deletes
  the versions' postings after their chunks, by `(org, namespace, version_id)`
  (`server/knowledge/store/chunk_terms.py`). It waits for the delete of term rows on
  every replica (`lightweight_deletes_sync = 2`), counts, and sends the second delete
  with `lightweight_deletes_sync = 0`, which no caller reads back. A read that
  names no table computes the versions' ids, and the statements bind them as a literal
  set: the oldest release Loom runs on takes no array computed inside a delete as the
  set of an `IN`. The `chunk_terms.erase` step of an erasure follows `chunks.supersede`
  (`server/erasure/store/steps_memory.py`). For a namespace it deletes by
  `(org, namespace)`. For a user it reads the user's chunk rows, a page of at most
  10,000 at a time, and deletes each namespace's postings by literal sets of
  `(version_id, chunk_idx)`, as many as one bound parameter carries: a mutation on a
  replicated table takes no subquery. It reads no row of `chunks`, whose rows the step
  before has deleted. The residue census counts every row of a namespace, and for a
  user the chunk rows that carry their `user_id`, as term rows carry none. A row the
  step kept, or a run that stopped between the two deletes, fails the saga with the
  table in its residue and runs the step again, and the table is in
  `LIGHTWEIGHT_PURGE_TABLES`, and the compaction pass applies its deleted mask.
  `knowledge.delete` retires a version without removing its chunk rows, and the
  version's postings stay with them. The retired-version purge deletes the postings of
  its versions by the same statements, after their chunks and before their supersession
  rows. A retention that drops chunks deletes no posting: the [postings fill](#postings)
  removes the postings of such a chunk at its next check, once two reads 120 s apart
  find the version without a chunk. The `chunk_terms.erase` step waits out a fill
  statement that started less than 130 s before it.

- **The coded copy** (`chunk_ivf`) loses its rows by lightweight deletes beside the
  chunks they copy, never by a partition drop: a partition holds the rows of other
  namespaces. `chunks.delete_versions` and the two purges delete a version's copy rows
  after its chunk rows; the `chunk_ivf.recentre` step deletes a namespace's rows, or a
  user's by `user_id`, under the legal-hold filter, and the compaction pass applies the
  table's deleted mask ([the coded copy](#the-coded-copy-of-document-vectors)). The
  `ivf` build's rewrite and the assignment of the fresh tier delete the rows they
  inserted again under their cluster, by literal key and former `cid`, the rewrite the
  rows of consecutive batches in one delete up to 512 KiB of keys: each begins no batch
  while 8 of a namespace's deletes are unapplied, and a row whose key a cluster already
  holds is not inserted again; the rewrite checks recall only once all are applied. A
  split deletes the rows it copied from the cluster they left, by literal key, once no
  search routes by the generation before, or deletes its copies when it stopped before
  reads switched to it. Each runs with `lightweight_deletes_sync = 0`, but the
  assignment's last delete of a pass and a split's last moved-row delete, which wait
  until every replica applied them, so every delete before is applied before the next
  pass, and before the split's re-centre and its row is cleared. A copy row these
  inserted again for a row a purge took meanwhile is deleted by key the same way, also
  waiting for every replica, before a mean reads it.

- **The clear pass** (`chunk_vector_clear`, `server/knowledge/workers/chunk_vector_clear.py`)
  empties the `chunks.embedding` of every namespace but an access mirror and a derived
  shadow, whose vectors the coded copy already holds, with
  `ALTER TABLE loom.chunks UPDATE embedding = CAST([] AS Array(BFloat16)) IN PARTITION ID`
  (`server/knowledge/store/chunk_vector_clear.py`). It removes no row and changes no
  other column: `embedding_dim` keeps the vector's width. It sends nothing until every
  live replica of every deployment runs the build that writes no such vector, since an
  older one reads them, nor while the column carries a `Quantized` codec, which refuses
  an empty array. Every 300 s it sends one partition's statement, oldest first, with
  `mutations_sync = 0`, and none while the table has an unfinished mutation, so an
  erasure's delete, which queues, waits behind at most one partition. The document purge
  and the retired-version purge do not queue: a pass of theirs that meets an unfinished
  mutation of the table ends, and the next runs a whole interval later. So the next
  clear waits the longer of those intervals (`chunk_vector_clear.yield_seconds`, an
  hour) from the first pass that finds the last one finished, and a purge whose pass met
  a clear runs its next pass before the next clear. Another writer's mutation in that
  hour does not start the wait again, so a busy purge or erasure does not hold the clear
  back, and a purge whose pass met that mutation may meet the next clear too. A
  statement ClickHouse cannot answer is sent again within half the pass deadline; the
  mutation empties only the vectors left, so a second one changes nothing. The partition
  id, `toYYYYMM(created_at)`, is checked to be six digits before it is written into the
  statement. The mutation rewrites only the `embedding` files of the parts it touches:
  no skip index names the column.

- **Centroids** (`vector_centroids`) leave by lightweight deletes: the `ivf` build
  and a split delete the generations below the one they serve once no search routes by
  them, the `vector_centroids.delete` step deletes every generation of a namespace, and
  the `chunk_ivf.recentre` step every document generation but the serving one of each
  namespace it re-centres that holds another (only the one it replaced, where it erases
  no row), and every one of the namespaces whose
  unserved clusters of an earlier release's copy back-fill it reaches
  ([clusters of the coded copy](#clusters-of-the-coded-copy)).

- **Erasure of `chunk_vectors`** drops partitions and deletes no row one by one. The
  `chunk_vectors.drop` step reads the `_partition_id` of the rows in scope and issues one
  `ALTER TABLE loom.chunk_vectors DROP PARTITION ID` for each
  (`server/erasure/store/steps_index_vectors.py`). A partition holds one
  `(org, namespace, embedding_model)`, so a namespace erasure removes the namespace's rows
  and no other. A user erasure drops the partitions of every namespace that holds a row
  of the user. The other rows of those partitions are copies of `chunks` vectors that the
  erasure leaves in `chunks`, so nothing is lost that was not asked to be erased. The id
  is a hash of the partition's values; the step checks that every id it read is
  hexadecimal before it drops any, and binds each as a parameter. Each statement carries
  `max_partition_size_to_drop = 0`, so a partition above the server's size limit
  (50 GB by default) is dropped all the same. A namespace erasure then removes the
  namespace's rows of `chunk_vector_state` with a lightweight `DELETE FROM` under
  `(org, namespace)`, tagged and waited on as the saga's other deletes are
  (`delete_index_state_by_namespace`), once a count finds any: the rows leave every read
  at once, and a method row written for the namespace afterwards is read
  ([the index row is written first](#the-index-row-is-written-first)). Under the Postgres
  authority the next step, `pg_vector_state.delete`, deletes the namespace's rows of
  Postgres's table in one transaction with the step's mark. Each drop of a namespace's
  index partitions first drops its partitions of `chunk_vectors_staging` the same way:
  a build's copies before it moves them in. The index build drops
  partitions with the same statements, and deletes a `build` row that has no `method` row
  beside it, with a lightweight `DELETE FROM` whose predicate names the slot or, under
  the Postgres authority, a delete of the row (`delete_chunk_vector_build_row`).

- **The upgrade to the Postgres authority** drops the `session_refresh` partition of
  `loom.oauth_state` once, after the boot's one-time step `table_copied:oauth_state` has
  moved the live refresh grants to Postgres and checked that every row landed
  (`server/auth/oauth_store.py`). The table is `PARTITION BY record_type`, so the drop is a
  metadata change that rewrites no part, and it carries `max_partition_size_to_drop = 0`.
  The grants hold sealed upstream refresh tokens; the drop leaves no copy of them in
  ClickHouse, where no build reads them again. The step is recorded passed only after the
  drop, so a boot that stopped between the two runs the drop again, on a partition that is
  already gone.

- **The governance journal drainer** drops a day of `loom.governance_outbox` with
  `ALTER TABLE loom.governance_outbox DROP PARTITION ID` (the id is the day, `YYYYMMDD`)
  once the day ended 8 days ago, lies behind the drain's watermark, and the journal holds
  each of its rows (`server/core/store/governance_outbox.py`,
  [governance journal](governance-journal.md#the-drainer)). The table is
  `PARTITION BY toDate(committed_at)`, so the drop rewrites no part and is done when the
  statement returns; it carries `max_partition_size_to_drop = 0`. No row of the outbox
  leaves any other way.

- **`skill.delete`** removes the text an administrator asked to remove with one
  `ALTER TABLE loom.skills DELETE`, scoped to one org, namespace and name, for the rows
  below the `delete` row it wrote first (`server/identity/store/skills.py`). The statement
  runs with `mutations_sync = 0` and is not waited on: reads stop answering the text at
  the `delete` row, not at the mutation. A repeat of the call issues it again only when
  rows are left and `system.mutations` holds no unfinished mutation of the same command.
  The mutation rewrites each part that holds a removed row, so its cost follows the
  table's size, and the op's rate class bounds how many a namespace queues
  ([what a delete costs](skills.md#a-delete)).

- **A drop of a row's pair links** deletes from `loom.entity_edge_rows` with
  `ALTER TABLE loom.entity_edge_rows DELETE`, by link or by the values of its rows with
  the entities each keeps (`server/memory/store/edge_row_links.py`). It runs after the
  write's response, in `loom sensitivity-sweep` and in the replay of an owed drop (the
  `projection_repair` worker and `ops.projection_failures.retry`, whose request waits
  for it), and it waits for every replica (`mutations_sync = 2`): the drop reads and
  writes links next. The table carries the `by_fact` projection, so the delete is a
  mutation and not a lightweight `DELETE FROM`: it writes each part that holds a
  matching link again, with its projection, without the link
  ([rows that hold facts](memory-architecture.md#rows-that-hold-facts)). No statement
  sends a lightweight delete to a table that carries a projection, and
  `LIGHTWEIGHT_PURGE_TABLES` names none: a lightweight delete only masks rows, and a part
  masked before an upgrade can keep them in its projection.
  `tests/unit/test_clickhouse_mutation_inventory.py` fails on a
  `DELETE FROM` that names such a table, in the statement, through a constant its module
  assigns or imports, or by a loop over such constants, and on one whose table it cannot
  name (a caller passes it in, a loop picks it from a list the test does not follow)
  unless the test lists that statement with its reason. It does not check a listed
  statement's tables, so a table given a projection fails it too until the test's
  `_PROJECTED` names the table. A module-level function whose statement deletes from the
  table its caller passes is a helper (`run_lightweight_delete`), and so is one that
  passes its own table on to a helper, as it took it or as `f"loom.{table}"`
  (`delete_counted`), unless it does so only under
  `if table in LIGHTWEIGHT_PURGE_TABLES` (`count_then_mutate`, which sends any other
  table a mutation; the test reads only the guard). The test fails on a call that
  passes a helper a table that carries a projection when it can read the table: a
  constant, a loop over constants, the helper's default. It fails on a call whose table
  it cannot read (a parameter of a method or a nested function, a loop over a list it
  does not follow) unless the test's `_UNREAD_HELPER_CALLS` lists the call with its
  reason, and on a listed call it now reads or that is gone. It does not check a listed
  call's tables, nor a table added to a list a listed loop walks
  (`decision_purge._DERIVED_DELETES`), so none of those may be a table of `_PROJECTED`.

- **The one-time identity pass** (`entity_redecide`) deletes the link rows of
  `loom.entity_edge_rows` and `loom.entity_triple_rows` that hold an endpoint it
  re-derived under another name, after it inserted the re-derived links of that value
  (`server/memory/store/entity_repair.py`). The same full mutation as a pair-link drop,
  for the same projection, waited for on every replica: the pass saves its cursor only
  once every statement returns. Each names its rows by `cityHash64` of (org, namespace,
  memory id, content hash, endpoint), batched across namespaces up to one bound
  parameter, at most one batch per table per pass, each statement bounded by the
  smaller of `LOOM_CH_TIMEOUT_DDL_S` and half the pass. A pass that finds an unfinished
  mutation on either table waits and names a failing one's reason in its outcome; it
  never kills one.

- **An adapter's expired triples** (`facts.expire_by_adapter`,
  `server/memory/app/facts.py`) leave by one `ALTER TABLE loom.entity_triples DELETE` and
  one `ALTER TABLE loom.entity_triple_memories DELETE`, each scoped to the org, the
  namespace and the adapter the caller names, and to the rows at or below the
  `max_confidence` it names. A count reads both tables first, and each delete is sent only when its table
  holds such a row, inside the removal's governance journal entry, and is not waited for.
  A mutation is no insert, so the op then raises the namespace's graph-write mark itself:
  without it, a walk remembered before the delete would serve the expired triples.

- **The `entity_communities` pass** removes a namespace's rows of
  `loom.entity_communities` with a lightweight `DELETE FROM` when its tested read finds
  no pair a live row names (`server/memory/app/entity_communities.py`): a pass with no
  row cannot replace the one before it. It reads first whether the namespace holds a
  row, so a namespace with none sends no delete, and it waits for the delete inside the
  worker's pass, where no request waits.

- **Instance transfers** remove a transfer's stored bundle with a lightweight
  `DELETE FROM loom.instance_transfer_parts` by transfer id, and under ClickHouse-only its
  row's older versions with one on `loom.instance_transfers` below a version
  (`server/identity/store/instance_transfers.py`). `instance.transfer.delete` issues both,
  and so does the erasure step `instance_transfers.drop` for every transfer that names
  the org, at any scope; under the Postgres authority, where a transfer is a job, they
  issue the parts' delete alone. A boot under the Postgres authority removes every version
  of each transfer it carried into a job with one lightweight
  `DELETE FROM loom.instance_transfers` by transfer id
  (`server/identity/app/transfers_boot.py`). Otherwise whatever ends a transfer, or finds
  it ended, drops what the transfer no longer keeps: a run, a part request, a read of a
  stored bundle an erasure reached, and the worker's pass over what a run cut off left. A
  part is up to 4 MiB, so the bundle is never rewritten in place.

- **The audit verifier** deletes the `erased` and `revoked` markers of
  `loom.audit_removal_markers` in the windows the receipt stream's expiry coverage has
  reached, as it advances that coverage (`drop_covered_removed` in
  `server/insights/store/audit_markers.py`): a recount
  there reads fewer receipts as lawful without them. It counts them first by the table's
  key and sends a lightweight `DELETE FROM` only when there is one, not waited for
  (`lightweight_deletes_sync = 0`). The markers' TTL, two days past the longest receipt
  retention the setting accepts, removes them when the verifier does not
  ([the receipt stream](../features/observability/audit.md#the-receipt-stream)).

- **A decision's lineage erase** (`item_links.delete_owned_keys`) deletes every version of
  each lineage key the decision holds, live or tombstoned, that its write does not keep: a
  key outside the new set, or one in it dropped by the link writer's checks or the
  per-item cap (`knowledge_links_per_item_max`). It deletes the end rows of
  `loom.item_link_ends` in both orientations, then the rows of `loom.item_links`, so a run
  stopped between the two finds the keys again. Each is a lightweight `DELETE FROM`, a
  form field's worth of keys at a time, waited for on every replica
  (`lightweight_deletes_sync = 2`); neither table carries a projection. Only
  `assert_lineage_links` with `erase` runs it
  ([links](links.md#decision-addresses-and-lineage-links)).

- **The catalogue history expiry** (`entity_records.remove_expired`,
  `server/memory/app/entity_records.py`) removes the entity records a catalogue retired
  longer ago than `knowledge_entity_catalog_history_days`, 2,000 keys at a time under the
  kind's lease, after a run that applied and on the worker's pass for a removed catalogue.
  The link writer tombstones the alias rows each record owns up to its retired version
  first, so no alias outlives its record. A lightweight `DELETE FROM` then takes every
  version of each key up to its own retired version, waited for on every replica
  (`lightweight_deletes_sync = 2`):

  ```sql
  DELETE FROM loom.entity_records
  WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
    AND key IN {keys:Array(String)}
    AND version <= transform(key, {keys:Array(String)}, {cuts:Array(UInt64)}, toUInt64(0))
  ```

  The delete names no state: an older live version a merge has not yet replaced would
  come back under `FINAL`. The cut is per key, so a version written after the read stays.
  `entity_records` carries no projection
  ([retired records](entity-identity.md#retired-records)).

- **The privacy purges** delete every version and copy of a document removed for privacy
  (`knowledge_document_purge`, `server/knowledge/store/document_purge.py`) and of the
  decisions mined from it (`server/memory/store/decision_purge.py`)
  ([decision lineage](decision-lineage.md#purge)). Every delete is a lightweight
  `DELETE FROM` waited for on every replica (`lightweight_deletes_sync = 2`), except three
  mutations: `memory_versions`, `entity_edge_rows` and `entity_triple_rows` carry
  projections, so the decision purge removes their rows with `ALTER TABLE ... DELETE`,
  listed in `tests/unit/test_clickhouse_mutation_inventory.py`, and never waits for them.
  It sends a table's mutation only while none of that table runs, one statement for a
  group's rows or for those of every writer of a derived purge call (the history's bound
  by identity and key), binding what one form field holds and leaving the rest to a later
  call, and `decision_purge.mutations_behind` tells its caller to defer
  while a table holds `MUTATIONS_AHEAD_PER_TABLE` (2) unfinished mutations, any writer's.
  A row's history mutation is sent only once no entity table holds a row of its ids:
  until it finishes, the history is what names every id the key held. The decision purge runs its
  deletes inside the rule-256 fence a forget takes (the namespace's gate and every
  stripe). Under the ClickHouse authority no write of the extractor's namespace lands
  between them. Under Postgres a delivery's send holds no stripe: the purge waits out the
  leases of the deliveries it removes, but one it did not remove, of a key committed again
  or an id its first read missed, can land between the deletes, so the purge's residue check
  also counts the keys' Postgres heads. The document purge stops each pass while a table it
  purges has an unfinished mutation. Both read the residue after their deletes, and only a
  clean residue marks a record `purged` or an edge `deleted`. `loom.document_removals` has
  no TTL: its finished records are deleted by key, every version changed before the
  selection's cut, so a TTL merge never leaves an older version of a key the `FINAL` winner.

- **Usage counters** never mutate `loom.memory`. A reader takes the greater of the row's
  counters and its `memory_usage_totals` sums (`server/core/usage_counters.py`), and the
  usage fold only inserts `memory_reinforcement` rows
  (`server/memory/workers/usage_fold.py`). The totals' `bumped_at` is the time an event
  reached ClickHouse, so an event that lands late is still folded on the next pass.

  A batch reads about its own memories, not the table. Its cut statement finds the
  `bumped_at` of the `memory_usage_fold_max_memories_per_pass`-th totals row past the
  watermark in the `by_bumped` projection (migration 184), which holds each part's identity
  and stamp sorted by the stamp. The batch picks the memories with a row stamped before the
  second after that row's from the projection, and sums all of their part rows through the
  table's key, so the totals stay absolute: a filter on the rows themselves would drop a
  memory's older unmerged part rows. A memory bumped again past the cut waits for the batch
  its newest row picks it in. A memory a retraction nets to zero keeps its merged row, since
  `bumped_at` and `last_recalled_at` are `SimpleAggregateFunction(max)` columns, so the fold
  still finds it. A batch reads about a granule per part per memory it picks, and the
  projection costs a second copy of four of the table's nine columns, rebuilt by every merge
  (`deduplicate_merge_projection_mode = 'rebuild'`). The remaining factor is the table's
  8,192-row granule, which only a rebuild of the table changes.

  A totals row reaches the fold's read some time after its `bumped_at` was stamped:
  another replica learns of a part only after its commit, a long insert stamps before it
  commits, and replica clocks differ. The watermark trails the earliest read of the pass
  (`now()` in each batch's cut statement, an empty batch's too) by
  `usage_fold_visibility_lag_seconds`, 120 by default. A row a batch did not see was not
  visible when it read, so with visibility inside the lag it was stamped after that
  bound, and the next pass reads it. A lag of 1 keeps only the boundary second
  (`bumped_at` has second resolution). The window costs a re-read only while the fold is
  less than the lag behind its reads: a fold further behind keeps its cursor's second.

  A cursor ordered by `bumped_at`, SHA-256 digests of `org` and `namespace`, and
  `memory_id` pages through ties. Fixed-width digests fit supported identity sizes within
  the cursor limit. Every cursor a pass saves keeps the window: the cursor itself while
  the watermark is its boundary second, `(watermark + 1 s, "", "", "")` otherwise, which a
  complete pass always saves. The supervisor writes it to `worker_status` whether the pass
  ends, raises, is stopped or is cut at its deadline, and a cold start resumes from it. A
  pass that stops at its time budget with rows left runs again after
  `usage_fold_behind_interval_seconds` (10), not the full interval.

  The totals are keyed by `memory_id`, so one writer's memories spread over every granule of
  the namespace's totals. A statement that orders one writer's rows by how much they helped
  (`memory.list` by score, the stack's recent section) joins the count the fold last wrote
  into the writer's `memory_reinforcement` rows instead, a read of that writer's prefix of
  the table's key. Its order follows the fold, and it raises only the rows it serves to the
  totals by id. That table holds one row per `(agent, user_id, memory_key)`: of a key one
  writer holds in two sessions, only the memory the fold wrote last takes the folded count.
  The other is ordered by its own row's, its write's value. Under the Postgres authority the
  score list serves its heads' counter rows, which the same fold writes by memory, in the
  same order.

  A build that counts differently from the one that wrote the rows folds every total once
  more. The first pass that finds every replica on migration `366_usage_formula_gate.sql`
  starts from the first total, and the cursors it saves from then on end with the count's
  name, so no later leader starts over
  ([rolling upgrades](rolling-upgrades.md#the-rules)).

  A row's counters are those of its last write, so a full-version insert cannot undo a
  fold, and there is nothing to repair. The usage events remain authoritative; the
  totals are their sum.

- **Erasure deletes** remove rows. On `erasure/store/mutations.py::LIGHTWEIGHT_PURGE_TABLES`
  an erasure uses lightweight `DELETE FROM`, which writes only the row mask: rows vanish
  from every read at once, and their bytes stay in the part until a merge rewrites it or the
  compaction pass (`erasure_reclaim`) applies the mask, which it does on every table with
  masked parts once every `LOOM_ERASURE_COMPACTION_INTERVAL_HOURS` ([the compaction
  pass](../features/memory/retention-and-erasure.md#the-compaction-pass)). Those tables are
  wide, hold large rows (a vector, a document, a message, an offloaded blob), are narrow but
  large (`loom.read_receipts`), or hold one user's rows in every monthly part
  (`loom.code_hook_events`, `loom.memory_exposures`), so an `ALTER TABLE … DELETE`, which
  rewrites every column of each part it touches, would rewrite much of the table for one
  erasure. The other tables are narrow and keep `ALTER TABLE … DELETE`: its rewrite is
  cheap, and the bytes leave when it finishes. The saga polls each mutation by an embedded
  tag, and a residue census checks the result.
- **A user erasure's principal rewrite** (`memory_principals.scrub`) is a set of
  `ALTER TABLE … UPDATE`s on `loom.memory` and `loom.memory_versions`. One sets
  `verified_by` and `locked_by` over the rows of any writer in the org that name the user
  as their verifier or lock holder, each column rewritten only where it names them. The
  others set `actor` on the versions the user wrote of the memories not their own, and
  `source_trace` (`replaceRegexpAll`, the rest of the trace kept) on the versions whose
  `resolve:` marker names them: a mutation takes no subquery, so the step reads those
  memories from `loom.memory_versions` first (`memory_names`, with the heads and the
  journal under the Postgres authority) and binds them as `(namespace, memory_id)` pairs,
  as many to a statement as its URL carries (`ch_params.URL_PARAM_BYTES`: a mutation's
  parameters ride its URL). Each keeps each row's version, so a `FINAL` read serves the
  same row with `<erased>` in place of the user, and the census counts the rows that
  still name the user.
- **A refused knowledge write's own chunks**: under the Postgres authority, a write
  refused because an erasure removed the document it was built from deletes the chunk
  rows it inserted (lightweight `DELETE FROM loom.chunks` by source and version,
  `chunks.delete_versions`), so its text and author do not outlive the erasure.
- **Code links of a deleted memory or a raw tool observation** are tombstoned by the link
  worker, in the insert that carries the pass's other links, so the pass issues no `DELETE`
  of its own. The code-links sweep deletes them a page of the table at a time: the links of
  a memory that is unlinkable (gone, deleted or an observation), and each tombstone older
  than seven days with the versions under it (`server/memory/store/code_links.py`). Only in
  an org with a recent erasure does a link insert delete at once the links it wrote for
  unlinkable memories.
- **Crawl approval resealing** conditionally updates only the matching old
  `approval_enc` for an exact org, namespace and source id, under the source lease. It
  rewrites raw versions and checks for old-ciphertext residue before the previous root
  is retired.
- **Crawl restore invalidation** clears `active`, `approval_enc` and `crawl_generation`
  on every raw crawl version of an org after an offline restore, then checks for
  residue, so no restored version reactivates delegated source authority.
- **Source registry publishers** bound every INSERT under the source lease by its
  claim's receiver deadline. An unanswered send retains its Keeper key until expiry; the
  receiver's latest possible completion precedes that expiry. Nested claims retain the
  earliest deadline and every unanswered send, so a later holder cannot rewrite raw
  history while an older send may still append to it. An insufficient claim window
  refuses before publishing.
- **An import's undo** (`conversation.undo_import`,
  `server/knowledge/store/conversation_batches.py`) tombstones one page of an import
  batch per call with one `ALTER TABLE loom.conversations UPDATE tombstoned_at` and waits
  for it on every replica (`mutations_sync = 2`). A page is at most 10 threads and the turn
  keys one 64 KiB bound parameter carries (about 700), sent as one
  `Array(Tuple(String, String, String))` parameter. `thread_id IN` the page's threads lets
  the primary key `(org, namespace, thread_id)` make each part's check cheap, and a part
  with no matching row is not rewritten. The predicate repeats the read's writer, batch,
  live and unsaved conditions, so a turn saved or tombstoned since the read stays as it
  is. The call waits because the next call reads the next page: an unwaited mutation
  would hand the same page back and its turns would be counted twice. A batch takes
  max(⌈turns/700⌉, ⌈threads/10⌉) calls, one mutation each, sent one after another by
  `loom ingest-transcript --undo`, so at most one of a batch's mutations is unfinished at
  a time.
- **Remaining `ALTER … UPDATE/DELETE` call sites** are listed in
  `tests/unit/test_clickhouse_mutation_inventory.py`, which fails on a new one until it is
  classified there: by its table, or, when the test cannot read the table (a caller
  passes it in), by its function with the tables it reaches (`_UNREAD_MUTATIONS`).
- **Lightweight `UPDATE`s** are listed in the same test, which tells a ClickHouse
  `UPDATE … SET` from a Postgres one by its placeholders and its module. The one there is
  the retention restamp's (`server/erasure/store/retention_restamp.py`), which rewrites
  the retention stamp columns of rows already stored, partition by partition, and touches
  no content or vector; only its worker calls it. A governance or sync path writes a new
  version row or a tombstone instead.
- **The patch fold** (`ALTER TABLE … APPLY PATCHES IN PARTITION ID`,
  `server/core/patch_parts.py`) writes a partition's patch parts into its parts, changing
  no value a read returns. The `patch_fold` worker submits it without waiting and checks
  it at its next pass; `loom backup run` and `loom backup prepare` submit it the same way
  and wait for it up to 10 minutes, failing at once when it would wait behind another
  mutation of its partition. The same test holds it to that one module.
- **Private definition redaction** scrubs all versions of a matching learnings candidate
  in place, including status copies. A replacement version would leave the redacted text
  stored in older versions. This runs with the source's historical redaction, under the
  candidate review lease. An invalidated model attempt instead removes only its own
  candidate versions through a lightweight `DELETE FROM`, bounded by the claim version,
  so it cannot remove a later review decision.
- **The suggestion scrub of a redaction** (`memory.redact`) deletes every version of a
  link or kind suggestion bound to the redacted revision at either end that still holds
  a reason or a quote (`link_suggestions.purge_redacted_text`), with an
  `ALTER TABLE loom.memory_suggestions DELETE` waited for on every replica
  (`mutations_sync = 2`). A refreshed suggestion's earlier pending versions and a decided
  one's keep the text until a merge or their TTL, and a blank newest version written
  over them hides them from `FINAL` reads without removing them. The count before it
  reads without `FINAL`, so it sees those versions, and a second run, a retried
  redaction's, counts none and sends nothing. The redaction raises when it fails.
- **A copied removal request's note**: under the Postgres authority a knowledge report is a
  Postgres head, and the ClickHouse versions the first boot copied stay, frozen. When a
  speaker erasure's finish replaces the note of such a request (`copied_at` set), one
  `ALTER TABLE loom.knowledge_reports UPDATE problem = …` with `mutations_sync = 2`
  rewrites the note in every frozen version of that report before the head changes, so a
  failed rewrite leaves the head to retry from. No build writes a later ClickHouse version
  that a merge would keep in their place ([knowledge
  reports](knowledge-reports.md#storage)).
- **A copied correction's redaction**: under the Postgres authority a correction is a
  Postgres head, and the ClickHouse versions the first boot copied stay, frozen. When a
  redaction removes a plan item's value from such a correction (`copied_at` set), one
  `ALTER TABLE loom.corrections UPDATE plan = multiIf(…), stages = multiIf(…), …` with
  `mutations_sync = 2` writes each frozen version's plan without the value, its stages
  without their reasons and empty closing and decision reasons, before the head changes, so
  a failed rewrite leaves the head to retry from ([corrections](corrections.md#storage)).
  It is sent before the correction's claim, under the DDL deadline (`ch_timeout_ddl_s`):
  the claim orders the head's writers, and its statement bound is too short for a mutation
  that rewrites a large part. Each `multiIf` case finds the text it replaces by its SHA-256,
  so a text another redaction replaced since the read is left as that one wrote it, and the
  redaction reads the versions again and rewrites what is left, up to three times, then
  reads them once more to tell whether the last rewrite landed. No mutation is sent once no
  frozen version holds anything to remove: a retry after a rewrite that landed, or after an
  erasure deleted every frozen version, goes on to the head.
  The parameters travel as form fields in the request's body (`execute(form_params=True)`),
  since the URL holds 1 MiB at most (`http_max_uri_size`), percent-encoded. A text longer
  than one form field (`http_max_field_value_size`, 128 KiB by default) is bound in parts
  joined with `concat` (`server/core/ch_params.py`), and each distinct text read is one
  case (the versions of a closed plan share one), so the statement grows with the distinct
  texts alone.
- **Orphaned vector retirement** deletes cache versions below the caller's cutoff by
  the complete vector sort key, across all creation partitions. A missing authoritative
  source or matching erasure policy cannot be represented by a newly inserted marker:
  even an empty marker would recreate residue after an erasure. Admission fences stay
  held until the synchronous lightweight delete is acknowledged; equal and newer
  versions stay.
- **Shared canonical retirement** uses the same bounded lightweight deletion when its
  shared head is absent, source identities are unproven or erasure policy matches. The
  cutoff preserves a later promotion and avoids writing a tombstone after an erasure.
- **Refused extraction jobs** end through a control-only `ALTER TABLE … UPDATE` on the
  exact identity, queue id, source version and payload hash. It writes a fixed reason and
  terminal status without copying transcript bytes or creating a row. Unrelated jobs in
  the same claim batch can still run.
- **Extraction retries** (`memory.extraction_retry_mine`) update failed queue rows in
  place, asynchronously. The update targets the exact identity and version observed, with
  the caller's namespace, principal and read scope. Copying the transcript into a new
  version could restore it after a concurrent erasure; this mutation changes no payload or
  version and cannot create a row. The request returns when the mutation is accepted, and
  a retry asked again while its mutation is unfinished in `system.mutations` submits none.
- **A pattern's hit count** (`blacklist_guard.note_hit`) is an
  `ALTER TABLE loom.blacklist UPDATE hit_count = hit_count + …, last_hit_at = …` of the
  pattern that refused a write, by its `pattern_id`, journaled (`governed_write`) and not
  waited for (`mutations_sync = 0`). Each process writes a pattern's count at most once
  every 30 seconds, adds the refusals in between to the next write, and writes what is
  left at shutdown (`flush_hits`), so a client retrying a refused write does not queue a
  mutation per refusal. A write that fails is dropped: counting never fails the refusal.
- **A table moved to Postgres** is emptied once, by the first boot under the Postgres
  authority (`server/core/mode_steps.py`): once the step's copy of the rows still owed
  has committed, its clear submits `ALTER TABLE … DELETE WHERE 1` with
  `mutations_sync = 0` and does not wait for it, since no path of that authority reads
  the table again (`loom.knowledge_uploads`, step `queue_carried:knowledge_uploads`;
  `loom.memory_extraction_queue`, step `queue_carried:memory_extraction_queue`;
  `loom.memory_webhook_outbox` and `loom.memory_webhook_attempts`, step
  `queue_carried:memory_webhook_outbox`; `loom.code_coverage_watches`, step
  `queue_carried:code_coverage_watches`). The step
  `queue_carried:memory_projection_failures` submits its delete of
  `loom.memory_projection_failures` the same way, sparing the namespaces and users of an
  unfinished erasure, whose own step deletes their rows.
- **Provider lock recovery** takes over one `loom._migration_lock` Keeper key with a
  conditional `UPDATE` under strict mode, once the key expired and the previous
  owner's participant counts as stopped (retired, or no heartbeat for its
  `stale_after_s` and no query tagged with its id in `system.processes`).
  `loom provider-lock clear` deletes the key the same way. Both are Keeper
  operations, not MergeTree content mutations; an elapsed TTL alone never permits
  provider-lock takeover. Under the Postgres authority the lock is a `loom.leases` row,
  taken over and deleted under the same conditions.
- **Run id claims** (`loom.agent_run_claims`, KeeperMap) live only inside one `run.begin`:
  claim, read the run row, write it, drop the claim. A later begin that takes the free claim
  reads the row and goes to a fresh id. `run.complete` and the erasure saga's
  `agent_runs.delete` step also drop claims, for a key a process that died mid-begin left
  behind. All are Keeper key drops, not MergeTree mutations. Under the Postgres authority a
  claim is a `loom.run_claims` row, taken by one `INSERT … ON CONFLICT` that returns the
  holder, and the erasure step `pg_run_claims.delete`, right after `agent_runs.delete`,
  deletes the ones left behind. No begin sends a KeeperMap statement: the first boot copies
  the claims the KeeperMap holds and then empties it with
  `TRUNCATE TABLE IF EXISTS loom.agent_run_claims`, also a Keeper key drop.
- **Task leases** (`loom.task_leases`, KeeperMap) are compare-and-set updates of one task's
  key, Keeper operations, not MergeTree mutations. Under the Postgres authority a lease is
  the task row's own columns: the first boot copies the tasks and then empties the KeeperMap
  with `TRUNCATE TABLE IF EXISTS loom.task_leases`, also a Keeper key drop.
- **Sign-in state** (`loom.oauth_signin_state`, KeeperMap) holds each code, device
  grant, finished IdP round trip and session's current refresh token. A value changes
  only by a strict-mode compare-and-set: an `INSERT` for a new key, otherwise an
  `ALTER … UPDATE` conditioned on the value the writer read. Keys carry their
  credential's expiry, and a sweep every five minutes deletes the expired ones 500 keys
  to a strict `ALTER … DELETE`, so a key changed meanwhile delays only its own batch; all
  are Keeper key operations, not MergeTree mutations. Under the Postgres authority the keys
  are Postgres rows: the upgrade's boot copies them and drops each copied page's keys from
  Keeper, 500 to an `ALTER … DELETE`, and no sweep runs on the KeeperMap.
- **Control state** (`loom.control_state`, KeeperMap) holds one versioned JSON document
  per key: names and ids of what the feature controls, no memory or source content. A
  write is a strict-mode compare-and-set keyed on the `rev` and `gen` read: an `INSERT`
  for a new key, otherwise an `ALTER … UPDATE` or `ALTER … DELETE`. All are Keeper key
  operations, not MergeTree mutations.
- **Upstream budgets** (`loom.upstream_budgets_km`, KeeperMap) hold one key per budget
  under the ClickHouse authority. A write is an `ALTER … UPDATE` of the key under strict
  mode whose `throwIf` raises unless the key still holds the fencing token the writer
  read, so the statement answers whether it landed: a Keeper operation, not a MergeTree
  mutation. Under the Postgres authority the budgets are `loom.upstream_budgets` rows
  and no request reaches the KeeperMap; under either authority an org's deletion drops
  the org's keys ([upstream budgets](upstream-budgets.md)).
- **Leases** (`server.core.leases`) held as keys of the KeeperMap table
  `loom._migration_lock`, as every lease is under the ClickHouse authority, are taken by
  a strict-mode `INSERT`. The takeover of an expired key and a renewal are strict-mode
  `ALTER … UPDATE`s conditioned on the holder, and the release of one key or of a wave
  is a strict-mode `ALTER … DELETE` of the caller's own keys. All are Keeper key
  operations, not MergeTree mutations ([leases](storage-layout.md#leases)).
- **Grant change and account claims** are leases (`server.core.leases`): keys of
  `loom._migration_lock`, or `loom.leases` rows under the Postgres authority. A grant
  change holds the grant's claim from its read to its write, so a concurrent change of
  the same grant waits for it. Its reads are sequentially consistent, and it is cut off
  after 20 s (each statement after 10 s), well before its 60 s claim may be taken over.
  A repository maintainer's change across branches (a revoke's fan-out, a sync's
  mirrors) first holds one claim per (repository, subject), `repo:<owner/name>`, then
  its branches' claims in namespace order, and writes the branches in one insert inside
  that bound. A change that may remove an admin first holds the namespace's admins claim
  (the key with no subject) and counts the admins under it. A change that rewrites an
  account's directory row (`loom.namespaces`), from any plane, holds that account's
  claim the same way, before any admins claim.
- **Graph projections and graph writes** (`loom.graph_projections`, KeeperMap where the
  server has a Keeper): a projection holds one of 32 slot keys of its namespace and its
  end drops it (a begin whose insert failed uncertainly leaves its slot to go stale); a
  begin that finds a slot older than 15 s (its process died) drops that one first; a
  graph write raises the namespace's write key with a version-checked UPDATE, one in
  flight per namespace per process. All are Keeper key operations. On a server without a
  Keeper the table is a MergeTree and every begin, end and write is a row under a 1-day
  TTL. Under the Postgres authority each begin, end and write goes to Postgres
  (`loom.graph_inflight`, `loom.graph_writes`) instead, and a walk reads Postgres alone
  ([rolling upgrades](rolling-upgrades.md), rule 246).
- **Dead lease and slot keys.** The leader's hourly `keeper_sweep` worker deletes the
  `loom._migration_lock` keys (leases and claims) an hour past their expiry and the
  `loom.graph_projections` slot keys a day old: keys whose holder died before its own
  delete. One strict-mode Keeper delete per table; a key written meanwhile fails it and the
  next sweep retries. In Postgres mode the same pass deletes the `loom.leases` rows an hour
  past their expiry ([leases](storage-layout.md#leases)).
- **Retired process registrations.** At most once an hour in the leading process, the
  workers leader's sweep of stopped processes deletes the participants of
  `loom._provider_participants` retired more than a day ago
  (`provider_participants.prune_retired`). It reads up to 1,000
  whose newest row is a certified retirement that old, reads their newest rows again,
  and sends one `ALTER TABLE … DELETE` by participant id, not waited for, of every
  version of each still at that retirement. A retired id never registers again, so no
  later row of it is lost, and the table holds no content.
- **Cell probe nonce.** `loom cell prepare` writes a nonce under the `cell-probe` key
  of `loom._migration_lock` for the router to read back through the cell's probe
  listener, then drops that key while it still holds that nonce, as a lease is released:
  one strict-mode Keeper delete.
- **Namespace write keys** (`loom.namespace_write_keys`, KeeperMap, only where the server
  has a Keeper): on ClickHouse alone a write to a memory plane overwrites its namespace's
  key in the request tail. One Keeper write, no part, no mutation. Under the Postgres
  authority no write sets one.
- **An absorb's deletes of its own copy** (`loom instance absorb`,
  `server/cli/consolidate_ch.py`): a unit of a table (a partition, or the whole table)
  whose source rows of the absorbed orgs changed since an earlier pass copied it is copied
  again, and the orgs' rows that pass attached to it here go first, with
  `ALTER TABLE … DELETE IN PARTITION ID … WHERE org IN …` and `mutations_sync = 2`; an org
  the source no longer holds at a later pass loses every row earlier passes copied of it,
  table by table, with `ALTER TABLE … DELETE WHERE org IN …`, and so does every org the
  absorb's record names when `--abandon` ends it. Those rows are the absorb's
  own copy: its first pass refuses orgs with any row here in a table it copies, the SLI
  roll-up's included (`held_rows`), and their accounts, grants and sign-in links land
  last, in the last pass with the source stopped. Once the Postgres copy committed,
  nothing of the orgs is deleted. Between passes no account of the orgs signs in here,
  but a token minted here for one of them would serve, as an org with no directory row
  serves as its tokens claim, and the rows it wrote in a unit copied again would go: the
  plan of a pass while the source serves says to use none until the last run lands. In
  the last pass the source no longer changes, so a unit is copied again there only when a
  run ended inside it. The database and table are the unit's, so the inventory test
  (`tests/unit/test_clickhouse_mutation_inventory.py`) lists the statement under the
  replacement field that names the table
  ([deployment moves](deployment-moves.md#absorbing-an-installation)).
- **A deployment move's partition drops** (`loom deployment move`,
  `server/cli/move_ch.py`): on the target, of a table it copies, the move drops each
  partition the source no longer holds, one whose every source row a lightweight delete
  masked, and, for a table copied whole under another partition layout, each partition
  the staging copy lacks. `DROP PARTITION ID` is metadata only, and each partition is the
  move's own copy: a move refuses a target that holds another deployment, and a resume
  copies only while no process beats on the target
  ([the ClickHouse copy](deployment-moves.md#the-clickhouse-copy)). The inventory test
  lists them under the replacement field that names the table, as for the absorb's.

**Classification for erasure.** `server/erasure/store/census.py` puts every table in
`schemas/schema.sql` in the lists below, and `tests/unit/test_every_table_is_classified.py`
fails on a table in none:

| List                     | Holds                                                                                                |
| ------------------------ | ---------------------------------------------------------------------------------------------------- |
| `_CENSUS`                | One `Substrate(...)` per table that can hold content in scope: user predicate, owner step per scope. |
| `STEP_ONLY_TABLES`       | Tables a saga step clears but the census does not count, with the reason.                            |
| `CANONICAL_OWNER_TABLES` | Authentication registries with an explicit canonical sign-in owner erasure lifecycle.                |
| `NO_MEMORY_CONTENT`      | Tables with no memory content, each with its documented reason.                                      |

The owner lifecycle for `loom.connected_accounts` physically erases provider identity
and credential history, including sealed personal data. Its canonical sign-in subject
is independent of namespace and memory `user_id` erasure scopes.

The saga is described in [memory architecture](memory-architecture.md#erasure-saga).

## Query attribution

Every statement carries a `log_comment` setting naming its origin, so `system.query_log`
groups by operation and joins Loom's ledger. It is a setting, not query text, so plans and
query hashes are unaffected.

| Origin                          | `log_comment`                                                                                                                                                                                                                                                                                          |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| HTTP or MCP request             | `<op> <request_id>` (for example `memory.search 5f…`)                                                                                                                                                                                                                                                  |
| Caller-API request (`/v1/me/*`) | `me.<route> <request_id>` in the route, `me <request_id>` before it runs                                                                                                                                                                                                                               |
| Refresh of a per-process copy   | `polled_copy.<name>`, or `namespace_classification.refresh` for an org's classification snapshot, not the tag of the request that finds the read due                                                                                                                                                   |
| Worker pass                     | `worker.<name>`                                                                                                                                                                                                                                                                                        |
| Document source's turn          | `worker.<name>.turn st_<id>` for a sync turn, `worker.<name> st_<id>` for a mining leg, else `worker.<name>:<source id>` (`worker.<name>` alone in a turn the request worker starts); empty when mirrored; its [revalidation pass](document-sources.md#revalidation) appends ` knowledge.revalidation` |
| Readiness check                 | `readiness.<name>`, whichever probe or op evaluates it                                                                                                                                                                                                                                                 |
| `loom` command                  | `cli.<command>[.<subcommand>]` (not `loom serve`)                                                                                                                                                                                                                                                      |
| Anything else                   | `untagged:<module>.<function>` of the caller                                                                                                                                                                                                                                                           |

Request statements also send
`query_id = "<request_id>:<n>:<nonce>"`. `n` counts the request's statements and the
nonce is drawn once per request, so two requests that carry the same caller id never
send the same `query_id`. A carried insert prefixes it with `loom-carry/<process>/`.
`LOOM_CH_LOG_COMMENT_STATEMENT_DIGEST=true` appends a
statement-shape hash and the first 200 characters; a statement that carries a secret, or
one run as the analyst, gets the hash alone. A new background loop calls
`server.core.ch.set_query_tag(...)`; work scheduled from a request keeps the request's tag.
A readiness check is the exception: its answer is cached for every probe and op, so its
statements carry `readiness.<name>` and no request's `query_id`, also when an op such as
`ops.incidents` evaluates it, and `cost.summary` counts them on no call.
A step whose reads are told apart from the rest of its request runs them under
`server.core.ch.query_step_tag(<step>)`, which adds the step's name after the request's
tag and so keeps the operation and the request id first: `namespace.tune <id>
code.domain_types` for the reads that draft entity types from code, and `facts.traverse
<id> memory.facts_closure` for a closure's walk: its hops and the identity reads for the
names they reach. A step that `after_write.schedule` runs beside its caller (not detached)
carries its name after the caller's tag the same way, a request's or a background pass's.

```sql
-- ClickHouse work per operation over the last hour
SELECT splitByChar(' ', log_comment)[1] AS op,
       count() AS queries,
       sum(read_bytes) AS read_bytes,
       sum(query_duration_ms) AS ms
FROM system.query_log
WHERE event_time > now() - INTERVAL 1 HOUR
  AND type = 'QueryFinish'
  AND current_database = 'loom'
GROUP BY op
ORDER BY read_bytes DESC;
```

A document source's turn runs under its own id (`st_<id>`), the `request_id` of the
turn's ledger row, whose `args['source_id']` names the source: `cost.summary` reads the
turn's work per source by that join. The statements of a source's worker outside a turn's
ledger row, such as the turn's start, name the source itself (a turn the request worker
starts names only the worker, since its marker carries no source id); the query gives
them a row per source, and grouping by `splitByChar(':', op)[1]` instead gives a row per
worker and per worker's turns, and one row for all untagged callers.

On ClickHouse Cloud, use `clusterAllReplicas('default', system.query_log)`.

## Statement classes, deadlines and traffic classes

Each statement's class comes from its leading keyword (`server/core/ch.py`, `statement_class`):

| Class   | Statements                                                                    | Deadline setting          | Default |
| ------- | ----------------------------------------------------------------------------- | ------------------------- | ------- |
| `read`  | `SELECT`, `WITH` and anything not listed below                                | `LOOM_CH_TIMEOUT_READ_S`  | 30 s    |
| `write` | `INSERT`, lightweight `UPDATE`                                                | `LOOM_CH_TIMEOUT_WRITE_S` | 60 s    |
| `ddl`   | `ALTER`, `CREATE`, `DROP`, `OPTIMIZE`, `SYSTEM`, `EXCHANGE`, `DELETE FROM`, … | `LOOM_CH_TIMEOUT_DDL_S`   | 300 s   |

The deadline is applied as `max_execution_time` and as a client-side timeout, so the pool
slot is released even when the server never answers. `statement_timeout(seconds)` raises
it for one block. A statement that hit its deadline is not re-run; only transient network
errors get the one reconnect-retry. A statement that gets no pool slot within
`LOOM_CH_POOL_WAIT_MS` fails with 503 `OVERLOADED` (`LOOM_CH_POOL_MAXSIZE` slots per
process).

A caller's own bound can end the wait for a statement before its deadline does: the bound
of a claim (`leases.holding`, `leases.holding_all`) or of a grant change. The client cannot
tell whether a `write` or `ddl` statement whose attempt had started reached the server, and
the server runs one it was sent even when nobody waits for the answer. Such a cut answers
503 `BACKEND_UNAVAILABLE` with `outcome_unknown: true` (`timeout_cut_a_write`), and so
does a cut after an attempt that failed: during the reconnect, the retry's wait for its
slot or an insert's re-describe. Its `retry_after_s` is the statement's bound under that
claim, the longest the server runs a statement it waits on; a mutation the statement
queued is applied after that. Three cuts answer `outcome_unknown: false`: at a statement
of the `read` class, which holds `GRANT` and `REVOKE` too; at a statement still waiting
for its first pool slot; and at the take of a lease, which releases the key it may have
written.

The request pool is one of five gates in the client. The pool's share stands in front of it
for work that fans out wider than the pool. Each of the other three keeps one kind of work
from waiting behind requests, and requests from waiting behind it:

| Gate         | Slots per process                                                 | What waits on it                                                                           | When it is full                                                   |
| ------------ | ----------------------------------------------------------------- | ------------------------------------------------------------------------------------------ | ----------------------------------------------------------------- |
| Request pool | `LOOM_CH_POOL_MAXSIZE`                                            | every statement not named below, for as long as it runs                                    | 503 `OVERLOADED` after `LOOM_CH_POOL_WAIT_MS`                     |
| Pool share   | half of `LOOM_CH_POOL_MAXSIZE`, at least one; none when unbounded | a statement of the review brief's stored sections (`bulk_share()`), before its pool slot   | waits up to its class deadline (0: no ceiling), then the same 503 |
| Streams      | 4 (`STREAM_SLOTS`)                                                | a read whose body the client pulls at its own pace (`raw_stream`), until the stream closes | the same 503                                                      |
| Heartbeats   | 1 (`HEARTBEAT_SLOTS`)                                             | the instance heartbeat's statements (`heartbeat_slot()`)                                   | the same 503                                                      |
| Proofs       | 4 (`PROOF_SLOTS`)                                                 | a coordination session (`coordination_session`), from its entry to its exit                | the session waits, inside its caller's deadline                   |

The pool, the streams and the heartbeat share one connector with room for the three. A
coordination session, in which a
[session-protection proof](document-sources.md#the-session-rule) runs, sends on a
connection of its own, and a connection a session returns is kept for the next one, up
to four. Its statements take no request-pool slot, so a proof finishes while the pool is
full of slow reads, and a slow download holds no slot a proof needs. Requests that wait
for a proof share one, so four is the most proofs a process runs at any request rate; a
proof waits for its slot inside the deadlines of the requests that wait for it.

Best-effort work a request adds beside its own reads runs in a lane of its own
(`best_effort()`). Its statements hold at most their kind's pool slots and never wait for a
pool slot: a statement past them, or one that finds no slot free at once, raises `BusyError`
before it is sent and the work reads as not done. Every claim caps the slots its caller's
statements hold at once (`width`). There are three kinds: the code ops' `lead` block
(`lead.lead_slots`), the count of what an audience withheld from a `code.search` over
several namespaces ([audiences and code](sharing.md#audiences-and-code),
`search_fanout._count_slots`), and the lookup of a `memory.get` key under any agent that the
op sends beside the caller's own row (`handlers._fallback_slots`), one statement of width
one, read after a miss when it was refused. Each kind's slots (`ch.best_effort_limit`) are
an eighth of `LOOM_CH_POOL_MAXSIZE`, at least one slot, or 8 when the pool is unbounded
(`LOOM_CH_POOL_MAXSIZE=0`), apart from the other kinds', so best-effort work holds at most
three eighths of a pool of 8 or more. One call's or one count's width is half its kind's
slots, at least one, and a count's at most `LOOM_CODE_SEARCH_FANOUT_MAX_NAMESPACES`: at the
default pool size (64) 8 slots and 4, so two calls or two counts fit; with a pool below 16
one call or count takes them all and a second is refused. A statement past its caller's
width waits for one of that caller's slots. What is left of the lane's deadline caps each
statement's bound (the class default or a `statement_timeout()`; an unbounded class gets
what is left), on the server and in the client. A task that outlives the block, such as a
load other requests join or a deferred write, runs outside the lane and its deadline
(`shared_context()`). So do the fills awaited inline of three caches that would keep a
refused read as every request's answer: the schema guard's ledger read and the code index's
override-edge and constructor-edge probes (`shared_work()`). A reconnect's vector probe runs
outside the lane as well, since the statements waiting on that reconnect may hold every
width slot of their caller. The tracker-link snapshot and the tracker source registry
refresh outside the lane too: a refused refresh keeps nothing, but it would log a warning
each time and leave its call on the previous snapshot. A cache that keeps only reads that
answered, such as the code index's coverage positive control, fills inside the lane. The
history policy gate a `lead` leg passes runs before the leg enters the lane, and the tracker
binding gate its history leg's op runs reads outside it (`shared_work()`), so their
statements hold ordinary pool slots and are never refused as best-effort work. A
`memory.get` builds its label scope before its any-agent lookup enters the lane, for the
same reason. That lookup stays in the lane after an own-row hit: it runs to its end and
holds its slot past the answer, since a cancelled statement closes its pooled connection.

`stops_when_cut()` is the block for a scan its caller cuts at a deadline of its own. A
cancelled task closes its statement's connection, and ClickHouse stops a statement whose
client is gone only when the statement is read-only: the driver sets
`cancel_http_readonly_queries_on_client_close`, which applies at `readonly` 1 or 2. A read
sent without `readonly` runs on to its class deadline after its slot was released. A read of
the block is sent with `readonly = 2`, the level at which a statement still carries its own
settings, and is gone from `system.processes` within a second of the cut, logged with code 394. A streamed read whose generator other tasks resume and close carries `STOPS_WHEN_CUT` in its own settings instead, since no block can span it: the evidence pack's monthly read summary. Shared work started in the block (`shared_work()`, `shared_context()`) is sent as any read: a cache fill, and the fact leg's patch-part probe, whose reading every search uses. The key-axis probe runs as a task of its own with an empty context, so no block reaches it. Optional work that takes ordinary pool slots asks `pool_has_room(n)` before it starts:
whether `n` slots are free and no statement waits for one. The reads of a search's taken-up
namespaces use both ([`namespace_scope: taken_up`](../features/memory/search-and-ask.md#filters-and-scope)):
they start only with room, and the dense read of each namespace stops when it is cut.

The review brief's stored sections wait where `lead` is refused: their reads are the brief's
answer, while `lead`'s are extras. They start more statements at once than a process's pool
holds, so they run in the pool's share (`bulk_share()`): half the pool per process, at least
one slot, and none while the pool gate is off or on a record database's client. A statement
past the share waits for one of its slots up to its class deadline (`LOOM_CH_TIMEOUT_READ_S`
for a read; 0 is no ceiling), and is then refused with 503 `OVERLOADED` as any refusal: each
holder is bounded by its own deadlines, but the queue in front of a waiter grows with the
briefs in flight on the process. With a share slot, a statement waits for its pool slot as
any statement, and once more after 1 s when that wait runs out. Best-effort,
coordination-session, heartbeat and shared-work statements take no share slot. The rest of
the pool stays free for the process's other requests, less the brief's statements outside
`build_brief`, which take ordinary pool slots, and the process-wide fills it awaits as
shared work (`shared_work()`, `shared_context()`). A reconnect's vector probe runs as shared
work too, since it can run inside a statement that holds a share slot. A statement of the
stored sections can still be refused, degrading its section, when other work on the process
holds more than half of the pool. The gauges `loom.ch.pool.share_in_use` and `share_waiters`
count the share per process, and a request's ledger row carries `out_ch_share_wait_ms`, its
longest wait for a share slot, `out_ch_share_peak`, the most share slots it held at once,
and `out_ch_refused`, its statements refused with `OVERLOADED`, best-effort ones included (a
lower bound: the stream and heartbeat gates are not counted).

Reads also carry per-traffic-class settings from `LOOM_CH_SETTINGS_BY_TRAFFIC_CLASS`
(`production`, `interactive`, `bench`, `background`): `priority`, `max_threads`, and for
background work a filesystem-cache bypass. They apply only to `SELECT`/`WITH` and never
change the rows returned. A statement of a coordination session carries none of them: a
proof a `bench` or `background` caller starts is not queued behind production reads.

**Analyst work apart.** The traffic classes rank Loom's own statements; analyst statements
(`insights.query` and the SQL surface) are kept apart by ClickHouse itself.
`LOOM_CH_PROFILE_ANALYST` names an operator's settings profile, with a `workload` and a
`priority`, that the analyst's and the SQL surface's profiles inherit first, so the
scheduler ranks those statements under the operator's workload while Loom's pins and caps,
written after it, keep their values. `LOOM_CH_ANALYST_HOST` moves every statement run as
the analyst to a second compute that shares the serving one's storage and access entities:
its own client (`AnalystCHClient` in `server/core/ch.py`), its own slots, counted apart
from the serving pool's (one past `LOOM_CH_ANALYSIS_MAX_CONCURRENT`, which
`insights.query` holds each replica to, for the probe's statement), and its own client
name in `system.query_log`'s user agent. Those slots keep no tenant reserve, since
`insights.query` holds each org to its own cap first, and a statement that finds none free
within `LOOM_CH_POOL_WAIT_MS` is refused with 503 `OVERLOADED` and logged, outside the
serving pool's `overloaded_total`. ClickHouse enforces the same cap per node for the
analyst user, the probe's statements included, and refuses one past it with code 202. A
probe step refused that way is sent again every quarter second for up to one probe
interval, and while it waits its replica admits one statement fewer, so the next of the
replica's own statements to finish leaves it the slot. Replicas that share one analyst node
compete for that slot, so a probe can still run out its interval and leave its replica
answering `OVERLOADED` until a later probe passes. The entity writes, which need access
management, stay on the serving client. A live ClickHouse registration
([live broker](live-broker.md)) holds a profile of the same kind: with
`LOOM_CH_PROFILE_LIVE` set, its checklist refuses a user that does not have that profile
enabled.

**Schema guard.** A server built from a branch can be migrations ahead of the database.
A statement naming a table a pending migration would
create is refused in the client with `SchemaPendingError`; the ledger row says which table
the request went without. The pending set is re-read at most once a minute. That read is
the service's own, whatever the statement that needed it: it goes out outside a caller's
coordination session and outside the analyst login an `insights.query` statement carries,
whose grants stop at the memory plane and would refuse `loom._migrations`. It carries
`log_comment = 'ch.schema_guard'` and no request `query_id`, so `system.query_log` lists it
under no operation, worker or command.

## Read-your-writes

On a single self-hosted server a committed or batched insert is visible to the next read. On
ClickHouse Cloud replicas may lag and the HTTP pool spreads requests over replicas, so Loom
adds `select_sequential_consistency = 1` where it matters:

- **Point reads after the caller's own write** (working memory, a document, a memory by
  key, a profile section, a namespace's settings through `namespace.get`) run inside
  `own_write_reads()`. A document read that takes
  `own_write` (`knowledge.citations.check`) does so only under the ClickHouse authority:
  under the Postgres authority the head answers for the write
  ([storage authority](storage-authority.md#knowledge-documents)).
- **A read of a namespace setting** that `namespace.register` drops from a process's
  cache (the capture switches, the capture consent, the coverage sweep switch, the proposal
  policy, the retention stamps) reads its row with sequential consistency on ClickHouse
  alone (under the Postgres authority each reads the head): at a miss of that cache, and
  at each read that skips it, the consent of a curator gate, a gap draft or a knowledge
  gaps build (`capture_consent.level_uncached`) and the proposal policy a grade applies
  (`proposals.apply_policy`). A miss of the history rules cache reads them that way under
  either authority. The read after a register or a policy write may otherwise reach a
  replica its insert has not, and a caller that drops data on a consent of `off`, or
  rejects proposals under an `auto` policy, acts on the latest write.
- **Searches of a namespace written recently** (within `LOOM_CH_READ_YOUR_WRITES_WINDOW_S`,
  20 s) run under `sequential_reads()` on ClickHouse alone. A write is known through
  `loom.namespace_write_keys`, one Keeper key per namespace that a write sets, stamped by
  the server's clock, before it answers. An empty pool, or a hit ingested within the window,
  re-runs the search that way while the wall budget has time left
  (`LOOM_CH_READ_YOUR_WRITES`); a re-run the budget skips names
  `memory.search: read_your_writes_unchecked` in `degraded`, as a failed one does. Under the
  Postgres authority the search's gap read decides instead: the search scores the revisions
  still owed from Postgres, and reads sequentially when an unconfirmed marker of a namespace
  it reads stands or it waited for a namespace past the gap's cap ([storage
  authority](storage-authority.md#search)); only an empty pool re-runs it that way.
- **A `facts.traverse` of a namespace whose graph was written** within the same window
  walks under `sequential_reads()` and is not kept in the walk memo.
- **Conversation reads under the Postgres authority** (a thread, the thread list, a
  session search) of a namespace where a tombstone publication landed within the same
  window run under `sequential_reads()`
  ([conversation state](storage-layout.md#conversation-state)); `conversation.compact`
  reads its window that way always.

The scope is a context variable, so spawned tasks inherit it.

**What sequential consistency covers.** On SharedMergeTree (ClickHouse Cloud) a
sequentially consistent read sees every insert acknowledged before it began. On a
self-hosted ReplicatedMergeTree it waits only for inserts written with `insert_quorum`
and `insert_quorum_parallel = 0`, which ClickHouse refuses for async inserts (and which
serializes every insert into a table), so a read on one replica can still miss a row
another replica acknowledged a moment ago. Guarantees built on it include the sign-in
attempt recounts and the single signing-key retire (both ClickHouse-only), `task.create`'s
idempotency key (a retry finds the task the first call stored), the retirement of a
deleted memory's vector by whichever of the deletion and the vector's insert lands last
([lifecycle](memory-architecture.md#lifecycle)), the single
`code.coverage.ready` event, the document bucket's walk and user erasure, a skill save's
compare-and-set and per-namespace bounds ([skill packages](skills.md#a-save)), the archive
gate of a skill fetch (an archive or a newer publish another replica acknowledged decides
what `skill.get` serves; [skill packages](skills.md#reading-team-skills)), the order of a
namespace's vector index resets and the state read of a write an erasure overtook
([the state table](#the-index-row-is-written-first); under the Postgres authority that
state is Postgres's, and the boot's copy is the one sequential read of the ClickHouse
table left), the audit verifier's walk (a window it closes holds every row Postgres
published before the pass;
[audit](../features/observability/audit.md#the-verifier-worker)), the facet read of a
`knowledge.get` that explains its facets or may leave text out (the item's derivation
record, then its facet values, which a derive writes before the record;
[links](links.md#facets)), a knowledge delete's read after a restore and, under the
Postgres authority, five more: the read that confirms a knowledge head ClickHouse does
not hold, the erasure's read of the document ids it refuses afterwards, a publication's
read of the privacy removal records in state `purged` at the addresses it claimed, which
decides the deliveries it sends
([storage authority](storage-authority.md#knowledge-documents)), the originals sweep's
ClickHouse read after its read of the unpublished commits
([knowledge](../features/knowledge.md#replacing-editing-and-deleting)) and a
conversation read in a namespace whose message state publication landed within the
read-your-writes window
([conversation state](storage-layout.md#conversation-state)). They hold exactly on
Cloud and a single server. A self-hosted replicated cluster must send every Loom
process to one replica, which covers each of them, the facet read included;
`loom doctor`'s `replica_consistency` line warns while `loom.tasks`, `loom.task_events`,
`loom.document_blobs`, `loom.blob_uploads`, `loom.documents`, `loom.skills` or
`loom.audit_log`, under the ClickHouse authority
`loom.auth_attempts`, `loom.signing_keys` or `loom.chunk_vector_state`, and under the
Postgres authority `loom.conversation_states`, has more than one. A save's tombstone
check does not rest on this: on such a cluster it asks every replica and refuses the save
when one does not answer.

**Keeper reads.** The Keeper keys that carry state between replicas (the namespace write
keys, graph projections and writes, claims and leases) are read through each replica's own
Keeper session. A Keeper node answers reads from its local state, which can trail the
leader for a moment, so a key one replica just wrote can be missing from another's read.
Writes, and the version checks of compare-and-swap, always go through the leader. For
read-after-write across replicas on a self-hosted Keeper ensemble, set
`<coordination_settings><quorum_reads>true</quorum_reads></coordination_settings>` in
`keeper_server`: every read then goes through the leader too, at a round trip each. A
single Keeper node, as in `deploy/clickhouse-config/keeper.xml`, needs nothing.

## Migrations

- Files are `schemas/migrations/NNN_<name>.sql`, applied in numeric order by
  `server/core/schema/migrate.py`. **A merged migration is never edited or deleted**: the ledger
  checksums every file.
- The ledger is `loom._migrations` (`filename`, SHA-256 `checksum`, `applied_at`,
  `applied_by`). A recorded file is skipped; a changed hash is reported as drift, and
  `--strict` makes drift or a ledger row with no file exit 1.
- A file headed `-- loom: baseline covers N` replaces every migration numbered N or lower
  that the repository no longer carries. A fresh database applies it; a database that
  already holds a superseded file records it without running.
- The server applies pending migrations at boot (`LOOM_BOOT_MIGRATE`). Set it to `false`
  for a branch server against a shared database. Every process serialises on the KeeperMap
  lock `loom._migration_lock`; a server without a Keeper is refused.
- Every `ALTER` is sent with `alter_sync` where the user may change it. A statement that
  mutates a loom table goes out with `mutations_sync = 0` (a `DELETE FROM` with
  `lightweight_deletes_sync = 0`); the runner finds its mutation in `system.mutations` by
  its command and polls it on every replica until it is done, before the next statement.
  A failed mutation, or one still running after `LOOM_MIGRATE_MUTATION_WAIT_S`, fails the
  file. The next run waits on a running one instead of issuing the statement again; a
  failed one stops every run until it is removed with `KILL MUTATION`.
- `-- loom: tolerate-error <code>` lets a statement that only some servers accept fail with
  that code (for example `MODIFY SETTING index_granularity` on OSS `ReplacingMergeTree`,
  code 472).
- Fresh-install rewrites (vector codec, the rebuild of an empty declared table) and the
  rendering of the vector index's dimension and quantization happen in the runner, so the
  files stay byte-identical.
- `schemas/schema.sql` is regenerated by `scripts/ops/dump_schema.py`; CI checks it.

```bash
loom migrate                    # apply pending migrations (also: make migrate)
loom migrate --status           # applied and pending, no changes
loom migrate --dry-run          # what would apply, with hashes and drift
loom migrate --dry-run --strict # exit 1 on drift or ledger-only rows
loom migrate --target 008       # apply through one migration only
make schema-dump                # regenerate schemas/schema.sql after a migration change
make schema-check               # verify schema.sql matches the migrations
```

Writing a migration is covered in [migrations](../development/migrations.md) and
[adding a table](../development/adding-a-table.md).

## Gated ClickHouse settings

Some DDL needs a session setting that ClickHouse gates. The runner sends each flag only with
the statements that need it, because some servers reject an unrelated statement that
carries it (`server/core/schema/migrate.py`, `_stmt_experimental_settings`):

| Setting                                             | Sent with                                                                                                                                                            |
| --------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `allow_experimental_nlp_functions`                  | Statements calling `stem(` or `lemmatize(`, and any `ALTER` on `memory_embeddings`. Dropped where read-only, as on ClickHouse Cloud, which runs `stem()` without it. |
| `allow_experimental_statistics`                     | Statements with `STATISTICS`.                                                                                                                                        |
| `enable_quantized_codec`, `allow_suspicious_codecs` | A coded `CREATE`, where the user may set it to 1 (below); `allow_suspicious_codecs` only when a codec is chained after `Quantized`.                                  |

A `vector_similarity` index is declared with no setting:
`allow_experimental_vector_similarity_index` is obsolete and does nothing on ClickHouse
26.8.66.20, the oldest release Loom runs on, and on the release `latest` names. CI runs the
integration cases marked `oldest_clickhouse` on both
([the oldest release](../development/testing.md#integration-tests)).

The two codec settings decide the vector layout, so the runner reads their `value`,
`readonly`, `min`, `max` and `disallowed_values` from `system.settings` before it sends
either (`CodecSettings` in `server/core/schema/vector_codec_ddl.py`). A setting is held
when this user may not set it to 1: `readonly = 1` (a `<readonly/>` constraint), or a
`<max>0</max>` or `<disallowed>1</disallowed>` constraint, which `system.settings` shows
with `readonly = 0`. A held setting is never sent: at 1 it needs no change, and at 0 the
server refuses it (code 452).

| State in `system.settings` | `enable_quantized_codec`                           | `allow_suspicious_codecs`                                                                              |
| -------------------------- | -------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| settable                   | vector tables coded; sent with each coded `CREATE` | `entity_vectors` keeps its `LZ4` chain; sent with that `CREATE`                                        |
| held at 1                  | vector tables coded; not sent                      | `entity_vectors` keeps its `LZ4` chain; not sent                                                       |
| held at 0, or absent       | vector tables plain                                | `entity_vectors` coded with `Quantized` alone, since the server refuses the chain without it (code 36) |

The provider rebuild's candidate table and `dev/restore_loom.py` follow the same table,
but refuse a coded table where the codec cannot be on instead of creating it plain: the
restore before it writes anything, the provider rebuild before the candidate's `CREATE`
(an owned stale candidate is dropped first).
`scripts/ops/vector_codec_rebuild.py` refuses to run where the codec cannot be on, and
refuses `--chain` where `allow_suspicious_codecs` cannot be; run with `--chain LZ4` once it
can, it adds the chain back.

`schemas/schema.sql` is a reference dump, not an install path (its header says to install
with `loom migrate`): applied by hand with `clickhouse-client --multiquery`, it needs these
flags set in the session first.

## Cloud and self-hosted differences

Supported server versions are in
[ClickHouse requirements](../operations/deployment.md#clickhouse-requirements).

| Area                               | Self-hosted (single node)                                                                 | ClickHouse Cloud                                                                                                                                                                                                                       |
| ---------------------------------- | ----------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Connection                         | HTTP on 8123                                                                              | TLS on 8443 (`LOOM_CH_PORT=8443` or `LOOM_CH_SECURE=true`). Keep `LOOM_CH_KEEPALIVE_TIMEOUT` below the load balancer's idle cutoff.                                                                                                    |
| Read-your-writes                   | A waited insert is visible to the next read.                                              | Replicas may lag; see [Read-your-writes](#read-your-writes).                                                                                                                                                                           |
| Rolling upgrades                   | One version.                                                                              | Replicas can differ for a while; the oldest replica's version decides Loom's floor check, and features a replica may hold off are probed per replica.                                                                                  |
| NLP functions                      | `stem()` available.                                                                       | `allow_experimental_nlp_functions` is read-only; migrations run without it. The lemma column is filled by the application on both.                                                                                                     |
| Codecs                             | Both codec settings are writable.                                                         | Read-only: `enable_quantized_codec` at its default 0 until the operator enables it (plain install), then 1 (coded); `allow_suspicious_codecs` at 0 until enabled for Loom's user (then the LZ4 chain on a fresh install or a rebuild). |
| `MODIFY SETTING index_granularity` | Rejected by OSS `ReplacingMergeTree` (code 472); tolerated.                               | Accepted.                                                                                                                                                                                                                              |
| Lightweight updates                | Supported on recent versions; `ALTER UPDATE` fallback otherwise.                          | Each `UPDATE` is a patch part plus a Keeper entry; statements are batched and back off while mutations are pending.                                                                                                                    |
| `OPTIMIZE … FINAL`                 | Returns after the merge.                                                                  | Returns before the merge completes; code compaction polls `system.merges` on every replica.                                                                                                                                            |
| Filesystem cache                   | No effect on a local disk.                                                                | The client sends `enable_filesystem_cache = 1` on every session.                                                                                                                                                                       |
| Keeper                             | Required: the bundled stack runs an embedded one (`deploy/clickhouse-config/keeper.xml`). | Keeper is available.                                                                                                                                                                                                                   |
| Durability                         | A single node has no replication or backups unless you add them.                          | Replication and backups are managed by the service.                                                                                                                                                                                    |

### Decision statements

A statement can record wrong entries in the query condition cache, and a later plain
`SELECT` with the same condition can then return fewer rows: before 26.12 a statement with
a `JOIN`, or with a filter above `LIMIT` or `LIMIT BY` on a join side. When any replica is
older than 26.12, every Loom connection turns the cache off when it connects
(`server/core/ch.py`, `condition_cache_unsafe`).

A statement whose answer decides access, erasure or existence runs with the cache off on
every release, whatever a settings profile says: a short answer there admits a revoked
token or a reader a row's access list leaves out, or passes an erasure with rows still
live. Such a statement runs inside `ch.decision_reads()`, which adds
`use_query_condition_cache = 0` over a caller's own value as each statement in the block
is built, tasks spawned inside it included, or sends `ch.decision_settings()` itself. The
funnels that do are the erasure residue census, the speaker erasure's census, its copy of
the preview record under the erasure's id, which every step erases by, and the reads of the
record's marker and the copy's that say whether it copies a namespace or fails
`preview_stale` (`_copy_preview`, `_preview_held`) and whether a journal replay lists the
erasure for re-issue (`preview_lost`), its reads of the passages its preview showed in a
listed document whose head holds none of the person's selected turns, or that has no
head, and of the document's stored copies, which decide whether the rewrite records it
`erased` or `already_removed` (`_copies_holding`), its read of the documents it listed
as held and of their wait rows (`speaker_saga._held`), both at sequential consistency,
which decides what `speaker.purge_versions` and the census leave to a hold's release,
its judgement of the decisions mined from a document's versions (`_judged_decisions` in
`server/erasure/app/speaker_saga.py`, which its steps, the release runner and
`after_mined` share), its read of a namespace's selection and the labels its preview
showed, read once a namespace and kept for the steps and the census that read it next
(`SpeakerRun.selection`), and the rest of `speaker.decisions`' reads in a namespace
(`_record_decisions`: the documents it loads, the decisions mined late from a recorded
document and those read back from the person's changes), every read of `speaker.derived`
(`speaker_derived.step`), the judgement of the copies a person erasure leaves outside its
reach and of those earlier erasures left there (`speaker_outside.judge_decisions`: the
preview record's decisions, the copies its reach holds, and the texts and sources' runs of
those it leaves), the count of the copies it recorded for the receipt, their marks and
their writes again under replay (`speaker_outside.note_recorded`, `mark` and `restore`),
and the reads of the recorded copies a confirmation judges and marks
(`outside_rows.for_person`, `outside_rows.mark_removed`), the read of whether a confirmed preview record holds a derived
row (`speaker_derived.holds_derived`), and the release runners of held derived documents,
the org deletion's residue count, the residue count of a released hold's documents and the
whole speaker release runner, the reads of the legal holds an erasure works beside, which
say what its steps keep, its record of held documents writes and a release erases
(`server/erasure/store/steps_held.py`, where one function sends every ClickHouse statement
of the module, which `tests/unit/test_ch_decision_settings.py` checks by the module's
source), a document purge's read of the originals the stored versions of held documents
name, the reads of a namespace's legal holds that a deleting path asks before it deletes
or keeps (its active holds, the head tags of the addresses asked about, its count of
active holds, the namespaces with one, the erasures waiting at an address and the
namespace a mirror belongs to, whose registry read is a Postgres statement under the
Postgres authority), each a decision statement in the hold read that asks it, so for every
caller, the check under a tombstone write and the read by address beside a rewrite or a
version purge of a source's pass among them (`server/knowledge/store/legal_holds.py`), the
statements a purge or a hold release picks its rows by where the statement reads the legal
holds itself (the documents the retired-version purge may purge, a page of the
old-tombstone purge, a page of the deferred removal records and the waiting erasure rows no
active hold covers), each a decision statement at sequential consistency in the store
function that sends it (the two purge statements also when the statement reads none, with
no active hold to read), and the head tags a document purge reads for its hold check, the
directory read of a person's spellings, the revocation snapshot and the keyed and outright
revocation reads, the grant load, the namespace rules that decide a shared write
(`review_gate._read_or_refuse`), the reads of the restricted or closed directory rows of
one org and of several, the read of an org's namespace kinds and soft-deleted
namespaces, which an op addressed by a memory id alone leaves out of the holders of the
id (a Postgres statement under the Postgres authority), the provisioning decision of a
cell that requires SCIM
provisioning (under the Postgres authority its reads of the tables that moved are Postgres
statements), the SCIM deactivation check (a Postgres statement under the Postgres
authority), the provisioning census of `loom cell attach` and `loom cell update` with
every ClickHouse statement built in its block
(`tests/unit/test_cell_scim_precondition.py`; under the Postgres authority, which both
commands require, its reads are Postgres statements), a mirror's per-row permission check
and its admission of the access lists a catalogue count is kept by (`ReadPlan.admits`),
the source retirement listing, the reads that decide which namespaces' vector indexes a
user or session erasure drops and the listing of the partitions it drops, a document
source's reads of its stored copies, every read
of an admin's link check (`knowledge.source.locate`), its mirror copy stream included, the
tracker feed's checks of a bound repository's rows and its retirement pages, the reads
of a namespace's withhold cards, their sources and clocks, and of the tags of the
addresses a read holds while a native source is withheld, every statement a task sends
once it has built the term that leaves a withheld native source out
(`copy_freshness.Withheld.sql`, until the request ends, or the worker's next pass), the
in-use checks of a namespace name and of an org, which decide whether a new owner may
claim it (`namespace_census.in_use`, `namespace_census.org_in_use`), the reads a claim
makes beside them (the check for a row that a sign-up, an org owner claim's redeem and a
first write's registration share, `namespace_rows.registered`, what holds a name,
`self_signup.refuse_empowered`, whether an email has an account,
`self_signup.email_in_use`, the owner the personal-namespace auto-claim reads, JIT's
registry row and its accounts of an email, `jit.accounts_naming`, whether an org holds
any registry row, `identity_index.holds_registry_rows`, the row a workload trust's
exchange reads, and a namespace's directory row, `namespaces.fetch_row`), the check for
a live org admin row, which grants org admin authority and which JIT reads too
(`org_admins.is_admin`), whether an owner grant was ever written, which decides whether
one is written over a revoked one (`agents._granted`, `jit._ever_granted`), an org's own
row, which decides its create, update, delete and claim (`local_orgs`), the listing of
idle bench namespaces, whose names the collector erases without a recheck
(`namespace_census.bench_gc_candidates`), the idempotency replay read, the keyed revision
lookup of a memory update resend, the read of the instance transfers' org index a
reconcile after a Postgres restore ends a transfer by, and the byte step of a user's
erasure (`steps_memory.erase_blobs_by_user`, `own_uploaded_originals`), whose reads of the
user's own originals and whose counts decide which originals and rows are deleted
(`tests/unit/test_ch_decision_settings.py`, where a new decision statement adds its own).

The repository registry's reads that decide are funnels too (Postgres statements under the
Postgres authority):

| Read                                                            | What its answer decides                                                                                                                                                                               |
| --------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| whether a namespace is a repository's                           | the authorization gate asks it before platform or org admin authority covers a namespace, and the vocabulary reconcile pass asks it under a retired repository's lease before it deletes its ref rows |
| the registry's rows, read into the snapshot each process serves | the gate checks the snapshot, the reconcile pass lists retired repositories from it and an add checks it for a duplicate branch while holding the branch claim                                        |
| the count of an org's repositories                              | the repository cap admits or refuses an add                                                                                                                                                           |
| the row `code.repo.set_access` reads                            | the change is refused as removed, or replaces the row                                                                                                                                                 |
| the row the registrar reads                                     | a namespace's directory row is registered, opened, narrowed or widened                                                                                                                                |
| the live row of a page entry                                    | its removal writes it inactive                                                                                                                                                                        |
| the active rows a host's sweeps list                            | the mirrors, checkouts and caches the sweeps keep                                                                                                                                                     |
| the namespaces the registry or the directory classes restricted | `loom sql-access` refuses a grant whose scope names one                                                                                                                                               |

Other reads keep the cache, except the fact leg's statement, the canonical rows read
(`dedup.canonical_rows_by_ids`) and the read that names a replaced fact's successor
(`dedup.superseded_successors`), which turn it off for a reason of their own
([the fact leg's head test](#the-fact-legs-head-test)). A sequential read is not a decision
read, so mirror search's candidate stream, whose every candidate still passes the permission
check, keeps what the cache skips. Two registry reads keep it too: the repository counts of
a quota report and the join policy the retirement row of an operator entry keeps. Of the
reads of legal holds that only fill an answer, those with a statement of their own keep it
(the holds an admin's document and source reads show, a hold's counts by source and by
repository, the pages of the hold ops, the head tags of the document targets in the answer
of a get, a list or a release that writes no hold row, the count of a source's held
documents that a source removal reports), and so does the version of a namespace's holds,
which only tells a leg where to look again; the head tags of the document targets in the
answer of a place, an update or a release that writes one, the title of the one document
an admin's refusal names and, for the documents a hold lists, the erasures waiting on them
and the other holds that keep them are read through the reads above and are decision
statements with them.
No statement under
`server/` turns the query cache or the condition cache on, in SQL text, a settings mapping
or the JSON default of `LOOM_CH_SETTINGS_BY_TRAFFIC_CLASS`
(`tests/unit/test_clickhouse_statement_lint.py`).

## Invariants

- Every tenant read filters on the identity prefix of the sort key; the exceptions are
  rows addressed by a global id (`erasure_requests`, `oauth_state`) and tables with no
  tenant columns (caches, `idempotency`, `revoked_tokens`, `worker_status`).
- A `ReplacingMergeTree` version row carries every persisted column; row-state predicates
  run after version resolution: `FINAL`, or the fact leg's head test, whose set takes
  identity tests alone ([the fact leg's head test](#the-fact-legs-head-test)).
- No expression is aliased with the name of a column its `WHERE` filters on.
- Vector statements order by a bare ascending distance with one sort key and no `JOIN`,
  window or `LIMIT BY`; every vector leg filters `embedding_dim > 0`.
- Vector tables are written as new versions.
- Every statement carries a `log_comment` and a class deadline, and runs under a slot of the
  request pool, the streams, the heartbeat or the proof gate.
- `memory_versions` receives every `memory` row, and the column lists match.
- No table that holds memory content has a schema TTL.
- Every `loom.*` table is in `_CENSUS`, `STEP_ONLY_TABLES`, `CANONICAL_OWNER_TABLES` or
  `NO_MEMORY_CONTENT`.
- A derived row is never the only copy of a write: the source row lands first and the
  derivation can be replayed.
- A merged migration file is never edited.

## Source entry points

- `server/core/ch.py`: `set_query_tag`, `statement_class`, `statement_settings`,
  `sequential_reads`, `own_write_reads`; `server/core/ch_writes.py`: `batched_insert_settings`,
  `async_insert_settings`, `unawaited_insert_settings`, `committed_insert_settings`,
  `mirrored_insert_settings`, `dedup_settings`, `insert_dedup_token`;
  `server/core/ch_schema_guard.py`: `pending_tables`.
- `server/core/schema/journal.py`: the journal as data (file order, baselines, statements, the
  objects each file creates or drops).
- `server/core/schema/migrate.py`, `server/core/schema/migrate_lease.py`: the runner, ledger, locks and gated
  settings.
- `server/core/schema/vector_codec_ddl.py`, `server/core/schema/vector_index_ddl.py`,
  `server/core/schema/table_rebuild.py`: apply-time rewrites and rebuilds.
- `server/core/vectors/codes_state.py`, `patch_parts.py`:
  vector read policy.
- `server/core/vectors/index/`: the vector index engine (`IndexSpec`, the state
  statements, the build).
- `server/memory/store/rows.py`, `inserts.py`: the version-row builders.
- `server/knowledge/domain/live_chunks.py`: `live_chunk_sql`, `LIVE_CHUNK_SQL_ALL`.
- `server/erasure/store/census.py`: `_CENSUS`, `STEP_ONLY_TABLES`, `CANONICAL_OWNER_TABLES`,
  `NO_MEMORY_CONTENT`;
  `server/erasure/store/mutations.py`: `LIGHTWEIGHT_PURGE_TABLES`.
- `server/memory/app/after_write.py`: fail-open projections.
- `server/observability/events_stream.py`, `server/observability/audit.py`: telemetry and
  audit rows.
- `server/storage/retention_overrides.py`: TTL composition;
  `server/knowledge/store/blobs.py`: document originals.
- `server/insights/app/ops.py` (`_clickhouse_parts_check`): the parts and merges check.
- `scripts/ops/dump_schema.py`, `table_rebuild.py`, `vector_codec_rebuild.py`: operator
  tools.

## Related

- [Schema reference](../reference/schema.md): every table, generated.
- [Memory architecture](memory-architecture.md): the memory plane's write and read paths.
- [Code index architecture](code-index-architecture.md): the `code_*` tables.
- [Migrations](../development/migrations.md): writing and testing a migration.
- [Troubleshooting](../operations/troubleshooting.md): too many parts, slow inserts.
- [Performance tuning](../guides/performance-tuning.md): traffic classes, vector knobs.
