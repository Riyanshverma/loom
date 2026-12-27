# Document vector search method

The vector leg of [`knowledge.search`](knowledge.md#searching) ranks a namespace's
chunks by one of four methods, and an administrator of the namespace chooses which:

| Method        | What it does                                                                                                   | Recall      | Cost                                                                               |
| ------------- | -------------------------------------------------------------------------------------------------------------- | ----------- | ---------------------------------------------------------------------------------- |
| `exact`       | Exact scan: compares the query with every chunk of the namespace at full precision.                            | highest     | time grows with the namespace; no storage beyond the documents                     |
| `codes_first` | Compressed scan: scans the compressed codes of every chunk, then ranks the best candidates at full precision.  | near exact  | time grows with the namespace, at a fraction of the exact scan's reads             |
| `hnsw`        | Graph index (HNSW): takes candidates from a graph index, then ranks them by their distance to the query.       | approximate | stores the vectors a second time, uses ClickHouse memory and takes time to build   |
| `ivf`         | Clusters (IVF): reads the clusters of the coded copy nearest the query, codes first, and ranks the candidates. | approximate | a router of centroids in memory; the copy is clustered once the namespace is large |

`brute_force` names the scan (`codes_first`, or `exact` without the codec) and `default`
clears the namespace's choice, so it follows the class default. A namespace that never
set a method follows the documents default: by the scan where that is `ivf`, and where
it is `hnsw` by the scan until its graph is built, which begins on its own once the
namespace is large enough ([automatic graph builds](#automatic-graph-builds)).
`hnsw` is faster on a large namespace and can miss a near chunk the scan finds. A
filtered search reads the index only when its filters keep enough of the namespace's
rows, and a request that sends `brute_force: true` is ranked by the exact scan under any
method ([how the vector leg was ranked](knowledge.md#how-the-vector-leg-was-ranked)).

The operations are
[`knowledge.vector_search_status`](../reference/operations/knowledge.md#knowledgevector_search_status),
for a viewer of the namespace, and
[`knowledge.vector_search_set`](../reference/operations/knowledge.md#knowledgevector_search_set),
for an administrator of it. Both are experimental. They cover every vector class of a
namespace ([vector index methods](../architecture/vector-index-methods.md)); this page is
about documents. In the dashboard, the namespace's **Settings** dialog reads and sets the
method in its [**Document vector search** block](dashboard.md#the-pages): a pick sends a
dry run and shows what the change costs, Confirm applies it and Cancel changes nothing.

## When to choose `hnsw`

Stay on a scan unless all of these hold: the namespace holds more chunks than
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`; its documents change rarely; most searches
carry no tag, date, class, format or source filter; the vector index memory budget
holds the graph and the disk holds the vectors twice. A namespace whose documents are
rewritten often is not a place for the index: each rewrite leaves a dead row, and the
index is built again from nothing when they pass 20% of it. While the documents default
is `hnsw`, a namespace that follows it gets its graph past that size with no set
([automatic graph builds](#automatic-graph-builds)); set a scan to keep one on its scan.

## Read the status

`knowledge.vector_search_status` answers each vector class with its default and, for a
class the namespace holds, each scope's method, state and figures.
`loom knowledge vector-search status` prints the same, a block per class that holds a
scope (`--class` prints one class whatever it holds), except that a scope that follows
the class default, for which no build begins (`default_not_built`), names no phase:

```bash
loom knowledge vector-search status --namespace docs
```

```text
documents (default hnsw)
  Vector copy: ready
  whole namespace: configured hnsw; serving codes_first; building 61%
    The graph is being built; compressed scan serves until it passes its recall check.
    2,939,445 rows; 1,790,210 indexed; loaded 1.4 GiB (block model); 14 parts
memory (default codes_first)
  whole namespace: configured codes_first; serving codes_first; ready
Other class defaults: code codes_first, conversations codes_first, entities codes_first, tracker codes_first, other codes_first.
Organization budget use: memory 42%
```

The documents whole-namespace scope answers:

| Field                                | Holds                                                                                                                                                                                                |
| ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `configured`, `source`               | The method set (`override`), the class default (`default`), or the scan the upgrade kept the namespace on (`upgrade`, [below](#namespaces-the-upgrade-kept-on-their-scan)).                          |
| `serving`                            | What a search of the namespace that sets only its query reads now. The search's own plan decides it, for the rows that search asks its vector leg for, so the status and that search agree.          |
| `phase`, `progress`                  | `ready`, `queued`, `building`, `verifying`, `held`, `failed`, `backfilling`, `clustering`, `warming` or `below_minimum`, with a whole percent while a build runs.                                    |
| `reason`, `detail`                   | Why `serving` is not `configured`, or why the newest build failed while the graph it was to replace still serves: a word from the table below and one sentence.                                      |
| `rows`, `indexed_rows`               | The namespace's live chunks under the serving embedding model, and the rows the index holds.                                                                                                         |
| `dead_share`                         | The share of index rows whose chunk is no longer live. The index is built again when it passes 20%.                                                                                                  |
| `parts`, `partitions`                | The parts and partitions the index is in. ClickHouse's merges reduce the parts.                                                                                                                      |
| `recall`                             | The recall@10 the build measured on this namespace's own chunks against the exact ranking, before a search read the index.                                                                           |
| `built_at`, `verified_at`            | When the index first was ready, and when the index build last verified it. A search reads an index verified in the last ten minutes.                                                                 |
| `memory_bytes`, `memory_counted_by`  | The bytes its graphs take loaded in ClickHouse's vector index cache, as the build counted them for the memory budget (`observed`), or the allocator's block model of their parts (`block_capacity`). |
| `storage_bytes`                      | The index's bytes on disk.                                                                                                                                                                           |
| `budget_limit`                       | The setting that queues or holds the build (`reason` `queued` or `held`); empty otherwise.                                                                                                           |
| `replicas`                           | For a graph searches can read: each ClickHouse replica, whether it has loaded the graph, when, and after a restart how long it took ([warm-up](#warm-up-after-a-restart)). Empty otherwise.          |
| `clusters`, `generation`, `ivf`, ... | For a namespace read through clusters ([below](#namespaces-read-through-clusters)).                                                                                                                  |
| `refused`                            | For an admin: the sentence each method would be refused with now.                                                                                                                                    |
| `warnings`                           | Facts worth reading first, one sentence each.                                                                                                                                                        |

A viewer reads the method, the state, the sentences and the figures of the documents
whole-namespace scope; no viewer reads another scope's sizes, an agent's id, the
refusals or the deployment's state. Every build checks its recall on the namespace's own
chunks and does not serve below the floor.

| `reason`              | A search that sets only its query is ranked by a scan because                                                                                                                                                                                                                                                                                                                                                                                                    |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `below_min_size`      | the method is the class default, `hnsw`, and the namespace holds fewer chunks than `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`: the phase is `below_minimum`, and the graph's build begins on its own past that size ([automatic graph builds](#automatic-graph-builds))                                                                                                                                                                                            |
| `backfill_pending`    | the method is the class default, `hnsw`, and the namespace is past the minimum, but a source of it has not completed its first full listing: the phase is `queued`, and the graph's build begins on its own once every source has                                                                                                                                                                                                                                |
| `over_budget`         | the method is the class default, `hnsw`, and the namespace is past the minimum, but its graph would pass the memory budget or the organization's share of it: the phase is `queued`, and the graph's build begins on its own once it fits                                                                                                                                                                                                                        |
| `default_not_built`   | the method is a class default no build reads, `ivf`, or `hnsw` for a scope other than the whole namespace: the phase is `queued`, and a set of the method begins the build                                                                                                                                                                                                                                                                                       |
| `not_built`           | no build has begun                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `building`            | the index is being built, or built again after a change of the embedding model or a worn index                                                                                                                                                                                                                                                                                                                                                                   |
| `moving`              | the namespace moves to another method, whose recall the index build checks on the namespace's own chunks first: until it passes, the method it moves from serves (`serving` names it), a graph included                                                                                                                                                                                                                                                          |
| `merging`             | the index is in too many parts, or holds rows outside a graph; ClickHouse's merges fix both                                                                                                                                                                                                                                                                                                                                                                      |
| `page_size`           | the deployment's default reranker takes a head of 42 hits or more (`LOOM_KNOWLEDGE_SEARCH_RERANK_TOP`), which asks for more candidates than an index read returns                                                                                                                                                                                                                                                                                                |
| `filtered`            | a source assigned to the namespace has not been verified within the withhold bound (`LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_WITHHOLD_SECONDS`), the namespace's sources could not be read, or a source set to withhold is past its deletion bound ([document sources](../architecture/document-sources.md#a-source-past-its-deletion-bound)), so the search leaves those documents out and scans the namespace; or the caller's reads leave rows of the namespace out |
| `unverified`          | nothing vouched for the index in the last ten minutes                                                                                                                                                                                                                                                                                                                                                                                                            |
| `erasure`             | an erasure reset the index, which is built again from an empty partition                                                                                                                                                                                                                                                                                                                                                                                         |
| `fleet_upgrading`     | a server below this release is still live, so no index is verified until it is gone                                                                                                                                                                                                                                                                                                                                                                              |
| `recall_check_failed` | the build measured recall below the floor on the namespace's own chunks and does not serve. A rebuild of a worn index whose stamp was fresh keeps that index's graph serving until an hour after the build began, with this reason and `serving` `hnsw`. A move to another method that falls short keeps the method it moves from serving, a graph until an hour after the move began, with this reason and the recall it measured                               |
| `materialize_failed`  | the mutation that builds the graphs in the staging table was killed, or an attempt of it still failed an hour after it was created; the build does not serve, and a worn index's graph keeps serving as above                                                                                                                                                                                                                                                    |
| `queued`              | the build waits for a free build slot (`budget_limit` names the bound); it starts on its own, oldest first                                                                                                                                                                                                                                                                                                                                                       |
| `held`                | the build filled its staging table, and its graphs would pass the memory budget or the org's share of it, or fit and it waits for a build slot to build them or check their recall (`budget_limit` names which); each pass checks again                                                                                                                                                                                                                          |
| `disabled`            | every index is turned off for the deployment: `vector_index_memory_budget_bytes` is `0`                                                                                                                                                                                                                                                                                                                                                                          |
| `warming`             | a ClickHouse replica has not loaded the graph since it started, dropped it from its cache, or read it too slowly; a ready index's phase is `warming` ([warm-up](#warm-up-after-a-restart))                                                                                                                                                                                                                                                                       |

The caller's reads can be the only cause of `filtered`: a namespace whose rows the
caller's label scope leaves out ([reading labelled rows](../architecture/labels.md#reading-labelled-rows))
is scanned and reported `filtered` in an org with no withheld source, for a search that
sets no filter.

## Set the method

```bash
loom knowledge vector-search set hnsw --namespace docs           # dry run: prints what it costs
loom knowledge vector-search set hnsw --namespace docs --apply
```

```python
out = await agent.client.knowledge.vector_search_set({"namespace": "docs", "method": "hnsw"})
```

```bash
curl -s localhost:7777/v1/knowledge.vector_search_set -H "Authorization: Bearer $LOOM_API_KEY" \
  -H 'content-type: application/json' \
  -d '{"org": "acme", "namespace": "docs", "method": "hnsw", "dry_run": true}'
```

The command sends a dry run first and changes nothing without `--apply`; `dry_run: true`
does the same over the API. A dry run answers what the change would cost: the parts the
index table would hold of `LOOM_VECTOR_INDEX_PART_BUDGET`, the loaded and stored bytes,
the build, rebuild and cold-load times, how often the graph is built again for its dead
rows at the namespace's write rate, the org's share of loaded memory, and warnings, each
naming the setting that bounds it (a namespace below
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS` among them):

```text
Dry run: nothing changed. documents whole namespace: hnsw.
Partitions: 1; parts: 1; the index table will hold 1,840 of 2,500
Loaded memory: 1.4 GiB; storage: 20.0 GiB
Build: 1 h; rebuild: 1 h; cold load: 8 s
Rebuilt for dead rows about every 7 days
Organization share of loaded memory: 42%
Pass --apply to set it.
```

With `--apply` the command sends the change only when the dry run's answer names no
field the server did not take (`--class` or `--scope` on a server a release behind), and
prints the scope's status line after it. Behind one load balancer the change can still
reach such a server after another answered the dry run: the command then says which
class's whole namespace the server applied the method to instead and exits 1. The answer
of a set carries the status after it, `dry_run` and `changed`. Setting the method the
namespace holds changes nothing, except `hnsw` on a `failed` build, which starts the
build again, and the method of a `failed` move, which starts the move again. The call
is audited.

A set is refused, and writes nothing, with one sentence:

| Refused                                                                                                                                | Method          | Until                                                                                         |
| -------------------------------------------------------------------------------------------------------------------------------------- | --------------- | --------------------------------------------------------------------------------------------- |
| 409 `not_eligible`: a ClickHouse replica runs a release older than 26.8.66.20, the oldest Loom runs on, or its release is unread       | `hnsw`          | ClickHouse is upgraded                                                                        |
| 409 `not_eligible`: the namespace is an access mirror or a code store                                                                  | `hnsw`, `ivf`   | never: Loom keeps those for its own rows                                                      |
| 409 `not_eligible`: the budget cannot be read: ClickHouse reports no vector index cache size                                           | `hnsw`, `ivf`   | it does                                                                                       |
| 422 `budget_exceeded` or `org_share_exceeded`: the graph or router would pass the vector index memory budget, or the org's share of it | `hnsw`, `ivf`   | another namespace is set to a scan, or a platform admin raises the setting the sentence names |
| 422 `budget_exceeded`: every index is switched off for the deployment                                                                  | `hnsw`, `ivf`   | a platform admin unsets `LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES` or raises it                  |
| 503 `rollout_incomplete`: a server below this release is live                                                                          | any, on a write | the rolling upgrade is over and no such server is live                                        |

A fact that cannot be read refuses the methods of its row. A scan is never refused by
the deployment's state or the namespace's, and neither is `default` unless it queues the
graph of the documents default, `hnsw`, which is refused as a set of `hnsw` is. A set of
any method over the graph of the documents default, and a `default` that queues or keeps
one, also waits for every server to run a release that builds the graphs of the class
default. A set whose build would wait for a build slot is not refused: the build is
`queued` and starts on its own.

After a set to `hnsw` the index build copies the namespace's chunks into a staging
table that no search reads, has ClickHouse merge them and build their graphs there,
checks their recall against the exact ranking, and only then moves the parts into the
index and verifies it. Searches are ranked by a scan until then, and the status answers
`building`. A build that falls short of the floor never serves. When it rebuilds a worn
index whose stamp was fresh, that index's graph keeps serving for an hour from the
build's start, the time between two audits, and the scan after that; any other build
leaves searches scanning.

A set to `exact`, `codes_first` or `ivf` moves the namespace to it only once the index
build has checked its recall on the namespace's own chunks, the same floor as a
build's: until then the method it moves from serves, the graph included, and the
status answers `moving`. `exact` passes at the next pass; `codes_first` is read as a
search reads the coded copy, codes first, and `ivf` through the clusters searches would
read, or as one cluster before any are built. Once the check passes, searches stop reading the
graph within about 30 seconds and the build drops the index's storage about 90 seconds
later; the documents are untouched. An `ivf` build begins after that. A move that falls
short is `failed` with `recall_check_failed` and the recall it measured, and its graph
serves until an hour after the move began, the time between two audits, and the scan
after that, when its storage is dropped. A set to `default` while the documents
default is `ivf` is a move to `ivf`. A namespace that follows the class default reads
no clusters, so the move is checked as its searches read: through the class's scan of
the coded copy. A set to `default` over another method while the documents default is
`hnsw` queues the graph's build at once, whatever the namespace's size, and its dry run
weighs that graph; a namespace whose graph is ready keeps it. On a namespace that
already follows that default with no graph asked for, a set to `default` builds nothing:
the graph comes [on its own](#automatic-graph-builds) past the minimum, and the dry run
states the scan's costs with `default_not_built`.
[The index build](../architecture/clickhouse.md#the-index-row-is-written-first) has the
statements.

## Automatic graph builds

While the documents default is `hnsw`, a namespace with no method of its own gets its
graph once it is large enough, with no set. Once an hour for each organization, the
index worker counts each such namespace's live chunks under the serving embedding model,
and queues the graph's build of each one that holds at least
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`, whose document sources have each completed
their first full listing, and whose graph fits the memory budget and the organization's
share of it; a namespace with no source qualifies on its size and the budget alone. The
budget is weighed as for a set of `hnsw`, beside the organization's graphs still to
load, of every index (those queued in an earlier hour among them, and none whose build
failed), the largest namespace first, each graph counted against it for the next, so no
graph is queued that the organization's own graphs would leave waiting `held`. Another
organization's graphs count once they load, so one of its builds can still take the room
first. The build is the one a set of `hnsw` begins: a staging table, a recall check,
then the move into the index, within the same build slots and memory budget. Until the
graph is ready, searches rank the namespace by its scan, and its status reads:

| Phase           | `reason`           | The namespace                                                                      |
| --------------- | ------------------ | ---------------------------------------------------------------------------------- |
| `below_minimum` | `below_min_size`   | holds fewer chunks than the minimum; a search names it `below_min_size` too        |
| `queued`        | `backfill_pending` | is past the minimum, and a source of it has not completed its first full listing   |
| `queued`        | `over_budget`      | is past the minimum, and its graph would pass the memory budget or the org's share |
| `queued`, ...   | the build's        | has its graph's build queued or running, as after a set of `hnsw`                  |

A namespace counted past the minimum reads `below_minimum` until the next hourly count.
Access mirrors, code stores and derived shadows, which Loom keeps for its own rows, get
no automatic graph whatever their size: a search ranks them by their scan and names no
reason. When the sources' sync state cannot be read, the worker queues nothing, keeps
the lists of its last count and tries the organization again five minutes later.
The worker starts counting once every live server runs a release that builds these
graphs and the organization's upgrade step is done ([below](#namespaces-the-upgrade-kept-on-their-scan)),
and counts nothing while every index is turned off. The build's start is counted in
`loom.vector_index.builds` with the reason `auto`, and when the graph first serves the
audit log records `vector_index.method_serving` with `reason` `auto`. A namespace stays
on its scan when an admin sets a scan for it; a set of `default` over a scan builds the
graph at once, whatever the namespace's size. When a platform admin changes the documents
default from `hnsw`, the index build drops every graph that follows the default, and the
namespaces are ranked by the new default.

## Warm-up after a restart

A ClickHouse replica keeps an index's graphs in its vector index cache and loads a graph
on the first read that needs it, which for a large graph takes longer than a search may
wait. Loom cannot choose the replica a search runs on, so a search reads the graphs only
once every replica of `LOOM_CH_CLUSTER` has loaded them since it started; until then it
is ranked by the scan of the namespace's coded copy
([searches read the copy](#searches-read-the-copy)), and the status answers reason
`warming`, and phase `warming` unless a rebuild is under way. With no cluster set, the
one server is the only replica. A replica that does not answer, or a replica list that
cannot be read, leaves every index cold.

The index build loads the graphs. Each pass sends one read of every ready index to every
replica, records which replicas answered and when the read returned, by each replica's
own clock, and reads the cold indexes first, the most searched in the last hour first.
Once the pass's 100-second budget is spent it sends no more of these reads: the indexes
left keep the replicas as their rows recorded them, with the pass's cache misses marked
cold, until a later pass reads them. A read that fails on the index itself, not at its
time limit or on a ClickHouse that is busy or not reached, marks the index cold on every
replica, so its searches take the scan rather than a graph read that fails. A replica reads as cold within 7 seconds of a restart, from its uptime,
and is warm again once a pass reads it. When a search on a replica missed the cache on
an index's graphs, a graph the cache dropped, whether the search finished or passed its
time limit, the next pass marks that replica cold for every index of the table and warms
them again in the same write, so only a replica that warm-up does not reach stays cold.

A ClickHouse of more than one replica needs `LOOM_CH_CLUSTER` set to its cluster. A
server that does not know the cluster answers each of these reads for itself, so behind
a balancer each read may reach another replica and the check covers only the server it
reached. Loom logs that once, and a pass that finds its warm-up answered by a replica
its replica list lacks counts its indexes cold under `replica="unread"`.

A graph read that takes longer than `LOOM_VECTOR_INDEX_READ_TIMEOUT_MS` is cancelled and
the search is ranked by the scan; that namespace's searches then read the scan for 30
seconds in that process. A search the scan answered for either reason names the
namespace with `cold` in `vector_index_skipped`, its documents leg's
`coverage.legs[].tier` is `cold`, and its `loom.agent_events` row carries
`out_vector_fallback` = `cold`. A search that could not read the graph even were it
loaded everywhere, such as one past the candidate ceiling or one whose filters keep too
few of its rows, names that reason instead: `cold` names only a scan the warm-up would
have spared.

`replicas` in the status names each replica: by host name to a platform administrator,
and by its place among the replicas (`1`, `2`, ...) to anyone else. `warmup_seconds` is
the time from the replica's last restart until the build found the graphs loaded on it.
When the replica list cannot be read, `replicas` lists the replicas the warm-ups
recorded, none of them warm, and `degraded` names `knowledge: vector_replicas_unread`.
`loom knowledge vector-search status` prints one line a replica, and the dashboard one
row a replica. `loom.vector_index.cold_scopes` counts the ready document indexes each
replica has not loaded, and every one under `replica="unread"` when the build could not
read the replica list.
[`LoomVectorIndexCold`](../operations/alerts.md#loomvectorindexcold) fires when one
stays above zero for 15 minutes.

## Retention

A namespace whose chunks expire, by `LOOM_RETENTION_CHUNKS_DAYS` or its own
`retention_days`, takes the index like any other. Each index row carries its chunk's
`created_at`, and the index table takes the TTL of `chunks` without its warm tier, so a
row expires at the same instant as its chunk and leaves at the table's next TTL merge.
ClickHouse picks one per partition at most every `merge_with_ttl_timeout` (4 hours by
default), and on the index table the merge builds the merged part's graph, which can
take as long again. A search never returns a chunk its TTL removed: every row a search
returns is read from `chunks`. An expired chunk is returned, by the scan as through the
index, until the TTL merge of `chunks` removes it. A build copies no chunk past its
expiry, and the hourly audit builds the index again when it finds rows more than twice
`merge_with_ttl_timeout` past their expiry; the index serves until the new one moves in.
Rows that expired while a build ran wait for the TTL merge of the parts it moved in: the
audit builds again for them no sooner than twice that period and an hour after the build
ends. A dry run of `hnsw` in such a namespace warns `index_rows_expire` with the window,
twice `merge_with_ttl_timeout` and the audit period. Under the Postgres authority a
namespace's `retention_days` leaves its chunks and their index rows alone, as it leaves
the documents; `LOOM_RETENTION_CHUNKS_DAYS` still applies to both.

A build that began while a server that writes index rows without their chunk's time was
live is built again once none is, in a namespace whose chunks expire: until then its
rows may hold the time of their copy.

## The vector index memory budget

Every graph of the deployment, the document index's and the memory index's alike,
counts against one budget: `LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES` of each ClickHouse
replica's vector index cache, or 80% of `vector_similarity_index_cache_size` while it
is unset. A graph counts at its loaded bytes: the cache's growth the build measured
when it first loaded the graph, kept while it lies within 0.8 to 1.25 times the model
and the parts do not change, or else the block model of the graph library's allocator,
from each part's rows, the vector width, the quantization and the connectivity. The
bytes a part holds on disk are not used: a loaded graph is larger, by a factor that
changes with its size.

A set that queues a graph is refused (422) while the graph would pass the budget, or
`LOOM_VECTOR_INDEX_MEMORY_ORG_SHARE_MAX` of it for the org, and the sentence names the
setting and the graph's own need, and no other namespace. Graphs grow as a namespace
does, so the build checks again once it has filled the index: past the budget or the
share it writes `held` and drops nothing. Writes keep copying into the held index and
searches scan; a held rebuild of a worn index whose stamp was fresh keeps serving that
index's graph for an hour from the build's start, and its status still says the build is
held and names the setting. Each pass checks again, so the build
goes on once there is room and a build slot is free; while its graphs fit and no slot is
free, its row names the bound in flight. An
index that has been ready keeps its room and keeps serving when its graphs
grow past the budget; `loom.vector_index.budget_used_bytes` then passes
`loom.vector_index.budget_bytes`, and new builds are held until there is room. Each
index's pass weighs its builds against the other index's graphs as it read them when it
began, so the document and memory passes, which run apart, can together pass the budget
by the graphs one calls ready while the other runs; their next passes hold every new
build until there is room.

At most `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT` builds of an index that has never been
ready run at once, and at most `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT_PER_ORG` of them
for one org, as each index's pass counts them when it begins: the document and the
memory index's passes run apart, so each can take the last slot. The others wait
`queued`, and the oldest takes the next free slot. A rebuild of an index whose storage
holds copies of rows (a ready, held or failed index), after an erasure, a purge or a
worn index, takes no slot and is never queued: the copies of purged rows leave within
an audit period. The build's fill statements run at the `background` traffic class's
priority, below every read a request makes.

## Vector classes and their default method

Every vector column Loom stores belongs to one of seven vector classes: `documents`
(document chunks), `memory`, `code`, `conversations`, `entities`, `tracker` and
`other` ([vector index methods](../architecture/vector-index-methods.md#vector-classes)
has the columns of each). Each class has a default method, a platform setting, and the
status reports each class's block with its `default` and `exact_tables`:

| Method        | What it does                                                                                                                                                   |
| ------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `exact`       | A full-precision scan.                                                                                                                                         |
| `codes_first` | A scan of the column's Quantized codes, rescored at full precision. A table whose vector column carries no codec is read exactly, and `exact_tables` names it. |
| `hnsw`        | A graph index. Every class.                                                                                                                                    |
| `ivf`         | A codes-first scan of the coded copy's clusters nearest the query. Documents only.                                                                             |

A document search reads the documents default: a namespace keeps the method its row
stores, a stored `brute_force` read as the class's scan (`codes_first` on a coded
column, else `exact`), and one with no row takes the default, `exact` and `codes_first`
each ranked by its own scan, from its coded copy ([below](#searches-read-the-copy)).
Clusters are built only for a namespace whose row stores `ivf`, and a graph for one
whose row stores `hnsw` or whose default `hnsw` was asked for past the graph minimum or
by a set of `default` over another method
([automatic graph builds](#automatic-graph-builds)); any other namespace is ranked by
the class's scan. A memory search ranks a scope with no memory `method` row by the
memory default, and so does a write's conflict check candidate read: `exact` keeps the
fact statement off the codes, and `hnsw` is ranked by the scan, since a graph is built
only for a namespace whose memory `method` row says `hnsw`
([vector methods of memory scopes](../architecture/memory-architecture.md#vector-methods-of-memory-scopes)).
A code, conversation or session-digest search, an entity boost, a tracker similarity
read and a category search each rank a namespace with no `method` row of their class by
the class's default, and an `hnsw` default by the class's scan, since a graph is built
only for a namespace whose own `method` row says `hnsw`
([the class graph tables](../architecture/clickhouse.md#the-class-graph-tables)). A set
of `hnsw` for one of these classes writes that row, after a dry run priced the graph by
the class's rows in the namespace; a code branch is named `<repository>@<branch>`
(`loom knowledge vector-search set hnsw --class code --namespace acme/webapp@main`). A
default is changed by a platform administrator (`/v1/admin/settings.set`; an org admin
is refused with a sentence that names it a platform setting), and a method this release
does not serve for the class is refused.

A namespace whose stored method is `ivf` is read through its clusters
([below](#namespaces-read-through-clusters)). A later release can store a method this
one does not serve. This release ranks a namespace whose stored method it does not serve
by the class's scan, so while a fleet runs both releases a search returns the same rows
from either. A set to `brute_force` over such a stored method writes the class's scan.
The documents default `ivf` is refused while a server below this release is live.

## Namespaces the upgrade kept on their scan

A namespace that held chunks before the deployment applied the staging tables' migration
(`444_vector_staging_tables.sql`) was searched by a scan. Once every live server runs
that migration, the index worker writes each such namespace with no method row one that
keeps it on the compressed scan (`codes_first`), and begins no build: its status reads
source `upgrade`. A namespace whose method was set keeps it, a stored `brute_force`
included, and one created since follows the class default. Access mirrors, code stores
and derived rows are left as they are. The worker does this once per organization, and
for one that kept a namespace the audit log records `vector_index.upgrade_kept`, with the
namespaces kept (`kept`) and those of them holding at least
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS` live chunks (`past_min`).

While such a namespace holds that many chunks and the documents default is `hnsw` or
`ivf`, its status warns `kept_by_upgrade`:

```text
Kept on compressed scan by the upgrade although past the minimum size; choose the class default (HNSW) to adopt it.
```

A set of `default` makes the namespace follow the class default, as one created since
does, and a set of any method, the scan it holds included, makes the method the admin's:
the source is `default` or `override`, and the warning leaves.

```bash
loom knowledge vector-search set default --namespace docs --apply
```

## The coded copy

Each document chunk that carries a vector has a row in `loom.chunk_ivf`, a narrow copy
of its vector under the Quantized codec, beside its key, identity, labels and hidden
flag. That row is where the vector is stored: `loom.chunks` keeps the vector of an
access mirror's and a derived shadow's chunks alone, and a derived shadow, which no
search of its own reads, has no copy row. A write stores the copy row first, and a write
whose copy row cannot be stored stores nothing and answers a retryable 503
(`BACKEND_UNAVAILABLE`). Deletes, purges, erasure and the chunks' retention remove the
copy rows with their chunks
([the coded copy](../architecture/clickhouse.md#the-coded-copy-of-document-vectors)).

## Searches read the copy

A search scores the vectors of every namespace but a readable derived shadow in their
copy rows, codes first where the copy's column is coded, and reads only the hits' rows
from `loom.chunks`; a readable shadow's chunks are scored beside, and the two lists merge
by distance
([reads of a chunk's vector](../architecture/clickhouse.md#reads-of-a-chunks-vector)).
A namespace whose method is `ivf` is read through the copy's clusters
([below](#namespaces-read-through-clusters)). One that a search ranks by a scan (its
method or the documents default is `exact` or `codes_first`, the default is `hnsw` or
`ivf` and the namespace has no method row, or its `hnsw` index is not built) is read
whole from its copy, codes first, or at full precision where its scan is `exact`;
`vector_methods` still names it `brute_force`, and `coverage.legs[].vector` names the
copy's scan, while the copies one search reads this way hold no more rows together than
`LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS`, the rows a clustered read's probes are cut to
under the same time limit, taken in the order the request names the namespaces. Each
namespace's live chunk rows of the serving model, which every write copies first, are
counted once a day by the `knowledge_vector_index` worker, and at once by an embedding
rebuild's publication. The scan ranks the rest, from their copy rows too, codes first or
at full precision as the scan reads, under the request's filters: a namespace not yet
counted, and every namespace of a search with a filter other than the one that keeps the
shared documents, a read at a past time, one that asks for hidden chunks or for brute
force, or one that asks for a page past the candidate bound, and a namespace with a
withheld source. The read of the copy applies the caller's label scope
before it ranks, so a namespace whose rows the caller may not read is still scored in
its copy. A search whose whole read of a copy fails or comes back short is answered by
the scan, and so is each search of that namespace in the next 30 seconds; each names it
in `vector_index_skipped` with `failed`.

The documents class's `vector_copy` block holds the copy's `state`, `ready`, the
namespace's live chunk rows of the serving model as `copied` and `total` (a chunk past
its expiry among them until its TTL merge), `progress` 100, and `started_at` and
`ready_at` from the namespace's copy row. A derived shadow and a namespace with no live
chunk have no block. The command and the dashboard print it as `Vector copy: ready`.

## Namespaces read through clusters

A namespace whose method row says `ivf` is read through its coded copy, which the
`knowledge_vector_index` worker completes and clusters:

- Below `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS` stored chunks with a vector, the
  chunks of a retired ingestion among them as the copy holds them, a search scans the
  whole copy, codes first, as one cluster. An hourly look starts the
  clustering once the namespace has grown past it.
- Past it, the build trains centroids on a sample of the namespace's vectors (one
  cluster for each `LOOM_VECTOR_IVF_TARGET_CLUSTER_ROWS` rows, at most 32,768), moves
  every copy row into its nearest cluster, and checks recall@10 of the clustered read
  against an exact scan of the copy on the namespace's own vectors. Below 0.95 it raises
  the codes multiplier, then the probes; when neither can rise the build is `failed`
  (`recall_check_failed`, alert `LoomVectorBuildFailed`) and searches read the clusters
  the namespace served before, or the copy as one cluster when it served none, until
  the build begins again, a day later, on a new sample.
- A search reads the clusters nearest the query
  (`max(LOOM_VECTOR_IVF_PROBES, the build's probes)`), the clusters the build emptied,
  and the fresh tier of rows written since. Probes whose rows would pass the threshold
  are cut, and the answer's `applied` names the cut: `field` `probes`, the probes asked
  for and read, and `setting` `vector_method_threshold_documents`. A read that fails,
  or passes the 1 s limit of an index read, is answered by the scan, and the leg says
  `brute_force` for the namespace.

The documents whole-namespace scope of such a namespace answers the serving
`generation` (0 while the copy is read as one cluster), `clusters`, `fresh_rows` (the
last hourly count taken since the generation was served, or the count at its serve
before the first one), `recentre_due` (a split under way, a cluster past twice the
target rows, a generation below the serving one not deleted yet, or a cluster a purge
took rows from not re-centred yet) and `recall` as the check of the serving generation,
or of a build under way or failed, measured it (null while a ready build serves no
generation), with `phase`, and a `reason` and its `detail` sentence when the copy is
read as one cluster (`one_cluster`), when the build failed (`recall_check_failed`, or
`deletes_unapplied` after ClickHouse left the deletes of the rows it moved unapplied
for an hour), saying what searches read meanwhile, or while it waits for ClickHouse to
apply those deletes (`deletes_pending`). Its `ivf` block adds `clusters_capped_by`
(`router` or `sample_memory` when the clusters are fewer than the rows ask for),
`probes`, `codes_multiplier`, `checked_recall_strict` (ties not counted) and, for an
admin, the band of the coded copy's partitions the namespace shares. The command prints
the clusters on the scope's line, and under it one line of what they hold, with `upkeep
due` while `recentre_due` holds; the dashboard shows that line in the same words:

```text
  whole namespace: configured ivf; serving ivf, 240 clusters; ready
    ivf: generation 3, 240 clusters, probes 64, multiplier 50, recall 0.981 (strict 0.975), fresh tier 1,200 rows
```

An hourly pass moves the rows of no cluster into their nearest one once they reach
`LOOM_VECTOR_IVF_TARGET_CLUSTER_ROWS`, and splits a cluster past twice that in two, with
no read missing a row meanwhile. An erasure moves each cluster an erased row was in to
the mean of the rows left before it deletes them, and the other clusters keep theirs. A
purge of document versions, or a write's delete of its own chunks, records the clusters
it takes rows from, which the next erasure or hourly pass re-centres, so no centroid
keeps an erased vector. An erasure also deletes the centroids an earlier release's copy
back-fill trained and no search uses yet for any other namespace it touched, whose copy
is then read as one cluster; an erasure of a namespace deletes its centroids
([clusters of the coded copy](../architecture/clickhouse.md#clusters-of-the-coded-copy)).

## Warm and cold reads

The documents leg of a `knowledge.search` or `search.query` answer names how its vector
reads ran in `coverage.legs[].tier`: `cold` when one of the statements that ranked it
took `LOOM_VECTOR_COLD_READ_MS` (150) or more of ClickHouse's time, or a namespace read
its scan because its graph was cold ([warm-up](#warm-up-after-a-restart)), `warm` when
neither held. The field is absent when the search ran no vector read, as in
`search_mode: "lexical"`. A read whose vectors are not in the page cache or the vector
index cache reads them from disk, and a warm read of a large scan can take as long; set
the setting above the warm reads' slowest time on your largest namespaces.

```json
{ "leg": "knowledge", "state": "searched", "hits": 10, "tier": "warm" }
```

Every vector-ranked read sends `merge_tree_min_rows_for_concurrent_read` from
`LOOM_VECTOR_SCAN_CONCURRENT_READ_MIN_ROWS` (1024), so a scan of a namespace or a scope
smaller than ClickHouse's default of 163,840 rows reads on several threads. It returns
the same rows, except among rows tied on distance at its cut, where the split between the
threads decides which it keeps ([where there is a vector
index](../architecture/clickhouse.md#where-there-is-a-vector-index-and-why-not-elsewhere)).

## Settings

All are live settings ([configuration](../reference/configuration.md)).

| Setting                                      | Default       | Meaning                                                                                                                                                                                        |
| -------------------------------------------- | ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES`      | unset         | The bytes of each replica's vector index cache every graph may take, counted as loaded. Unset: 80% of the cache. `0` turns every index off.                                                    |
| `LOOM_VECTOR_INDEX_MEMORY_ORG_SHARE_MAX`     | `1.0`         | The share of the budget one org's graphs may take; past it only that org's builds are held.                                                                                                    |
| `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT`         | `2`           | Builds of an index that has never been ready running at once in the deployment; the others wait `queued`.                                                                                      |
| `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT_PER_ORG` | `1`           | Of those, builds of one org at once.                                                                                                                                                           |
| `LOOM_VECTOR_INDEX_PART_BUDGET`              | `2500`        | The active parts one index table may take (four times this for a managed ClickHouse service as a whole). A clustered namespace takes 8 partitions of the coded copy of its own only within it. |
| `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS`     | `200000`      | The live chunks from which a graph pays off; a dry run of `hnsw` below it warns, and past it a namespace that follows the default `hnsw` gets its graph ([above](#automatic-graph-builds)).    |
| `LOOM_VECTOR_METHOD_DEFAULT_DOCUMENTS`       | `hnsw`        | The default method of the documents class: `exact`, `codes_first`, `hnsw` or `ivf`.                                                                                                            |
| `LOOM_VECTOR_METHOD_DEFAULT_MEMORY`          | `codes_first` | The default method of the memory class: `exact`, `codes_first` or `hnsw`.                                                                                                                      |
| `LOOM_VECTOR_METHOD_DEFAULT_<CLASS>`         | `codes_first` | The default method of each other class (`CODE`, `CONVERSATIONS`, `ENTITIES`, `TRACKER`, `OTHER`): `exact`, `codes_first` or `hnsw`.                                                            |
| `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS`     | `2200000`     | The rows of one namespace past which its coded copy is clustered, the rows a clustered read's probes are cut to, and the most rows of the copies one search reads whole.                       |
| `LOOM_VECTOR_METHOD_THRESHOLD_<CLASS>`       | `1070000`     | The same for each other class. No read of this release uses them.                                                                                                                              |
| `LOOM_VECTOR_HNSW_EF_SEARCH`                 | `256`         | The graph's candidate list while a search reads it, at least the candidates the read asks for.                                                                                                 |
| `LOOM_VECTOR_HNSW_RESCORE_MULTIPLIER`        | `8.0`         | The candidates a graph or clustered read asks for per row of its page, at least 60, each rescored at full precision.                                                                           |
| `LOOM_VECTOR_FILTER_POSTFILTER_MIN_SHARE`    | `0.3`         | The share of a namespace's rows a search's filters, or the caller's label removals, must keep for the index to serve it.                                                                       |
| `LOOM_VECTOR_FILTER_FETCH_MULTIPLIER`        | `10.0`        | How many times its candidates a filtered index read asks for.                                                                                                                                  |
| `LOOM_VECTOR_INDEX_CANDIDATE_CEILING`        | `1000`        | The most candidates a graph read asks for; a search that needs more is ranked by the scan, and reads no clusters or coded copy either.                                                         |
| `LOOM_VECTOR_INDEX_READ_TIMEOUT_MS`          | `1000`        | The milliseconds a search's graph read may take, 100 to 5,000; a slower read is answered by the scan ([warm-up](#warm-up-after-a-restart)).                                                    |
| `LOOM_VECTOR_IVF_PROBES`                     | `64`          | Clusters a clustered read probes besides the fresh tier, unless its build's recall check raised them.                                                                                          |
| `LOOM_VECTOR_IVF_TARGET_CLUSTER_ROWS`        | `10000`       | The rows a cluster is trained to hold.                                                                                                                                                         |
| `LOOM_VECTOR_IVF_CODES_MULTIPLIER`           | `50`          | Codes a clustered read rescores, as a multiple of its candidates, unless its build's recall check raised it.                                                                                   |
| `LOOM_VECTOR_SCAN_CONCURRENT_READ_MIN_ROWS`  | `1024`        | Rows below which ClickHouse reads a range on one thread, sent on every vector-ranked read. `0` sends nothing, so ClickHouse's default applies.                                                 |
| `LOOM_VECTOR_COLD_READ_MS`                   | `150`         | Milliseconds of server time at which one statement of the vector or literal leg makes the leg's `tier` `cold`.                                                                                 |

With the budget at `0`, no server writes an index row or reads an index, a set of
`hnsw` or `ivf` is refused (`budget_exceeded`, the sentence says indexes are switched
off), and the index builds drop every index's storage about 90 seconds after they
read the setting. The chosen methods stay: with the budget unset or above `0` again
each index is built from nothing. What ClickHouse must be given for the index is in
[deployment](../operations/deployment.md#document-vector-index).
