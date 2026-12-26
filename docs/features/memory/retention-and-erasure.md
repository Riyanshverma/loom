---
description: Set retention for AI agent memory, erase a user or namespace, and review the residue check and receipt for a completed erasure.
seo:
  title: AI agent memory retention and erasure
---

# Retention and erasure

Loom deletes no memory unless its writer, the namespace owner or the operator asks. Memory
has no default lifetime. Data leaves in three ways: a writer's expiry or delete, retention
an owner or operator configured, and an erasure that removes a scope everywhere Loom keeps
it.

## What is kept, and for how long

No memory, embedding, version-history, conversation, entity, summary, working-memory or
knowledge table has a TTL in `schemas/schema.sql`, and no worker retires rows by age.
The link tables `entity_triple_rows`, `entity_edge_rows` and `entity_type_rows` follow
`entity_triples` and `entity_edges`: no TTL. An erasure deletes the links of the memories
it erases, and `loom erasure-re-verify --completed-since … --resume` the orphan links an
older build's erasure left behind.
A row leaves the served set only when:

- **its writer removes it**: `memory.delete`, a same-key rewrite that supersedes it,
  `memory.apply`, `memory.clear`, `conflicts.resolve`, `blacklist.add(sweep=true)`;
- **its writer set an expiry**: `ttl_seconds` or `valid_to` on `memory.set` or a
  `memory.bulk_set` entry, `valid_to` on a `memory.import` entry, `memory.touch`,
  `run.complete(retain="expire")`, a reflection's `expires_in_days`;
- **the owner or operator configured one**: see [configured retention](#configured-retention).

With `LOOM_PLUGIN_RUN_RETAIN=expire`, the coding plugins request
`demote_after_capture` on each `observe.record`, even after the run closes or without
a run. The reply's `capture_demote_days` gives the interval from receipt
(`LOOM_MEMORY_RUN_COMPLETE_EXPIRE_DAYS`, 7 by default). Null means no timer. This
includes a setting too large to fit in an unsigned 32-bit day count. Wait for every
server and worker to upgrade before relying on it.

The expiry sweep lowers confidence once and leaves an already lower score alone.
The observation remains readable. Repeating the same value keeps its timer. Editing
the text, pinning, verifying or explicitly setting or clearing expiry cancels it.
Only the original observation has the timer. A copy, a summary and a restored
snapshot start without one. The timer never sets `expires_at`, so a
[table deletion window](#configured-retention) keeps its own deadline even if
an admin changes the window after capture.

`run.complete`'s `retain` removes nothing. `demote` lowers the confidence of the run's
rows; `expire` gives them an expiry with `on_expire=demote`, so a row is hidden from when
that expiry passes until the sweep clears it and lowers its confidence
([writer-set expiry](#writer-set-expiry)). Pinned, verified, promoted, locked, `episodic`
and `reflection` rows are left as they are. It acts once on each row: on the rows the run
had written when `run.complete` ran, and on a fact a deferred extraction writes under the
run afterwards, as a coding plugin's SessionEnd capture does, when that fact is written.
Only the run's closer sets a mode that revises rows: a run the server closes for being
idle keeps them
([what happens to the rows a run wrote](../runs.md#what-happens-to-the-rows-a-run-wrote)).

Operational tables (telemetry, caches, queues) have fixed TTLs: `loom.search_trace_log`,
`loom.memory_exposures`, `loom.code_search_trace`, `loom.code_search_outcome` and
`loom.code_hook_events` 180 days;
`loom.erasure_requests` and
`loom.policy_decisions` 90 days; `loom.memory_drops`, `loom.memory_extraction_queue`,
`loom.events` and `loom.embedding_cache` 30 days; `loom.llm_response_cache` 7 days. The
[schema reference](../../reference/schema.md) lists every table's TTL.

`loom.namespace_finding_counts` keeps 400 days of the
[finding counts](../../architecture/curator.md#the-finding-counts) a curator pass stores:
how many findings each rule counted in a namespace on a day. A row holds rule codes,
kind names, counts, severities and rule versions, and no key, value, user, agent or
sample, so no erasure removes it: the rows of a deleted or erased namespace stay until
they are 400 days old.

`loom.stored_advice` holds each namespace's health summary, which `context.pack` renders:
finding codes, counts, shares and the audit's remedy texts, and no key, value, user or
sample, so no erasure removes it either: the row of a deleted or erased namespace stays
until it is 7 days old.

A code search trace row (`loom.code_search_trace`) holds the first 2,000 characters of the
query a code read op was sent, the ids and paths it returned, the session, client and
caller that made the call, and the `user_id` the request named (`-` when it named none),
under the repository's code namespace. A coding-agent plugin with its prompt pointers on
sends a prompt's text as that query. A restricted namespace's row holds a digest of the
query and no path. A code search outcome row (`loom.code_search_outcome`) records what an
agent did after an answer, or a code hook's decision on a local read or search, with the
same session, client and caller, and the agent and `user_id` the request named. A code
hook event row (`loom.code_hook_events`) records what a coding agent's code hook decided
about one local read or search: the client, the session, a repository-relative path and
line span, the search pattern with secrets redacted, and token counts, never file
content. A `namespace` erasure deletes the namespace's rows in the three tables; a
`user_id` erasure deletes the rows that carry the user id or were made with that user's
token ([agent-use telemetry](../../architecture/agent-use-telemetry.md#erasure)).
`LOOM_CODE_TRACE_LOG_ENABLED=false` writes none of them.

A user who keeps making code calls after asking to be erased writes new trace and outcome
rows, and their code hook posts new events. The erasure deletes the rows it finds, and its
census counts the calls stamped, and the events stored, up to the second the erasure was
requested in, so later ones do not fail it; their rows expire after 180 days or leave with
the user's next erasure.

A [user-correction](user-corrections.md) row (`loom.memory_user_corrections`) has no TTL. It
holds the turn's id and, for a correction, a subject, two lines of at most 80 characters and,
while the namespace records conversations, the first 400 characters of the turn. An erasure
deletes the rows with the raw evidence (`raw_evidence.delete`): a `namespace` erasure the
namespace's rows, a `session` erasure the session's, a `user_id` erasure the rows filed under
that user id. A row is filed under the `user_id` its capture named, as an evidence row is, not
under its author: a capture that named no user (`-`) is reached by the erasure of its
namespace.

A [link or kind suggestion](link-suggestions.md) (`loom.memory_suggestions`) is a model's
proposal about a row a coding capture wrote: that it is a requirement, hypothesis, experiment or decision, or that
it links to another row. It holds the model's reason and a quote, and once decided the
decider and their note. A pending suggestion expires 14 days after it was made and is
stored 7 days past that; a decided one is stored 30 days past its decision, which blanks
the reason and the quote. A rejection also writes a row to
`loom.memory_suggestion_rejections`, so the pair is not suggested again: the suggestion's
fingerprint (a hash of the org and namespace with the two keys and the relation, or with
the key and the kind) and the user and session ids of its ends, no text, with no TTL. The
jobs that make suggestions (`loom.memory_suggestion_jobs`) hold row ids, line tags and the
capture's principals, and expire 3 days after they were queued. An erasure deletes all three
(`link_suggestions.delete`): a `namespace` erasure the namespace's rows; a `session`
erasure the session's jobs and rejections and every suggestion one of whose versions names
the session; a `user_id` erasure the jobs of the user's captures, the rejections naming a
row of the user, and every suggestion naming a row of the user at either end or decided or
captured by the user under any of their spellings, all its versions included.
An accepted link is an ordinary edge between the two keys, whose evidence names the
suggestion and the capture by id and holds none of its reason or quote, so the edge's text
adds nothing the erasure of a user must reach. A redaction of a memory's version
(`memory.redact`) drops the pending suggestions bound to that version at either end, with
their reason and quote blanked, and deletes every stored version of a suggestion bound to
it that still holds either, unless the live row still holds the same text. A redaction
whose scrub fails is not done, and answers an error.

A [change an agent asked for](conflicts-and-refusal.md#asking-for-a-change)
(`loom.memory_change_requests`) holds the suggested text, the reason, who asked and in which
session, and once decided who decided, with no TTL: what a person rejected is not filed
again. An erasure deletes it (`change_requests.delete`): a `namespace` erasure the
namespace's rows; a `session` erasure the rows on the session's memories and those the
session asked for; a `user_id` erasure the rows on the user's memories and those the user
asked for under any of their spellings, and it writes `<erased>` for the user where they
decided a request on another's memory. `memory.redact` deletes every request on the memory.

The server stores no chat with the assistant and caches no answer: a question carries its
earlier turns, and they are discarded when the request ends. The dashboard keeps a person's
chats in that person's browser for 30 days from last use. An answer saved there is what
that person was already shown, and may quote content erased since, until the chat expires
or the person deletes it. Sent back as history, such text is never evidence for a later
answer ([support](../../architecture/assistant.md#support)).

One worker removes data on a timer: `namespace_gc` erases namespaces of
`kind = 'bench'` (matched by `LOOM_NAMESPACE_BENCH_PREFIXES` at a token's first write) with
no write for `LOOM_NAMESPACE_GC_IDLE_HOURS`, through an erasure saga. It never touches
other kinds. See [namespaces and sharing](../namespaces-and-sharing.md).

### Delete is not erase

A tombstone is a new version with `tombstoned_at` set. Reads stop serving it at once, but
the row and its prior versions in `loom.memory_versions` stay on disk:

- Explicit deletion records permanent content refusal. `memory.restore` and snapshot
  restoration cannot publish a refused value again. `memory.restore` still reverses an
  automatic supersession or expiry when no refusal applies. See
  [memory consent](../../architecture/memory-consent.md).
- `memory.delete_version` with `withdraw_version: true` withdraws the version instead of
  deleting it: it writes the same tombstone and removal record and records no refusal.
  The same text can be written again, under this key or another, and `memory.restore`
  brings the version back within its window. It is for a caller that removes its own copy
  of a source, where the removal decides nothing about the text. It lifts no refusal
  recorded before. During a rolling upgrade the same call has two answers, by the replica
  it reaches: one on the release that stores the choice answers 503 `rollout_incomplete`
  until every replica runs it, and one on the release before answers 422
  `UNKNOWN_ARGUMENT`, since it does not know the field. Neither writes anything: send the
  call again after either answer until the upgrade ends.
- `memory.clear` (admin) tombstones every memory for an agent or user in a namespace;
  `confirm_subject` must repeat the concrete `user_id` or `agent` (neither `'*'` nor `'-'`
  confirms). `agent="*"` with a `user_id` clears that user's rows under every agent, and
  `user_id="*"` with an `agent` that agent's rows for every user. A scope that names nobody
  but `'-'` is refused, as a namespace-wide clear is. Locked rows stay and are counted in
  `locked_skipped`, and so do
  [protected memories](./conflicts-and-refusal.md#protected-memories), in
  `skipped_protected`, unless a person clears them on their own call. Cleared values
  receive the same permanent refusal as a point deletion.
- A decision the extractor mined only from documents that have all been deleted, moved
  or retired is tombstoned by the decision cascade with no refusal. Restoring its
  document within 14 days brings it back; `memory.restore` brings it back alone, and it
  then stays while its document is gone. A decision whose document was removed for
  privacy is purged, every version and copy, and cannot be restored
  ([decision lineage](../../architecture/decision-lineage.md#the-cascade)).
- When a provider's terms end a source's text, the rows of any writer at a key declared
  `derived_from` such a decision, written since it was mined, are first taken out of
  every read, then purged the same way before the decision itself, the promoted row at
  their key included; they cannot be restored either
  ([terms causes](../../architecture/decision-lineage.md#terms-causes)).

To remove the bytes, use an [erasure](#erasure). To strip one value but keep the row and
audit trail, use [`memory.redact`](./history-and-provenance.md#scrubbing-history-memoryredact).

### Writer-set expiry

A row is hidden from reads the moment its `expires_at` passes. The `memory_expiry_sweep`
worker then applies the writer's `on_expire` as a new version:

| `on_expire`           | Effect                                                                                                                       |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `tombstone` (default) | Tombstoned, with the 14-day restore window.                                                                                  |
| `demote`              | Expiry cleared; confidence × `LOOM_MEMORY_EXPIRY_DEMOTE_FACTOR` (0.5), never below `LOOM_MEMORY_EXPIRY_DEMOTE_FLOOR` (0.05). |
| `anonymize`           | The value is replaced by a marker and embeddings dropped; the row stays as proof it existed.                                 |

In a ClickHouse namespace with its own `retention_days`, the table TTL handles
rows with an `expires_at`. The sweep still processes observation timers there.
Under the Postgres authority no table TTL deletes memory. The sweep handles both
expiries and observation timers.

`memory.touch` changes only a row's expiry, for one key or up to 1,000 (`memory_keys`): a
new `ttl_seconds`, `clear_expiry=true`, or a new `on_expire`. A cleared expiry takes the
row's `on_expire` and `expire_reason` with it, and so does a `memory.restore` of a deleted
memory. With `memory_keys`, an agent's touch leaves each
[protected memory](conflicts-and-refusal.md#protected-memories) it would end sooner, and
lists it in `skipped_protected`. `memory.sweep_expired` (admin) runs one sweep for a
namespace on demand, with `dry_run`. An edit to other fields keeps a live expiry.

`memory.apply` previews an expiry of every row a filter selects, up to `limit`, and then
expires the previewed rows. Its dry run marks each row that is pinned, verified or carries
file rules and totals them in `protected`, and `pinned: false` with `verified: false` in
the filter leaves pinned and verified rows out of the change:

```bash
loom memory apply --namespace team --agent bot --tag old --pinned no --verified no \
  --action expire --expire-ttl-seconds 86400 --reason "old notes" --out plan.jsonl
loom memory apply --namespace team --from plan.jsonl --apply
```

The first command prints the totals first (`10 match: 2 pinned, 1 verified, 1 with file
rules` without the two flags), then a line a row, and writes no memory. `--out` saves the
rows that would expire as a plan file, one line a row with its key and its version
([the plan file](../../guides/without-the-dashboard.md#preview-to-a-plan-file-and-apply-it)). It sends this
`memory.apply` body with the session's org:

```json
{
  "namespace": "team",
  "agent": "bot",
  "target": {
    "filter": { "tags_all": ["old"], "pinned": false, "verified": false }
  },
  "action": "expire",
  "expire": { "ttl_seconds": 86400 },
  "reason": "old notes",
  "limit": 100,
  "dry_run": true
}
```

The second command sends one write that names the rows of the plan file, each with the
version the file holds, which is the row's `version_text` from the dry run. A line
deleted from the file leaves that memory as it is:

```json
{
  "namespace": "team",
  "agent": "bot",
  "target": {
    "rows": [
      { "memory_key": "note/a", "version": "1765000000000000001" },
      { "memory_key": "note/b", "version": "1765000000000000002" }
    ]
  },
  "action": "expire",
  "expire": { "ttl_seconds": 86400 },
  "reason": "old notes",
  "dry_run": false
}
```

The write does not select again. A row edited, pinned, verified or locked after the
preview carries a new version and is refused, a row deleted since is refused as not
found, and a row that matches the filter since is not taken in
([what each row answers](./writing.md#changing-and-retiring-facts)). A pin does not
refuse a delete or an expiry that names the row at its current version;
[`memory.lock`](./writing.md#changing-and-retiring-facts) does.

On the dashboard, **Expire by filter** on the Memories page sends the same two requests for
one agent's memories that are filed under no user and no session. A tag, a type, a key
prefix or a creation date (before the start of that day in UTC) selects; **Preview** shows
the totals and each row with its marks, and pinned and verified rows are left out unless
their boxes are unticked. The write names the previewed rows that would expire and then
lists each with what happened to it: a row that changed since the preview is shown as
refused, in the server's words. It is not offered when more than 1,000 rows match.

### Configured retention

All off by default (0 = keep forever).

| Where                        | Set by                                                                                                     | Effect                                                                                                                                                                                                                                                     |
| ---------------------------- | ---------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A memory type in a namespace | `retention_days` on a `tag_registry` entry of `namespace.register`                                         | A row `memory.set` writes with no live expiry, `ttl_seconds` or `clear_expiry` gets `expires_at = now + N days`; a restated `read_only` row gets none.                                                                                                     |
| Sensitive rows               | `LOOM_MEMORY_SENSITIVE_RETENTION_DAYS`, `LOOM_MEMORY_SENSITIVE_ON_EXPIRE` (default `anonymize`)            | New `medium` / `high` sensitivity rows get an expiry; a shorter caller expiry wins.                                                                                                                                                                        |
| A run's own writes           | `LOOM_MEMORY_RUN_COMPLETE_RETAIN` (`keep`, `demote`, `expire`), `LOOM_MEMORY_RUN_COMPLETE_EXPIRE_DAYS` (7) | What `run.complete` does to the run's rows when the call does not say. It skips pinned, verified, promoted, locked, episodic and reflection rows. An observation can request a separate confidence timer at capture.                                       |
| A document source            | `knowledge.source.set_retention` (namespace admin)                                                         | Each document past N days after its item's own time (a meeting's start, a file's last change) is removed by the next governance pass and deleted for good within 24 hours, with the decisions mined only from it; no restore ([below](#source-retention)). |
| A whole namespace            | `retention_days`, `warm_days` on `namespace.register`                                                      | A table TTL (and warm-tier move) for that namespace's rows.                                                                                                                                                                                                |
| The deployment               | `LOOM_RETENTION_<TABLE>_DAYS`, `LOOM_TIERING_<TABLE>_WARM_DAYS`                                            | A table TTL (and warm-tier move) on `audit_log`, `agent_events`, `memory` with its `memory_versions`, `memory_embeddings`, `conversations`, `chunks` with the coded copy of its vectors in `chunk_ivf` (no warm tier), `documents`.                        |
| The usage ledger             | `LOOM_RETENTION_MEMORY_USAGE_EVENTS_DAYS` (0, or at least 31)                                              | One table TTL on `memory_usage_events` for every namespace, which drops whole parts of its monthly partitions: a row stays up to about N + 32 days ([below](#the-usage-ledger)).                                                                           |

The `documents` window counts from `ingested_at`, the time a document's text was written,
which an edit of details, a reindex, `loom rechunk` or a save of the same text with no
new original keeps, and which a draft's publish sets to the time of the publish,
whatever its text; the `chunks` window counts from when each chunk row was stored.
A chunk the `chunks` window removes takes its row in `chunk_ivf` with it and records
nothing, so the centroid of the cluster that row was in may still be computed from its
vector until that cluster is next re-centred. A user erasure therefore re-centres every
cluster of each clustered namespace where the user wrote a document; a user whose
documents the `documents` window took as well leaves nothing for an erasure to find
([clusters of the coded copy](../../architecture/clickhouse.md#clusters-of-the-coded-copy)).

Under the Postgres authority neither of the last two rows puts a retention TTL on
`memory`, `memory_versions`, `memory_embeddings` or `documents`: it would delete
ClickHouse's copy of rows Postgres still serves, so the boot refuses
`LOOM_RETENTION_MEMORY_DAYS`,
`LOOM_RETENTION_MEMORY_EMBEDDINGS_DAYS` and `LOOM_RETENTION_DOCUMENTS_DAYS`
([storage authority](../../architecture/storage-authority.md)). A namespace's
`retention_days` leaves `chunks` and `chunk_ivf` too, so a document that stays keeps the
chunks search finds it by; `LOOM_RETENTION_CHUNKS_DAYS` still applies.

The vector index tables follow their source rows: `memory_vectors` takes the window of
`memory_embeddings`, and `chunk_vectors` that of `chunks`, each with its staging table,
the same namespace overrides and no warm tier. An index row carries its source row's
`created_at`, so it expires at the same instant. The index build copies no row past its
expiry, and builds a namespace's index again when its hourly audit finds rows a TTL
merge left past it ([document vector search](../document-vector-search.md#retention)).
`memory_chunk_vectors` and its staging table hold copies of `memory_chunks`, which keeps
no window, so they keep none either: their rows leave with the chunks they copy. An
erasure of a user or a namespace drops the namespace's partitions of both tables, and a
redaction, a decision purge or a label erasure that deletes chunks asks the chunk index
to be built again without them
([the memory chunk index](../../architecture/clickhouse.md#the-memory-chunk-index)).

Under the Postgres authority a memory type's settings are in Postgres. A `memory.set` that
takes its expiry from its type, as the table's first row says, reads the type there whatever
the type, since only that read tells whether the namespace declares a `retention_days` for
it. When the read fails, the write answers 503 and stores nothing: a row written without the
type's expiry could outlive it. The reads made only for the dedup threshold or the conflict
policy fall back to the namespace's, and the write goes on.

#### Source retention

A source's retention is a third layer below namespace and org retention, set per source
by a namespace admin and counted from each item's own time rather than from when Loom
stored the copy. It is no table TTL: the governance pass removes each document past it
as a privacy removal, the purge worker deletes it for good within 24 hours, and Recently
deleted offers no restore. A change that deletes stored documents is previewed, confirmed
with the source's name and waits one hour, during which a namespace admin cancels it. A
preview reads at most 200,000 of the source's documents in scope past the cut-off; past
that it answers `SCOPE_TOO_LARGE`, and a longer retention, shortened in steps, brings
each change under it. A document under a legal hold is deferred until the hold is
released. Under the Postgres authority, where document TTLs are refused, it is how a
source's documents are bounded
([source governance](../../architecture/source-governance.md),
[document sources](../knowledge.md#retention-of-a-source)). A recording source that
follows the store also loses, the same way, the transcripts Zoom deleted
([following Zoom's deletions](../knowledge.md#following-zooms-deletions)).

Namespace `retention_days` never expires `audit_log` rows. Only
`LOOM_RETENTION_AUDIT_LOG_DAYS` sets their deletion window; its default of 0 keeps them
indefinitely. Namespace `warm_days` can still move audit rows to warm storage. Removing a
namespace retention window does not change the deployment's explicit audit retention.

`namespace.get` answers `logging_never_set` from the namespace's
`conversation_logging_set_at` and its audit rows. A Record conversations switch last set
before that change time was stored, or by the previous build, is known only by its
`conversation.set_logging` or `namespace.register` audit row. Once
`LOOM_RETENTION_AUDIT_LOG_DAYS` removes that row, such a namespace with recording off
reads as never set again.

The `retention_reconcile` worker applies the last two rows as one idempotent
`ALTER TABLE … MODIFY TTL` per table, per `(org, namespace)` when overrides exist, and
removes a table's TTL once no namespace and no deployment window is left on it. On
`loom.memory` the TTL keys on `coalesce(expires_at, created_at)`, so a writer's expiry
wins. The ALTER is a metadata change, sent at the next pass whatever mutations the table
is running, so a lengthened window holds within `retention_reconcile_interval_seconds`.

Every row of these tables (but `audit_log`) also records the retention in force when it
was written: its namespace's `retention_days` and `warm_days`, and its org's default.
Writers read them per batch from a cache that follows a change within
`LOOM_NAMESPACE_RETENTION_CACHE_TTL_S`, and a write fails rather than store a row whose
stamps could not be read. A copy into another namespace, `knowledge.move` included, takes
its target's.

On a ClickHouse-only deployment, the default, the TTLs keep naming each namespace, so a
change reaches existing rows at the next pass. A lowering's rows leave at the TTL merge
that follows the recalculation below: within about a day on the event ledgers, 4 hours
elsewhere. Each namespace with its own `retention_days` or `warm_days` adds a branch to
every table's TTL, so their number is bounded by the server's `max_query_size` (256 KiB by
default: a few thousand namespaces, fewer with long names or tiering).
`namespace.register` answers 409 for a value that would render a table's TTL past it, and
a TTL the server refuses shows on `loom.retention.ttl_unapplied`
([monitoring](../../operations/monitoring.md#retention-restamp-behind)). Under the
Postgres memory authority, the mode for many tenants, a table's TTL reads the stamps
instead, once the `retention_backfill` worker has set every row's stamps from the
directory; the clause then has the same size for any number of namespaces. There:

- **An org default.** `org.set_retention` (an org admin) sets the retention of every
  namespace of the org without its own `retention_days`; `org.retention` reads it. It
  answers 409 on a ClickHouse-only deployment and while a process of an older build is
  live. A table whose backfill still runs applies the default at the next reconcile pass.
  Its answer and its audit row carry `changed`: false when the days sent are the days the
  org already stored, a call that writes nothing.
- **A lengthening holds at the next pass.** The TTL holds the rows of a lengthened
  namespace, or of a lengthened org default's namespaces, at the new value until their
  restamp. The hold list is bounded: past `LOOM_RETENTION_HOLD_PAIRS_PER_ORG` namespaces
  of one org, or past 2,000 namespaces or 2,000 org defaults on a table, a lengthening
  answers 503 with a Retry-After until the next hold restamp. An org that lengthens many
  namespaces at once sets its default instead. Lengthenings made while a table's backfill
  runs are not bounded; if they pass a cap, the table keeps the TTL that names each
  namespace until its restamps empty the list.
- **A lowering reaches existing rows within about two days, or about eight on ClickHouse
  26.12 and later.** The `retention_restamp` worker writes a change onto the rows written
  before it: a lightweight `UPDATE` at most once per `LOOM_RETENTION_RESTAMP_INTERVAL_S`
  per table, taking at most `LOOM_RETENTION_RESTAMP_PAIRS_PER_ORG` namespaces of one org
  per run, after a delay that lets every row stamped from the old value land. ClickHouse
  26.12 and later refuses a lightweight `UPDATE` of a column a TTL reads, so there the
  worker rewrites the table's parts instead, one run per
  `LOOM_RETENTION_RESTAMP_REWRITE_INTERVAL_S` per table. The recalculation below follows
  a lightweight restamp, and the rows leave at the TTL merge it schedules: at the
  defaults about 49 hours on `agent_events` and `agent_events_private` and about 29 on
  the other tables. A rewrite records each part's expiry itself, so no recalculation
  follows it, and the rows leave at the next TTL merge: about 8 days on those two tables
  and about 7 on the others. `namespace.register` and `org.set_retention` answer the
  estimate as `retention_applies_by`. Rows written after the change follow it within the
  cache TTL.

After a namespace's window is shortened and its TTL is on the table, the
`retention_recalc` worker runs
`ALTER TABLE … MATERIALIZE TTL IN PARTITION` on each partition holding the namespace's
rows. A part's recorded expiry otherwise stays the one from before the change, and
automatic TTL merges would not pick those rows until the part merged for another reason.
`warm_days` needs a managed table whose storage policy has the warm volume:
`namespace.register` refuses it with 422 where none has, as on ClickHouse Cloud.

- **A table TTL deletes physically** at the part's next TTL merge. ClickHouse runs one
  per partition at most every `merge_with_ttl_timeout`: a day on `agent_events`,
  `agent_events_private` and `memory_usage_events`, 4 hours by default on the other
  tables. A row may stay up to that long past its expiry; a vector index row, whose
  merge builds a graph, that period again, an audit period and a rebuild longer, or one
  build more when it expired while a build ran. Erasure, not retention, is the deletion
  guarantee. There is no restore window, and tombstones age out with the rows they hide.
- **An Undo holds while its record does.** The conflict resolver honours a person's Undo
  of a retirement by its `memory.unsupersede` row in `audit_log`. With an `audit_log` TTL
  shorter than a pair's life, an aged-out Undo stops holding, and the resolver may judge
  and retire that pair again.
- **Tiering needs a volume.** `LOOM_TIERING_WARM_VOLUME_NAME` must name a volume in the
  storage policy, and the warm age must be below the retention age.

**The version history follows the memory window.** The window that expires `loom.memory`
(`LOOM_RETENTION_MEMORY_DAYS`, or a namespace's `retention_days`) puts a TTL of
`created_at + N days` on `loom.memory_versions`. Every version of a key carries the
`created_at` of the key's first write, so a key's versions leave together, N days after
that write. A key deleted and written again starts a new `created_at`, and the versions of
its earlier life leave first. A version's own `expires_at` plays no part, and the history
has no warm tier.

- **A head kept by its own expiry has no history.** A head whose writer set an
  `expires_at` later than the window is still served by a read with no time field.
  `memory.history` lists nothing for it, and a
  [read at another time](past-time-reads.md) answers `not_retained` with the
  `retention_window` gap.
- **Reads apply the same expression.** A version past the window is not served from the
  moment the window passes, whether or not a merge has removed its row. Setting a window
  is a metadata change: a row already past it leaves at its part's next TTL merge. An
  operator's `ALTER TABLE loom.memory_versions MATERIALIZE TTL` recalculates each part's
  recorded expiry (`materialize_ttl_recalculate_only`) and leaves the deletion to that
  merge.
- **Removing the window removes the TTL** at the next `retention_reconcile` pass.
  Versions no merge had removed are served again, and the coverage of a read at another
  time names no window. A `namespace.rollback` then plans the removal of a head whose
  history the window had removed.
- **A rollback keeps the TTL.** A build that does not manage the history's TTL neither
  sets nor removes it, and serves by the same read rule. After a rollback to such a build
  the table keeps its TTL until an operator runs
  `ALTER TABLE loom.memory_versions REMOVE TTL`.

### The usage ledger

`loom.memory_usage_events` holds a row per search hit and per credit, the largest table
of a busy deployment. `LOOM_RETENTION_MEMORY_USAGE_EVENTS_DAYS` (N) gives it one TTL,
`ts + N days`, whatever a namespace or an org sets: the usage fold and the credit
retraction read across namespaces under one window. It is 0 or at least 31, so the
curator's 30-day read of `used` labels stays inside what the table keeps.

- **Readers count the last N - 1 days.** `include_usage`'s counters, the usage fold's
  `used_cited` credit, retractions and clock, the quarantine's rejection count, the
  `misleading` group of `memory.clean_up`, an
  [OKF import](../integrations/okf.md#limits)'s check of the rows its agent already
  reinforced and `run.retract_credit` count only credits whose time is inside the last
  N - 1 days. A label and its compensations share that time, so
  they enter and leave the window together. The day short of the TTL covers clocks up to
  12 hours apart: a compensation written by a replica running behind, and a merging server
  running ahead of the reader.
  The usage totals keep their whole history.
- **A credit counts only while its label is kept.** A credit whose label is gone counts
  nothing, even when its compensations remain, and each credit counts at least zero.
- **A memory is refolded as of its last event.** Its stored boost counts the credits of
  the N - 1 days before it, and the search-time decay keeps ageing it. A refold that finds
  nothing reinforcing left writes the memory's write-time base, when the key's stored
  boost was folded for that memory: a key written in two sessions keeps the boost the
  other session's memory earned.
- **A retraction finds what the window holds.** A window that starts earlier cancels the
  part inside it; a run whose labels all left the window answers 404 without a ledger row,
  and nothing retracted with one.
- **Whole parts drop** (`ttl_only_drop_parts`): a part of a monthly partition drops once
  all its rows are past `ts + N`, so a row stays between N and about N + 32 days, and
  erasure's scans of the table read those rows too. Once N is set or lowered, the
  `retention_recalc` worker recalculates every partition's recorded expiry, so months
  written before the change leave too.
- **A change of N is not exact for a while.** Until the larger N has passed since the
  change, a credit whose time lies between the two windows' starts may be missing, or a
  retracted one may count again because its compensation left first. No count reads below
  zero.
- **A rollback below the build that added the setting** goes through the setting:
  [rolling upgrades](../../architecture/rolling-upgrades.md#the-rules), rule 231.
- **Before setting N**, replay the namespace with the most credits under it with
  `bench/usage_window_gate.py`
  ([results](../../benchmarks/results.md#the-usage-events-retention)).

## Erasure

`erasure.request` erases one scope everywhere Loom keeps it, and returns once it can show
nothing in scope is left. To erase everything filed under one user id across the org, an
org admin requests the `user_id` scope, which deletes those rows in every namespace of the
org (what it leaves is listed below). A row is filed under the end user an agent or app
named when it wrote, or that an end-user token pins. What a person or a service account
writes with their own token is filed under another user id, usually `-`, with them as its
`actor`, and stays
([memories a person wrote under their own account](#memories-a-person-wrote-under-their-own-account)).
It keeps their name while they, or a token they made, wrote its first and its current
version; their versions of any other memory read `<erased>` ([the saga](#the-saga)).
Every erasure deletes the rows it reaches and tombstones none. `memory.clear` tombstones
one agent's or user's memories in one namespace only
([delete is not erase](#delete-is-not-erase)).

| `scope_type`     | `scope_value`                                                                  | Who may request it                               |
| ---------------- | ------------------------------------------------------------------------------ | ------------------------------------------------ |
| `user_id`        | The user id, across every namespace of the org                                 | The org-wide view                                |
| `namespace`      | One namespace                                                                  | An admin of that namespace, or the org-wide view |
| `namespace_list` | A JSON array of 1–500 namespaces, or `{"namespaces": [...], "external": bool}` | The org-wide view                                |
| `session`        | `{"namespace": "...", "session_id": "..."}`: one session of one namespace      | An admin of that namespace, or the org-wide view |

The org-wide view is an org admin signed in itself, or a platform admin. The op is
callable with a writer token, but the handler refuses anyone else with 403
`AUTH_INSUFFICIENT`. An org admin's `namespace`, `session` or `namespace_list` erasure
that names a namespace an org-wide read hides from it, a restricted namespace without its
grant and claim or a repository its reach does not cover, answers 404
`NAMESPACE_NOT_FOUND` and starts nothing, as `namespace.adopt` answers an unknown name
([what an org admin reaches](../../architecture/security.md#what-an-org-admin-reaches)).

Over MCP `erasure.request` serves the `session` scope only. A call there with `scope_type`
`user_id`, `namespace`, `namespace_list` or `speaker` answers `OP_NOT_ON_MCP` after the op's
role check, before the handler runs, and starts nothing: its answer names the field and
where a person asks, the dashboard's **Erase data** on the Erasures tab of Holds and
erasures, `loom erasure request` or `loom erasure speaker erase`. HTTP and the SDKs take
every scope. `loom erasure request` sends a user id or one or more namespaces,
`loom erasure speaker erase` a person's words, and `loom call erasure.request` any scope.
**Erase data** offers a namespace, a user id and a person's words. `collection.delete` and
`code.repo.remove`, which erase the namespace they remove, are not served over MCP either:
a person deletes a collection on the Documents page and retires a repository index on the
Repositories page, or sends the op over HTTP, an SDK or `loom call`.

Category links (`loom.memory_categories`) carry no user, so a `user_id` erasure leaves them
and the `memory.import` audit rows that list them. For an imported item the link's key is
`import:` and a digest of its text, which confirms a guessed text; a `namespace` erasure
removes the links.

A regression suite's result set about a document carries no user either, so a `user_id`
erasure leaves it, and so does deleting the document. The set holds the document's
address and the unkeyed SHA-256 of one revision's title and text, and no title or text;
a `namespace` erasure removes it
([regression suites](../../architecture/regression-suites.md#erasure)).

Session search's word statistics (`loom.session_term_freq`) carry no user either, so a
`user_id` erasure leaves them, and a `namespace` erasure removes them. They hold, per
namespace and month, hashed terms and turn counts, no words; an erased user's turns stop
counting once `loom lexical-stats-rebuild` rebuilds the namespace.

A run's row (`loom.agent_runs`) leaves with a `user_id` erasure of the user id it is
filed under. A run filed under no user, as a coding plugin's are, stays with its goal,
change summary and requirements, and a `session` erasure deletes no run row; a
`namespace` erasure removes it. A summary filled from a session brief filed under the
user can therefore stay after the erasure deletes the brief
([change summary and requirements](../runs.md#change-summary-and-requirements)).

A `user_id` erasure removes the verbatim chunks stamped with the user, and the chunks
stamped with no user (`-`) under one of the user's `(namespace, key)` pairs, whoever's
memory they belong to: a `-` chunk can hold the user's text, and the write path retires
those as the writer's too. Chunks stamped with another user stay.

A `user_id` erasure deletes the read receipts that name the user, and a `namespace`
erasure those of the namespace's items, in both receipt stores
([read receipts](../../architecture/read-receipts.md#erasure)). Four things stay until
the receipt retention (`retention_read_receipts_days`, 190 days by default) drops them:

- another reader's receipt of a row the user wrote, with the row's key, version and
  content hash (no hash is stored for a row that was labelled high-sensitivity when it
  was read);
- a receipt that lands after the erasure's census: one is written within about half a
  second of its answer, and later when its process stalls or the store is slow.
  The erasure reports `completed`. The receipt stays until the TTL, the next erasure of
  the same scope, or a run of
  `loom erasure-re-verify --completed-since <ISO timestamp> --resume`, which deletes it
  while the ledger lists the erasure, for 89 days after its request
  ([abandoned sagas](#abandoned-sagas));
- after a `user_id` erasure, the receipt of a document read the user was served
  through a token narrowed to a user or a session whose read scope did not resolve
  ([a read scope that does not resolve](../../architecture/read-receipts.md#a-read-scope-that-does-not-resolve)).
  It is filed under the token's subject with user `-`, names no end user and holds none
  of the user's content. It leaves earlier with the erasure of its namespace or with a
  `user_id` erasure of the token's subject;
- after a `namespace` erasure, receipts of reads its agents made of other namespaces'
  items: a receipt is filed under the namespace that holds the item.

A user who keeps reading after asking to be erased writes new receipts. The erasure
deletes the receipts it finds, and its census counts those stamped up to the second the
erasure was requested in, so reads after that second do not fail it; their receipts
expire with the table or leave with the user's next erasure.

A `user_id` erasure also retires the consolidated summaries built from the user's
memories, under whatever identity wrote them
([which ones](../../architecture/memory-architecture.md#background-passes)), with what
was derived from them: their version history, their verbatim chunks and entity vectors,
the graph rows extracted from them and the namespace-wide copies promoted from them. It
deletes the cached `memory.ask` answers and precedents that quoted them too.

### One session

A `session` erasure removes one session's raw turns from one namespace: its conversation
turns, its thread rows and turn embeddings, its evidence rows, its queued extraction, the
user corrections read from it and the link and kind suggestions made from it. The memories
extracted from the session stay and keep answering; erase them by key, user or namespace.
Session search's word statistics hold hashed terms and turn counts, no words, and a session
erasure does not reduce them. The session id is never `-`, which means no session.

While a session erasure is unfinished (a failed one until the recovery worker ends it),
memory intake holds back the late writes of that session only: other sessions of the
namespace, and other namespaces, keep writing. It sends no `memory.erased` event, since
no memory row goes, and pauses no background work: conflict resolution, projection
repair and the code-link sweeps keep running. Like every erasure, it drops the org's
stored instance-transfer bundles and fails a running transfer, whose refusal names
`a session delete in <namespace> at <time>`.

`erasure.status` answers a session erasure to its requester, while they may read the
namespace, and to the namespace's admins. `erasure.list` shows it to its requester and to
org admins, less the restricted namespaces they cannot see. It shows for 6 days, and its
ledger rows expire after 7: its `erasure.completed` audit row is the lasting record.

`erasure.request` refuses the scope with `503 OVERLOADED` (`retry_after_s` 30) until every
live replica runs a build that knows it ([rolling upgrades](../../architecture/rolling-upgrades.md)).

[`conversation.delete`](../conversations-and-sessions.md#compacting-and-deleting) runs a
session erasure for a writer who wrote the whole session, with that writer as its
requester. A person may have three such deletes unfinished at a time, so one person cannot
fill the queue that memory intake reads.

### The saga

```mermaid
flowchart TD
  R["erasure.request"] --> L["ledger row in loom.erasure_requests<br/>(in_progress)"]
  L --> S["Loom steps: memory, embeddings, versions,<br/>chunks, evidence, summaries, graph,<br/>conversations, blobs, briefs, runs, tasks, ..."]
  S --> X["external backends:<br/>Langfuse, ClickStack"]
  X --> T["Loom steps after the backends:<br/>a user's name on other writers' documents<br/>(a user erasure), the record of held documents"]
  T --> V["verify.residue census"]
  V -->|no live rows| C["completed<br/>(residue_count 0, verified_at)"]
  V -->|rows left| F["failed<br/>(residue per table)"]
  S -->|step error| F
  X -->|backend cannot confirm| F
  T -->|step error| F
  F --> W["erasure_recovery worker<br/>resumes from steps_completed"]
  W --> S
  W -->|5 attempts| A["failed + erasure.abandoned audit row"]
```

- **Checkpointed, idempotent steps.** Each finished step is recorded in
  `steps_completed`. The `erasure_recovery` worker resumes a saga stranded `in_progress`
  or `failed` from its checkpoint. A step waits up to `LOOM_ERASURE_MUTATION_WAIT_S` for
  its mutation, then fails naming it, and the server log names the last failure reason
  ([a mutation that keeps failing](#a-mutation-that-keeps-failing)). A saga still running
  a minute before its call's [write
  deadline](../../architecture/failure-and-recovery.md#the-write-deadline) stops there:
  the call answers `in_progress` and the worker resumes it. So does a saga whose steps
  all ran when the governance outbox refuses its receipt
  ([evidence records](../../architecture/governance-journal.md#evidence-records)): its
  attempt is given back, and the worker completes it once the outbox takes the record.
- **Document sources stop before the documents go.** A namespace erasure retires the
  namespace's [document sources](../knowledge.md#document-sources) in
  `knowledge_sources.retire` (`pg_knowledge_sources.retire` under the Postgres authority),
  before any step that deletes a document or a job
  ([step order](../../architecture/storage-authority.md#erasure)), clearing their
  credentials, then waits for
  each source's sync turn still running (up to 30 seconds in all; a turn still running
  fails the step with `OVERLOADED`, and `erasure_recovery` retries the saga), so no sync
  writes back a document or a mined decision after the later steps erase them.
- **Running transcriptions are cut and counted.** Right after the sources stop,
  `media_jobs.cut` counts the scope's audio and video jobs that wait for or run their
  transcription, its mirrors' too, as its `rows_affected`. The step that deletes the jobs
  then cuts each running call within 15 seconds, and the call books nothing ([transcription
  jobs](../../architecture/document-extraction.md#transcription-jobs)).
- **Code links wait for the link worker.** `code_links.delete` takes the code-link
  worker's queue lease, so no pass publishes a cursor it read before the erasure: across
  hosts with Keeper, within one process without it. It waits up to 15 minutes for a pass
  to finish; past that the step fails with `LeaseBusy` and `erasure_recovery` retries it.
- **Deleted, never tombstoned.** Every row in scope is deleted, a tombstoned one too. A
  tombstone would keep the content in its part, in every merge and backup. On a table that
  is wide or holds large rows (`loom.memory`, `loom.documents`, `loom.conversations`,
  `loom.context_blobs`, and the tables of vectors and chunks), and on the large
  `loom.read_receipts` and `loom.memory_exposures`, the delete is a lightweight
  `DELETE FROM`: the rows leave every read at once, and their bytes stay in the part, and in
  every backup taken meanwhile, until a merge rewrites the part or the next [compaction
  pass](#the-compaction-pass) does. Every other table is narrow and takes an
  `ALTER TABLE … DELETE`: its rewrite is cheap, and the bytes leave when it finishes. A user
  erasure finds what the user's memories fed through their keys, so its `loom.memory` rows,
  and the consolidated summaries built from them, are tombstoned first, so no read serves
  them, and deleted in `memory.retire`, after every step that reads those keys. Refusal
  fingerprints are recorded before this content is removed and survive the erasure. An
  erasure an older build completed may have tombstoned its rows instead:
  `loom erasure-re-verify --purge` counts the rows of each one's scope stamped at or before
  its census and, with `--resume`, deletes them
  ([maintenance](../../operations/maintenance.md#erasure)).
- **The history of shared copies** (`loom.shared_versions`, every row written to
  `loom.shared`): a namespace erasure deletes the namespace's rows, and a user erasure
  the rows of every copy promoted from that user's rows, in `shared_versions.delete`,
  the step after the one that retires the copies. The census counts the table. Until
  the erasure finishes, a search at a past record time serves no shared copy of a
  namespace it may reach. An erasure completed by a build without the table leaves the
  rows: `loom erasure-re-verify --completed-since <ISO timestamp>` counts those stamped
  before its census and, with `--resume`, deletes them.
- **A person's name on documents other people wrote.** A user erasure writes `<erased>`
  where another writer's document names the user as the person who published a revision
  from a draft, protected it or reviewed its hidden passages. A document write that races
  the erasure stores no erased name (`knowledge.add`, `knowledge.upsert`,
  `knowledge.bulk_add`, `knowledge.update_metadata`, `knowledge.move`,
  `knowledge.restore`, an ingest's publication and a write that replaces a document
  under another address): the write reads those names again under its document's claim,
  a write that replaces a document under another address holds the claims of both
  addresses, and the erasure's step waits for the writes in flight and rewrites again
  until no version names the user
  ([living documents](../../architecture/living-documents.md#review-drafts)). Under the
  Postgres authority each rewrite takes the heads and owed rows first, in pages of
  `pg_erasure_page_rows` heads and as many owed rows, each followed by the wait for the
  publishers that may still send an owed row it rewrote as it was. With its first page
  each run also waits out the latest fence of the org's knowledge deliveries and the
  insert bound after it, which covers the publishers of a run that stopped between a
  page and its wait; another erasure's recent rewrite, a parked delivery or a
  `loom reconcile` hold in the org within that bound delays the step. The
  rewrite is a step of its own, `document_people.scrub`, which a user erasure runs after
  the external backends and every delete but the removal from a `loom authority migrate`
  pre-copy, which follows the rewrite, and before it records its held documents and
  counts. An attempt that fails at an external backend's delete has not run the
  rewrite: an erasure abandoned there has rewritten no name, and a resume once the
  backend answers runs it. While a document still names the user after three rewrites
  that step fails: `erasure.status` names it in `failure_reason` and counts the versions
  that still name the user in `residue`, `erasure_recovery` retries it, and the erasure
  ends abandoned after 5 attempts ([abandoned sagas](#abandoned-sagas)); the server log
  names how many documents still name the user and their namespaces.
- **A person's name on memories other people wrote.** A user erasure writes
  `human:<erased>` where a memory of any writer, in any namespace of the org, names the
  user under any spelling the directory ties to them (`process:<erased>` where it names a
  service-account token of one of those spellings), on the row and on every version of
  its history: as its verifier (`verified_by`), as the holder of its lock (`locked_by`),
  as who settled a conflict over it in the `resolve:<decision>:<reason>:<principal>`
  marker that `conflicts.resolve` and `conflicts.bulk_accept` add to its `source_trace`
  (the rest of the trace is kept), and as the writer (`actor`) of a version of a memory
  that is not their own. A memory is the user's own when its first version and its
  current version were each written by them or by a token they made: one they wrote
  under their own account and still hold. The erasure keeps their name as its writer on
  every version and lists it in `memories_written_left`
  ([below](#memories-a-person-wrote-under-their-own-account)).
  Any other memory has each version naming the user as its writer rewritten, the current
  one included: a decision another writer recorded, or one mined from a meeting, that the
  user corrected with `decision.review`, or a memory another principal revised after
  them. The check keeps its time and the hash it covers, so the memory still reads as
  checked by a person, as a decision's review records keep standing with `<erased>` as
  their actor and project the same attestation. The lock stays as it was: its mode,
  reason, end and time are kept, it refuses the writes it refused, an admin releases it
  with `memory.unlock`, and a lock with an end lapses then. The erasure rewrites the
  holder rather than releasing the lock: releasing it would let other writers make the
  edits and deletes it refuses, which only an admin may allow, and let Loom's automatic
  retirement take a memory no writer asked to remove. `locked_by` only records who placed
  the lock, so `<erased>` there changes what no one can do. Free text is not parsed: a
  lock's reason, a value and what a writer typed into a source trace keep their text. A
  marker's principal is its last segment, after a reason that may hold colons and lines,
  with or without a kind (`human:`, `process:`), since `conflicts.resolve` stores
  `resolved_by` as the request typed it. The marker ends at the end of the trace, at a
  later move's `moved:` line, or at the pipe between two spaces that separates it from
  the next marker. A service account whose name is one of the spellings
  (`process:sa:<name>`) is not the user, so a name typed without a kind after a reason
  that is `sa` or ends in `:sa` stays. A reason that holds one of the user's names right
  before such a pipe or a line starting `moved:` ends the marker there: that name is
  rewritten too, and the marker's own principal waits for the next run of the step, as
  the census counts it and a resumed saga runs the steps again. Under the Postgres authority
  `pg_memory_principals.scrub` rewrites the heads and the journal's rows, a journal
  row's writer column with its payload, in pages of `pg_erasure_page_rows` heads, each
  followed by the wait for the publishers that may still send a row it rewrote as it
  was. Each run also waits, with its first page, for the publishers of the org's fenced
  deliveries, which covers an earlier run that stopped between a page and its wait, so a
  recent fence anywhere in the org, such as a redaction's, delays the step.
  `memory_principals.scrub` then rewrites the ClickHouse rows. Whose memory it is comes
  from the Postgres head and the first version either store holds, so a revision whose
  delivery to ClickHouse is owed counts. The census counts the rows that still name the
  user (`verified_by:<table>`, `locked_by:<table>`, `source_trace:<table>`,
  `actor:<table>`), and a `loom authority migrate` pre-copy forgets the namespaces
  holding a head that names the user in one of these ways, to be copied again. A write
  that carries a check, a lock or a marker forward from a head read before the rewrite
  can name the user again, as can a write by the user of another writer's memory. The
  census counts it, and a resumed saga runs the steps again, when it names the user id:
  the census runs after `personal.retire`, so the directory then ties the user to their
  user id alone, and a name under another spelling the person used is reached by an
  `erasure.request` with that spelling as its `user_id`
  ([maintenance](../../operations/maintenance.md#erasure)). Every user erasure completed
  by a build without `memory_principals.scrub` left the locks, the markers and the
  writes, and one without `verified_by.scrub` the attestations too:
  `loom erasure-re-verify --completed-since <ISO timestamp>` counts those from before
  each one's census (a writer's and a marker's when the memory's earliest version naming
  the user is from before it) and, with `--resume`, rewrites them. Run it from the
  oldest completed user saga the ledger holds, at most 90 days back; a user erasure
  older than that is reached only by issuing its `erasure.request` again, which starts a
  new saga: it erases everything the user holds then, what they wrote after the first
  erasure included.
- **Proven queries a person wrote**: the
  shared records of the ad hoc statements their assistant answers cited
  ([proven queries](../live-queries.md#proven-queries)) hold agent, user and session `-`,
  so no step that matches a user id finds them. `memory.proven_query_by_actor` finds
  the versions the live plane wrote for the user, by their reserved `source_trace` and
  the principal their `actor` names, under every spelling the directory ties to the
  user, in `loom.memory` and `loom.memory_versions` and, under the Postgres authority, in
  the heads and the journal's rows. It runs before `memory.tombstone` and
  `memory_principals.scrub`, which rewrites that writer, and removes each record with
  every version, copy and search row, as a mined decision's purge does. A record another
  writer also wrote a version of, by revising, pinning or deleting it, is not removed:
  no other writer's version is deleted, and `memory_principals.scrub` rewrites the
  user's name on it as on any memory another principal revised. The step waits for the
  mutations that delete a record's history, which carry its tag, up to
  `LOOM_ERASURE_MUTATION_WAIT_S` each. While another writer's mutation runs on those
  tables the step sends none of its own and fails, and the saga runs it again without
  counting the attempt. The census counts the rows left of the records the user alone
  wrote (`proven_query:<table>`, and under the Postgres authority
  `proven_query:pg:<table>`), from the same read of both stores the step makes, so a
  record either store shows another writer's version of is counted in neither. Another
  person's records stay.
- **Uploaded originals** of knowledge documents: the namespace's rows of
  `loom.document_blobs` are deleted first, and `blob_erased_at` is stamped. A user erasure
  deletes the originals that user uploaded and that no other writer's live document,
  unexpired upload or open ingestion job names, found through `loom.blob_uploads` (one row
  per end user's upload, since the document version that named an original may have been
  replaced and merged away) and through their documents; then their rows of
  `loom.blob_uploads` go. An open ingestion job names the file it was uploaded with, the
  transcript it reads and the artifact it stored. The census counts both tables.
  Beside a legal hold a user erasure keeps only the originals a stored version of a held
  document names, with the user's upload records of them, and waits at each held
  document that names an original the user has an upload record of, whoever wrote it.
  The release deletes the user's upload record of each original a released document
  names, unless a document still held, another document the user wrote, or an unexpired
  upload, an open ingestion job or an unpublished commit of the user's names it, and
  the bytes where no live document, unexpired upload or open job of another writer names
  them. A record the release keeps, since a document that came under a hold after the
  erasure names its original, a write of the user's not yet stored names it, or no
  stored version of the released documents names it, stays until the originals sweep
  deletes the original with its upload records or the user's erasure is requested
  again, which waits at a document still held and deletes the record with none.
  Under the Postgres authority the upload records are
  rows of
  `loom.document_uploaders`, which a user erasure deletes in `pg_document_catalog.delete`,
  beside a hold with the bytes and catalog row of each original that step finds erasable.
  Originals kept in an S3-compatible bucket (`LOOM_DOCUMENT_OBJECT_STORE=s3`) go before
  their rows: a namespace erasure deletes every object of the scope under its prefix and
  the census counts what is left there (`objects.document_originals`). A user erasure
  deletes every object and row of the user's own originals, an object named by a row or
  not, and fails the step if the store kept an object it deleted. It keeps the objects
  another user's upload record locates (an end user's upload records the object it stores
  before storing it) and the rows naming them, so another user's upload of the same bytes
  in flight while the step runs (its object stored, or its row in and its document not
  yet) keeps both. The step reads the rows, then the records, right before it deletes the
  rows, and keeps a row it did not read when that user's record is younger than
  `LOOM_DOCUMENT_BLOB_MIN_AGE_SECONDS`, which outlasts a write. The objects go first, then
  the rows, then what the prefixes still hold that no row names and no other user's record
  locates, so the user's own upload of those bytes whose row the deletion took loses its
  object too, and last any row left naming an object the step deleted. Each batch of
  originals is read again right before it is deleted, so an original that another writer's
  document has named since stays. A row naming an object while no bucket is configured, or
  one outside the configured bucket and prefix, fails the step rather than leaving the
  bytes. On either store, a user erasure deletes the rows in as few mutations as its
  originals and the writes it keeps fit in (each binds as many as one ClickHouse parameter
  carries). Moving originals from ClickHouse to the bucket
  (`loom knowledge migrate-originals`) is fenced by this ledger: it does not move an
  original an unfinished erasure covers, and a move an erasure overtakes ends as that
  erasure decides
  ([where originals are stored](../knowledge.md#where-originals-are-stored)). What a user
  erasure does not cover:
  - Another user's upload whose record, object and row all land between the step's last
    read of the records and its delete of the rows loses its row.
  - Each upload of one original by other users within `LOOM_DOCUMENT_BLOB_MIN_AGE_SECONDS`
    keeps its write's id (32 characters) in the delete of the rows. More than about 1,800
    of them do not fit in one parameter: the step then fails and says so, and a retry goes
    through once those uploads are older.
  - An upload with no record (a service's) loses its object, and its row, if it lands
    after the step, names a deleted object. So does a row of the user's own upload of
    those bytes that lands after the step's last delete, or between its two deletes of
    rows until the second. Such a row is the original's latest, so every document of those
    bytes, another user's included, answers `410 BLOB_GONE` until the bytes are uploaded
    again.
  - The rows of an original merge to the newest: when a newer row of the user's upload, or
    of one with no record, replaces another user's row and the step then deletes it, that
    user's object stays with no row naming it, and their download answers `410 BLOB_GONE`
    until the bytes are uploaded again.
  - While a build that predates the record's location still serves ([rolling
    upgrades](../../architecture/rolling-upgrades.md#the-rules)), its records keep nothing
    and its erasure deletes every object under the prefixes.
  - On the ClickHouse store, where the bytes are the row the step deletes, another writer
    storing the same bytes in the same namespace after the batch's last read can lose
    them.
- **Ingest cancels.** A user erasure deletes the user's ingestion rows, cancels among them.
  A cancel the user asked for on another writer's job that is still pending or processing
  is kept first as a row with no identity (`agent`, `user_id` and `session_id` `'-'`,
  `actor` empty), so that job stays cancelled.
- **Org-wide caches.** `loom.idempotency` (replayed responses) and `loom.embedding_cache`
  (query vectors, never their text) carry the org but no end user. A stored answer is
  filed under the org its call acted in, whichever org its caller's token is of. It names
  namespaces only in what it records for its replay: the namespace that held the row,
  for a call addressed by a row's id, and each namespace its handler was admitted on by
  the gate's check, with the role. An erasure at either scope deletes all of the org's
  rows in both tables. The cost is cache misses. The census counts `loom.idempotency`
  org-wide but not `loom.embedding_cache`,
  which any search in the org refills; each replica's process cache of vectors expires
  within `LOOM_EMBEDDING_CACHE_TTL_S`.
- **The request ledger.** A user erasure and a person erasure keep the person's rows of
  the request ledger for cost and write `<erased>` over the `user_id`, `subject` and
  `audience` that name them, the `memory_key` column, and every entry of `args` that is
  not empty and whose key is one of those that hold a key, an id, an address, a tag or
  another name of what the call addressed, the cause its client declared for a recall,
  the first line of a failed call's message (`error`), the digest of the call's
  arguments, the digest and length of a text it sent, or the length alone where the
  ledger withheld the text (`_withheld`), or the hash an answer held of a stored text
  (`out_content_sha256`), on the request side and the result side (`out_…`). The entries
  under `outcome`, `premise_conflict`, `kind`, `role`, `removed`, `proposed`, `as_of`
  and `scope` are rewritten too, on every op: under one of them some op holds the digest
  of a text sent as an outcome, the key of a memory, a word its writer chose, member
  names, the keys of proposals, a commit or the agent of a scope. The entries under the
  names of the other counts, flags, modes, measurements and fixed words and under
  `source_id` stay as written. `knowledge.reads` counts a `knowledge.get` call on a
  rewritten row under no document, a history rule's `args_equal` on a rewritten entry
  does not match the row, the mentor counts no large set and no tracker-tagged set for a
  rewritten row, and the skill fetch counts leave it out.
- **Mentor profiles.** Each server process keeps an agent's
  [mentor](../namespaces-and-sharing.md#the-mentor) profile for at most
  `LOOM_MENTOR_TTL_SECONDS`, built from its read of the agent or, under a plain label
  scope, from the deployment's read in `loom.stored_advice`, which expires 7 days after it
  was computed.
  Beside it the process keeps, under the claims of each token that asked and the host its
  request came in on, the profile as that token is told it (its repository count and its
  `code.*` call counts), for the same time at most.
  A profile holds counts, hint codes and names from the server's configuration, and the
  stored read holds counts, flags and the server's own operation and fact names; neither
  holds a memory key or a value, so no step clears them, and their counts stay until the
  agent is read again.
  `mentor.brief` names a key or a key prefix only from the request ledger, read at each
  brief, and only while a live row holds it; a user erasure scrubs the user's rows there
  to `<erased>`, and the mentor names no scrubbed key and does not count scrubbed keys as
  one key.
  Each process also keeps a session's hint state, filed under the org, namespace, the
  subject the call acts as (a call sent with the `X-Loom-On-Behalf-Of` header counts under
  the subject it acts for), user id and session id of its calls and used for six hours
  from the first of them: the hint
  codes told, how many, and how often each of at most 256 keys was set, counted under a
  digest of the key that only that process can compute. It holds no memory key and no
  value, so no step clears it, and it leaves with its process at the latest.
- **Usage labels.** `loom.memory_usage_events` holds counts by memory id and, on an
  agent's label, the run id and the principal that posted it, as long as its
  [retention](#the-usage-ledger) keeps them. A namespace erasure deletes the namespace's
  events. A user erasure keeps the counts, which the usage totals already
  summed, and sets the principal to `<erased>`, and the run id when it has one, on the
  labels posted under any of the user's spellings, case-folded (names equal under case
  folding are one principal): as a person (`human:<spelling>`), as an end user
  (`human:user:<id>`), or by a service-account token under that spelling
  (`process:<spelling>`), such as a trusted caller acting for the user or a
  `loom mint-token --subject <spelling>` token. Each step
  first takes the [credit retraction](../runs.md#taking-back-a-runs-credit) claim of every
  namespace it rewrites (for a user, each namespace holding one of their labels, read with
  sequential consistency) and renews it until its mutation has settled. A retraction holds
  that claim from its read until its compensating event can no longer land, so none lands
  after the step. A claim still held after 30 seconds, as another erasure's step keeps it
  for as long as its mutation runs, fails the step with `BACKEND_UNAVAILABLE` and releases
  the claims it took first. `erasure_recovery` runs the saga again once its checkpoint is
  5 minutes old. Each claim's holder names its erasure, and the step judges a held claim
  by the holder its last attempt read. Held by another erasure's step, which keeps it for
  at most one mutation wait (`LOOM_ERASURE_MUTATION_WAIT_S`), the attempt is not counted,
  however old the saga, so another erasure's long mutation does not spend the attempts
  budget. Held by a credit retraction, the attempt counts, so steady retraction traffic
  ends the saga abandoned for a person. A run that finds the claim held by another run of
  the same erasure (a resumed copy beside a first run still in its mutation) leaves the
  saga's row to that run and writes nothing, and that resume does not abandon the saga.
  The sweep of sagas past their attempts still can, when the copy checkpointed an
  earlier step at the budget before it stepped aside. A step whose mutation outlives its
  claim (its wait runs out, or it loses the lease) leaves the mutation running, and a
  retraction refuses with `503` until it ends; one that keeps failing ends only once an
  operator fixes its cause or ends it
  ([a mutation that keeps failing](#a-mutation-that-keeps-failing)). A
  user's step rewrites only the namespaces it read, so a label the user posts in another
  one after that read is left alone. The census counts the user's labels across the org,
  so the saga runs the step again, and the rerun claims that namespace and rewrites the
  label.
- **Bot-rule learnings.** A user's words in the learnings queue live only on their rows
  of `loom.learnings_supporters`, which a user erasure deletes. A rule candidate left
  with no supporter is then deleted when pending, or keeps its decision with the rule
  blanked ([extraction](./extraction.md#rules-the-assistant-states-about-itself)). The
  census counts such unsupported candidates across the org, not only the erased user's,
  so a saga can fail on a candidate that another erasure in the org left mid-step; its
  reopened step cleans it.
- **Entity names and identity decisions.** The alias map (`loom.entity_canonical_map`)
  and its blocking keys (`loom.entity_name_keys`) hold names taken from memories; a
  namespace erasure deletes their rows. A user
  erasure's `entity_names.prune` step runs before the user's graph links and memory rows
  go. It first waits, at most 15 s in all, for the graph projections recorded in flight
  in the user's namespaces: a projection a write started checks its memory row once and
  writes its map rows and blocking keys after. A projection with no record, or one that
  runs longer than 15 s, can write a removed name's map row or blocking key after the
  prune, which stays until a namespace erasure deletes it. The step reads the names the
  user's graph links and memory rows hold and keeps the ones another writer's row or a
  person's identity decision still names. A row of a user whose own erasure will still
  run holds no name, so two users erased at once do not keep the names only they shared.
  It points each mention mapped onto a removed name back at itself, and deletes every map
  row, of any version, that names one, with the name's blocking keys, its degree rows
  (`loom.entity_degree`) and the one-time upgrade pass's entries for it. It then counts
  those rows and fails while one is left: the census counts
  the map by namespace only, as it counts `entity_edges`, so this check stands in for a
  user count. A mention the user wrote that older storage replaced by its canonical name
  cannot be traced to them and stays; a mention whose only other holder is another
  writer's older row storing its canonical name is removed, and the next write naming it
  maps it again. The identity decisions people make about names (`loom.entity_decisions`)
  outlive a user erasure, so which decisions are in force does not change:
  `entity_decisions.scrub` sets the principal that made or revoked a decision to
  `<erased>` and empties its words, matched by the user's spellings case-folded as for
  usage labels, and the census counts what is left across the org. A namespace erasure
  deletes the namespace's decisions. The one-time identity pass checks the erasure
  ledger before every page it reads and waits while an unfinished erasure may reach the
  namespace; an erasure recorded while a page is in hand can still meet that page's
  writes, which can leave a removed name's blocking keys in `loom.entity_name_keys`
  until a namespace erasure deletes them. A decision purge, which a speaker erasure, a
  document's removal for privacy and a removal for a provider's terms run, prunes the
  names only the purged rows held in the same way, before those rows go and again after
  ([decision lineage](../../architecture/decision-lineage.md#the-decision-purge)).
- **Entity records.** The records of a namespace's entity kinds (`loom.entity_records`)
  hold a kind's declared identity attributes, display names and aliases, and each
  match-key value and contact only as a keyed hash
  ([entity identity](../../architecture/entity-identity.md#entity-kinds-and-records)). A
  namespace erasure deletes them (`entity_records.delete`), and the namespace's link step
  deletes the alias rows they own. A person kind's records are written once every
  replica erases them.
- **Entity pairs.** The suggestions the entity suggestion pass writes and the decisions
  admins make on them (`loom.entity_pairs`) name entity addresses, never a user's words
  ([the suggestion pass](../../architecture/entity-identity.md#the-suggestion-pass)). A
  namespace erasure deletes them (`entity_pairs.delete`). A user erasure keeps the
  decisions on other people's records, so which pairs are decided does not change:
  `entity.erase_person` writes each row the user decided or revoked again with that
  principal as `<erased>` and its words empty, matched by the user's spellings as for
  usage labels, then deletes the older versions that still name them.
- **A person's entity rows.** A user erasure (`entity.erase_person`) and a speaker
  erasure (`speaker.entities`) delete the person's entity records, found by the keyed
  hash of one of their emails (the user's verified emails, or the emails the confirmed
  speaker scope names) or by the user id; the records one hop joins to them, by a
  verified match key or a `same` decision; the alias rows those records and their
  decisions own, with their lookup values; the pair rows naming them; and every mention
  link naming one of their addresses, with the link's target check
  ([entity identity](../../architecture/entity-identity.md#erasure)). An address another
  record also holds, such as a handle two people share, is not the person's alone: the
  other record's rows stay, and so do the mention links naming the address when another
  record holds it in any namespace the erasure reaches that holds its kind, since a
  mention resolves through every such namespace its reader can read. An admin's decision
  that tied a mention to another record stays, with its alias, where the person's record
  has since taken that mention's address. A user saga keeps the hashes of the user's
  verified emails in its ledger rows from its start, so its census, and its replay after
  a ClickHouse restore, still find the person's records once a later step has untied
  those emails from the user in the directory. The records go last, once nothing they
  name is left, so a run cut short finds them again. A user erasure reaches every
  namespace of the org. A speaker erasure reaches every namespace under an org admin's
  confirmation, and only its scope's namespaces under a namespace admin's: there, a
  mention link in the scope whose record lies outside it stays, with that record, until
  an org admin confirms the erasure. Nor is a record outside the scope read to tell
  whether an address is someone else's, so a mention link in the scope of one of the
  person's addresses goes though another record outside the scope holds that address
  too. The census counts the records and pairs left, and the step counts the links and
  aliases. A legal hold does not keep these rows: the mention links a held document
  asserts go too, while the document stays. After a speaker erasure, a record holding
  one of the person's emails is not written again in the namespaces its keep-out entries
  cover, its scope's namespaces. A user erasure writes no keep-out entry, and an org
  admin's confirmation writes none in the namespaces outside its scope: there, a later
  catalogue or identity-stream sync that still returns the person writes their record
  again, until the source drops them. A later derivation of a document that still names
  the person writes a fresh mention link, which resolves to nothing while no record of
  the person exists.
- **Consents to bots that read as a person** (`loom.delegation_consents`): a user erasure
  takes every consent whose person is the user, or that the user set or revoked, under
  any spelling the directory ties to them, and a namespace erasure every consent that
  names the namespace. It revokes each live one first, so no token issued under it is
  served, and then deletes every version of each, since deleting only the matched version
  would bring an older live version back; a consent narrowed out of the namespace since
  keeps its newest version, and only its older versions that name the namespace are
  deleted. Erasing an admin therefore ends the consents that admin revoked; they read
  nothing already, and the audit log and the governance journal keep their history as
  ids. An org admin's group consent names the admin who set it, so erasing that admin
  ends it for every member of the group, its tokens first; a member's opt-out names the
  member, so erasing the member deletes it
  ([tokens and grants](../../guides/tokens-and-grants.md#bots-that-read-as-you)).

### The federated cascade

Data Loom sent elsewhere is erased in the same saga. The external steps fail closed: a
backend that cannot confirm deletion (5xx, timeout, network drop, a Langfuse health answer
with no version) fails the step, and the worker retries. "Nothing to delete" (zero matching
rows, or a ClickStack table the service does not have) counts as success.

| Backend    | Configured by                                              | Erases                                                                                            |
| ---------- | ---------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| Langfuse   | `LOOM_LANGFUSE_URL` + `LOOM_LANGFUSE_ADMIN_TOKEN`          | Traces found by `userId` within the org's tag, or by the `org:` + `namespace:` tag pair.          |
| ClickStack | `LOOM_CLICKSTACK_DATABASE`, `LOOM_CLICKSTACK_USER_ID_KEYS` | OTel rows in the same ClickHouse service, matched on the user-id attribute keys or the namespace. |

A ClickStack namespace erasure matches a `loom.namespace` row only when it carries the
erasing org's `loom.org`, so Loom's own op and domain metrics, which carry no org, keep
the namespace label ([ClickStack erasure](../integrations/clickstack.md#erasure)).

An unconfigured backend logs the intent and deletes nothing. Only a `namespace_list`
erasure may pass `external=false`; `user_id` and `namespace` erasures always include the
backends. `LOOM_EXTERNAL_ERASURE_TIMEOUT_S` bounds each call. Setup:
[Langfuse](../integrations/langfuse.md) and [ClickStack](../integrations/clickstack.md).

### The residue census

The last step, `verify.residue`, counts the rows in scope, tombstoned ones too, in every
table the read paths touch. Any row left fails the saga; the terminal row carries
`residue_count`, `residue` (per table), `verified_at` and `census` (every count, below).
A resumed saga re-runs the step that owns any table the last census found rows in, even
if its checkpoint says it finished, and always counts again; a resumed user erasure also
always runs `document_people.scrub` again, its rewrite of the user's name on other
writers' documents.

### The receipt

`erasure.status` (and `erasure.request`'s answer) carries the receipt of the latest run's
census. `census` is null when the latest ledger row holds no census that counted every
store: a run in progress, a census that could not run or left a store uncounted, or a row
written by a build that keeps no census. The receipt's fields:

- `census`: every substrate the census counted and its count, zeros included. Keys are table
  names, `pg:<table>` for the Postgres authority, `copy:<table>` for a
  `loom authority migrate` pre-copy while one exists, `objects.document_originals` for the
  document bucket in a namespace scope (and, under the Postgres authority,
  `objects.code_scip_parts` for its compiler-tier upload parts there), and
  `provider_rebuild_copies` summed over a
  provider rebuild's copies, 0 when none exists (counted deployment-wide when a copy has
  no org column). A count is every row of the scope, a tombstoned one too ([the census
  rules](../../architecture/memory-architecture.md#erasure-saga)).
  Each `objects.` count is a first listing page, so it reads as "at least".
- `derived_outside_scope`, on a `namespace` or `namespace_list` erasure: the rows of other
  namespaces labelled with an erased name, or carrying a removal of one, that the erasure
  left in place, read by no one: those in a namespace the requester does not administer or
  under a label it cannot read, each version its table keeps once merged counted. An org
  admin's later erasure of the name erases them
  ([labels](../../architecture/labels.md#erasure)).
- `purge`: true, as every saga deletes its scope's rows; a lightweight delete's bytes stay
  on disk until a merge or the compaction pass removes them (see "Deleted, never tombstoned"
  above). False on a row an older build wrote, whose saga may have tombstoned them.
- `storage_clear_at`: when the rows the saga deleted had left every active ClickHouse part:
  the first time the [compaction pass](#the-compaction-pass) found every table the saga
  deletes rewritten since the saga completed. Null until then, and always null where
  `purge` is false. Backups taken before it may still hold the rows, until they expire.
- `copies_reached`: every store the saga reached and what it left there, one record per
  `census` key in key order (for a person, every table its census counts, with 0 where
  none is left), then the document bucket's earlier versions (for a namespace or a user
  scope, whose steps delete originals), the server's caches and the mirrors. Null while
  the saga runs, when the census does not count every store, on a receipt an older build
  wrote, and when a run of an older build ended the saga after the record was written.
  Each record has:
  - `store` and `label`: the census key, or `objects.noncurrent_versions` (the earlier
    versions a versioned document bucket keeps of erased originals), `process_caches`
    or `mirrors`; and the store in words, as the dashboard and `loom erasure status`
    show it.
  - `residue`: rows or objects left, or null when the store is not counted.
  - `rows` and `step`: the step that owns the store and, when it owns this store alone,
    the rows it removed in this run; for `mirrors`, the mirrors reached.
  - `gone_by`: for a copy that expires by itself, when it is gone at the latest (UTC).
  - `note`: why the store is counted as it is: `noncurrent_days:<n>` (a lifecycle rule of
    n days expires the earlier versions), `no_noncurrent_expiry`, `not_versioned`,
    `lifecycle_unreadable`, `keys_not_listed` (the earlier versions are not counted: a user
    scope's deleted keys cannot be listed again, nor those of a run that stopped before
    its census), `ttl` (the caches), `codes_only` (the mirrors, whose receipts are codes
    only), or empty for a count.

  A mirror's receipt names no store (`[]`), as it shows no count.

- `owner_notices`: for a `namespace`, `namespace_list` or `speaker` erasure, one entry for
  each table or push source whose copies it reached, since the source's owner keeps the raw
  records in a system of its own (`raw_copy: "owner_managed"`): the source and its
  namespace, its `documents` reached, the `channel` that told the owner (`webhook`, `mail`
  or `none`), its `state` (`pending`, `enqueued`, `delivered` or `failed`) and a failure's
  `reason` ([owner-managed copies](../../architecture/source-governance.md#owner-managed-copies)).
  A webhook notice reads `enqueued` until a recovery pass settles it by its delivery, and
  `pending` while not every Loom server sends it yet.
- `owner_notices_cut`: the sources past the 1000 notices one erasure sends, whose owners
  were not told; 0 for none.
- The subject is the status's `org`, `scope_type` and `scope_value`; the times are its
  `completed_at`, `verified_at` and `storage_clear_at`.

A versioned document bucket keeps an erased original as a noncurrent version. In a
namespace scope the census counts those versions as `objects.noncurrent_versions` (the
first listing page per namespace that holds one, as for `objects.document_originals`)
unless a lifecycle rule expires every noncurrent version under the document prefix
(`NoncurrentVersionExpiration`). A namespace erasure on a versioned bucket without one
fails with a reason that says so; once an operator adds the rule (`loom doctor` names it
on its `document_bucket_lifecycle` line), the next recovery pass completes the erasure,
or `loom erasure-re-verify --id <id> --resume` does once recovery has stopped retrying it.
A store that answers `NotImplemented` to the versioning read reads as not versioned, and a
versioned one that answers it to the lifecycle read as having no rule. `MethodNotAllowed`,
which a gateway or bucket policy in front of a versioned bucket can answer, is a refused read.
Under a rule of n days the record's `gone_by` is n days after `completed_at`, counted to
the next midnight UTC, plus a day for the store to apply the expiry: at most n + 2 days.
The census reads the bucket's versioning and lifecycle and lists its versions, so the
document store's credential needs `s3:GetBucketVersioning`,
`s3:GetLifecycleConfiguration` and `s3:ListBucketVersions`; a refused read fails the
namespace erasure, which the recovery pass retries. The caches' `gone_by` is
`completed_at` plus 30 days, the longest an entry of a server cache that expires lives in
any server process, which is a refresh token's life. A process-wide memo of names or text
from rows or requests (a speaker's or an entity's name, a file's text, a column type a
live query answers with) answers from no entry older than that either, and the type
parser keeps no column type the live plane parsed, for a live query or for a
registration's value columns, whose Enum labels are a table's data. A cache or memo that
never expires holds no content, only ids, counts, flags, times, locks, settings, names
from the code, configuration an admin stored (a binding's stored spec, a registered
pattern or rule), single characters of a text, or the dashboard's own files, with one
exception the record does not bound: an indexing process keeps the text of up to 2,048
Python modules it read for re-exports, the least recently read leaving first, until it
restarts.

The receipt is Loom's count. Keep the answer: `erasure.status` serves the ledger row for 89
days after the request, and the `erasure.completed` audit row, which carries the census too,
is written after the completed row on a best-effort basis and kept for
`LOOM_RETENTION_AUDIT_LOG_DAYS`. When the requester got no answer (a saga the recovery
worker finished, one run detached, a call that timed out), read `erasure.status` within 89
days.

#### Sources left without a reader

A user erasure revokes the person's grants and retires no source. When that person was
the last reader of a collection, its sources keep syncing documents nobody can read, and
only a platform admin opens a collection that holds no grant. The status of a `user_id`
erasure therefore carries two fields that are no part of the receipt:

- `sources_without_reader`: the `namespace`, `name` and `kind` of each active source in a
  collection of the org on which, with its parents, no person, group, agent or everyone
  holds an active grant. A service account's grant does not count as a reader, a personal
  collection is never listed, and a restricted collection the caller is not shown
  elsewhere is left out. `[]` means none, and `null` means the list could not be read:
  read the status again.
- `sources_without_reader_truncated`: true when the list is not whole. Loom examines at
  most 1000 sources, in `(namespace, name)` order, and lists at most 100. An empty list
  with this flag says only that none of the sources examined is in such a collection.

The list is the org's state at the read, not a record of what one erasure removed: every
user erasure's status in the org shows the same list, whatever the saga's state, and a
source leaves it when a reader is granted or the source is removed. Loom retires nothing
here. An org admin erases the collection with a `namespace` erasure, or a platform admin
grants a reader. Other scopes answer `[]` and `false`, and a withheld mirror receipt keeps
both fields.

#### Memories a person wrote under their own account

A `user_id` erasure deletes the rows filed under the user id. A memory a person writes
with their own token is filed under another user id, usually `-`, with the person as its
`actor`, and the erasure keeps their name as its writer while the person, or a token they
made (as `memories_written_left` below counts it), wrote its first and its current
version. A memory another principal wrote first or revised after them belongs to that
principal: the erasure rewrites the person's versions of it to `<erased>` and leaves its
text ([the saga](#the-saga)). The erasure does not record which memories it left as the
person's: each read judges that again from the memory's versions. A memory it left as the
person's that another principal revises afterwards belongs to that principal from then on
and leaves `memories_written_left`, but the person's versions of it keep their name.
Nothing rewrites them on its own: only a run of `loom erasure-re-verify --completed-since`
with `--resume` after that revision, while the ledger still holds the saga (at most 90
days), counts and rewrites them, as it does what an erasure run by an older build left
([maintenance](../../operations/maintenance.md#erasure)). The answer of `erasure.request`
and the status of a `user_id` erasure carry two fields that say what is left, read at the
call:

- `memories_written_left`: the `namespace` and the number of `memories` of each namespace
  that holds a memory filed under another user id whose `actor`, lower-cased, is one of
  the user id's spellings (`human:<spelling>`, or `process:<spelling>` for a
  service-account token of that subject) or a token a spelling made (`process:sa:...`),
  directly or below a token of theirs, revoked or expired ones included, in namespace
  order. A memory written through a revoked token whose name a later token took is not
  counted: the token list keeps one row per name. A deleted memory counts: its row and its
  versions keep the text until an erasure deletes them. A namespace the caller is not
  shown elsewhere is left out. `[]` means none, and `null` means the count could not be
  read: read the status again.
- `memories_written_left_truncated`: true when more namespaces hold such memories than
  the 100 listed.

Other scopes answer `[]` and `false`. A `namespace` erasure of each namespace listed
removes these memories; deleting one leaves its text in its row and versions.
`loom erasure status` prints them on a `Not erased` line, and the dashboard in the
erasure's message and on the `Not erased` row of its **Details**.

#### Checking an erasure yourself

An operator who holds the org's SQL surface grant with `--namespaces '*'`, or `--all` ([SQL
surface](../../reference/sql-surface.md#access)), can re-count three of the census's keys,
`loom.memory`, `loom.memory_versions` and `loom.conversations`, and check the request ledger
(the fourth statement, below). Bind the erased id and the census time as parameters.
ClickHouse still writes the bound values into `system.query_log`, as it does for the
erasure's own statements (below), so run the check from `clickhouse-client` rather than
through `pg_clickhouse`, whose pushed-down text a Postgres statement log would keep as one
more copy:

```bash
read -r uid  # the erased id, typed at the prompt so it stays out of the shell history
clickhouse-client --param_org='<org>' --param_uid="$uid" --param_at='<verified_at>' \
  --multiquery --query "
SELECT count() FROM loom.sql_v1_memories WHERE org = {org:String}
  AND user_id = {uid:String} AND created_at <= {at:DateTime64(6, 'UTC')};
SELECT count() FROM loom.sql_v1_memory_history WHERE org = {org:String}
  AND user_id = {uid:String} AND created_at <= {at:DateTime64(6, 'UTC')};
SELECT count() FROM loom.sql_v1_conversations WHERE org = {org:String}
  AND user_id = {uid:String} AND ts <= {at:DateTime64(6, 'UTC')};
SELECT count() FROM loom.sql_v1_agent_events WHERE org = {org:String}
  AND user_id = {uid:String} AND ts <= {at:DateTime64(6, 'UTC')};"
```

The `org` filter keeps a grant that covers more than one org (`--all`) to the erasure's org.
Each statement still reads the grant's whole scope before it filters ([what a read
costs](../../reference/sql-surface.md#what-a-read-costs)), so on a large org or an `--all`
grant a statement can stop at the SQL user's caps (`LOOM_CH_ANALYSIS_MAX_ROWS_TO_READ`,
`_MAX_EXECUTION_S`) with an error instead of a count; raise them for the check. For a
namespace scope, pass `--param_ns='<namespace>'` and filter the first three on `namespace =
{ns:String}` instead of `user_id`; for a `namespace_list`, run that once per name in its
`scope_value`'s `namespaces`; the `sql_v1_agent_events` statement is for a user scope only,
since a namespace erasure keeps the namespace's request ledger rows. Each count is 0 after a
completed erasure, with these differences from the census: the views leave out restricted
namespaces, `sql_v1_memories` leaves out rejected and tombstoned rows and
`sql_v1_memory_history` rejected versions (it keeps tombstoned ones), and a summary
consolidated from the user's memories carries another `user_id`, which the census counts and
these queries do not. The request ledger count is a separate check outside the receipt: an
erasure scrubs a user's request ledger rows to `<erased>` rather than deleting them, and the
request ledger's view holds only its window
([`sql_v1_agent_events`](../../reference/sql-surface.md#sql_v1_agent_events)), so it
confirms the scrub only for rows inside it. Every other census key is Loom's count alone.

For a namespace erasure on a document bucket, `dev/check_erasure_bucket.py` checks the
bucket after the receipt's bound. With an admin token of the org in `LOOM_API_KEY` and the
server's document bucket settings in the environment, it reads the receipt through
`erasure.status`, lists every object version under each namespace prefix of the scope
(and in a replica bucket with `--replica-bucket <name>`), and prints the requested,
completed and measured times, the bound and the counts of current and earlier versions
left. An original a legal hold keeps stays: the script reads the scope's holds as the
census does, with the server's ClickHouse settings (and `LOOM_PG_DSN` under the Postgres
authority), counts each held original as `held_left` and fails none of its versions. It
exits 0 when none is left at or after the bound, 1 when one is, and 2 when it runs before
the bound or the receipt names none (a mirror's receipt read without a platform admin
token, or one whose saga a run of an older build ended):

```bash
LOOM_API_KEY=<admin token> python dev/check_erasure_bucket.py --org <org> --erasure-id <id>
```

What the receipt does not cover:

- backups, point-in-time recovery, WAL and standbys of either service;
- copies made outside Loom, such as a table built in an org's own Postgres from the
  [SQL surface](../../reference/sql-surface.md);
- an unrelated row written after the census, outside its erasure scope;
- for a user scope, document originals in the bucket and their earlier versions, which
  the census counts for a namespace scope only.

Consent checks fence delayed memory publishers and refuse removed values in later
snapshot restoration. See [memory consent](../../architecture/memory-consent.md) for
the matching rules and the rollout required to enforce them.

The erased id stays where the proof of erasure needs it: in the ledger row (until the
table's TTL drops it, 90 days after the request), in audit, in `loom.erasure_reversals`, and
in the deployment's own logs of the statements that named it (the ClickHouse mutation log;
`system.query_log` for a statement that wrote it; `system.text_log` for one that failed or,
where it takes Debug lines, for any statement; the ClickHouse server's log file at its
default trace level; and Postgres statement logs with `log_statement` or
`log_min_duration_statement` on). The bundled ClickHouse and the Helm chart's dev
ClickHouse keep `system.query_log` and `system.text_log` for 30 days, `system.text_log`
from Information up ([log retention](../../operations/deployment.md#log-retention)).

### The compaction pass

A lightweight delete masks its rows, and a part keeps the masked rows until it is rewritten;
a large, settled part is rarely picked for a merge. The `erasure_reclaim` worker rewrites
them, in both storage modes and on Loom Lite alike. A pass starts
`LOOM_ERASURE_COMPACTION_INTERVAL_HOURS` (24; 12 in the cell overlay) after the start of the
last one. It lists the tables with masked parts, and on each in turn, the fewest masked
bytes first, waits out any mutation running there, runs `ALTER TABLE … APPLY DELETED MASK`
and waits for it; the tables with a mutation running when the pass starts go last. A table
with no masked part when its turn comes gets no statement. A table whose mask fails or is
killed is left masked for the next pass, and the pass goes on to the next table. 90 minutes
into the pass it stops waiting: a table whose mask still runs is left masked, and so is each
table it has not masked yet, which gets its mask at once, behind any mutation running there,
to run after the pass. So a slow mask holds back no other table's rewrite past the pass. A
mask that runs on after the pass is not a failure. Neither is an earlier mask still running
when a table's turn comes, such as one a pass cut by a restart sent, which leaves the table
masked with no mask of its own, unless that mask was sent before the last pass started: it
has then not finished in an interval. A pass cut before the end of its tables starts again
ten minutes later from the tables still masked. On a cluster the pass reads every server's
parts and mutations, and a mask has finished once every server lists it finished: on a
self-hosted replicated cluster, every replica its Replicated database lists, whatever
`LOOM_CH_CLUSTER` names; elsewhere, every server `LOOM_CH_CLUSTER` lists, such as ClickHouse
Cloud's `default`. A server that does not answer, such as one restarting, is asked again
every five seconds; one that still does not answer 90 minutes into the pass leaves its table
masked, as a failed mask does, or fails the whole pass when the read is one the pass opens
with: the cluster, the masked tables and those with a mutation running.

Once it has gone through its tables, the pass stamps `storage_clear_at` on the receipt of
each erasure completed before it started whose rows have left every table the erasure's saga
deletes: a census table of its scope, or another table of one of its steps, such as a
transfer bundle's parts. A table holds none of them once the pass rewrote it, or, for a
table the pass left masked, once a mask created after the erasure completed has finished
there, such as the pass's own mask that ran on after it. Until the next pass, the worker
looks for such a mask every ten minutes on each table the pass left and stamps the receipts
it clears, while `system.mutations` still lists it: it keeps a table's last
`finished_mutations_to_keep` (100 by default) finished mutations. The process that ran the
pass keeps the tables in memory: after it restarts or hands over the workers' lease, the
receipts wait for the next pass, which counts a mask still listed. A mask that finished and
left the list between two looks clears nothing either, and its receipts wait for a later
pass. A stamp that fails is tried again at each look until one succeeds. The receipt of an
org that takes no work (suspended on its cell) waits too. A saga an older build may have
tombstoned (`purge` false) never gets one: its tombstones are live rows, which no rewrite
removes. A backup taken after the stamp holds none of the saga's rows; ClickHouse deletes
the parts the pass replaced after their `old_parts_lifetime` (8 minutes by default). The
pass also removes the rows the retired-version purge masked.

`loom.erasure.compaction_overdue_seconds` reports the seconds past the interval since the
start of the last pass in which no table's mask failed, and `LoomErasureCompactionBehind`
fires past two hours ([alerts](../../operations/alerts.md#loomerasurecompactionbehind)).
Until a pass has gone through its tables, the gauge counts from the worker's first look, so
a pass that never gets through, such as one whose listing a replica refuses, fires it too.

### Abandoned sagas

After 5 attempts the worker marks the request `failed` for good and writes an
`erasure.abandoned` audit row, with `reason`, `last_error` and `completed_steps`. The
steps an abandoned erasure lists and counts (`completed_steps` on that audit row,
`current_step` on `erasure.status`, `steps_completed_count` on `erasure.list`) are those
its last run ended with: a step that run opened again and did not finish is not among
them. A person must then escalate. An attempt that found a namespace's credit-retraction
claim held by another erasure's step is not counted; one that found it held by a credit
retraction is.
An attempt whose `memory.proven_query_by_actor` step waited for another writer's mutation
on the tables it deletes from is not counted either: that mutation ends without the saga.
With ClickHouse alone, an attempt whose `memory.refusals` drain met a write fence left to
expire is not counted either: that fence expires within one lease TTL, about 142 s at the
defaults, and the next run takes it over. The server log's
`erasure <id> failed at step memory.refusals (transient, will retry, attempt not counted)`
line names the fence and the seconds until it frees.
`loom erasure-re-verify` re-checks terminal sagas; `--resume` re-runs
failed ones from their checkpoint (`--skip-external` for a `namespace_list` saga whose
external step keeps failing). A user erasure abandoned at `document_people.scrub` has
not rewritten every name or passed its census: `--resume` runs the steps its fresh
count reopens (`documents.tombstone` for the documents that still name the user), then
the name rewrite, under the ClickHouse authority the removal from a
`loom authority migrate` pre-copy unless an earlier attempt ran it, the record of held
documents, and the census.
Under the Postgres authority it also runs each Postgres step the erasure's Postgres
ledger row does not record, and `idempotency.delete`, a user erasure's
`namespaces.forget_optout_adder` and a namespace erasure's `label_reached.erase`,
which mark nothing.
`--completed-since <ISO timestamp>` re-checks the completed
sagas verified since then instead of the failed ones: the erasures a previous build ran
during an upgrade, and any erasure whose census a read receipt landed after. With
`--resume` it deletes only their orphan row links, the read receipts that landed after
their census and the rows of the history of shared copies stamped before it
([maintenance](../../operations/maintenance.md#erasure)), and re-centres the clustered
document copies a previous build's erasure left
([clusters of the coded copy](../../architecture/clickhouse.md#clusters-of-the-coded-copy)). See
[troubleshooting](../../operations/troubleshooting.md).

At each pass the `erasure_recovery` worker reads the erasures of the last 89 days that are
`failed` or `in_progress`, by scope type, into `loom.erasure.sagas` (labels `scope_type`
and `state`) and the seconds since the oldest in-progress one's request into
`loom.erasure.saga_oldest_in_flight_seconds`. `LoomErasureBehind` fires for an erasure
that stays failed for 15 minutes, past the resume that clears a run which only waited on
other work, and for one in progress past a day
([alerts](../../operations/alerts.md#loomerasurebehind)).

### A mutation that keeps failing

ClickHouse retries a mutation that fails and keeps it queued. The step waiting on it
fails with `MutationFailed` in the saga's `failure_reason` after three polls in a row
report a failure, and the server log names the mutation and its reason. A poll that
reports a part out of memory (code 241, `MEMORY_LIMIT_EXCEEDED`) is left out of the
three: ClickHouse retries such a part once the server has room, so the step keeps
waiting. Polls that report any failure for 45 seconds in a row fail the step with
`MutationFailed` too. That is under any `erasure_recovery` pass deadline, so the worker
counts the attempt and goes on to the next saga. A step still waiting at
`LOOM_ERASURE_MUTATION_WAIT_S` fails with `MutationStillRunning`, and the server log
names the last failure reason. Each rerun of the saga finds a failing mutation still
queued, waits on it and fails again. While one on `loom.memory_usage_events` is queued,
every [credit retraction](../runs.md#taking-back-a-runs-credit) that is not a dry run
answers `503 BACKEND_UNAVAILABLE`, in every namespace. This read names the mutation and
its cause (`loom` is your `LOOM_CH_DATABASE`):

```sql
SELECT table, mutation_id, latest_fail_reason FROM system.mutations
WHERE database = 'loom' AND NOT is_done AND latest_fail_reason != ''
```

Fix the cause; ClickHouse's next retry finishes the mutation, and the saga's next run
finds nothing left to rewrite. `erasure_recovery` runs the saga again while it has
attempts left, and `loom erasure-re-verify --resume` resumes a saga marked `failed`.

Ending the mutation does not get past a cause left in place: the saga's next run submits
the same statement over the rows it has not rewritten, and a statement that fails on the
table's data fails the same way. Such a saga ends `failed` after its attempts, and a
person escalates, as for any [abandoned saga](#abandoned-sagas). `KILL MUTATION` is for
stopping a mutation that keeps every retraction refused while that is decided:

```sql
KILL MUTATION WHERE database = 'loom' AND table = '<table>' AND mutation_id = '<id>'
```

Resume the saga right after (`loom erasure-re-verify --resume` for one marked `failed`).
Until its next run claims them again, retractions in the namespaces it was rewriting are
unguarded: the failed step has released its claims, and with the mutation gone a
retraction no longer refuses. A retraction, in either form, can then cancel a label
whose compensation the killed mutation already rewrote, and the saga's rerun folds the
label and both compensations into the `<erased>` group at -1, which no retraction
reaches, so the extra cancellation stays.

### Operations

| Op                            | Role                                                    | Does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| ----------------------------- | ------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `erasure.request`             | writer (admin on the target)                            | Run the saga for one scope. `urgency` `normal` or `urgent`; `external`; `reference`, the request's ticket id. A `speaker` scope also takes the preview's `preview_sha256` and the removal request it answers, `report_id` ([below](#erasing-a-persons-words)). A `purge` field is accepted, unused and named in `ignored_args`.                                                                                                                                                                                   |
| `erasure.status`              | viewer                                                  | One request's state, current step, failure reason and census. A user's erasure answers only an org admin or platform admin of its org, and names the org's [sources left without a reader](#sources-left-without-a-reader). Not listed in the MCP toolsets.                                                                                                                                                                                                                                                       |
| `erasure.list`                | viewer                                                  | Recent requests (filter by `status`), with `steps_completed_count`, `reversals_count`, `residue_count`, `reference` and a speaker erasure's counts. `person_email` finds the speaker erasures of one person (admins; Loom matches the email's hash).                                                                                                                                                                                                                                                              |
| `erasure.export`              | admin (admin on the preview's namespaces for `speaker`) | A subject's data as JSON, a page at a time ([below](#exporting-what-loom-holds)): `memory`, `knowledge`, `conversations` (transcript turns and saved messages), `conversation_threads`, `agent_events`, `audit_log` and `read_receipts`, at most `section_limit` rows a section a page (default 10,000), the sections of text also at most `LOOM_ERASURE_EXPORT_CONVERSATION_MAX_BYTES` of it. A `speaker` scope exports what a preview found of one person; MCP refuses it. Includes tombstoned rows by default. |
| `erasure.speaker_preview`     | writer (admin on each namespace)                        | Where one person's words and items are across sources, the accounts matched and what could not be checked ([above](#a-persons-words-and-items-across-sources)). Changes nothing in the sources; writes its record, hashes only. Not served over MCP.                                                                                                                                                                                                                                                              |
| `erasure.suppressions_list`   | admin                                                   | The words speaker erasures keep out of a namespace's later syncs, one entry per erased person, with what each kept out ([below](#words-kept-out-after-erasures)). `person_email` lists one person's entry.                                                                                                                                                                                                                                                                                                        |
| `erasure.suppressions_remove` | admin                                                   | Remove one entry, `confirm` equal to its id: later syncs write that person's turns again. With `address`, let one document the entry keeps out whole back in at its next sync, `confirm` equal to the address. Not listed in the MCP toolsets.                                                                                                                                                                                                                                                                    |

`erasure.status` and `erasure.list` read a ledger row for 89 days, a session erasure's for
6; the table's TTL drops it at 90, a session erasure's at 7. `erasure.export` reads a user,
namespaces or a person from a preview, never one session. Field lists:
[operations reference](../../reference/operations.md#erasure).

#### Exporting what Loom holds

`erasure.export` answers one page. A first page holds every section of its scope, each
with at most `section_limit` rows, more only where rows tie on the section's sort key at
the page's end, and names in its `next` the call that reads the section's next page, or
null on its last. That call sends the same arguments and a `cursor`, and answers that
section alone; each row is in one page once. `conversations`, `items`, `derived_rows`,
`decisions` and `added_rows` also end a page once its text passes
`LOOM_ERASURE_EXPORT_CONVERSATION_MAX_BYTES`, the row that crosses it included. Every
page answers `as_of`, the first page's read: no row of `conversations`, `agent_events`,
`audit_log` or `read_receipts` stamped after it is in any page. Those sections read
stamped rows that are only ever added, so `as_of` cuts them where the first page stood.
The other sections (`memory`, `knowledge`, `conversation_threads` and a person's
sections) export each row as Loom holds it when its page is read, past the last row of
the page before: a memory's or a thread's head (under the Postgres memory authority the
head row alone, which keeps no earlier state), a chunk, a document's current text. Read
as of `as_of`, they would need a state the head no longer holds, and would serve a value
deleted or erased between pages; read now, such a row is not exported. A write never
moves a row's key, so each row held for the whole walk is exported once, and a row
written meanwhile past the position is exported too. Every section reads in its table's
sort key, and a page starts where the page before ended in it, so a walk reads each row
of its range about once: a namespace's rows, or for a `user_id` scope the org's.

A client walks the sections one after another, and sends with each continuation, as
`last_cursor`, the `cursor` of its call before. A continuation is refused 422
`page_expired` once `search_page_ttl_s` seconds (30 minutes by default) pass after the
newer of the pages that issued the two, and the export starts again from its first page:
a later section's cursor from the first page stays readable while the sections before it
are walked, and a walk left idle expires. A cursor issued to another caller, for other
arguments, or edited is refused 422 as not issued. Each page is authorized again before
its cursor is read, so a requester who lost the role is refused 403, and each page writes
its own `erasure.exported` audit row, a continuation's naming its section.

`read_receipts` holds the read receipts the requester may see, as
[`audit.reads`](../observability/audit.md) decides who sees which, kept within
`retention_read_receipts_days` before `as_of`: a namespace's receipts for a `namespace`
scope, those of each listed namespace for a `namespace_list`, those that name the user under
every spelling the directory ties to them for a `user_id`, and those that name the person
in the namespaces the preview searched for a `speaker` scope. A private receipt is in it
only for a platform admin, as codes and ids. A `speaker` export is described in
[exporting a person](../../architecture/speaker-erasure.md#exporting-a-person).

#### A namespace longer than 128 characters

No call can name a namespace whose name is longer than 128 characters in `namespace`,
`from_namespace`, `to_namespace` or `target_namespace`
([limits](../namespaces-and-sharing.md#limits)); an erasure names it in `scope_value`.
The table says who each erasure call answers for such a namespace. The org-wide view is
a platform admin's, or that of an org admin of the erasure's org
([who may request an erasure](#erasure)).

| Call                                                         | Who it answers                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `erasure.request`, scope `namespace` or `session`            | Any caller with auth off, a platform admin, and an org admin of that org from whom an org-wide read does not hide the namespace. One it hides from that admin (a restricted namespace it holds no grant and claim for, a repository its reach does not cover) answers 404. An admin of that namespace alone is refused.                                                                                                                                                             |
| `erasure.status` of a `namespace` or `session` erasure       | Any caller with auth off, a platform admin, and an org admin of that org from whom an org-wide read does not hide the namespace.                                                                                                                                                                                                                                                                                                                                                    |
| `erasure.status` of a `namespace_list` erasure that names it | As any list erasure ([what an org admin reaches](../../architecture/security.md#what-an-org-admin-reaches)): any caller with auth off, and a token of the erasure's org or of every org that carries no per-namespace roles and holds the org-wide view or a `*` namespaces claim that is not delegated, where an org-wide read hides no namespace of the list from it. A token that reads a list by the gate admitting it to each name is admitted to no namespace of that length. |
| `erasure.list`, a `namespace` erasure                        | Listed with its name to any caller with auth off, and to the org-wide view or a token with no per-namespace roles whose `*` namespaces claim is not delegated, where an org-wide read does not hide the namespace from that caller.                                                                                                                                                                                                                                                 |
| `erasure.list`, a `session` erasure                          | As the `namespace` erasure above, except that outside the org-wide view a token with the `*` claim sees only the session erasures it requested.                                                                                                                                                                                                                                                                                                                                     |
| `erasure.list`, a `namespace_list` erasure that names it     | Listed to any caller with auth off, and to the org-wide view from which an org-wide read hides no namespace of the list.                                                                                                                                                                                                                                                                                                                                                            |
| `erasure.export` of the namespace                            | Served with auth off, and refused to every token.                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `erasure.export` of a `namespace_list` that names it         | As any list export: served with auth off and to the org-wide view, without the namespaces an org-wide read hides from the caller.                                                                                                                                                                                                                                                                                                                                                   |

`erasure.status` answers every other caller as for an unknown id.

### Example

```python
from loom import Agent

async with Agent(org="acme", namespace="support", agent="privacy-desk") as admin:
    out = await admin.erasure.request_user_id("u-42", requester="dpo@acme.example")
    print(out["status"], out["residue_count"], out["verified_at"])
    if out["status"] != "completed":
        print(out["failure_reason"], out["residue"])
```

From a terminal, the SDK package's `loom erasure request` prints what the scope erases
and the org and server it goes to, asks for the word `erase` (or takes `--confirm erase`),
then prints what the erasure did and left, as `loom erasure status` does, and exits 1 when
it failed. Under `--json` it prints the server's answer alone on stdout and the rest on
stderr. `loom erasure export` follows every page of every section into one file only you
can read, refusing a path that exists, and prints the rows it wrote per section;
`loom erasure speaker export` does the same for the request a saved preview builds. Each
writes `FILE.partial` as the pages arrive and gives it its name once the last one is
written: a refused page, a page a server a release behind answered (a first page with no
`as_of`, or a continuation answered without the cursor), or an interrupt deletes the
partial file and exits 1 naming the page. The file is one JSON
object: the first page's fields, each section's rows in one array, and `counts`, the rows
written per section. `--json` prints `{path, bytes, sections}`. The dashboard's Export
data, and Export person data on a preview, write the same file page by page. MCP refuses
`erasure.export` with `scope_type` `speaker`: a person exports a person's words and items
from the preview they read, on the dashboard or with `loom erasure speaker export`. Its
`include_per_item` decides the per-item rows of its `derived_rows`, `decisions` and
`added_rows`: true, or none sent, serves those every item's list admits the caller to;
false or `"own"` serves none of them, the caller's own writes included.

```bash
loom erasure request --user-id u-42 --reference PRIV-4411 --confirm erase
loom erasure request --namespace bench-a --namespace bench-b
loom erasure export --user-id u-42 --out u-42.json
loom erasure speaker export --preview-file ana.json --out ana-export.json
```

The SDK's `request` and the CLI do not expose `external`; send it over HTTP:

```bash
curl -sX POST "$LOOM_BASE_URL/v1/erasure.request" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H "Content-Type: application/json" \
  -d '{"org":"acme","scope_type":"namespace_list",
       "scope_value":"[\"bench-a\",\"bench-b\"]",
       "requester":"ops@acme.example","external":false}'
```

### For contributors

A new table that can hold memory content needs a saga step and a census entry (one
`Substrate(...)` in `server/erasure/store/census.py` `_CENSUS`), or a line in
`STEP_ONLY_TABLES` with its reason; a unit test fails otherwise. The saga is
`server/erasure/app/saga.py` (`run_saga`), the backends `server/erasure/app/backends.py`,
the worker `server/erasure/workers/recovery.py`.

### A person's words and items across sources

A user or namespace erasure removes whole rows; it never removes one person's turns from
a transcript, a Slack thread or an issue's comments other people also wrote in.
`erasure.speaker_preview` lists where one person's words and items are: an admin names
the person by email (the most precise), Slack member id, an account in another source
(`upstream_ids`, `KIND:ID`: a code-host login such as `github:octo`, or the user id of a
GitHub, Linear or Notion account as `github:id:<number>`, `linear:<user id>` or
`notion:<user id>`, a Linear or Notion id being the UUID their APIs answer, in either
case and, for Notion, with or without dashes) or the name transcripts show, and Loom
answers, per namespace:

- each account it matched, with the step that found it: a Slack member id stored beside
  the person's email, or a Slack member id or user id held by a participant whose stored
  identity holds one of the emails' person keys (`email`), or found by the Slack lookup
  by email in each workspace (`slack_id`), or an account given (`supplied`; a code-host
  login is always given), and for a Slack member id the display names its turns show and
  its current name. A Slack member id found in one namespace is searched in every namespace of
  the preview, as the erasure built from it removes the person's turns by it in each; one
  that is another person's (a reused email) is left out with `left_out_slack_user_ids`: it
  matches no document, though a document that stores the email beside it still matches by
  the email. An erasure takes at most 20 Slack member ids and 20 other accounts, so a
  namespace whose ids would take the person past 20 of either is not searched and is
  answered in `unchecked_namespaces`.
  Preview those namespaces again: each one whose own ids fit is checked. The answer names
  no id of a namespace it did not search, so leaving out ids helps only with ids it shows
  from the others. A namespace still not checked on its own is previewed with the person's
  member ids or names instead of the email, which leaves out the documents that match only
  by the email. A code-host login is answered as the change history writes it (`Octo` for
  `octo` given);
- the documents with the person's turns, the GitHub issues and comments, Linear issues
  and comments and Notion blocks their user id keys among them, each with its match
  basis (`email`, `uid`, `slack_id`, or `name_only`, which can be another person of the
  same name), the person's role (`spoke`, `authored`, `commented`, or `participant`
  where no turn is theirs, such as a mail thread they only received), the names matched
  (`(unnamed)` for their passages that name no speaker, such as Notion blocks, and for
  their entry as an attendee or recipient listed by email alone), the turns, and whether
  it is deleted (still restorable) or on legal hold (`H-7`);
- what could not be checked, per source, and why: transcripts without attendee emails or
  participant lists, Meet exports that carry names only, a Slack workspace whose app may
  not read emails or did not answer, a Slack workspace whose member names could not be
  read, a GitHub, Linear or Notion source the request gives no user id of its kind for
  (an email does not find its items, and a name does not find a Notion source's items
  either; the hint names the id to give), a Linear source's projects and their documents,
  which name their authors by display name alone, and the
  documents that hold only the person's edits of passages others created, such as a
  Notion block another person created and the person last edited;
- in a repository namespace, the change-history rows the person's code-host login wrote
  (changes, review comments, issues and read-back rows), 1,000 listed and the rest
  counted; a repository whose history is read from another forge or from the git log
  names its authors otherwise, and is answered as not checked;
- one line per mirror of per-item sources (a Google Drive source shared per file, a
  source assigned to a worker with `access: mirrored`, or one switched to `namespace`
  while the copies it left in the mirror wait to be retired): a person erasure erases the
  person's words in those copies too, whether or not the requester can read the mirror,
  unless its request leaves the line, and removing the source or erasing the namespace
  removes them. The line names a switched source in `retiring`: its copies are being
  retired by the switch and need no action;
- names the person may appear under, with a count and a sample turn, never a bot's;
- titles that name the person, and the decisions that quote them, or name them without
  quoting them, and how many mentions by other speakers there are. Each decision is
  judged over its versions and pending proposals and listed once: among those that quote
  the person when its current version does, marked `scrub_only` when only an earlier
  version or a pending proposal does (the erasure keeps it), and among those that name
  them otherwise, marked `by_field` when a stored record or a pending proposal links the
  person as owner or decision maker. A decision recorded directly, by another writer than
  the decision extractor, is marked `kept` in either list: the erasure keeps it whatever
  it asks, and one whose current version quotes the person keeps that version as
  written, losing the person's words only from its earlier versions and pending
  proposals;
- the documents, memories and shadow rows built from the listed items (their recorded
  `derived_from` link or edge) that quote the person's words from those items, or only
  name them, each with its basis and path, 500 of each kind listed. Those the erasure
  reaches that are past the list, in namespaces the caller does not administer or
  behind a label the caller cannot read are counted in `derived_more`, and those outside
  its reach in `derived_outside_scope`. A row stored in a mirror, a row whose label
  carries per-item entries, or a row built from one of the person's copies behind a
  mirror line (a document's `derived_from` link, or a shadow row whose label carries the
  copy) is listed only when every item's permission list admits the caller;
  otherwise it is in none of these figures and counts only on its mirror line's
  `derived`, which a platform admin alone sees. A copy that ties the person by an email
  or an id counts as one of their items here (one that names them by a name alone does
  not, as another person may share it): an erasure that includes its mirror line erases
  the rows that quote the person's words from it, and one that leaves the line keeps them
  ([per-item rows](../../architecture/speaker-erasure.md#per-item-rows));
- the forms a text may name the person by: emails, ids, `@` handles and names, which the
  identifier search looks for elsewhere
  ([rows found by the identifier search](#rows-found-by-the-identifier-search)).

The preview changes nothing in the sources. It writes its record, which the erasure reads
by the answer's `preview_id`: the addresses, revisions and name, turn and quote-run hashes
of what it listed, the keys of the decisions it found and the hashes of the accounts it
found by a participant's stored identity, no text, kept 90 days. It also writes an audit
row that keeps the identifiers hashed. A preview by email answers 503 while the entity
hash key, which keys the emails for that identity lookup, cannot be loaded: preview again
once it loads. An admin of one namespace previews it; several namespaces, or every
namespace with meetings, chats or the person's change history (`namespaces: ["*"]`, the
first 500 by name, the rest in `unchecked_namespaces`), need an org admin. Over more such
namespaces in the admin's view than `erasure_preview_org_max_namespaces` (100,000 by
default), `["*"]` is refused 422 `preview_org_too_large`, naming and counting none:
preview named namespaces, 500 at a time, or ask a platform admin to raise the setting.
A namespace is answered in `unchecked_namespaces`, unsearched, when the call's 20-second
deadline passed before it, when it is past the first 500 of `["*"]`, when its chats store
more than 100 Slack member ids beside the person's emails, when more than 100 of its
accounts hold one of the person's emails (a shared address, such as a team mailbox:
preview it by the person's member ids, user ids or names without that email), when its
ids would take the person past the 20 Slack member ids or the 20 other accounts an
erasure takes, when more than 1,000 of its
documents wait for delivery to ClickHouse, or when its mirror is past the first 200 in
which the preview counts the copies of worker sources at namespace access; one whose
documents wait for delivery is checked when previewed again shortly.
A `selection` from an earlier answer leaves documents or names out (`[]` leaves a
document out); a document it does not name keeps every name matched in it, so a name
added since is selected wherever it matches. `earlier` and `earlier_revisions` make the
answer say what changed in the sources since. How matching, the bounds and the access rules work:
[speaker erasure](../../architecture/speaker-erasure.md).

**Every action on every surface.**

| Surface    | Preview a person's words and items                                                               |
| ---------- | ------------------------------------------------------------------------------------------------ |
| API        | `POST /v1/erasure.speaker_preview`                                                               |
| MCP        | not served: a person previews a person's words and items on the dashboard or the CLI             |
| Python     | `agent.erasure.speaker_preview(namespaces=[...], emails=[...])`                                  |
| TypeScript | `client.call("erasure.speaker_preview", ...)`                                                    |
| CLI        | `loom erasure speaker preview --namespace eng --email ana@acme.com --save ana.json`              |
| Dashboard  | Holds and erasures, Erasures, **Erase data**, then **A person's words and items across sources** |

The CLI prints what could not be checked first, then the accounts matched, then one line
per document ending with its `NS/ADDRESS`, name-only matches first, then the
change-history rows and the mirror lines; `--upstream-id KIND:ID` names an account in
another source; `--leave-out-slack-user-id ID` leaves out a member id found from the
email that is not this person's; `--skip-document NS/ADDRESS` leaves that
document out of the next preview, and `--save` writes the request and answer to a file
only its owner can read, which `--from-preview` reads back. `--unchecked-from FILE`
previews the next 500 namespaces a saved preview did not check, for the same person;
with `--save`, the new file lists the rest, so further previews reach every namespace
once.

#### Erasing a person's words

`erasure.request` with `scope_type` `speaker` erases what a preview answered: the person's
turns and participant entries in each selected document, the titles that name them
(`Meeting · <start> UTC`; Slack keeps its channel names), every older version of those
documents, deleted ones for good (they can no longer be restored), and the decisions whose
current version quotes them, in a document's current text or in an older version. A
decision it keeps (one only an earlier version or a pending proposal quotes, or one that
only names the person) has those earlier versions' texts and quotes scrubbed and its
pending proposals that quote or link the person deleted, with its names, status and
said time kept. Its owner and decision maker name the person too, by their quoted name or
by the person's keys, so a decision that names them only there is kept unless
`include_naming_decisions` is set, and the person's keys leave its owner and decision
maker, so no read resolves it to the person. A decision found only by its owner or
decision maker in a mirror the erasure includes or, for an org admin, in a namespace its
preview did not search loses the person's keys and is kept whatever
`include_naming_decisions` asks: the preview read no owner or decision maker there, so it
listed none of them
([decisions version by version](../../architecture/speaker-erasure.md#decisions-version-by-version)).
It also erases, with every version, the documents, memories and shadow rows built from
the person's items whose current text quotes the person's words from those items, or,
for one its writer deleted,
any version it still stores, and removes from the ones it keeps the earlier versions that
quote them; `include_naming_decisions` extends both to
the rows that only name the person. A derived row is judged against the person's words in
the items it records as its sources only, so a row built from other items, from an item
the request leaves out or only from the person's copies behind a mirror line the request
leaves is kept, and a row written again after its judgement is judged again on its new
text. The copies behind a mirror line the request includes count as the person's items:
a row that quotes their words there is erased. It also purges the older versions
of each other document in those namespaces that names the person by email, Slack member
id or account in an older version though its current text no longer does, such as one
edited at its source before the preview, which the preview does not list. Such a
document deleted at its source is removed for good and can no longer be restored, unless
its deleted text names the person by a name alone: that text stays and its older versions
go. A document you leave out is never touched, and an older version that names the person
by a name alone, which another person may share, is not followed. It takes the text out of
the change-history rows the person's code-host logins wrote (each keeps its number, files
and merge commit), with the decisions read back from those changes, and erases the
person's words in the copies of each mirror line it includes. It keeps the person's turns
out of every later sync, upload, turn backfill and move into those namespaces, and the
person's change-history comments out of every later change-history pass. It does not
remove the memories, documents or agent conversations the person wrote: a user erasure
does. Mentions of the person by other speakers stay.

Build the request from the preview, never by hand: the SDK's
`speaker_request_from_preview` and the dashboard send the preview's `preview_id`, the
namespaces checked, only the documents left out or with names deselected, and the
preview's `preview_sha256`, which the server checks against the preview's record. The
builders key the request by each account the preview matched (`upstream_ids`) and include
every mirror line (`mirrors`) unless told to leave it: `leave_mirrors=` in the SDK,
`--leave-mirror CODE` on the CLI, **Leave the copies** on the dashboard's confirmation. A
preview that matched nothing and was given no email, Slack member id or name names no one:
the builders refuse it before anything is sent, and the dashboard offers no **Continue**.
The body never grows with the person's documents, and no count of them refuses a request
or stops an erasure: the saga reads every list a page at a time. A previewed passage of
the person removed since the preview refuses nothing unless its words moved into another
author's turn: the receipt counts it as already removed when no stored version holds it,
and the erasure purges every version of its document when one still does. A passage of the
person that changed or moved, a line of an added row that changed, or a preview Loom no
longer confirms (more than 89 days old, or taken by an earlier release), answers
`PRECONDITION_FAILED` `preview_stale`, naming each changed document and added row: preview
again, which keeps your choices. A reply, or a change to
another author's message, comment or block, never refuses. The erasure also takes the
accounts its preview found by a participant's stored identity, whatever the request
names: to spare a Slack member id that is not the person's, preview again with it in
`left_out_slack_user_ids`. A GitHub, Linear or Notion user id found that way cannot be left
out: to spare one, preview again by the person's member ids, user ids or names instead of
the email. With the ids the request sends it takes at most 20 of each
kind, and more answer `VALIDATION_FAILED`
([speaker erasure](../../architecture/speaker-erasure.md#the-erasure)).
A request answers 503 `OVERLOADED`, reason `rollout_incomplete`, while a Loom server still
runs the release before, and erases nothing: try again in a minute. A request with no
`preview_id`, built by a dashboard tab loaded before an upgrade or an earlier CLI or SDK,
answers `preview_stale` too: reload the dashboard, or upgrade the CLI or SDK, then preview
again. A `preview_turns` key is ignored and named in `ignored_args`. The request answers
`in_progress`; follow it with `erasure.status`, which counts the documents rewritten,
turns removed, titles rewritten and kept, decisions deleted, the kept decisions it
removed the person from (`decisions_person_removed`), documents found after the
preview, name-only documents not erased and deleted documents purged, and, once the
erasure has judged its derived rows, those erased and scrubbed by kind (`derived_erased`,
`derived_scrubbed`) and those left outside its reach (`derived_outside_scope`);
`erasure.list` answers the same three counts. A row stored in a mirror or whose label
carries per-item entries, and a decision stored in an included mirror, is erased the
same way but counted only on its mirror line, whose `derived` figure a platform admin
alone reads in `mirror_lines`. A held derived
document is erased at its hold's release and counted then, in namespaces you
administer, where `held_derived` lists those still waiting; one its writer revised
during the hold loses only the revisions up to the one judged, and is not counted. Its
receipt adds the
documents whose current text no longer held the person while an older version did
(`copies_purged`, every version purged), listed or found by an older version, the listed
ones no stored version held any more (`already_removed`) and those the
request left out (`left_out`); the change-history rows written without their text
(`code_rows_stripped`); each account matched, as its hash with its kind and step
(`matched_ids`); one line per mirror, `include` or `leave`, with the person's documents
erased there for a platform admin only (`mirror_lines`: each rewritten, removed, or
purged of every version that named the person below a head that no longer does); the
source kinds whose upstream system keeps its own original (`upstream_holders`); the copies
Loom holds no record of, which no erasure reaches (`held_outside`: a table source owner's
raw copy, answers the chat app posted, Ask AI conversations a browser keeps, results
callers kept); and two fixed sentences: what the erasure leaves inside a message, comment
or block the source credits to another author, the code-host and tracker kinds named as
"edits by others not checked" (`unattributed`), the same on every receipt, and what it
covered, worded for the kind of view its requester confirmed it from, a namespace admin's,
an org admin's or a platform admin's, the same on every receipt of that kind whoever reads
it, with how rows found by the identifier search join an erasure (`scope_sentence`). Every
preview carries `derived_line`, and so does every receipt with the derived counts, with
`held_sentence`: the same words for every person
([derived rows](../../architecture/speaker-erasure.md#derived-rows)).

A legal hold wins: a held document keeps the person's turns, searchable, until the hold
is released, and the release erases them, a copy in an included mirror too;
`waiting_on_holds` counts its turns. Decisions
are not held: those that quote the person go at once, even from a held document.

**Answer one person's erasure request.**

1. Preview the person by email in each namespace that may hold them (an org admin can
   preview every namespace), and save it: `loom erasure speaker preview --namespace eng
--email ana@acme.com --save ana.json`.
2. Read what could not be checked. Preview the namespaces left unchecked with
   `--unchecked-from ana.json --save ana-2.json`, and erase each file. For transcripts
   without a participant list, preview again with the names the person appears under
   (`--from-preview ana.json --speaker-name "Ana R."`): only a name finds them there.
3. Run the identifier search the preview prints and add the file it writes
   (`--from-preview ana.json --add-rows rows.json --save ana.json`). Leave out the
   documents that are another person of the same name and the added rows that are not
   about them (`--skip-document NS/ADDRESS` or `NS/MEMORY_ID`), and decide which titles
   to keep (`--keep-title`).
4. Erase with the request's ticket id, never the person's name or email, as the
   reference: `loom erasure speaker erase --preview-file ana.json --reference PRIV-4411
--confirm erase`. The file, which holds the identifiers in clear, is deleted once the
   erasure started.
5. Follow it with `loom erasure status ID`. Its record is the receipt: the counts, the
   documents a hold keeps, the namespaces it reached and the decisions and derived
   records it found outside the namespaces this erasure could reach. It records each of
   them, counted in `outside_left`, except a decision found there by its key alone, which
   only `decisions_outside_scope` counts. An org-wide admin's confirmation erases the
   recorded ones, or a later preview of the person by an admin of their namespace, which
   lists them; those left by an erasure that named the person by upstream ids alone are
   listed only by a preview that matches one of those ids in a namespace it searches. It
   ends with `user_erasure_sentence`, what a user erasure erases, which no person erasure
   does. Find it later by email: `loom erasure list --email ana@acme.com`.
6. For a request that covers all of a Loom user's personal data, once every erasure of
   the person's words has completed and the person has been answered, an org admin also
   erases the user id (`scope_type` `user_id`): the memories, documents and agent
   conversations filed under it, the requests they filed and the read receipts and ledger
   rows naming them; what the person wrote under their own account stays
   ([memories a person wrote under their own account](#memories-a-person-wrote-under-their-own-account)).

Backups and snapshots kept outside Loom still hold the documents the erasure purged. Each
purge leaves a `knowledge.document.purged` audit row naming the document by
`address_sha256`, the sha256 of its address, with `purge_cause` and `pass_id`, the
erasure id; a row with `older_versions: true` purged the versions below a head that
stays. Read them with `audit.list` naming each namespace, `event_type` set to
`knowledge.document.purged`, and match the addresses you hold by their sha256. The
documents of an included mirror line live only in the mirror, so the namespace's rows do
not name them: a platform admin adds `mirror_purges: true`, which answers the mirror's
purge rows under the namespace with `mirror: true`
([reading the trail](../observability/audit.md#reading-the-trail)).

In the dashboard, **Erase data**, **One user id, across the org** shows the receipt's
user-erasure sentence, as `erasure.list` serves it in `user_erasure_sentence`, in its
words and its confirmation, and the message that a person's erasure started offers no
user erasure. A completed user erasure's **Details** offers **Also erase their words and
items across sources…**, with the user id filled in when it is an email. A speaker
erasure's **Details** offers **Preview again** beside the name-only documents it did not
erase: the page opens with the erasure's namespaces, and the identifiers are typed again, since the record holds
only their hashes. An org admin can preview again from any erasure. A namespace admin can
only from an erasure of the namespace they are on: the record tells them to switch to its
namespace, or, for an erasure of several namespaces, that an org admin can preview them
again.

**Started from a removal request.** A participant who asked to remove their words with
`knowledge.reports.request_removal`
([asking to remove](../knowledge.md#asking-to-remove-a-meeting-a-thread-a-page-or-your-words))
is answered by a speaker erasure that names the request: `report_id` on
`erasure.request`, `report_id=` on `request_speaker_from_preview`, `--report ID` on
`loom erasure speaker erase`. The request reads taken until the erasure completes with
nothing waiting on a legal hold, then resolved, and the participant reads that their
words are being removed, then that they were, never why it waits. A resolved or dismissed
request, or one in another namespace, is refused with `reason` `report_not_open`. In the
dashboard, the request's **Preview their words and items in NAMESPACE** opens this page with the
requester's email filled in, and the erasure it starts names the request. An erasure
started without one is recorded on the request with **Done by an erasure of their words
and items in NAMESPACE…**. Once the erasure resolves it, the participant's line ends: "Copies
a legal hold keeps in the namespaces this erasure covered are removed when the hold is
released."

A `document` exclusion rule's note that names the person is retitled as its document is.

**Meet exports of a mirrored Drive source.** A Google Drive source shared per file keeps
its files in the namespace's mirror, for the people each file is shared with. A speaker
preview names the source and does not search it, and a speaker erasure leaves those
copies, which carry names only; later syncs drop the person's turns. Erasing the
namespace, which covers its mirrors, removes the copies.

**Copies of a mirrored worker source.** A source assigned to a worker with `access:
mirrored` keeps its copies in the namespace's mirror too, for the readers each copy's
access list names. The preview names it and does not search it, and a speaker erasure
changes neither its copies nor the worker's later uploads, which carry no turns to match.
Removing the source, or erasing the namespace, removes its copies
([access lists on worker uploads](../../architecture/access-lists.md#a-persons-erasure)).

| Surface    | Erase a person's words                                                                                    |
| ---------- | --------------------------------------------------------------------------------------------------------- |
| API        | `POST /v1/erasure.request` with `scope_type` `speaker`                                                    |
| MCP        | none: a person erases on the dashboard or the CLI                                                         |
| Python     | `agent.erasure.request_speaker_from_preview({"request": ..., "answer": ...}, requester=...)`              |
| TypeScript | `client.call("erasure.request", ...)`                                                                     |
| CLI        | `loom erasure speaker erase --preview-file ana.json --confirm erase`                                      |
| Dashboard  | Holds and erasures, Erasures, **Erase data**, **A person's words and items across sources**, **Continue** |

How the steps, suppression, holds and recovery work:
[speaker erasure](../../architecture/speaker-erasure.md#the-erasure).

**Announced changes.** In a later minor release, not the one that first carries this notice,
the request is built around the preview's `preview_id`, so that release refuses the request an
earlier release's SDK or CLI sends, or one built by hand. The upgrade notes list every change:
[the speaker erasure request](../../operations/upgrades.md#the-speaker-erasure-request).

#### Rows found by the identifier search

The preview finds the person in the sources it reads and in the rows built from their
items. A text that names them anywhere else, such as a wiki page, an uploaded note or a
memory an agent wrote, is found by searching for their forms: the CLI prints the search
after the preview under "Search for rows this preview cannot find:", and the dashboard's
**Copy search commands** copies it (where the browser refuses the clipboard, the script is
shown selected). The script runs `loom call knowledge.grep` and `loom call memory.list`
for each form over every namespace you list, reads every page, and appends each answer to
`rows.json` ([the identifier search](../../guides/identifier-search.md)).

Add that file unchanged: `loom erasure speaker preview --from-preview ana.json --add-rows
rows.json`, or **Add rows found by search** on the preview. Loom reads each document and
memory again and lists it with the lines that name the person now, and what an erasure
does with it:

- erased whole, every author's text, with every version; a synced document is also kept
  out of later syncs while it holds the person's identifiers or names;
- the person's own item in a namespace the preview did not search: only their units
  removed;
- a repository's document: its current text kept, since its repository writes it again,
  and every version below it purged; edit the file, then follow up from the erasure's
  **Preview again** within 89 days, or later with `--from-preview` from a preview file
  kept with `loom erasure speaker erase --keep-preview`;
- left: covered by the preview's own selection, matched by a name only, or in a namespace
  this request may not erase.

A key you cannot read and one that does not exist both answer "not found, or not readable
by you", and so does a labelled row (one written from reads of other namespaces), which an
erasure reaches through the sources it was derived from; a row whose current text names
the person on no line is not added. A file that holds no search answer, or a value that is
neither a `knowledge.grep` nor a `memory.list` answer, is refused with the same words in
the CLI and the dashboard. Leave a row out with `--skip-document NS/ADDRESS` or
`NS/MEMORY_ID` as its line ends (a token that names no added row is refused, nothing
saved), or its checkbox on the tab. Leaving out a row the erasure leaves anyway changes
nothing, so the tab shows no checkbox on one; a row covered by the preview's selection
goes or stays with its document: the token leaves that document out of the selection too
(an `--all-namespaces` preview, whose answer alone shows which namespaces it searches,
runs again to do so), and on the tab you leave the document out in the preview's own list.
An org-wide admin's erasure also erases added rows in namespaces the preview did not
search that the admin administers; the receipt names them, and a confirmation by a caller
who may not erase one of those namespaces is refused. Where the admin grant of such a
namespace could not be read, the preview labels its row `not_erased_outside` and its
`degraded` notes say a grant went unread, and a confirmation answers 503 `grants_unread`,
retryable, rather than a refusal: send it again. The list of added rows shows only the
rows you read: a row in a namespace you do not read, a copy withheld from every read and a
row carrying a removal you do not hold are left out, as each is answered as not found when
sent, and the receipt names none in a namespace you do not read or carrying a removal you
do not hold. A key or a row whose grant could not be read is answered or left out the same
way, and the answer's `degraded` notes say so; the CLI prints them and the dashboard shows
them beside the rows: send the call again. **Preview again** on the tab lists the
preview's rows again, so it carries such a row once its grant reads; `--from-preview`
carries only the rows its file lists and repeats the file's note: add the search's file
again with `--add-rows`. Each line is shown as `knowledge.get` serves it: a line inside a
passage the original file hid is erased with the row but not shown. A row changed since
the preview refuses the erasure `preview_stale`, naming it, and so does, unnamed, a row
the erasure would change that the list leaves out for you, such as one another admin added
that carries a removal you do not hold: preview again, and your own preview lists only
rows you read. A namespace a row needs a keep-out entry in counts toward
`erasure_keep_out_max_entries`. An erasure stops with `preview_stale` before it erases
anything when a row it would change was added to its preview, or changed there, after the
confirmation.

The receipt lists each added row you can read with its outcome, in the same words in the
CLI and the dashboard, and the source that holds a synced one upstream, counts those
erased by kind, and names the repository documents to follow up. It lists 500 rows at
most and counts every one: both print how many are not listed. A row whose grant could
not be read is counted but not listed, and the receipt's note says so in the CLI and the
dashboard. A completed person erasure's **Details** offers **Preview again** beside its
added rows, within 89 days of its request: the preview carries the erasure's added rows
and the rows it left out, 20 pages a call until all are carried, and names none in a
namespace you do not read. How the rows
are recorded and erased: [rows added from the identifier
search](../../architecture/speaker-erasure.md#rows-added-from-the-identifier-search).

#### Words kept out after erasures

A speaker erasure leaves one entry in each namespace it erased: it keeps the person's
turns out of that namespace's later syncs and uploads. `erasure.suppressions_list` lists
a namespace's entries, newest first, to its admins. An entry names the person by counts
only ("a person (1 email, 1 name)"), never an identifier; its id, its erasure, the day it
was written, the reference and the erasure's requester tell two apart. The requester is
shown only to a caller who may read that erasure, not while what decides that cannot be
read, and not once its record is past 90 days. Each entry counts, from the namespace's
`speaker.suppressed` audit rows, the turns it kept out and the documents they were in,
each document once at its largest drop, and how many of the person's change-history rows
it wrote without their text: each merged change or issue once, and each review comment,
in a GitHub repository the namespace indexes. Drops in a mirrored Drive source's copies
are not counted. An entry holds the identifiers its erasure's request names; a person
erasure writes no upstream account, synced document or form into it, so its
upstream-account and comment counts read 0. `person_email` lists only the entry of the
person with that email, matched by the email's hash. An entry that keeps documents out
whole (synced documents its erasure deleted as added rows) counts those Loom does not
store, as "2 documents kept out whole" (`documents_held_out`); a document stored again
once its source's version held none of the person's identifiers is not counted, and a
copy in the namespace's mirror is counted while the entry holds it, whether or not the
mirror stores it again. A document stored again that a label hides from you is counted,
as **Check a link** finds nothing at its address. A count that cannot be read within
`erasure_held_out_read_s` (5 s by default) is left out (`documents_held_out` null,
`degraded` naming `held_out_unread`): the entries are listed, and the dashboard and the
CLI say the documents kept out whole were not counted. An entry written in a namespace
its erasure's preview did not search (`limited_to_added_rows`) keeps the person out only
of the documents added from that namespace, and says so on its own line (`limited_line`).
A page holds up to 200 entries, and `next_cursor` reads the next: the CLI's last line is
the command for the next page, with its `--cursor`, and the dashboard has **Load more**.

Removing an entry (`erasure.suppressions_remove`, with `confirm` equal to the entry id)
lets later syncs write that person's turns again: a meeting or thread that Zoom, Google
Drive or Slack still has comes back with them when it is synced again, and so does a new
upload. Documents already rewritten stay as they are: Loom keeps no copy of the turns it
removed. A document on legal hold that waits for the erasure is still erased when the
hold is released. A namespace keeps at most `erasure_keep_out_max_entries` entries
(10,000 by default, from 1,000 to 50,000); an erasure past that answers
`suppressions_full`, naming the namespace and the setting, and removing entries no longer
needed, or a platform admin raising the setting, makes room. A value above 10,000 is
accepted once every live replica runs the release that reads it. Every sync of the
namespace, of any source kind, reads every active entry, and so do the change history of
a GitHub repository it indexes, a transcript upload and a meeting or chat moved into it:
a value below a namespace's entries stops those writes until entries are removed or the
value is raised. A source worker's put, a move and an upload of another document check
only the entries that erased the document at their address, and the direct write ops
(`knowledge.upsert`, `knowledge.add`, `knowledge.bulk_add`, `knowledge.update_metadata`)
apply no keep-out.

**Remove an entry.**

1. Find the person's entry by email: `loom erasure suppressions list --namespace eng
--email ana@acme.com`, or **Find by email** under **Words kept out after erasures**.
2. Check its erasure and date: the erasure id opens that erasure's record, and the
   reference is the request's ticket id.
3. Remove it: `loom erasure suppressions remove sx_41a2c9e0b7d1 --namespace eng --confirm
sx_41a2c9e0b7d1`, or **Remove…** and type the entry id. The audit log records the
   removal.

**Let one document back in.** An entry keeps a synced document its erasure deleted
whole out of later syncs while the source's version still holds the person's
identifiers or names, and Loom stores it again by itself once they are gone. To store it
sooner, as its source then has it, remove only its address from the entry
(`erasure.suppressions_remove` with `address`, a link or a stored address): the entry
keeps the person's turns and its other documents out, and the document is stored at its
next sync unless another erasure's entry also keeps it out. The link is resolved as
**Check a link** resolves it, and `confirm` is the address, never the entry id. Each
refusal answers 422 and removes nothing:

| `reason`               | When                                                                                                  |
| ---------------------- | ----------------------------------------------------------------------------------------------------- |
| `confirm_is_entry_id`  | `confirm` is the entry id                                                                             |
| `confirm_required`     | `confirm` is not the address                                                                          |
| `link_not_recognised`  | the link names no document you are shown, in Check a link's words                                     |
| `link_ambiguous`       | the link names more than one address (two copies of one page, say), each listed in `addresses`        |
| `address_not_kept_out` | the entry does not keep that address out                                                              |
| `address_keeps_units`  | the entry keeps only the person's words out of that document; removing the whole entry lets them back |

Resolving the link reads what **Check a link** reads, so when one of those reads fails,
or more entries hold the link's addresses than `erasure_keep_out_max_entries`, the
request answers 503 `BACKEND_UNAVAILABLE` and removes nothing.

A limited entry left keeping out no document and no item of the person's ends with the
address. The audit row records the entry id and the hash of the address, never the
address or the link. A server a release behind does not know `address`: it refuses the
address as the confirmation (`CONFIRM_REQUIRED`) and removes nothing, and the dashboard,
the CLI and the Python SDK say "This server cannot remove one document yet; nothing was
removed." Resending there with the entry id as `confirm` would remove the whole entry.

1. Find the entry, or check the link under **Check a link** on a source's **Coverage**:
   each entry that keeps a document out whole has **Let a document back in…** beside it,
   with the address filled in.
2. Read what letting it back does and the other entries that hold it, then type the
   address: **Let a document back in…** on the entry under **Words kept out after
   erasures** asks for the link and checks it first, or `loom erasure suppressions remove
sx_41a2c9e0b7d1 --namespace eng --address <link>` prints the same words and asks for
   the address.

| Surface    | List the words kept out                                         | Remove an entry                                                               | Let one document back in                                                                            |
| ---------- | --------------------------------------------------------------- | ----------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| API        | `POST /v1/erasure.suppressions_list`                            | `POST /v1/erasure.suppressions_remove`                                        | `POST /v1/erasure.suppressions_remove` with `address`                                               |
| MCP        | `loom_op`                                                       | not listed: a namespace admin removes it on the dashboard or the CLI          | not listed                                                                                          |
| Python     | `agent.erasure.suppressions_list(namespace="eng")`              | `agent.erasure.suppressions_remove(namespace="eng", entry_id=ID, confirm=ID)` | `agent.erasure.suppressions_remove(namespace="eng", entry_id=ID, confirm=ADDRESS, address=ADDRESS)` |
| TypeScript | `client.call("erasure.suppressions_list", ...)`                 | `client.call("erasure.suppressions_remove", ...)`                             | `client.call("erasure.suppressions_remove", ...)`                                                   |
| CLI        | `loom erasure suppressions list --namespace eng`                | `loom erasure suppressions remove ID --namespace eng --confirm ID`            | `loom erasure suppressions remove ID --namespace eng --address LINK`                                |
| Dashboard  | Holds and erasures, Erasures, **Words kept out after erasures** | **Remove…** on the entry                                                      | **Let a document back in…** on the entry, or beside it in **Check a link**                          |

A speaker erasure's **Details** links to the panel (**Words kept out**) when the erasure
reached the selected namespace. How an entry is read and removed: [speaker erasure](../../architecture/speaker-erasure.md#words-kept-out).

## Checking whether a document was deleted

Every document deleted for privacy, by its source's retention, after deletion at its
store, by an exclusion rule, a Slack channel change, the opt-out reaction or an erasure,
leaves one `knowledge.document.removed` audit row, and its purge a
`knowledge.document.purged` row. A removal a legal hold defers leaves
`knowledge.document.deferred` instead. Each names the document by the sha256 of its
address (`address_sha256`), with the cause and the pass id, and the first and last add
the item type, the item time (a meeting's start) and the source's name. Each also names
how the removal was decided (`mechanism`: `retention`, `lookup` for a deletion at the
store, `rule`, `scope_change`, `opt_out`, `erasure`, `revocation`) and the reader profile
digest when the source has one. A source's retirement of a document its store no longer
lists adds the same to its `knowledge.delete` row: `listing` with the listing's item count
and digest (`listing_count`, `listing_digest`), or `lookup`, `feed`, `scope_change`,
`privacy_exclusion`, `source_removed` or `revocation`. No row holds a title, an address or
an upstream id, so the trail outlives the document without keeping what was removed.

A purge of only the versions below a kept document's head, which a speaker erasure and
the attribution opt-out run after their rewrite, adds `older_versions: true` to its
`knowledge.document.purged` row. The document check reads such a row as "Older versions of
it were deleted for good by an erasure", and the Events tab a pass of them as "Older
versions purged from 3 documents by an erasure". A row of the attribution opt-out reads
the same without the key, since the opt-out never purges a whole document; any other row
without it reads as a document deleted for good.

`audit.list` with `document` answers the rows about one document: a namespace admin names
the namespace and gives the document's address, or a Google Drive or Slack link to it.
The server matches each form the value can take (as typed, without its query, a Docs or
Drive link's `/edit` and `/view` forms, a Slack permalink's thread and channel day in
each workspace the namespace's Slack sources read) against the rows' address hashes, and
against the clear addresses of person deletes, moves, restores and source retirements. A
delete by a person, a move, an exclusion from a source and its letting back in, a restore,
the delete a released hold lets run and an erasure that waited for a hold are found the
same way. The answer's `document_sha256s` names the hashes the rows were matched on (null
on a read without `document`), so a client tells which list of an exclusion row names the
document: one call may exclude one document and let another back in. **Check a document**
in the dashboard's audit log and the SDK's `loom audit document` print the newest of them
as one sentence, then each row, newest first. A sentence about a restorable delete ends
with the day its 89-day restore window closes ("restorable until 2027-03-02"), or "no
longer restorable" once it has:

```text
$ loom audit document https://drive.google.com/file/d/1AbC/view?usp=sharing --namespace legal
Deleted for good by the source's retention on 2026-12-03 14:12 UTC, pass p_9f2c41d07a3e.
  2026-12-03 14:12 UTC · Purged · worker:knowledge-document-purge · retention passed · document · 2026-11-04 15:00 UTC
  2026-12-02 02:00 UTC · Deleted for good · worker:knowledge-source-sync · retention passed · document · 2026-11-04 15:00 UTC
```

The command exits 0 when it found a row, 1 when it found none ("No deletion recorded for
this document."), and 2 on an empty value or when the server refused the call. A server a
release behind ignores the field, names it in `ignored_args` and answers every row: the
Python and TypeScript SDKs raise `NotAppliedError` on that page, and both clients say
"This server can't check documents yet." and print no sentence.

A Zoom link cannot be matched. A recording source stores a transcript at its meeting
instance's API address, which no share or join link holds, and the log keeps no meeting
id. A recording source's transcripts are checked by meeting day instead: `audit.list` with
`document_source` and `document_day` (a UTC day, YYYY-MM-DD) answers the rows of each
transcript of that source whose meeting started that day and that was removed or
deferred, at most 100 transcripts, with their purge and release rows. The clients print
one sentence per transcript, headed by its meeting time
(`loom audit document --source board-calls --day 2026-11-04 --namespace legal`, or
**Meeting date** in the dashboard's dialog). A transcript excluded with a restorable copy
leaves no removal row; Source details lists it under **Excluded** with its title.

## Legal holds

A legal hold keeps a namespace's documents from being deleted or moved while a matter is
open. It names a source, whose documents it covers by their `source:<name>` tag, a
repository's document set, or single documents by address. A source synced into the
namespace's mirror is held there too: the hold keeps its copies in the mirror, and its
coverage answers `mirrored: true` on that target, since nobody's read counts them. A
`repository` target names a repository by its `repo:<id>` tag, its id or its git remote,
and covers every document the code ingest pass keeps for it in the namespace
(`repo-doc:<id>:<path>`); `place` refuses one with no document there as
`unknown_repository`. A document target, an `if_removed` one and a removed one may also be
a Google Drive or Slack link to a stored document: the hold stores and answers the
document's address, and a link that names no live document, nor one deleted within the
89-day restore window, is refused as `unknown_document`. While a hold covers a document, `knowledge.delete`,
`knowledge.bulk_delete`, `knowledge.move` and `knowledge.source.exclude` answer 423
`LEGAL_HOLD`, and so does a write that would drop its `source:<name>` tag. The document
stays searchable. How it is built, and why a hold refuses a table TTL:
[legal holds](../../architecture/legal-holds.md). An operator leaves
`LOOM_RETENTION_DOCUMENTS_DAYS` and `LOOM_RETENTION_CHUNKS_DAYS` unset while holds are in
use: `place` refuses them, but nothing stops them being set after a hold is placed, and
their table TTL would delete documents the hold keeps.

A namespace admin places a hold once every server runs a release whose deletions and
erasures all skip held documents. Until then `place` answers 503 `OVERLOADED`,
`detail.reason` `holds_not_ready`, and `knowledge.legal_hold.list` reads `placement`
`rolling_out`; a server of a release that cannot place holds answers 409
`PRECONDITION_FAILED`, `detail.reason` `holds_not_in_release`, and `not_in_release`. A
hold on a mirrored source or a repository waits until every server keeps those too: until
then `place`, and `update` adding one, answer 503 `OVERLOADED`, `detail.reason`
`rollout_incomplete`, and a dry run answers at once.

| Op                             | Does                                                                                                                                                                               |
| ------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `knowledge.legal_hold.place`   | Place a hold with a `reason` (the matter) and `targets`. `dry_run` answers its coverage and writes nothing.                                                                        |
| `knowledge.legal_hold.update`  | Add or remove targets, or rewrite the matter. `dry_run` answers what the change lets run (`would_run`).                                                                            |
| `knowledge.legal_hold.release` | End the hold. `dry_run` answers `would_run`; a second release answers `released: false`.                                                                                           |
| `knowledge.legal_hold.list`    | The namespace's holds with their coverage, `include_released` for the released ones; `namespaces: ["*"]` for every namespace (an org admin).                                       |
| `knowledge.legal_hold.get`     | One hold by `hold_id` (`H-7`); `documents: true` pages the documents it covers, `waiting_only` those whose deletion or erasure waits, `if_removed` those removing targets lets go. |

Every op needs the admin role on the hold's namespace. A hold's id is `H-<number>`, and
numbers restart in each namespace, so a hold is addressed by its namespace and id. A
titled document's `title` in a hold's answers reads `masked` where a
[field class](../../architecture/sharing.md#field-classes) of the namespace is hidden
from the request, and its address is always answered.

**On each surface.** MCP lists `place`, `list` and `get`, and hides `update` and
`release`: a release lets deferred deletions run, and a person decides that.

| Surface    | Place, list, read                                                                   | Change, release                                    |
| ---------- | ----------------------------------------------------------------------------------- | -------------------------------------------------- |
| API        | `POST /v1/knowledge.legal_hold.<op>`                                                | the same                                           |
| MCP        | `loom_op`                                                                           | none: a person changes or releases a hold          |
| Python     | `agent.client.knowledge.legal_hold_place(...)`, `legal_hold_list`, `legal_hold_get` | `legal_hold_update`, `legal_hold_release`          |
| TypeScript | `client.call("knowledge.legal_hold.place", ...)`                                    | `client.call("knowledge.legal_hold.release", ...)` |
| CLI        | `loom holds place`, `loom holds list`, `loom holds show`                            | `loom holds update`, `loom holds release`          |
| Dashboard  | Admin, Holds and erasures, Legal holds                                              | the hold's panel, **Release…**                     |

**What waits on a hold.** A background deletion that meets a held document (a sync's
retirement of a document gone from its store, in the namespace or its mirror, a removed
source's documents, an assigned source's retired copies, a repository document whose file
left the tree, a privacy purge) leaves it live and waits on the hold. A hold's
`deferred_deletions` counts what waits by cause, and a source's counts those of its
documents; `get` with `waiting_only` lists the documents, each with its `deferred_cause`
and `also_held_by`, the other holds that keep it. The retired-version purge, the
old-tombstone purge and the original-blob GC leave a held namespace's rows too. A release
or a removed target lets them run: `would_run.deferred_deletions` counts them,
`still_held` counts those another hold keeps. Within 15 minutes the
`knowledge_source_governance` worker starts running them by their cause, up to 1,000 a
namespace every 30 seconds: a retirement deletes a document still as its source wrote it,
restorable for 89 days, and leaves one a person rewrote during the hold; a cause with no
rule to run it keeps waiting
([the release leg](../../architecture/legal-holds.md#the-release-leg)).

**Confirming a change.** When something waits on the hold, a dry run of `update` or
`release` answers `would_run.preview_sha256`, and the change applies only with `confirm`
set to the hold id and `preview_sha256` set to that hash. Without them it answers
`CONFIRM_REQUIRED`; when what would run changed since the preview, it answers 409
`PRECONDITION_FAILED`, `detail.reason` `preview_stale`, and the caller previews again. When
nothing waits, the change applies at once.

**Listing every namespace.** `list` with `namespaces: ["*"]` leaves out restricted
namespaces and collections the caller is not a member of, and answers `partial: true`
when it did.

**Who sees it.** `knowledge.get`, `knowledge.list`, `knowledge.source.list` and
`knowledge.source.inspect` answer `on_hold` and `hold_ids` (and a source's
`documents_on_hold`) to a namespace admin only, and on no read narrowed to an audience. A
writer's refused delete says a namespace admin preserves the document, and nothing more.

```bash
loom holds list --namespace legal
loom holds list --all-namespaces
loom holds show H-7 --namespace legal --documents
loom holds show H-7 --namespace legal --waiting
loom holds release H-7 --namespace legal --dry-run
```

**Erasures.** An erasure, of a namespace or of a user, skips every document a hold
covers and completes; its census leaves out what the holds keep. A person's entity rows
are the exception: a user or speaker erasure deletes the mention links a held document
asserts to the person's entity records with the rest
([entity identity](../../architecture/entity-identity.md#erasure)). `erasure.request`,
`erasure.status` and `erasure.list` answer a namespace admin `held_skipped`, the documents
it skipped, and `waiting_on_holds`, per hold the documents not erased yet (`hold_id: null`
once their hold is released and the release leg has not erased them yet);
`holds_partial: true` says the scope reaches namespaces whose holds the caller may not
read, and that both count only the others. A namespace erasure counts there too a
document of another namespace, labelled with an erased name or carrying a removal of one,
that a hold of that namespace covers, and takes it once the hold is released: the versions
it would have taken, never a version written during the hold. A labelled document is kept
by every hold of the namespace it is stored under a label for, and counts under that
namespace ([labels](../../architecture/labels.md#erasure)). A hold's `waiting_erasures`
names the erasures waiting on it, each by its id and the reference its waiting rows carry,
and a document's `waiting_erasure` in `get` is that reference, or the erasure's id when
the rows carry none; a release's `would_run.erasures` names those it lets finish.
Once no hold keeps a document, the `knowledge_source_governance` worker runs the rest of
its erasure for it within 15 minutes, and the erasure's `waiting_on_holds` empties. Until
it has, `knowledge.move` answers `erased` for the document unless a hold refuses the call
first (423), and for one that would take its address from another namespace. While a hold
may still be skipped by an older server during an upgrade, an `erasure.request`
whose scope holds a held document answers 503 `OVERLOADED`; a hold Loom cannot read
answers 503 `HOLDS_UNREADABLE`, with nothing recorded. A namespace erasure leaves an
original no document names in a held namespace until the first original-blob GC after the
last hold is released; a user erasure erases the user's own
([erasures and legal holds](../../architecture/legal-holds.md#erasures-and-legal-holds)).

**Removing a namespace.** A namespace with an active hold is not removed:
`namespace.delete`, `collection.delete` and `code.repo.remove` answer 423 `LEGAL_HOLD`
naming the holds. A hold placed while `code.repo.remove` runs keeps the namespace and its
held documents (`namespace_under_legal_hold: true`); `tracker.source.remove` retires the
other namespaces and names the held ones in `namespaces_under_legal_hold`.

A hold outlives its namespace's erasure; see
[erasure and a hold](../../architecture/legal-holds.md#erasure-and-a-hold).

## Prune what is never read

`loom memory prune` lists the memories of a namespace to consider removing, each with its
reason, the last day it was served and what it was written from, and changes nothing. It
reads `memory.clean_up` (viewer), which holds three groups:

| Group        | Listed when                                                                                                                              |
| ------------ | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `misleading` | Runs reported it as misleading at least twice, and more often than used, since its text last changed.                                    |
| `unused`     | It was served on 10 or more of the last 90 days to agents that report what they use, and no run ever reported it as used or as evidence. |
| `not_served` | It was written more than 90 days ago and no agent was served it for 90 days.                                                             |

Only active and conflicted memories are listed. A memory that is pinned, locked,
verified for its current text, of sensitivity `high`, or of type `episodic` or `profile`
is never listed, nor is a definition of the whole namespace, and one with file rules
only under `misleading`. For `not_served`, a memory was served when any `memory` [read
receipt](../../architecture/read-receipts.md#kinds) names its key: a search, recall or
read of it, a lesson beside a code answer, a decision a pull request block, a code read
or a run lists, a version, event or row its history, timeline, related or inspection
read lists, and a close row a write's conflict check showed. Each put the memory in
front of an agent, so it was read. `unused` counts only the days a recall served it to a
run that reports what it used. A dashboard read does not count as served. A token
narrowed to one user lists and counts that user's memories alone, those among the first
1,000 memories of the namespace's group: in a larger group some of that user's memories
are not listed. What a memory was written from (`source_ref`) is the text its writer
sent, so the op is a content read: it takes `audience`, and for an audience it lists only
the memories of no one user. A row names `source_class` when its memory was copied from
outside Loom or names no class, so over MCP its `source_ref` is fenced
([provenance](../provenance.md)).

Several agents, users or sessions can hold a memory under the same key. A run reports the
key, so a use of one of these memories keeps all of them out of `unused`, while a day the
key was served counts for the newest of them the reader could read. `misleading` counts the
usage events the deployment still keeps ([the usage ledger](#the-usage-ledger)); a use a
run reported at any time keeps a memory out of `unused`, unless `memory.move` has since
given it another key.

`unused` and `not_served` need 90 days of
[read receipts](../../architecture/read-receipts.md). Before that they are empty, and
`receipts_since` is the day the org's reads are kept since. The report of a group is kept
for 10 minutes; each page reads its memories again, so one that was expired, rewritten or
pinned since is gone from it.

```bash
loom memory prune --namespace team
loom memory prune --namespace team --group misleading --apply
loom memory prune --namespace team --group unused --demote --apply
```

With `--apply` the command prints up to 50 memories of one group and expires those, each
only while it is still at the version printed. An expired memory leaves search and recall
at once. The expiry sweep then removes it, and for 14 days `memory.restore` brings it back.
`--demote` halves the confidence instead. A namespace with a retention window removes
memories by age and takes `--demote` only: `may_expire` is false there and `why_not` says
why.

In the dashboard, the [Clean up tab](../dashboard.md#clean-up) of Memories lists the same
groups and expires the selected memories or lowers their confidence.

A script does the same with `memory.apply`: send each row's `memory_key` and
`version_text` in `target.rows` under the row's `agent`, `user_id` and `session_id`.

### Automatic clean-up

An admin can have Loom expire misleading memories on its own, once a day. The setting is
the namespace's `clean_up_auto`:

| Value                   | What the pass expires                                           |
| ----------------------- | --------------------------------------------------------------- |
| `''` (the default)      | nothing                                                         |
| `misleading`            | memories of the `misleading` group                              |
| `misleading_and_unused` | those first, then memories of the `unused` group, in one budget |

```bash
loom namespace set team clean_up_auto=misleading --apply
```

In the dashboard it is **Clean up automatically** in the namespace's settings, on the
**General** tab.

The pass (`memory_clean_up`, every `LOOM_MEMORY_CLEAN_UP_INTERVAL_S` seconds, a day by
default) expires at most 50 memories in a UTC day in each namespace. A pass takes up to 500
namespaces and stops early when too little time is left before its deadline to take
another; when any are left, the next pass goes on from there
`LOOM_MEMORY_CLEAN_UP_BEHIND_INTERVAL_S` seconds later (300 by default). Of the memories the
report lists it takes only those a machine captured: source class `extracted`, `observed` or
`derived`, with no expiry of their own. A memory a person wrote or changed is left alone.
It takes no memory twice: the version it writes carries the tag `clean-up:taken`, which only
the server sets, so a memory you bring back stays. Consolidation leaves such a memory out
too. A copy of it does not carry the tag.

The audit row comes first. A `memory.auto_supersede` record with the reason
`clean_up_misleading` or `clean_up_unused` names every memory of the turn with the report's
words in `detail`, and nothing expires when that row cannot be written. A memory that changes
between the record and its expiry, or whose expiry cannot be written, is left as it is, and
later passes leave it alone while the record is under 30 days old. The actor is
`worker:memory_clean_up`.

An expired memory leaves search and recall at once. Until the expiry sweep deletes it,
`memory.statuses` and `memory.list` answer `expired: true` for it, and `memory.touch` with
`clear_expiry: true` brings it back; after that `memory.restore` does, for 14 days. **Undo**
in the Review queue's
[Auto-resolved tab](./conflicts-and-refusal.md#the-auto-resolved-tab) picks the right one.
`memory.list` with `deleted_only: true` lists the deleted memories and the expired ones
together, newest first. For a caller who holds the role `memory.restore` needs on the
namespace, a deleted entry carries `restore_refused: true` when a deletion or an erasure
refused its whole text (a [content refusal](#delete-is-not-erase)): the memory a deletion
removed is one, and so is any other deleted one of its user with the same text.
`memory.restore` refuses it. An entry without the field says nothing. The list looks up text,
and only as a whole: a deleted memory whose text respells a refused one or holds it inside
other text, and one whose value is not text, carry no mark, and `memory.restore` decides for
them. A `high` memory and one whose value is longer than the 2,048 bytes the list reads of it
are not looked up either, and a read narrowed to one user, a session or an audience gets no
mark. When the caller's role or the refusal policy could not be read, or not within 200 ms,
no entry is marked and `degraded` names `memory.list: restore_refusals_unread`.

A namespace that removes memories by age, by its own `retention_days`, its org's default or
`LOOM_RETENTION_MEMORY_DAYS`, cannot turn the clean-up on: `namespace.register` answers 422
`RETENTION_APPLIES`. Where a retention is set later, the pass leaves the namespace alone and
counts it as `skipped_retention`. A restricted namespace is read only on a deployment that
serves restricted namespaces, and each turn there is audited. The pass waits until every
live server runs `377_private_notes_gate.sql`, since an older build can drop the tag.

### Memories nobody reads

`memory.health` (viewer) reports how many live rows nobody has read. A row is
`silent` when it has no recall credit and no served read in the last
`silent_after_days` (default 30, from 1 to 3650). `silent_share` is `silent` divided
by `live`. `silent_older` counts the silent rows older than that window.
`recalled_ever` and `used_ever` are separate: a reported use does not clear `silent`.
`top_recalled` lists up to `top_k` keys (default 10) with the most recall credit. It
does not list the silent keys.

From a terminal, `loom memory health --namespace <ns>` prints the report, with
`--window-days <n>` for `silent_after_days`, and `--json` prints the whole answer.

A namespace whose rows had never been served answered `live` 9,
`recalled_ever` 0, `used_ever` 0, `silent` 9, `silent_older` 0, `silent_share` 1.0
and `top_recalled` `[]`.

Name the candidates with `memory.list`. Each entry has `recall_count`. A row at 0
has no recall credit. A served read that did not grant recall credit is not on that
field; the health count is the one that includes it. Which reads count is in
[cost and usage](../observability/cost-and-usage.md).

Remove a row with `memory.delete`. To keep the text but lower its rank after a
deadline, set `ttl_seconds` and `on_expire` `demote` on `memory.set`, or change only
the expiry with `memory.touch`. The sweep and the three endings are in
[writer-set expiry](#writer-set-expiry). A fact that should leave search on a date,
while a key read still returns it, uses `valid_to`. See
[short-lived facts](./writing.md#short-lived-facts).

`memory.outcome` (`outcome` `used`, `positive` or `negative`) and `run.complete`
`memories_used` record that a run used a row. That updates `used_ever` once the
totals catch up. It does not take the row out of `silent`.

## Limits

- **Not a compliance guarantee.** The saga, census and audit hashes are engineering
  primitives; whether they meet an obligation is your call.
- **An erasure is slow.** Each step waits for a mutation; budget minutes on a large scope.
  The TypeScript and Python SDKs wait up to 300 seconds for the first answer unless the
  caller set a timeout; poll `erasure.status` after that.
- **Writes the erasure may reach wait for it.** Until it completes or is abandoned, a
  memory write to an erased namespace answers a retryable 503; during a user erasure, so
  does every memory write in the org ([memory consent](../../architecture/memory-consent.md)).
- **There is no `org` scope.** Erase an org's namespaces with `namespace_list`.
- **Table TTLs cannot be restored from.** Use writer-set expiry with `on_expire` when an
  end of life should be reversible.
- **Backups are outside the saga**; see
  [backup and recovery](../../operations/backup-and-recovery.md).
- **The analytics export bucket is outside the saga.** Its files hold hashed org, namespace
  and agent names and usage counts, never memory content; see
  [hashed names](../../operations/analytics-export.md#hashed-names).

## Related

- [History and provenance](./history-and-provenance.md): `memory.history`, `memory.redact`.
- [Writing memory](./writing.md): `ttl_seconds`, `valid_to`, `on_expire` on a write.
- [Runs](../runs.md): `retain` on `run.complete`.
