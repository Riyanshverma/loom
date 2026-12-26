# Unified search and context packs

`loom_search` searches memory, profile, knowledge, past conversations and readable issues and PRs across the
caller's namespaces in one round trip. `context.pack` builds the bounded bundle an agent loads at the start of a task. This page covers how they combine
the per-plane searches. How each plane ranks is on its own page: [search and ask](./memory/search-and-ask.md),
[knowledge](./knowledge.md), [conversations](./conversations-and-sessions.md).

## `loom_search`

`loom_search` is the MCP tool for the registry op `search.query`. It is listed in every MCP toolset. Over HTTP and the
SDKs the op returns the same sections without the MCP text summary ([below](#searchquery-over-http-and-the-sdks)).
One call runs these legs in parallel:

```mermaid
flowchart LR
  Q["loom_search(query)"] --> NS["namespaces: home first, then the caller's memory-kind namespaces"]
  NS --> M["memory.search (reader render, paging, quality filter; + the scoped repository's decisions)"]
  NS --> K["knowledge.search (+ the scoped repository's docs)"]
  NS --> P["profile sections (words, then meaning)"]
  NS --> C["conversation.search"]
  Q --> T["tracker search (duplicate verdict for scoped defect reports)"]
  M --> F["floors and home-fact-first"]
  K --> F
  P --> F
  C --> F
  T --> F
  F --> R["one response: tracker?, memory, knowledge, profile, conversations"]
```

| Leg           | What runs                                                                                                                                                                                                                                                                                                                            | Kept when                                                                                                                                                                                                             |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Memory        | `memory.search` over every author with `render="reader"`, `paging=true`, `quality_filter=true`, `short_summaries=true`; under a code scope also the `decision` memories in the scoped repository's trunk code namespace, when the caller may read it (1.5 s bound).                                                                  | The hit clears the precision floor (below).                                                                                                                                                                           |
| Knowledge     | `knowledge.search`; under a code scope also the scoped repository's docs (1.5 s bound). Leaves out rules promoted for another agent (tagged `agent:<other>`); see [extraction](./memory/extraction.md#rules-the-assistant-states-about-itself). A [noise section](./knowledge.md#searching) ranks below the hits close to the query. | Similarity ≥ `min_similarity`, else `LOOM_MCP_LOOM_SEARCH_KNOWLEDGE_MIN_SIMILARITY` (0.30), a literal match, or under the default `literal: "auto"` a match by words or by key ([literal filters](#literal-filters)). |
| Profile       | Profile sections in scope, matched by words, then by cosine against `label` + value.                                                                                                                                                                                                                                                 | A word match, or cosine ≥ `LOOM_MCP_LOOM_SEARCH_PROFILE_MIN_SIMILARITY` (0.38).                                                                                                                                       |
| Conversations | `conversation.search` over every author, words and meaning fused; with `contains` the turns holding it, newest first; words alone with `recipe` `verbatim`.                                                                                                                                                                          | A word match (BM25) or cosine ≥ `LOOM_CONVERSATION_SEARCH_MIN_SIMILARITY` (0.30).                                                                                                                                     |
| Tracker       | `tracker.similar` over readable tracker namespaces. A defect-shaped query under `X-Loom-Code-Scope` uses the duplicate check. One shared 3 s budget includes namespace discovery.                                                                                                                                                    | General matches cite their issue or PR and tracker namespace; a duplicate verdict leads.                                                                                                                              |

### Sections, the deadline and coverage

Each corpus is a section, and every section the request selects runs at once under one deadline: what is left
of the op's latency budget (`ops.capabilities` publishes it) less 300 ms for assembling the answer, and never less
than 500 ms after the request's preparation (the namespaces, the tracker discovery and the knowledge scope). The
budget leaves out waits on model providers and live sources, a call still in flight included, so a slow embedder,
reranker or connected source moves the deadline out. A `builtin:local` reranker's wait for the process's one
inference slot is Loom time and does not move it, though the inference it waits behind does when the request's
other section runs it: a section stops that wait 500 ms before the deadline as it then stands, keeps its fused
order, names `busy` in `degraded` and answers with its hits. It answers so at once when it gets no turn at the
slot ([local reranker turns](../architecture/llm-architecture.md#local-reranker-turns)). The 500 ms window counts
wall time, so while what is left of it exceeds what is left of the budget less 300 ms, the deadline falls during a
wait on a model provider too, down to that budget's part, and once that part is spent a rerank that outlasts the rest of
the window is cut with none of the section's hits. A section
still running at the deadline is cancelled, its ClickHouse statements stop, and it answers
`{"results": [], "cut_off": "deadline"}`; the sections that finished are served, and the answer leaves within
250 ms of the deadline. The knowledge section's last check of its mirrored items, which runs once every section
answered, keeps to the same deadline: cut there, none of its hits is served. On such a read the sections stop
250 ms before the deadline, so that the check keeps its time, and 250 ms after the preparation at the least. A call
with no request budget waits for every section.

`sections` names the corpora to search: `memory`, `knowledge`, `profile`, `conversations`, `tracker` and `catalog`
(the [catalogue cards](#catalogue-cards)), every one when unset, the catalogue cards on a first page only. A corpus
left out is not searched, answers `{"results": [], "skipped": "sections"}` (the tracker and catalogue sections are
absent) and is not listed in `coverage`. `live` is asked for by its own argument.

`coverage` lists one leg per corpus searched, in that order ([read envelope](../reference/read-envelope.md#legs)):

| State         | When                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| ------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `searched`    | The section answered; `hits` counts the hits it serves.                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `partial`     | A namespace limit left readable namespaces unread, named in `namespaces`: `fanout_limit` for the fan-out (below), or `scope_ceiling` on the memory leg. The live leg when some of its sources served hits and others did not; each source's own leg says why.                                                                                                                                                                                                                                                        |
| `cut_off`     | `deadline` when the search's deadline cancelled the section, or a live source's leg missed the live deadline; `timeout` when its own bound did, such as the tracker search's.                                                                                                                                                                                                                                                                                                                                        |
| `unavailable` | The section failed, or a live source failed or its hits failed their check before the answer; `reason` is the error code, such as `BACKEND_UNAVAILABLE` or `INTERNAL_ERROR`, or the live source's reason.                                                                                                                                                                                                                                                                                                            |
| `skipped`     | The section cannot answer the request: `filtered_out` under `reviewed_only`, `entity_type` or a literal filter the section cannot apply ([literal filters](#literal-filters)), `identity` for conversations and the tracker under a token scoped below the namespace, `no_query` for conversations without words or a `contains`, `not_permitted` for live sources the caller may not search, `not_configured` for live sources when the caller has none connected and reads no live source with a search operation. |

The answer is `complete` when every leg it lists was searched or skipped for a reason the request gave, every
source it lists is current, no source is named in `connect_to_read` or `source_withheld` and no copy was withheld; a
trim never makes it incomplete. The `tracker` leg is listed
only to a caller who may read a tracker namespace, except under `reviewed_only`, `entity_type`, a literal filter or a
token scoped below the namespace: no tracker discovery runs then, and the leg is listed skipped either way.

The knowledge leg also says how its keyword ranking scored (`lexical`: `exhaustive`, `pruned` or `capped`, the last
leaving it `partial` with `lexical_capped`). `coverage.sources` lists the active sources of the namespaces the
knowledge section searched with their sync state (`current`, `behind`, `not_syncing`, `paused` or `unknown`), read
beside the search; when those states cannot be read, or are still unread 100 ms after the search answered or at the
section's deadline when that comes first, the knowledge leg is `partial` with `sources_unread`.
`coverage.withheld` counts the readable copies the knowledge section left out for their state: `unverified_copy`
and `stale_copy` for an assigned source's copies no worker verified in time, `acl_stale` for a mirrored copy whose
access list is past its age bound. `coverage.trimmed` counts the hits the answer-first rules held back and, under
`below_floor`, the knowledge hits below `min_similarity` or `LOOM_MCP_LOOM_SEARCH_KNOWLEDGE_MIN_SIMILARITY`, which the
knowledge section counts in `below_floor_dropped` ([read envelope](../reference/read-envelope.md#sources)); a literal
match is never one of them, nor under the default `literal: "auto"` a match by words or by key
([literal filters](#literal-filters)).
`coverage.connect_to_read` names the sources in scope the caller reads only once they connect and present their own
account, with a link to the Connected accounts page, and `coverage.source_withheld` the sources an admin withheld;
each note names a source, never an item of it or a count. `coverage.recheck_unavailable` names the served hits whose
access could not be rechecked live, which leaves the answer complete. The knowledge section carries the notes of the
search whose hits it serves, the wider search's when it searched again past rules promoted for another bot, and, under
a code scope, the notes of both the base search and the scoped repository's search
([source notes](../reference/read-envelope.md#source-notes-and-rechecks)). An empty answer, or one that is not
complete, ends its summary with "An empty result is not evidence of absence."; the `loom_search` description tells an
agent to read `coverage.summary` before it says nothing exists.

A memory, knowledge, profile or conversations section that fails returns `{"error": ..., "results": []}` under its own
key and is named in `degraded` as `loom_search: <leg>_leg_dropped` with the reason, as is a section the deadline cut;
the other sections still answer. A tracker search that fails, times out or finds its tracker unavailable leaves
`tracker` out, sets the tracker leg's state and is named in `degraded` as `loom_search: tracker_leg_dropped` with the
reason ([degraded answers](../reference/http-api.md#degraded-answers)). The text summary adds a `Degraded:` line that
lists these notes. In a general search over several tracker namespaces, one that fails or is unavailable adds a
`loom_search: tracker_dropped` entry, which names no namespace; the `tracker` section's `namespaces` lists the ones
that answered, and their matches stay.

| Argument             | Meaning                                                                                                                                                                                                                                                                                                                  |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `query`              | The question, searched in every section. A query with no word (no run of letters or digits), the empty one included, lists newest first under `contains` or a filter and is refused without one ([an empty query](#an-empty-query-and-the-order-by-date)).                                                               |
| `contains`           | Exact text every hit must hold (an error string, a flag), 1–200 characters; past-session turns holding it are listed newest first ([literal filters](#literal-filters)).                                                                                                                                                 |
| `contains_whole`     | Default false. With `true`, match `contains` only as a whole identifier, as `knowledge.search` does.                                                                                                                                                                                                                     |
| `match`              | `any` (default) or `all`: keep only the documents holding every word of the query, at most 32 words.                                                                                                                                                                                                                     |
| `uri_prefix`         | Up to 8 address prefixes: keep only the documents under one of them.                                                                                                                                                                                                                                                     |
| `sources`            | Up to `search_sources_max` source names (32 by default): keep only the documents of these sources, their mirrored copies included. The sections that hold no source's documents are skipped ([sources, kinds and dates](#sources-kinds-and-dates)).                                                                      |
| `kinds`              | Up to `search_sources_max` source kinds: keep only the documents of sources of these kinds, or the chunks that hold a term of the query under a key kind a source declares ([searching by key kind](./knowledge.md#searching-by-key-kind)). Sent with `sources`, a source must hold both.                                |
| `date`               | `modified` (default) or `created`: the date `since` and `until` compare. Under `created` a document that records no creation time is left out and counted in `coverage.trimmed.no_created_at`.                                                                                                                           |
| `order`              | `relevance` or `recent` (newest first). Unset, a query with a word is ranked by relevance, and one with no word is listed newest first under `contains` or a filter ([the order by date](#an-empty-query-and-the-order-by-date)).                                                                                        |
| `literal`            | `auto` (default) or `off`: look the query's identifiers up in the documents and rank a document holding one first ([identifiers in the query](./knowledge.md#identifiers-in-the-query)).                                                                                                                                 |
| `min_similarity`     | 0–1: the similarity under which the knowledge section leaves a hit out; unset uses `LOOM_MCP_LOOM_SEARCH_KNOWLEDGE_MIN_SIMILARITY`, and 0 serves the hits `coverage.trimmed.below_floor` counts.                                                                                                                         |
| `top_k`              | Default 5, 1 to `search_top_k_max` (100 by default); a larger value is refused naming the setting ([sources, kinds and dates](#sources-kinds-and-dates)).                                                                                                                                                                |
| `sections`           | The corpora to search ([above](#sections-the-deadline-and-coverage)); unset searches every one, the catalogue cards on a first page only.                                                                                                                                                                                |
| `coverage`           | `summary` (default) keeps the coverage block within 1,000 characters, counting cut names in `namespaces_more`; `full` lists every leg, source and namespace.                                                                                                                                                             |
| `tags`               | Filter memory and knowledge rows carrying any of them; profile, conversations and tracker search ignore tags. Coding-session rows carry `project:<folder>` and `repo:<id>`.                                                                                                                                              |
| `tags_every`         | Default false. Keep the rows carrying every one of `tags` instead of any one.                                                                                                                                                                                                                                            |
| `exclude_tags`       | Up to 64 tags: leave out the memory rows and documents carrying any of them ([tag filters](#tag-filters)).                                                                                                                                                                                                               |
| `recipe`             | `fast`, `balanced`, `quality`, `verbatim`, `code`, `temporal`, `graph`.                                                                                                                                                                                                                                                  |
| `bodies`             | What each memory hit carries. Unset: the write-time clip (a summary row its head) at every `top_k`, whatever `bodies` the namespace's `retrieval_defaults` set; `excerpt` (200 characters; a decision or constraint row as stored), `full` (the clip), `unit`, `none`. Document hits keep the matched passage.           |
| `body_budget_tokens` | 200–32,000 tokens `bodies: "unit"` spends on whole values; unset uses `memory.search`'s 4,000. Over MCP it is served but not listed.                                                                                                                                                                                     |
| `page`               | The `page` of an earlier response's `cut.next`, `memory.cut.next` or `knowledge.cut.next` ([paging](#paging)). A `cut.next` or `knowledge.cut.next` page keeps the first call's filters. A `memory.cut.next` page takes the first call's tag fields or none: another tag filter leaves the memory section `unavailable`. |
| `explain`            | A `why:` note per memory hit; nothing withheld.                                                                                                                                                                                                                                                                          |
| `live`               | Default false. Add ephemeral hits from the asker's connected sources and the namespaces' live sources on a first-page search without tags, excluded tags or a date window.                                                                                                                                               |
| `live_deadline_ms`   | Milliseconds the live section may take, 1–600,000; unset uses `LOOM_KNOWLEDGE_LIVE_SEARCH_TIMEOUT_S` ([below](#live-connected-sources)).                                                                                                                                                                                 |
| `reviewed_only`      | Default false. Keep only the memory rows a person other than their writer verified; the other sections are not searched ([below](#reviewed-rows-only)).                                                                                                                                                                  |
| `entity_type`        | Keep only the memory rows naming an entity of this accepted type or a subtype; the other sections are not searched ([below](#memories-of-one-entity-type)).                                                                                                                                                              |
| `include_superseded` | Default false. Also serve the facts a later write replaced, each labelled as replaced ([below](#replaced-facts)).                                                                                                                                                                                                        |
| `snippet_chars`      | 40–4,000: cut each document hit's text to a window around the match ([shaping a reply](#shaping-a-reply)).                                                                                                                                                                                                               |
| `fields`             | Only these hit fields; each hit keeps what addresses it ([shaping a reply](#shaping-a-reply)).                                                                                                                                                                                                                           |
| `format`             | `objects` (default) or `table`: each section's hits as `columns`, `rows` and `constants` ([shaping a reply](#shaping-a-reply)).                                                                                                                                                                                          |
| `expand`             | `{"links": {}}` adds each knowledge hit's readable links under `linked`, `relations` and `limit` choosing which; the ranking is unchanged ([linked items](#linked-items)).                                                                                                                                               |

### Live connected sources

`live=true` searches the asker's own connected registrations with the provider's
native search: Drive full-text, Notion titles and Linear documents in registered
projects. It requires the existing session-protection contract and mirrored-source
configuration. Another person's registration or a shared ingestion credential is
never used for this leg. The asker is a person's own sign-in session, or their personal
agent token ("My coding agent") that carries `live_accounts` and that token's assistant
answers ([whom a leg runs as](../architecture/live-broker.md#whom-a-leg-runs-as)).

The optional `live` section contains hits marked `live=true`, with their provider,
identifier, title and URL, and the connected source each came from (`source`: its
namespace and name), at most `LOOM_KNOWLEDGE_LIVE_SEARCH_MAX_HITS`. Results are returned to
the caller and never ingested; only a reply cut to its budget stores the live hits it left
out, as a short-lived live handle ([paging](#paging)). Every registration searched, at
most `LOOM_KNOWLEDGE_LIVE_SEARCH_MAX_SOURCES`, runs at once as its own leg under one
deadline (`LOOM_KNOWLEDGE_LIVE_SEARCH_TIMEOUT_S`); `live_deadline_ms` asks for a
different one, clamped to `LOOM_KNOWLEDGE_LIVE_SEARCH_TIMEOUT_MAX_S` and reported in
`applied` when clamped, with `setting` `knowledge_live_search_timeout_max_s`. As a section
of the search it also ends at the search's deadline, whichever comes first. Queries over
1,000 characters, tags, `exclude_tags`, `since` or `until`, and later pages do not run it.
`coverage` lists each source as a `live:<name>` leg after the `live` leg, with its
state, reason, hits and time ([live broker](../architecture/live-broker.md)); the
`summary` view lists only the sources that were not searched, and the `live` leg's state
and hits stand for the rest. A source that fails, misses the deadline or loses its hits
in the check cuts only its own hits: the other sources' hits and the indexed sections are
served unchanged. An attempted private read still marks the whole response for
protected-client handling.

The same section also runs the search operations of the live sources in the namespaces
the search reads, one leg per live source after the connected sources' legs, and returns
their rows in the section's `op_results`
([search operations](./live-queries.md#search-operations)).

Coverage is bounded: Drive folders contribute direct children, and explicit file
items do not widen to an account search. Notion checks each page's registered
ancestry. Linear checks each document's current registered project membership.
Native search failure or incomplete coverage is not proof of absence.
See [live-source search](../architecture/live-source-search.md) for corpus,
publication and content boundaries.

### Which namespaces it reads

The tool has no `namespace` argument; the server picks. A call that sends one anyway searches the namespaces below,
and its result names `namespace` in `ignored_args`, beside any other argument the op has no field for, and on an
`Ignored arguments:` line of the text summary.

- **Fan-out:** the memory, profile and conversation legs read the caller's namespaces of the kinds in
  `LOOM_MEMORY_SEARCH_FANOUT_KINDS` (default `memory`), up to `LOOM_MEMORY_SEARCH_FANOUT_MAX_NAMESPACES` (default 32)
  besides the addressed one; their coverage legs are `partial` with reason `fanout_limit` and name the rest in
  `namespaces`. The knowledge leg reads those of `LOOM_KNOWLEDGE_SEARCH_FANOUT_KINDS` (default
  `memory,collection,personal`), up to `LOOM_KNOWLEDGE_SEARCH_MAX_NAMESPACES` (default 10,000), and its leg names the
  rest. Code and tracker namespaces have separate legs. Tracker search reads up to
  `LOOM_TRACKER_DUPCHECK_FANOUT_NAMESPACES` readable records (default 4, general-search ceiling 8). Under a code scope (`X-Loom-Code-Scope`), the memory and
  knowledge legs also read the scoped repository's trunk decisions and documents when authorized. A
  namespace with no recorded kind counts as memory. The fan-out and the tracker sweep skip soft-deleted
  namespaces.
- **Home first:** the caller's own namespace leads, even when the token's first namespace is a teammate's. A
  platform admin's leads only where their claims and grants open it, as for their default namespace.
- **Restricted** namespaces stay out unless the caller passes their read check. A restricted tracker requires its
  live direct grant; standard tracker reads retain `is_private = 0` and repository allowlists. User- or session-scoped
  reads search no trackers.
- **Capture consent:** tracker targets are resolved before any parallel leg starts. Prompt capture uses the most
  restrictive policy across memory, scoped repository and planned tracker namespaces. Execution cannot add targets.
- **Tracker budget:** general search uses lexical, field, frame and mention matching without embeddings or model
  calls. No match, failure or timeout leaves the other sections as they were; a failure, timeout or unavailable
  tracker is also named in `degraded`. The result has `mode="search"` and `results` with `namespace`, `kind`,
  `number`, `title`, `state`, `url` and `score`; it carries no duplicate verdict.

### What it withholds

Each rule counts the hits it held back on the coverage leg of their section (`held_back`) and in `coverage.trimmed`,
and the text summary names them; a held-back memory row leaves the reader block too. `explain=true` keeps everything these rules withhold.

1. **Precision floor.** Memory hits below the floor are withheld; hits from another namespace need
   `LOOM_MCP_LOOM_SEARCH_FOREIGN_MARGIN` (0.08) more. `LOOM_MCP_LOOM_SEARCH_PRECISION_FLOOR` below 0 (the default)
   derives the floor from the embedder's calibration; 0 turns it off. At [another time](#at-another-time) a hit with no
   measured similarity (`matched_on: words`, `similarity` 0, for the reasons the
   [past-time page](memory/past-time-reads.md#search-and-ask) gives) has nothing to be judged by: this step and the
   next keep it.
2. **Home fact first** (`explain=true` withholds nothing; the fact still goes first). When the lead memory hit is a
   home-namespace fact, or a home fact is within 0.03 similarity of the lead, that fact goes first; no fact is lifted
   over a lead, or by a similarity, that was not measured. The response then drops foreign memory hits more than 0.03
   below it, home hits more than 0.15 below it, quoted Loom recalls, foreign knowledge hits and the past-session turns
   after the best two, which quote why the fact holds (`recipe` `verbatim` keeps every turn). At most one transcript
   chunk stays as evidence. The comparison uses similarity, not rank, because rank includes recency and reinforcement
   boosts. A fact the search ranks down because its code changed (moved, or left in place with nothing below it to
   pass) never leads, even from the top, where another home fact within 0.03 of it may lead instead; it withholds
   nothing, transcript chunks included. Nor does a [replaced fact](#replaced-facts) lead or withhold anything. A
   session's hint note (`hint:<session>`) holds several claims: it never leads, and it is not dropped as a quoted
   recall or as Loom's output.
3. **Tracker verdict first.** When the tracker leg returns a duplicate-check verdict, that verdict leads and Loom's own output quoted back in
   memory is dropped.

### One issue, one entry

An issue can be a tracker record and a document at once: the document's `source_link` is the issue's address. When a
general tracker match (`mode="search"`) has the `url` of a knowledge hit the answer serves, the tracker row is left out
and the knowledge hit stays. The hit carries the passage that matched, the link and the source date; the tracker row
carries the kind, number, title, state and link, so the issue's open or closed state is not in the answer unless the
passage says it. The two links are compared with the host in lower case, without a fragment and without a trailing
slash, so a link to one comment of an issue names the issue.

- `tracker.duplicate_dropped` counts the rows left out and is absent when there are none. The section is not refilled:
  it can hold fewer than `top_k` rows, or none, and the text summary lists the rows that remain.
- A knowledge hit that a rule above withheld, or one with no `source_link`, stands for no issue: its tracker row stays.
- A duplicate-check verdict is served whole, because its rows answer whether the defect is already reported.
- `explain=true` does not bring a left-out row back. Because it serves the knowledge hits the rules above withhold,
  it can leave out a row the plain answer serves; the count says how many.
- The knowledge section is never changed, and a tracker leg that failed or timed out drops nothing.

### One passage, one hit

The knowledge section serves each passage once (`dedupe`, on by default here and off on `knowledge.search`): copies of
one text, of one link at the same chunk, or of a document another hit's document replaces fold into one hit that lists
the others in `alternates`, and `knowledge.dedupe_collapsed` counts the alternates of the hits the section serves, by
`why`; a reply a reply budget cuts in the section leaves the count out. `collapse_documents: true` keeps one hit per
document. A replaced document whose replacement is among the hits folds into it instead of ranking below it. The hit
kept takes the place of the best-ranked copy, and its ranking when the two hold the same text, and the similarity floor
keeps a hit when one of its copies clears it
([copies, seen hits and one hit per document](./knowledge.md#copies-seen-hits-and-one-hit-per-document)). Under a code
scope the repository's documents fold with the section's other hits: a hit of one search that holds the text or the link
of the other's folds into it, and a document both find is served once.

`exclude` names refs the caller has already seen, at most `search_exclude_max` (200 by default), and each goes to the
section that serves it:

- a document hit's `ref` (`doc:` and 24 hex digits) to the knowledge section, the scoped repository's documents
  included, which also leaves out a hit one of whose `alternates` is excluded, and with `dedupe` a hit that holds the
  text or the link of an excluded hit either search found (the two searches each cut their page before they merge, so
  a hit left out as a copy of an excluded hit only the other found is not replaced, and the section can hold fewer than
  `top_k` hits);
- a conversation turn's `ref` (`session:<id>#<n>`) to the conversation section, which asks for one more turn per
  excluded one, up to its bound of 200, and serves at most `top_k`; when every turn it finds is excluded, its
  `empty_note` says so;
- a catalogue card hit's `ref` (`card:` and 24 hex digits) to the catalogue section, and a card's `catalog://` address
  both to it, which leaves out every hit that reads the card, and to the memory section;
- any other string to the memory section, the scoped repository's decisions included, as a key `memory.search` leaves
  out (`exclude_keys`), also at [another time](#at-another-time), where the memory section alone answers.

A server a release behind names `exclude` and `collapse_documents` in `ignored_args` and serves copies unfolded.

### Ranking preferences and rewriting

`prefer` and `rewrite` go to the knowledge section, which ranks by them as `knowledge.search` does
([fusion, preferences and rewriting](./knowledge.md#fusion-preferences-and-rewriting)). `prefer` (`recent`, `current`,
`authoritative`) reorders the passages the legs ranked and never removes one. `rewrite: "on"` adds a leg ranked by a
model's hypothetical answer to the query where `search_rewrite_enabled` allows it. The answer's `applied` names a
preference or a rewrite the section served otherwise, and why. A server a release behind names both in `ignored_args`.

### Catalogue cards

The `catalog` section serves the catalogue cards the query names or means
([catalogue hits](./knowledge.md#catalogue-hits)): the cards it names exactly first, then those whose index line
reaches `mcp_loom_search_catalog_min_similarity`, by the fused rank of their similarity and the words they share with
the query. A hit names the card's address (`source_uri`, which `knowledge.get` reads with `namespace`), a stable
`ref` and `matched_by`: `key` for a card the query names exactly, else `meaning`, with `words` when its line holds a
word of the query. `exclude` takes the ref, and a reply budget's cut parks the hit, which the page reads again as the
caller is shown the card then. `sources` and `kinds` keep the selected sources' cards and items; an order by date
skips the section (`order_recent`).

`search_catalog_usage_prior_weight` (0, off, by default; at most 0.06) lifts the cards a caller itself read lately
through their address, among the first 20 it is shown after those the query names exactly. A read counts once, from
the card's start: a later page of it, or a `chars` or `lines` span that starts further in, is not counted. A card's
score rises by up to the weight times the best card's score, in proportion to its reads of the last 30 days over
those of the card read most. A card the query names exactly stays first at any weight, and a card past the first 20
keeps its place. An item's hit counts its source's card's reads, and an operation's its live source's card's.

- Only the caller's own reads count: the `catalog_card` [read receipts](../architecture/read-receipts.md#kinds) of
  the org it searches that name what a receipt of the call itself would name, its token's subject, the bot behind
  it, the person it reads for and its audience, and no end user. Another caller's reads, a bot's reads for another
  person and another org's never move its order.
- Only the cards the section showed the caller are asked for, so a card it cannot read is neither counted nor
  served, and its key never reaches the statement.
- A call whose receipts would not tell its reads from another caller's leaves no `catalog_card` receipt and reads no
  prior: the assistant's per-answer token, whichever token it was minted from, any other delegated token but a
  person's delegation to a bot, a bearer acting for another subject unless the bearer is a bot and the subject a
  person, an end user's agent, a token that reads as an end user or under a read scope, and a request that names an
  end user other than its subject or an unmapped person.
- With read receipts off, the order is the one without the prior. A read of the receipts that fails serves that order
  too, named in `degraded` as `search.query: catalog_usage_unread`.
- A card read while the request reads a mirror, as in a namespace with an active mirrored source, is filed in the
  private store, which the prior does not read.

### Reranking the knowledge section

`rerank` names the knowledge section's reranker as `knowledge.search` takes it
([searching](./knowledge.md#searching)): `""` is the deployment's
`LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT`, `"none"` turns it off, and otherwise it names a builtin or an endpoint an
admin configured. A URL, or a name no endpoint holds, is refused with a 422 that lists what may be sent. Each
knowledge section reranks its own head, and the wider search it runs to replace rules promoted for another agent
reranks again; a section with 50 ms or less left makes no call, and one whose call is still running at 50 ms left
stops it and serves the fused order before its cut. No other section is reranked. The coverage's
`knowledge` leg names the reranker in `rerank`: `state: "applied"`, or `"skipped"` with its `reason` and
`words`, the sentence the CLI's `ranked by:` line and the dashboard print as sent. Each hit says what
ordered it in `ranked_by`. The MCP listing leaves the field out. A server a release behind names it in
`ignored_args` and applies the deployment's default.

### Reading the memory section

The memory section has one paragraph per hit, `[date] [key] (type) excerpt`, in the order `memory.ask` would read
them. A decision from the scoped repository names its namespace beside its type, `(decision, <namespace>)`, and is
placed by similarity among the home hits its search did not rank down, then moved down like a home hit when its code
changed, or when it is undecided or applies elsewhere. A home hit ranked down (moved, or left in place with nothing below it to pass) holds no place
for a decision: a decision lands after it only when a hit below it that the search did not rank down is at least as
similar, and the hit's `code_changed_places` counts only the home rows. A hit served short, a `kind:summary` hit served
by its head or a `bodies="unit"` value over the body budget or whose body no read returned, ends with
`[cut here: <its next> reads the whole record]`, in the block and in the plain hit lines of a later page. Its `next`
is the `memory.get` that reads that row, naming its namespace, key and agent, and its user and session where they are
not `-` ([kinds](./memory/search-and-ask.md#kinds)). A shared row, a governed definition included, that the body
budget left out names `search.query with the same arguments and a larger body_budget_tokens` when that search at the
largest budget serves it whole: 32,000 tokens, or, where that is lower, the reply budget past 8,000 characters kept for
the rest of the reply, in tokens (its characters / 4), each body then costed as the reply writes it, its JSON with
non-ASCII characters escaped. The bound is an estimate: a reply whose other content takes more than that still has the
body cut by the transport. Any other shared row served short has no `next` and ends with `[cut here]` alone.

A definition whose name another live definition of the namespace holds with different text
([using retrieved guidance](./memory/history-and-provenance.md#using-retrieved-guidance)) is followed by the other
definitions its `use_guidance.definition_dispute` lists, one indented item each, inside its paragraph:
`- [<other key> by=<writer>] <lead> <text>`. The item is data with its own writer, and its lead prefers no
definition:

| The object's `state`     | Lead                                                                                           |
| ------------------------ | ---------------------------------------------------------------------------------------------- |
| `alternatives`           | `ALTERNATIVE to <key> (name "<name>"): this one applies to <scope>, <key> applies to <scope>.` |
| `allowed`                | `BOTH APPLY with <key> (name "<name>").`                                                       |
| `suspected`, `confirmed` | `DISPUTED with <key> (name "<name>"): none is preferred, so show both or ask which applies.`   |

`<key>` is the served definition's key, `<name>` the first name both hold, and `<scope>` what a definition declares it
applies to (`team=<value>, product=<value>, effective_from=<day>, effective_to=<day>`, each when declared, or
`no declared scope`; a `note` is not printed). Keys, names and scope values are
percent-escaped, so stored text cannot close the label or add a writer. A definition served without its text reads
`(text not shown)`. The first item of a text ends with `(every claim: memory.definitions.disputes)`, the read that
lists every definition of the name. When the dispute object of a `suspected` or `confirmed` definition reads
`incomplete` ([using retrieved guidance](./memory/history-and-provenance.md#using-retrieved-guidance)), the text says
`(disputed: the definitions of this name may not all be shown in full)` once for the definitions that share a key with
it, after the last of them it prints, and names `memory.definitions.disputes` before the note when no line named it
yet. Another definition that is itself a hit is printed once, in its own place, and its text starts with the lead. A
definition whose other definition is already printed under an earlier hit starts with the lead that names it. In the
block each line of an item's text is indented under the item, so a line of it starts neither an item nor a paragraph;
on the plain hit lines of a later page the text is on one line of at most 200 characters, and a text that was cut ends
with `…`. A token narrowed to one user or session is served no dispute object and so no item, and a definition whose
dispute was not read (`dispute: unknown`) has none. The structured result keeps the object on the hit.

The reading rule rides ahead of the block once per MCP session, then as a one-line pointer (every time for a client that
sends no session id). A reply whose [reply budget](../reference/read-envelope.md#reply-budget) left out or clipped a
memory hit carries no reader block or instructions on any transport, so it holds no excerpt of a hit it left out; over
MCP its text prints no rule or pointer, and the session is still due the rule. The text of a cut reply says so: each
section's count names the hits the cut left out of it, and one line gives the hits left out and clipped, then the call
that reads the rest or the fields that narrow the call.

- `memory.candidates_total` counts the matches, decisions merged in included. Decisions do not count against `top_k`
  (at most `top_k` of them join), so no home row is pushed out. When `memory.cut` is set and the answer needs every
  match (a list, a count), make the call its `next` names ([paging](#paging)).
- Repository decisions are served at the stored clip (a recorded statement fits it, reason included), or as keys
  only under `bodies=none`. `bodies_returned`, `bodies_elided` and `tokens_returned` count the home
  search's hits only.
- The home search's trace row, exposure record and recall credit describe its own results before the merge; the
  decisions merged in get one exposure record and recall credit of their own.
- `LOOM_MCP_LOOM_SEARCH_FLOOR_MODE`: `drop` (default) drops sub-floor rows, `readmit` pads `top_k` with them,
  `ids_only` pads with empty bodies.
- Score components, retrieval plans and empty fields are dropped unless `explain=true`.

Abstain codes are listed in [search and ask](./memory/search-and-ask.md).

### Paging

An answer names the call that reads more in a `next`, which a client makes as it is:

- `cut.next`: the reply was cut to its [reply budget](../reference/read-envelope.md#reply-budget). The hits it left out
  are parked, a memory hit as a `memory.search` page parks it and any other by its address, and the page reads them
  again under the caller's access at that time, in the order of the first answer, without running a search. A hit that
  changed or that the caller can no longer read is counted in `coverage.withheld.changed_since_page`
  ([parked continuation](../reference/read-envelope.md#parked-continuation)).
- `cut.next_live`: the cut left out hits of the `live` section, which are served after every other section. They are
  never parked: one live handle holds them, each under the namespace of its source, and `cut.next_live` is the
  `live.query` call that pages it (`loom_query` on a `context` connection, through `loom_op` where that routes it). Live
  hits continue through `cut.next_live` until the handle expires (`LOOM_LIVE_HANDLE_TTL_S`, 900 seconds by default), and
  only the caller who made the cut reads it. A cut whose handle is not stored, past the org's handle bytes
  (`LOOM_LIVE_HANDLE_MAX_BYTES_PER_ORG`), while the fleet is still upgrading, when the write fails, or when no hit's
  source names a namespace the handle can file it under, keeps its counts with no `cut.next_live`, and its `degraded`
  says so (`<op>: live_handle_unstored`) ([live queries](live-queries.md#handles-from-a-search)).
- `memory.cut.next`: `memory.search` ranked more hits than the memory section served. Its page continues the home
  search alone (`sections: ["memory"]`) and counts its matches only.
- `knowledge.cut.next`: a search [ordered by date](#an-empty-query-and-the-order-by-date) found more documents than
  `top_k`. Its page lists the next ones, newest first, past `top_k` to the end. A reply cut to its budget names one
  `cut.next` instead, which reads the hits it left out and then the next documents; when that page cannot be stored,
  the reply keeps `knowledge.cut.next` and its `degraded` says the hits it left out were not parked. A later page
  answers `set_changed: true` when a document it lists was written, a mirrored copy and one moved or re-tagged into its
  scope among them, or the sources and namespaces it reads changed, since the first page: the pages may then miss or
  repeat a document. Write times hold whole seconds, so a write in the second the first page was read counts. A source
  removed since the first page is no longer listed, and its name is not refused. A page whose search past the last document listed fails names no next page, and its
  coverage names the documents unavailable: run the search again.

A page is readable for `LOOM_SEARCH_PAGE_TTL_S` seconds (1,800 by default), and only by the caller who made it. A page
that is unknown, expired or made by another caller answers no hits with `abstain_code: "page_expired"` and runs no
section; over MCP it is an `isError` result. Run the search again without `page`.

### Shaping a reply

`search.query` takes `knowledge.search`'s three shaping fields
([shaping a reply](./knowledge.md#shaping-a-reply)). None of them changes which hits an
answer holds or their order:

- `snippet_chars` (40 to 4,000) cuts the content of each document hit of the knowledge
  section to a window around the `contains` match, else around the most query words. A
  cut hit carries `snippet_truncated: true` and a `next` that reads the whole passage.
  Memory, conversation, tracker and catalogue hits are not cut, so an answer over its
  reply budget offers `snippet_chars` to narrow the call only when it holds a document hit.
- `fields` keeps only the named hit fields, in every section. Each hit also keeps what
  addresses it (a document's `source_uri`, a memory's `memory_key`, an issue's `kind`,
  `number` and `url`, a catalogue card's `type` and `name`, a connected source's result's
  `id` and `url`), its `namespace`, `ref`, `next` and `source_class` where it has them,
  a knowledge hit its label (`audience_label`, `machine_authored`, `_meta`) and, under
  `expand`, its `linked` and `linked_cut` ([linked items](#linked-items)). A name that
  no section's hits carry answers 422 `VALIDATION_FAILED` with reason `unknown_field`,
  before any section runs. Profile hits and the live section's `op_results` stay whole,
  and a field name only they carry is refused.
- `format: "table"` sends each section's hits as `columns`, `rows` and `constants` in
  place of `results`; a section with no hit keeps `results: []`. Each section's
  coverage, cut and reader block, and the live section's `op_results`, stay as they
  are.

Over MCP, the text of a hit copied from outside Loom or read live is fenced in a shaped
answer as in a whole one ([provenance](provenance.md#copied-text-reaching-a-model)).

A section's next page, and a page of a reply cut to its budget, keep the call's
`fields` and `format`. Over MCP, `loom_search` lists the three fields, except on the
`coding` and `tasks` listings, which serve them unlisted, and shapes its structured
content; its text summary is rendered from the whole hits, so a reply budget holds no
more hits than it does without `fields` and `format`, and neither its cut line nor a
refusal offers `fields` to narrow the call. Over HTTP the budget measures the answer as it
is sent, so it holds more hits when they are shaped. The typed results of
the SDKs cannot read a projected or table answer
([shaping a reply](./knowledge.md#shaping-a-reply)).

### Example

```json
{
  "jsonrpc": "2.0",
  "id": 7,
  "method": "tools/call",
  "params": {
    "name": "loom_search",
    "arguments": { "query": "when can we deploy?", "top_k": 5 }
  }
}
```

The text block starts with the coverage summary (`Searched memory, documents, the profile, conversations.`), then a
count line (`loom_search 'when can we deploy?': 1 memory, 0 profile, 0 knowledge, 0 conversation hit.`), then the
sections with hits, then a clause for anything held back. The count line counts only the sections that served a
search: one the request left out, or one skipped, cut off or failed, gets no zero, and the summary names it. At another
time it counts the sections that read then. A `Not read: <names> (+N more); name one to search it.` line names the
namespaces a limit left unread; when legs that left different names unread had some cut to a count, the count is
`at least N more`.

A knowledge hit's line names its document, so an answer can cite it:

```text
Knowledge hits: cite a hit by its link when it has one, else by its [source_uri].
  - [<source_uri>] <title> (<source_link>, <date>) <passage>
```

`<title>` is the document's title, `<source_link>` its https link at its source and `<date>` the UTC day that source
last changed; each part is left out when the document has none, and the structured hit carries the three fields whole
(`title`, `source_link`, `source_modified_at`; see [searching](./knowledge.md#searching)). The section's header tells
the agent to cite the link when a hit has one and its `source_uri` otherwise, and it is part of the answer, so it
reaches every toolset and schema profile.

A hit on a section whose code changed ends its line with its `stale_note`, before the use hint, and ranks below the
next fresh hits ([living documents](./living-documents.md#what-a-search-hit-says)):

```text
  - [docs/billing.md] Billing To bill a card, call it with the amount in cents. (code_state=changed) (the code this section describes changed: `src.billing::charge` (body), anchored at 3f2a47067122, changed in 08764caab60c; check the code before relying on it; fix it with knowledge.upsert)
```

A hit on a page built from other documents whose source changed ends its line with the same `stale_note`, naming the
source as you may know of it, and carries the changed sources in `derived_from_changes`
([built from](./living-documents.md#built-from)).

A hit on a document another live document replaces carries that document in `replaced_by`, as you may know of it,
ranks below the next fresh hits, and its `stale_note` starts with the replaced line, `(replaced by [docs/billing.md]
Billing: read that one instead)` ([replaces and renames](./living-documents.md#replaces-and-renames)).

The section then says once what its hits' code states compare (`code_note`): the repository as indexed, not your
checkout, left out when the memory section said it already; and, when a repository document's section is marked, that
a mark your branch already fixes clears at the merge. The knowledge section's structured result carries `code_note`,
and keeps the first two `stale_anchors` of a hit with the count of the others in `stale_anchors_more`.

Past-session turns print under the header `context.pack` uses, which says the turns are quotes, not current facts, and
names the `conversation.get` call that reads around one. Each turn is one line, and the section ends with the
`conversation.search` call that reads more:

```text
  - [<ref> <YYYY-MM-DD>[ "<title>"][ said=assistant][ by=<writer>][ ns=<namespace>]] <excerpt>
  More turns: loom_op {"op": "conversation.search", "arguments": {"query": "<words>", "phrase": "<exact text>", "since": "YYYY-MM-DD"}}
```

`said=assistant` marks a turn the agent wrote, `by=` a session someone else wrote, and `ns=` a turn outside the
addressed namespace. A section with no turn prints nothing, except `Past-session turns: <note>` with the search's
`empty_note` when the call named a `contains` or `recipe` `verbatim`, or when the note says only the caller's own
sessions were searched ([searching past sessions](./conversations-and-sessions.md#searching-past-sessions)). The
structured hit keeps `ref`, `thread_id`, `said`, `ts` to the minute, `title`, `by`, `content_excerpt` and a non-home
`namespace`, each only when set, and `msg_id` only under `bodies` `full` or `unit`. Unlike `context.pack`, the section
can hold a turn of the current session: an MCP call carries no client session id.

On a `?toolset=context` connection the arguments take the options its `loom_search`
lists ([the `context` toolset](../reference/mcp.md#the-context-toolset)). This call lists
documents, one passage each, and past-session turns newest first, and skips memory, the
profile and the tracker:

<!-- example: tool=loom_search toolset=context -->

```json
{ "query": "when can we deploy?", "top_k": 5, "order": "recent", "collapse_documents": true }
```

### `search.query` over HTTP and the SDKs

`search.query` (viewer, read-only, idempotent) is served at `POST /v1/search.query` and through the SDKs' generic
call. It is the same search with the identity explicit:

| Difference                    | MCP `loom_search`                                     | `search.query` over HTTP / SDK                                                                                                                                                                                            |
| ----------------------------- | ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Identity                      | `org` from the token; the server picks namespaces     | `org` and `namespace` required; `namespace` is never rewritten                                                                                                                                                            |
| Scope                         | the fan-out above                                     | `namespace_scope` limits memory, knowledge, profile and conversations: `all_mine` adds readable memory-kind namespaces; `this` reads `namespace` only                                                                     |
| Result                        | text summary plus the lean structured result          | `memory`, `knowledge`, `profile`, `conversations`, `coverage`, and `tracker` / `live` when they answered                                                                                                                  |
| Tracker leg                   | general matches; duplicate verdict under a code scope | general matches; no code scope is needed                                                                                                                                                                                  |
| Repository docs and decisions | read under an `X-Loom-Code-Scope` connection          | not read: only an MCP connection sets a code scope                                                                                                                                                                        |
| Kinds first                   | not in the tool's schema                              | `kinds_first` serves the first page's memory rows of the named kinds first, after the home fact that leads; the memory section's reader block reads it first, then rank order ([kinds](./memory/search-and-ask.md#kinds)) |

A knowledge hit of a meeting or chat carries `discussion`: who said the passage and when
([who said a passage](./knowledge.md#who-said-a-passage-of-a-meeting-or-chat)). `include_turns: true` lists every
cited turn, up to 20, instead of the first and last; the MCP tool's schema does not name it, and its text prints the
same `date=`, `speaker=`, `at=`, `offset=` and `link=` labels in each hit's bracket, with one legend under the hits
header.

A memory hit of a decision mined from a meeting, a chat or another document carries `quote`: where its outcome quote
was said, without the quoted words. It holds the quoted document's `source_title` (cut at 200 characters), `speaker`,
`said_at`, `offset_start_ms`, `recording_file`, `offset_text`, `link` and `link_kind`, as the decision's own reads
serve them ([a decision's origin](./tasks-and-decisions.md#where-a-decision-came-from)), and `next`, the
`knowledge.get` that reads the quoted document whole. A hit has no `quote` key when the caller cannot read the quoted
document, for a decision recorded through `decision.record`, when the document's details were not read within the
search's guidance bound, on a later page, and in an answer for another time (`known_as_of`, `as_of`). Its absence
counts nothing, and `memory.get` of the hit reads the decision with its quote on any page. Over MCP the block leaves
out its default values and the `offset_start_ms` its `offset_text` says, and its `next` names the connection's tool
for `knowledge.get` or `loom_op`. The hit leaves out its `source_resource_id` when that citation names the document
the quote's `next` reads and its section heading is empty or the quote has an `offset_text`; a document's heading, or
the time window of a meeting quote with no turn, stays. `memory.search` serves no `quote`.

When the fan-out namespaces cannot be resolved, `all_mine` narrows to `namespace`; it never widens. Which namespaces
count as the caller's, and the cap on how many are read, are in
[Reading several namespaces](../concepts/identities-and-namespaces.md#reading-several-namespaces).

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/search.query" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "team-a", "query": "when can we deploy?", "top_k": 5}'
```

```python
out = await bot.call("search.query", {"query": "when can we deploy?", "top_k": 5})
```

### Named namespaces

`namespaces` names the namespaces `search.query` reads, up to 100, instead of the
fan-out: every section reads the names the caller may read, in the request's order, the
addressed `namespace` only when it is listed, and `namespace_scope` is ignored. Each
name is checked as a read of its own. A name the caller may not read and one that does
not exist are left out alike and only counted, in `namespaces_unread_count`: the
answer never names them, so it reads the same whichever of them a request listed. Each
section still reads the first name and up to its own limit of the others:
`LOOM_MEMORY_SEARCH_FANOUT_MAX_NAMESPACES` for the memory, profile and conversation
sections, `LOOM_KNOWLEDGE_SEARCH_MAX_NAMESPACES` for the knowledge section. The names
past it are on that section's leg, `partial` with reason `fanout_limit`, and are not
counted as unread. The tracker section reads the tracker namespaces among the names. A
code scope adds no repository: a listed one is read as any other name. When the caller
may read none of the names, nothing is read, every section is skipped with reason
`filtered_out` and the answer is not `complete`. A next page keeps the readable names
alone. The MCP tool's schema does not name the field; a time field beside it is
refused.

With `LOOM_MEMORY_SEARCH_FANOUT_MAX_NAMESPACES=1`, a caller who reads `team-a`,
`runbooks` and `oncall` but not `restricted` sends:

```json
{
  "org": "acme",
  "namespace": "team-a",
  "query": "retry budget",
  "namespaces": ["team-a", "runbooks", "oncall", "restricted", "no-such-team"]
}
```

The answer counts `restricted` and `no-such-team` alike without naming them, and the
memory leg names `oncall`, the readable name past its limit, which the knowledge leg
read:

```json
{
  "namespaces_unread_count": 2,
  "coverage": {
    "complete": false,
    "legs": [
      {
        "leg": "memory",
        "state": "partial",
        "reason": "fanout_limit",
        "namespaces": ["oncall"],
        "hits": 4
      },
      { "leg": "knowledge", "state": "searched", "hits": 3 }
    ]
  }
}
```

### Knowledge options

`search.query` takes `knowledge.search`'s options for its knowledge section:
`search_mode`, `lexical_weight`, `narrow_spans`, `collapse_sections`, `session_ids`,
`source_classes`, `formats`, `block_types` and `brute_force`, with the same bounds and
defaults. A `search_mode` of `lexical` or `semantic` that the request sends ranks the
memory section the same way, and the conversation section takes it unless the request
asks for exact text. `session_ids`, `source_classes`, `formats` and `block_types` filter
documents alone, so the other sections are listed `skipped` with reason `filtered_out`
under any of them. The options only one of the two ops takes, and the shared ones they
read differently, are listed with the reason on each op's reference
([`search.query`](../reference/operations/search.md#searchquery),
[`knowledge.search`](../reference/operations/knowledge.md#knowledgesearch)). The MCP
tool's schema names none of them.

### Rechecking access

A knowledge hit served from a copy whose access is checked per item (a mirrored source's
copy, read through the caller's identity on its stored access list) is as current as the
source's last sync. `recheck_permissions: n` asks the source, now, whether the caller may
still read the item of each of the first `n` such hits of the knowledge section, all at
once; namespace-wide copies are never rechecked.

- A shared source's copy is checked against the item's current access list, read under
  the source's credential; only the `gdrive` reader reads that list, so a shared
  source's copy of any other kind is not asked about. A connected source's copy is
  re-read through its owner's account: the owner may read it unless that account is
  refused the item, and anyone else gets no answer.
- A hit whose item's current access list leaves the caller out is left out of the
  answer, with every other hit of its item and every copy of the item that `dedupe`
  folded into a kept hit's `alternates`, and counted nowhere: not in `coverage`,
  `applied`, `dedupe_collapsed`, the ledger or a receipt. The next such hit of the page
  takes its place and is rechecked in a second round; a place that round frees again
  goes to the next such hit unrechecked. The section is not refilled past its page, so a
  `top_k: 3` search with one such hit answers two. A section that searched again past
  rules promoted for another bot fills the freed place from that wider search. Under
  `order: "recent"` the copies folded into the hit left out that belong to no revoked
  item, rows of the page itself, are served in its stead, narrowed and dressed as the
  page is and rechecked by none.
- A recheck that gets no answer serves the hit as last synced, within its stored access
  list, and names its `ref` in `coverage.recheck_unavailable`, which no coverage view
  cuts: an upstream rate limit, a source credential the upstream refused (for every
  item or for this one), the deadline, an item the source reports gone or moved, a list
  the source withheld, access evidence that could not be read, a shared source's copy
  of a kind other than `gdrive` and a connected source's copy for anyone but its owner.
  So does any other hit that holds one of the first `n` places unless a recheck of the
  request admitted its item: one that takes a place the second round freed, a copy
  served in a left-out hit's stead, a passage the glossary pass adds, or one a later step
  of the answer (the similarity floor, a leading home fact) moves up. A hit of an item
  the request admitted live is never named. `coverage.complete` does not change. The
  other copies in a hit's `alternates` are not rechecked and not named.
- `coverage.rechecked` is the `n` served, whatever the rechecks found.
- A later page of a listing ordered by date rechecks the top of the documents it lists
  past the cursor with the first call's `recheck_permissions`, so a hit an earlier page
  left out after its last served hit is rechecked again. The hits a reply-budget cut
  parked (`cut.next`, `page`) are served as last synced, unrechecked and unnamed: they
  ranked below the rechecked top or were rechecked before the cut; send
  `recheck_permissions` on a new search to recheck them.
- Under a bound audience every rechecked hit is served as last synced and named: the
  audience's admission checked more readers than a live recheck of one caller can.
- `n` is at most `knowledge_search_recheck_max_items` (10 by default, 0 to 50; 0 turns
  rechecks off); a larger request is served at the setting and named in `applied`.
  `recheck_permissions` above 0 beside `known_as_of` or `as_of` is refused with
  `PAST_TIME_UNSUPPORTED`.
- The rechecks run in at most two rounds, each in parallel, and a page asks its sources
  about at most `2n` items in all, also when the section renders it again (a wider search
  or a renewed render): a hit past them is served as last synced and named. They end by
  the earlier of `knowledge_live_search_timeout_s` (5 s by default) from their start and
  0.1 s before the section is cut, since the op's latency budget leaves the upstream wait
  out: a recheck that has not answered by then ends as unavailable, so a slow source
  costs the hit its recheck, never the section.
  Each recheck is one upstream call on the budget the source's sync draws on; a widened
  or later render of the same request asks the source once per item. The rechecks'
  audit rows are filed under the copy's mirror, where no token reads them.

`uri_prefix` keeps the hits of one part of a central source, such as one team's space:
`uri_prefix: ["https://wiki.example.com/spaces/team-a/"]` serves only pages under it,
from a mirrored copy as from a namespace-wide one, and `recheck_permissions` then
rechecks the top of those.

### At another time

`known_as_of` (a record time) and `as_of` (a date in the world) make `loom_search` and
`search.query` answer from what was recorded then, in the addressed namespace alone:
`namespace_scope` defaults to `this`, and `all_mine` is refused. Memory answers at either
time. At a record time the knowledge section reads the namespace's documents as
`knowledge.search` with the same `known_as_of` reads them; documents hold no validity
time, so under `as_of` that section is skipped. The profile, conversation, tracker,
catalogue and live sections read only what is held now: each is listed `skipped` with
reason `not_at_record_time`. `coverage`, at the top of the answer, merges the blocks of the
sections that read then: per kind the level of the one that answered it, their gaps,
and what is today's (the ranking, the vectors and the access check). The text of the
result starts with that block's sentence. `namespaces`, `page`, `live`, `bodies:
"unit"`, `reviewed_only`, a date window, the literal filters (`contains`, `match:
"all"`, `uri_prefix`), the source filters, an order by date, `recheck_permissions`,
`expand` and a `sections` list that names no section answering then are refused beside a
time field with `PAST_TIME_UNSUPPORTED`
([past-time reads](./memory/past-time-reads.md#search-and-ask)),
and so are the document filters (`session_ids`, `source_classes`, `formats`,
`block_types`) beside `as_of`, under which no section that answers reads documents.

A search of what `team-a` had recorded by 5 January:

```json
{
  "org": "acme",
  "namespace": "team-a",
  "query": "retry budget",
  "known_as_of": "2026-01-05T00:00:00Z"
}
```

answers its memory and knowledge sections as recorded then, lists the sections that
read only what is held now as skipped, and names the documents at the level the
knowledge section answered them:

```json
{
  "coverage": {
    "known_as_of": "2026-01-05T00:00:00Z",
    "legs": [
      { "leg": "memory", "state": "searched", "hits": 2 },
      { "leg": "knowledge", "state": "searched", "hits": 3 },
      { "leg": "profile", "state": "skipped", "reason": "not_at_record_time" },
      { "leg": "conversations", "state": "skipped", "reason": "not_at_record_time" }
    ],
    "kinds": [
      { "kind": "memory", "level": "exact" },
      { "kind": "documents", "level": "identified" }
    ]
  }
}
```

### Linked items

`expand.links` makes each knowledge hit of `search.query` carry, under `linked`, the
links of its document you may read and the item at each one's other end, once the
answer is ranked: no hit moves, and no score, cut or count changes. A hit with more
links than the limit carries `linked_cut` with the `knowledge.get` that reads the rest,
and `coverage` holds a `links_expand` leg
([expanding hits with links](./knowledge.md#expanding-hits-with-links)). A reply budget
takes the linked items out before it leaves out any hit of any section. `loom_search`
lists `expand` on every toolset but `context` alone, which hides it, and those with a
`coding` or `tasks` part, whose listings sit at their token ceilings; a call that sends
it is served there too.

```bash
loom call search.query query="rotate the signing key" expand.links.limit:=5
```

### A date window

`since` and `until` make `loom_search` and `search.query` answer what is dated inside
them, both ends included: memory rows by when what they state happened, else when they
were written ([the rule](./memory/search-and-ask.md#a-date-window)), which dates a
decision mined from a meeting by when its outcome was said, and documents by their
source's date ([filtering by date](./knowledge.md#filtering-by-date)). The memory leg,
the scoped repository's decisions and documents, and the knowledge leg take both bounds;
profile sections, conversations and tracker records are not filtered, and live sources
are not searched. `until` earlier than `since` answers 422 `DATE_RANGE_EMPTY` before any
leg runs, and a window beside `known_as_of` or `as_of` answers 422
`PAST_TIME_UNSUPPORTED`. A search that finds nothing inside a window records no
[knowledge gap](../architecture/knowledge-gaps.md). The coding tier's `loom_search`
schema does not list the fields; a call that sends them is served. A server that does
not know them answers every section unfiltered and names them in `ignored_args`, and the
Python and TypeScript SDKs raise `NotAppliedError` on such an answer.

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/search.query" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "team-a", "query": "export schedule", "since": "2026-11-02T00:00:00Z"}'
```

### Sources, kinds and dates

`sources` keeps the documents of the [sources](./knowledge.md#filtering-by-source) it
names, by name, their mirrored copies included, and `kinds` those of sources of these
kinds; sent together, a source must hold both. `date: "created"` makes `since` and
`until` compare when a document was created at its source; one that records no creation
time is left out and counted in `coverage.trimmed.no_created_at`
([filtering by date](./knowledge.md#filtering-by-date)). The knowledge section applies
them, the catalogue section `sources` and `kinds` (a date window skips it), and the live
section asks only the selected connected sources and runs no live source's search
operation. Memory, profile, conversations and tracker hold
no source's documents, so under `sources` or `kinds` they are `skipped` with
`filtered_out`, which leaves the answer `complete` and its summary with no absence
sentence. `coverage.sources` then lists the selected sources alone, so a source left out
cannot make the answer incomplete. Under a code scope the scoped repository's documents,
which belong to no source, are left out of the knowledge section. A request whose
`sections` names neither `knowledge` nor `catalog` and that does not ask for `live` is
refused with 422 `VALIDATION_FAILED`, `reason` `sources_without_section` and `field`
naming `sources`, or `kinds` when only that was sent. A
[key kind](./knowledge.md#searching-by-key-kind) in `kinds` keeps the knowledge chunks
that hold a term of the query as its key, and skips the catalogue and live sections
with `filtered_out`, since neither holds keys.

Each list holds at most `search_sources_max` names (32 by default) and `top_k` is at most
`search_top_k_max` (100 by default): a larger value is refused with `reason`
`limit_exceeded`, naming the setting. Over MCP, `loom_search` clamps a larger `top_k` to
the setting and names the clamp in `applied`, which its text prints too, as it prints
every option served otherwise than sent. A source name the caller cannot read is refused
with `reason` `unknown_source` and up to five readable names close to it, the same answer
whether the source does not exist or sits where the caller does not read. A search under
`sources` or `kinds` records no [knowledge gap](../architecture/knowledge-gaps.md), and a
server that does not know the fields names them in `ignored_args` and searches every
source.

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/search.query" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "team-a", "query": "release notes", "sources": ["team-wiki"], "date": "created", "since": "2026-11-01T00:00:00Z"}'
```

### An empty query and the order by date

`order: "recent"` lists newest first by each document's date. A query with no word (no
run of letters or digits) is ordered by date when the request sends `contains` or a
filter (`sources`, `kinds`, `uri_prefix`, `tags`, `since`, `until`, `facets`,
`linked_to` or `not_linked`), and the answer names it in `applied` (`field: order`,
`reason: no_query`); with neither it is refused with 422 `ORDER_RECENT_NEEDS_A_WORD`,
whose `detail.admits` names those filters and whose `detail.list_op` names
`knowledge.list`. `namespaces`, `sections`, `lifecycle`, `tags_every`, `facet_counts` and
the document filters (`formats`, `block_types`, `source_classes`, `session_ids`, `date`)
list nothing alone. Each section answers the order on its own terms, and checks the
filters first: one that cannot apply `sources`, `kinds`, `facets`, `linked_to` or
`not_linked` is skipped with `filtered_out`, whatever the query holds:

| Section                  | Under `sources`, `kinds`, `facets` or a link filter                                            | No word in the query                                                   | `order: "recent"` with a word                          |
| ------------------------ | ---------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------- | ------------------------------------------------------ |
| Knowledge                | Applied                                                                                        | Lists every document the filters keep, newest first                    | The documents holding a word, newest first             |
| Conversations            | `skipped`, `filtered_out`                                                                      | The turns holding `contains`, newest first; else `skipped`, `no_query` | The turns holding a word, by words alone, newest first |
| Memory, profile, tracker | `skipped`, `filtered_out`                                                                      | `skipped`, `no_query`                                                  | `skipped`, `order_recent`                              |
| Live                     | Only the selected sources are asked; `skipped`, `filtered_out` under `facets` or a link filter | `skipped`, `no_query`                                                  | `skipped`, `order_recent`                              |

Ordered by date, the knowledge section reads by words alone, as `knowledge.search` does
([ordering by date](./knowledge.md#ordering-by-date)): no vector, no reranker, no
similarity floor, and its leg names the reranker `skipped` with `order_recent`. With no
word and no `contains` it lists every document its filters keep, one hit per document,
each unscored with `matched_by: ["filter"]`. Under `facet_counts` the counts cover every
readable item the filters keep, whatever `top_k` and the page (`coverage.facet_counts_scope`
is `filters`). Under a code scope the scoped repository's documents do not join it: their
search ranks by relevance and reads no cursor. The conversations section reads by words
alone too, and matches them as `conversation.search` does, so a query whose every word is
shorter than three bytes finds no turn there. Each skipped leg leaves the answer
`complete`. The knowledge section pages past `top_k` by its `cut.next` ([paging](#paging)),
and such a search records no [knowledge gap](../architecture/knowledge-gaps.md). Neither
the order nor the filters of this section apply at another time: beside `known_as_of` or
`as_of` they are refused with 422 `PAST_TIME_UNSUPPORTED`.

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/search.query" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "team-a", "query": "", "kinds": ["notion"], "top_k": 50}'
```

The open issues no change fixes yet, with their count per component:

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/search.query" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "team-a", "query": "", "facets": {"type": "issue", "state": "open"}, "not_linked": {"relations": ["fixes"], "direction": "in"}, "facet_counts": ["component"]}'
```

### Tag filters

`tags` keeps the memory rows and documents carrying any one of its tags, or every one with
`tags_every: true`; `exclude_tags` leaves out those carrying any one of its tags, at
most 64. A blank tag in either list is dropped, and tags match as written, case included,
as `memory.search` ([filters](./memory/search-and-ask.md#filters-and-scope)) and
`knowledge.search` ([exclusion](./knowledge.md#leaving-tagged-documents-out-of-a-search))
drop and match them. The memory leg, the scoped repository's decisions, the knowledge leg
and a search at another time apply the filter before they cut their page, so each fills
from the rows the filter keeps. The scoped repository's documents join a search whatever
tags it requires, and leave out those carrying an excluded tag. Profile sections,
conversations and tracker records are not filtered, and live sources, whose hits carry no
tag, are not searched under `tags` or `exclude_tags`. A search under either records no
[knowledge gap](../architecture/knowledge-gaps.md). A `page` call sends the first page's
tag fields or none: the parked memory page holds the rows the first page's filter kept,
and another filter leaves the memory section `unavailable`.

The coding and tasks tiers' `loom_search` schemas do not list `tags_every` or
`exclude_tags`; a call that sends them is served. A server that does not know them names
them in `ignored_args` and answers as if they were not sent, with any one of `tags` and
nothing left out; the Python, TypeScript, Go, Ruby and Rust SDKs raise their not-applied
error on such an answer.

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/search.query" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "team-a", "query": "retry policy", "tags": ["kind:decision", "service:billing"], "tags_every": true, "exclude_tags": ["wip"]}'
```

### Literal filters

`contains`, `match: "all"` and `uri_prefix` filter `search.query` as they filter
`knowledge.search` ([exact matches](./knowledge.md#matching-every-word-or-an-exact-string)),
`contains_whole` with them. A section that cannot apply a filter the request sets is not
searched, so no hit lacking the literal is served: its leg is `skipped` with
`filtered_out`, which leaves the answer `complete`.

| Section                           | `contains`                         | `contains_whole`, `match: "all"`, `uri_prefix` |
| --------------------------------- | ---------------------------------- | ---------------------------------------------- |
| Knowledge                         | Applied                            | Applied                                        |
| Conversations                     | Applied word-bounded, newest first | Skipped                                        |
| Memory, profile, tracker and live | Skipped                            | Skipped                                        |

A `match: "all"` query of more than 32 words is refused with 422 `TOO_MANY_TOKENS` before
any section runs. The similarity floor never leaves out a knowledge hit that holds the
request's literal, so a literal found in a passage far from the query's meaning is
served; under `literal: "auto"`, the default, it also keeps the hits the words leg or the
exact-key leg matched, and `literal: "off"` holds those hits to the floor. A search
ordered by date runs no literal passes, and `applied` names `literal` served `off` only
when the request sent `literal: "auto"`. A search under a literal filter records no
[knowledge gap](../architecture/knowledge-gaps.md). `phrase`, which `contains` replaced, is
named in `ignored_args` with `did_you_mean: {"phrase": "contains"}`, and the call is served
without it. A server that does not know the filters names them in `ignored_args` and
serves every section unfiltered; the SDKs raise their not-applied error on such an
answer.

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/search.query" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "team-a", "query": "quota error", "contains": "ERR_QUOTA_EXCEEDED"}'
```

### Link filters

`linked_to` keeps the documents a link reaches from one item, and `not_linked` leaves out
the documents that hold a link of the relations it names, as they filter
`knowledge.search` ([link filters](./knowledge.md#link-filters)). The knowledge section
applies them before it ranks; memory, profile, conversations, tracker, catalogue cards
and live sources hold no links a filter reads, so each is `skipped` with `filtered_out`,
which leaves the answer `complete`. The filters are compiled before any section runs:
a filter refused for an unknown relation, an address no link can name, or past its
bound (`limit_exceeded`, `link_filter_candidates`) refuses the whole request with 422
`VALIDATION_FAILED`, the message naming the narrowing to send. Beside `known_as_of` or
`as_of` they are refused with 422 `PAST_TIME_UNSUPPORTED`. A server that does not know
the filters names them in `ignored_args` and serves every section unfiltered; the SDKs
raise their not-applied error on such an answer.

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/search.query" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "team-a", "query": "login timeout", "tags": ["state:closed"], "not_linked": {"relations": ["fixes"], "direction": "in"}}'
```

### Facet filters and counts

`facets`, `facet_counts` and `facet_values` filter and count the knowledge section as
they do on `knowledge.search` ([facets](./knowledge.md#facets)). Only knowledge items
carry facets, so under `facets` memory, profile, conversations, tracker, catalogue cards
and live sources are not searched: each leg is `skipped` with `filtered_out`. `facet_counts`
alone filters nothing and skips no section. The counts are the answer's top-level
`facet_counts`, over every readable item that passes the filters and exact-text
predicates, whatever the ranking; a count that left items out, could not be read or ran
past the call's budget is the coverage leg `facet_counts`, beside the section's hits. A
facet condition, or a field to count, that `knowledge.search` would refuse fails the call
with the same 422 and reason before any section runs, and a time field beside either is
refused with 422 `facet_past_time`. With `facet_counts` alone, a read of the knowledge
scope or of its declared fields that fails, or a scope past a read's bound, lists the
knowledge section `unavailable` instead, and the other sections serve. A count over a
person field where a namespace the search reads turned
[person grouping](namespaces-and-sharing.md#person-grouping) off is such a refusal,
`person_grouping_denied`, naming the field and the namespaces that deny it. `fields`
naming `facets` serves each knowledge hit's facet values. The coding and tasks tiers'
`loom_search` schemas do not list the fields; a call that sends them is served.
`loom_search`'s text prints each counted field's first values fenced as data, since the
values come from the items' own text.

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/search.query" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "team-a", "query": "checkout outage", "facets": {"severity": "high"}, "facet_counts": ["component"]}'
```

### Reviewed rows only

`reviewed_only: true` makes `loom_search` and `search.query` answer only the memory rows
that a person other than their writer attested at their current content
([the rule](./memory/search-and-ask.md#reviewed-rows-only)). The memory leg runs with the
field, so its rows are filtered before the page is cut, the scoped repository's decisions
among them. Documents, profile sections, conversations, tracker records and live sources
record no such review, so their legs do not run:

| Section                                 | Under `reviewed_only`                                           |
| --------------------------------------- | --------------------------------------------------------------- |
| `memory`                                | Reviewed rows only.                                             |
| `knowledge`, `profile`, `conversations` | `{"results": [], "skipped": "reviewed_only"}`.                  |
| `tracker`, `live`                       | Not searched; the answer has neither key, whatever `live` says. |

Over MCP the text counts the memory hits as verified by another person, and its second
line names the corpora the filter left unsearched:
`Not searched (reviewed_only): knowledge, profile, conversations, tracker`, less those
`sections` left out, with `live sources` added when the call asked for them. The lean
structured result keeps each section's `skipped`.

Send the field on every `page` call: a later page checks its memory rows again, and the
field is what keeps the other legs from running on that call. A refusal of the memory
leg is the call's answer, a 422, where an unfiltered search reports it as that section's
`error`: `bodies: "unit"`, `known_as_of` and `as_of` are refused beside the field. A
search that finds nothing under the field records no
[knowledge gap](../architecture/knowledge-gaps.md). A server that does not know the field
answers every section unfiltered and names it in `ignored_args`.

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/search.query" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "namespace": "team-a", "query": "when can we deploy?", "reviewed_only": true}'
```

### Memories of one entity type

`entity_type` makes `loom_search` and `search.query` answer only the memory rows naming an
entity of that accepted type or a subtype ([the rule](./memory/search-and-ask.md#memories-of-one-entity-type)).
The memory leg runs with the field over the namespaces it reads, the scoped repository's
decisions among them (a repository whose vocabulary has no such type adds none). The
other corpora hold no typed entities, so their legs do not run, as under `reviewed_only`:
`knowledge`, `profile` and `conversations` answer `{"results": [], "skipped":
"entity_type"}` and the tracker, live and catalogue sections are not searched. With
`reviewed_only` beside it, they name `reviewed_only`.

The memory section carries `type_check`, the repository pass's included: a repository
whose vocabulary has no such type is in `skipped`, and a pass whose check could not
decide makes it `partial`, whether or not a decision joins. Over MCP the text names the corpora left
unsearched, `Not searched (entity_type filters memories only): knowledge, profile,
conversations, tracker`, and adds a line for each namespace the type was checked on
ranked results in or not searched in, and one when hits could not be type-checked. The
field is listed on the `core`, `tracker`, `tasks`, `readonly` and `all` listings and a
union of one of them with `context`, and served but not listed on `coding`, `atomic`,
`context` alone and a union with `coding` or `atomic`.

Every later page carries the `type_check` of the memory search's own pass: not of the
taken-up or private-note reads beside it, nor of the repository pass, which runs on the
first page alone, and less any namespace its reader no longer reads. The page the memory
section's `cut.next` names, which repeats `entity_type`, serves the memory search's parked
tail. A page of the hits a reply budget cut from the answer serves the typed rows its
first call kept, with the check parked beside them, as a page a reply budget cuts from a
`memory.search` answer does. Over MCP a page call that sends no type reads the check's
lines as `The search's entity_type ...`.

A refusal of the memory leg is the call's answer, a 422 or a 503 (the type resolves in
no namespace read, `entity_type_scope`, `ontology_unread`, `entity_types_unread`); a time
field is refused beside the field. A search under the field records no
[knowledge gap](../architecture/knowledge-gaps.md). A server that does not know the
field answers every section untyped and names it in `ignored_args`.

### Replaced facts

`include_superseded: true` makes the memory section, the scoped repository's decisions included, also serve the facts a
later write replaced: what was used before, or why it changed. Each has `status: superseded` and, in a search with no
time field, `superseded_by`, the key that replaced it, and `superseded_at`; its text opens with
`[superseded <day>; replaced by <key>]`, or with `[superseded]` in a search at another time. A replaced fact counts
toward `top_k`, but it is never taken as the answer that withholds other hits. In a search with no time field, a
similarity floor or margin above that keeps the fact that replaced it keeps the replaced one too, after the hits that
clear it, unless the namespace's `retrieval_defaults` set a `min_similarity` it is under.

"What did we use before switching to chDB?" names only the new value, so the old one's similarity is low and a search by
text can miss it. In a search with no time field the stored link finds it: the first `top_k` facts found, current or
replaced, also bring the facts they replaced, one step back. Each ranks directly behind the fact that replaced it, unless
it already ranks higher, and at most half of `top_k` facts move up this way. A fact the search's own filters or the
caller's access leave out is not brought, nor is one under a `min_similarity` the namespace's `retrieval_defaults` set,
and one kept for one user comes only behind a fact of that user.

A value its writer rewrote under the same key is read with `memory.history`. For what held on a day, send `as_of`, with
`include_superseded: true` when the fact may have been replaced since; `known_as_of` answers what Loom served then
([the three reads](./memory/search-and-ask.md#replaced-facts)). The other sections do not read the field, and a later
page keeps the replaced facts its first page found.

## `loom_search` or `memory.search`

| You need                                      | Call                                                                             |
| --------------------------------------------- | -------------------------------------------------------------------------------- |
| An agent answering a user's question          | `loom_search`                                                                    |
| One namespace, one plane, explicit filters    | `memory.search` (`namespace_scope` defaults to `this`), `knowledge.search`, …    |
| Ranking knobs (`search_mode`, weights)        | `memory.search`, with `explain=true` for each hit's breakdown                    |
| What memory held at another time              | `loom_search` or `memory.search` with `known_as_of` or `as_of`                   |
| An answer written from memory, with citations | `memory.ask`                                                                     |
| Code                                          | `code.search` and the other [code tools](./code-index/overview.md)               |
| An exact string or a regex in documents       | `knowledge.grep`, line by line ([grepping lines](./knowledge.md#grepping-lines)) |
| The all-plane search from HTTP or an SDK      | `search.query`                                                                   |

`memory.search` and `knowledge.search` answer a `coverage` block too: one leg (`memory` or `knowledge`), `partial`
with the names a namespace limit left unread, and for `knowledge.search` the sources, the withheld copies, the source
notes and how its keyword ranking scored, as in `loom_search`. Each takes `coverage: "full"` to list every name.

`memory.search` is hidden from MCP: neither listed nor callable through `loom_op`. Call it
over HTTP or the SDKs. `knowledge.search` is on no curated listing, and an agent calls it through `loom_op`.
MCP serves `search.query` only as `loom_search`. `conversation.search` is not listed, and an agent
calls it through `loom_op` to search past sessions by words, phrase or time window. An exact string or a regex in
documents, line by line, is `knowledge.grep`, which an agent also calls through `loom_op`.

## `context.pack`

`context.pack` (viewer) builds the context an agent loads near the start of a task, within a token budget. The coding
plugins' session primer and per-prompt recall call it.

| Field                                                                          | Default     | Meaning                                                                                                                                                                                                                                                                                                                  |
| ------------------------------------------------------------------------------ | ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `query`                                                                        | `""`        | Selects memories, decisions, knowledge and conversations.                                                                                                                                                                                                                                                                |
| `situation`                                                                    | `""`        | Matches procedures.                                                                                                                                                                                                                                                                                                      |
| `token_budget`                                                                 | `2000`      | 200–12,000; outside that range is a 422, not a clamp. The `skills`, `other_namespaces`, `taken_up_memories`, `private_notes` and `vocabulary` sections are served on top of it: `rendered` is longer by them, at most 200, 400 (plus 500 its guides share), 300, 250 (plus its head line) and 250 tokens and their tags. |
| `mode`                                                                         | `task`      | `startup`, `task`, `debug` or `handoff`: shifts each section's share of the budget.                                                                                                                                                                                                                                      |
| `include_knowledge`, `include_conversations`, `include_runs`, `include_chunks` | off         | Opt-in sections; `runs_limit` (12) sizes the runs manifest. The knowledge section leaves out rules promoted for another agent (tagged `agent:<other>`; see [extraction](./memory/extraction.md#rules-the-assistant-states-about-itself)) and [noise sections](./knowledge.md#searching).                                 |
| `include_decisions`                                                            | on          | Decision-typed hits get their own `<decisions>` section.                                                                                                                                                                                                                                                                 |
| `only_sections`                                                                | all         | Restrict the pack, e.g. `memories`, `decisions`, `procedures` for a per-prompt call.                                                                                                                                                                                                                                     |
| `read_scope`                                                                   | `namespace` | `own_user` or `own_session`, capped by the token's claim.                                                                                                                                                                                                                                                                |
| `namespace_scope`                                                              | unset       | `taken_up` adds a `taken_up_memories` section: the accepted memories that match `query` in the first three namespaces the caller took up. Any other value is a 422. Unset, the pack's memory search reads the deployment's default scope.                                                                                |
| `reviewed_only`                                                                | off         | Keep only the memory rows a person other than their writer verified, and leave out every section that holds anything else ([below](#a-pack-of-reviewed-rows-only)).                                                                                                                                                      |
| `deadline_ms`                                                                  | `0`         | The caller's wait in ms, up to 60,000; 0 is no deadline. A section still running after three quarters of it is left out (`partial`, `partial_reason`).                                                                                                                                                                   |

Section order: `skills`, `other_namespaces`, `working_memory`, `profile`, `namespace_health`, `namespace_guide`,
`mentor`, `vocabulary`, `memory_stack`, `memories`, `taken_up_memories`, `private_notes`, `procedures`, `decisions`,
`knowledge`, `conversations`, `runs`. The query-independent sections lead, so the start of `rendered` is the same bytes for every question until
working memory, profile, pins or a guide change.

- `skills` lists the published skills of the pack's namespace and of the other namespaces the caller has taken
  up, one line a skill: its namespace, its name and the first 96 characters of its description
  ([what a session is listed](./skills.md#what-a-session-is-listed)). It is served on top of `token_budget` as
  `other_namespaces` is, by at most its default budget of 200 tokens in every mode and its tags
  (`section_meta.skills.added_chars`). A line is kept whole or left out: the last line counts the skills left out,
  as does `section_meta.skills.left_out`, and `skill.list` lists them. The section is absent when no skill is
  published and listed, and for a token narrowed to one user or session.
- `other_namespaces` holds the guide and the pinned rows of up to three other namespaces the caller has taken up
  ([what a session is given from other namespaces](./namespaces-and-sharing.md#what-a-session-is-given-from-other-namespaces)).
  It is served on top of `token_budget`: the pack is cut at `token_budget * 4` characters plus the section's
  `section_meta.other_namespaces.added_chars`, so every other section is the same bytes with and without it. The
  addition is the section's length with its tags, and never more than its default budget of 400 tokens and the
  guides it serves beside it, which share 2,000 characters: `section_token_budgets` can raise the section, and what
  it holds past those is spent from `token_budget`. A
  `block_order` that puts a home section ahead of `skills` or `other_namespaces` gives the guarantee up: the
  pack's cut can then fall inside the section.
- `taken_up_memories` is printed for a pack that sends `namespace_scope: "taken_up"` with a `query`: the hits its
  memory search answers in `taken_up_results`
  ([filters and scope](./memory/search-and-ask.md#filters-and-scope)), at most three accepted rows of the first
  three namespaces the caller took up, pinned or not, in the search's order. A line is
  `- [memory:<namespace>/<key> by=<writer> date=<day>] <text>`: it names the namespace that holds the row and
  its writer, the caller's own row included; a row with no recorded writer reads `by=unknown`. The section's
  budget is shared between the hits: a line shorter than its share leaves the rest to the longer ones, and a line
  longer than its share is cut and ends with `[cut here: memory.get(...) reads the whole record]`, the call that
  reads that row, or with `[cut here]` where that call leaves the share no text. A hit whose label fills its share
  is left out, and `section_meta.taken_up_memories.evidence_truncated` is true; when every hit is left out, no
  section is printed. The section is printed whatever the pack's own namespace found, also when its
  search abstains or has no hit; a decision-typed row stays a line here, and `decisions` holds the pack's own
  namespace's. `only_sections` has no value for it: it is printed whenever `memories` is wanted.
  `section_meta.taken_up_memories` names the `namespaces` of its lines and `namespaces_skipped`, the taken-up
  namespaces after the third and, for a pack that names no `user_id`, those of the first three past the scope
  ceiling (`LOOM_SEARCH_SCOPE_CEILING_ROWS`). The pack resolves the taken-up namespaces once for this section, `other_namespaces`
  and `skills`. No section is printed for a token narrowed to one user or session, for a caller who took no
  namespace up, or where the deployment's default scope is `all_mine`: the search then reads every namespace of
  the caller and its hits are in `memories`.
- `taken_up_memories` is served on top of `token_budget` too, by at most its default budget of 300 tokens in every
  mode and its tags (`section_meta.taken_up_memories.added_chars`); `section_token_budgets` can raise it, and what
  it holds past 300 tokens is spent from `token_budget`. It follows `memories`, so every section before it is the
  same bytes with and without it, and no section is shorter with it than without. When the sections fit
  `token_budget`, each is the same bytes. When the pack's cut falls after the section, the sections after it are
  cut where they are without it. When the cut falls before the section's end, the text before it keeps more.
- `private_notes` holds the caller's own
  [private notes](namespaces-and-sharing.md#private-notes) about the pack's namespace. Only their owner's pack has
  the section: anybody else's is, byte for byte, the one without notes. It opens with the line
  `Private notes (only for PERSON; do not repeat them in team notes)`, and a note reads
  `- [memory:<home>/<key> by=<writer>] (private) <text>`; one kept for a branch reads
  `(branch feat/x only, private)`. With a `query` it prints at most three notes in 150 tokens, those the pack's
  memory search answers in `private_results`, and `section_meta.private_notes` has that search's own `abstain` and
  `retrieval_confidence`: a search of the notes that abstains prints no section, whatever the namespace's found. A
  `startup` pack without a query prints at most five in 250 tokens, the pinned ones, then the newest. A note longer
  than its share of the section is cut, and one that has no room is left out, with
  `section_meta.private_notes.evidence_truncated` true, both as in `taken_up_memories`. An undecided note, one of
  another repository and one off the request's line of work are left out, as they are from `memories`.
  Where the deployment's default scope is `all_mine`, the pack's search reads the caller's own namespace too, but
  not the private notes there: this section alone prints them, and no section prints one about another team.
  The request brings the section by wanting `memories` or by naming it in `only_sections`. It follows `memories` and
  is served on top of `token_budget`, head line included, so the stable prefix and the other sections are the same
  bytes with and without it. A read that fails or takes more than 300 ms prints none, and `degraded` says
  `private_notes_unread`.

- What a line says of [a replaced decision its memory
  names](./memory/history-and-provenance.md#a-name-a-replaced-decision-was-about), and the legend of those words, are
  served on top of the section's budget and of `token_budget`, so they push no line out and cut no text.
- `stable_sections`, `stable_prefix_chars` and `stable_hash` describe that prefix. Put a prompt-cache breakpoint at
  `stable_prefix_chars`; compare the hash to see whether the prefix moved. The Python SDK splits it as
  `pack.stable_prefix` and `pack.volatile_suffix`.
- A section that prints text copied from outside Loom or read live (`source_class` `imported` or `external`),
  another claim of a disputed definition whose row stores no class or one Loom does not know, or a decision's
  `Check …` line, whose quoted words and suggested term keep no class, is fenced in `rendered`: its body sits inside
  its tags between `<<data SECTION NONCE>>` and `<</data NONCE>>` ([copied
  text](./provenance.md#copied-text-reaching-a-model)). The nonce is drawn from the server's fence secret and the
  section's text, so the same section is the same bytes in every pack and the stable prefix holds. The section's
  budget counts the markers, the pack's own cut never leaves a fence open, and the pack's first line says what the
  markers mean. `sections` and `blocks` hold each body unfenced, and `section_meta.<section>.copied` is true for a
  fenced section.
- A pack makes no LLM call in any mode; it costs embeddings and ClickHouse reads. Its memory search keeps the mode's
  recipe (`balanced` for `task` and `handoff`, `quality` for `debug`, `fast` for `startup`) for its planes and pool
  width, but runs none of the recipe's LLM steps (HyDE, graph triples, the retry judge, an LLM count intent or verb
  synonyms, a `builtin:openai` reranker) and none of the set-expansion legs (an extra vector leg for each
  instance phrase of a collective noun in the query). A caller that wants those steps calls `memory.search` with
  the recipe.
- Its memory search serves a `kind:summary` row by its head, the rest one `memory.get` away
  ([kinds](./memory/search-and-ask.md#kinds)), so a long summary does not take the budget from the rows after it, and
  the block charges and judges that summary by its head. Its line ends with
  `[cut here: <call> reads the whole record]`, naming the `memory.get` in its `next`, which names the row's namespace,
  key and agent, and its user and session where they are not `-`.
- `tokens_estimate` and `fill_ratio` report budget pressure. `tokens_estimate` counts all of `rendered`;
  `fill_ratio` is the tokens without the `skills`, `other_namespaces`, `taken_up_memories`, `private_notes` and
  `vocabulary` sections over `token_budget`, so it is the same figure with and without them. Nor does it count what
  the lines say of a replaced decision.
- `session_id` names the session that reads. The working-memory and stack sections read the rows filed under it. The
  memories, decisions and procedures sections read every session's rows, so a new session is served what earlier ones
  wrote; `read_scope: own_session` keeps them to the request's session.
- The `memories` section opens with one line, with no citation, for each name of the query that a person marked not an
  entity: `('<name>' is marked not an entity in this namespace)`
  ([a name's cluster](./entity-graph.md#a-names-cluster)). When the search prints no hit, those lines are the section.
- `section_meta.memories` and `section_meta.decisions` carry the verdict of the memory search behind both sections,
  `abstain`, `retrieval_confidence` and `retrieval_risk`. When every hit is a decision, the `decisions` entry is the only
  one that has it, also beside a `memories` section of only the not-an-entity lines. The MCP answer leaves `section_meta`
  out and carries `abstain: true` when the search abstained, and its `retrieval_risk`.
- A line of the `memories` section is `- [<citation> <labels>] <text>`, or `- [<citation>] <text>` with no label: it
  carries a label only where the label tells the reader something to act on. `source=` is printed for a hit that is not a plain fact (a transcript chunk,
  a summary). `by=<actor>` names the writer of a memory another principal wrote, and `by=unknown` a memory with no
  single recorded writer; a line with no `by=` is the caller's own write, which the pack's first line says of this
  section alone. A line of the `decisions` section names its writer whoever wrote it, and a profile or knowledge
  entry of `memory_stack`, a `knowledge` passage and a `conversations` line name none. `code_state=`, `rev=` and the day are
  printed for a link that is not `fresh` ([memories linked to code](../concepts/memory.md#memories-linked-to-code)).
  The key is on the line once, in the citation; a key the label escapes also follows the text as `(#<key>)`.
- A session's hint note (`hint:<session>`) is a line of the `memories` section like a fact; of the hints the vector
  search finds, at most one is kept ([fact quality on the read side](./memory/extraction.md#fact-quality-on-the-read-side)).
  A hint line that does not fit is left out and the list goes on.
- A definition of the `memories` section whose dispute object lists other definitions
  ([reading the memory section](#reading-the-memory-section)) is followed by each of them as a line of its own,
  `- [memory:<namespace>/<other key> by=<writer>] <lead> <text>`, directly after the definition's line and never under
  the definition's writer. These lines count in the section's budget and are dropped before the definition's line is:
  one that does not fit is left out and the list goes on. A definition whose state is `suspected` or `confirmed` ends
  with `(disputed: the definitions of this name may not all be shown in full)` when one of the listed definitions is
  not printed or its dispute object reads `incomplete`
  ([what sets it](./memory/history-and-provenance.md#using-retrieved-guidance)). The first line printed under a
  definition ends with `(every claim: memory.definitions.disputes)`, the read that lists every definition of the name.
  When the section prints no such line, the first line that ends with the note names that read before the note. Another
  definition that is itself a hit is printed once, where it ranks, and its text starts with the lead. A definition
  whose other definition is already printed under an earlier hit starts with the lead that names it. A printed other
  definition is a served row: the pack's receipts name its version and hash, and the `use_guidance` list holds no
  entry for it. Under a memory search that keeps reviewed rows only, a definition whose current text no person other
  than its writer attested is listed without its text and the object reads `incomplete`
  ([reviewed rows only](./memory/search-and-ask.md#reviewed-rows-only)). The startup pack with no `query` runs no
  search: its `memories` section, and the `memory_stack` section of every pack, list rows. Each prints the other
  definitions of a `suspected` or `confirmed` definition as items of their own after that definition's item,
  `- [<other key> by=<writer>] <lead> <text>`, with the later lines of the text indented under the item; the
  `memories` section labels the item `memory:<namespace>/<other key>`, as it does with a query, and with no `by=` on
  the caller's own write. Such an item is no row of the listing: the section's citations name it as
  `memory:<namespace>/<other key>`, its served rows and `use_guidance` entries stay one for each listed row, and the
  pack's receipts name the other definition through the definition's guidance, printed or not. The rows are chosen
  first: these items are printed in the room the rows left of the section's budget, and one that does not fit is left
  out with the same closing note. The lead and the note are part of a line the section prints anyway; when the rows
  left less room than they need, the section holds the rest past its budget, and the pack's budget grows by as much
  ([what a listing prints](./memory/history-and-provenance.md#using-retrieved-guidance)). In every section, a pack cut
  to its budget keeps no definition without the other definitions printed after it, unless the definition's own line
  starts with a lead: the cut falls before the definition. The `procedures`, `decisions` and `knowledge` sections
  print no such line.
- A section that fails is empty; the pack still answers.
- With `deadline_ms`, the sections have three quarters of it, counted from the request's arrival at the server, so the
  token check and the request's admission come out of their share. A section still running then is left out, and the
  answer holds the sections that finished, with `partial: true` and a `partial_reason` such as
  `deadline 3000 ms: procedures not finished`. The caller has the answer inside its deadline when the round trip and the
  pack's assembly fit in the remaining quarter; nothing bounds those two. A `decisions` section is written from the
  memories section's hits and is left out with it, and so is a `taken_up_memories` section, which `partial_reason` then
  names. The memory search of a `taken_up` pack holds its answer for the taken-up hits for the smaller of 300 ms and a
  quarter of the deadline, and for no more than half of the time the sections have left when its home answer is built; a
  namespace with no answer by then is left out and `degraded` names it. The checks a `knowledge` or `memory_stack`
  section runs after the sections are not cut. The coding plugins' per-prompt recall sends its request bound as the
  deadline; without one the pack waits for every section, except that, with or without a deadline, it waits for `mentor`
  and `namespace_health` only until its other sections finish, if it runs any (below).
- `vocabulary` holds the namespace's [team vocabulary](./team-vocabulary.md#delivery): at startup an index of the
  terms agents are told, at most 100 tokens; in the other modes the lines of up to five terms `query` names, within
  `vocabulary_section_tokens` (250) or the caller's `section_token_budgets["vocabulary"]`, never under 80. It is
  served on top of `token_budget` (`section_meta.vocabulary.added_chars`), it is absent for a namespace with no term
  agents are told, and `section_meta.vocabulary` lists the terms served (`served_ids`) and those a governed
  definition the pack printed replaced (`shadowed`). It has no coverage leg: it reads the namespace's own terms, not a
  search.
- `coverage` lists one leg per section the request asked for (`only_sections`, and `include_knowledge`,
  `include_conversations` or `include_runs` for the sections served under one), in pack order, except `skills`,
  `other_namespaces`, `namespace_health` and `mentor` under a request narrowed to one user or session, which does not
  run them, and `vocabulary`, which has none. A leg is `searched`; `partial` with `sources_unread` for knowledge when
  its sources' states could not be read; `cut_off` with `deadline` for a section the deadline left out, or with
  `not_ready` for `mentor` or `namespace_health` when the other sections finished before its read did; `unavailable`
  with the error code for one that failed; or `skipped`, with `filtered_out` for one `reviewed_only` leaves out, with
  `identity` for `conversations` and `runs` under a narrowed request, which runs neither, and with `no_query` for a
  section without the words it searches by: `memories` outside a startup pack and `knowledge` without a query,
  `procedures` without a situation or a query, `conversations` without a query word long enough to index. It lists the
  sources of the namespaces the knowledge section searched and the copies it withheld, as `loom_search` does, in the
  summary view.
- `mentor` and `namespace_health` render only when they have something to say (`LOOM_MENTOR_TTL_SECONDS=0` /
  `LOOM_NAMESPACE_HEALTH_TTL_SECONDS=0` turn them off). The advice is stored for the whole deployment in
  `loom.stored_advice` (the health per namespace, the mentor's read per agent and window under a plain label scope, the
  one every reader of the namespace reads the same rows under): once it is older than the TTL, one process at a time
  computes it again while the others serve the stored one, up to twice the TTL, and a process that finds none it may
  serve computes its own. A mentor read with a step that failed, or under another scope, is not stored and serves only
  the process that made it. Every process caches what it read for the packs that share it, and builds the mentor's
  profile for each token and host from that read. A pack that runs other sections waits for it only while those run; on
  a cold cache the read goes on for later packs. `namespace_guide` renders only when the namespace has a
  [guide](./namespaces-and-sharing.md#a-namespaces-guide). Neither `mentor` nor `namespace_health` is rendered for a
  request narrowed to one user or session: the mentor's profile counts every user's calls under the agent
  ([the mentor](./namespaces-and-sharing.md#the-mentor)), and the health checks count every user's rows and calls in the
  namespace. `other_namespaces` renders only when one of the first nine other memory namespaces the caller has taken up
  has a guide or a pinned row, and never for a token narrowed to one user or session.

Section contents and limits: [working memory and profiles](./memory/working-memory-and-profiles.md),
[procedures and learnings](./memory/procedures-and-learnings.md).

```python
pack = await agent.context.pack("fix the flaky export test", mode="task", include_knowledge=True)
system_prompt = pack.stable_prefix + pack.volatile_suffix
team = await agent.context.pack("can I deploy on Friday", namespace_scope="taken_up")
print(team.sections.get("taken_up_memories", ""))
```

From the command line the same pack is `loom call context.pack query="can I deploy on Friday" namespace_scope=taken_up`.
Over MCP the pack tool's listing leaves the field out, as it does `deadline_ms`; a call that sends it, to the tool or
through `loom_op` with the operation's name, gets the section in `rendered`.

A knowledge line cited from a meeting or chat is dated by the day its first cited turn was said and carries the
same labels in its bracket; `discussion` lists, per such line, its `section`, `citation`, `item_index` and the hit's
`discussion` ([who said a passage](./knowledge.md#who-said-a-passage-of-a-meeting-or-chat)). The Python SDK's pack
carries the list as `pack.discussion`.

### A pack of reviewed rows only

`reviewed_only: true` builds the pack from the memory search alone, run with the field
([the rule](./memory/search-and-ask.md#reviewed-rows-only)). Three sections are served,
each holding only rows a person other than their writer attested at their current content:

- `memories`, the hits of the filtered search. The 20 unmatched chunks of `include_chunks`
  are not added.
- `decisions`, written from those hits. The decisions the pack otherwise reads by key are
  not read.
- `taken_up_memories`, for a pack that sends `namespace_scope: "taken_up"`: the search
  filters the taken-up hits by the same rule.

The `vocabulary` section is served too: an admin wrote every term in it, as namespace
configuration.

Every other section is left out, since nothing in it records a review by another person:
`skills`, `other_namespaces`, `working_memory`, `profile`, `namespace_health`,
`namespace_guide`, `mentor`, `memory_stack`, `procedures`, `knowledge`, `conversations`
and `runs`; and so are the caller's `private_notes`, unnamed. Their producers do not run. A pack with no `query` has no search to filter,
so its `memories` section is left out too, the startup recall included.

The answer names each section it left out that the request asked for (a section
`only_sections` excludes, or an opt-in section whose flag is off, is not named):

- `section_meta.<name>` is `{"skipped": "reviewed_only"}`, and the section has no entry in
  `sections` or `blocks`.
- The last line of `rendered` is `Left out (reviewed_only): <names>`, in section order. Its
  length is taken from the budget, so `rendered` stays within `token_budget`. Over MCP,
  where `rendered` is the pack's text, the line is what tells the reader the pack is not whole.

When the memory search fails or is refused, `memories` and `decisions` are empty, as for
any section that fails, and no other section answers in their place. A server that does
not know the field builds the whole pack and names the field in `ignored_args`.

```python
pack = await agent.context.pack("can I deploy on Friday", reviewed_only=True)
print(pack.rendered.rsplit("\n", 1)[-1])
# Left out (reviewed_only): skills, other_namespaces, working_memory, ...
```

## `context.offload` and `context.fetch`

`context.offload` (writer) parks a large tool result, such as a long log, and returns a one-line `pointer` with the
key, size and summary to put in the transcript instead. `context.fetch` (viewer) reads it back as a character slice
(`offset`, `limit` default 4,000, up to 64,000) or as the lines matching a case-insensitive regex `pattern` with
`context_lines` around them.

- An empty `blob_key` is content-addressed (`blob/<sha256 prefix>`); parking the same output twice stores one row.
- `summary` is the caller's one-liner; empty means the first 200 characters. No model call is made.
- A blob expires after `ttl_seconds` (default 7 days, 60 s to 90 days). The size cap is `LOOM_CONTEXT_OFFLOAD_MAX_BYTES`.
- Scope is the namespace: any agent in it can fetch the blob.
- Where it is kept: ClickHouse-only, a `loom.context_blobs` row (ZSTD-compressed). Under the Postgres authority, a
  head in Postgres and the bytes in the document bucket, or in a `loom.context_blobs` row without one; offloading
  the same content again under the same key moves the expiry and stores nothing new ([storage
  layout](../architecture/storage-layout.md#context-offloads)).

The SDK's `Session.offload` / `Session.fetch` wrap the pair for one session.

## Settings

| Setting                                                                      | Effect                                                                                                                                            |
| ---------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_MCP_LOOM_SEARCH_*`                                                     | Legs, floors and withholding rules ([Mcp](../reference/configuration.md#mcp)).                                                                    |
| `LOOM_MEMORY_SEARCH_FANOUT_KINDS`                                            | Namespace kinds the memory, profile and conversation legs span ([MemorySearch](../reference/configuration.md#memorysearch)).                      |
| `LOOM_MEMORY_SEARCH_FANOUT_MAX_NAMESPACES`                                   | How many of the caller's namespaces those legs read besides the addressed one ([MemorySearch](../reference/configuration.md#memorysearch)).       |
| `LOOM_KNOWLEDGE_SEARCH_FANOUT_KINDS`, `LOOM_KNOWLEDGE_SEARCH_MAX_NAMESPACES` | The knowledge leg's kinds and cap ([Knowledge → Search](../reference/configuration.md#search)).                                                   |
| `LOOM_MCP_TOOLSET`                                                           | Which tools `tools/list` shows ([toolsets](../reference/mcp.md#toolsets)).                                                                        |
| `LOOM_CONTEXT_OFFLOAD_MAX_BYTES`                                             | The largest body `context.offload` stores ([Context](../reference/configuration.md#context)).                                                     |
| `LOOM_SEARCH_PAGE_TTL_S`                                                     | Seconds a page stays readable ([MemorySearch](../reference/configuration.md#memorysearch)).                                                       |
| `LOOM_SEARCH_TOP_K_MAX`, `LOOM_SEARCH_SOURCES_MAX`                           | The most hits a section returns, and the most `sources` or `kinds` one search names ([MemorySearch](../reference/configuration.md#memorysearch)). |
| `LOOM_SEARCH_EXCLUDE_MAX`                                                    | The most refs one search names in `exclude` ([MemorySearch](../reference/configuration.md#memorysearch)).                                         |
| `LOOM_KNOWLEDGE_SEARCH_RECHECK_MAX_ITEMS`                                    | The most `recheck_permissions` served ([rechecking access](#rechecking-access); [Knowledge → Search](../reference/configuration.md#search)).      |
| `LOOM_SEARCH_CATALOG_USAGE_PRIOR_WEIGHT`                                     | How far a caller's own card reads lift its catalogue cards ([catalogue cards](#catalogue-cards); [Mcp](../reference/configuration.md#mcp)).       |

## Limits

- **An empty `loom_search` is not "nothing in Loom".** The memory leg may have abstained or rows may have been
  withheld; the text says which. Its first line, `searched` in the answer, says
  [where the search looked](./memory/search-and-ask.md#where-an-empty-answer-looked) and never mentions what the
  caller may not read.
- **Memory fan-out excludes code and tracker namespaces.** The scoped repository's decisions and documents join
  under a code scope; a separate tracker leg searches authorized tracker records. For code, use the code tools, or
  `memory.search` with that namespace.
- **A decision written moments ago may be missing on ClickHouse alone.** The repository's decision search keeps only
  the up-front read-your-writes check (a namespace marked as just written is read with sequential consistency). It runs
  no re-read of its own, and the home search re-reads only the home namespaces, so a decision written through another
  replica can be missed until replication catches up. Decisions are written rarely; an extra pass on every scoped
  search would cost more than it saves. Under the Postgres authority the decision search scores the repository
  namespace's owed deliveries from Postgres and reads sequentially while an unconfirmed marker of it stands, so its legs
  find a decision whose writer answered ([storage authority](../architecture/storage-authority.md#search)).
- **One call per question.** Repeating the same question repeats the ranking; call again only with `page`.
- **Pages expire** (`abstain_code="page_expired"`); search again.
- **Offloaded blobs expire.** A pointer in an old transcript can outlive its blob (`found: false`).

## Related

- [Search and ask](./memory/search-and-ask.md): the memory leg's modes, filters and abstain codes.
- [Retrieval and ranking](../concepts/retrieval-and-ranking.md): why a hit ranks where it does.
- [MCP reference](../reference/mcp.md): toolsets, identity defaults and the code-scope header.
- [Tracker](./tracker/overview.md): the duplicate check behind the tracker leg.

See [Using retrieved guidance](memory/history-and-provenance.md#using-retrieved-guidance) for the next step on a maintained result.
