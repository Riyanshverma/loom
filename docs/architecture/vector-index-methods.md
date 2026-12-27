# Vector index methods

A vector search method is chosen per vector class and scope: the class is the kind of
vectors (`documents`, `memory`, ...), the scope a part of one namespace's vectors of that
class. This page covers the classes, the methods each serves, the state rows that hold a
choice, the status `knowledge.vector_search_status` answers, and what
`knowledge.vector_search_set` checks, weighs and writes. The code is
`server/core/vectors/index/` (classes, methods and the budget) and
`server/knowledge/app/vector_search_option.py` (the two ops). How a graph is stored, built
and searched is in [ClickHouse](clickhouse.md#vector-storage); the operator's view is
[document vector search](../features/document-vector-search.md).

## Vector classes

Every vector column belongs to one vector class, the unit a vector search method is
chosen for, or is excluded with the reason no method applies to it
(`server/core/vectors/index/classes.py`; `tests/unit/test_vector_classes.py` fails on a
float-array column of `schemas/schema.sql` the map does not name, the state of an
aggregate function included):

| Class           | Columns                                                                                                                                                                        |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `documents`     | `chunks.embedding`, `chunk_ivf.embedding` (its coded copy)                                                                                                                     |
| `memory`        | `memory_embeddings.embedding` and `.memory_key_embedding`, `memory_chunks.embedding`                                                                                           |
| `code`          | `code_chunks.embedding` (and the table of each `LOOM_CODE_VECTOR_TABLES` label), `code_chunks_prefix.embedding`, `code_summaries.embedding`, `code_answers.question_embedding` |
| `conversations` | `conversation_embeddings.embedding`, `session_summaries.summary_embedding`                                                                                                     |
| `entities`      | `entity_vectors.entity_embedding`, `entity_summaries.summary_embedding`                                                                                                        |
| `tracker`       | `qa_item_embeddings.embedding`                                                                                                                                                 |
| `other`         | `categories.embedding`, `query_nodes.embedding`                                                                                                                                |

Excluded: the graph tables `chunk_vectors`, `memory_vectors` and each class's
`<class>_hnsw`, and their staging tables (copies of a class's column), `embedding_cache`
(provider embeddings kept by text, which no search ranks), `vector_centroids.centroid`
(the means of a clustered copy's vectors, read whole into the process to route a query),
`knowledge_catalog_index.embedding` (catalogue card lines, compared whole),
`events.embedding` (the request telemetry stream, whose rows record that a call ran; no
writer fills the column and no search ranks it), and lists of scores or confidences that
are not vectors (`search_trace_log.returned_scores`, `code_search_trace.returned_scores`,
`discussion_turns.turn_confidence`, `events.scores`).

## Methods

| Method        | Reads                                                                                   | Served for     |
| ------------- | --------------------------------------------------------------------------------------- | -------------- |
| `exact`       | every vector at full precision                                                          | every class    |
| `codes_first` | the Quantized codes of every vector, then the best candidates at full precision         | every class    |
| `hnsw`        | candidates from a graph loaded in ClickHouse memory, ranked at full precision           | every class    |
| `ivf`         | the clusters of the coded copy nearest the query, codes first, ranked at full precision | documents only |

A request may also name `brute_force`, the class's scan: `codes_first`, or `exact` for a
class whose tables carry no codec. A set answers the method it resolved to in `applied`
(`field` `method`, `requested` `brute_force`, `served` the scan). `default` clears a
scope's override: its row then holds the word `default`, and the scope follows the class
default, a later change of it included. A method a class does not serve is refused
(`method_unavailable`), and so is `hnsw` on an agent's conversations scope: one build
fills every agent's partition of the namespace's graph, and none fills one agent's alone,
so the graph is set on the whole namespace and an agent's scope takes a scan.

Each class has a default method, the live platform setting
`LOOM_VECTOR_METHOD_DEFAULT_<CLASS>`: `hnsw` for documents and `codes_first` for every
other class, which reads a table whose column carries no codec (`code_chunks_prefix`,
`query_nodes`, or every table of an install without the codec) exactly. A setting admits
only the methods its class serves. No build begins for a scope whose row does not name
`hnsw` or `ivf`. A document search ranks a namespace with no `method` row by the documents
default, and `hnsw` or `ivf` there by the class's scan
([a search through the index](clickhouse.md#a-search-through-the-index)). A memory
search and a write's conflict check candidate read rank a scope with no memory `method`
row by the memory default, and `hnsw` there by the class's scan ([vector methods of memory
scopes](memory-architecture.md#vector-methods-of-memory-scopes)); an `exact` memory
default also turns the codes-first read of a memory search's main fact leg off. A search
of another class ranks a scope with no `method` row by its class's default, and `hnsw`
there by the class's scan ([the class graph tables](clickhouse.md#the-class-graph-tables)).
Only a platform admin changes a default (`/v1/admin/settings.set`); an org admin who asks
is refused with a 403 that names the setting as a platform setting, and so is one who
asks to change the memory budget, the org share or any other deployment setting.

## Scopes and their state rows

A scope is `''`, the whole namespace, for every class, and `agent:<agent>`, one agent's
conversations, for `conversations`; the set refuses any other (`invalid_scope`). A
class's slots are rows of its own state table: `chunk_vector_state` for documents (under
the Postgres authority, its Postgres table), `memory_vector_state` for memory, and
`<class>_vector_state` for each of the other classes
([the class graph tables](clickhouse.md#the-class-graph-tables)). The namespace-wide
scope of a class keeps the bare names the builds write (`method`, `build`, `reset`,
`purge`, `purge_due`, `size`); every other scope is `<kind>/<class>/<scope>`, and a kind
a class holds once is `<kind>/<class>`, such as the org's `upgrade/documents` and
`discovery/documents` rows under the namespace `''` ([the upgrade](#the-upgrade),
[graphs of the class default](#graphs-of-the-class-default)). A scope can hold `/` (a
branch name), so a name is looked up whole; the status, which lists a namespace's
scopes, cuts one only after its kind and class, which hold none. The `vector_class`
column (default `documents`) lets a read filter one class.

A code namespace indexes one branch of a repository, so its whole-namespace scope is that
branch's. Both ops take the branch as their `namespace`, spelled
`<repository>@<branch>` as a code op takes it
(`server/transport/namespace_resolve.py`, `BRANCH_NAMED_OPS`), and the status labels the
scope with that name (`label`), which the CLI prints in place of `whole namespace`.

`methods.method_for` resolves a scope's method from those rows: a scope with no row of
its own takes the namespace-wide row, a stored `default` is the class default with no
such fallback, a stored `brute_force` is the class's scan, and a method this release
does not serve for the class, or a word it does not know, is served as the scan. A
`method` row whose detail is `{"source": "upgrade"}` is the upgrade's, and its scope's
source is `upgrade`; every other writer's detail is `{}`, an override. `hnsw` serves
once its `build` row is `ready` (for memory's `private` and `shared` scopes and a
conversation's agent scopes, the namespace-wide `build` row: one build fills every
partition). A documents whole-namespace scope whose `hnsw` is the class default has a
build only once its graph is asked for
([graphs of the class default](#graphs-of-the-class-default)); until then the scan
serves, in phase `below_minimum` (reason `below_min_size`), or `queued` (reason
`backfill_pending` or `over_budget`) while the org's `discovery/documents` row lists it.
An access mirror, a code store and a derived shadow get no such graph, which the
discovery leaves out whatever their size, and read `default_not_built`, which no search
names. A memory or agent scope whose `hnsw` is the class default reads the namespace-wide graph
once the namespace-wide `method` row says `hnsw`, whose one build fills its partition,
and any other scope whose `hnsw` is the class default is scanned with reason
`default_not_built`. `ivf` serves as one cluster until its `generation` row names a
generation, and an unreadable state serves the scan. A move of the documents
whole-namespace scope to `exact`, `codes_first` or `ivf` serves the method it moves from
until the index build's check of it passes ([below](#moves-to-a-scan-or-to-clusters)). A
writer of a slot of another class or scope, or of a method other than `hnsw` and
`brute_force`, waits until every live process runs the migration that adds
`vector_class` (`METHOD_SLOTS_MIGRATION`,
[rolling upgrades rule 480](rolling-upgrades.md#the-rules)).

## The status

`knowledge.vector_search_status` (a namespace viewer) answers one block per class, in the
order of the table above, each with its `default`, `exact_tables` (the tables a
`codes_first` default reads exactly), the embedding model and width its search embeds
with, `vector_copy` (the documents class's coded copy, [the coded
copy](../features/document-vector-search.md#the-coded-copy)) and `scopes`. A class lists
its scopes only where the namespace holds its vectors (one `LIMIT 1` read per table, on
the `(org, namespace)` key prefix) or a `method` or `build` row of it; the whole-namespace
scope comes first. No class holds a request trace, a table whose rows record only that a
call ran, such as the latency readings on `events`: how long a call took lists no scope
(`tests/unit/test_vector_classes.py`). While the existence read fails, every class lists
its scopes. A call that names a class in `vector_class` answers that class alone, with its
scopes whatever the namespace holds. Beside the classes it answers `can_change_defaults`
(the caller is a platform admin) and, for a namespace admin, `org_budget`: the loaded
bytes of the org's graphs over its share of the memory budget (`memory_share`, null with
the budget at `0`). An `ivf` router is not counted there, nor in the budget a change is
weighed against.

A scope answers `configured` (its method, or the class default) and `source` (`default`,
`override` or `upgrade`), `serving` (what a search reads now) and `phase` (`ready`,
`queued`, `building`, `verifying`, `held`, `failed`, `backfilling`, `clustering`,
`warming` or `below_minimum`), with `progress` a whole percent where something is under
way. Where `serving` is not `configured`, `reason` is one word and `detail` one sentence,
which name methods in words (`compressed scan`, `HNSW`), never by id. Then its figures:
`recall`, `rows`, `indexed_rows`, `dead_share`, `parts`, `partitions`, `memory_bytes`
with `memory_counted_by`, `storage_bytes`, `budget_limit`, `built_at`, `verified_at`, and
for clusters `clusters`, `generation`, `fresh_rows`, `recentre_due` and the `ivf` block
(the cap on the clusters, probes, codes multiplier, strict recall, and the band of the
coded copy). `refused` holds, for an admin, the sentence each method would be refused
with now, and `warnings` the
facts worth reading in one sentence each.

A viewer's status keeps, on every scope, the method, phase, source, reason, detail,
progress, recall and warnings, and on documents' whole-namespace scope also its rows,
indexed rows, dead share, loaded and stored bytes and its clusters with their `ivf`
block, which the namespace's readers count already. Every other field is at its empty
value, the band of the coded copy included: a field added to the model is hidden from a
viewer until the redaction names it (`rules.VIEWER_FIELDS`). An agent scope reads as
`agent#1`, `agent#2`, ..., numbered in the order of a keyed hash of the agent id, so no
viewer reads an agent id or orders them. A caller whose admin check could not be
verified reads the viewer's status.

## Setting a method

`knowledge.vector_search_set` (a namespace admin) takes `vector_class` (default
`documents`), `scope` (default `''`), `method` and `dry_run`. It refuses, in this order,
and writes nothing on a refusal:

| Status | `reason`                                | When                                                                                                                                                                                                                                                                            |
| ------ | --------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 422    | `invalid_scope`                         | the scope is not one of the class's                                                                                                                                                                                                                                             |
| 422    | `method_unavailable`                    | the class does not serve the method, or the set asks `hnsw` for an agent's conversations scope                                                                                                                                                                                  |
| 409    | `not_eligible`                          | the row would name `hnsw` or `ivf` and the namespace cannot take it now: for both, the namespace is an access mirror or a code store, or the memory budget cannot be read; for `hnsw` also, a ClickHouse replica runs a release Loom does not or its release cannot be read     |
| 422    | `budget_exceeded`, `org_share_exceeded` | the change queues a graph or router whose loaded bytes pass the memory budget, or the org's share of it; one of no bytes passes a budget of `0` alone, where the sentence says indexes are switched off                                                                         |
| 503    | `rollout_incomplete`                    | a live process runs below the migration the slots need, or for a write that queues a graph, below its index's migration: for memory, the one that adds the key rows, and for code, conversations, entities, tracker and other, the one that creates their tables (a write only) |

A budget sentence names the setting and the change's own need, never another org's
graphs. A dry run (`dry_run: true`) takes the same refusals and writes nothing; it
answers the status of the asked class alone and `dry_run`, what the change would cost:
the partitions and parts it adds and the parts the index table would then hold of
`vector_index_part_budget`, the loaded and stored bytes, the build, rebuild and cold-load
times, the dead-row rebuild cadence (the plane's rule: a graph is built again once a
share of its rows is dead, for documents also once a dead row is 7 days old, at the
scope's rate of rows written in the last 7 days), the search time of the nearest
benchmark row where one is published, the org's share of its allowance and, for a
platform admin alone, the deployment's share of the budget, the clusters of an `ivf`
build, and `warnings`, each with the setting that bounds it. A share past 80% of its
bound warns; a graph below `knowledge_vector_index_min_chunks` warns and is not refused.
A graph of a namespace whose chunks expire warns `index_rows_expire`: its rows expire
with their chunks, and a row still there twice `merge_with_ttl_timeout` past its expiry
starts a rebuild at the next hourly audit.

A memory graph's figures are those of the rows its build copies: a value row for each
servable head of the namespace's two scopes, and a key row beside each whose key vector
has the build's width. So are a graph's of the classes code, conversations, entities,
tracker and other: each of the class's indexed base tables' live rows of the build's
width in the namespace, every agent's of a conversation
([the class graph tables](clickhouse.md#the-class-graph-tables)).

A write runs `methods.plan`, which reads the scope's rows now with sequential
consistency, so a row another replica wrote a moment ago is in them, then
`methods.switch`:

1. When the method changes, a failed build is asked again, or the row newly names `hnsw`
   or `ivf`, it writes the scope's `build` row `queued` with the method and what serves
   meanwhile. A build reads the `method` row as written, so this row comes first: no pass
   finds the new method beside a `ready` row an earlier build left, which vouches for
   none of the rows written while the method was another. A graph of a class's
   whole-namespace scope writes a `reset` before it: a pass that read the graph `ready`
   before the change may still write `ready` over the queued row, and that row then
   names an older reset, so the next pass builds again ([the
   stamp](clickhouse.md#vector-storage)). A move of that scope to `exact`, `codes_first`
   or `ivf` (`Switch.moves`) is stamped with its start and, away from a graph that
   serves, keeps the graph's figures (below).
2. When the stored value changes, or the row is the upgrade's, it writes the `method`
   row: the method, or `default`. Setting the method the upgrade's row holds makes it
   the admin's, with no build.

Setting the method a scope holds writes nothing and answers `changed: false`. The
process drops its cached state of the org once a write was attempted, a failed one
included, and the answer is the status after the call, read with sequential consistency.
A cleared override of another method on the documents whole-namespace scope whose class
default is `hnsw` (`methods.builds_default`) is a set of that graph, whatever the
namespace's size: it writes the `reset` and the `queued` row naming `hnsw`, is weighed
and refused as `hnsw` is, and also waits for every live process to run
`domain.DEFAULT_GRAPH_MIGRATION`, below which a process turns a graph with no `method`
override off. Over an `hnsw` override it queues nothing, and a graph that is ready keeps
serving, its build row already naming `hnsw`; it waits for that migration too
(`methods.Switch.asks_default_graph`). So does a set of another method over a graph of
the class default (`methods.Switch.default_graph_gated`): from its `method` row on,
searches and the build wait out only the beat below the index's migration for that
graph, or for the one a move keeps serving, which misses the chunks a process below the
gate wrote. A set of `default` over a namespace that already follows that default with
no graph asked for (`methods.UNASKED`) queues no build and is never refused: it writes
at most the `method` row, the build's discovery asks for the graph past the graph
minimum, below which a scan is as fast, and its dry run states the scan's costs with
the warning `default_not_built` (`methods.Switch.unbuilt_default`).
Any other cleared override is never refused and weighs nothing: no build reads the word
`default` as a graph or clusters. Where that class default is `hnsw` or `ivf`, such a
scope is read by a scan of its vectors and a graph it held is dropped, while its status
names the class default as `configured` with phase `queued`; its dry run states the
scan's costs with the warning `default_not_built`, and its status the reason of that
name and the scan as `serving`, with no `built_at`, `verified_at`, `recall`,
`generation` or `clusters` from a graph or clusters the state rows describe, which no
search reads. A memory or agent scope cleared to a class default `hnsw` while the
namespace-wide `method` row says `hnsw` reads the namespace's graph instead, whose one
build fills its partition: the clear queues nothing, and its dry run states that graph's
costs (`methods.Switch.namespace_graph`).

The graph of the documents whole-namespace scope lives in that scope's partitions of
`chunk_vectors`, which the index build drops when its graph is no longer asked for: the
method row turns to a scan, or a namespace with no override holds a build row that is
no graph's, the class default moves off `hnsw`, or a process below
`domain.DEFAULT_GRAPH_MIGRATION` is live (it writes the `build` row `off`).

## Moves to a scan or to clusters

A set of the documents whole-namespace scope to `exact`, `codes_first` or `ivf` from
another method that serves is a move (`domain.move_of`): its `queued` `build` row names
the target under `method` and what serves meanwhile under `serving`. A move away from a
graph that serves keeps the graph's figures, its warm replicas and when it was last
verified in that row (`domain.kept_graph`), but only for a graph of the namespace's
current reset that a pass vouched for in the last ten minutes, with no erasure's drop to
come; otherwise the scan serves meanwhile. `method_for` serves `serving` while the row is `queued`,
`verifying` or `failed` (reason `moving`, or `failed`), a graph only while the row keeps
its figures, and the target once it is `ready`. Every other class and scope moves at
once. A scoped `build` row is read by no build, and the memory index build, which reads
memory's namespace-wide `build` row, checks no move: it turns a method that asks for no
graph `off`, whatever that row names (`methods.moves_checked`).

The document index worker checks the move each pass, before the `ivf` builds
(`server/knowledge/app/vector_method_move.py`). The check reads the row again, checks
nothing while an erasure's drop is to come or once the `method` row configures another
method, and measures recall@10 against the exact neighbours of a sample of the coded
copy, as the `ivf` build's check samples them, through the read the target's searches
take: `exact` is 1; `codes_first` reads the copy page a search reads at the default
page of ten (`vector_index_read.copy_page`: 20 candidates, codes first at the
deployment's multiplier); `ivf` under a `method` row that names it reads 160 candidates
through the clusters of the generation the `generation` row names, at that generation's
probes and multiplier, or with none the whole copy as one cluster, as the `ivf` build's
check does. A cleared override whose class default is `ivf` routes by no cluster: its
searches take the class's scan, so its check reads that scan's copy page, as for
`codes_first`, or at full precision where the scan is `exact`. At the floor
(`RECALL_FLOOR_METHOD`) it
writes the row `ready` with the target serving and audits `vector_index.method_serving`;
below it, `failed` with `recall_check_failed`, counted under the coded copy's table and
audited `vector_index.build_failed`. The budget is checked between two exact scans and
between two reads of the sample: a check it cut is written `verifying` with its sample,
the exact neighbours and the reads so far, and goes on from them in the next pass. The
check reads the row again before it writes, and writes nothing over a row that is no
longer the move it checked (another target, a later start, or another method serving),
so a set made while it read the copy stands.

While a move keeps a graph serving, the writers keep writing its rows
(`domain.indexed_namespaces`), the budget counts it (`budget.loads_graph`), and the
graph's turn vouches for it as for a build (`build.advance`) until an audit period after
the move began; a graph of another reset, model or width, a process below the migration
live since the move began or since a pass last vouched for the graph (the stamp the row
kept, which may predate the move), or every index turned off stops it serving at once. Once a
move is `ready` the index build drops the namespace's partitions of `chunk_vectors` and
writes the row `off` once every writer and search has read it (`build.end_move`); an
`ivf` build begins only from no `build` row, `off` or its own. A failed move's
partitions are dropped once its graph stopped serving, and its row stays `failed`,
stamped `dropped_at`. No `ivf` namespace then holds index rows, and an erasure's reset
after a write that raced it drops the namespace's partitions at once
(`domain.drop_to_come` is false for `ivf` once a move's partitions are dropped).

While a move away from `ivf` keeps the clusters serving, until its check passes or, once
it failed, until the next set, the writers keep filing rows into them
(`ivf_routers.serving_value`) and the clusters' upkeep keeps re-centring, counting and
splitting them (`vector_ivf_maintenance.settled`); no `ivf` build owns the namespace.

A graph turn that read the state before a set may still write its row over the move's,
up to a pass's budget later, and a set may write the move's row and fail before its
`method` row. Each pass therefore reads a documents namespace whose `method` row
configures `exact`, `codes_first` or `ivf` and whose `build` row names another method
under `method` (a graph's row names `hnsw`) as a lost move, and queues the move again from
the `method` row, with the scan serving until its check passes (`build.lost_move`,
`build.requeue_move`): no pass vouches for a graph the lost row names, and the writers
may have stopped copying rows into it. A `queued` row younger than the state cache period
and a write's time limit is left to the set whose `method` row may still be coming, and a
`brute_force` row, which no set writes, is a method turned off. Until the next pass the
target serves unchecked. The hourly sweep drops the index partitions of every namespace
whose `build` row is an `ivf` build's own and older than that period, among those that
hold rows, which the sweep's one read of the index table's namespaces finds beside the
ones with no `method` row (`build.sweep`): a build that
checks no move takes a queued move to `ivf` for its own build and leaves the graph's
rows behind ([rolling upgrades](rolling-upgrades.md), rule 912).

## The upgrade

A document namespace with no `method` row follows the class default, `hnsw`, while one
that held chunks before the staging tables' migration
(`DOCUMENT_INDEX.staging_migration`) was searched by a scan. Each pass of the index
worker first runs `vector_index_upgrade`, which waits until every live process runs that
migration (`machines.fleet_at`) and the migration ledger holds its row. The cutoff is the
ledger's first `applied_at` of the file. For each org that holds a chunk and no
`upgrade/documents` row, and takes work, it reads the namespaces with a chunk written
before the cutoff, mirrors, code stores and derived shadows left out, and writes each one
that holds no `method` row a `codes_first` row with the detail `{"source": "upgrade"}`
(`state.write_unset_methods`: the statement reads the held rows itself, with sequential
consistency, so a set that landed first is kept). It queues no build: the index build
turns the namespace off once, as for any scan, with its index partitions dropped and an
`off` build row. Last it writes the org's
`upgrade/documents` row with `kept`, the namespaces kept, and `past_min`, those of them
holding at least `knowledge_vector_index_min_chunks` live chunks, and for an org that
kept any, the audit row `vector_index.upgrade_kept` with those counts. A turn that
stopped before the marker runs again and counts the rows it wrote. No memory row is
written.

A pass works through the orgs for 25 seconds and leaves the rest to the next. Once no
org lacks the marker, the process reads them again an audit period later, so an org
created since gets its marker with `kept` `0`. The status warns `kept_by_upgrade` on a
namespace the upgrade kept that holds the minimum's chunks, while the class default is
`hnsw` or `ivf` ([the feature page](../features/document-vector-search.md#namespaces-the-upgrade-kept-on-their-scan)).

## Graphs of the class default

While the documents class default is `hnsw`, each pass of the document index worker runs
`vector_index_discovery` after the upgrade and before the build. For each org whose
`upgrade/documents` marker is written and whose `discovery/documents` row is missing or
an hour old, and that takes work, it queues the graph of each namespace that follows the
class default with no graph asked for, holds at least
`knowledge_vector_index_min_chunks` live chunks of the serving model, whose active
document sources have each recorded their first full listing (`first_full_at`), and
whose graph fits the memory budget and the org's share of it: a `reset` with the reason
`auto`, then a `queued` build row naming `hnsw`
([graphs of the class default](clickhouse.md#graphs-of-the-class-default) has the
statements). The budget is weighed as for a set of `hnsw` (`budget.weigh`), each graph
at the loaded bytes of its live chunks beside every graph a search may load, the org's
graphs of every index that load nothing yet and that their builds can still load (one
queued in an earlier hour, building or held, never a failed one), each priced as a set
of it is, and those queued before it in the turn, the largest namespace first, so
discovery queues no graph that the org's own graphs would leave waiting `held` with a
filled staging copy. Another org's graphs count once they load, so a build of that org
can still take the room first; the build's admission decides. It writes the org's row
last, its detail listing the namespaces past the minimum it did not queue: those still
waiting for a source (`waiting`) and those whose graph does not fit (`over_budget`),
which the cached state reads into the status. It waits for every live process to run
`domain.DEFAULT_GRAPH_MIGRATION` (`461_vector_default_graph_gate.sql`), and does
nothing while every index is turned off. A pass begins due orgs' turns for 20 seconds,
the oldest row first and an org with no row before any other; the last turn's chunk
count may run to its 30-second limit past that, within the 50 seconds the build's pass
plans for the work before it (`build.BEFORE_BUILD_SECONDS`). Only that count is bounded:
the turn's other reads and writes run under the store's timeouts, so a large org's turn
can run longer. An org whose turn failed waits five minutes, then takes its turn after
the others. Once none is due, the process reads them again when the next org's row is an
hour old.
