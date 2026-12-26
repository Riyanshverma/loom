# Decision lineage

The decision extractor mines decisions from knowledge documents
([extract decisions from a document](../features/tasks-and-decisions.md#extract-decisions-from-a-document),
[mining decisions](../features/knowledge.md#mining-decisions)) and from merged pull
request descriptions
([decisions in pull requests](../features/tasks-and-decisions.md#decisions-in-pull-requests)). Each decision it records
is a memory row; its lineage edge records the document the row was mined from, the
section, the quotes the model cited and what happened to the row since. This page
explains the edges, who writes them, how the extractor and the lineage worker read them,
when a decision stands behind a person rather than its document, how a decision whose
document is gone reads, how an erasure reaches the quotes, and how a decision's version
and digests are read.

| Term               | Meaning                                                                                                                                                                              |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Extractor decision | A `loom.memory` row with `memory_type = 'decision'`, agent `loom-decisions`, user and session `-`, whose `source_resource_id` is `knowledge:<doc_namespace>/<source_uri>#<section>`. |
| Lineage edge       | One row of `loom.decision_sources`: the decision `(namespace, memory_key)` was mined from the document `(doc_namespace, source_uri)`. Only extractor decisions have edges.           |
| Incarnation        | A decision key outlives its `memory_id`: a write over a tombstoned head draws a new one. Each edge carries the `memory_id` it was written for.                                       |
| Own edge           | An edge whose `memory_id` is the key's current row's.                                                                                                                                |
| Earlier edge       | An edge whose `memory_id` names an earlier incarnation of the key: the record that that incarnation was mined from that document.                                                    |
| Gone document      | A document whose head is deleted, or that has no head at all, read where its last write is (Postgres under the Postgres memory authority).                                           |

## The table

`loom.decision_sources` is a `ReplacingMergeTree(version)` keyed like `loom.memory`:
`(org, namespace, agent, user_id, session_id, memory_key, doc_namespace, source_uri)`, so
one key has one edge per document it was mined from. Besides the key, an edge holds the
row's `memory_id`, the cited `section` and `doc_revision` (0 when unknown), the
document's `origin`, `item_type` and `item_time` read from its metadata, the source's
name from its `source:<name>` tag, the uploader of the cited revision (`doc_user_id`, ''
when unknown), up to six verified quotes (`quotes`, JSON, outcome quote first, each at
most 600 characters), the support check's flags, and the edge's `state`, `cause`,
`kept_by`, `pass_id` and `judged_version`. Bloom filters on `source_uri` and `memory_id`
serve "the decisions of a document" and "the edge of a row". The columns of a decision's
versions, `said_at`, `speaker` and `speaker_keys`, `record_ids`, `scope` and `stance`
([versions and their sources](#versions-and-their-sources)), are written by the extractor
([versions and scopes](#versions-and-scopes)). A re-mine's rewrite writes `said_at`,
`speaker`, `speaker_keys` and `scope` once every live server keeps one record per mined
decision, and keeps the stored ones before then. It keeps the stored `record_ids` and
`stance`, which only a placement or a version write's pin sets, except over an earlier
incarnation's edge, whose versions and stance are of a row that is gone.

| State     | Meaning                                                                                                                 |
| --------- | ----------------------------------------------------------------------------------------------------------------------- |
| `live`    | The decision is served, or standing and judged later; its document was live when the edge was written.                  |
| `kept`    | The document is gone and the row stays, frozen (below); `kept_by` says why. The decision reads "source gone".           |
| `retired` | The row was tombstoned with no content refusal; `cause` says why.                                                       |
| `deleted` | The row was purged. The edge holds no quote, flag, section, address or uploader: `source_uri` and `doc_user_id` are ''. |
| `refused` | The decision's content was refused. No extractor write, drop or backfill touches it.                                    |

The extractor writes `live` edges; the lineage worker's backfill writes `live` and
`kept`, its cascade (below) `retired`, `kept` and `live`; the decision purge writes
`deleted`. No writer sets `refused` yet; the store's `set_edge_state` writes every state,
and every reader above handles them.

## Writers and the version rule

Every rewrite of a stored edge lands only over the version its writer read, at that
version plus one: `set_edge_state` and `rewrite_edges` insert the new head from the stored
row with a condition on the version, read the answer back and report a head that moved
since. `drop_edges` deletes an edge only up to the version it read, by its full key and
with no state predicate, so a version written since (an erasure stamp) stays and an
older `kept` version cannot surface under `FINAL`. No writer rewrites an edge from its own
copy. The one write of an own copy is the extractor's put-back of an edge its retire
dropped (below): at the version read, so an erasure stamp written since outranks it, and
only under a principal's delete of the row, which a namespace erasure or a purge does not
leave. Every list parameter is sliced to one form field (`ch_params.chunks`), so a few
hundred long addresses never exceed a field.

- **The extractor** (`server/memory/app/decision_extract.py`) reads its own rows on a
  document through their edges (`edges_of_documents`), pairing an edge with the key's row
  only when the edge names the row's `memory_id`. Before that read it gives each of its
  rows in the namespace it writes that cites the document with no own edge there the edge
  the lineage worker would (`decision_cascade.backfill_cited`), so a row an older build
  mined, or one revised from this document while its edge write failed, is revised or
  retired as its own. That read takes the namespace's extractor rows citing the document
  and anti-joins them with the edges at the document's address alone, which the
  `source_uri` bloom filter serves. A dry run writes no edge: it stops with an error when
  the backfill would write one. A row whose address holds an earlier incarnation's
  `refused` or erasure-stamped edge gets none, and the run reads it as another writer's.
  In the other namespace where an earlier run may have written the document's rows, the
  run writes no edge: it refuses when a row there cites the document through its own edge
  or would get one from the backfill, so a dry run and `--apply` give one answer. After
  its writes it records each row it wrote, revised or found unchanged
  (`decision_lineage.fresh_edge` for each, then one `decision_lineage.record_mined` over
  the pairs: one read of the rows' edges, one insert of the new edges, and one rewrite
  with its read-back per slice of the stored edges that changed): a new edge, or a rewrite
  of the key's edge at this document's address when that edge names another row, is
  retired while the row is served, or is live with other quotes, section, revision or
  source. The sync worker's `may_write` is asked before that write only when there is an
  edge to write, so a run with none is not stopped by it. A row's own `kept` edge stays,
  and so does its `retired` edge while the row is not served; a `refused` edge or one an
  erasure stamped is never rewritten; an edge at another address is never touched. Before
  it deletes its own row it drops the row's `live` edge, unless an erasure stamped it
  (`drop_edges` keeps the stamp): a tombstone under a `live` edge naming the row reads as
  a person's delete ([pull request descriptions](#pull-request-descriptions)). A drop that
  fails leaves the row, reported as refused. A tombstone that does not land, because the
  row was deleted or rewritten since the read, puts the dropped edge back at the version
  read only when the key's newest version is a principal's delete of the row
  (`lineage.deleted_by_principal`), so that delete still reads as one and an edge written
  since outranks it. Any other newest version keeps the edge dropped: none (a namespace
  erasure or a purge took the key's versions, and the edge's quotes with them), a
  cascade tombstone, a standing row (rewritten since, which the backfill gives an edge),
  or a `memory.delete_version` tombstone, which may be another run's retire of the row
  and would then read as a person's delete. So a principal's own
  `memory.delete_version` that wins this race is not told apart, nor is a delete
  ClickHouse does not hold yet under the Postgres authority, and a put-back that fails
  is listed in `refused` with nothing writing that edge again: in those cases the delete
  does not read as a person's, and a later run may write the decision again while the
  source states it. A row whose tombstone write fails stands without an edge until the
  next run's backfill gives it one. A failed edge step lists its
  keys in the run's `edges_unwritten`, as edges that may not be written: the row stays
  written, and the next run (or, for a document, the lineage worker) writes a missing
  edge. A rewrite that found the stored edge
  changed since the run read it (an erasure stamp, or another writer's rewrite) lists its
  key in `edges_moved`: the edge stays as stored, since nothing rewrites a stamped edge and
  the lineage worker never rewrites a row's own edge, so only another run on the document
  updates it. Neither is a refusal, so the sync does not mine the document again for it.
- **The lineage worker** (`decision_cascade`, below) writes the edge of each standing
  extractor row that has none of its own.

An earlier edge is kept, never dropped: the key's versions keep that incarnation's text
(`memory.history`), and an erasure of its document reaches that text through the edge.
The extractor's check for rows in another namespace (`_rows_elsewhere`) counts a live
row there that carries its own edge on the document, or that has no edge yet and would
get one from the backfill; an edge alone, or an earlier one, is no row.

## The frozen rule

A decision whose row a person or a process stands behind is frozen: the extractor does
not revise it from its document, and a removal of its document keeps it. The first match
names the reason (`lineage.frozen_reason`):

| Order | `kept_by`  | True when                                                                                                                                                |
| ----- | ---------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1     | `pinned`   | The row is pinned.                                                                                                                                       |
| 2     | `attested` | `memory.verify` attests the row's current content.                                                                                                       |
| 3     | `edited`   | The first version holding the row's current content was written by an actor other than the extractor's (`EXTRACTOR_ACTORS`).                             |
| 4     | `outcome`  | `decision.outcome` recorded an outcome (`decision:outcome-known`).                                                                                       |
| 5     | `restored` | The row's own edge is `kept` with `kept_by = restored` while one of its own documents is gone: a person restored the row after its document was removed. |

The author comes from `loom.memory_versions` (`decision_sources.content_authors`, the
actor of the first version holding the head's `content_sha256`). `EXTRACTOR_ACTORS` is
the sync worker's actor, the `loom decisions` commands' (`process:cli:decisions`),
read-back's (`worker:code-pr-decisions`) and '' (a row written before actors were
recorded): a new extractor caller under another actor must be added, or its rows read as
edited. An author that could not be read is never guessed: the extractor keeps the row
as it is, and the lineage worker writes no edge for it that pass. An earlier edge never
freezes a row: a person restored that incarnation, not this one. A restore freezes the
row only while one of its own documents is gone: once every one is live again the row
answers to them, so the cascade releases its edges, or purges it when the privacy mark
reaches it (R9).

The extractor reports a frozen row the document contradicts: it tags it
`source-changed`, counts it `flagged_pinned` and prints the body a maintainer may record,
with a note that names the reason. It reads a recorded outcome from the decision's
record rather than the tag, right after pinned and attested: recording an outcome
rewrites the row's text, so the rule reads its writer as an edit, and a re-record from
the document would drop the outcome. Such a row is kept by its record and has its own
report line ("its outcome is recorded; re-recording would lose it").

## Backfill

The `decision_cascade` worker (every 300 seconds) gives each standing extractor row that
has no own edge one: a row an older build mined, or one written while its edge write
failed. A pass visits the namespaces that hold edges and those a discovery read found
holding extractor rows (the discovery runs every six hours, 30 minutes after a failed
one), in key order from the cursor the worker supervisor stores. A namespace is
backfilled only when its write mark moved, its last run stopped at its row bound, or six
hours went by, so a quiet namespace costs no statement; no namespace starts past 80% of
the pass deadline. One namespace's turn runs under its lease
(`decision_cascade:<org>:<namespace>`) and reads at most 2,000 rows, in batches of 500
keys that hold no own edge (`unbacked_keys`), resuming after the last key it read.

For each row it parses the citation and reads the document's head:

- a citation that names no document gets no edge, with one warning per pass for the key;
- a live document, or a row that is not `active`, `conflicted` or `proposed`: a `live`
  edge with no quotes and `doc_revision` 0;
- a gone document and an `active`, `conflicted` or `proposed` row: the frozen rule
  decides: `kept` with `cause = unknown` and the reason, or `live` when nothing freezes
  the row;
- the key's earlier edge at the same address is rewritten over the version read; a
  `refused` edge or one an erasure stamped stays.

A new edge is written at the time the backfill read that the key had none, so an edge the
extractor writes for the row in the meantime, with its quotes, outranks it under `FINAL`.

The backfill writes edges only, never a memory row. Its status row counts `backfilled`
and `namespaces`.

## Pull request descriptions

Read-back runs the extractor over a merged pull request's title and description
(`pr_decision_extract.extract_pr`, `loom decisions extract-pr`). The source is not a
knowledge document, so `extract_document` loads a document into an `ExtractSource` and
`extract_pr` builds one for the PR, and one `extract_source` reads either.

- **Citation and edge.** A row cites `pr:<host>/<owner>/<name>#<n>`
  (`lineage.pr_citation`, parsed back by `parse_pr_citation`), which is also the edge's
  `source_uri`, with `doc_namespace` the repository's trunk code namespace where the rows
  go. The edge reads origin `document` and item type `pr_description`, so every read that
  serves `origin` keeps its closed list. Its `section` is '', `doc_revision` 0,
  `doc_user_id` `-` and `item_time` the merge time. Its quotes have no character range
  and no turn: the description is read stripped of its Loom block, comments, checkbox
  lines and CI blocks, which is no stored text a range could count in.
- **Own-edge backfill.** The lineage worker and the document backfill read `knowledge:`
  citations only, so before its read a PR's run gives each trunk extractor row whose
  citation is exactly this PR's and that has no edge at it (`unbacked_keys(exact=True)`)
  the `live` edge with no quotes (`_backfill_pr`); its own edge step then rewrites that
  edge with the quotes. A dry run stops with an error when such an edge is owed, and a
  failure of the backfill stops the run before any model call, as a failed read of the
  extractor's rows does. A row whose address holds a `refused` edge gets none.
- **Held candidates.** The support check reads, beside the extractor's stored rows, the
  lines of the PR's unedited Loom block (`block:<i>`), the statements of the team
  decisions the PR's linked runs recorded in the trunk (`run:<i>`, at most 5 runs and 50
  decisions), and the decisions a person deleted (`deleted:<i>`, at most
  `LOOM_MEMORY_DECISION_EXTRACT_KNOWN_MAX`). A candidate it names as the same as one of
  them writes nothing and reports `already_in_block`, `already_recorded` or
  `deleted_by_person`. Those ids never enter the verdicts on stored
  rows, so the retire step never judges them. A held candidate does not keep the retire
  step off the extractor's own row under its key: a row the description no longer states
  is deleted, or tagged `source-changed`, as any other.
- **Deleted by a person.** A tombstone carries the deleted row's own actor, so the
  edge and the trace tell who deleted the row: the extractor's own retire drops the
  row's edge before its tombstone, the cascade turns it `retired` or stamps its tombstone
  `decision_cascade:`, and the decision purge blanks its address. A key whose newest
  version (`decision_sources.last_versions`) is a tombstone of the row its `live` edge at
  the source names, under any other trace (`lineage.deleted_by_principal`), and whose
  outcome quote the source still holds, is a decision a principal deleted
  (`memory.delete`, `memory.apply`, `memory.move`, a blacklist sweep). A candidate under
  any such key, listed or past the cap, or one the support check matches to a listed
  one, writes nothing. A row the cascade
  deleted is written again while the source states it. A pipeline that comes to
  tombstone extractor rows must drop or mark their edges, or its deletes read as a
  person's. An extractor of an earlier build tombstoned the row first and dropped the
  edge after, so where that drop failed the edge stays `live` under the extractor's own
  tombstone: nothing stored tells it from a person's `memory.delete_version`, and the
  decision is held as `deleted_by_person` once the source states it again in the same
  words ([rolling upgrades](rolling-upgrades.md#the-rules), rule 349). Documents follow
  the same rule.
- **Never gone.** A merged PR's description stays where it is and no knowledge document
  backs it. An address of the citation's shape (`lineage.PR_ADDRESS_PATTERN`, read by
  `is_pr_address` and bound for `match` in the statements: `pr:`, three or more non-empty
  path parts and `#<n>`) with no document row and no privacy removal record there is a
  PR's description (`decision_causes.is_pr_description`) and reads live: the cascade's
  candidate statement and its batch, and the M1 check, so a row with a PR edge is never
  retired for a removed document, and R4 leaves the PR edge when another hand tombstoned
  the row, so read-back still tells that delete. `removal_effects` counts a row that also
  has a PR edge as live elsewhere. A knowledge document stored at an address of that
  shape reads as any document does: gone once removed, and still gone by its record once
  a privacy removal purged its rows, so the cascade retires or purges the decisions
  mined from it. Another address that starts with `pr:` (`pr:notes.md`) is never a PR's
  description.

## Source gone

A decision whose own edge is `kept` reads as standing while its source is gone:

- `use_guidance` answers `freshness.source: missing` for it (one read of the kept edges
  by memory id; a failed read leaves the other states and records the degradation
  `use_guidance: lineage_unread`), so its guidance asks to recheck the source;
- the curator's stale list and the worklist's `evidence_changed` kind list it with
  `source_gone` ([a cited document](curator.md#a-cited-document)), read from the
  namespace's kept edges of served rows.

The extractor leaves a row's own kept edge, and the backfill skips a row that has one;
the cascade turns it back to `live` once a document it cites is live again.

## A quote on a search hit

`search.query`'s memory section serves a mined decision's hit with `quote`: where its outcome quote was said
([unified search](../features/unified-search.md#searchquery-over-http-and-the-sdks)). The search's guidance step reads
it with the decisions' trust fields, in the same round: the edges of the page's extractor rows, and the facts of the
documents their citations name (`discussion_reads.item_facts`: the title, the links, the recording file count) in each
namespace the caller may read as a viewer. A namespace of a decision the search served counts as read; a grant that
cannot be read counts as none and names `identity: decision_source_unverified` in `degraded`.

The block is built from the row's own edge: its first quote, the speaker, time, offset and link `quote_out` serves,
and the quoted document's title and address. It is served only when that document's facts were read and the caller
reads its namespace, so a hit never names a document its caller cannot read, and a copy the namespace's reads
withhold has no facts. The quoted words stay on the single-row reads. With the facts read, a check flag on a later
recording file names the file count ("0:05 into recording 2 of 2") to a reader of the document, as `memory.get` does,
and only the file number to a reader of the decision alone.

The reads run under the guidance step's bound. Past it, the hit is served without `quote` and `degraded` names
`decision_trust: item_facts_unread`. A later page serves its hits from the parked list, which holds no trust fields,
and runs no quote read; an answer for another time runs no guidance step and serves none. `memory.search` asks for no
quote and reads no cited document.

Nothing is stored: a person erasure that rewrites a quote, or a purge that removes its document, changes what the
next search serves. An older build answers without `quote`.

## The cascade

A mined decision answers for its document: once the document leaves every read, the
decisions mined from it alone go too, and a document restored within 14 days brings
them back. This is the extractor contracting its own rows (the belief-revision lens:
Contract), so the cascade touches only extractor decisions, and never a row a person
stood behind, except that for a provider's terms it also purges, one hop, the rows any
writer derived from such a decision ([terms causes](#terms-causes)). It runs in the
`decision_cascade` worker after the backfill, as a sweep over the edges rather than a
hook in each removal path: a document leaves through `knowledge.delete`, `bulk_delete`,
`move`, a sync's retirement, a source's removal, a TTL, an N-1 replica's delete or a
privacy removal, and one reader of the edges sees all of them, whichever build or
authority wrote the tombstone.

### Candidates

One statement per namespace (`decision_sources.candidates`) selects the keys with work,
at most 2,001 so a cut page is seen, fresh keys first (an own `live` edge whose document
is gone) and the rest in an order that changes every five minutes, so a cut never
starves the same keys. It joins the namespace's edges that are not `deleted` to the
documents they cite, the key's head and the privacy records of the cited addresses (a
PR's description reads live), and selects a key when:

- an own `live` edge cites a gone document;
- a privacy removal reaches the key: an own `refused`, `retired` or `kept` edge, a `live`
  edge of a standing row that is not served, or an earlier edge in any state;
- an edge carries a privacy cause it has not acted on (the mark, below): one the cascade's
  own phase 1 stamped, an erasure's, or the governance pass's rolling leg's, which stamps
  `rolling_expired` once a window on each markable edge citing a rolling source, state and
  keeper kept, since every such decision was mined before the window
  ([rolling sources](source-governance.md#rolling-sources));
- a `kept` edge's document is live again, or the row changed since it was judged;
- an own `retired` edge's row is standing again, or its document is live again within
  14 days while the row is tombstoned.

Each arm selects only keys with work, and acting removes the key from every arm, so in
steady state the statement selects nothing: a key the cascade judged (`judge`, below)
records the head version on its edges and is selected again only once the row moves.

### Deciding

`lineage.decide` is pure (`server/memory/domain/lineage.py`): it takes the head, the
frozen reason (the frozen rule above), and each edge with whether its document is live
and the cause of a gone one, and answers one verdict: `retire`, `delete`, `keep`,
`revive`, `release`, `judge`, `drop` or `none`. Its rules, first match:

| Rule     | When                                                                                                 | Verdict                                                                     |
| -------- | ---------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| R0       | An own edge is `refused`, or the row is marked wrong (`rejected`).                                   | `delete` under a privacy removal, else `judge`                              |
| R1, R2   | No row is left.                                                                                      | `delete` under a privacy removal, else `drop`                               |
| R2p      | The row is tombstoned and the mark reaches it.                                                       | `delete`                                                                    |
| R3       | The cascade tombstoned it, every own document is live again, an own edge was retired within 14 days. | `revive`; `none` while another writer holds the key (R3r)                   |
| R3p      | The row is tombstoned and every own document was removed, one for privacy.                           | `delete`                                                                    |
| R4       | Another hand tombstoned it.                                                                          | `drop` (own `live` edges only; a PR edge stays)                             |
| R5       | The cascade's tombstone is in, every own document is gone and an own edge is still `live`.           | `retire` with no memory write                                               |
| R6p, R6  | A standing row that is not served (superseded, duplicate).                                           | `delete` under privacy; `release` once its documents are back; else `judge` |
| R7       | Served, every own document gone, an own edge `retired`: a person restored the row.                   | `keep` (`restored`)                                                         |
| R8       | Served and frozen, every own document gone or the mark reaches it.                                   | `keep` with the frozen reason                                               |
| R9       | Served, not frozen, every own document gone with one removed for privacy, or the mark reaches it.    | `delete`                                                                    |
| R10      | Served, every own document gone.                                                                     | `retire`                                                                    |
| R11      | Served, every own document live, an own edge `kept` or `retired`.                                    | `release`                                                                   |
| R12, R13 | Otherwise.                                                                                           | `none`                                                                      |

A decision that still has one live own document stays. Only own edges decide the
document set: an earlier incarnation's edge is a record, and counts only through the
mark (`M`): a privacy cause on it, or a privacy removal of its document, purges the key
whatever its row cites now, since the row's words may repeat the removed text. A row
written by an agent other than the extractor under the same key (`other_writer`) is
never revived over.

### Causes

Each gone edge gets one cause (`decision_causes.py`), first match: the edge's own privacy
cause; a privacy removal record of the gone head's `doc_id` (any document's when no row
is left); the address's move audit row (`moved`), else its newest delete row when someone
other than the sync wrote it (`deleted`), each counted only for that tombstone: a move's
row from the tombstone to 60 seconds after it, a delete's from 60 seconds before it; a
restorable removal record of that `doc_id` (`source_retired`, `store_retired`,
`copy_expired`: a sync's retirement records one, which names its cause before its delete
row does); the sync's own delete row (`store_retired`); any other tombstone (`deleted`);
no row: `ttl` where documents expire, else `unknown`. The audit rows come before the
record because a restored document keeps its `doc_id`: a person's delete after a restore
answers `deleted`, never the cause of the retirement the restore undid. A `deferred`
privacy record is never a privacy cause: a held document stays restorable, and its
decisions retire like any deleted document's.
`excluded` is a cause only the deleted list reads (`knowledge.list` `deleted_only`).

### Acting

- **Retire** tombstones the row with trace `decision_cascade:<cause>`, exactly over the
  head it read, with no content refusal: a restored or re-uploaded document is mined
  again. Own edges go `retired` with the version tombstoned as `judged_version`.
- **Keep** writes `kept` with the frozen reason each own edge whose document is gone or
  that carries its own privacy mark, and each earlier edge the mark names, with its own
  cause; under a privacy cause their quotes and check flags are emptied (section and
  address stay). An own edge whose document is live follows the document: a `kept` or
  `retired` one goes `live`, and a `live` one stays as it is. So a row kept only because
  an earlier edge's document was removed for privacy keeps the quotes of its own edges
  at live documents, and no arm selects the key again until the row moves; an own edge
  at a gone document takes that privacy cause and loses its quotes.
- **Revive** restores the row through `memory.restore` and turns its retired edges
  `live`. **Release** turns kept and retired own edges `live`. **Judge** records the
  head version on own edges. **Drop** deletes own `live` edges, each up to the version
  read; under R4 it leaves a PR edge
  ([pull request descriptions](#pull-request-descriptions)).
- **Delete** runs in two phases. Phase 1, in the same pass and never gated: every
  unmarked `live`, `retired` and `refused` edge of the key, own and earlier, is stamped
  with the privacy cause (state and `changed_at` kept), then a standing row is
  tombstoned with trace `decision_cascade:privacy:<cause>`, so the decision leaves every
  read at once and no person can restore it. Phase 2 calls `purge_decisions` with the
  vector copies left to the purge window, due 22 hours after the privacy record (or
  after the phase-1 tombstone for an erasure's mark). While `mutations_behind()` says a
  table holds two unfinished mutations, phase 2 waits for a later pass; the stamped
  cause keeps the key selected. For a provider's terms phase 2 first purges the rows
  derived from the decision ([terms causes](#terms-causes)).

Every edge write passes the edges as read, versions included, and lands only over that
version; a short answer leaves the key for the next pass. Each action writes one audit
subject (`decision.cascade`) with the memory id, the action, `reason:
source_removed:<cause>` or `source_restored`, and the address's hash, never the address.
A terms delete also writes one subject per derived row it purged, with
`reason: derived_from:<cause>` and the memory id only when one was read
([terms causes](#terms-causes)). A worker pass writes the subjects under the actor
`worker:decision-cascade`; a restore made by a request (`knowledge.restore`) writes them
under the caller.

A revive goes through `memory.restore`, so a row whose text a person refused since (a
deletion's content refusal or a blacklist pattern) or redacted since stays tombstoned
with its edges `retired`, and is tried again only while the restore window lasts.

### Terms causes

A provider's terms (`removals.TERMS_CAUSES`: `rolling_expired`) bound everything the
source's text produced, not only the extractor's decisions. So before phase 2 purges a
decision deleted for such a cause, `decision_cascade_acts.purge_derived_of` purges the
rows any writer derived from it, one hop. This is an exception to the rule that Loom
deletes only what its writer asked to delete, and it holds for these causes alone: every
other privacy cause purges the extractor's decisions only.

- **Which edges.** The live edges into the decision's key (`operator_edges.edges_into`)
  are read, and each counted `derived_from` edge is followed (`upstream.counted`: not
  tombstoned and not a run's reflection), a key of the batch included. A `depends_on`
  edge is not followed, nor an edge into a derived row: what was derived from a derived
  row is its own writer's business.
- **Only this decision's.** A decision key is logical, so an edge declared before the
  decision's head was created (compared in whole seconds, an edge's write time) was
  derived from an earlier decision at the key and is not followed, and at a followed key
  only a writer whose rows were written since the head was created is derived: its last
  write that is no other hand's delete (the cascade's own privacy tombstone counts), or
  for a promoted row its last promotion. A key whose head the batch did not read follows
  no edge: either its purge deleted the head, which it starts only once the derived rows
  are gone (a retry), or another removal took the head first and left what was derived
  from it.
- **Which rows.** Every identity holding a row at a followed `from_key`, found in
  `loom.memory` and `loom.memory_versions` (a tombstone, an older version and a row whose
  heads an earlier pass already removed included), the namespace's promoted row at the
  key with its history, and under Postgres the authority's memory and shared heads. The
  extractor's row at a key the same call purges is that decision's own and is left to
  it. Each live row first leaves every read: a memory head by the cascade's tombstone; a
  promoted row by a demote under the cascade's actor. The tombstone leaves the key's
  procedure runs to the purge. `decision_purge.purge_derived` then removes them
  ([the decision purge](#the-decision-purge)). Every other row found at the keys is kept:
  one not derived, one past the pass's budget, one that did not leave reads. A purged
  procedure's runs go by its agent and session, unless a kept row at the key has both. A
  key where none is kept is taken whole, and only such a key loses every procedure run,
  its learning candidates and the suggestions naming it. The key links and graph rows go
  at a key no other row holds live, and the cached answers and precedents citing a key go
  whatever is kept there.
- **Another terms decision.** An extractor decision found as a derived row whose own
  edges carry a terms mark that no delete has acted on yet is left to its own cascade,
  which purges what was derived from it first; the decision derived from it waits for
  it. A keep clears the mark. Decisions derived from each other, directly or through
  other decisions such a mark carries, would each wait for another for good, so none
  waits: when a decision of the call derives, along counted `derived_from` edges through
  marked decisions, from the one it found, that one is left to its own cascade as a
  decision of the same call is, and the call goes on. Its reads follow the edges out of
  the call's keys one hop at a time.
- **Order.** The decision is purged only once every row derived from it is gone: a pass
  finds none, or every row it found read clean after its purge. A row left keeps the
  decision for the next pass, which reads its edges and the history again. A row gets its
  own audit subject on the pass whose purge deleted its memory head or promoted row (a
  tombstone included), counted in `derived_deleted`: its `memory_id` (for a promoted row,
  the id it was promoted from, left out when no source row was read), action `deleted`,
  reason `derived_from:<cause>`, and the hash of the decision's first gone document. A
  later pass that finds the row again through its history, while that history's mutation
  runs, purges it again without a subject.
- **Cost and failures.** A pass purges at most 50 groups of derived rows
  (`DERIVED_GROUPS_PER_PASS`), a group being at most 500 keys of one writer, so a writer
  with more keys counts as several and the last writer taken may give only its first
  keys; the rest wait with their decisions. The suggestions and the key tables go once
  per call, before its groups, each statement binding as many keys as one form field
  holds. The mutations of the rows of every writer go once per call, after its groups and
  their residue checks, so however many writers derived rows from a decision, the pass
  after the one that deleted them finds none once the history's mutation is done, and
  one whose ids hold entity rows a pass later, since its history waits for their
  mutation: the decision is purged on that pass. A table running another mutation
  defers it a pass more.
  The pass's stop is checked before each row leaves reads, before those
  statements and between groups. A row whose tombstone or demote is contended waits
  quietly for the next pass, and one whose step or group fails is logged and noted
  without keeping the other rows back.
- **Reach.** An edge names keys, not identities: a writer allowed `memory.link` in the
  namespace can declare another writer's key derived from a decision, and that writer's
  rows written since the decision's head was created are then purged with it. And an
  extractor decision found as a derived row while its own removal for a provider's terms
  is not yet marked is purged as a plain derived row, so the rows derived from it are
  left to their writers, and its own edges, which quote its own document, to its own
  cascade, which drops them once that document goes.
- **Rolling upgrades.** The step writes no new shape, so it needs no fleet gate and runs
  from the build that ships it. A build without it purges a terms decision's own rows
  only, and nothing looks for the rows derived from a decision purged that way: the
  `deleted` edges it leaves name no writer, and a later decision can be mined at the
  same key. A derived row a build with the step took out of reads but had not purged
  yet stays out of reads on such a build, and its history stays until an erasure or the
  retention window removes it.

### Sweeping

A namespace is swept when its write mark moved, the newest version or row count of the
documents its edges cite moved (`document_fingerprints`, one read per org), its last
sweep left work, or six hours went by; otherwise it costs no statement. The fingerprint
moves on any document write, an upload or upsert included, and the write mark on any
memory write, so a namespace with ongoing writes runs the candidate statement every
pass. A sweep reads at most 2,000 keys in batches of 500. A cut page or a key left (a contended write, a
deferred or unconfirmed purge, an author not read) keeps the namespace behind, swept at
the next pass whatever its fingerprint; a cut page also marks the pass behind, so the
supervisor runs it again after `decision_cascade_behind_interval_seconds`.
`decision_cascade_enabled` (live) off stops the cascade at the next pass; the backfill
goes on.

### Restore

`knowledge.restore` of a document restores, after the document, every decision the
cascade retired from it alone within 14 days (`decision_lineage.restore_for_document`),
counted in namespaces the caller may read: `decisions_restored` counts them, and
`decisions_not_restored` says why the others stay (`expired`: retired more than 14 days
ago; `replaced`: a newer row or another writer's holds the key, or a person deleted,
blacklisted or redacted its text since). A restore that fails counts in neither, notes
the degradation `decisions_deferred`, and the worker revives the row within the window
(R3). An earlier incarnation's edge restores nothing, and a privacy-marked edge is
never restored. A decision restored on its own (`memory.restore`) while its document is
gone is kept with `kept_by = restored`.

`knowledge.inspect` `decisions_of` previews what removing up to 50 addresses would do:
per address, the served decisions mined from it alone that a removal would retire or
delete (`decisions_unfrozen`) and those it would keep (`decisions_frozen`). The
namespace report's `cascade` and `knowledge.source.inspect`'s `cascade` and `decisions`
count the cascade's edges by state.

### Metrics

`loom.decision.cascade` counts decisions acted on by action, and under
`derived_deleted` the rows derived from them that a provider's terms purged
([terms causes](#terms-causes)). `loom.decision.cascade.lag_s`
is the oldest of: a gone document a served decision still answers for, a namespace left
with work, a namespace no pass reached since its last visit. `loom.decision.purge.lag_s`
is the longest wait of a decision removed for privacy for its purge. M1, the served
extractor decisions with an own `live` edge whose every own document is gone (a PR's
address reads live), is `decision_sources.orphans(org)` (namespace → count); it should
read 0 once a pass ran.
Under Postgres `loom.documents` lags the heads by the delivery time: read it twice a
pass apart before trusting a count above 0.

## Erasure

Quotes are document text, and `speaker` and `speaker_keys` are the label and person keys
of whoever said the outcome quote, so the erasure census counts the table, an edge holding
any of them:

- **Namespace** (`decision_sources.delete`): every edge of the namespace's decisions is
  deleted, then the edges of other namespaces' decisions that quote its documents are
  stamped. The census counts the namespace's edges and the other namespaces' edges that
  still hold text of its documents.
- **User** (`decision_sources.scrub`, before `documents.tombstone`): every edge quoting a
  document the user wrote is stamped with no uploader. The edges are found by
  `doc_user_id`, and through `loom.documents` (every version) while the documents exist,
  so an edge written before its uploader was known still counts.

A stamp rewrites the head as stored with no quote, flag, section, speaker or speaker keys
and `cause = 'erasure'`, keeping its state and `changed_at`, at a version at least 1 second above every
version its round read, then deletes the older versions. Keys are chosen from every version, not
the `FINAL` head, so a head stamped over older text-bearing versions (a step stopped
between its insert and its delete, or a stale rewrite that landed under the stamp) is
chosen again. A key chosen by three rounds in a row fails the step, and the saga runs it
again. No extractor write or backfill rewrites an edge stamped `erasure`. The steps change
no decision row: a decision in another namespace mined from an erased document stays, as
[extract decisions from a document](../features/tasks-and-decisions.md#extract-decisions-from-a-document)
says of `--into repo`.

`loom.decision_proposals` holds versions a source stated, with their quotes and each
quote's speaker: `decision_proposals.delete` deletes every version of the proposals of
the namespace's decisions and of those quoting its documents, and
`decision_proposals.delete_by_user` those quoting a document the user wrote, found as the
edges are. The speaker scope does not count the table: a speaker erasure judges each
proposal of a decision it finds, in any state, by the proposal's own quotes, deletes one
that quotes the person after emptying the quotes of the edges naming it, and deletes
every proposal of a key it purges
([decisions version by version](speaker-erasure.md#decisions-version-by-version)). A
privacy purge below a live revision does not reach the proposals quoting a purged
revision: a proposal stores no revision, so of the document purges only a whole one
deletes it. Storing the quoted `doc_revision` and adding the table to the purge's
floored tables (`_FLOORED` in `server/knowledge/store/document_purge.py`) would do that.

`loom erasure-re-verify --completed-since <time> --resume` repairs an erasure that a
build with no step for the table completed: it counts the edges the census would count
numbered before the saga's census and runs the same steps bounded to those versions. A
version is its writer's clock in nanoseconds, except a rewrite's, which is the version it
read plus one, so a rewrite made since the census of an edge first written before it
counts as before and is stamped or deleted, as the saga's own step would have done. Of an
edge whose head is numbered after the census, only the versions before the census are
deleted.

## Purge

A document removed for privacy (its retention ran out, its store deleted it, a rule or a
channel change excluded it, its author opted out, an erasure reached it) leaves every read
at once and loses every version and copy within 24 hours, under both storage authorities,
and under the ClickHouse authority leaves a `loom authority migrate` pre-copy too
([authority migration](authority-migration.md)). A document a legal hold covers is not
removed: its record is `deferred` and the document stays, restorable, until the hold's
release decides.

### Removal records

`loom.document_removals` holds one record per address and removal: the address and the
sha256 of it, the document's `doc_id`, the kind (`privacy` or `restorable`), the cause,
the state, the source's name, the item's type and time, the numbers of the holds that
deferred it, the change, rule and pass that wrote it, how the removal was decided
(below), and on a privacy record written `removed` the version of the head its removal
read (`removed_version`; 0 when it read none, and on every other record). No title and no
text. After a restore, `loom reconcile` compares a document head with that version
([restoring one store](../operations/backup-and-recovery.md#restoring-one-store)). A record
moves `candidate` to `removed` to `purged`, `candidate` to `cancelled`, and from an open
state or `removed` to `deferred` while a hold covers its document; `set_state` refuses
any other move before it writes, and writes only a record still stored in the state it
was read in, so a cancellation that read a candidate never undoes a removal written over
it since. `changed_at` is when the record entered its state: a retried removal keeps it.
One open record (`candidate` or `deferred`) exists per address and cause, and a removal
writes over it, or over its own `removed` record of the same document when it is retried.
Only a privacy record in state `removed` or `purged` makes a privacy removal
(`removals.privacy_removal`): a `deferred` one never does.

Every record names how its removal was decided (`removals.Decided`): the `mechanism`,
one of `listing` (absent from a complete listing), `lookup` (the item's own lookup
answered gone, or it now sits at another address), `feed` (a source worker reported it
gone), `scope_change` (it left what the source reads), `retention`, `rule`,
`privacy_exclusion` (the source's exclusion list), `opt_out`, `source_removed`,
`revocation` (the credential or the access was revoked or expired) or `erasure`; for a
`listing`, the listing's item count and `listing_digest`, the sha256 over its distinct
item ids, sorted, each followed by a newline, computed once per listing (a repository's
deferral, decided by its commit's file listing, records neither); and the reader
profile digest the source's registration pins (`profile_digest`, '' for a source with
none). The value is the server's, never a request's, and one that breaks these rules
raises before any record is written. A record written before records named a mechanism
reads `''`, and a rewrite of it takes its cause's (`MECHANISM_OF_CAUSE`). The
`knowledge.document.removed`, `.deferred` and `.purged` audit rows and a retirement's
`knowledge.delete` row, a hold's release included, carry the same keys, each only where
set: a listing that recorded neither its size nor its digest names neither.

A source's retirement of its own documents (cause `store_retired`, `source_retired` or
`copy_expired`) records each page it retires: restorable `candidate` records in one
insert before the deletes, then one insert that settles each `removed`, or `cancelled`
when the document is no longer the source's, a hold refuses it, or the page stops early
or fails. A crash between the two leaves candidates, which no reader takes for a removal
(`removals.restorable_removal` reads `removed` alone, and a removal request reads the
address's privacy records alone). A turn retires what its lookups confirmed gone once
they end, even when they spent the pass's time, since each lookup already counted in the
pass's document bound; a stop asked for ends it between pages, and a later turn looks the
rest up again. A crawl's retirements also stop between documents 20 seconds before its
authority's deadline, 30 seconds past the pass's budget, so the completed listing's guard
and the turn's closing checks still run; the turn reads cut. A repository's documents
leg retires without a record and
records only the retirements a hold keeps back. `knowledge.source.inspect`
answers a namespace admin the source's records of the last 30 days that removed, purged
or deferred a document, counted by mechanism and cause, and its newest listing decision:
its pass, the listing's size and digest, the profile digest and the documents it
retired. For a mirrored source, whose records name copies the caller may not read, it
answers a platform admin alone.

`document_removals.privacy_remove` writes the records first, then a tombstone for each
live document through the document funnel (`knowledge.bulk_delete`'s path, review route
`internal:privacy-removal`, which no review policy refuses), so a removal that stops
between the two leaves a record the purge finds. Under the Postgres authority the removal
first asks, in the read a list delete uses, whether an address of the call (one it was
given, or the summary's address of a recording's transcript it was given) has a head
above the row it read of it, or a head and no row. With one, the whole call is refused
with 409 (`HeadUnpublished`, or `HeadMoved` for a head a write committed since that
read) before it writes a record, a tombstone or an audit row ([storage
authority](storage-authority.md#knowledge-documents)). It writes one
`knowledge.document.removed` or `knowledge.document.deferred` audit row per document,
naming it by `address_sha256`, never by title or upstream id.

Finished records (`purged`, `cancelled`, a `restorable` record in `removed`, and a
`restorable` `candidate`, which only a retirement that stopped between its two inserts
leaves) are deleted by key, every version, 120 days after `changed_at`, past the 89-day
restore window.
A knowledge delivery a publication parked for a `purged` record stays parked after the
record is deleted, by its own `last_error`
([parked deliveries](../operations/postgres.md#what-the-boot-checks)).
The table has no TTL: a TTL merge could leave an older version of a key
the `FINAL` winner, and a resurfaced privacy `removed` record would purge a document
written again at the address.

### The document purge

The `knowledge_document_purge` worker walks the privacy records in state `removed` in key
order and purges up to 16 batches a pass, each of at most 1,000 addresses of one namespace,
then reads the residue and writes `purged` for each address that reads clean. It starts no
batch past 80% of its 900-second deadline and stops while a mutation of a table it purges is
unfinished; a pass cut by the batch bound, a full page or the deadline runs again after
`knowledge_document_purge_behind_interval_seconds`. A batch that raises (a bucket that
refuses a delete, a store error) is noted on the pass and counted `left`: its records stay
`removed`, and the walk moves past it to the batches of the orgs after it, so a cut pass
still runs again after the behind interval, while a walk that ends with a failed batch waits
the 600-second interval before it reads those records again. After its batches it deletes
the finished records, selecting them at most every 6 hours; a failed selection or delete of
finished records runs again at the next pass, after the interval.

`document_purge.purge_documents` reads, before any delete, every version of each address:
the revision of the live head when one is left, every `doc_id` the address held, and each
table's floor. A whole purge (no live head) takes every version that read saw: its floor
is one past the highest revision it read, and its version floors one past the highest
versions, so a version written while the purge runs numbers above them and stays. A live
head whose `doc_id` is one the record removed is never treated as written again: the
address is answered in `unremoved`, the worker tombstones it again (`tombstone_again`)
and purges it whole at the same pass. A live head of another `doc_id` is a document
written again, and only the versions below its revision go. Then, per slice of addresses
that fits one form field:

1. Under the Postgres authority, the document's heads, deliveries, jobs and datasets, in
   one transaction that keeps each `doc_id` as evidence (`loom.erased_documents`), so a
   commit from a removed document answers `DocumentErased` and nothing republishes what
   follows. A head that transaction locks and the floors did not account for (live, or
   written since the read) keeps its revision and what is newer
   (`pg_documents.locked_floors`), and the transaction answers its address as written
   since. On a whole purge a job created before the removal goes, open or finished, and
   a run of a deleted job stops at its next read or save of it, or at the read that
   follows a lease renewal that found no row, and deletes the chunk version it saved as
   its own clock stamp and sent no document row for (a version numbered one past the row
   the run read is left as it is stored); the per-item labels' references to the address
   go too, each item set that held one retired in the same statement (step 6).
2. The chunks, then their postings.
3. The chunk supersessions: removed before the chunks, they would make those chunks live.
4. A request that the document index drop its copies at its next rebuild (below).
5. Parses (section paths hold transcript words), discussion turns, held values, anchors,
   dataset rows and datasets. Below a floor that keeps the document, a held value's row
   that a person released or purged is first stored again at the floor, without its sealed
   value, preview or placeholder positions: the decision outlives the versions it was made
   on, and none of their text stays.
6. On a whole purge only, the tables without a revision column: ingestions, marks, links,
   drafts, the decision proposals that quote the document, whichever namespace holds
   their decision, and the per-item labels' references to it (`loom.label_item_sets`, by
   its mirror). Each item set that held the document is first retired by a waited insert
   of its retired row, and only those sets lose the item, so an item set first stored
   since the read keeps it until the next pass. A retired set reads for nobody, even once
   a document is written at the address again and a write cites it: that write stores its
   items under another id ([labels](labels.md#per-item-entries)).
   None of an address written since the read: one the Postgres transaction
   answered, or one with a `loom.documents` row step 0 did not see (checked just before,
   with sequential consistency). Of the ingestion jobs and drafts, which a new write at
   the address reaches before any `loom.documents` row (a re-upload, a draft of a new
   document), only those created before the address's removal: the worker passes each
   address's newest removal time.
7. The originals in the document bucket that no remaining version names, nor an open
   upload or an open ingestion job needs
   ([older versions and originals](legal-holds.md#older-versions-and-originals)), and no
   stored version of a document under an active legal hold names.
8. `loom.documents` last, so a retry before it still finds every key.

An address the read found no head and no row of (an earlier pass deleted them and left a
mark or a row a run in flight wrote after its step) keeps the whole floor: a write over
no head numbers revision 1, like the rows a purge may have left, so no revision tells
them apart. When the Postgres transaction finds it written, every floor of it drops to 0
and no later step names it. Otherwise its `loom.documents` delete is skipped when the
check before step 6 finds it written since, and a write that lands after the
transaction, or under the ClickHouse authority after the read, can lose its chunks and
parses until it is written again.

Under the ClickHouse authority, a `loom authority migrate` pre-copy holds the documents'
heads and dataset catalog too: after its deletes, a purge that named an address takes its
namespace out of the pre-copy (`authority_copy.forget`), a purge that then raised too, to be
copied again, purged, by the next pass ([authority migration](authority-migration.md) says
when). A purge that cannot reach the pre-copy raises, and its batch is left.

Each delete names literal keys or a floor read before the first delete, so a repeat is a
no-op. `document_purge.residue_by_uri` counts what is left by the same floors in ClickHouse,
Postgres and a pre-copy; a record stays `removed`, counted `left`, until its residue reads
clean. `tests/unit/test_document_purge_coverage.py` fails when a table with a `source_uri`
column is in neither `PURGED_TABLES` nor `NOT_DOCUMENT_CONTENT`.

### Vector copies

An HNSW index holds a copy of each vector until it is built again. An automatic purge
joins the namespace's purge window (`index_state.request_purge_within`): the first
request writes a `purge_due` row whose window closes 12 hours later, or at the caller's
`due_by` when that is sooner, and later requests write nothing while that window closes
in time. The write itself keeps a pending window's close while it is still to come, so
two writers that read the state at once never push the rebuild later, and a writer that
cannot read the state writes a `purge` row, which the next audit answers. The first
audit after the window closes rebuilds the index once for every purge of the window, and
the rebuild drops the partition holding the copies. The worker passes `due_by` as its
batch's oldest removal plus 22 hours, the 24 hours less an audit period and a rebuild. A
caller that asks for its copies to go now writes a `purge` row, which the next audit
answers.

### The decision purge

`decision_purge.purge_decisions` removes extractor decisions with every version, under
every `memory_id` the key ever held, and every derived copy (`DECISION_PURGE_TABLES`). Per
namespace, in groups of at most 500 keys:

1. Every id the key ever held is read from its history and its head, before any delete
   and on every call, and every record id from the record history; under Postgres also
   the record ids of the extractor's decision heads in `records` and of its rows in the
   namespace's pending `record.publish` jobs, since a record whose send is pending is in
   no ClickHouse table yet. Then the names only the group's rows hold leave the entity
   alias map (below).
2. Inside the rule-256 fence a forget takes (the namespace's gate and every stripe), the
   Postgres authority's heads, revisions, deliveries, unconfirmed markers, followers, usage
   counters and content keys of every id, in one transaction with the commit's lock order
   (heads, generations, deliveries) that marks the org owed a content key retirement last
   ([content keys](storage-authority.md#content-keys)), each id kept as evidence, and the
   wait for the removed deliveries' leases (a delivery's send holds no stripe); then, in a
   second transaction under each key's record lock, the extractor's decision heads of the
   keys (their `record_fields` with them) and every record id's rows in the record jobs, and
   the wait for those jobs' sends; then, under Postgres, the namespace's content delivery
   rows are read and waited for, within half the fence's time left (a content send holds no
   stripe either, and one admitted under a key's head lock before the purge's opened its row
   before that commit); then the embeddings and the memory index's purge request, records,
   conflicts, chunks, statistics, the entity rows, the graph rows no other key links, the
   key links, entity vectors, by-id references, cached answers and precedents, the history
   and the heads last.
3. Outside the fence: the consolidated summaries that cited a key are downgraded, a
   `memory.tombstoned` webhook for each live head, then the residue check, bound a part
   of the group at a time as the deletes are, so its keys and ids fit one form field.
   Under Postgres it also reads the keys' memory and record heads in the authority: a
   delivery's send holds no stripe, so a key committed again during the deletes, or under
   an id step 1 missed, can land between them, and its head keeps the key unconfirmed. A
   record head the second transaction deleted names its record id to the ClickHouse
   deletes, though step 1 did not read it. A content delivery row still there after step
   2's wait keeps the whole group unconfirmed, with no residue check: the next call
   deletes by key what that send landed, then confirms.

A transfer job whose payload carries one of the ids loses it in the same Postgres
transaction, every pair in one statement (`jobs.scrub_memories`). The keys' proposals go
with the by-id references, every version.

A decision's entities put its names in the alias map (`entity_canonical_map`), its
blocking keys (`entity_name_keys`) and `entity_degree`. Before its fence, a group reads
the names its rows hold (their entities, every version, and the names of their link and
type rows) and prunes those no other row holds and no person decision names, by the
statements of a user erasure's `entity_names.prune` (`steps_memory.prune_names`): a
mention mapped onto one is mapped as itself, then every map row, blocking key, degree row
and one-time pass entry naming one is deleted and counted again. A row left raises before
any of the group's rows go, so the next call reads the names again. Neither a row of an
id the group read nor a link or type row whose memory row `loom.memory` no longer holds,
whatever its writer, holds a name: such a link row waits for the mutation of a delete,
of an earlier group, call or writer. Under Postgres a link row whose id has a live head
still holds, since a row whose publication is pending is in no ClickHouse table yet.

Inside the fence, before the deletes, the group reads its names again, since a write that
landed after the prune (a re-record, an outcome, the entity extractor's tags) may have
added one; the fence holds back any later write. Once the deletes ran, the group prunes
the names of both reads again. Two purges of different keys in one namespace whose rows
held a name together each keep it in their first prune, as the other's rows still hold
it; the later of their second prunes finds neither set holding it and removes it. Each
prune first waits for the namespace's graph projections in flight, which write their
names after their row, and both run outside the fence, whose deadline has no room for
the mutations they await. A second prune that raises leaves the group's keys unconfirmed;
its rows are gone by then, so the next call prunes only the names their history and
link rows, while their mutations run, still give it.

`memory_versions`, `entity_edge_rows` and `entity_triple_rows` carry projections, so their
deletes are `ALTER TABLE ... DELETE` mutations that nothing waits for, sent by a group
inside its fence after the heads (`store.send_mutations`): the entity rows by the ids a
table still holds, the history by identity and key, one statement a table binding what one
form field holds, the rest left to a later call. The history names every id until its
mutation finishes, so a row's is sent only once no entity table holds a row of its ids, and
no table takes one while one of its own runs. An edge is written `deleted` only for a key
whose rows all read clean; a key with rows left is answered unconfirmed and its caller calls
again. No edge waits for the org's content key retirement, after which no copy of the keys'
content keys can be unwrapped. The purge records no content refusal: a purged decision is
not refused. `decision_purge.mutations_behind` tells a caller to defer while a table holds
two unfinished mutations.

`decision_purge.purge_derived` removes the rows derived from a decision a provider's
terms delete ([terms causes](#terms-causes)) by the same steps, one identity's keys a
group, over `DERIVED_PURGE_TABLES`. What each statement binds decides whose rows it
reaches:

- the group's agent, user and session and its keys, or the ids read for them: the heads,
  history, embeddings, records (of any schema; under Postgres the identity's record
  heads), conflicts, document statistics, entity rows, by-id references, proposals and
  corrections;
- agent, user and key: a long value's chunks (with the session of its `memory.set`,
  `memory.set:<key>`, so a conversation's chunk naming the key as its parent stays), the
  reinforcement rows and the entity vectors; agent, session and key: a transcript chunk's
  links and a procedure's runs (a run names the agent and session that reported it).
  Each serves every row of those columns at the key, so it leaves a key where a row the
  call keeps has them;
- the key alone, for a promoted row (identity `_shared`, `-`, `-`): `loom.shared` and its
  history, and under Postgres the authority's shared head by its own id;
- the key alone where no writer is named: the key links and graph rows for the keys no
  other identity holds live, and the cached answers and precedents citing a key. Once a
  call, before its groups: the learning candidates of a key taken whole (no row the call
  keeps is there), with every procedure run there, as a procedure's own delete takes its
  key's ledger; and every version of a suggestion of a purged row, or naming a key taken
  whole at either end or as the target, with that suggestion's rejections, by
  fingerprint.

Its groups send no mutation. Once they ran, the call sends the mutations of the rows they
left in one fence over them, one statement a table for the rows of every writer: a table
takes no mutation while one runs, so a mutation each group sent would keep every later
group's rows waiting a pass. A statement binds what one form field holds, and a list longer
than that leaves the rest to a later call, which finds it still held. Its residue check
alone confirms a row, and it answers both the rows whose deletes ran, which the cascade
audits, and those confirmed. It writes no lineage edge. Its reads run as the extractor's do,
and so do the cascade's reads of the edges and marks that decide which rows it is given:
sequential, with the condition cache off. `DERIVED_NOT_PURGED` names the tables it leaves
and why.

### Restore

`knowledge.restore` of a document a privacy removal deleted answers `restored: false`,
`reason: "purged"`, with `purge_cause` and `purged_at` (when the purge ran, or when the
document was removed while it is still to run), before `not_found` (a purged
document has no row left) and again under the source's claim, so a removal recorded
during the restore writes nothing back. A deferred removal answers nothing: its document
restores as any deleted one.

## A decision's version and digests

`server/memory/app/decision_targets.py` is the one read of a decision key's state
(`key_states`). It is the system's view, read over the whole namespace, and is never
served as it is.

| Field          | Meaning                                                                                                                                                                                                                                       |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Ordinal        | The highest `revision` a record of the key stores, else the distinct record ids `loom.memory_record_versions` holds at the key. Each `decision.record` and each `decision.outcome` writes one, a re-record of the same text included.         |
| Claims digest  | 32 hex of a sha256 over the current record's scenario, outcome and reasoning and its alternatives in sorted order, each NFKC-normalized with every whitespace run one space and case kept (`server/memory/domain/decision_digest.py`).        |
| Outcome digest | The same over the realized outcome and `success`.                                                                                                                                                                                             |
| Live           | A decision row at the key is standing and neither ended nor expired; the shell an `anonymize` expiry leaves is not live. Under the Postgres memory authority a head the history does not hold yet counts as live, and the state says it lags. |
| Departure      | With no row live, how the last live row left: `superseded` (with the successor's key when it is a decision), `retired` or `expired`.                                                                                                          |

Stage, tags, a pin, a verification, the confidence, the decision maker, the run and
whitespace are outside both digests, so a change to them changes neither. The current
record is the key's active one, else the last one it held, so a withdrawn or superseded
decision keeps the digests of its last record. The record history
(`records.decision_record_history`) reads each record's latest row and answers the newest
record: the active one, else the one said latest (its `valid_at`, else when it was
written), then the one first written latest, with the version it was first written at.
A rewrite in place keeps that version, and keeps the ordinal unless it changes the
record's stored `revision`. Liveness and departures follow the
upstream rule (`server/memory/domain/upstream.py`), the one memory notes use: a row that
lapsed in a span it was live in expired, else the version that ended it superseded or
retired it. A fingerprint over the versions read (each row version, the Postgres heads,
the ordinal and the newest record version) changes when a version reaches the history
after a newer one of the same key, though the newest version stays the same.

A caller is served a decision's text (`reader_view`) only when it holds the viewer role on
the namespace, a decision row at the key lies in its read scope, and the identity that
wrote the record served lies in that scope too: a key's one active record may be another
identity's than the row the reader holds, and no older text is served in its place.

Two reads find what changed in a namespace at the cost of its change rate, whatever number
of its keys a caller follows:

- `changed_since` answers the decision keys whose rows (`loom.memory_versions`) or records
  (`loom.memory_record_versions`) took a version after a cursor, oldest first by (version,
  key). The two statements are cut at their limit independently, and the answer stops at
  the smaller cut point, so a change only one of them sees is read by the next call. A
  cut inside one insert's run of equal versions resumes after the last key read.
- `lapsed_since` reads by range the keys whose live rows' `expires_at`, `valid_to` or
  `invalid_at` falls in a window, and the next such time after it: nothing writes a row
  when a stated end or an invalidation passes, so no version marks it. An expiry that
  demotes the row is no lapse, since the row stays served.

## Superseding across keys

`decision.record`'s `supersedes` (`server/memory/app/decision_supersede.py`) retires the
rows of the decisions it names behind the decision the call wrote, as same-key
supersession retires a key's older rows (`key_supersession.supersede_same_key_rows`):
the retirement intent, `supersede_duplicates` read-your-writes with the retirement
tracker's `skip`, the `memory.auto_supersede` record of what retired, with reason
`decision_supersedes`, and the review of a row that stands above its successor
(`refuse_outranked`). Two things differ: the caller names the keys, and the caller's
authority bounds what retires.

- **The read**: the live decision rows of the keys inside the caller's read scope
  (`key_supersession.live_rows`), and the rows there already superseded behind the new
  decision's row. A key outside it, with no live row, or not shaped as a decision key
  answers `unknown`, worded as one, so the answer never says that a decision the caller
  cannot read exists. A key whose rows already left behind the new decision answers as
  superseded, so the same call sent again after it failed partway still closes the key's
  record and names its resting documents. A retirement the re-read could not confirm
  counts for no key: the call answers 503 `BACKEND_UNAVAILABLE`, and the same call sent
  again finds the row behind the new decision or retires it again.
- **The permission**: the writer role on the namespace, the role of every Revise. A row
  retires when it is the namespace's (no user and no session) or the caller's (their
  user, in no session or the call's). Another person's row, or the caller's from another
  session, is answered `not_permitted` and stays live; its writer supersedes it. A pin
  or a lock holds as it does against every retirement across keys
  (`lock.refuses_cross_key_retirement`), and a row that outranks the new decision goes to
  review beside it, unless a person who read both accepted a suggestion that the new
  decision replaces it (`chosen`,
  [link suggestions](memory-architecture.md#link-suggestions)). The rows that may retire
  do even when another writer's row keeps the key live; the key is then answered
  `not_permitted`. An accepted suggestion retires only the rows its acceptor was shown,
  and nothing at a key that holds any other live decision; the suggestion pass suggests
  no decision at such a key (`shared_keys`). A new decision the namespace's review rule
  stored as a proposal reads and retires nothing and answers every decision key it names
  other than its own `not_permitted`: no read serves it until a person accepts it, and a
  decision it named would otherwise stop being served with no successor served in its
  place.
- **The record**: once no row of a key stands, its record closes `superseded`
  (`tombstone_kind_records(status="superseded")`), not deleted. That close counts
  only rows in a live status as writers; a delete's close counts a superseded row as
  one, so the record of a row a conflict resolution retired stays active. `key_states`
  then reads the key's departure as `superseded`, with the new decision as successor.

When a call changes a decision (a key it superseded, its own key when the claims digest
moved, or the outcome digest on `decision.outcome`), the answer names the documents that
rest on it (`server/knowledge/app/resting_documents.py`): one prefix read of
`loom.document_link_targets` for the keys, up to 1,000 documents in (namespace,
source_uri) order; of those, the ones `link_targets.readable` lets the caller know of;
then their heads (`link_targets.document_heads`, no title or text, following the
Postgres document authority), which decide the live ones and the count; then the titles
of the ones listed, at most 20. A listed document the titles read no longer finds is
named by its source_uri, so the list and the count agree. A readable document past the
first 1,000 is neither listed nor counted. `memory.backlinks` answers the same list for a
decision key, up to its `limit`.

A call that revises its own key's claims stores them with the record, so the same call
sent again after a later step failed finds them stored and names none of the documents
resting on them. The failure names them instead: a `DEPENDS_ON_NOT_LINKED` or a failed
supersede carries `resting_documents` and `resting_documents_total` in its detail, and
its message ends with the resting sentence for its own key (`n documents rest on <key>,
which this call changed: …`). A client that resends the failed call on its own (the
Python, TypeScript, Go, Rust and Ruby SDKs do by default for a 5xx of an idempotent
op) gets the resend's answer, which names none of them: `memory.backlinks` on the key
lists them.

## Versions and their sources

A decision key's versions are the records of its writer: the active one and the
superseded ones, each with its `valid_at` (when it was said) and when it was written.
They are ordered by said time, the write time standing in for a version with none, then
by write time, as the record history orders a key's records. The current version is the
active record, the one the record history answers as the key's newest.

| Store                                                        | What it holds                                                                                                                                                                                                                                                                                                           |
| ------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Record keys (`SCHEMA_FIELDS`, optional)                      | `decision_maker_basis`, `decision_maker_ref`, `owner`, `owner_basis`, `owner_ref`, `due`, `due_basis`, `due_text`; `scope`, `origin_item`, `source_gone`, `rederived_from`, `scrubbed`, `revision`. A namespace's schema gains them on its next decision write.                                                         |
| `loom.decision_sources` columns                              | `said_at` (when the source said the decision: its outcome quote's time, else its item time), `speaker` and `speaker_keys` (the outcome quote's speaker as the source holds it, and the speaker's person keys), `record_ids` (the versions it supports), `scope`, `stance`. Each quote may name the version it supports. |
| `loom.decision_proposals`                                    | A version a source stated that waits for a reviewer: the record it would supersede, the proposed record, the source and its quotes, its state. A key holds at most one pending proposal.                                                                                                                                |
| People tags (`decision:owner:<key>`, `decision:maker:<key>`) | One per person key of the current record's owner and decision maker, on the decision's memory row. Reserved tags: a caller's are dropped in any case and the stored row's kept.                                                                                                                                         |

A person is stored as a name in the plain field and as a compact JSON string
`{name, keys, group}` in its `*_ref` field: the person keys (keyed hashes, never an
address) and, for a team, its group's entity address. A basis says how the field is known:
`stated` (quoted from a source), `field` (read from a source's own field), `asserted`
(sent with no support), `reviewed` (sent by a person signed in) or `self` (the writing
agent, for the decision maker only). A read (`decision_people.read_people`) serves a
decision maker equal to the extractor (`loom-decisions`) as no one, one equal to the
writing agent with no stored basis as `self`, and a ref it cannot parse as the name alone.
The record reads (`memory.record.query`, at any time, and `memory.record.history`) serve
such a decision's record with an empty maker and no maker basis or ref, each of those
fields `absent` (`decision_people.served_record`).

An older build stored the extractor as the decision maker of every decision it mined. Once
every live server runs the build that never stores the extractor as a maker
(`decision_categories.DECISION_CATEGORIES_MIGRATION`, read by
`decision_gates.maker_backfill_ready`), the lineage worker's pass empties it
(`server/memory/app/decision_backfill.py`) after the review leg, for at most a fifth of the
pass's deadline and never past half of it. Org after org, it selects up to 500 decision
records at a time whose `decision_maker` field row holds the extractor, by
`(namespace, record_id)` after a keyset cursor kept in the pass's stored cursor. It reads
the field rows through their `value_string` bloom index, never a record's JSON, without
`FINAL`, so a page reads about its own granules wherever the cursor stands, and keeps the
records whose field row holds the extractor as it stands (`FINAL`, at the page's ids); a
row a rewrite replaced and no merge folded yet only moves the cursor. Each record of the
extractor's identity among them is read again under its
decision's review lease, never waited for, and rewritten by `restamp_records` without
`scrub`, with an empty maker and no maker basis or ref: an insert at a higher version, so
no mutation is queued. A decision record names no memory row, so the lease is the one of
the live row the extractor holds at the record's key, read for the whole page at once; a
deleted decision has no live row and takes no lease. A record whose JSON no longer names
the extractor while its maker field row still does (a rewrite whose field rows did not
land) is rewritten as it stands, which writes its field rows again from the JSON. A record
another writer wrote is left as it is, and so is a field row an older build's erasure
stamped. A key whose lease another review holds is left, and so is every key from one a
store refused for overload or that the share's time reached: the page's cursor stops
before the first key left, and the next pass reads it again. The record-time history
keeps the earlier rows, which the record reads serve with an empty maker as well. The
decision's memory row is not written, since its statement names no maker. A round that
has passed every org starts again a day later, for an org that was
suspended during it or a record an older build wrote during a rollback; a cell gate shut
during a pass keeps the cursor on the org it reached. The pass's outcome counts
`makers_emptied`.

`decision.record` stores the decision maker it is sent (the calling agent when none), the
owner and the due date, each with the basis `decision_people.record_basis` gives: `self`
for a decision maker that is the calling agent, the writing principal or one the server
proved (`question.answer`'s answerer, an in-session answer's person), `reviewed` for a
field a person sends from their own session, `stated` for one the call's evidence states,
else `asserted`. A call under the extractor's own name stores no decision maker, whether
it sends none or the extractor's name: the extractor stands in for no one. It stores a
decision maker or owner the call sent with the person keys of the person the value names
verifiably (`decision_people_resolve.identify_sent`): an email an account holds verified
(`person_identity.identify_principal`), or a person address whose record the caller reads
(`person_identity.keys_of_address`), at most 16 keys each. Any other value, an email no
account holds verified included, is stored as a name with no keys, so a caller cannot link
a decision to a person by typing a name, and a failed lookup stores the name too and notes
`decision_people: person_unread`. The row's
people tags are those keys. `memory.get` and `memory.get_by_id` serve a decision's people
fields from its active record, one read per namespace of the page
(`decision_trust.trust_fields`), as the decision rows serve them. Each read serves a
keyed person's address as the reader's own reach resolves it
(`person_identity.addresses`, through `decision_people_resolve.served_addresses`), in one
lookup for the page that makes no read when no person of the page holds keys; a failed
lookup serves no address and notes `decision_people: person_unread`. The answer of
`decision.record` also names, in `people.unlinked`, the persons stored as a name alone.

The evidence check (`server/memory/app/decision_evidence.py`) runs before the call reads
the decision or writes anything, once the decision's fields pass the blacklist. It reads
each reference's document as `knowledge.get` serves it: the namespace's own head the
request's label scope admits, under the namespace or its derived shadow
(`source_claims.served_documents`), else the copy in one of its mirrors the caller's
access list admits now (`source_documents.admitted_copies`). It reads the turn map and
the text at the revision found, as the review queue does (`discussion_reads`), and a
copy's as `source_documents.get` reads its text: as private work
(`server.core.diagnostics.private_work`), with sequential consistency, so the replica
answers the revision the admission read. Of each document it reads the turn and its
neighbours or the turns within 30 seconds of an offset, at most 6,000 characters of them,
the named turn or those said across the offset kept first, and makes one model call
(stage `decision_evidence`) bounded at 10 seconds that quotes the words stating each
field, as private work once the request planned a mirror read, as `knowledge.synthesize`
calls a model. Each document whose turns were read is noted as the request's read, with
its revision and label columns and a mirrored copy as a served item
(`read_receipts.note_document`), so the run's record holds them beside the call's own
namespace. A quote counts only when it is found in the window, holds at least 12
characters and a word beyond the value and the turns' speaker labels, and names the
field's value. A namespace whose read check cannot run, like a mirror's admission that
cannot be checked, leaves the evidence unread, so a reference the caller can read is
never dropped unsaid.

The row writer of every decision write (`_write_decision`, behind `decision.record`,
`decision.outcome` and a `decision.review` correction) drops every tag under the two
people prefixes that its caller passes, in any case, adds the people tags of the record
it writes, and writes them as the row's owner of those prefixes
(`record_kinds.state_writer`), so they replace the stored row's. Once every live server
runs the revision migration (`decision_gates.revision_ready`), it stamps the record's
`revision`: the key's ordinal plus one, read from the record history
(`records.held_decision_record_history`) with sequential consistency before the row
write, which adds no record, so a read that fails writes nothing. A build before it
writes a record with no revision, or with the revision of the record it replaces, so no
key holds a stamp beside such a build. Nothing serializes two writes at one key, since
`decision.record` takes no lease per key: two that read the same ordinal both stamp it
plus one, so two records share a revision and the key's revision rises by one for both.
Its readers stay right: the second write still moves the newest record version, which the
key's state fingerprint holds, and a document's decision mark is decided by the claims
and outcome digests (`decision_marks.classify`), not by the revision.

The extractor calls `handle_decision_record` with an internal `people` keyword, never a
wire field: it stores the people its quotes passed as given, with no evidence check or
basis rule, so a mined decision maker is the one a quote names or none, never the mining
agent, and no people field is stored before `decision_gates.people_ready` holds
([a conversation's decisions](../features/knowledge.md#a-conversations-decisions) gives
the attribution rules).

Two reads serve every consumer, each as a decision statement (`ch.decision_reads`):

- `decision_versions_read.versions` answers, for each writer holding an active record of
  a key, every version of that writer's decision at the key, under its decision key,
  oldest first, keys in batches of 1,000: its texts, its people fields, its edges (those
  whose `record_ids` or quotes name it; an edge that names none supports the active
  version) and the memory versions that hold its text (every one stating it, and the one
  written with its record when no record states that one,
  `redaction_lineage.versions_of_records`, over every version its writer holds of the
  key), and optionally that writer's pending proposals at the key after them.
- `decision_people_read.naming` answers the decision keys of some namespaces whose rows
  not deleted carry a people tag of any of a set of person keys, with the fields that
  matched, by `(namespace, key)` after a keyset cursor, served by the `tags_skip` bloom
  index, 500 namespaces a statement. An expired row, or one whose stated end passed,
  counts, since a read that serves decisions applies its own liveness to the keys. A row
  the caller's label scope hides counts for no key: the read takes the request's label
  condition on each row's newest version.

Two record writers sit beside `write_record`. `write_closed_record` inserts a version
that is not the key's active one and supersedes nothing. `restamp_records` rewrites
records of one key in place: each is written again under its id at a version above the
one read, with every field row, and lands only while the record is still at the version
its caller read; a record moved since is left for its caller to read again. Without
`scrub` that insert is the whole write: both record tables serve the new row under
`FINAL`, no mutation is queued, and the record-time history keeps the earlier rows, so a
read at an earlier time serves what it served then. With `scrub`, the erasure form, the
records' rows below the new version in the three record tables and the conflict rows
naming them are then deleted, one lightweight `DELETE` per table for the call, and an
emptied required field is written `absent`. A change that would leave the key two active
records is refused, and a call that sets a status lands whole or leaves every record: its
insert lands only while every record still stands at the version read, judged in that one
statement, so a swap of the active record never lands half over a write that landed
before it. ClickHouse holds no lock of the key, so a writer that takes none, such as
`decision.record`, can still land inside the statement, as it can between two writes of
its own; a caller that sets a status serialises its writes of the key. Under the Postgres
memory authority the key's held head and the pending `record.publish` rows of the records
are rewritten first, under the key's record lock, and a record the authority holds at
another version than the one read, or one made active while the head is a record the call
leaves, is left for its caller to read again; a record made active on a key that holds no
head becomes its head. `decision_sources.stamp_versions` empties the quotes that support
only some versions (a quote naming no version supports its edge's versions, or the key's
active record on an edge that names none) and, on an edge left with no quote or supporting
no other version, the speaker and its person keys; an edge the stamp would not change is not
rewritten.

## Versions and scopes

A mined decision is one record per scope: today a scope is the namespace its rows live in,
and a decision record names it in its `scope` key ('' for the namespace). Before the
extractor writes a candidate under its own key, it places it among its own decisions of
that scope (`server/memory/app/decision_lineage_write.py`). Another writer's decision is
never a target, nor is one a person marked wrong (a Contract no source revives), nor a key
this document already holds an edge on, so a document mined again never restates itself
and costs no model call.

1. **Search.** The decision under the candidate's own key, then the five closest by
   meaning whose active record is the extractor's and names the candidate's scope, each
   ranked by the extractor's own row. They are taken from one `memory.search` over every
   writer's decisions, cosine alone, which the extractor's check for a frozen
   restatement under another key reads too (`CandidateHits`), so a candidate is
   searched once. When that search comes back full with fewer than five of the
   extractor's decisions, other writers' decisions may have crowded them out, and a
   second search over the extractor's decisions alone finds them.
2. **Classify.** One model call (`LINEAGE_SYSTEM`, billed as the support check) reads the
   candidate's statement and passages beside each found decision's statement and answers
   `same`, `changes` or `different` for each, with the passages that show it. A verdict
   counts only when every passage it cites is found in the source's window; the most
   similar decision with a counted `same` or `changes` is the target. A lost call or a
   reply that cannot be read leaves the candidate for the next mining (`deferred`), and
   a call the org's hold refuses stops the run's writes, so the run retires nothing.
3. **Decide under the lease.** The target is read again under its review lease
   (`decision_review.review_lease`): its row, its writer, its active record, its edges and
   who wrote its current text. A target gone, rewritten by another writer, marked wrong
   or holding another active record than the one the model judged since the search
   defers the candidate, and so does a busy lease. So does a stored edge of this document
   that a fresh edge never replaces (refused, erasure-stamped or kept), before anything is
   written. A history version or a proposal whose record the blacklist refuses is refused
   as its current version's memory row would be, before anything is written. A history
   version lands only once the version said before it is closed at its said time, over
   the version read. The edge is written last, with the check flags a mined edge of its
   origin gets, found in the record it supports, and read back: one that did not land
   (this document's stored edge moved since its read) defers the candidate. A version or
   proposal is audited once written either way, the audit row saying whether its edge
   landed. A deferral that a mining of the same revision may settle (a reply that cannot
   be read, a busy lease, a target or this document's edge that moved since its read) is
   reported as a transient refusal too (a `dropped` line), so the source's sync mines the
   document again rather than waiting for a new revision.

| Verdict, target                                                               | What the extractor writes                                                                                                                                                                                                    | Report action |
| ----------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------- |
| `same`                                                                        | An edge from this document, stance `restates`, naming the current version.                                                                                                                                                   | `restated`    |
| `changes`, said after the current version                                     | A new version (`write_version` in `server/memory/app/decision.py`): the active record, said at the candidate's said time, the memory row stating it with its people tags, the ordinal one higher; an edge, stance `changes`. | `version`     |
| `changes`, said before the current version                                    | A closed record between the held versions it falls between (`records.write_closed_record`), the one before it closed at its said time; the memory row and the ordinal stay. An edge, `changes`.                              | `history`     |
| `changes`, after the current version, which a person or process stands behind | A proposal over the current version (`loom.decision_proposals`), pending when said after every pending proposal of the key, which turn `superseded` first; an edge naming the proposal.                                      | `proposal`    |
| `different` for every decision found                                          | The candidate under its own key, as the extractor writes a decision.                                                                                                                                                         | `written`     |

A candidate's said time is when its outcome quote was said, else the document's item time,
else now (`quote_turns.said_time`). Once versions are kept, every mined decision stores it
as its record's `valid_at`, a document's as well as a discussion's, so the first version
of a document's decision and a change another document states are ordered on one clock. A
document's decision mined before then stores none: the first change placed onto it gives
its current version the said time its author edge holds, its said time else its item
time, never before the start of a version it superseded, and re-tiles the intervals
(`decision_current.stamp_said`), before the change is placed. A
person or process stands behind the current version when
[the frozen rule](#the-frozen-rule) holds for its row, its outcome is recorded, or its
content author cannot be read. Before anything is written, each edge of the target that
names no version is pinned to the current version it supports (`pin_edges`): the document
that stated the decision then reads as one of several sources, and keeps supporting what
it said. An edge or row moved since the lease's read makes the placement read the target
again once, then defer.

The current version is the one said latest among the held versions, ingest time breaking
a tie, and the versions' intervals tile by said time: a version's `valid_to` is the next
one's start. `memory.record.query` with `as_of` over the decision schema reads the version
whose interval holds that time (`_DECIDERS_BY_INTERVAL`), so a version written out of
order answers for its own interval.

A decision keeps at most `LOOM_MEMORY_DECISION_LINEAGE_MAX_SOURCES` unfolded sources (50
by default). Past it, the earliest restating edges between the first and the latest are
folded in place (`decision_sources.fold_edges`): stance `folded`, no quote, speaker or
person keys, state and address kept. An edge that stated or changed a version is never
folded, and neither is a version's last support; a folded edge stays a source and takes no
room under the cap. A decision row serves `lineage_folded`, the count of its current row's
live and kept folded edges, when it is above 0. Each placement counts one
`loom.decision.lineage` with its outcome. Each version, history version and proposal a
placement writes, each said time it stores, and each settle of a decision's versions that
writes (a version retired, the active record moved or the memory row moved), leaves a
hash-only `decision.version` audit row: the key, the action, the records and, for a
placement, the source's namespace, its address's hash and whether its edge landed.

## Retiring one source of a decision

When the support check finds that a document no longer states one of the extractor's
decisions, the retire step takes the decision's review lease and reads again the edges
written for its current row (`decision_current.key_edges`; an earlier incarnation's edge
is no source) and its held versions: the run's own lineage holds only this document's
edges. While another document's `live` or `kept` edge supports a held version, the step
retires each version no remaining edge supports (`decision_current.retire_versions`):
its record is tombstoned, the version said latest among the rest becomes the active
record with the next ordinal, the memory row moves to it, and the intervals tile again.
It then drops this document's edge, last, so a run after a failed retire finds the edge
again, and waits for the delete to apply before it lets the lease go, so the next run on
the decision does not count the dropped edge among its sources; the decision stays
(`retired_sources` in the report). A version a person or
process stands behind, or one with a recorded outcome, stays, and the row is tagged
`source-changed`; with no version left the row is deleted. With no other source that
supports a held version, the decision goes as it always did: deleted, replaced by its
heir, or tagged `source-changed` when it is frozen. A delete first drops every live edge
of the decision read under the lease, this document's and another's that names a
proposal or no held version alike, since a tombstone under a live edge reads as a
person's delete to that edge's document; once the tombstone lands, the key's pending
proposals turn `superseded`. The step settles the versions even when none is to be
retired, and a settle moves the memory row whenever it states another version than the
active record, so a row write that failed after its restamp is made by the next run; a
row a person or process stands behind keeps its text.

A document that is one of several sources (its edge names the versions it supports) never
revises the decision in place. One that still states it keeps its edge, refreshed with the
document's revision, section and quotes and still naming the versions it supports, its
check flags found in the words of the version it names, and the row gains the run's
repository tag; the row's text and files stay those of its current
version, and a `source-changed` tag stays. The support check judges what it stated: the
newest-said of the versions or the proposal its edge names, a proposal in any state, so
one a later proposal superseded or a reviewer declined is not proposed again while the
document still states it. When it now states it otherwise, the run places what it states
onto the decision as a change by said time (`decision_lineage_write.place_change`, no
search or model call): a version, a history version or a proposal, and its edge is
rewritten to name that alone, stance `changes`. The retire step then retires the version
the document no longer supports and keeps its edge, and the next mining finds the change
stated. A change left for the next mining (`deferred`, as every change is in a dry run)
leaves the decision, its versions and the document's edge as they are: the document still
states the decision, so the retire step neither drops its edge nor deletes the decision,
and the next mining places the change.

## Storage and rolling upgrades

The table is in ClickHouse under both memory authorities. The extractor's edge writes and
reads, the worker and the erasure steps run on build N only; a build N-1 neither reads
nor writes the table, and the worker backfills the rows N-1 mined
([rolling upgrades](rolling-upgrades.md), rule 296). `loom.document_removals` is in
ClickHouse under both authorities; the removal records, the document purge and the purge
window are N's (rule 311). The cascade, the deleted list and the decisions a restore
brings back are N's (rule 320). `supersedes` and the resting documents of an answer are N's
(rule 368). The version columns, the proposals table, the record keys and the people tags
are N's (rule 537); placement, folding and the `email` and `issue` origins wait for every
live server to keep one record per mined decision (rule 923).
