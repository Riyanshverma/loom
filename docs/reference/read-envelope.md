# Read envelope

The read envelope is the set of fields a read answer uses to state what it covered, which
request options it served differently, where it was cut and the one call that reads the
rest. Each field keeps one name, type and meaning on every answer that carries it. An
answer carries only the fields its op has adopted, which the op's entry in the
[operations reference](operations.md) lists: the answers about another time carry
`coverage`, and `search.query`, `knowledge.search`, `memory.search`, `context.pack`,
`memory.get`, `memory.get_by_id`, `memory.list`, `memory.history`, `memory.record.query`
and `memory.record.history` always do. This page lists the fields, the coverage block and
its vocabularies, the summary sentence, the evidence fields every document hit carries, the
reply budget, and how `render_next` renders a continuation for each transport.

## Envelope fields

| Field                     | Type                    | Meaning                                                                                                                                                                                                                                                                    |
| ------------------------- | ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `coverage`                | object or null          | What the read covered and what it may leave out ([coverage](#coverage)).                                                                                                                                                                                                   |
| `applied`                 | list of objects         | Request options served differently from how they were asked.                                                                                                                                                                                                               |
| `truncated`               | boolean                 | The answer was shortened.                                                                                                                                                                                                                                                  |
| `cut`                     | object or null          | Where the reply was cut, what it left out and the call that reads the rest.                                                                                                                                                                                                |
| `ignored_args`            | list of strings or null | Request fields this server does not read.                                                                                                                                                                                                                                  |
| `namespaces_unread_count` | integer or null         | How many namespaces the request named that the read left out because the caller cannot read them or they do not exist, counted alike. Never the names. On `knowledge.get` with `links`: the caller's namespaces past the fan-out cap, whose links the graph does not read. |
| `set_changed`             | boolean or null         | The set a continuation reads changed since its first page.                                                                                                                                                                                                                 |
| `audience`                | string, absent if none  | The audience a content read was served for, as sent.                                                                                                                                                                                                                       |

An `applied` entry:

| Field       | Meaning                                                                                                               |
| ----------- | --------------------------------------------------------------------------------------------------------------------- |
| `field`     | The input field, or the read parameter derived from the request, that was limited, such as `probes`.                  |
| `requested` | The value the request sent, or the value derived for the read parameter.                                              |
| `served`    | The value the read used.                                                                                              |
| `setting`   | The setting that bounded it, when one did, by its settings field name, such as `knowledge_live_search_timeout_max_s`. |
| `reason`    | Why it was served differently, as a code, such as `no_query`.                                                         |
| `left_out`  | The `include_per_item` entry's count: the per-item items the caller may read that the read left out, 0 when none.     |

The `include_per_item` entry's `served` is `{items, rows}`: which per-item documents the
read served (`none`, `admitted`) and which rows carrying per-item entries (`none`, `own`,
`admitted`) ([which reads serve per-item
content](../architecture/access-lists.md#which-reads-serve-per-item-content)). Its
`left_out` counts what a read that served those documents would gather before its page
is cut. The count does not read their text, so it can differ from what a call that sends
`true` gathers where that read decides by the documents it found: a search that reads
its private namespaces first, and the wider width of the memory stack's knowledge
passages. `left_out` is `null` when the count is incomplete: a read of the count failed,
a read that counts did not finish (a `context.pack` section that failed or that its
`deadline_ms` cut), or another read of the call left per-item content out without
counting it.

`cut`:

| Field       | Meaning                                                                                                   |
| ----------- | --------------------------------------------------------------------------------------------------------- |
| `reason`    | `deadline`, `cap`, `limit`, `hub`, `nodes`, `reply_budget` or `transport_ceiling`.                        |
| `dropped`   | Items left out.                                                                                           |
| `clipped`   | Items served in part.                                                                                     |
| `remaining` | Items still to read, when known.                                                                          |
| `next`      | The call that reads the rest ([continuation](#continuation)). Absent when the connection cannot reach it. |
| `next_live` | The call that reads the rest of the live results.                                                         |

## Coverage

A block with `clock` set answers a read of another time: it carries the past-time fields
listed in [past-time reads](../features/memory/past-time-reads.md#coverage), and adds a
field of this table only when the field is set. A block without `clock` answers a read of
the present and always carries `complete`, `legs`, `sources`, `withheld`, `trimmed` and
`summary`; the other fields appear when set.

| Field                 | Meaning                                                                                                                                                                   |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `complete`            | True exactly when every selected leg was searched, every listed source is current, no source is named in `connect_to_read` or `source_withheld` and nothing was withheld. |
| `legs`                | One entry per corpus or source the read searched ([legs](#legs)).                                                                                                         |
| `sources`             | The sources the read drew on and how current each copy is ([sources](#sources)).                                                                                          |
| `sources_current`     | How many current sources the summary view left out of `sources`.                                                                                                          |
| `sources_more`        | How many more sources that are not current the summary view left out.                                                                                                     |
| `withheld`            | Items held back, counted by reason ([withheld and trimmed](#withheld-and-trimmed)).                                                                                       |
| `trimmed`             | Items a request option left out, counted by reason. A trim never makes the answer incomplete.                                                                             |
| `gaps`                | What a read of another time leaves out.                                                                                                                                   |
| `facet_counts_scope`  | Which items the answer's facet counts cover, such as the whole filter set.                                                                                                |
| `delegation`          | Set on a read a bot makes for a person under that person's delegation.                                                                                                    |
| `connect_to_read`     | Sources in scope the caller reads only once they connect and present their own account ([source notes](#source-notes-and-rechecks)).                                      |
| `source_withheld`     | Sources in scope an admin withheld until they acknowledge what the source exposes.                                                                                        |
| `rechecked`           | How many of the top hits the read rechecked live.                                                                                                                         |
| `recheck_unavailable` | The refs of served hits whose access could not be rechecked live. No view cuts it.                                                                                        |
| `source_notes_more`   | How many entries of `connect_to_read` and `source_withheld` the summary view left out.                                                                                    |
| `summary`             | The block in one fixed sentence ([summary sentence](#summary-sentence)).                                                                                                  |

Coverage counts only what the caller may read. A namespace the caller cannot read is
never named, and an item whose access list excludes the caller is counted nowhere.

### Legs

| Field                        | Meaning                                                                                                                                                                                                                                                                                                                        |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `leg`                        | `memory`, `knowledge`, `profile`, `conversations`, `tracker`, `catalog`, `skills`, `code`, `live`, `live:<name>`, `links_expand` (the linked items a search's `expand` adds to its hits: [expanding hits with links](../features/knowledge.md#expanding-hits-with-links)), a `context.pack` section's name, or `facet_counts`. |
| `state`                      | The leg state below.                                                                                                                                                                                                                                                                                                           |
| `reason`                     | A leg reason below, or the error code of a leg that failed.                                                                                                                                                                                                                                                                    |
| `hits`                       | Hits the leg returned, when it reports them. For `links_expand`, the hits the expansion gave linked items, counted before the reply budget, which may leave a counted hit with neither `linked` nor `linked_cut`.                                                                                                              |
| `ms`                         | Milliseconds the leg took.                                                                                                                                                                                                                                                                                                     |
| `retry_after_s`              | Seconds until a rate-limited or broken upstream takes the leg's next call.                                                                                                                                                                                                                                                     |
| `namespaces`                 | The readable namespaces a fan-out or scope limit concerns.                                                                                                                                                                                                                                                                     |
| `namespaces_more`            | How many more names the summary view left out of `namespaces`.                                                                                                                                                                                                                                                                 |
| `held_back`                  | `{count, reason}`: hits held back behind a leading answer.                                                                                                                                                                                                                                                                     |
| `vector`                     | `{namespace, method, skipped}` per namespace: the vector index method used, or why it was not.                                                                                                                                                                                                                                 |
| `rerank`                     | `{endpoint, state, reason}`: the second-stage reranker, `applied` or `skipped`.                                                                                                                                                                                                                                                |
| `lexical`, `literal`, `tier` | How the leg's word, literal and tiered reads ran.                                                                                                                                                                                                                                                                              |

A leg or a source leaves out its null fields. The documents leg's `lexical` says how its
keyword ranking scored: `exhaustive` (every posting or every chunk's text), `pruned` (the
postings that can reach the page) or `capped` (a sample of a namespace's postings, which
leaves the leg `partial` with `lexical_capped`); it is absent when no keyword ranking ran
([rank, then read rows](../architecture/clickhouse.md#rank-then-read-rows)). Its `literal`
says what the request's literal did: `filter` when every hit holds `contains`, `first` when
the literal leg ran and one of its matches leads the answer, `none` when it ran and none
leads, and `dropped` when it failed; it is absent when neither applied
([identifiers in the query](../features/knowledge.md#identifiers-in-the-query)). Its
`tier` says how its vector reads ran: `cold` when one of their statements took
`LOOM_VECTOR_COLD_READ_MS` (150) or more of ClickHouse's time, as a read whose vectors are
not in memory does, or when a namespace's vector index was passed over for its scan
because a ClickHouse replica had not loaded the index's graphs or a read of them was too
slow, else `warm`; it is absent when no vector read ran or none was measured
([document vector search method](../features/document-vector-search.md#warm-and-cold-reads)).

| State          | Meaning                                         |
| -------------- | ----------------------------------------------- |
| `searched`     | The leg ran to the end.                         |
| `partial`      | The leg ran over part of its scope.             |
| `cut_off`      | The leg stopped at a bound, such as a deadline. |
| `rate_limited` | An upstream budget or breaker stopped the leg.  |
| `unavailable`  | The leg failed.                                 |
| `skipped`      | The leg did not run.                            |
| `refused`      | The caller may not read the leg.                |
| `not_found`    | The leg names nothing that exists.              |

| Reason                    | Meaning                                                                         | Narrows |
| ------------------------- | ------------------------------------------------------------------------------- | ------- |
| `filtered_out`            | The request's filters leave the leg out.                                        | yes     |
| `no_query`                | The leg needs words to search.                                                  | yes     |
| `not_at_record_time`      | The leg has no past-time view.                                                  | yes     |
| `identity`                | The leg needs a user or session.                                                | yes     |
| `order_recent`            | The leg is not used when ordering by date.                                      | yes     |
| `audience`                | The read lost a namespace to its audience, or does not run for one.             | no      |
| `not_permitted`           | The caller may not read the leg.                                                | no      |
| `deadline`                | The leg ran out of time.                                                        | no      |
| `not_ready`               | The section's shared read had not finished when the other sections did.         | no      |
| `timeout`                 | The leg's call timed out.                                                       | no      |
| `hits`, `bytes`, `series` | A result, size or series cap was reached.                                       | no      |
| `breaker_open`            | Paused after repeated failures.                                                 | no      |
| `fanout_limit`            | Too many namespaces; `namespaces` names the readable ones left out.             | no      |
| `scope_ceiling`           | The scope is past its limit.                                                    | no      |
| `namespace_bound`         | A bound trimmed a `searched` leg; `namespaces` names those past it.             | no      |
| `not_configured`          | The leg is not configured.                                                      | no      |
| `sources_unread`          | Source states could not be read.                                                | no      |
| `access_lists`            | Too many access lists to check; the items of the rest are left out.             | no      |
| `cards_unread`            | Source cards could not be read.                                                 | no      |
| `lexical_capped`          | Very common words were ranked over a sample of the chunks.                      | no      |
| `owner`                   | The live source is a connected account, which no one except its owner may read. | yes     |
| `kind`                    | The live source's kind is not searched live.                                    | no      |
| `budget`                  | The org ran too many live legs at once.                                         | no      |
| `source_limit`            | The live source is past the limit of sources one search reads.                  | no      |
| `registration_refused`    | The live registration failed its checks.                                        | no      |
| `tier_mismatch`           | The live source's environment tier does not match this deployment.              | no      |
| `reach_unverified`        | The caller's access to the live source could not be verified.                   | no      |
| `credential`              | The live source's stored key could not be read.                                 | no      |
| `upstream_error`          | The live source answered with an error.                                         | no      |
| `mapping_changed`         | The live source's tool changed and needs approval.                              | no      |
| `namespace_unavailable`   | Namespaces being restored or erased were left out; `namespaces` names them.     | no      |
| `input_unavailable`       | A part this composite part reads from did not return.                           | no      |
| `input_empty`             | A part this composite part reads from found nothing.                            | yes     |
| `policy`                  | An access rule denies the leg.                                                  | no      |

A leg `skipped` for a reason that narrows was left out by the request: it is listed, but
not selected, so it never makes the answer incomplete. A corpus the request did not ask
for is not listed.

Under an audience ([reading for an audience](../architecture/sharing.md#reading-for-an-audience)),
a leg searched whole while the read lost a namespace to the audience is `partial` with
`audience`. The live leg searches no connected account: it is `skipped` with `audience`,
or `partial` with `audience` when the live sources' search operations of the namespaces
read were searched. The documents leg of `knowledge.search`, `loom_search` and
`context.pack`, and the memory leg of a `memory.search` or `loom_search` over the
caller's namespaces (`all_mine`), stay `searched`: their reads count what the audience
cut from their scope in `withheld.audience` ([withheld and trimmed](#withheld-and-trimmed)),
and a count above zero keeps the answer from being `complete`. Such a leg is `partial`
with `audience` when its count failed or was not sent, when the audience cut more of its
scope than the read's namespace limit, which leaves the rest uncounted, or any of the
scope of a search under a source filter, which counts none of it, when the audience
cost it what no count covers (mirrored copies, the memories of one user), or on a later
page of a memory search, which counts nothing. Every leg of a `loom_search` is `partial`
with `audience` when the audience cut the repository its code scope names, whose
documents and decisions no count covers, and every leg of one that names its
`namespaces` is when the request lost any namespace to the audience: no read counts a
name the audience cut. The marker holds no count and no name, and under an audience the
summary sentence names neither the marked legs nor the `audience` count, so the answer
says nothing of what the audience may not read. Every content read echoes the audience
in `audience`, left out when the request sent none: an answer without it was not
narrowed.

| `held_back` reason      | Hits held back because                             |
| ----------------------- | -------------------------------------------------- |
| `home_fact_leads`       | a fact of the addressed namespace leads the answer |
| `tracker_verdict_leads` | a duplicate-check verdict leads the answer         |
| `loom_output`           | they quote Loom's own earlier output               |
| `below_precision_floor` | they rank below the memory precision floor         |

A leg's `held_back` counts every hit it held back, under the reason that led; the
answer's `trimmed` counts the same hits, `below_floor` for those under the precision
floor and `answer_first` for the rest.

These reads list one leg per corpus:

| Read                    | Legs                                                                                          | States and reasons                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| ----------------------- | --------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `search.query`          | `memory`, `knowledge`, `profile`, `conversations`, `tracker`, `catalog`, `live`, those it ran | `partial` with `fanout_limit` (or `scope_ceiling` on memory) and the names left unread, with `lexical_capped` or `sources_unread` on `knowledge`, or with `timeout` on `live` when its own bound left sources unasked; `searched` on `catalog` with `namespace_bound` and the namespaces of its scope (the knowledge section's) past its line bound, `partial` with `fanout_limit` when the knowledge section's fan-out left names unread, naming those, and those past it, or with the error code when the question could not be embedded, still naming them; `cut_off` with `deadline` when the search's deadline stopped the leg, `timeout` when its own bound did; `unavailable` with the error code; `skipped` with `filtered_out`, `identity`, `no_query`, `order_recent`, `not_at_record_time`, `not_permitted` or `not_configured` |
| `conversation.search`   | `conversations`                                                                               | `searched`, or `partial` with `fanout_limit` and the names left unread                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `knowledge.search`      | `knowledge`                                                                                   | `searched`, or `partial` with `fanout_limit` and the names left unread, with `lexical_capped`, or with `sources_unread` when the source states could not be read                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `memory.search`         | `memory`                                                                                      | `searched`, or `partial` with `fanout_limit` (or `scope_ceiling`) and the names left unread                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `memory.get`            | `memory`                                                                                      | `searched`, or `partial` with `audience`; `hits` counts the rows served                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `memory.get_by_id`      | `memory`                                                                                      | `searched`, `hits` 1 for the row served and 0 for none; never `partial` with `audience`: the id's holders are judged under the audience, so a row held where it does not read answers as an id nothing holds                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `memory.list`           | `memory`                                                                                      | `searched`, or `partial` with `audience`; `hits` counts the rows served                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `memory.history`        | `memory`                                                                                      | `searched`, or `partial` with `audience`; `hits` counts the rows served                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `memory.record.query`   | `memory`                                                                                      | `searched`, or `partial` with `audience`; `hits` counts the rows served                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `memory.record.history` | `memory`                                                                                      | `searched`, or `partial` with `audience`; `hits` counts the rows served                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `context.pack`          | one per section the request asked for, in pack order                                          | `searched`; `partial` with `sources_unread` on `knowledge`; `cut_off` with `deadline` for a section the pack's deadline cut, or with `not_ready` for `mentor` or `namespace_health` when the other sections finished before its read did; `unavailable` with the error code; `skipped` with `filtered_out` under `reviewed_only`, with `identity` on `conversations` and `runs` under a narrowed request, or with `no_query` for a section without the words it searches by                                                                                                                                                                                                                                                                                                                                                                |
| `skill.list`            | `skills`                                                                                      | `searched`, or `partial` with `fanout_limit` and the names left unread                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `code.search`           | `code`, only when an audience cut some of its namespaces                                      | `partial` with `audience`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |

The sections of `context.pack` are `skills`, `other_namespaces`, `working_memory`,
`profile`, `namespace_health`, `namespace_guide`, `mentor`, `memory_stack`, `memories`,
`procedures`, `knowledge`, `conversations` and `runs`, each listed under its own name when
the request asked for it. The `vocabulary` section has no leg: it reads the namespace's
own terms, not a search. Neither has `private_notes`: a leg would tell every caller of a
section only one person is served. A request narrowed to one user or session does not run
`skills`, `other_namespaces`, `namespace_health` or `mentor`, which are not listed, nor
`conversations` or `runs`, which are listed `skipped` with `identity`. A section without
the words it searches by is listed `skipped` with `no_query`: `memories` outside a startup
pack, `procedures` without a situation or a query, `knowledge` without a query, and
`conversations` without a query word long enough to index.

`search.query` lists the tracker leg only to a caller who reads a tracker namespace, or
skipped under `reviewed_only` or a token scoped below the namespace, which run no tracker
discovery; it lists the live leg only when the request asks for live sources ([unified
search](../features/unified-search.md#sections-the-deadline-and-coverage)).

### Sources

| Field            | Meaning                                                      |
| ---------------- | ------------------------------------------------------------ |
| `name`, `kind`   | The source and its reader.                                   |
| `mode`           | How it is read: indexed, a rolling window, cached or live.   |
| `state`          | `current`, `behind`, `not_syncing`, `paused` or `unknown`.   |
| `last_synced_at` | When the source last synced.                                 |
| `lag_bound_s`    | Seconds the source may go unsynced and still read `current`. |

`search.query`, `knowledge.search` and `context.pack` list the active sources of the
namespaces their documents leg read: a source shown to every reader of its namespace,
and a mirrored source when the search read its mirror for the caller. That is every
viewer of the namespace for a shared source, the owner alone for a source a worker
syncs, and for a connected or crawled source while its owner's or operator's authority
holds. The listing is per source, as `knowledge.source.list` names every source: a
viewer whose access list admits none of a mirrored source's copies still sees the
source and its state, since the answer's completeness rests on it. A source is listed
under its own name, those that are not current first. The first rule that matches gives
its state:

| Rule                                                                                                                                                           | State                                 |
| -------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------- |
| Its assignment is paused.                                                                                                                                      | `paused`                              |
| It has no stored sync state, or the state cannot be read.                                                                                                      | `unknown`                             |
| A worker syncs it: `current` within a day of a verified healthy turn; `not_syncing` past a day, after a failed turn or when it needs a person; else `unknown`. | `current`, `not_syncing` or `unknown` |
| Its last turn failed, or its credential, owner or governance stopped it.                                                                                       | `not_syncing`                         |
| Its status is one this build does not know.                                                                                                                    | `unknown`                             |
| It never synced, or last synced longer ago than its bound, below.                                                                                              | `behind`                              |
| Otherwise.                                                                                                                                                     | `current`                             |

A source without a sync time never reads `current`. `lag_bound_s` is
`LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS` times
`LOOM_KNOWLEDGE_SOURCE_AGE_OBJECTIVE_FACTOR` (3 by default), rounded up, past which the
source reads `behind`, or for a source a worker syncs a day, past which it reads
`not_syncing`. A source that reads `not_syncing` keeps its bound; one that reads
`unknown` for a status this build does not know has none. Each server judges the
sources of a namespace when it reads them, with the sync interval as it is then, and keeps
the judged sources for `LOOM_RUNTIME_OVERRIDES_REFRESH_SECONDS`. The states are read
beside the search, one read at a time for each namespace, which every search that needs
it waits for. A read that fails or finds more than 10,000 active sources keeps no state
and leaves the documents leg `partial` with `sources_unread`; a read past that bound is
not sent again for the same namespaces until `LOOM_RUNTIME_OVERRIDES_REFRESH_SECONDS`
have passed. A search whose read is still running 100 ms after it answered, or at the
deadline of its section when that comes first, reports the same, and the read runs on to
keep the states for the next search. A worker turn that verifies its source drops the
states kept for its namespace, so the next search on that replica reads them again.

### Withheld and trimmed

| `withheld` reason     | Items held back because they are                                     |
| --------------------- | -------------------------------------------------------------------- |
| `unverified_copy`     | copies whose freshness could not be verified                         |
| `stale_copy`          | copies older than their source allows                                |
| `acl_stale`           | copies with a stale access list                                      |
| `audience`            | not readable by every member of the audience                         |
| `label`               | labelled for other readers                                           |
| `labelled_namespace`  | namespaces labelled for other readers                                |
| `changed_since_page`  | changed, or no longer readable, since a continuation's page was made |
| `unplaceable`         | outside their source's scope                                         |
| `recheck_unavailable` | past their source's recheck age, and the source gave no answer       |
| `screen`              | an answer the outbound screen blocked, or could not screen           |

`unverified_copy` and `stale_copy` count the copies of an assigned source that a ranked
read of the documents leg left out because no worker verified them within the bound,
`stale_copy` those past `LOOM_KNOWLEDGE_SOURCE_WORKER_COPY_MAX_AGE_SECONDS`. Each ranked
read counts the copies that rank ahead of the last row it serves, each document once: a
keyword ranking those that score at least its page's last hit, and one from a
namespace's postings, which leaves such copies out, ranks them from their text beside it
to count them; when that count fails, the page is still served and `degraded` names
`knowledge: withheld_copies_uncounted`. `acl_stale` counts a mirrored copy the caller's
access list admits but whose source's listing or group read is older than
`LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS`, and the source stays listed; a copy whose
access list excludes the caller is counted nowhere. The copies of a source whose listing
is past that bound are never searched for the answer: each ranked read of mirrored copies
counts them from one more read of its own, closed at the read's page size, so a source
that stopped syncing costs that read however many copies it holds. `recheck_unavailable`
counts the copies past their source's
[recheck age](../features/knowledge.md#a-sources-recheck-age) that the source, asked live,
gave no answer for; a copy the source no longer lets the caller open is counted nowhere.

`audience` counts the candidates of the namespaces the caller reads and the audience does
not, which a read under that audience serves none of: up to the read's namespace limit of
those namespaces, of the kinds its fan-out reads, or those inside the collection it
searches. A search under a source filter (`sources`, `kinds`) counts none of them: the
sources it selects are those of the namespaces it reads. Each ranked read of the documents
leg but the exact-key and rewrite ones counts the documents of those namespaces that rank
ahead of the last row it serves, each once, under `audience` alone, whatever the state of
their copies. A date ranking, a literal ranking or a keyword
ranking from text ranks them in the statement that ranks its page. A keyword ranking from
postings leaves them to one statement of their own beside it that ranks them from their
text, so the postings read only the namespaces served; when a page is ranked both ways,
each cut namespace is ranked once and counted against the merged page. The vector leg
ranks them in a read of their own, as it ranks the namespaces it serves: through the
vector index of each one whose index the request may read, by a scan of the others. It
counts those at or nearer than its page's last hit, and the namespaces it serves keep
their vector index. A search that reads in two passes, the private namespaces first and
the public ones when the first finds nothing close, ranks those namespaces in each pass
and counts them once, after the last, against the page the passes serve together. A
`memory.search` ranks those namespaces' memories with the fact leg of its main vector
search, scored in the search's own mode, and counts each one that ranks at or above the
pool's `top_k`-th hit, or every one when the pool is shorter. A count is what those
statements' windows held, a bound in neither direction: a window can hold more rows than
the page shows (a fused search, a reranker's head), a search that ranks again to fill its
page (a deeper fetch past rows it may not serve, a wider search behind a filter, a later
tier) counts against that deeper page, the keyword scores of the two passes of a
private-first search each come from their own pass's corpus statistics, the exact-key and
rewrite legs of a hybrid search read none of those namespaces, and no count reads live
sources or what a Postgres authority holds beyond the search copies. A count that fails, fails open in
part, is still running 0.25 seconds after the page it counts for is read, or is not sent
because the ClickHouse pool has no free slot for each statement it sends at once, leaves
the page served, names `knowledge: audience_uncounted` or
`memory.search: audience_uncounted` in `degraded`, and leaves the leg `partial` with
`audience`. An audience also costs a read what no count covers, and the leg is then
`partial` with `audience` too: the documents leg, the mirrored copies of the namespaces it
reads, when one of them holds an active mirrored source and the caller's own read would
serve mirrored copies; the memory leg, the memories of one user (`user_id` other than
`-`), when a namespace it reads holds one the search would serve. A `code.search` over
several namespaces or a repository group counts the lexical candidates of the namespaces
the audience cut, at most 200 each, and its `code` leg is `partial` with `audience`
whatever comes of the count; it names `code_index: audience_uncounted` in `degraded`
when the search runs no lexical leg (`legs="vector"`), when a statement of the count
finds the ClickHouse slots for best-effort work busy, or when the count fails or does
not finish inside the fan-out's deadline. Except for a symbol-shaped question or a
refused `pattern`, the count is a lower bound on what the search would have read there
whenever the vector leg would fill its pool of 200, and otherwise for a search without
`expand` ([audiences and code](../architecture/sharing.md#audiences-and-code)).

`labelled_namespace` counts namespaces, not items: the namespaces a read over several
left out because their caller reads every namespace of their default label and the
request's audience does not ([labels](../architecture/labels.md#reading-a-labelled-namespace)). It is
kept apart from `label`, which counts items, so a namespace and its rows never add up
to one number.

| `trimmed` reason | Items a request option left out                  |
| ---------------- | ------------------------------------------------ |
| `answer_first`   | held back by a leading answer                    |
| `below_floor`    | below the similarity floor                       |
| `no_created_at`  | without a creation date, on a creation-date read |
| `archived`       | archived                                         |

### Source notes and rechecks

A note in `connect_to_read` or `source_withheld` names a source in scope that served the
caller nothing:

| Field       | Meaning                                                                                                  |
| ----------- | -------------------------------------------------------------------------------------------------------- |
| `name`      | The source's name.                                                                                       |
| `namespace` | The collection that holds it, which the caller reads.                                                    |
| `link`      | `connect_to_read` only: the dashboard's Connected accounts page for the source's kind. Absent otherwise. |

A note carries no item of the source, no title and no count, and a source is listed once
per reason. Either list makes the answer incomplete. `recheck_unavailable` names only hits
the answer serves: each was admitted by its stored access list and is served as last
synced, so it leaves `complete` alone, and a hit the recheck found the caller can no
longer read is dropped with no trace in coverage. An answer served from several searches
follows one rule per search. Under a code scope, `search.query` and `knowledge.search`
carry the notes of the scoped repository's search beside the base search's whenever the
repository search answered, whether or not one of its hits is served, so a repository
source the caller must connect to read is named even when that search found nothing.
With `glossary`, `knowledge.search` carries the notes of the glossary's pass beside the
ordinary search's once a passage of the pass is served.

## Summary sentence

`summary` is written for a person, in fixed words built from counts and readable names. It
names legs and reasons in words; the codes stay in `legs`. Its clauses, each present only
when it has content:

```text
Searched memory, conversations. Partly searched: documents (source states could not be
read). Not searched: issues and releases (unavailable), live sources (cut off: ran out of
time). Skipped by the request: the profile (your filters leave it out). Behind: team-wiki.
Sync state unknown: shared-docs. Withheld until an admin acknowledges what the source
exposes: Handbook. Connect and present your account to read: Team wiki, Design docs
(https://loom.example.com/settings/connected-accounts?kind=wiki). Access to 1 hit could
not be rechecked live; it is served as last synced. Withheld: 2 unverified copies.
Trimmed by request options: 3 held back by a leading answer. An empty result is not
evidence of absence.
```

A block in which no selected leg was searched or partly searched opens with "Searched
nothing.", and one in which some were partly searched and none whole opens with its
"Partly searched" clause. Beside the `live` leg, a live source that was searched is
named only as "live sources"; one that was not is named on its own. A clause of sources
lists at most five names per state, then "and N more". The connect clause groups its
sources by link, since the sources of one kind share one, and names each link once after
at most five of its sources. The last sentence ends every answer that is empty or not
complete.

## Summary view

The summary view cuts a block until its JSON fits 1,000 characters or no cut is left. It
lists only the sources that are not current and counts the rest in `sources_current`,
lists a live source's leg (`live:<name>`) only when it was not searched, since the `live`
leg's state and hits stand for the others, and drops the `vector` entries that used the
configured method and were not skipped. While the block is too long it then cuts, in
order: `connect_to_read` and `source_withheld` to five entries each and then one, each
leg's `namespaces` to one name, `sources` to five and then one, each source to `name`,
`kind` and `state`, each `vector` list to its skipped entries, each leg to `leg`, `state`,
`reason`, `rerank` and its names, every remaining name, counting what it cut in
`source_notes_more`, `namespaces_more` and `sources_more`, and finally a skipped
reranker's `words`, keeping its `reason`. No cut touches
`recheck_unavailable`, so an agent can tell each served hit that was not rechecked. The
full view lists everything.

The bound holds for eight legs over 100 sources, three of them not current, where the
memory, document and conversation legs each stop at the fan-out limit over 200
namespaces, the document leg's reranker was skipped and the other five legs were
searched, and for a search whose 16 live sources
were all searched. No cut drops a leg or shortens the summary, which names every leg but
the live sources searched and up to five sources per state that is not current, so more
legs, legs that were not searched or long source names can keep a block above 1,000
characters.

## Evidence fields

Every document hit, from `knowledge.search` and from the document leg of `search.query`,
carries the same evidence fields beside its text. They say where the hit came from and
how far to rely on it. Each is computed from the reads the search makes for its page
(its legs, the page's documents, the lifecycle and the sources' sync state), and none is
filled with a guess. A value Loom does not know is `null`, and
no time earlier than 1971 is served: an upstream that sends 0 for an unknown time, or a
stored epoch, reads `null`.

| Field               | Type            | Meaning                                                                                                                                                                                                                                                                                                                 |
| ------------------- | --------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ref`               | string          | The hit's stable ref, `doc:` and 24 hex characters: the same namespace, address, chunk and document version give the same ref on every search. It names no stored address.                                                                                                                                              |
| `created_at`        | string or null  | When the item was created at its source, ISO 8601 in UTC; `null` when the source does not say.                                                                                                                                                                                                                          |
| `authority`         | string          | The grade an admin set on the hit's source (`primary`, `authoritative`, `corroborating`); `unrated` for a source with no grade and for a hit no source wrote.                                                                                                                                                           |
| `evidence`          | string          | `discovery`: the hit is a passage a search found, not the whole item.                                                                                                                                                                                                                                                   |
| `matched_by`        | list of strings | How the hit matched, the most exact first (below).                                                                                                                                                                                                                                                                      |
| `text_range`        | object or null  | Where the hit's text sits in the text `knowledge.get` serves of its document by default (below); on a hit `snippet_chars` cut, where the window it serves sits.                                                                                                                                                         |
| `rerank_score`      | number or null  | The score the reranker gave the hit; `null` when no reranker ordered it, or the reranker gives no score (`builtin:openai` orders without one).                                                                                                                                                                          |
| `ranked_by`         | string or null  | What ordered the hit (below).                                                                                                                                                                                                                                                                                           |
| `synced_from`       | object or null  | Where a copy a source wrote came from: the source's `name`, its `kind`, the host's `document_id` and `synced_at`; `null` for a hit no source wrote.                                                                                                                                                                     |
| `alternates`        | list of objects | The readable [copies](../features/knowledge.md#copies-seen-hits-and-one-hit-per-document) folded into the hit, each with its `ref`, `namespace`, `source_uri`, `chunk_idx`, `revision`, `title`, `synced_from` and `why`; absent when none did.                                                                         |
| `snippet_truncated` | boolean         | `true` when `snippet_chars` cut the hit's text to a window of its passage ([shaping a reply](../features/knowledge.md#shaping-a-reply)); absent otherwise.                                                                                                                                                              |
| `next`              | object          | The read that opens the hit's whole document: `knowledge.get` with its `source_uri` and `namespace`, and on a search about another time its `known_as_of` ([continuation](#continuation)). On a cut hit (`snippet_truncated`) whose `text_range` is known, the `knowledge.get` that reads its whole passage by `chars`. |
| `audience_label`    | string          | The audience the namespace that stores the item declares: `public`, `internal`, `members`, `personal`, `restricted:<namespace>`, `item_access`, `labelled`, or `unknown` when it could not be read ([result labels](../architecture/security.md#result-labels)).                                                        |
| `machine_authored`  | boolean         | True when the passage's stored author kind (`author_kind`) is `bot` or `agent`, or a program wrote a turn the hit cites, as its meeting's or chat's turn map stores the author.                                                                                                                                         |
| `source_class`      | string          | How the writer came by the text: `asserted`, `derived`, `external` or `imported`, which a document that stores no class, or one Loom does not know, also names.                                                                                                                                                         |
| `_meta`             | object          | `{ifc: {source_class, audience_label, machine_authored}}`, the hit's information-flow label, `source_class` `unknown` when empty.                                                                                                                                                                                       |

A search about another time (`known_as_of`) serves what its hits' documents say today
(`created_at`, `synced_from`, the item's author) and reads neither the hidden passages
of the version it found nor its sources' grades: its hits' `text_range` is `null` and
`authority` is `unrated`.

`knowledge.get` answers `created_at`, `authority` and `synced_from` of a live document
with the values a search hit of it carries, read by the same rules. A read at another
time or of one revision, and a deleted document's, leaves `authority` at `unrated` and
`synced_from` at `null`. Every read takes `created_at` from the metadata of the row it
serves whole; an answer of an earlier ingestion's passages (`as_recorded: "identified"`)
carries `null`.

`authority` is read on every search, so a grade an admin changes through
`knowledge.source.update` shows on the next search, and no stored chunk or vector is
written again. `synced_from.synced_at` is a string, `""` when unknown, never `null`; the
[knowledge page](../features/knowledge.md#searching) lists each kind of origin under imported copies.

`matched_by` lists each kind once, in this order:

| Kind      | The hit matched                                                                                                       |
| --------- | --------------------------------------------------------------------------------------------------------------------- |
| `literal` | the request's literal string (`contains`), which every hit holds, or an identifier of the query the literal leg found |
| `words`   | the query's words, in the BM25 leg                                                                                    |
| `meaning` | the query's meaning, in the vector leg                                                                                |
| `key`     | an identifier the query names, in the exact-key leg                                                                   |
| `title`   | the item's title; no leg of `knowledge.search` reports it                                                             |
| `filter`  | only the request's filters: a hit of a listing by date whose query holds no word and that sends no `contains`         |

A hybrid hit lists each leg that ranked it. A page served by one leg lists that leg's
kind, and a search ordered by date lists `words` when its query has words, else `literal`
under `contains` and `filter` without it.

`ranked_by` is `fusion` for a hit in the fused order, `rerank:<reranker>` for one the
reranker ordered, and `null` on a search ordered by date (`order: "recent"`). A reranker
orders the first `knowledge_search_rerank_top` hits, and `builtin:local` the first 30 of
them, or as many of those as its time fits; the hits after those keep the fused order and
read `fusion`. A reranker that scores its hits orders the ones it scored, even in the
fused order, and a hit its reply leaves out follows them in the fused order and reads
`fusion`.

`text_range` counts code points of the default text from 0, `char_end` exclusive, and
lines from 1, both ends inclusive: `line_end` is the line of the hit's last character.

`knowledge.get` reads that text by the same counts: `chars: {start, end}` with
`text_range`'s `char_start` and `char_end` serves the hit's text. Its answer carries
`body_total`, the characters of the whole text, `range`, the span the page serves, and
`complete`, `true` when the pages of the read, this one included, cover the whole text of
one version ([reading ranges and pages](../features/knowledge.md#reading-ranges-and-pages)).
An answer that found a document carries the same label fields as a hit, from the row it
read: `audience_label`, `source_class`, `_meta`, and `machine_authored`, true when the
document's stored author kind is `bot` or `agent` and `machine_authored: exclude` left
none of its text out, or when a program wrote a turn of a meeting or chat that shares a
character with `range`. Only a read with `include_turns` reads the turns' authors: without
it, a turn is not known to be machine-written. A read of several documents (`items`)
labels each item it finds the same way; a missing or deferred item carries no label.

| Field        | Meaning                                                                   |
| ------------ | ------------------------------------------------------------------------- |
| `char_start` | The first character of the hit's text.                                    |
| `char_end`   | The character after its last.                                             |
| `line_start` | The line its first character is on; `null` for a chunk that records none. |
| `line_end`   | The line its last character is on; `null` when `line_start` is.           |

The default read leaves out the passages an original file hid from its readers. Each cut
moves the text after it, so a hit keeps its range only while no such passage starts
before the hit's end, and is `null` otherwise. It is `null` too for a chunk whose
metadata records no `char_start`, for a chunk cut from another revision of the text than
the one the read serves (an older version's chunk a search finds before it is retired,
or a chunk that records no revision), for a chunk of an
[ingested file](../features/knowledge.md#ingesting-files), whose `locator` places it in
the source file instead, and for a hit whose document row was not read.

A hit of a meeting or chat also names the author of each passage it cites in
`locator.authors`, each `{name, at, permalink}` (`name` is `unknown` for a passage with
no speaker label), up to `knowledge_hit_authors_max`, and counts them all in
`locator.authors_total`. Any other hit whose source names the item's author carries that
one author.

## Reply budget

Every read op takes `reply_chars`, the most characters its reply may hold. The reply budget
is the lowest of:

- the call's `reply_chars`, from 1 to 1,000,000;
- the connection's `?reply_chars=` on the MCP URL ([endpoint](mcp.md#endpoint));
- over MCP, the live setting `mcp_reply_max_chars` (48,000 by default, from 8,000 to
  1,000,000), read on every call.

HTTP and the SDKs bound a reply only when the call sends `reply_chars`. Over MCP a reply is
measured as the larger of its text, as sent, and its structured content serialized with
non-ASCII characters escaped and, for Claude Code and Codex, fenced as those clients
receive it ([copied text](../features/provenance.md#copied-text-reaching-a-model)); over
HTTP, as the compact JSON body. A call's `reply_chars` that a lower bound replaced is named
in `applied` as `{field: "reply_chars", requested, served}`, with
`setting: "mcp_reply_max_chars"` when the transport ceiling replaced it, whether or not the
reply was then cut.

A reply over its budget is cut by its op's shape. The cut sets `truncated` and `cut`, whose
`reason` is `transport_ceiling` when `mcp_reply_max_chars` bound the reply and
`reply_budget` otherwise:

| Shape    | Ops                                                                                                                                                                                                                                                                                                                   | Cut                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `items`  | `search.query`, `knowledge.search`, `memory.search`, `conversation.search`, `code.search`, `code.bisect_candidates`, `decision.precedents`, `memory.demonstrate`, `procedure.match`, `knowledge.list`, `ops.capabilities`, `knowledge.outline`, `skill.get`, `ops.incidents`, `session.brief_list`, `knowledge.query` | First the knowledge hits of `search.query` and `knowledge.search` give up their `linked` items, the last hit first, each keeping a `linked_cut` with reason `reply_budget`, and then that `linked_cut` ([expanding hits with links](../features/knowledge.md#expanding-hits-with-links)); a reply that then fits is not cut, unless it is a page of [parked hits](#parked-continuation) that read only part of its list, which is cut as shed and names the rest in `next`. Past that, the last items in serve order are left out and counted in `dropped`. When not even the first fits, its longest text field (`content`, `content_excerpt`, `value`, `text`, `body` or `description`) is served in part, ending in `…[clipped: read the item by its address]`, and counted in `clipped`; a `next` that replays the call ([continuing a cut answer](#continuing-a-cut-answer)) resumes inside the clipped item, and any other `next` after it. A field rendered from a list's items is left out when the cut leaves out or clips one of them: the memory reader block and its instructions (`reader_block`, `reader_instructions`), the count of the document hits' copies (`dedupe_collapsed`) and the examples' `few_shot_block` of `memory.demonstrate`. A `search.query`, `knowledge.search`, `memory.search` or `conversation.search` cut parks the hits it leaves out and names the page that reads them in `next` ([parked continuation](#parked-continuation)), and so does a `code.bisect_candidates`, `decision.precedents`, `memory.demonstrate` or `procedure.match` cut. The live results of a `search.query` or `knowledge.search` answer come last in serve order: a cut leaves a live hit out whole, never clipped, and names the `live.query` call that pages the live hits it left out in `next_live` ([handles from a search](../features/live-queries.md#handles-from-a-search)). A `code.search` cut names the cursor of the first result it leaves out in its ranked pool ([a code search](#a-code-search-cut)). A `knowledge.list` cut names the call that reads on in `next` and in `next_cursor`, and sets `next_cursor` to null when it has none. An `ops.capabilities` cut names the call that lists the ops after the last one kept in `next` and in `next_cursor`, so every op is reachable over MCP. `knowledge.outline` serves its `section_content` first and then its `sections`, `document_anchors`, `document_marks` and `anchor_warnings`, and `skill.get` its `SKILL.md` (`content`, or `unserved_content` for a revision that is not published) and then its `files`, `unserved_files`, `operations`, `evidence` and `history`: a reply that the text alone overflows is cut inside the text, with every item left out. Both continue as [a cut answer](#continuing-a-cut-answer) does. So do `ops.incidents`, which serves its `incidents` and then its `objectives`, `session.brief_list`, which serves its `briefs`, and `knowledge.query`, which serves its `rows`. Each `knowledge.query` page holds the `row_ids` of the rows it holds, in their order. |
| `rows`   | `insights.query`                                                                                                                                                                                                                                                                                                      | The last rows are left out and counted in `dropped`, and `row_count` counts the rows served. There is no `next`: narrow `limit` or `sql`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `ranges` | `context.fetch`, `knowledge.source.live`                                                                                                                                                                                                                                                                              | The text is cut. A `context.fetch` cut names the call that reads on in `next` and in `next_offset`: by characters, the offset after the text served; with `pattern`, the matches whose line was served whole, and at least one. A `knowledge.source.live` cut keeps the rest of its `document` and continues as [a cut answer](#continuing-a-cut-answer) does, reading the resource again through its worker.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `self`   | `code.read`, `code.diagram`, `code.rename_plan`, `knowledge.get`, `knowledge.catalog`                                                                                                                                                                                                                                 | The op fits its answer to the budget as it builds it. The transport cuts only an answer that still does not fit, as it cuts any other read (below); a cut of a `code.read`, `code.diagram` or `code.rename_plan` answer has no `next`. A `knowledge.catalog` page names the call that reads on in `next` and `cut.next`: the same request at the `cursor` after its last entry. A `knowledge.get` page names the call that reads on in `cut.next`: the same range from `reply_offset`, the characters it has served, checked against `reply_set`, the version the first page read. Over MCP a page of text, and the graph a read with `links` serves beside it, are planned with the measure of the answer as the reply sends it: without the empty values the reply leaves out, unless the call asks to explain, comes through the assistant toolset or the answer nests deeper than a write accepts; with what the reply adds from the request (the clamp of `reply_chars`, the `include_per_item` entry, the audience echoed, the request's `degraded` notes, `ignored_args`, the namespace notes and each continuation as the listing names it, the graph's included); with the coverage sentence of a read at another time, which the text block writes on a line before the JSON; and, for a copied document, fenced: its fields, its text's fence and the line that explains the markers. A page of the passages of a past read is planned the same way, each passage as dumped and, for a copied document, fenced. The page leaves room for the mentor's hint. Over HTTP a page is planned as it is sent, unfenced and with every null. Each item of a read of several documents is measured as dumped on both transports, every null with it, beside the room the answer leaves for what the reply adds and, with `links`, for the least graph, measured as the graph is. A budget that leaves a page less than 256 characters of room, as the reply escapes the text, is refused with `reply_budget_too_small`, unless the rest of the span fits in it. A transport cut of a page's text leaves out `range`, `hidden_passages`, `bidi_controls`, `cut.next` and `cut.remaining`, and says `complete: false`; a cut of one of the page's lists counts the entries it leaves out in `dropped` and keeps the text, `range`, `cut.next` and `complete`. A `knowledge.get` read at a past time is paged the same way when its answer is the text (`as_recorded: "exact"`), and a passage at a time, never clipped, when it is the passages of an earlier ingestion (`identified`): `reply_offset` then counts passages and `reply_set` digests them.                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `whole`  | `audit.reads`, `content.screen`, `erasure.speaker_preview`, `memory.chain`                                                                                                                                                                                                                                            | Never cut, and refused over its budget: a page's `next` resumes after its last row, a host posts a screened text as served, a confirmation erases what a preview lists, and a chain's edges name its nodes.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |

Any other read is cut as `items` in its largest top-level list, or as `ranges` in its
longest top-level text when that is larger, each measured on the uncut answer; the
envelope's own fields are never cut. Its `next` replays the call from where the cut
stopped ([continuing a cut answer](#continuing-a-cut-answer)), except on the ops that are
never replayed, which are cut the same way and name no `next`. An answer that carries its
own `cut` (`knowledge.catalog`) keeps its `reason`, and its `dropped` and `clipped` add the
reply budget's.

The caller's own [private notes](../architecture/security.md#private-notes) in a
`memory.search`, `memory.list` or `search.query` answer take only the room the rest of the
reply leaves. A reply with no room for all of them is not cut for it: it holds those that
fit, and `degraded` names `private_notes_unread` when it has room for that too. The
`lessons` a code answer lists beside its rows take the same room: a reply with no room for
all of them holds the first that fit and adds the others to `lessons_left_out` when it has
room for that too. A task briefing's lessons are instead the items its cut pages ([a task
briefing cut](#a-task-briefing-cut)), and a symbol's are fitted to its own budget.

A reply that does not fit with one item kept, whole or clipped, or its text through its
first non-blank character, and a `whole` reply over its budget, is refused
`422 VALIDATION_FAILED` with `detail.reason` `reply_budget_too_small`. Whitespace is never
fenced, so a reply that names its continuation pages a text of whitespace alone by
characters, and the whitespace that leads a text when the page cannot hold the first
character after it, a page of it ending where it does; a budget too small for the page
after that whitespace, which holds the rest of the text whole when that fits uncut, else the
character with what it brings (its fence and the line on the markers), is refused for that
page. The refusal carries:

| Field             | Meaning                                                                                                                                                                                                               |
| ----------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `min_reply_chars` | The least budget that serves the reply with its `next`: a retry with it serves at least one item, whole or clipped, or text through its first non-blank character, or a page of the whitespace before that character. |
| `bound_by`        | The bound that set the budget: `call`, `connection` or `transport_ceiling`.                                                                                                                                           |
| `narrow`          | The input fields that make the reply smaller. `snippet_chars` is one of them only when the answer holds a document hit.                                                                                               |
| `next_step`       | What to do. Only a refusal bound by the call offers a larger `reply_chars`: a connection's value or the transport ceiling caps every call on its own.                                                                 |

Over MCP the refusal is an `isError` result with this body in `structuredContent`. A cut
or refused reply records no read receipt for an item it leaves out, and the ledger row of
the call records the budget (`args.reply_chars`), the cut (`args.cut`, as
`<reason>:<dropped>:<clipped>`, followed by `:<live>:<true|false>` when the cut left out
live hits: how many, and whether a live handle holds them) and, for a call that continues a cut, its position
(`args.reply_offset`), which `skill.usage` and `knowledge.reads` count no call by.

On a `?toolset=context` connection a fetch of several documents takes `reply_chars`, an
option the `context` listing of `loom_fetch` leaves out and serves when sent; the
documents past the budget come back `deferred`, and its `cut.next` reads them:

<!-- example: tool=loom_fetch toolset=context hidden=reply_chars -->

```json
{
  "items": [{ "source_uri": "docs/runbook.md" }, { "source_uri": "docs/oncall.md" }],
  "reply_chars": 8000
}
```

### Parked continuation

A `search.query`, `knowledge.search` or `conversation.search` reply cut by its budget parks
the hits it left out and names the call that reads them in `cut.next`: the same op with
`page` (`page/<id>@<offset>`), `org`, `namespace`, `query`, every other field the op
requires, those of `phrase`, `since`, `until` and `thread_id` the first
`conversation.search` sent (a build that takes no `page` validates the call by them), and
`reply_chars`. A relevance search never continues by replaying the call, which would rank
again: a write between pages would repeat or skip a hit. The parked list
holds the address of each document, conversation and tracker hit, never its text: a
document chunk's key at the version it was served at, a conversation turn's ref, a tracker
record's number in its tracker namespace and org. A record of a duplicate check is parked
with the check's reading of it (its relation, confidence, reasons, linked fixes by number
and release), which a page cannot compute again. A memory hit is parked as a
`memory.search` page parks it: the row with its identity, its version and its text. A
catalogue hit is parked by its card (its namespace, card type, index key and item key)
with how it matched, and holds no text. A live hit is not parked: `cut.next_live` names the
live handle that holds it. An answer at another time (`as_of` or
`known_as_of`) parks nothing, since a page reads today's rows: its cut names no `next`.
Neither does a `conversation.search` cut under a token scoped below the namespace: a page
reads a turn under the caller's reach, which cannot keep it to the token's user. The list
is kept for
`search_page_ttl_s` (1,800 seconds by default), under the caller's org, namespace and
identity, which the erasure of a namespace or a user covers as it covers a `memory.search`
page, and only the caller who made it can read it.

A page runs no search. Each parked hit is read again by its address, under the caller's
access at that time and the filters of the first call:

- a document chunk at the version it was served at. A chunk of the repository that a code
  scope added is read under the repository search's filters, which leave out the tags
  asked for, and a passage the glossary added under the glossary search's `match: any`.
- a mirrored copy only while its access list admits the caller.
- a memory row under the checks of a `memory.search` page.
- a tracker record while the caller reads its tracker namespace.
- a catalogue card as the caller is shown it then, in the namespaces the fresh search
  would read under the first call's `sources` and `kinds`.

A document chunk's write time met the first call's `since_seconds` when it was served, so
the page does not count that window back again. A hit that changed since, was removed or
excluded, or that the caller can no longer read is left out and counted in
`coverage.withheld.changed_since_page`. The others are served in the order of the first
answer, in the shape it served them in: a document hit with its `matched_by`, its
`ranked_by`, its `siblings_folded`, its `glossary_name`, the span `narrow_spans`
narrowed it to and the `alternates` the caller still reads, each read again as the hit
is, one that fails left out uncounted; a conversation turn with its `msg_id` and an
excerpt centred on the first call's words; a catalogue card with its `matched_by`. A duplicate check's records are served with the check's reading of each and
their linked fixes' titles as read now, under its verdict, or under `related` when none of
the records on the page is a duplicate. A page that serves none of its hits counts them
so and carries no `abstain_code`.

A section that cannot be read on a page, such as a tracker that does not answer, is listed
`unavailable` with the error code, as it is in a search, and its hits are not counted as
changed. A page of a `knowledge.search` with `include_hidden` is read only by a person over
HTTP, as the search is; for anyone else the documents leg is `refused`. Under
`lifecycle: exclude_archived` a page leaves out a hit whose source was archived after the
cut; when the archives cannot be read it serves the hits as `include` would and says so in
`applied`, as a search does.

Under a reply budget a page reads its list in two windows at most. The first holds as many
hits as the first answer kept, scaled by the page's budget against the first answer's, and
at least four. When some of them were withheld, the second holds four more for each one
missing. A page whose reply leaves hits out, or whose windows end before the list does,
names the rest of the same list in its own `cut.next`, even when the reply is within its
budget. With no budget a page reads the whole list. Each page counts the hits it withholds
among those it read, so when a page is cut again, a withheld hit it read past the cut is
counted again by the next page.

A `page` that is unknown, expired, made by another caller or for another op answers no
hits with `abstain_code: "page_expired"` and `coverage.complete: false`. `search.query`
then runs none of its sections. Over MCP the answer is an `isError` result whose text says
to run the search again, as is a `memory.search` page that answers `page_expired`.

A `memory.search` reply cut by its budget parks the hits it left out, each with its text,
its identity and its version, as a page of the same kind as its ranked tail, under the
filters its hits were kept by (`reviewed_only`, `since` and `until`, `entity_type`, the hard tag filter),
and names the call that reads it in `cut.next`: the call with that `page`. The page is read
with the checks of any `memory.search` page and runs no search, and a page cut again parks
its own dropped hits under the same filters, so every page of a reviewed-only search checks
its hits' reviews again. The first answer's `next_page` still reads the ranked tail after
the uncut answer, and the pages `cut.next` reads answer `next_page: ""`: follow `cut.next`
until a page names none, then the first answer's `next_page`. An answer at another time
(`as_of`, `known_as_of`) parks nothing and its cut names no `next`: a page reads each hit's
row as it is now, so it cannot serve a version of another time. Narrow it by `top_k` or
`bodies`.

A `decision.precedents`, `memory.demonstrate` or `procedure.match` reply cut by its budget
parks the memory search hit of each item it left out as a `memory.search` page parks it,
marked as the op's own, and names the call that reads it in `cut.next`: the call as sent
with that `page`. A page runs no search and asks no model. Each hit passes the checks of a
`memory.search` page and is built into its item again as the op builds one: a precedent
from its decision record and its writer's live row, an example from its labels, a
procedure from its row, with the goal similarity the first call measured. A precedent of a
namespace the first call named is read while the caller may still read that namespace. A
hit the caller no longer reads, or one written again since the cut, is left out and counted
in `degraded` (`<op>: changed_since_page (…)`), and so is an item the op would no longer
serve, such as a decision without an outcome under `with_outcome_only`, though uncounted. A
`memory.demonstrate` page serves its examples and their `few_shot_block` with no vote: the
first answer's vote counted them. A page that is unknown, not yet stored, expired or another
op's answers no items and says so, so an empty page is not read as the end of the list:
`memory.demonstrate` abstains with `abstain_reason: "page_expired"`, and
`decision.precedents` and `procedure.match` note `<op>: page_expired (…)` in `degraded`.
Run the call again without `page`. A `memory.search` or `search.query` sent such a page
answers `page_expired`.

A `code.bisect_candidates` reply cut by its budget parks each candidate it left out by its
PR number, with the place the bisect read it from (the tracker bound to the code
namespace, a linked tracker, or the repository's own PR ledger) and the candidate as it
was served, whose score, matches and marks a page cannot compute again. Its `cut.next`
names the op with `page`, `org`, `namespace` and `reply_chars`. A page runs no scan,
rerank or model call: it reads each PR again by number where the bisect read it, a
tracker's while the caller still reaches that tracker through the code namespace, and
serves the candidate as parked with its title as read now. The later PRs that name a
candidate as the cause (`named_cause_by`) were read in the tracker bound to the code
namespace, and a page serves them only while the caller still reaches that tracker. A
candidate whose PR is not found, or whose tracker the caller no longer reaches, is left out
under the cause `changed_since_page`; a tracker that does not answer adds
`tracker_unavailable`. A page that serves no candidate answers `verdict: "unknown"`, since
what it left out is not known to be clear of the bug, and a page that is unknown, expired
or made by another caller answers `verdict: "unknown"` with the cause `page_expired`.

The memory section of `search.query` carries its own `cut`, with `reason: "limit"`, when
`memory.search` ranked more hits than it served. Its `next` reads the section's next page.

On a `?toolset=context` connection a search bounds its reply and reads on with the page
its `cut.next` names:

<!-- example: tool=loom_search toolset=context -->

```json
{ "query": "export failures", "reply_chars": 6000 }
```

<!-- example: tool=loom_search toolset=context -->

```json
{ "page": "page/3f2a47067122d1c0e5b4@8", "query": "export failures", "reply_chars": 6000 }
```

### A code search cut

A `code.search` reply cut by its budget names the call as sent in `cut.next`, with the
`cursor` of the first result it left out in the ranked pool its results came from, and
leaves out the answer's own `next_cursor` and `has_more`, which that page's continuation
reads past. A pool that held no more than the page names no cursor of its own, and the cut
stores it then. The page is read as any cursor page of the search is: the pool's units by
their keys, with no leg run and no model asked, and its own `next_cursor` reads on. A
cursor whose pool expired runs the search again, as any cursor does, and says so in
`as_of.page_fallback`. A symbol route ranks no pool, a search of several namespaces keeps
none and a deployment with cursors off stores none: the cut of such an answer names no
`next`.

### A task briefing cut

A `code.context_pack` reply cut by its budget serves its `context` and then its `lessons`,
and its `cut.next` replays the call from a position, as any replayed op's does
([continuing a cut answer](#continuing-a-cut-answer)). A task briefing starts from a
`code.search` for the task, which may ask a model and can rank other hits on another call,
so the cut parks the hits that search found, each by its key and line span with no text,
and the `next` sends the page's handle in `page` beside the replay's fields. A call with
`page` runs no search and asks no model: it reads each parked hit again by its key, a chunk
under the embedding model the search read and a symbol at its path, and builds the
briefing from the hits the index still holds, in the order the search ranked them, each
with the line span the first page served. A chunk hit is left out once its own text, scope
or path changed or it was removed, and a symbol hit once its name or signature changed or
it is no longer defined at that path: a chunk whose file changed elsewhere, or a symbol
whose body was rewritten, is kept. A replay whose briefing differs from the first page's
says `set_changed: true`. A task whose search found nothing is answered the repository map,
and its cut parks the empty list, so its replays serve the map with no search. A `page`
that is unknown or expired answers an empty `context` with `source: "task"`, and `degraded`
says `code.context_pack: page_expired (…)`: run the call again without `page`. A briefing
of a pull request or of the map of a call with no task runs no search, so its cut parks
nothing and its replays build it again. A page whose list cannot be stored is cut with no
`next`, as a parked search's is ([continuing a cut answer](#continuing-a-cut-answer)). The
page is kept for `search_page_ttl_s` under the code namespace and the caller's identity,
and a search sent its handle answers `page_expired`.

### Continuing a cut answer

A cut reply names the call that reads the rest in `cut.next`. A `rows` reply counts the
rows it left out instead, a `code.read`, `code.diagram` or `code.rename_plan` answer names
what it left out in its own fields, and a connection that cannot call the op gets no
`next` ([continuation](#continuation)). A relevance search whose parked page cannot be
stored is cut with no `next` too, and its `degraded` says so
(`<op>: cut_next_dropped (<error kind>)`): no page reads the hits it left out, so run the
search again. A `search.query` listed by date then keeps `knowledge.cut`, whose `next`
still lists the documents after the page. A cut whose live handle cannot be stored names
no `next_live`, and its `degraded` says so (`<op>: live_handle_unstored`). The cut of an
op that is never replayed names no `next` either: narrow the call instead.

| Never replayed                                                                                                        | Why                                                                                                                                                                                                               |
| --------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory.ask`, `memory.brief`, `code.ask`, `tracker.duplicate_check`, `namespace.tune`, `context.pack`, `memory.stack` | Each call may ask a model, to answer, to expand a query, to rank or to draft, and `memory.ask` credits the memories it cites: a replay would pay, credit and answer again, and a ranking can differ on each page. |
| `code.repo.remote_branches`, `tracker.source.inspect`                                                                 | The call carries a credential, which a `next` would send back.                                                                                                                                                    |
| `skill.check`, `memory.instructions_plan`                                                                             | The call is the content it checks, a skill's folder or a repository's instruction files, which a `next` would repeat on every page.                                                                               |

Follow `next` as given until a reply carries none: every item is served once, and each
character of a text once. A replay (below) reads on inside a clipped item, so each of its
characters is served once too; a parked page or an op's own continuation reads on from the
item after it, so read a clipped item by its address.

An op with no parker or continuation of its own continues by replaying the call; its own
cursor, if it has one, stays and reads the page after the uncut answer. Its `next` is the
call as sent with three more arguments: `reply_offset`, the positions of the uncut answer
earlier pages served (the characters of its leading text, then its items in serve order),
`reply_item_offset`, the characters of a clipped item they served, and `reply_set`, a
digest of the uncut answer. The handler answers as before, and the reply is served from
that position, under a budget or with none. These fields are not for a caller to set: MCP
listings leave them out, and only a `next` sends them. Since a `next` repeats the call, a
large call spends its length on every page, and a call whose arguments take more than half
its page, with no room left beside them for one item or the least page of its text (through
its first non-blank character, or a page of the whitespace before it), is cut with no `next`
rather than refused, except a text of whitespace alone, which is refused for the page that
holds its `next`. A replay whose answer digests otherwise than the first page's is still
served from its position, with `set_changed: true`: the answer changed between pages, so an
item may be repeated or missed. The digest leaves out an item's age, which each call counts
anew (`age_s` of `ops.incidents`, `age_seconds` of `session.brief_list`), so a page of an
unchanged answer serves the age as of its own call with no `set_changed`. A replay is
answered under the caller's own token, so a `next` another caller sends answers that
caller's result, with `set_changed` when it differs.

An op's own cursor (`memory.search`'s `next_page`, another op's `next_cursor`) stays on a
cut page and reads the page after the uncut answer: follow `cut.next` first, then the
cursor. For `memory.search` that is the first page's `next_page`: the parked pages its
`cut.next` reads answer `next_page: ""`. A cut with no `next` leaves the cursor past the
items it left out, so paging by the cursor skips them: read them by narrowing the call.
A `code.search` cut that names a `next` leaves its `next_cursor` and `has_more` out
([a code search cut](#a-code-search-cut)).

## Continuation

`next` holds the one call that continues or completes a read as an op and its arguments
(`NextCall`). `server.transport.next_render.render_next` renders it for the connection
that asks:

| Connection                           | Rendered as                                                            |
| ------------------------------------ | ---------------------------------------------------------------------- |
| HTTP                                 | `{"op": "<op>", "arguments": {...}}`                                   |
| MCP, the op's tool listed            | `{"tool": "<the op's tool>", "arguments": {...}}`                      |
| MCP, the op routed through `loom_op` | `{"tool": "loom_op", "arguments": {"op": "<op>", "arguments": {...}}}` |
| Anything else                        | absent: the cut keeps its counts                                       |

Anything else is an op the server does not know or, on MCP, a write on a read-only
connection, or an op whose tool the listing does not carry and that `loom_op` does not
route, as for an op hidden from MCP. A listing that carries a hidden op's tool, as the
`assistant` toolset carries `memory.search`, renders it as that tool. The call names no
tool: the tool comes from the operation registry, so a continuation names only what the
connection can call.

HTTP serves each continuation as the op answers it, `{"op", "arguments"}`. An MCP result
renders each continuation its op's output declares (a document hit's `next`, a cut's
`next` and `next_live`) for the listing of the connection's URL (`?toolset=` and
`?schema_profile=`), whose `tools/list` names the same tools. Nothing else is read: a
string under `next`, such as a memory hit's or a refusal's next step, and JSON a caller
wrote, such as a task's `brief`, are left as they are.

Over MCP a document hit, and a `knowledge.get` answer, leaves out its evidence fields at
their documented default ([results](mcp.md#results)). A document hit also leaves out its
`next` when that is the read of its own whole document, `knowledge.get` with its
`source_uri` and `namespace`, except on a compact-shaped profile. HTTP keeps both. On
`?schema_profile=full` each tool's `outputSchema` declares a continuation as rendered,
`{tool, arguments}`, and also accepts `{op, arguments}`, as a previous build serves it
during a rolling upgrade.

## Related

- [Past-time reads](../features/memory/past-time-reads.md#coverage)
- [Read envelope architecture](../architecture/read-envelope.md)
- [MCP](mcp.md)
