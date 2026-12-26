# Tracker binding over Loom's store

A tracker binding with `store: loom` reads no external database. It serves the
[record contract](record-contract.md) from the documents, facets and strong links that
Loom already holds in a set of namespaces, such as the issues and pull requests a
[GitHub source](../../architecture/document-sources.md#a-github-source) syncs. `tracker.item`, `tracker.links`,
`tracker.similar`, `tracker.release` and `tracker.answer` answer from it with no external
registration, no credential and no feed job.

## What it reads

- **Items.** The documents of the binding's read namespaces whose address matches a
  family's template: issues at `github://{container}/issues/{number}` and change requests
  at `github://{container}/pull/{number}` by default. Only the containers a tracker
  namespace lists in `repos` are read, as for any tracker namespace. The `github` kind
  lower-cases a repository in its addresses, so a binding of that kind stores its `repos`
  and its audience containers lower-cased, and reads a repository a caller names in
  another spelling as that one.
- **Item columns.** `id`, `source_id`, `number`, `url`, `title`, `body`, `author`,
  `is_private`, `created_at` and `updated_at` come from the document itself. Every other
  column comes from the facet field `columns` maps it to, or reads as its contract default.
  The title drops the `#<number> ` prefix a code-host document carries.
- **Edges.** The strong links between two items the caller reads, of the relations
  `relations` maps to edge types, each end followed through a `moved` alias. A lead link,
  a removed link and a link whose validity ended are not edges, nor is a link of an
  extractor version that the
  [links audit](../../architecture/links.md#extractor-audits) serves as a lead, nor a row
  stored under the name of a derived rule that a read namespace registers, since a rule's
  links are computed at read. The reads that follow one item's links, such as
  `tracker.item`'s record, take no link of an item stored in a derived shadow, because
  Loom's link reads admit no shadow row. A list read that joins the whole `edges` table
  takes such a link when the caller's label scope reads the shadow.
- **Derived tables.** A table of `tables` is built from one family's items: one row per
  item, or one per value of its `explode` facet. Its columns read facets (`facet:<field>`),
  item columns (`item:<column>`, `item:container`) or the exploded value (`explode`),
  each optionally followed by `|upper` or `|lower`.

A logical table the binding does not project reads as an empty table, and the templates
that need it answer `not_provided`, naming it.

## Answers from Loom's reads

The ops that answer about an item's document read it as `knowledge.get` and `search.query`
read it, in-process and under the caller's reach. Each call is addressed to a read
namespace the caller reads, and the called op checks every other read namespace it names
as it checks a namespace a call names. The tracker checks the namespace it addresses
`knowledge.get` to the same way before the call, so each restricted read namespace it
reads leaves its `namespace.restricted_access` audit row once. `search.query` checks the
namespaces it is sent as reads, which leave no audit row, so a restricted read namespace
that a similar search reads leaves none, as the binding's own item reads leave none. No
call is addressed to the tracker namespace: a reader of a repository linked to a
standard tracker namespace reaches it with no role on it, so a call there would read a
namespace the caller cannot read.

- **`tracker.item` evidence.** Each item also carries `evidence`: its document as
  `knowledge.get` serves it, with `source_uri`, `namespace`, `title`, `source_link`,
  `created_at`, `authority` and `synced_from`, and no text. The title is the document's
  own, with its `#<number> ` prefix. An item whose document `knowledge.get` does not read,
  such as one stored only in a derived shadow, has no `evidence`. When the read fails, the
  items are served without `evidence` and the answer's degradations name
  `loom_evidence_unread`.
- **`tracker.links` edges.** `edges` holds the subject's links as `knowledge.get` with
  `links` (strong links, both directions, one hop) serves them for its document. That
  read is addressed to the item's own namespace, as the caller's own read of the document
  is, so it follows the link scope of a links read there, not the binding's read
  namespaces: that namespace and the caller's search fan-out from it (the namespaces of
  the kinds `knowledge_search_fanout_kinds` names, at most
  `knowledge_search_max_namespaces` of them, and none for an end user). A far end outside
  the binding is served, and a link stated only in a namespace outside that scope is not:
  by default the fan-out spans no tracker namespace, so a link stated only in one, the
  binding's own included, is not in `edges`. The relations are named as that namespace's
  relation registry names them. The one exception: a link to a private item, a document
  in a restricted read namespace or its shadow, is left out unless the tracker namespace
  is restricted and its audience holds the item's container, as every item read of the
  binding leaves it out. `edges` is null for a subject with no document `knowledge.get`
  reads for the caller, and for a graph that read cut. When the read fails, `edges` is
  null and the answer's degradations name `loom_links_unread`. A restricted tracker
  namespace that declares no audience serves nothing, and the answer is
  `tracker_unavailable: true`. The record's `fixes` numbers come from the subject's own
  `fixes` links, read in the binding's read namespaces.
- **`tracker.similar`.** One `search.query` of the knowledge section alone over the read
  namespaces the caller reads, at most 100 of them, the search's own limit; past it,
  `query.namespaces_unsearched` counts the ones left out. The query is the item's title
  and body, the caller's text and frames, at most 4,000 characters. The search keeps to
  the families' source kinds and, with an item, to documents created no later than it. It
  sends no literal pass, no query rewrite, no reranker, no preference and no similarity
  floor, folds copies, keeps one hit per document and asks for twice the items requested
  and one, at most `search_top_k_max`. The hits stay in their order when they are items
  of a requested family in the binding's containers, other than the query item. Each
  item's `why` is `["search"]` and its `distance` null; its `score` is 1 / (60 + its
  rank), the score of the candidate at that rank of one tracker leg. In the fan-out of a
  repository that links this binding and another tracker, it compares with the other
  tracker's candidates that one leg found, and a candidate several legs found can
  outscore it. `search_score` is the hit's own score. The one leg is `search`, which runs
  whatever `legs` names (a request with `legs: ["vector"]` is answered from Loom's search
  too), and `query.store` is `loom`. With an issue number, the record is read beside the
  search as on any binding: each item's `relation` is what the tracker graph records
  between the query item and it, and `query.record` is that read's status. A search that
  fails, that its deadline cuts or that skips the knowledge section, or whose items
  cannot then be read, answers `legs.search: tracker_unavailable` with
  `tracker_unavailable: true`, never an empty result.
  `incident` is in no family: a request that names it is answered over the others, and
  `query.not_served` lists `incident`.

## The spec

Only `store_spec.read_namespaces` is required:

```bash
loom call tracker.source.add org=acme name=code store=loom \
  namespaces:='[{"namespace":"qa-team","repos":["acme/widgets"]}]' \
  store_spec:='{"read_namespaces":["team"]}' dry_run:=true
```

The answer carries the spec the binding stores, with every default written out:

```json
{
  "read_namespaces": ["team"],
  "kinds": {
    "issue": { "kind": "github", "address": "github://{container}/issues/{number}" },
    "change": { "kind": "github", "address": "github://{container}/pull/{number}" }
  },
  "columns": { "state": "state", "merged_at": "merged_at", "base_branch": "base_ref" },
  "relations": {
    "fixes": "fixes",
    "references": "references",
    "duplicate_of": "duplicate_of",
    "caused_by": "caused_by",
    "backport_of": "backport_of",
    "reverts": "reverts"
  },
  "tables": {}
}
```

- `kinds` defaults to the `github` kind's issues and change requests. A template names
  `{container}` and `{number}` once each and ends with `{number}`.
- `columns` defaults to the facets the `github` kind writes on a change request when every
  family is of that kind, and to none otherwise. An explicit `{}` is kept.
- `relations` defaults to the contract's relations under their own names. Each relation
  must be registered in one of the read namespaces and hold one edge type.
- `tables` has no default: the `github` kind writes no release facets, so `release_items`
  reads as empty until a spec derives it, for example:

  ```json
  {
    "release_items": {
      "family": "issue",
      "explode": "release",
      "columns": {
        "release_version": "explode",
        "issue_number": "item:number",
        "issue_repo": "item:container",
        "status": "facet:release_status",
        "issue_state": "facet:state|upper",
        "fix_version": "facet:fix_version",
        "updated_at": "item:updated_at"
      }
    }
  }
  ```

`tracker.source.add` refuses a spec with more read namespaces than
`knowledge_search_max_namespaces`, a mirror, code store or derived namespace, a kind that is
no source kind or keeps no numbered items (only `github` item addresses end in a number), an
address outside its kind's, a decision relation (such as `supersedes`, which only decision
lineage writes), a relation no read namespace registers, and a relation a read namespace
registers as a derived rule, each with `BAD_STORE_SPEC`.
A namespace the caller does not administer answers 403 `AUTH_INSUFFICIENT`, in the words a
namespace that does not exist gets. A spec of the wrong shape, such as a template that does
not end with `{number}`, a namespace named twice, an unknown column or table, or two edge
types of one relation, answers `VALIDATION_FAILED`. The add waits until every replica runs
a build that reads such bindings, and answers 503 `rollout_incomplete` until then
([upgrades](../../operations/upgrades.md#tracker-bindings-on-looms-store)).

## Item ids

An item's id is `item_id(<family>, <host document id>)`: the host's stable id of the
document (`source_document_id` in its metadata), which a move or a change of visibility
keeps. A document without one takes its address instead, so its id changes when it
moves. An edge's ends carry the same ids as the items.

## Who reads what

A binding reads only its own org's namespaces, and each read only what its caller may
read:

- the read namespaces the caller may view, under a narrowed token's audience;
- the derived shadows of those namespaces whose label sets the caller holds;
- no document with an access list, no superseded version, and no body of a document with
  hidden text;
- no document every other read of its namespace leaves out: a copy of a source whose
  connection went unverified past the bound
  ([unverified copies](../../architecture/document-sources.md#copies-of-a-connection-nobody-verified)),
  or a document of a source set to withhold whose deletion clock is past its bound
  ([a source past its deletion bound](../../architecture/document-sources.md#a-source-past-its-deletion-bound));
- no edge whose other end the caller cannot read; such an edge is dropped and never
  counted.

A grant, directory, label, field class or relation registry state that cannot be read
refuses the read. A withhold state that cannot be read does not refuse: the read leaves
out what it could not judge, and its `degraded` notes say
`knowledge: copy_stamps_unread` or `knowledge: source_withhold_unread`. Copy stamps that
were not read leave out every copy in their namespace. Withhold cards that were not read
are answered from the namespace's last answer up to 600 s old, and a namespace with none
leaves out every document with a `source:` tag
([a source past its deletion bound](../../architecture/document-sources.md#a-source-past-its-deletion-bound)).
A namespace the directory classifies restricted gives private rows, which a standard
tracker namespace does not serve.
Background workers never read a binding on Loom's store: it has no caller. So the link
candidates and the embedding workers skip it, and the nightly backport report and the
weekly risk fit leave out a code namespace bound to it.

A read serves no item to a request a
[field class](../../architecture/sharing.md#field-classes) is hidden from in a read
namespace it reads, whichever fields the binding maps: its rows are projected in SQL and
none is masked. Each tracker op then answers as for a tracker that cannot serve, and its
`degraded` notes say `tracker: field_class_not_granted` and name the namespace and the
class as far as a note's bound holds them. `knowledge.get`, `knowledge.search` and
`knowledge.list` serve those items masked, and a grant on the namespace that lists the
class reads the binding. A class of a read namespace the request does not read refuses
nothing; declarations or grants that cannot be read refuse the read.

A run's record of its reads counts a reply as served from every read namespace and
readable shadow the caller's scope reads, with every label a row of it may carry, so a
write the run makes afterwards is labelled from them.

## What it does not serve

- **Computed link candidates.** `tracker.links` answers its candidates `not_computed`;
  its record's `fixes` come from the binding's strong links.
- **The tracker's own similarity legs.** No worker embeds a binding on Loom's store, and a
  search of item text by the tracker's own legs would scan every item's body: no lexical,
  frame, mention or vector leg reads it, and `tracker.similar` answers from Loom's search.
  A duplicate check's lexical and frames legs and its error names find nothing on it, and
  its vector leg admits the binding as a read does and answers `not_computed`: it embeds
  no draft and no item, and reads no vector. A bisect reads no vocabulary and no cause
  statements from it, and a review brief and a symbol history list no open issue that
  names a function.
- **Credential and mapping operations.** `tracker.source.inspect` and a
  `tracker.source.set_mapping` with neither `store` nor `store_spec` refuse a binding on
  Loom's store with `NOT_EXTERNAL`. Its mapping changes once it is
  [switched back](#switching-stores) to its external database. `tracker.source.rotate`
  replaces the credential of the external database the binding keeps, and refuses
  `NOT_EXTERNAL` on a binding added on Loom's store, which keeps none.

## Switching stores

`tracker.source.set_mapping` with `store` switches the store a binding reads; with
`store_spec` alone it changes the spec of a binding on Loom's store. Only an admin of every
namespace of the binding may send it, and `dry_run: true` checks and writes nothing.

```bash
loom call tracker.source.set_mapping org=acme name=code store=loom \
  store_spec:='{"read_namespaces":["team"]}' dry_run:=true
loom call tracker.source.set_mapping org=acme name=code store=external
```

- **To Loom's store.** `store: loom` takes a `store_spec`, or the one the binding kept from
  an earlier switch, and runs the checks of an add on Loom's store. It answers 503
  `rollout_incomplete` until every replica reads such bindings. While some items have no
  host document id, so their id follows their address, it refuses 422
  `IDS_FOLLOW_ADDRESSES` and names the count in `ids_follow_addresses`; a sync of their
  source records the ids, or `allow_address_ids: true` accepts them. A dry run answers the
  filled spec and the count. Any other call refuses `allow_address_ids` with `BAD_INPUT`.
- **Back to the external database.** `store: external` probes the database the binding
  keeps, with its stored credential, before it switches. An omitted `mapping` keeps the
  stored one; `mapping: null` returns to Loom's views. A binding added on Loom's store
  keeps no external database and refuses with `NO_EXTERNAL`. When the database's password
  changed while the binding read Loom's store, the probe refuses: `tracker.source.rotate`
  sets the new credential on the binding first, which stays on Loom's store, and the
  switch back then signs in with it.
- **What the binding keeps.** Its registry row keeps the other store's settings: on Loom's
  store the external connection, credential and mapping, on the external database the
  spec. Switching back needs only `store`. A switch deletes neither the vectors the tracker
  computed over the external database nor the embedding worker's cursors: no duplicate
  check reads them while the binding reads Loom's store, and the worker goes on from its
  cursors once the binding reads the database again. On Loom's store the row holds the
  `repos` and audience containers as Loom's addresses spell them, lower-cased where the
  kind lower-cases its addresses, as an add on Loom's store does, and keeps the external
  database's spelling beside them for the switch back. An audience set meanwhile is kept in
  both spellings: a container the namespace already names, as a container or a repository,
  keeps the database's spelling even when sent as the listing spells it, and a new one is
  kept as sent. An older release's write of the row drops the database's spelling. Where
  the kind lower-cases its addresses, the binding keeps serving from Loom's store and takes
  a new spec whose kinds lower-case containers, but a switch back, or a spec whose kinds
  keep containers as given, refuses 422 `DATABASE_SPELLING_LOST`. Reading the external
  database again then takes removing the binding with `tracker.source.remove`, which
  deletes its tracker namespaces and their grants, and adding it again. Under kinds that
  keep containers as given, Loom's spelling is the database's, and nothing is lost.
  `tracker.source.list` shows a binding on Loom's store with the `host` and `database` it
  keeps, empty when it keeps none, and an external binding with the `store_spec` it keeps
  to an admin of every one of its namespaces. The dashboard's Store… starts from that spec
  and sends each field the admin leaves as it is.
- **When a switch is served.** Each request reads the store its binding names by the
  binding's key, at most a second old, so every replica serves a switch from its next
  request, with no restart. A replica whose registry snapshot still names the other store,
  or another spec, reads the registry again once, and the requests that see the same
  change meanwhile wait for that read rather than send their own. A request that can read
  neither answers `tracker_unavailable` rather than read the store the binding left.
  `tracker.source.check` reads the binding's store the same way, checks the spec its row
  names, refuses a binding retired on another replica as no source, and answers 503
  `BACKEND_UNAVAILABLE` with `reason: "sources_registry_unread"` when it can read neither.
  The dashboard reads the Trackers list again past each replica's snapshot after each
  change it makes.
- **Item ids.** Ids do not change across a switch when the external database's
  `upstream_id` is the item's host document id, as the [tracker feed](github-feed.md)
  writes it: both stores then derive the same [item id](#item-ids).
- **Audit.** Each switch writes one `tracker.source.store_switch` audit row in each
  namespace of the binding, all in one insert, before its registry row: the binding's
  name, `from`, `to`, the spec's digest (`store_spec_sha256`), `ids_follow_addresses` and
  `allow_address_ids`. When the audit rows cannot be written, the binding is not switched.
  A registry write that fails after them leaves rows that record an attempt: the store
  `tracker.source.list` shows, read from the registry row, is the one the binding reads.

## Checking a binding

`tracker.source.check` and `loom tracker-contract-check` report a binding on Loom's store
from its stored spec, with no credential: what it provides, the columns it holds and each
template's readiness. `tracker.source.check` checks the audience of each restricted
namespace against the same report, and `tracker.source.set_audience` the audience it sets.
A namespace that declares no audience is named as serving nothing, and the containers an
audience declares are not sampled.

`tracker.source.check` also reports `health`, counted in the read namespaces the caller
reads. The figures are the whole binding's, not one tracker namespace's: they count the
private items the caller reads, those of a restricted read namespace or its shadow,
whatever audience a tracker namespace of the binding serves.

- `items`: the items of each family, each counted once by its address, even when two read
  namespaces, or one and its shadow, hold a copy;
- `ids_follow_addresses`: the items whose document holds no host document id, so their id
  follows their address until a sync of their source records the id;
- `columns`: for each mapped item column, the share of the items that hold its facet;
- `links`: for each mapped edge type, the strong links that hold now between two of the
  items it counts;
- `unreadable_namespaces`: how many read namespaces the caller cannot read, a count with
  no names.

Three statements read the figures side by side: one for the items and their ids, one for
the columns and one for the links. Each reads every item of the binding, so each runs
under `tracker_source_check_timeout_s` (8 seconds by default), the check's own bound.
Each figure stands alone: one whose statement fails, such as one past that bound, is null
while the others are served, and the answer's degradations name `loom_health_unread`;
`columns` is null too when `items` is. A caller who reads none of the read namespaces
gets every family, column and edge type at 0. A request a field class is hidden from gets
the figures too: they are counts, and no statement of them selects a value. `health`
itself is null when the caller's reach over the binding cannot be read, for example with
no signed-in caller where auth is required, and while `LOOM_TRACKER_LIVE_SERVE` is off,
which refuses every tracker read.
`loom tracker-contract-check` has no caller, so it prints the call that reads them in the
binding's org: `loom call tracker.source.check name=<name> --org <org>`.

`tracker.source.list` shows its row with `store: loom` and `mode: loom`, a closed breaker,
no freshness counts and no feed, and its `store_spec` to an admin of every one of its
namespaces. The dashboard's Trackers list shows the same row, with a Store… action that
checks and sends a switch, and a preview of one item as `tracker.item` returns it.

## Cache and erasure

A read's rows stay in the process cache for at most `tracker_loom_store_cache_ttl_s`
seconds (30 by default, at most 300; 0 caches nothing), keyed by the caller's read scope.
A deleted or erased document leaves tracker answers within that bound. No other cache
keeps what a read of the binding answers, as it follows each caller's reach: a review
brief that read it is served and not stored, a pull request's context pack leaves its
tracker section out without reading it, and a duplicate check that read it is not
replayed. A review brief's tracker, history and blame sections all read the binding, so a
code namespace bound to it has no stored brief: the ingest builds none, and each
`code.review_brief` call runs the full build, whose time the answer's `build_ms` reports.
The binding keeps no copy of the documents, facets or links it reads; its registry row
holds namespace names, kinds, facet fields and relation names, and no content.

## Load

A read by item ref or by one column's values reads about one granule of each table per
item it names, whatever the store's size. A read by ref binds the items' addresses
against the documents' primary key and reads their facets from the facet rows keyed by
item, in one read for every facet column. A read by value first finds the items holding
the value by the facets' `(field, value)` key, then reads those items the same way.
`tracker.similar` reads its hits' items by their own refs, so that read names only the
hits, however many repositories the namespace holds. A list read with neither, such as
counts by severity or the health figures, reads every item of the namespace's
containers, and each facet field it reads whole. `bench/tracker_store_load.py` loads a
store of a given size on a dedicated ClickHouse and measures each tracker op's latency
against its budget; it makes no provider call. Its load writes each item's chunk, with a
vector of the fake embedder, and a `github` source in each namespace, so Loom's search
finds the items for `tracker.similar` on a server that runs that embedder on the
ClickHouse storage authority; it refuses any other server. The op's verdict is
`withheld` while no call returned an item. It also measures `tracker.source.check`,
whose verdict is `withheld` when a call's health leaves a figure unread.

## Related

- [Record contract](record-contract.md): tables, columns, mapping mode, sources
- [Tracker overview](overview.md): what the ops answer
- [Configuration reference](../../reference/configuration.md#tracker)
