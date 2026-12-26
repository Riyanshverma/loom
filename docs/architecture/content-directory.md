# Content directory

Under the Postgres authority, a deployment with content shards keeps documents in ClickHouse
databases apart from the cell's own service. The content directory maps each content
namespace to the shards that hold it, and each shard to the service that serves it. It lives
in the cell's Postgres; `server/core/content_directory.py` is its only writer, and
`server/core/content_placement.py` reads the shards' side.

ClickHouse-only and Loom Lite have no content shards: they read and write nothing here.
Every path that reaches the directory runs only under the Postgres authority. The server
registers no creation hook: no namespace gets a directory row until a deployment's switch to
content shards registers the hook below.

## The tables

| Table                     | Key                | Holds                                                                                                                                      |
| ------------------------- | ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `loom.content_namespaces` | `(org, namespace)` | the namespace's numeric `ns_id`, its shard entries, its state, its generation, its writer-bucket count and a version raised by every write |
| `loom.content_orgs`       | `(org)`            | the org's numeric `org_id`, which every shard key leads with                                                                               |
| `loom.content_shards`     | `(org, shard)`     | a shard's kind, warehouse, database, state and target size; a dedicated shard's one org, `''` for a pooled one                             |
| `loom.content_warehouses` | `(warehouse)`      | the warehouse's members: each one's endpoint, whether it takes the inserts, whether it is the spare, and its warm start time               |

A content shard is a database in a warehouse. A warehouse holds pooled shards or one org's
dedicated shards, never both, and each of its shards has a database of its own.
`register_warehouse` registers a warehouse with one member, which takes the inserts;
`register_shard` registers a shard and refuses a dedicated shard without its org, a pooled
shard with one, an unregistered warehouse, a warehouse whose shards are of the other kind or
of another org, and a database the warehouse already holds.

A directory row's `shard` is a list of entries, each a range of writer buckets and the shard
that holds them. A new namespace has one entry covering its one bucket. A document key's
bucket is its range of the 64-bit key space, so doubling the count splits each range in two.
`check_ranges` refuses entries that do not cover the buckets once, in order, or a count past
16 on one shard or 64 spread over shards; `set_state` checks a move's target with it.

A row's `state` is `active`, `moving` (its `target` holds the move's entries, in `shard`'s
form), `restoring` or `dropping`; `target` is empty in every state but `moving`. A move's
target names shards the namespace may use: never another org's dedicated shard or a closed
one. A row changes only with its namespace's placement: creation, a move, a split, a change
of writer buckets, a drop or a restore. A write batch never changes it.

## Ids

`org_id` and `ns_id` are 64-bit and unique in the fleet. The cell's number,
`LOOM_CELL_NUMBER` (unique among the fleet's cells), fills the bits above the low 48, and the
cell's Postgres sequence (`loom.content_org_ids`, `loom.content_ns_ids`) the low 48. A
sequence never goes back, so a cell never issues an id twice, and no two cells issue the same
one. An org moved to another cell keeps its ids. A cell behind a router (`LOOM_CELL` set)
issues no id while its number is 0, the default, since two cells left at 0 would issue the
same ids.

A shard's `placement` rows outlive the directory rows that named them: a deleted org's rows,
and the row a namespace leaves on a shard it moved away from, stay as `dropped` rows with
their names cleared. `place` refuses an id that the chosen shard's `placement` already holds,
whatever its state, and so does a namespace erasure's fresh id (`renumber`), so a sequence
rewound by a Postgres restore cannot issue an id again.

## Placement at creation

A namespace is created by a registration (`pg_registry.put`), by a first write into an
unregistered name (`pg_registry.autoregister`) or as a document source's mirror
(`pg_knowledge_mirrors.write`). Each calls the creation hooks of
`server/core/namespace_creation.py` in its own transaction. With content shards the hook is
`content_placement.place_on_creation`, which calls `place`:

1. It draws `ns_id`, and `org_id` for an org with none.
2. It picks the shard: the org's dedicated shard if it has one, else a pooled shard. The
   choice by free capacity reads the shards' metering rows; while no shard has any, it takes
   the first registered. It never picks another org's dedicated shard, and a placement or a
   move that names one raises `ShardRefused`.
3. It refuses ids the shard's `placement` already holds.
4. It inserts the directory row, `active` at generation 1, and a released row in
   `loom.leases` for each writer bucket, `content-writer:<org_id>:<ns_id>:<bucket>`: an
   empty holder, a random nonce, a token from `loom.lease_tokens` and an expiry already
   past. A writer's take reads it (`ROW_STATE`) and replaces it (`ROW_TAKEOVER`) with no
   holder to wait out. A creation raises no cache generation: no process caches a name that
   has no row, and an org's creations do not queue on its generation row, as a first write
   that registers a name moves none. A registration that rolls back leaves no row. Once the
   transaction commits, the hook inserts each new namespace's `placement` row on its shard.
   A `placement` row that fails to go in is logged; the namespace's writer inserts it before
   its first batch, and a read finds the namespace empty meanwhile.

Step 3 reads the chosen shard inside the creating transaction, while the registry row's lock
is held. So a creation needs that shard to answer: while it does not, a registration, a
first write into a new name and a new mirror answer 503 and write nothing, as any read or
write of the namespace's documents would. This is intended: the check is what keeps a
rewound sequence from issuing a held id in the window before the reconcile advances the
sequences.

## The shards' `placement` rows

Each shard holds `placement(org_id, ns_id, generation, state, cell, org, namespace)`, a
ReplacingMergeTree by `generation`, one row per namespace it serves or served. `cell` names
the cell whose Postgres holds the namespace's directory row and writer leases; `org` and
`namespace` let a reconcile rebuild a lost directory row. Its states are `active`,
`draining` (a move's source after the flip), `restoring`, `dropping` and `dropped`. The
shard schema is `schemas/content_migrations/`, applied to each shard's database against that
database's own `_migrations` ledger (`server/core/schema/content_migrate.py`).

A reader checks its directory entry against the shard's row (`content_placement.verdict`):

- `active` at the entry's generation or below: read.
- `draining`, `dropped`, or a generation above the entry's: moved. The reader drops its
  org's cached entries, reads the directory again and retries once. A second moved answers
  503 `BACKEND_UNAVAILABLE` with `reason: "namespace_moved"`, never an empty answer.
- `dropping`: a namespace erasure is under way and that id is left out whatever generation
  the reader holds. The reader reads the directory again once, and answers from the fresh id
  the erasure gave the name, or empty.
- `restoring`: left out of the read and named in `coverage`.
- No row at generation 1: the namespace was never written, and answers empty. No row past
  it raises `NamespaceNotPlaced`, which only a bug causes.

A namespace erasure inserts its `dropping` row one generation above the `active` one, so a
writer's idempotent `active` re-insert at the old generation never outranks it.
`content_placement.ADMITS` is the guard a writer's head insert carries: it passes only while
the namespace's row is `active` at the writer's generation. Every `placement` statement
sends `ch.decision_settings()` and reads under sequential consistency.

A move's or a restore's target shard is checked first (`check_target_shard`): it refuses a
target whose `placement` holds the namespace's ids under another org or another cell, or as
an id-only `dropped` row other than the one the same namespace left on moving away, whose
`cell` names this cell.

## Reads

`resolve(org, namespaces)` answers the rows of the token's org only, for namespaces the
caller reads. A name with neither a registry nor a mirror row was never created and answers
empty. A created name with no directory row raises `NamespaceNotPlaced`. A `restoring` or
`dropping` namespace is left out and named in the read's `coverage` block (`partial`,
reason `namespace_unavailable`), to a caller that reads it: its rows on the shard may be
masked or partly copied back. No answer, error or coverage entry names a shard, a database
or an id.

A writer reads its row from Postgres, not the cache, at a lease take and at a moved answer
(`read_for_write`). It refuses a `dropping` namespace with 409 `ERASURE_RUNNING` and a
`restoring` one with 503 `BACKEND_UNAVAILABLE` (`reason: "namespace_restoring"`).

A failed directory read refuses the request: under the Postgres authority nothing falls back
to the cell's own document tables.

## The cache

Each process caches the rows it found, per org, and the shard and warehouse rows whole, kept
as the grant cache keeps its rows ([storage authority](storage-authority.md)):

- A web process hears a change of an org's `content_directory` generation, or of the
  registry's `content_registry` generation on org `''`, on its listen session and drops what
  it read. A notice can be lost: it is sent best effort, and never by a process that dies at
  its commit. So the process still reads the generation itself once
  `acl_watermark_max_stale_seconds` passed since it last found it current.
- A process with no listener, the workers child or the CLI, reads the org's generation
  itself at most every `acl_watermark_poll_seconds`.
- Past `acl_watermark_max_stale_seconds` with no good read, nothing cached is served and
  each call reads Postgres.
- When a call names a namespace the cache lacks, the read covers every name the call names,
  and when the org's generation moved, its rows replace the cached ones.
- A name with no row is not cached: each call that names it reads Postgres, and finds a
  namespace created since at once.

A shard's statements go to its database on the member its warehouse's row marks as
inserting (`content_directory.route`), through a `ContentShardClient` that keeps Loom's
statement settings, guards, query tags and quota key. A change of the warehouse's row is
heard within the same fence, and the next statement goes to the member it names.

The directory reads load the control cell's Postgres by the cache's misses: a read per org
whose generation moved, per namespace a process has not found yet, per call that names a
name with no row, per poll of a process with no listener, and per org in use every
`acl_watermark_max_stale_seconds` in a process with one. A write batch adds none.

## Org deletion and the census

The four tables hold no memory content and are in `PG_NO_MEMORY_CONTENT`. Org deletion
keeps `content_namespaces`, `content_orgs` and `content_shards` (`PG_ORG_KEPT`): their
rows name the org's rows on its content shards, which outlive them otherwise. The released
lease rows of a namespace's old `ns_id` are deleted once its rows on the shards are gone
(`forget_leases`). The in-use check of a new name does not read `content_namespaces`: a
namespace erasure gives the name a fresh `ns_id` (`renumber`), so a later owner reads none
of the earlier id's documents. An instance export leaves the directory behind; the target
places each namespace the import creates. An instance absorb leaves it behind too, but
copies the source's namespaces without directory rows, so whatever switches content shards
on must place them or refuse the absorb.

The fault gate's `content` profile runs the directory's cases: a reader whose cached row is
a generation behind, a directory read cut mid-request, two orgs from two cells on one pooled
shard, and a rewound sequence ([failure and recovery](failure-and-recovery.md)).
