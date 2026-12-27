# Read receipts

A read receipt records which revision of an item a read's answer carried: the memory
row's version and content hash, the document's revision, or the revision and content hash
of a namespace's skill, with the request, the run and the reader. It answers "which revision of this did that run see" after the item has
changed, which a record of keys alone cannot: once a second revision of a key is written,
a run that read the first looks the same as one that read the second. A list read leaves
one for each entry it lists, a fetch of a source's copy one for the copy, and an answer
served from a live source one for each operation it ran and each hit it served
([kinds](#kinds)).

A receipt holds identifiers and a hash. It never holds content, a prompt, query text or
a live call's parameters.
Every caller of a receipted op leaves one: an agent, an evaluation, a person in the
dashboard. The one exception is a fetch of a skill by an inspector
([what gets none](#what-gets-none)). It records that the server built the answer, not
that the client received it.

One other receipt describes a read and is not a row of this table: the `receipt` field
of a `knowledge.query` answer, which names the snapshots the query read.

```mermaid
flowchart LR
    R["the read's legs<br/>(hold the rows)"] -->|"note the revision held"| N["notes of the request"]
    A["the op's answer"] -->|"its items"| W["the op's wrapper"]
    N --> W
    W -->|"after the answer"| Q["the process's read batch"]
    Q -->|"one sender, one insert a table each half second"| T["loom.read_receipts"]
    Q -->|"a private answer"| P["loom.read_receipts_private"]
```

An answer that read a mirror, ran or noted under private work or carried an item under a
reserved name writes its rows to `loom.read_receipts_private` instead
([the private store](#the-private-store)). Both stores keep a receipt for
`retention_read_receipts_days` ([retention](#retention)).

## What gets a receipt

Two things meet when a receipted op returns (`records_receipts` in
`server/memory/app/read_receipts.py`, applied where the op is declared, or around the
one branch of an op that answers item text: the dry run of a source's profile change):

- **A note.** The code that holds a row while the op runs notes the revision it holds
  (`note_row`, `note_selected`, `note_memory`, `note_document`, `note_skill`). Nothing is
  read again to
  fill a revision in, so a receipt never names a revision written after the read.
- **An item.** The op's answer names the items it carries. A hit the op trimmed, a row
  past a section budget and a candidate that did not rank are not items. The rows of a
  search that abstains are items: `memory.search` returns them and a context pack prints
  them, so each has its receipt, although the pack does not count them as served.

| Op                                                                        | Items of the answer                                                                                                                                        | Where the revision is noted                                                                     |
| ------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| `memory.search`                                                           | the hits returned                                                                                                                                          | the fact leg, the term leg, a whole-body read                                                   |
| `memory.ask`                                                              | the hits returned, and the document passages of the block the model was given                                                                              | the same search; the document search                                                            |
| `memory.brief`                                                            | the hits its evidence is made from, and the passages of its ask                                                                                            | the same searches                                                                               |
| `search.query`                                                            | the memory hits and document hits it keeps, and the copies those list                                                                                      | the memory search; the document search                                                          |
| `memory.get`, `memory.get_by_id`, `memory.bulk_get`                       | the rows served                                                                                                                                            | the handler                                                                                     |
| `context.pack`                                                            | the stored rows its text prints, and the document passages its knowledge and stack sections print                                                          | its searches, its pinned and recent row reads; the document search, the stack's render          |
| `memory.stack`                                                            | its pinned, recent and procedure entries, and the passage of each knowledge entry                                                                          | its row reads; its render, for a knowledge entry                                                |
| `memory.for_file`                                                         | the rows its block prints                                                                                                                                  | the handler, over the rows its reads return                                                     |
| `procedure.match`                                                         | the procedures matched                                                                                                                                     | its row read                                                                                    |
| `knowledge.search`                                                        | the chunks returned, and the copies they list                                                                                                              | where the search builds its hits                                                                |
| `knowledge.get`                                                           | the document, or the source's copy it serves                                                                                                               | the handler, for an ordinary document; the answer names a copy                                  |
| `knowledge.list`                                                          | each document listed, a source's copy where its mirror stores it                                                                                           | none: each entry carries its revision                                                           |
| `memory.list`                                                             | each entry listed                                                                                                                                          | none: each entry carries its version                                                            |
| `skill.get`                                                               | the revision of a namespace's skill whose text it answers                                                                                                  | the handler: the served text, or with `known_as_of` the text of the revision served then        |
| `knowledge.source.update` with `dry_run`                                  | each stored item its profile preview lists, whose title and match context it answers                                                                       | the preview, as it reads each item                                                              |
| `memory.history`                                                          | each version listed                                                                                                                                        | none: each version carries its number                                                           |
| `knowledge.grep`                                                          | each document a matching line was served from                                                                                                              | the scan, over the text it matched                                                              |
| `knowledge.links.audit`                                                   | each sample's owner whose text its span shows                                                                                                              | the sample, at the revision its span was cut at                                                 |
| `live.query`                                                              | each live leg its calls ran ([live legs](#live-legs))                                                                                                      | none: the answer names its legs                                                                 |
| `code.search`, `code.symbol`, `code.edit_context`, `code.trace`           | each unit of code served (a result or a definition), and each memory row printed as a lesson beside one                                                    | none for a unit: the answer carries its id and body hash; the lesson read, for a lesson         |
| `code.ask`                                                                | each unit of code its answer cites                                                                                                                         | none: a citation carries the unit's id                                                          |
| `code.why`, `code.catch_up`                                               | each decision they print, and each decision a linked run lists                                                                                             | the path read, for a decision linked to a path; none for a run's: it carries its head's version |
| `code.review_brief`                                                       | each rationale row, the decision of each reading step, and each decision a linked run lists, in the namespace that holds it (a run row cites one of those) | the rationale's read of the trunk; none for a run's                                             |
| `decision.pr_block`                                                       | each decision its block prints                                                                                                                             | none: the decision's record holds no version of the row                                         |
| `run.get`                                                                 | each decision recorded under the run                                                                                                                       | none: each carries the version of the live row it was read from, 0 where none was read          |
| `memory.timeline`, `memory.related`                                       | each event, or each related row                                                                                                                            | the statement, which selects the version and no hash                                            |
| `memory.inspect`                                                          | the newest rows each view lists                                                                                                                            | none: each row carries its version                                                              |
| `governance.declassify`                                                   | each row whose title its dry run lists                                                                                                                     | the handler                                                                                     |
| `governance.labelled_list`                                                | each row whose title it lists                                                                                                                              | the handler                                                                                     |
| `learnings.list`                                                          | each proven-query record whose values a pending proposed live operation lists as golden parameters                                                         | the read of the shape's newest records                                                          |
| `memory.set`, `memory.pin`, `memory.bulk_set`, `memory.set_from_messages` | the close rows the conflict check served as `peers`, a dry run's included, and the earlier memories `memory.set` lists as `older`                          | the read by key, for `older`; none for `peers`: the check reads no version                      |
| `decision.record`                                                         | each document its answer names as resting on a decision the call changed (`resting_documents`)                                                             | the listing, as it reads each document's title (`resting_documents`)                            |

An answer that names a stored row by key alone (a decision, an event, a related row, a
code read's lesson, a write's close row) gives it the revision a read of the request
noted, and where none did, a receipt at version 0 with no hash: the row was served, at a
revision not recorded (`keyed_items`). A decision a brief stored, or a decision record
read for a block, holds no version of its row. A write's receipts name what its answer
showed the caller beside the write, not the row it wrote: the close rows its conflict
check served and the earlier memories it listed, or, for `decision.record`, which runs no
conflict check, the documents resting on the decision it changed. A caller whose reads must
store their receipts first (`audit_reads_required`) gets no `older`: a write only queues them.

A served definition that is disputed carries the other definitions of its name in its
guidance
([using retrieved guidance](../features/memory/history-and-provenance.md#using-retrieved-guidance)).
Each one is an item of the answer too, at the version the guidance names for it, noted
where the read compares the definitions: on a search hit, on an entry of `memory.stack`,
on a lesson of a code answer, and on a hit of `memory.for_file`, which carries the
guidance of its row whether the block prints the row or not. `memory.brief` serves an
evidence entry for each hit and no other definition, so its items are the hits alone.
`context.pack` lists the guidance of each
row it printed beside its text, so its items include the other definitions that
guidance carries, in the namespace of the row they were listed with.

A document hit that copies of its passage folded into lists them in its `alternates`
([copies](../features/knowledge.md#copies-seen-hits-and-one-hit-per-document)). Each one
is an item of the answer too, a `document` receipt at the chunk and revision the
alternate names, noted where the search read it: the answer names the copy and serves
its passage, as the same text or as its replacement, and `exclude` takes the copy as
read. A copy listed by a hit a reply budget's cut left out has none.

The op the caller invoked writes the receipts. A handler another op runs (the search
inside `memory.ask`, the stack inside `context.pack`) notes into the outer op's notes and
writes nothing itself, so one answer has one set of receipts.

A part of a composite read is the one exception: `live.query` runs each part's op as a
call of its own ([running a composite read](../features/knowledge.md#running-a-composite-read)),
so each part's handler writes the receipts of the items its own answer carries, filed
under the op the caller invoked as every receipt is. They are held apart
(`apart`) until `live.query` has fitted the call's entry to the call's share of the reply
budget. A part whose result the entry keeps passes them on (`keep_part`): to the
request's held answers when a reply budget or a run record holds them, written at once
otherwise. A part whose result the entry left out writes none.

An answer that names a row and leaves its value out (`fields` on `memory.get`,
`omit_high_value` on `memory.get_by_id`) still gets the row's receipt: the read held
that revision.

### Under a reply budget

The transport can cut a reply to its budget after the op has answered
([reply budget](../reference/read-envelope.md#reply-budget)), so the receipts of an
answer are held until the transport has fitted the reply, and written then for the items
the fitted reply keeps (`deferring` and `flush_deferred`). A call that continues a cut
answer holds its receipts too, with or without a budget, and writes them only for the
items its page serves: earlier pages wrote the rest. A call continues one when it names a
position earlier pages served, a `reply_offset` past 0 or a `reply_item_offset`, as every
`cut.next` that replays a call does (`read_envelope.continues`); a `reply_offset` of 0
alone is a first call. A receipt held from an answer made under private work is written
under private work again, so it goes to the private store. A held receipt names the same
reader as one written with the answer, since the flush reads the identity of the same
request. A refused reply, or one that ends in an error, writes none. Over MCP the
lean reply of `code.search` in places mode drops the places past its token budget
before the fit (`_search_places` in `server/transport/code_lean.py`), so the transport
names the answer's results as cut to the places it kept
(`request_work.note_reply_carried`, which the op ledger row counts too), with any cut of
the fit on top: a unit of a dropped place, and its lessons, get no receipt.

The server takes a continuation's position as sent, and cannot tell one a caller sets on
its first call from one a `cut.next` gave. Such a call is served from that position and
counted as a later page: it writes no served-read row (`served_reads.records_served`),
and `skill.usage` and `knowledge.reads` leave it out of their counts. Only those counts
are affected: the call runs under the caller's own token and reads only what that token
may read.

### Kinds

| `kind`          | `item_key`                                                                                | `version`                                                     | Written for                                                    |
| --------------- | ----------------------------------------------------------------------------------------- | ------------------------------------------------------------- | -------------------------------------------------------------- |
| `memory`        | the memory key                                                                            | the version of the stored row the read held                   | a recalled memory row                                          |
| `document`      | the source URI                                                                            | the revision                                                  | a recalled document or passage                                 |
| `skill`         | the skill's name                                                                          | the revision served                                           | `skill.get`                                                    |
| `code_catch_up` | the scope read                                                                            | the position                                                  | `code.catch_up` with `remember` ([cursors](#catch-up-cursors)) |
| `list_entry`    | a listed document's source URI (a source's copy: its address in the mirror), a memory key | the revision or version the entry carries, 0 when it has none | each entry of `knowledge.list` and `memory.list`               |
| `source_copy`   | the copy's address in the mirror that stores it                                           | its revision                                                  | a source's copy `knowledge.get` serves                         |
| `catalog_card`  | `<card type>:<card name>`                                                                 | 0                                                             | a catalogue card `knowledge.get` reads from its start          |
| `live_op`       | the operation id, empty for a source's own search                                         | 0                                                             | each live leg an answer served from                            |
| `live_item`     | the hit's locator (`<namespace>/<source>/<id>`)                                           | 0                                                             | each hit a live leg served                                     |
| `code_unit`     | the unit's id: a chunk's (`chunk_id`) or a symbol's (`symbol_id`)                         | 0                                                             | each unit of code a code read served or cited                  |

A list read's entry, a source's copy, a catalogue card read, a live leg and a unit of
code are receipts of their own kinds. `run.reliance` lists the recalled memory rows,
documents and skills and the kept catch-up positions (`RECALLED_KINDS` in
`server/tasks/store/runs.py`), and a copy rule's `served_to` counts memory rows, so a
run that listed a namespace's keys is not served each of them ([reading the
table](#reading-the-table)). A `list_entry` and a `source_copy` row carry the source's
id (`source_id`) for a source's copy, empty for a namespace's own document or a memory
row.

A unit of code has no revision number. A chunk's id is derived from its path, scope and
content hash, so it names one body; a symbol's id from its qualified name and signature,
so one id can name several bodies. A `code_unit` row's `content_sha256` is the hash of
the body the answer carried (`body_hash`, the hash of the defining chunk's text), which
tells those apart, and is empty for a `code.ask` citation, which carries none. Its path
is not stored: a path is content of the repository, and the id names the unit without
it. A unit under a code store's reserved name sends its answer to the private store
([the private store](#the-private-store)).

### Live legs

An answer that served from live legs names them, as served, off the wire (`_live_legs`
on its model): `search.query` with `live` and `knowledge.search` with `live_sources`
name the legs of their live section after the hit budget and the publication check, and
`live.query` names the leg of each call it ran but one the reply budget refused
(`reply_budget_too_small`), each matched to its call by the call's place in the request,
since a call's `id` is a label the caller may repeat or set to another call's automatic
id. A `live.query` call whose rows the reply budget cut stores the rest in a handle for
its `next`, and its leg names every row it read, the rows its reply did not carry
included, whether or not the caller pages them. That is on purpose: the leg read those
rows from the source for this caller and stored them where its principal set alone reads
them, so they are within its reach as the inline rows are, and the call is the one read
of the source that fetched them. A page read or a reduction of the handle (`handle`)
runs no leg and writes no receipt: the handle's rows keep the call's address and digest
but not the leg's credential mode or the hits' locators a receipt names, so the call
that read the rows records them, once. A cut call's `live_op` row thus counts the rows
its leg read, which can be more than its reply carried. A cut whose rest could not be
stored names only the rows its reply carries inline (`_first_rows`), as a cut of
`search.query`'s live list does; a reduction's groups stand for every row its leg read.
Each leg that answered (`searched` or `partial`) leaves a `live_op` row and one
`live_item` row for each hit it served. Each row names the leg's source (`source_id`,
the registration), `leg` `live`, the credential mode, and the digest of the call
(`op_digest`: of the operation and its parameters, or of an ad hoc statement's text);
the `live_op` row also holds the number of hits the leg served and their bytes. A leg
that was refused, skipped, cut off or unavailable read nothing and leaves none. A hit a
reply budget's cut of a search's live list left out has no `live_item` row, and its leg
keeps its `live_op` row, counting the hits the reply served and their bytes: the legs'
hits, in order, are the answer's live list, so they are cut with it. Two calls of one
operation with different parameters are two rows; one call made twice is one. A locator
past 1,024 characters is stored as `sha256:` and its digest.

A leg the live broker answered from its cache, or from the call an identical leg made,
leaves the same rows as the leg whose call read the upstream, so a `live` row can stand
for an answer up to the leg's serve bound old ([the broker's cache](live-broker.md#cache)).
Outside [private work](live-broker.md#private-work), the leg's `live.leg` audit row reads
`from_cache: true` for a cached answer; a shared answer's row is not marked.

No row holds a parameter or a returned value. The digest of a short parameter set can
be matched by guessing the parameters, so `audit.reads` answers a row's `op_digest` and
`content_sha256` only to a caller that administers the row's namespace, and a private
row only to a platform admin ([the op that lists receipts](#the-op-that-lists-receipts)).
A connected source's search marks its request as reading a mirror, so those rows go to
the private store ([the private store](#the-private-store)).

### Which revision an item takes

Notes are kept per item and version, because one key can hold a row for each writer and
session, and one op can read a row through more than one table.

- **An item that carries its version records that version**: a search hit, a served row,
  a document hit's revision, a line a context pack prints from a search hit. The note of
  that version adds the hash, or a document's stored version. With no such note the
  version is recorded alone. `search.query` serves its memory hits dumped and a context
  pack prints text, so both build their items from the search's own hits: where two rows
  share a key, the receipt names the one whose text the answer carries.
- **An item named without a version takes what the notes of its key agree on**: a stack
  entry (in `memory.stack` and in a context pack), a pack's startup recall, a matched
  procedure, a row a file block prints.
  - One row noted: that row's version and hash.
  - Several versions noted with one content hash: the hash, with version 0. This is one
    revision read through the row and through its search document, which sit at
    different versions (see [the version and the hash](#the-version-and-the-hash)).
  - Anything else, such as two writers' rows under one key: not recorded (version 0, no
    hash).
  - No note under the key: no receipt.
  - A note of a revision the answer carries as an item with its version is not counted
    among them, unless a read of the row itself noted the same version. Two reads make
    such a note: the one that confirms a search hit against its row's head, and the one of
    another definition a served one's guidance lists. A listed row that another row's
    guidance also carries, at a later version of its key with another content, keeps the
    revision its listing read, and the receipts name both.
- **A row the answer carries at its version and also names by key has one receipt.** A
  context pack prints a memory from a search hit and again from its stack. When the hit's
  receipt and the stack entry's hold one content hash, the entry named by key adds nothing
  and is left out: the receipt keeps the hit's version and the hash. Two versions the
  answer carries, and two contents, keep a receipt each, and so does an entry beside a hit
  whose receipt has no hash ([when that is](#the-version-and-the-hash)). A note names no
  writer, so two writers' rows of one text under one key count as one revision.
- **A chunk hit** is filed under its parent row's key. The read held a
  passage, not the row, so its receipt has version 0 and no hash, and it is left out when
  the answer also carries the row itself.
- **A hit whose text another stored row gave** records that row's revision: a hit
  expanded to its whole body (`bodies`) records the body row read for it, which for a
  shared row is its copy in `loom.shared`, and a governed definition records the
  namespace's shared copy that the term leg served, never another row under the same key.
- **A hit served its source passage** (`bodies="source"`) is still its fact row: the
  receipt names that row's revision as the search held it. The passage is a row of
  `loom.memory_evidence`, which has no revision and gets no receipt.

### The version and the hash

The hash identifies the content. Two receipts with the same non-empty hash name one
revision of the content, whichever op and table read it. It is the row's content hash as
stored (`row_content_sha256` in `server/memory/domain/trust.py`), the hash an attestation
binds to. A shared copy stores no hash, so the receipt of a governed definition, and of a
shared row served its whole body, carries the hash of the copy's stored text, which
equals its source row's unless the value is one of those listed below.

The version names the stored row the read held. Which table that is depends on the read:

| The read                                                  | `version` is                      |
| --------------------------------------------------------- | --------------------------------- |
| A key lookup, a pinned or recent row, a whole body        | the `loom.memory` row's           |
| A search hit                                              | the row's search document's       |
| A shared-scope hit, its whole body, a governed definition | the shared copy's (`loom.shared`) |
| An item named without a version                           | the one row noted, else 0         |

A search document is written at its row's version. A change of expiry and a
verification write it again at the row's new version when the row stores a content hash,
so a hit of that row still names a version the history holds. Any other write that copies
the row and leaves its content alone (a lock, tags, extracted entities, a re-embedding)
moves the row and its search document to different versions, and the version history
(`loom.memory_versions`) holds only the row's. So:

- match two receipts on the hash where both have one;
- use the version to tell reads of one stored row apart, or to fetch the row from the
  table the read used;
- match a hash a client holds from `memory.get` by version against that op's receipt.
  `memory.get` computes its hash from the decoded value, which differs from the stored
  one for a value whose stored form differs from the written one: an object with a null
  member or an empty nested object, a float with no fraction, a dotted key, an ISO
  timestamp string.

`memory.ask` answers the version its receipt records for each key it cites
(`memory_key_versions`, parallel to `memory_keys`, as decimal text): the value a client
sends beside the key in `run.complete`'s `used_versions`. It is read from the same hit
the receipt is built from (`cited_versions` beside `hit_item` in
`server/memory/app/read_receipts.py`), so it is the stored row's version where the
answer's text came from a row other than the hit's own, and `"0"` for a key cited from a
passage of its row or from a hit of another namespace.

The hash is left empty, and the version still recorded, for:

- a high-sensitivity row, and a version that a read at another time serves of a key
  labelled high-sensitivity in any version: the hash of a short secret names it as well
  as the value does;
- a redacted row: its stored hash is the removed text's;
- a search hit whose hash no read of the op recorded. The main fact leg and the
  `anchor_first` and `recent_first` tiers note it with the row. For a hit of any other
  leg, or of a later page of a paged search, it is the hash the read of the row's head
  confirms (`attach_search_guidance` in `server/memory/app/search/guidance.py`): none when
  that read did not answer in time, or when the head holds another content than the hit;
- a row whose stored hash is unset, where the read selected the row's columns and not
  the row: a search leg, the stack's reads and a file lookup record the stored column
  only. A read that holds the row whole (a key lookup, a whole body, a tier row, a
  pack's recall, a matched procedure) hashes the value it holds, unless that value was
  cut.

A hash that one read of an op left out for the first two reasons stays out when another
read of the same version held it. A row redacted between a search's legs and its body
read keeps its version: the leg read the removed text's hash, and the answer carries the
redacted row.

Under the Postgres authority a key lookup, a whole body, a matched procedure and
`knowledge.get` serve the head Postgres holds, and the receipt names that head without
reading it again durably. ClickHouse holds a row at that version once its delivery
lands. A head a failover loses
([only durable revisions are published](storage-authority.md#only-durable-revisions-are-published))
leaves a receipt that names a revision no store holds.

### Documents

A document receipt names the source URI, the revision and the chunk, with the stored
version of that revision (`doc_version`): two writes that race can number one revision,
and the stored version tells them apart. When one answer holds two stored versions of one
revision, `doc_version` is 0: not recorded. A document receipt has no hash.

A packed answer receipts the passages it shows, each under the namespace that holds its
document:

- **`context.pack`** names the chunk each line of its knowledge section was printed
  from, and the passage of each knowledge entry its stack section prints. Two chunks
  that share a citation print one line, and the receipt names the chunk printed. A
  passage both sections print has one receipt: an answer's receipts are distinct by
  item, chunk and revision.
- **`memory.stack`** names the passage of each knowledge entry. Its hits come from its
  own search, so the revision and the stored version are noted where the stack builds
  the entry (`_render` in `server/memory/app/stack.py`).
- **`memory.ask`** names the passages of the knowledge block that the generation of
  the served answer was called with, whatever the answer says of them, and whether the
  model ran or its response cache answered. A passage cut to
  `memory_ask_knowledge_passage_max_chars` is one of them.
- **`memory.brief`** names the passages of its ask, once, under its own request and
  operation.

A passage row carries the request, run, reader and consumer of the answer's memory rows
and is sent in the same insert. A passage is never a served memory: the served-reads log
holds no row for a document's address, also when a memory's key equals that address.

## The private store

Three kinds of answer write their rows to `loom.read_receipts_private`, never to
`loom.read_receipts` (`is_private_answer` in `server/memory/app/read_receipts.py`):

- **A request that runs a mirror leg**, for every item of its answer, a memory row or an
  ordinary document included
  ([access follows the source](document-sources.md#the-mirror): what a marked request
  writes may depend on what a mirror holds). With auth on, that is every request of
  `knowledge.search`, `knowledge.get`, `knowledge.list` (a list by time, with no
  `deleted_only`, `delimiter`, stale, `mine`, `rests_on`, hidden-text or drafts filter),
  `search.query`, `memory.ask` (which reads documents unless told not to),
  `memory.brief` (which runs `memory.ask`), and `context.pack` and `memory.stack` with
  `include_knowledge`, while a namespace in the request's scope has an active mirrored
  source.
- **An answer made under private work** (`public_diagnostics()` false), and one whose
  read noted a revision under private work.
- **An answer that carries an item under a reserved name**: a mirror's, a code store's
  or a derived shadow's (`<namespace>~derived`, [labels](labels.md)). The ordinary table
  refuses such a row (`ordinary_namespaces_only`, the reserved forms of
  `naming.not_reserved_sql`), and with it every row of the insert it arrived in; the
  private table has no such check.

An answer goes whole to one store, so one request's rows are never split between them.
An answer that carries an item under a reserved name beside ordinary items therefore
files those ordinary items in the private store too, and every reader of the ordinary
table ([reading the table](#reading-the-table): `run.reliance`, `run.revision_runs`,
`run.compare_revisions`, a copy rule's `served_to`) misses those reads. A private row holds no content hash: `content_sha256` is empty, since a hash of a short
mirrored message would let anyone who holds the row test a guessed text. A note made
under private work is kept, and the answer it was made for goes whole to the private
store, so a private answer's rows name the revisions its read held, as an ordinary
answer's do. Such a note names only a revision no note made outside private work names
(`_Bag.paired`): a render under private work that the op then dropped, such as a
mirrored copy lost before it was served, can have noted the address the answer serves
at the copy's stored version. A source's copy served by `knowledge.get` is named by the
answer, and a listed copy by its entry, each under the mirror that stores it.

The private table has the same columns as the ordinary one. It is sorted by
`(org, namespace, ts, item_key)`, so a namespace's rows are one range read by time, with
bloom filters on `run_id`, `request_id` and `item_key`, and the same reader indexes as
the ordinary table ([the receipt row](#the-receipt-row)). It has no projection, and its
erasure deletes are lightweight, as the ordinary table's are. `audit.reads` reads it
for a platform admin alone, and not for one whose token's write claim (`ns_write`) names
namespaces ([the op that lists receipts](#the-op-that-lists-receipts)).

## What gets none

- **A document passage the answer did not show.** A passage past a section's budget of
  a context pack, or in a section the pack's own budget cut, and a hit that did not fit
  a stack. A hit the knowledge block of `memory.ask` dropped at
  `memory_ask_knowledge_block_max_chars`. Every passage of a `memory.ask` or
  `memory.brief` that ended before synthesis: the memory search abstained, synthesis
  was off or capped by the cost limit, or a record or an earlier answer answered, so no
  model was given a passage and `knowledge_hits` is 0. The memory rows of such an
  answer get their receipts.
- **The documents of the whole-document route.** A question `memory.ask` hands to
  whole-document synthesis gives the model whole documents, not the block, and writes
  no document receipt.
- **A hit that is no stored memory row**: a summary, a record, an observation, a derived
  or a computed row. It names no row of `loom.memory` at a version; the stored rows of
  the same answer get their receipts.
- **A `memory.ask` answer reused from an earlier one** (`memory_ask_precedents`, off by
  default). It returns the keys the earlier answer cited and no hits, and reads no row,
  so nothing is noted.
- **A `memory.get` of a `chunk:` key**, which serves a passage and its neighbours.
- **A `memory.list` that lists no entry**: `count_only`, and a poll answered
  `unchanged`.
- **The content ops named in the census of exemptions** (`NO_RECEIPT` in
  `server/operations/receipt_census.py`), each with its reason: inspections of memory or
  knowledge state rather than recalls (`memory.lineage`, `memory.provenance`), directory
  listings (`namespace.list`, `procedure.list`), exports, a graph's entities and edges
  (`facts.*`, which name no stored row at a revision), records of a kind the store does
  not model (`memory.record.query`, tasks, trackers, conversations, digests), the code
  index's history and derived reports, configuration a namespace's writers set, and a
  write or state change whose answer is the record the call wrote or changed. Ops that
  serve items a receipt can name and do not receipt them yet (`code.read`, `code.grep`,
  `knowledge.synthesize`, `memory.recall`, `memory.instructions_plan`,
  `decision.outcome`, `session.brief_get` and `knowledge.source.live` among them) are
  named there as not receipted yet: the file lessons such a code read lists get no
  receipt, nor do the other definitions a disputed lesson's guidance carries.
- **The parts of a code read beside its units**: the cross-file source
  `code.edit_context` serves (`read_sources`), which carries no unit's id; every block
  of a `code.symbol` or `code.edit_context` answer beside its definitions: the call
  sites (`uses`), the first definition's callers, tests and pull requests (`lead`), its
  type hierarchy (`hierarchy`), the source pointers of an unresolved name
  (`candidates`), the document sections that cite it (`documented_in`), its graph
  neighbours (`neighbours`), the per-namespace presence rows (`presence`), the same four
  blocks of each name of a batch (`edit_targets`), where each name sits at the head past
  the commit it was asked at (`at_commit`) and the names left unread (`names_not_read`);
  and the frames `code.trace` resolved (`frames`). The call sites quote lines, and the
  rest are symbol locations (a path, a line and a name) or counts over them; a frame
  names its definition's id beside its location, and the definition's body is served
  only in `definitions`. None of these has a receipt. The definitions of the same answer
  do, a frame's among them when `token_budget` kept it.
- **A `skill.get` that answers no served text and names no time**: a built-in skill,
  and a draft or any other revision answered as unserved text. A read with
  `known_as_of` leaves a receipt of the revision it answers, stamped with its record
  time. A fetch of the served revision by an
  inspector gets none either: a request whose named consumer is the dashboard's
  (`loom-ui`), the assistant toolset's (`loom-assistant`) or the command line's
  inspection commands' (`loom-cli-inspect`). A look at a skill is not a use of it
  ([skill packages](skills.md#reading-team-skills)).
- **An item a reply budget's cut left out**, and every item of a reply the budget
  refused (`reply_budget_too_small`). Rows of a `live.query` call that the cut stored in
  a handle are not left out: the call's leg names them ([live legs](#live-legs)).
- **A check of a quote** (`knowledge.citations.check`). It compares the quote with the
  cited document's text and answers a verdict: the answer carries no part of the
  document.
- **A read made while receipts are not written**: `read_receipts_enabled` is off, a
  live replica is older than the migration of the private store and the reader columns,
  or the process has no recent read of the replica list (see
  [rolling upgrades](#rolling-upgrades)), the process's queue is full, or the insert
  failed.

A missing receipt means "not recorded". It is never an error for the read, and someone
who reads the table must not take it to mean the item was not served.

## The receipt row

`loom.read_receipts` is a plain MergeTree sorted by `(org, namespace, kind, item_key,
ts)`, so an item's reads are one range of the primary key, filtered by revision inside
it. A bloom filter on `run_id` serves "what did this run read", and one on
`request_id` "what did this request read". A row is filed under the
namespace that holds the item, so one read over several namespaces writes under each.

Bloom filters on the lower-cased `person`, `actor`, `user_id` and `audience` entries
(`*_lc_bloom_idx`) serve a search for one person's receipts and the erasure predicates,
which compare each lower-cased column with `IN`; filters on `bot` and `source_id` serve
those filters. Neither table carries a projection: their erasure deletes are lightweight,
which a projection would refuse. Parts written before the indexes existed are not
indexed; they are read whole until retention drops them.

| Column                              | Meaning                                                                                                                                                                                                                                                                                                                                          |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `ts`                                | When the receipt was built, to the second.                                                                                                                                                                                                                                                                                                       |
| `org`, `namespace`                  | The namespace that holds the item.                                                                                                                                                                                                                                                                                                               |
| `kind`, `item_key`                  | `memory` and the memory key, `document` and the source URI, `skill` and the skill's name, `code_catch_up` and a catch-up scope ([catch-up cursors](#catch-up-cursors)), `code_unit` and a unit of code's id, or a list entry, a source's copy, a catalogue card (`<card type>:<card name>`) or a live leg or hit ([kinds](#kinds)).              |
| `version`                           | Memory: the version of the stored row the read held. Document: its revision, `revision` in `loom.documents`, not that table's `version`. Skill: the revision served. Catch-up: the position. List entry: the revision or version listed. Source's copy: its revision. A catalogue card, a unit of code or a live leg or hit: 0. 0: not recorded. |
| `content_sha256`                    | Memory: the stored content hash. Skill: the content hash of the revision's files. Unit of code: the hash of the body the answer carried. Empty: not recorded.                                                                                                                                                                                    |
| `doc_version`, `chunk_idx`          | Document: the version of the stored document the read held, which its chunks carry as `doc_version` in `loom.chunks` (0: not recorded), and the chunk; `-1` is the whole.                                                                                                                                                                        |
| `operation`, `request_id`, `run_id` | The op the caller invoked, its request, and the run the request is filed under (`-`: none).                                                                                                                                                                                                                                                      |
| `actor`, `token_id`                 | The token's subject and id.                                                                                                                                                                                                                                                                                                                      |
| `agent`, `user_id`, `session_id`    | The identity the read ran as: the input's, else the token's read scope, else the request's. A session the request does not name is the conversation its client declared ([the session](#the-session-of-a-read-that-names-none)).                                                                                                                 |
| `as_of_ns`                          | The record time the read answered for, in epoch nanoseconds, when the request carried a time field (`known_as_of`, `as_of`, `version` or `revision`). 0: a read of the current state.                                                                                                                                                            |
| `consumer`                          | The client the request named ([the consumer](#the-consumer)). Empty: it named none.                                                                                                                                                                                                                                                              |
| `receipt_id`                        | The row's id: a random UUID, or for a row an older build wrote, a hash of its identity columns, which reads the same each time.                                                                                                                                                                                                                  |
| `bot`, `person`, `audience`         | The bot behind the read, the person it was made for, and the one principal its answer was addressed to ([who read and for whom](#who-read-and-for-whom)); erasure matches `person` and each `user:` entry of `audience`. Empty: none.                                                                                                            |
| `source_id`, `leg`                  | The source an item came from (a source's copy, a live leg's registration; empty for a namespace's own item), and where it was read: `indexed` (Loom's stored copy) or `live` (the source itself, at read time; a cached or shared answer can be up to the leg's serve bound old: [live legs](#live-legs)).                                       |
| `credential_mode`, `op_digest`      | For a live leg or hit: the credential the leg used, and a digest of its operation and parameters, which keeps apart two calls of one operation by one request. Empty: an indexed read.                                                                                                                                                           |
| `rows`, `bytes`                     | What a live leg returned (on its `live_op` row). 0: any other row.                                                                                                                                                                                                                                                                               |

The reader comes from the request: `actor` and `token_id` from the token, `agent` as the
served-reads log names it (`reader` in `server/memory/app/served_reads.py`). A read that
names no agent has `agent` `-`. A read made under
[private work](live-broker.md#private-work), such as a tool call of the assistant's answer
on a namespace that holds a mirrored source, names its reader by the same rules as any
other receipt, the identity the transport recorded for its request included: private
work keeps what a read held out of logs, spans and metrics, and its receipt goes to
[the private store](#the-private-store).

Twenty-four ops have no session field in their input: `knowledge.search`,
`knowledge.get`, `knowledge.list`, `knowledge.grep`, `knowledge.links.audit`,
`search.query`, `memory.get_by_id`, `memory.for_file`, `skill.get`, `live.query`,
`decision.pr_block`, `memory.inspect`, `run.get`, `governance.declassify`,
`governance.labelled_list`, `learnings.list`, and the code reads `code.search`,
`code.symbol`, `code.edit_context`, `code.trace`, `code.ask`, `code.why`,
`code.catch_up` and `code.review_brief`. The eight code reads have a user field and an
agent field; the sixteen others have no user field, and all but `search.query` have no
agent field. A read through one of them is filed under the agent, user and session the
request names: in its body over HTTP, and in the op's arguments over MCP (under
`loom_op`, the inner `arguments`; `_span_identity` in `server/transport/mcp_outcome.py`),
which serves all but `knowledge.links.audit`, `governance.declassify`,
`governance.labelled_list` and `learnings.list`. An MCP request to one of the other
eleven with no agent field that names no agent is filed under the agent of its
connection, the one its op ledger row carries ([sessions and
identity](../reference/mcp.md#sessions-and-identity)).
A read through an op whose input declares `agent` is filed under the agent its handler
receives, or, where that agent is `*` or `-` and the request names a consumer, under the
consumer: over MCP the handler of a read across agents that names none receives `*`,
while its op ledger row carries the connection's agent. A token pinned to a user is
filed as that user, whatever the request names, where its read scope resolves ([a read
scope that does not resolve](#a-read-scope-that-does-not-resolve) says how a read is
filed where it does not). A request with a named consumer (the token's `consumer` claim,
else the request's `consumer`, which the assistant toolset sets to `loom-assistant`) is
filed under that consumer as its `agent` on the fourteen ops with no agent field, whatever
agent it names, and on `search.query` when its input names no agent; the op ledger row
of the same request names the agent the request names, or over MCP the connection's
where it names none.

A read that names no user has `user_id` `-`: the token's subject is in `actor`, so reads
made as an end user stay apart from reads a token of the same name made. A request that
names the token's subject itself as the user, through one of the fifteen ops above with
no user field, is filed under `-` too: the transport traces an unnamed user as the
subject, and the two are one string when the receipt is built. To find one person's
reads, match `user_id`, `actor`, `person` and the person's `user:` entry in `audience`.

### Who read and for whom

`actor` is the token's subject: the person a trusted caller acts for once
`X-Loom-On-Behalf-Of` applies. `bot`, `person` and `audience` add to it, and replace
nothing:

| Read                                                              | `actor`           | `bot`                                             | `person`        |
| ----------------------------------------------------------------- | ----------------- | ------------------------------------------------- | --------------- |
| A person's own token                                              | the person        | empty                                             | the person      |
| A bot's own token, `sa:<bot>` or `sa:<bot>:<agent>`               | the token subject | `<bot>`                                           | empty           |
| A bot reading under a person's delegation                         | the person        | `<bot>`, from the token's `act`                   | the person      |
| A trusted caller acting for a person                              | the person        | `<bot>` when the caller is `sa:<bot>`, else empty | the person      |
| A trusted caller naming [an unmapped person](#an-unmapped-person) | the caller        | `<bot>` when the caller is `sa:<bot>`, else empty | `unmapped:<id>` |

- **`bot`** is the bot `bot_of` in `server/auth/agents.py` names, the one the request's
  ledger row records in its `bot` column and the bot's own quota counts.
- **`person`** is the person the request's reach reads as or for (`Reach.person` in
  `server/auth/reach.py`), unless the caller named an unmapped person. A service account
  reading as itself names none, and neither does an end user's `user:<id>` token, whose
  reads `user_id` names. A read for a person audience names the person read as by login
  handle, the spelling the two are compared in; any other read names them as the token
  spells them. A read that binds no reach names the same person, read from the token.
- **`audience`** holds the one principal the answer was addressed to
  (`Audience.wire`): a group (`group:<id>`), `everyone` or `public` as the request named
  it, and a person as `user:<login handle>` whatever spelling the request sent. A group
  is never expanded into its members. It is empty when the caller read for itself. The
  ledger row records the same audience once `ops.capabilities.audience` reads `enforced`
  ([reading for an audience](sharing.md#reading-for-an-audience)).
- An item read from Loom's copy has `leg` `indexed` and no `credential_mode`: it is read
  under the reader's grants and uses no upstream credential. A live leg's rows name its
  source, `live` and the credential the leg used ([live legs](#live-legs)).

### An unmapped person

A service in front of Loom, such as a chat app, can answer someone who signed in only
upstream and has no Loom account, so it has no subject to act for with
`X-Loom-On-Behalf-Of`. Calling as itself, it names that person with
`X-Loom-Unmapped-Person: <upstream id>` (1 to 256 characters of letters, digits and
`. _ : @ -`; `server/auth/unmapped_person.py`). The read's receipts then record
`person = 'unmapped:<id>'`, and `actor` stays the caller's subject. When the call names
no user, `unmapped:<id>` is also the call's user: the `user_id` of its op ledger row and
of its receipts, the user its spans and its model calls' identity headers carry, and the
user its spend is counted under. A user erasure of `unmapped:<id>` finds the receipts and
the ledger rows. A call that names a user keeps that user everywhere, and its receipts
still record the person.

The header is honoured only from a caller in `trusted_callers` acting as itself, with no
`X-Loom-On-Behalf-Of`. From any other caller it changes nothing, and the answer names it
first in `ignored_args` and in `X-Loom-Ignored-Args`. A malformed value from a trusted
caller is refused with 422 `VALIDATION_FAILED`, reason `unmapped_person_invalid`. The
header grants nothing: the call keeps the caller's own reach. MCP does not read it. The
assistant's chat route files its answer's ledger row under `unmapped:<id>` too, and leaves
a malformed value off rather than refuse the answer. No token subject and no
`X-Loom-On-Behalf-Of` may start with `unmapped:`, in any case (`subject_refusal` in
`server/core/principals.py`), so such a value never names a Loom principal.

### The session of a read that names none

A read that names no session carries the conversation its client declared, in the
`X-Loom-Conversation-Id` header or as `conversation_id` in an MCP call's `_meta.loom`, as
its op ledger row does (`with_declared_session` in `server/transport/_common.py`). The
Claude Code plugin declares its session on its MCP connection, so the receipts of the
agent's reads name the session its hooks name. The session a call names and the one a
narrowed token is pinned to win over it. It is a label the client chooses: it scopes no
read, earns no recall credit and widens no access. Over MCP, a read whose client declares
none (the plugin with `LOOM_SHUNT_REPORT=off`, and Codex) carries the id of its
connection, which groups one client's reads, and its ledger row has `-`. The exposure row
of a read that names no session, under a token pinned to none, has `-` whether or not the
client declared a conversation.

### The run of a read

The run is the one every ledger files the request under (`ledger_run_for` in
`server/observability/run_context.py`): the `run_id` of the op's input when the request
names one there, else the run bound to the request: the `X-Loom-Run-Id` header, or over
MCP the session's run, which labels every receipted op
([reading the table](#reading-the-table) names the calls it does not reach). Over MCP the
header is only a claim. A connection that declares `x-loom-caller-type: sdk`, as the SDKs'
toolset helper (`agent.tools(toolset=...)`) does, has a call that names no run filed under
the claimed run when that run is an active run of the caller in the connection's default
namespace (`_held_claim` in `server/transport/mcp_call.py`); any other claim
leaves the session's run. Every other MCP client keeps the session's run as the label, the
coding-agent plugins among them, whose connections claim their run on every call
([runs](../features/runs.md#mcp-sessions)). A receipt,
the op ledger row and the exposure row of one request therefore name one run. A `run_id`
named on an op whose input has no such field names no run on any of the three, over
either transport: the request is filed under the run bound to it. A read's `run_id` also
filters the rows it reads, so a read that filters on another run's rows is filed under
that run. `run.get` and `decision.pr_block` are the exceptions: their `run_id` names the
run they read, not the run the call is made in, so their receipts take the run bound to
the request, the claimed run of an SDK connection included, while their op ledger row
names the run read (`RUN_ID_NAMES_RUN_READ` in `server/observability/run_context.py`,
which the receipt reader and `_held_claim` both read).

A run opened over MCP with `run.begin` has an id of its own. A read of the session is
filed under that id only when it names it in `run_id`; its other reads are filed under
the session's run, except those filed under `-` or under another run the read names.
The run's row therefore names the session's run in `metadata.session_run`
(`_begin_metadata` in `server/tasks/app/run.py`). The receipts under either id made
while the run was open are the session's reads of that time filed under either id.
That is more than the run's own reads when the session did other work meanwhile, and
it leaves out a session read filed under `-` or under another run it names
([reading the table](#reading-the-table) names the cases). The label is set when the
request runs: a receipt filed without it joins no run later.

`metadata.session_run` is read by its form, `mcp-` and 40 hexadecimal digits
(`session_run_of` in `server/tasks/domain/session_runs.py`). The form is not proof that
this server wrote the value: a build that does not reserve the key stores what a client
sends there, lets `run.complete` overwrite it, and drops the server's value on a begin
sent again ([rolling upgrades](#rolling-upgrades)). The value may therefore choose which
receipts a run is read by and never whose ([invariants](#invariants)).

A request that names its `run_id`, `agent`, `user_id` or `session_id` with a lone
surrogate is refused with 422 `VALIDATION_FAILED`
([security invariants](security.md#invariants)). A reader string from a token's claim
that UTF-8 cannot hold is stored with `?` in place of the surrogate.

### Catch-up cursors

`code.catch_up` with `remember: true` keeps a person's position in an area of a repository
as one receipt row
([catch up on an area](../features/code-index/history-and-prs.md#catch-up-on-an-area)).
The row records no read of an item: no answer's receipts name its kind, and it is
written only when the call asks.

| Column      | Value                                                                                                                                   |
| ----------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `namespace` | the code namespace read                                                                                                                 |
| `kind`      | `code_catch_up`                                                                                                                         |
| `item_key`  | the scope: `path:<file>`, `prefix:<folder>/` (`prefix:/` for the whole repository) or `symbol:<name>`                                   |
| `version`   | the position: the newest listed pull request's `(merged_at, pr_number)` as `(unix seconds << 32) \| pr_number`, which sorts as the pair |
| `run_id`    | `-`, inside a run too: no run's reads list a position                                                                                   |
| `actor`     | the token's subject, whose position it is                                                                                               |

The other columns are filled as for a read, with `operation` `code.catch_up`, so
`run.reliance` with the request's `request_id` lists the row as a `code_catch_up` item
of that request. The position read takes the highest `version` among the caller's rows
of the scope (`actor` the token's subject) inside `retention_read_receipts_days`, so a
position never moves back and one older than the window reads as none. A list from a
date or a commit can end before the caller's position: its newest pull request is then
not written, and the answer says `already_past`. It reads with sequential consistency:
the call after a "mark as caught up" may land on another replica. The row is a waited
async insert with the request window (`async_insert_settings`), never queued with the
read batch, which can drop rows under load: an answer says `remembered: true` only once
the row is written. The setting and the replica gate below apply as to every receipt,
and a user erasure deletes the rows by their `actor`, a namespace erasure with the
namespace.

### A read scope that does not resolve

`knowledge.search`, `knowledge.get`, `knowledge.list` and `knowledge.grep` take no
`user_id` or `session_id`, so a call cannot complete the scope of an `own_session`
token, or of an `own_user` token with no `read_user_id`. The read is served: documents
are the namespace's under any scope. The code reads that honour a read scope
(`code.search`, `code.symbol`, `code.edit_context`, `code.trace`, `code.ask` and
`code.review_brief`) are admitted too (`read_scope` in `server/transport/gates.py`): a
unit of code is the code namespace's under any scope, and a memory read inside one
raises the refusal or is not made. They are the only receipted ops such a token reaches
with a scope that does not resolve; the read scope gate refuses every other one before
it reads.

The receipt of such a read names who the token is and no end user:

- `actor` and `token_id` are the token's subject and id.
- `user_id` and `session_id` are `-`. The user and session the request names, in its
  body or in its arguments over MCP, are not recorded: nothing checked them against the
  token.
- `org`, `operation`, `request_id`, `agent` and `consumer` are those of any receipt.
- `run_id` is the run the request is filed under: over HTTP the run of the
  `X-Loom-Run-Id` header, or `-`. Over MCP such a read begins and joins no session run,
  whatever user or session its arguments name, so its receipt and its op ledger row
  name no run.

Every end user served through one such token is therefore one reader of a document:
the token's subject. Only the two refusals of a scope that does not resolve
(`AuthInsufficientError`, `IdentityIncompleteError`) file a read this way. A scope that
could not be read for any other reason leaves the answer without a receipt, and the
loss is counted and logged
([checking that receipts are written](#checking-that-receipts-are-written)).

### The consumer

Every caller of a receipted op leaves a receipt, so an item's receipts hold the reads
that served it to an agent and the looks of a person who opened it in the dashboard.
`consumer` tells the two apart. It is the request's named consumer
(`current_named_consumer` in `server/memory/app/recall_credit.py`), read in the request's
own context before the row is queued:

| Source                                                                     | Who vouches for it                                                                                                                                       |
| -------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The token's `consumer` claim (`loom mint-token --consumer`)                | The server: the claim is bound when the token is minted, and a request under that token cannot name another.                                             |
| `loom-assistant`, on a call through the assistant toolset                  | The server: the transport sets it over what the model sent, unless the token's claim names another consumer.                                             |
| The request's `consumer` field (stripped, at most 64 characters) otherwise | Nobody: it is the client's own word. The dashboard (`loom-ui`) and the command line's inspection commands (`loom-cli-inspect`) name themselves this way. |

A name keeps its printable characters only. A request that names no consumer stores an
empty string. The subject class the other
ledgers fall back to (`user`, `service-account`, `anonymous`) is never stored, so "named
none" is one value.

The column is a label, not an identity. A client whose token carries no claim can name
itself an inspecting consumer, and its reads then leave a [count of served
reads](#reading-the-table); a token minted with a `consumer` claim cannot. The column
decides no access and no erasure, and it holds a client's name and no content. It is
stored beside the identity columns and replaces none of them; on the eleven ops above
with no agent field, the named consumer also stands in for an agent the input cannot
name.

**Lifetime.** A receipt is a trace, not memory, and it expires
([retention](#retention)).

## Reading the table

`run.reliance` serves one run's items in the namespaces its caller names
([the op that reads a run](#the-op-that-reads-a-run)), and `run.revision_runs` serves
one item's revisions with the reads of each
([the op that reads an item's revisions](#the-op-that-reads-an-items-revisions)), and
`audit.reads` lists the receipts of the namespaces its caller administers
([the op that lists receipts](#the-op-that-lists-receipts)), and `session.receipt` lists
the memories one coding session was served
([the op that reads a session](#the-op-that-reads-a-session)); every other question is
answered with SQL. Bound every statement by time: an item that is read often has many rows, and a
run's rows sit in every namespace it read.

Which revision of an item a run saw:

```sql
SELECT ts, operation, version, content_sha256
FROM loom.read_receipts
WHERE org = {org:String} AND namespace = {namespace:String}
  AND kind = 'memory' AND item_key = {key:String}
  AND run_id = {run:String} AND ts >= {since:DateTime}
ORDER BY ts
```

For a document, filter `kind = 'document'` with the source URI as `item_key`, and select
`version AS revision, doc_version, chunk_idx`.

A session capture that counts [user corrections](../features/memory/user-corrections.md)
reads the memory keys its run was served, newest first (`keys_served_to_run`): the start
pack, prompt recall, a subagent's recall, the lookup after a failed command and file
context the session's reads were labelled with. The plugin's file-context lookups
(`memory.for_file`) and its packs for a session's start, a prompt, a subagent's task and a
failed command (`context.pack`) send the session's run in `X-Loom-Run-Id`, so the rows
they print are filed under that run. A pack's body names the run too, which files its
receipts and its ledger row; the search inside the pack is handed no run, so its exposure
row takes the header's. The statement filters on `run_id` alone, which `run_id_bloom_idx`
serves; an `OR session_id` would read the namespace's receipts of the whole month. For a
correction of a memory the corrections call was shown but the session was not served, one
more statement asks whether the session or its run read that key (`keys_read_in_session`).
Both return key names only, which never leave the server.

A [copy rule](copy-rules.md#candidates) whose conditions hold `served_to` reads the table
when it is evaluated: the receipts of kind `memory` in the rule's source namespace, by
key and content hash, inside the rule's window. It counts distinct readers, where a
reader is `lowerUTF8(if(user_id = '-', actor, user_id))`, the expression every count of
readers uses. A receipt with no content hash is not counted. While
`read_receipts_enabled` is off such a rule is refused when its conditions are saved and
when it is previewed or run, and its unattended run is recorded `refused`,
`usage_unavailable`: stored receipts alone would undercount.

A [knowledge report](knowledge-reports.md#the-search-a-report-names) that names a search
and its hits reads the table once, as it is filed (`recorded` in
`server/memory/app/read_receipts.py`, `request_items` in
`server/memory/store/read_receipts.py`). One statement asks which of the hits, at most
20 `(kind, item_key)` pairs, have a receipt of the last day in the report's namespace
under the reference's `request_id` and, as `actor`, the subject of the token that files
the report. Each pair with the day is a range of the sort key, so the statement reads
the receipts of those items in that day and no others; `LIMIT 1 BY kind, item_key`
answers one row a pair. The report marks the pairs found. The match has limits the
report states by serving the mark as a hint:

- It compares no version: a receipt holds the version of the row the answer's text came
  from ([the version and the hash](#the-version-and-the-hash)), which can differ from the
  one the search served.
- A receipt is written after the answer, so a report filed before the receipt lands
  finds none, and the report is not matched again.
- A request id is the caller's to choose, so the match also holds the token's subject:
  another caller's receipts under the same id match nothing. Two reads one caller made
  under one request id are not told apart.
- A hit of another namespace has its receipt in that namespace, which the statement does
  not read.
- A passage hit is recorded under its parent row's key, so a passage sent by its own key
  is not marked.
- A search that read a mirrored source writes its receipts to
  `loom.read_receipts_private`, which the statement does not read, so none of its hits
  is marked.
- With authentication off every caller has the empty subject, so a receipt any caller
  left under the request id marks the hit.
- With `read_receipts_enabled` off the statement does not run and nothing is marked.

The `catalog` section of `search.query` reads the table for its usage prior
([catalogue cards](../features/unified-search.md#catalogue-cards)) when
`search_catalog_usage_prior_weight` is above 0 (`card_reads` in both modules). One
statement counts the caller's `catalog_card` receipts of the last 30 days in the org it
searches, for at most 20 `(namespace, item_key)` pairs: the cards the section ranked and
showed the caller, never a card it cannot read. It matches `actor`, `bot`, `person` and
`audience` to what a receipt of the request would name (`_principal`, which
`receipt_reader` also writes), so a bot's reads for one person count only on the bot's
searches for that person, and its own reads only on its own, and counts only a receipt
filed for no end user (`user_id` `-`). A card read leaves its receipt, and the statement
runs, only for a request whose receipts would tell it from another caller
(`_principal_recorded`). These leave no `catalog_card` receipt and read no prior: the
assistant's per-answer token, whichever token it was minted from, since it keeps its
caller's subject, bot and person; any other token with a `creator`, unless the creator
is its subject and the token names the bot that reads for them, as a delegation token's
`act` or a strict acting-for bearer does; a bearer acting for another subject unless the
bearer is a bot and the subject a person; an end user's agent; a trusted caller naming
[an unmapped person](#an-unmapped-person), whichever user it names; and a request that
reads as an end user (its token pins one, or it names one other than the subject) or
under a read scope.
Each pair with the window is a range of the sort key. A card read while the request read
a mirror is in the private store, which the statement does not read, and with
`read_receipts_enabled` off the statement does not run.

Which runs were served a revision, by its hash:

```sql
SELECT run_id, min(ts) AS first_read, uniqExact(request_id) AS requests
FROM loom.read_receipts
WHERE org = {org:String} AND namespace = {namespace:String}
  AND kind = 'memory' AND item_key = {key:String}
  AND (content_sha256 = {sha256:String}
       OR (content_sha256 = '' AND version IN {versions:Array(UInt64)}))
  AND ts >= {since:DateTime}
  AND run_id != '-'
GROUP BY run_id
ORDER BY first_read
```

The hash finds only the receipts that carry it. A read of the same stored row whose
receipt has no hash (see [the version and the hash](#the-version-and-the-hash)) is found
by its version: pass the versions, other than 0, that the item's receipts with this hash
name. A row labelled high-sensitivity at every read has no hash in any receipt, so keep
only the version branch for it (an empty `sha256` would match every receipt without a
hash). A redacted row keeps its version, so a receipt without a hash stamped after the
redaction names the row with its text removed. The answer is a lower bound: a read that
left no receipt is not in it.

How many requests an item was served to, and to how many readers:

```sql
SELECT uniqExact(request_id) AS requests,
       uniqExact(lowerUTF8(if(user_id = '-', actor, user_id))) AS readers
FROM loom.read_receipts
WHERE org = {org:String} AND namespace = {namespace:String}
  AND kind = 'memory' AND item_key = {key:String}
  AND ts >= {since:DateTime}
  AND consumer NOT IN ('loom-ui', 'loom-assistant', 'loom-cli-inspect')
```

A count of served reads leaves out the three inspecting consumers: a person who opens an
item looks at it and is not served it. A row with no consumer counts: its request named
none, or a build without the column wrote it ([rolling upgrades](#rolling-upgrades)).
The filter is as reliable as the name it reads ([the consumer](#the-consumer)). The
server's own counts take both fragments from `server/memory/store/receipt_reads.py`:
`READER`, who read as one value (the user the read ran as, else the token's subject, in
lower case), and `SERVED`, which binds the inspecting consumers from their one list
(`INSPECTOR_CONSUMERS` in `server/observability/consumer.py`). `run.revision_runs`
counts with both, and so does the `pin` section of `curator.status`, which counts the
readers and sessions of each memory key's recall reads of the last 7 days
([curator status](curator.md#pin)). `run.reliance` does not filter on the consumer: it lists what was read
under a run's label, whichever client read.

`namespace.worklist` reads the table once a call, for the keys of the memory rows it
lists and for nothing else
([what each number on an item proves](../features/namespaces-and-sharing.md#what-each-number-on-an-item-proves)).
For each key it counts the distinct run labels of the key's served receipts over the
answer's window, exactly, and joins the newest 50 of them to the run rows of the same
namespace for their grades (`runs_behind_keys`). It leaves out what `run.revision_runs`
leaves out of its `runs`: a receipt under no run, a receipt under an MCP session's own
run, and a receipt of an inspecting consumer (`SERVED`). The bound of 50 keeps the run
rows one call reads to 50 a listed key, where an uncapped join would read most of a
namespace's run rows on every call; the answer says when a key has more runs than were
examined. A run label whose row is in another namespace is counted and never looked up
there. Each key is one range of the table's sort key in the window's monthly parts, so
the rows read grow with the receipts of the listed keys and not with the table. A
statement of the read is refused past 2 seconds (`RUNS_MAX_SECONDS`), inside the
operation's latency budget: the list then answers with `runs_evidence: unavailable`
and no run number. While `read_receipts_enabled` is off the read is not made and the
answer says the run numbers were not recorded.

What a run read:

```sql
SELECT namespace, kind, item_key, content_sha256,
       arraySort(groupUniqArray(version)) AS versions, min(ts) AS first_read
FROM loom.read_receipts
WHERE org = {org:String} AND run_id = {run:String}
  AND ts >= {since:DateTime} AND ts < {until:DateTime}
GROUP BY namespace, kind, item_key, content_sha256,
         if(content_sha256 = '', version, 0)
ORDER BY first_read
```

The session's reads filed under either id while a run opened over MCP was open: the
receipts under the run's own id and under its session's run, from the run's start to
its close. `ts` is a whole second, so the window is whole seconds at both ends: a
session read made in the second the run opened in, before it opened, or in the second
it closed in, after it closed, is in the answer.

```sql
WITH run AS (
    SELECT extract(JSONExtractString(metadata, 'session_run'),
                   '^mcp-[0-9a-f]{40}$') AS session_run,
           toStartOfSecond(started_at) AS opened,
           ifNull(completed_at, now64(3)) AS closed
    FROM loom.agent_runs FINAL
    WHERE org = {org:String} AND namespace = {namespace:String} AND run_id = {run:String}
)
SELECT namespace, kind, item_key, content_sha256,
       arraySort(groupUniqArray(version)) AS versions, min(ts) AS first_read
FROM loom.read_receipts
WHERE org = {org:String}
  AND run_id IN ({run:String}, (SELECT session_run FROM run))
  AND ts >= (SELECT opened FROM run) AND ts <= (SELECT closed FROM run)
GROUP BY namespace, kind, item_key, content_sha256,
         if(content_sha256 = '', version, 0)
ORDER BY first_read
```

`extract` applies the form rule, so a row that holds another value under `session_run`
adds nothing. For a run whose row names no session run, the statement returns the reads
filed under the run's own id: those that named it in `run_id` and, over HTTP, those sent
with it in `X-Loom-Run-Id`.

`run.reliance` reads the session's run by the same form rule and the same window, in
the namespaces its caller names ([the op that reads a run](#the-op-that-reads-a-run)).
The two differ on the run's own id: this statement bounds it by the window too, which
keeps it to the parts of the run's months, and the op reads it with no time bound. For
a run whose reads under its own id fall inside its window, the op lists the items this
statement returns for the namespace.

The answer is the session's reads filed under either id, which is not always what the
run read. A session read filed under neither is not in it: one filed under `-`, or
under another run it names (the rule on MCP reads below lists the calls). Five cases
have no statement:

- **Two runs open at once in one session** name the same session run, so each answer
  holds the other's reads.
- **A run opened again after it closed** keeps its first start: a begin sent again
  after `run.complete` clears the close and leaves `started_at` as it was, so the answer
  also holds the session's reads made while the run was closed.
- **A client that reconnects under a new `Mcp-Session-Id`** reads under an id the run's
  row does not name, so its reads after the reconnect are not in the answer.
- **A begin sent again from another MCP session** replaces the stored id with that
  session's, so the first session's reads leave the answer.
- **A run opened over HTTP whose agent reads over MCP** has those reads under the
  session's run, and its row names no session run, so no run id ties them to the run. The
  coding-agent plugins work this way: a hook calls `run.begin`, the model calls the MCP
  tools. Where the client declares its conversation, the receipts name the run's
  `session_id`.

When writing a statement over the table:

- **Count revisions, not rows.** `request_id` is the caller's when the caller sends one,
  so it is not unique, and a request sent again writes its rows again. One content can
  be recorded under several versions (the row's, its search document's, 0), so group on
  the hash where there is one and on the version where there is none, as the two
  statements above do.
- **Never ask for `run_id = '-'` alone.** It is every read made outside a run. A
  statement that filters on a run prunes by month and org and then tests the bloom
  filter on what is left.
- **Over MCP, a receipted read has the session's run, with exceptions.** The session's
  run labels an op whose input has a `run_id` field (`run.*` and `code.*` apart) and, by
  name, each receipted op whose input has none, that the code plane serves, or whose
  `run_id` names the run it reads: `run.get`, `search.query`, `knowledge.search`,
  `knowledge.get`, `knowledge.list`, `knowledge.grep`, `memory.get_by_id`,
  `memory.for_file`, `memory.inspect`, `procedure.match`, `skill.get`, `live.query`,
  `code.search`, `code.symbol`, `code.edit_context`, `code.trace`, `code.ask`,
  `code.why`, `code.catch_up` and `code.review_brief` (`_LABELLED_READS` in
  `server/transport/mcp_runs.py`). The first such call of a session begins its run, so a
  session of code reads alone has one. A receipted write whose input takes a run
  (`memory.set`, the other writes that serve `peers`, and `decision.record`) is stamped
  with the session's run, which its receipts name. The op ledger row of a call names the
  run its receipts name, and no run where they name `-`: both read the run from the op's
  input, so a `run_id` named on an op whose input has no such field, as on the reads
  listed by name, names no run on either. `run.get` and `decision.pr_block` are the
  exceptions: their ledger row names the run they read, and their receipts the run the
  call is made in, as a read that names no run (`RUN_ID_NAMES_RUN_READ`), so a run read
  on the dashboard or from another session, or whose block is rendered there, is not
  served its own decisions. Four kinds of call are filed otherwise: a read other than
  those two that names a `run_id` its input has a field for, under that run; a call of
  the assistant toolset, under the answer it serves; a call in a session that has no
  run, under `-`; and a profile dry run (`knowledge.source.update` with `dry_run`), a
  write whose input takes no run, under `-`. A session has no run when its calls send no
  `Mcp-Session-Id` and when its token has no default namespace (`session_label`); a
  `run.begin` in such a session records no `session_run`. In a session that has a run, a
  call of a labelled op joins it exactly when the read scope gate resolves the call's
  read scope: the run's caller (`Caller.of_call`) and the gate read the same keys, those
  the op's input declares, so a `user_id`, `session_id` or `read_scope` named on an op
  whose input has no such field changes neither. A read the gate serves under a scope it
  cannot complete joins no run, and its receipt names none ([a read scope that does not
  resolve](#a-read-scope-that-does-not-resolve)). For up to a minute after a web process
  failed to begin the session's run, the session's reads that reach that process are
  filed under `-` too (`run_id_for`). A `run.begin` in that minute still records the
  session's run: the id is the same on every process, and the reads after the minute, or
  on another process, carry it. A run opened with `run.begin` is read through its own id
  and the session's run its row names, as the statement above and `run.reliance` do.
- **The query behind a read** is not in a receipt. The exposure row of the same
  `request_id` in `loom.memory_exposures` carries the query's digest and the keys
  returned.

### The op that lists receipts

`audit.reads` (`server/insights/app/reads.py`, statements in
`server/insights/store/receipts.py`) pages the receipts of a window newest first, ordered by
`(ts, receipt_id)` descending. Who reads which namespaces and which filters it takes are on the
[audit log page](../features/observability/audit.md#read-receipts).

A page is one statement per month slice. The first slice ends at `until`, or at the
continuation's position, and starts at the first of its month; each later slice reaches back
twice as many months as the one before (1, 2, 4, ...), and the walk stops once the page is
full or a slice reaches `since`. A day's window takes one statement, or two when it crosses a
month start, and a page whose rows lie months back takes a few. Each statement is a
`UNION ALL` of one branch per store the caller reads, `loom.read_receipts` and, for a platform
admin, `loom.read_receipts_private`. A branch puts `org`, the slice's `ts` bounds and the scope
in `PREWHERE` and the filters in `WHERE`, and sorts and limits itself, so ClickHouse reads the
wide columns only for the rows it returns (`LazilyReadFromMergeTree` in its plan). A
continuation reads below its position: `ts` before the position's second, or at it with
`toString(receipt_id)` below the position's id.

Every filter value is bound. `person` is matched lower-cased against `person`, `actor`,
`user_id` and the `user:` entry in `audience`, under each spelling the directory ties to it;
`actor` both lower-cased and exactly; `bot`, `source_id` and `request_id` exactly. Each is
served by its bloom index (`person_lc_bloom_idx`, `actor_lc_bloom_idx`,
`user_id_lc_bloom_idx`, `audience_lc_bloom_idx`, `bot_bloom_idx`, `source_id_bloom_idx`,
`request_id_bloom_idx`), so a filtered page reads only the granules that may hold the value.
`item` is the ordinary table's sort key `(kind, item_key)` and the private table's
`item_key_bloom_idx`.

A page without a filter reads the narrow columns of the scope's receipts in the months its
slices touch, and the wide columns of at most `limit + 1` rows per store. A walk of a window
reads a month's narrow columns once per page positioned in it.

A file of receipts reads the same rows in each table's key order instead
(`read_export_page`): the ordinary table by `(namespace, kind, item_key, ts)`, then, for a
platform admin, the private table by `(namespace, ts, item_key)`. A page ends at a key, with
every receipt that ties on it, and the next page starts past that key through a keyset of
nested `OR`s over it (`namespace > x OR (namespace = x AND (kind > y OR ...))`), so the
primary index starts the read at the position. A statement reads in blocks of one granule
with no read-ahead, so it reads its rows and a few granules more in each part the window
touches, however small the page: the rest of the granule its position falls in, and the
block that runs past the page's end. A walk reads each receipt about once only when its
pages hold several granules (8,192 rows each) for each part the window touches; smaller
pages read those granules again on every page. An order past the key, such as
`receipt_id`, would read each part to the end of the window on every page.

### The op that reads a run

`run.reliance` reads the receipts of one run in the namespace its caller names, after
the run's row in `loom.agent_runs`: a namespace that holds no run with the id answers
`found: false` and reads no receipt. The call may name other namespaces, whose receipts
of the run the same statement reads. [What a run read](../features/runs.md#what-a-run-read)
gives the answer's states and limits.

```sql
SELECT namespace, kind, item_key, max(ts) AS last_served,
       arraySlice(arrayReverseSort(
                      p -> (p.2 != 0 AND kind = 'memory' AND namespace = {ns:String}
                                AND p.2 = transform(item_key, {reported:Array(String)},
                                                    {named:Array(UInt64)}, toUInt64(0)),
                            p.2, NOT p.3, p.1),
                      groupUniqArray((content_sha256, version, as_of_ns != 0))),
                  1, {pairs:UInt32}) AS seen
FROM loom.read_receipts
WHERE org = {org:String} AND namespace IN {nss:Array(String)}
  AND (namespace = {ns:String}
       OR (ts >= toStartOfSecond({opened:DateTime64(3)}) AND ts <= {closed:DateTime64(3)}))
  AND run_id = {rid:String}
GROUP BY namespace, kind, item_key
ORDER BY (kind = 'memory' AND namespace = {ns:String}
          AND has({reported:Array(String)}, item_key)) DESC,
         last_served DESC, namespace, kind, item_key
LIMIT {lim:UInt32}
```

`{ns}` is the run's namespace and `{nss}` holds it and the others the call named.
`{reported}` holds the report's keys and `{named}` the version each one names, 0 for a
key that names none.

The report is read from the run's row: `memories_used` with `used_versions`, the version
the client named beside each key (`reported_entries` in
`server/tasks/domain/reliance.py`). The row stores no versions or one for each key; a
row whose two lists have different lengths is read as one that names no version. A
reported key reads `reported_and_served` only when the version it names is among the
versions of a revision this statement returned for the item, so the state is derived
from the record and never from the report alone. The answer carries the named version
as `reported_version`, and no content hash.

The run's `misled` and `likely_used` lists only mark the items that hold their keys. The
first is the agent's word. The second is the client's: the coding agent plugins compare
the memories served with the commands the agent then ran and the files it opened, on the
agent's machine, and send the keys that match. A match is no report, so it never makes an
item `reported_and_served`.

- **The named namespaces are checked before anything is read.** The handler passes the
  run's namespace and every name to `readable_namespaces`, the check a document search
  that names namespaces runs: each name is gated as a viewer's read of its own, a
  restricted namespace included, and the first the caller may not read refuses the call.
  The check runs before the run's row is read, so a refusal does not depend on whether
  the run exists, and the statement binds only the names that passed.
- **Another namespace is read inside the run's window.** A receipt of the run's own
  namespace under the run's own id has no time bound (below). A receipt of any other
  namespace counts only when stamped from `toStartOfSecond(started_at)` to the run's
  close, or to now while the run is open. A run label is a client's value, so in a
  namespace that does not hold the run's row the same label can be another client's
  run: the window keeps the list to what the label read there while this run was open.
- **One row an item.** The statement groups by `namespace`, `kind` and `item_key` and
  collects the item's distinct `(content_sha256, version)` pairs, each with whether
  the read carried a time field, so its bound counts
  items and never cuts inside one, and two namespaces that hold one key are two items.
  The revisions are then grouped as the rule above says: on the hash where there is
  one, on the version where there is none.
- **The reported keys sort first**, then the items served most recently. A report names
  memories of the run's own namespace, so only an item of that namespace sorts as
  reported: another namespace's item with a reported key takes no reported place. A
  report holds at most 500 keys and the answer 500 recorded items over every named
  namespace together, so a cut answer still holds every reported item's receipts: a
  report reads as not recorded only when the run has no receipt of the item.
- **The pairs are sorted before they are cut.** An item keeps its 32 highest pairs by
  version. A reported item of the run's namespace keeps the pairs of the version its
  report names first, then the highest: a run served one key at more than 32 pairs
  whose report names an older one still reads `reported_and_served`, where a cut by
  version alone would answer that the run was not served it. An aggregate that stops
  at the first pairs it meets can keep a different set from one run of the statement
  to the next, and can drop the newest revision. A version read both as a current read
  and about a past time is two entries or more, and its current reads sort first
  whatever hash each entry recorded: a cut between them keeps a current read, so a
  version the run read as it stood is never listed as `past_time`.
- **No time bound on the run's own id**, although a statement written by hand should
  carry one. A run's labels can be older than its row: a header names any id, and
  `run.begin` can take that id later. A lower bound from the run's start would answer
  "not recorded" for a record that exists, and an upper bound at its close would drop
  the reads a resumed session labels after the close. The read takes the
  `(org, namespace)` prefix of the key and then tests the bloom filter on every granule
  of the namespace, so its cost grows with the receipts the namespace keeps, not with
  the deployment's. Each other namespace the call names is one more range of the key.
  The window is on the key's last column, so it skips a granule only where the key
  shows that every receipt in it is outside the window; the filter is tested on the
  rest, and the window is applied to the rows the filter keeps. The statement reads and groups every receipt under the label before
  its `LIMIT`, so its cost also grows with the receipts that carry the run's id.
- **The session's run, inside the run's window.** For a run whose row names a session's
  run (`session_run_of`), the same statement also reads the receipts under that id
  stamped from `toStartOfSecond(started_at)` to the run's close, or to now while the run
  is open: the window of the statement in [reading the table](#reading-the-table). The
  session's run is on every read of the session, so without the window a run would list
  the session's whole history. The condition replaces `run_id = {rid}` with
  `run_id IN (<the run>, <the session's run>)` and the window on the second id alone:
  one statement, so an item read under both ids is one row that holds the pairs of
  both, and the `IN` is what the bloom filter prunes by. The window bounds what is
  grouped, not what is read: it is under `OR` with the run's own id, which has no bound,
  so neither the month partition nor the sort key can use `ts`. The statement reads
  every granule of the namespace that holds a receipt of the session's run, whenever it
  was stamped. A run whose row names no session run is read by the one-id statement.
- **The session's run never widens the read.** A stored `session_run` can be a client's
  ([the receipt row](#the-receipt-row)), so it is read under the organization and the
  namespaces the caller named and was authorized on, as the run's own id is. At most it
  lists another session's reads of those namespaces' items, which a run id on a read
  already allows.
- **What the read costs.** Measured on a local ClickHouse, warm, for one run of 20 items
  with two threads: in a namespace of 4 million receipts the filter test takes 3 to 7 ms
  and the statement 36 to 55 ms; in one of 16 million, 14 to 38 ms and 49 to 111 ms. At
  that rate, 0.9 to 2.4 ms a million receipts, the filter test alone takes the op's
  300 ms budget at 125 to 340 million receipts in the namespaces one call reads. A
  `budget.violated` event for `run.reliance` is the sign that the run's namespace, alone
  or with the others a call names, holds that many receipts. A run id
  on 2 million receipts of distinct revisions makes one call use about 600 MB and take
  over a second. With the session's run the filter keeps the granules of both ids: in a
  namespace of 4 million receipts in 493 granules, 12 where the one-id statement keeps 7.
  The granules kept for the session's run are those of any time, not of the window. In a
  second namespace of that size, in three monthly parts, the two-id statement keeps 24
  of 492 granules and reads 0.19 million rows. With the session's run on 2,000 more
  receipts of distinct items, stamped in the 40 days before the run opened, it keeps 242
  of 494, in all three parts, and reads 1.96 million rows for the same 20 items. A call
  that names 100 other namespaces is still one statement: where they hold 100,000 of an
  organization's 500,000 receipts, it reads those 100,000 rows and none of a namespace
  the call did not name
  (`test_reliance_over_a_hundred_namespaces_reads_only_the_runs_receipts` in
  `tests/integration/test_run_reliance.py`).
- **No hash in the answer.** A receipt written before a row was redacted or labelled
  high-sensitivity keeps that read's hash for the receipt's lifetime, and the hash of a
  short secret names it as well as the value does. The op groups and matches on the hash
  and answers a revision by its versions; a revision the record holds by hash alone is
  answered with no version.
- **No reader in the answer.** The statement selects no reader column.
- **A failed read fails the op.** A partial list would print "not recorded" for a
  receipt that was not read. A run id on a read is client input, so the receipt read is
  the caller's to shape and runs under the caller-shaped ceilings
  (`LOOM_CH_CALLER_SHAPED_*`): one that needs more rows, time or memory answers 422. The
  refusal names what narrows the read: one run id for each run, or, for a run that names
  a session's run, the run's close and a new MCP session; and fewer namespaces first,
  when the call named others. A read past the read deadline
  (`LOOM_CH_TIMEOUT_READ_S`,
  [statement classes](clickhouse.md#statement-classes-deadlines-and-traffic-classes))
  fails the op.

### What the run was served, as it was then

Every answer of `run.reliance` carries a `coverage` block
([coverage](../features/memory/past-time-reads.md#coverage)) and marks each revision
`past_time` when every receipt of it has a non-zero `as_of_ns`: the run read it as
recorded at another time, so it was not necessarily the current revision when the run
read it. One more keyed statement decides whether receipts were being kept when the run
began:

```sql
SELECT 1 AS kept FROM loom.read_receipts
WHERE org = {org:String} AND namespace = {ns:String} AND ts <= {start:DateTime}
LIMIT 1
```

The table's order ends in `ts` after the item, so the stamp prunes nothing there. The
minmax index `ts_minmax_idx` skips every granule whose receipts are all newer than the
run's start, and the read stops at its first row: without the index it takes the stamp
of every receipt the namespace holds in the run's month when none is old enough. The
index is added without a mutation, so a part written before it is read without it until
a merge rewrites the part.

With no receipt stamped at or before the run's start, the coverage lists
`before_retained_history` for the receipts. An answer with no served item, or with an
item in state `not_recorded`, lists `not_recorded`, and a cut answer lists `cut`.
`complete` is true only with no gap, so a run with no receipt never reads as a run that
was served nothing.

- **One request in place of a run.** A call that names `request_id` and no `run_id`
  reads the receipts of that request in the namespace: the same statement with
  `request_id = {req:String}` for the label, no run row, no window and no other
  namespace. A request id is the caller's to choose, so the label also holds the
  condition of a session's reads (`seen` in `server/core/session_sql.py`),
  `namespace IN {admin} OR lowerUTF8(actor) IN {own_subjects}`: every reader's receipts
  of the request where the caller administers the namespace, the caller's own elsewhere.
  Both lists are those [the op that reads a session](#the-op-that-reads-a-session) binds
  (`session_reach`, `session_principals`). Every read under the label holds the
  condition: the one that finds a request whose items the named `keys` leave out, and
  the read of a document's passages. A request whose receipts are all another reader's
  answers a caller who does not administer the namespace `found: false`, with the
  coverage of a request id that left no receipt there. The bloom filter
  `request_id_bloom_idx` prunes the read. The index is added without a mutation, so a
  part written before it is read without it until a merge rewrites the part.
- **`keys` reaches any item.** A call that names up to 200 item keys adds
  `item_key IN {keys:Array(String)}` to the statement, so an item a cut answer left out
  is read by its name.
- **The text is read only when asked.** With `include_content` the op keeps the first
  200 items and reads, for each revision, what the history holds of it: a memory from
  `loom.memory_versions`, a document's passages from `loom.chunks` at the ingestion the
  receipt names (`doc_version`, `chunk_idx`), a skill's body from the skill's rows at
  the revision the receipt names. A call with `include_content` names no other
  namespace.
- **A memory's versions are found by its key.** A receipt names the key and no
  identity, and `loom.memory_versions` is sorted by the identity before the key. The
  table carries a ClickHouse projection, `by_key`, that holds the key columns of each
  part sorted by `(org, namespace, memory_key, agent, user_id, session_id)`. One
  statement names the identities that hold each key from the projection, a range a
  key, and reads their versions from the table's own order, a range an identity and
  key. One more statement reads the versions at or below the ones the receipts name,
  the named ones with their text and the others without, and today's text of the items
  that changed since is one more statement by identity and key. Each statement reads
  the ranges of the run's items, whatever the namespace holds:
  `tests/integration/test_run_as_served_scale.py` holds each statement to twice the
  rows of the index granules that hold the run's items, a bound below the namespace's
  rows when the run's keys lie beside each other in key order, and checks in the query
  log that the read by key is then answered from the projection. The projection names
  identities and serves no version, so an identity it still lists for a key whose rows
  a delete removed adds nothing to the answer. ClickHouse checks the row ceiling of a
  read of a table that carries a projection as the read starts, not while it plans the
  statement: a caller-shaped read of `loom.memory_versions` past its ceiling is refused
  with the same error, on the same count of the rows it would read, after the
  statement read its first block (`tests/integration/test_past_time_sql_twin.py`).
  ClickHouse answers no read of a table from a projection while the table holds a
  patch part, in any partition. No statement leaves one on `loom.memory_versions`: the
  retention restamp writes lightweight updates only to tables whose clause reads the
  stamps, and a namespace's retention does not reach the version history under the
  Postgres authority (`retention_overrides.stamp_targets`); a ClickHouse-only
  deployment runs no restamp.
- **`match` says how the history names a memory revision**, by the first that holds:
  `hash`, a version with the content hash the read held; `version`, the version the
  receipt names, or, when the memory history holds no version there, the namespace's
  shared copy at that version (`loom.shared_versions`), since the receipt of a read of a
  shared copy carries the copy's version; `nearest_version`, the newest version at or
  below it, only when every version of the key at or below it lies under one identity
  tuple and the history never held the version named; `none` otherwise. A receipt names
  the namespace and the key and not the writer, so two writers' rows under one key are
  not told apart by a version the history does not hold, and no text is returned for
  them. The ladder lists the newest 512 versions of a key under each writer, and of its
  shared copy. Below the lowest version of a list that holds more, only `hash` answers:
  a version named there may be one the list left out, so it answers `none` and the
  coverage lists `cut` under memory, never the text of a lower version another list
  holds. A shared copy is read under the guards of a read of shared copies at a past
  time ([search and ask](../features/memory/past-time-reads.md#search-and-ask)): a copy
  demoted since is returned, marked `since: "deleted"`, and `now` gives its current
  version with no text. While an erasure that may reach the shared copies is unfinished,
  a version the history of shared copies holds answers `match: "none"` with an empty
  `now`, never the nearest version of a writer's own row under the key.
- **A served item whose receipts name no revision** (a chunk hit, or an entry whose
  notes disagree, stored with version 0 and no hash) answers one revision with
  `match: "none"` and no `versions`, counted as `not_recorded` under its kind,
  beside its `now`: an answer that returns no text of an item it lists is never
  complete.
- **The removal rules of a read by key at a past time apply**
  ([what a past-time read never returns](../features/memory/past-time-reads.md#what-a-past-time-read-never-returns)).
  A key with no head row now, a head an erasure stamped in place, a row a pending
  erasure may cover and a key past the memory retention window answer `match: "none"`
  with no `served`, as a revision the history never held does; the window alone is
  listed as a gap, `retention_window`. Their `now` is empty too, whatever a read of
  today still returns until the erasure or the window removes the row: `found: true`
  would tell such a key from one that never existed. An item none of whose revisions the
  history holds, under a key one writer holds, is judged the same way: over the key's
  versions, as a read by key of its newest version judges them, with no text read. A
  redacted version is its marker (`redacted_at`, `redaction_reason`, no `value`). A
  value that matches a refusal has `withheld: "refused"`. A key that ever held a `high`
  version has `withheld: "high"` on `served` and on `now`: `memory.get` with `version`
  reads it, checks the role and writes the sensitive-read audit row. The text of a key
  its writer deleted since is returned, marked `since: "deleted"`. A failed fence read
  refuses the call with 503.
- **A document's passages are those of the ingestion the run read.** A passage is
  returned while its ingestion is stored: a chunk an erasure stamped, a document an
  unfinished erasure may cover and a copy withheld from reads are not returned. A
  passage is returned whole, as its ingestion stores it, also when the answer showed a
  cut of it: a `memory.ask` gives the model at most
  `memory_ask_knowledge_passage_max_chars` characters of a passage. A
  document deleted since still returns the passages the run read, marked
  `since: "deleted"`; a read of the whole document is marked `whole_document`, and
  `knowledge.get` with `revision` returns its text. The title and tags are today's.
  An answer keeps 32 passages a document, those of the newest ingestions the run read:
  a revision whose passages all fall past them answers `match: "none"`, and `cut` is
  listed under documents.
- **A skill's body is the revision's**, when the revision is still readable: one a
  `delete` act removed since, or whose files no longer hash to the receipt's hash,
  returns nothing.
- **`now` stands beside it**: whether today's read serves the item, its version, and
  its value when the item changed since.
- **The read writes nothing**: no receipt, no credit and no audit row of its own.

`run.list` with `served_key` (and `served_kind`, `memory` by default) keeps the runs
that hold a receipt of the item in the namespace, at most 1,000 run ids, and carries a
`coverage` block:

```sql
SELECT run_id, max(ts) AS last_served
FROM loom.read_receipts
WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
  AND item_key = {key:String} AND run_id != '-'
GROUP BY run_id
ORDER BY last_served DESC, run_id
LIMIT {lim:UInt32}
```

It reads one range of the primary key. A receipt's stamp is a whole second, so the
runs served in one second are ordered by id, and a cut keeps the same runs on every
read.

### The op that reads an item's revisions

`run.revision_runs` reads the served receipts of one item in a window and answers its
revisions with the reads of each
([what an item's revisions were served to](../features/runs.md#what-an-items-revisions-were-served-to)).
It runs two statements over the item's range of the sort key, both with `READER` and
`SERVED` from `server/memory/store/receipt_reads.py`, and, when a listed revision was
read under a run, a third that joins the item's run labels to the run rows.

The pairs the record holds, most recently served first (`revision_pairs`):

```sql
SELECT version, content_sha256, count() AS receipts, max(ts) AS last_served
FROM loom.read_receipts
WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
  AND item_key = {key:String}
  AND ts >= {since:DateTime} AND ts < {until:DateTime}
  AND consumer NOT IN {inspectors:Array(String)}
GROUP BY version, content_sha256
ORDER BY last_served DESC, version DESC, content_sha256
LIMIT {lim:UInt32}
```

The exact counts of the revisions listed (`revision_counts`), where `{pairs}` holds the
pairs of those revisions and `{revs}` the number of the revision each pair belongs to:

```sql
SELECT rev, count() AS receipts, countIf(run_id = '-') AS unlabelled,
       uniqExactIf(run_id, run_id != '-'
                   AND NOT match(run_id, '^mcp-[0-9a-f]{40}$')) AS runs,
       uniqExactIf(run_id, match(run_id, '^mcp-[0-9a-f]{40}$')) AS session_runs,
       uniqExact(lowerUTF8(if(user_id = '-', actor, user_id))) AS readers,
       min(ts) AS first_served, max(ts) AS last_served
FROM (
    SELECT ts, run_id, user_id, actor,
           {revs:Array(UInt16)}[indexOf({pairs:Array(Tuple(UInt64, String))},
                                        (version, content_sha256))] AS rev
    FROM loom.read_receipts
    WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
      AND item_key = {key:String}
      AND ts >= {since:DateTime} AND ts < {until:DateTime}
      AND consumer NOT IN {inspectors:Array(String)}
      AND (version, content_sha256) IN {pairs:Array(Tuple(UInt64, String))}
)
GROUP BY rev
```

- **Pairs become revisions in the process.** The first statement returns at most 513
  pairs, and `entries_of` (`server/tasks/domain/revision_outcomes.py`) groups them with
  `revisions_of`, the rule `run.reliance` uses: a pair with a hash is the revision of
  that hash; a pair with a version and no hash joins the one revision that lists the
  version, is a revision of its own when none does, and is unrecorded when two or more
  do; a pair with neither is unrecorded. Past 512 pairs the oldest served are left out
  and the total is answered as unknown.
- **The counts are exact and come from the second statement.** A distinct count cannot
  be summed from the first statement's rows: one run or one reader can hold several
  pairs of one revision. The second statement maps each pair to its revision and counts
  distinct labels and readers a revision.
- **Two reads, no snapshot.** A receipt written between the two is counted by the
  second alone, so a revision's `receipts` can exceed the sum the first statement held,
  and a revision whose receipts expired or were erased between the two is left out of
  the answer. Every count of a revision's reads comes from the second statement and
  agrees with the others; `runs` and the counts that sum to it come from the third.
- **Both statements take the item's range of the key.** `(org, namespace, kind,
item_key)` is the key's prefix and `ts` its last column, so the window is a range of the
  key and the month partition prunes by it. The cost grows with the item's receipts in
  the window, not with the namespace's. For an item with 200,000 receipts in the
  window among 2.3 million of its namespace, each statement reads 200,576 rows: the
  granules that hold the item's range
  (`test_an_item_with_200k_receipts_among_two_million_reads_only_its_range` in
  `tests/integration/test_run_revision_runs.py`).
- **The session's own run is told by its form.** A label of the form `mcp-` and 40
  hexadecimal digits (`SESSION_RUN_ID_SQL` in `server/tasks/domain/session_runs.py`) is
  an MCP session's run and counts under `session_runs`; every other label that is not
  `-` counts under `runs`.

The runs of the revisions listed (`run_tally`), where `{nss}` holds the item's namespace
and the namespaces the call named and may read, and `<labelled>` is the inner condition
of the second statement with `run_id != '-' AND NOT match(run_id, '^mcp-[0-9a-f]{40}$')`:

```sql
SELECT rev, count() AS runs,
       countIf(held = 1) AS readable, countIf(held = 0) AS elsewhere,
       countIf(held > 1) AS ambiguous,
       countIf(held = 1 AND grade = 'pass') AS passed,
       countIf(held = 1 AND grade = 'fail') AS failed,
       countIf(held = 1 AND grade NOT IN ('pass', 'fail')) AS ungraded,
       countIf(held = 1 AND run_ns = {ns:String} AND names_key) AS reported,
       countIf(held = 1 AND run_ns = {ns:String} AND NOT names_key) AS retrieved_only,
       countIf(held = 1 AND run_ns != {ns:String}) AS reliance_unknown,
       arrayMap(run -> run.2, groupArraySortedIf({listed:UInt32})(
           (-toInt64(toUnixTimestamp(last_served)), run_id), held = 1)) AS listed
FROM (
    SELECT rev, run_id, max(ts) AS last_served
    FROM (
        SELECT ts, run_id,
               {revs:Array(UInt16)}[indexOf({pairs:Array(Tuple(UInt64, String))},
                                            (version, content_sha256))] AS rev
        FROM loom.read_receipts
        WHERE <labelled>
    )
    GROUP BY rev, run_id
) AS served
LEFT JOIN (
    SELECT run_id, count() AS held, any(namespace) AS run_ns, any(grade) AS grade,
           any(has(memories_used, {key:String})) AS names_key
    FROM loom.agent_runs FINAL
    WHERE org = {org:String} AND namespace IN {nss:Array(String)}
      AND run_id IN (SELECT run_id FROM loom.read_receipts WHERE <labelled>)
    GROUP BY run_id
) AS stored USING (run_id)
GROUP BY rev
```

- **One statement counts every run.** Each label of a revision joins to the run rows
  that hold it: one row is a readable run, none is a run stored elsewhere, erased or
  never opened, and rows of two or more namespaces make the label ambiguous. The counts
  that sum to `runs` come from this statement, `runs` included, so they agree with each
  other; `run_outcomes` (`server/tasks/domain/revision_outcomes.py`) reads the flags and
  the sentences from its row.
- **Run rows are read in the named namespaces only.** The handler checks each name of
  `run_namespaces` as a viewer's read (`readable_namespaces`) before any statement, and
  `{nss}` holds what the check returned. The statement names no other namespace, so a
  run stored elsewhere is one count, the same whether or not its row exists.
- **The named namespaces bound the run rows read.** `(org, namespace, run_id)` is the
  run ledger's key and the statement names no other namespace, so the read takes the
  granules that hold the named namespaces' run rows. A granule is read whole, so in
  each part the granules a range of the key starts and ends in can hold rows of other
  namespaces; named namespaces whose names sort together are one range, and each other
  one is a range of its own. For an item with 2,000 run labels and 100 named namespaces
  whose names sort together, of 2,000 run rows each, beside 2,000,000 run rows of other
  namespaces under the same labels, the statement reads 204,000 rows, the named
  namespaces' run rows and the item's receipts twice, and at most two granules more for
  each part it reads, where a read of the labels across the organization reads more
  than 2,200,000
  (`test_run_rows_over_a_hundred_namespaces_stay_in_the_stated_rows`). The read grows
  with the run rows of the namespaces named, so it runs under the caller-shaped
  ceilings and a refusal asks for fewer run namespaces or a shorter window.
- **The listed runs are read by id.** The statement returns the 50 readable labels of
  each revision that were served most recently, and `runs_by_id`
  (`server/tasks/store/runs.py`) reads their rows in the same namespaces, the ids bound
  a slice at a time. A label whose row is gone, or that a second namespace holds, by
  the time of that read is left out of the list.
- **No hash and no reader in the answer.** The statements group on the hash and count
  readers; the answer carries versions and counts.
- **A failed read fails the op**, and every statement runs under the caller-shaped
  ceilings: an item read more often than they allow in the window answers 422, which
  says to send a shorter window, and run rows past them answer 422, which says to name
  fewer run namespaces or send a shorter window. The op is refused to a narrowed token,
  since its counts cover reads other users made.

### The op that compares two revisions

`run.compare_revisions` compares two revisions of one item by the runs each was served
([comparing two revisions](../features/runs.md#comparing-two-revisions)). It runs the
first two statements above for the two revisions the call names, then one statement
(`run_comparison`) that joins their run labels to the run rows as `run_tally` does and
groups by the set of the two revisions each label was served.

- **A label is in one set.** `groupBitOr` over a label's receipts gives 1 for the
  baseline alone, 2 for the compared revision alone and 3 for both. Set 3 is
  `served_both` and reaches no side.
- **The task set is a condition of the statement.** For each of `agent`, `environment`,
  `model` and `consumer` an empty list takes every row and a listed value is compared
  exactly, so a run that recorded none matches the empty string. A label with one row
  the task set leaves out counts under `outside_task_set`.
- **Every count of a side but its cost comes from the one statement**: the grades, the
  reliance, the runs without a duration, the two `quantilesExact` of the durations
  above 0, and for each field the runs of every value (`sumMap`), of which the answer
  lists the ten most frequent. The values are counted whole, so the listed counts are
  exact and `differs` compares the two sides' sets of values.
- **Python adds what a count needs to be read.** `comparison`
  (`server/tasks/domain/revision_comparison.py`) computes the pass share, its 95% Wilson
  interval (`wilson_interval` in `server/tracker/domain/test_signal.py`, the computation
  behind the tracker's lower bound) and the sentences. The answer has no field that
  ranks the sides.
- **The cost is the tally's.** The statement reads the item's receipts in the window
  twice and the run rows of the namespaces read. For two revisions of 2,000 runs each,
  with 200,000 receipts of the item among 2.3 million of its namespace, 40,000 run rows
  in the namespace read and 200,000 in one the call did not name, it reads about
  441,000 rows and each of the two reads of the record about 201,000
  (`test_two_revisions_of_two_thousand_runs_each_are_all_counted_in_the_stated_rows` in
  `tests/integration/test_run_compare_revisions.py`).
- **A run the caller cannot read is one count.** The run rows are read in the item's
  namespace and the named ones the caller may read, so the answer is the same whether
  or not a row exists elsewhere, and it names no run.
- **A side's cost is one more statement**, made when a side holds a run (`runs_cost`).
  It reads the same run rows, keeps a side's runs that name a session, have ended and
  share no part of their window with another run row read of their namespace and
  session (two window functions over the rows of a session, in start order), and joins
  them to `loom.agent_turn_usage FINAL` on the namespace and the session, a prefix of
  that ledger's key. The runs kept never share a window, so an `ASOF` join gives each
  turn the last run that started at or before it, and the turn counts when it is at or
  before that run's end: no turn is counted under two runs. A run with no turn or with
  an unpriced turn has no row, so its cost is unknown and never 0. The statement names
  the run rows twice, once for the sessions and once for the windows. For 2,000 runs,
  each in its own session of 256 characters, with 100,000 turns of those sessions among
  1.1 million in the ledger, it reads about 112,000 rows
  (`test_cost_over_two_thousand_sessions_of_256_characters_is_read`). The read takes
  those sessions' turns of every month the ledger holds: `turn_at` is not in the
  ledger's key, so ClickHouse applies a bound on it after `FINAL`
  (`defer_partition_pruning_after_final`, on by default) and skips no part for it.
  Past the caller-shaped ceilings it answers 422, which says to send a shorter window
  or a narrower task set. This statement and the one that counts the sides each return
  `groupBitXor` of `sipHash64` of the labels of a side's runs, a value of fixed size
  that is the same in any order. `_cost` (`server/tasks/domain/revision_comparison.py`)
  takes the cost row only when the two values are equal, so a side whose runs differ
  between the two statements has an unknown cost on that call, and no turn of a run that
  entered the side between them reaches its figures.
- **Suite result sets are another plane's read.** For a memory, `sets_for_contents`
  (`server/knowledge/app/suite_results.py`) answers the result-set groups of the key
  under the two stored content hashes to an administrator of the namespace, the role
  `knowledge.suites.results` takes, and nothing to any other caller. The hashes never
  reach the answer.

### The op that reads a session

`session.receipt` reads what one coding session was served, beside what it cost
([one session's receipt](../features/observability/cost-and-usage.md#one-sessions-receipt)).
The handler is `server/insights/app/session_receipt.py`.

- **A label finds rows and opens none.** A client sends its session's id, so anyone can send
  another's. The namespaces that hold rows of the session are found first, org-wide, by its
  receipts, its ledger rows and its runs. Of those the caller keeps the ones it reads that
  are not another person's own place (`session_reach`: a viewer check of each, then
  `others_places`, then an admin check of each left). A check that could not be verified
  counts as a refusal and is named in `degraded` (`identity: session_reach_unverified`).
  Every later statement binds these names and the condition
  `namespace IN {admin} OR lowerUTF8(actor) IN {own_subjects}` (`seen` in
  `server/core/session_sql.py`): all rows where the caller is admin, its own elsewhere.
- **Turns, runs and background rows name no person.** They count only in a namespace the
  caller administers or has a request row or a receipt of its own in. A caller that sends
  another's session on a call of its own so reads, in that namespace, what the session's
  turns and background work add up to and how its client's recalls went: sums that
  `cost.agent_summary`, `cost.summary` and `run.get` give a viewer of the namespace. When
  no namespace is left, the answer is that of a session that does not exist; when a check
  that could not be verified may have left none, the request also counts as the server's
  (`fail_closed.note_answered_unverified`), as a refusal of `row_in_scope` does. So does a
  `session.list` that lists nothing while a check that decides what it lists could not be
  verified: the viewer check of a namespace it asks, and with a namespace named, that
  namespace's admin check, which opens everyone's sessions there. Without a namespace the
  list is the caller's own, so an admin check decides nothing it lists.
- **Two branches find the rows**: `session_id = {sid}`, and `run_id IN {runs}` for the rows
  that name one of the session's runs and not this session, whether they name none or
  another one. They are joined with `UNION ALL`, since an `OR` over two columns uses neither
  bloom index, and the second leaves out the first's rows, so a row counts once in a
  receipt. A call made before its run moved to another session names the session it was made
  in and the run, so it is in the receipts of both.
- **One serving is one memory in one answer.** The statement (`session_servings`) groups by
  namespace, key and request, so a memory two legs of one search noted is one serving, and
  one whose versions `memory.history` lists is one, at the newest of them. It lists the
  first 5,000 in time order.
- **What became of a memory is read now.** `heads_at_keys` reads the heads of the served keys
  inside the caller's label scope, and `since_of` (`server/memory/domain/session_memory.py`)
  compares text hashes: a pin or a verification writes a version and changes no text. A
  receipt with no hash is `current` at the same version and unknown at another. A slice of
  keys with more than 20,000 heads fails the read, since a head left out would read as a
  deleted memory.
- **The session's reports are read from the usage events** of its runs, not from the runs'
  rows, which never name a private note. A serving takes one outcome, the strongest reported
  of `misled`, `used` and `likely_used`, on the newest serving before the report.
- **The private store is not read**, so an answer that carried a mirror's text is in no
  receipt.
- **Reading a session leaves no receipt and no usage event.** `session.receipt` is in
  `NO_RECEIPT` as an inspection.
- **A call about a session is no part of it.** The ledger rows of `session.receipt`,
  `code.session_timeline`, `run.list`, `memory.changes`, `memory.digests`,
  `memory.export_evidence` and `namespace.inventory` name the session looked at or listed by,
  those of `run.get`, `run.reliance`, `decision.pr_block`, `memory.search_trace_log` and
  `conversation.list` the run, and those of `run.grade` and `run.retract_credit` what a later
  verdict is on. The statements leave these ops out (`_LOOKS` in
  `server/insights/store/session_cost.py`): none of them makes an unknown session exist, or
  the session of another person's run the caller's. Every other call that names a session or a
  run is in the session as a call of the caller's own. A search filtered by one is, since its
  embedding is a cost of that session, and so is a memory op that names one in its identity
  tuple. `run.progress` is too, since the session's own client sends it, so a CI job that posts
  its checks on a run has a row of its own in the session.
- **The two halves are read side by side** inside what is left of the op's latency budget, 800 ms
  unless an operator changes it. One that fails leaves the other, unless that one shows the caller
  nothing: the op then answers the error, since only both halves tell that a session is not the
  caller's. The live state of the runs is read beside them; when it cannot be read, `repo` and
  `branch` are empty and `client` is the one the turns name. The whole receipt is cached for 30
  seconds per caller, reach, label scope, session and window; a later page checks the reach again.

`session.list` counts a page's servings with `served_counts`, by the session's id alone.

## Cost

- **On the request's path**, a note is a dictionary write (a row whose stored hash is
  unset is first hashed from the value the read holds), and the reads that note a
  revision select its columns from the rows they already read: `content_sha256` in the
  main fact leg; `version`, `content_sha256` and `redacted_at` in the stack's pinned and
  recent reads; `version` and `redacted_at` in the file read; `version` in the
  governed-definition read. No read is added. While `read_receipts_enabled` is off,
  nothing is noted either.
- **After the answer**, or under a reply budget once the transport has fitted the reply
  (`flush_deferred`), the answer's rows are queued in the process's read batch
  (`server/memory/app/read_batch.py`), which the exposure ledger's rows join. One sender
  per process waits half a second and sends what each table has queued in one insert (a
  waited async insert, [batched inserts](clickhouse.md#batched-inserts)), one table after
  the other. Receipts therefore share one pooled connection with the exposure rows and
  send at most two inserts a second whatever the read rate; the batch grows with the rate
  instead. A receipt can be read about a second after its answer.
- **CPU.** An insert costs the process about two milliseconds whatever it carries, which
  is why the answers of half a second share one. Measured in one process against a local
  ClickHouse with two items an answer, receipts cost 0.5 ms of process CPU a read at 18
  reads a second and 0.2 ms at 200 reads a second.
- **A slow or failing store loses receipts, not reads**, except a read that must commit
  its receipts first ([required receipts](#required-receipts)). The queue holds at most 10,000
  receipts; past that an answer's rows are dropped. The client sends an insert again once
  when its connection drops; an insert that fails after that, or times out, loses its
  batch, which is not queued again: a store that is down gets no backlog, and a batch
  that landed late is not written twice. Dropped rows and failed inserts are counted
  apart, and each is logged at most once a minute with its total since the process
  started ([checking that receipts are written](#checking-that-receipts-are-written)).
  Each table's losses are also counted on `loom.read_batch.dropped_rows`, and its queue
  depth and the wait of its oldest queued row are gauges (`loom.read_batch.queue_depth`,
  `loom.read_batch.queue_age_s`); the `LoomReadAuditBehind` alert reads the receipt
  tables' ([alerts](../operations/alerts.md#loomreadauditbehind)).
- **Storage** is about 40 to 60 bytes a row after merges with the server's default
  compression, up to about 90 where every part is LZ4-compressed. Rows a day are the
  receipted reads a day times the items an answer carries: 100 reads a second with 5
  items each write 43 million rows a day and hold about 8.2 billion rows, 330 to 490 GB
  at 40 to 60 bytes a row, over the default 190 days. Whole monthly parts drop, so the
  table peaks a sixth higher, at about 221 days of rows (9.5 billion rows, 380 to 570
  GB), just before a month's parts drop. The reader indexes add a few bytes a row. The
  private store holds the rows of private answers alone.
- **A list read** writes a row for each entry it lists: up to 1,000 for a `memory.list`
  page and 500 for a `knowledge.list` page. A busy listing loop fills the read batch's
  queue faster than recalls do, and past its bound an answer's rows are dropped as any
  answer's are. A live leg writes one row, and one more for each hit it served.
- **A content read outside memory** writes a row for each item its answer carries and
  reads nothing more: `memory.history` one for each version on its page (at most 500),
  `knowledge.grep` one for each document its lines came from (at most 1,000 lines), and
  a code read one for each unit of code and lesson it serves. A unit's row takes the id
  and body hash its answer already holds; a lesson's row takes the version the lesson
  read selected.

| Setting                        | Default | Effect                                                                                                                                                          |
| ------------------------------ | ------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `read_receipts_enabled`        | on      | Off stops new rows: at once in the process that took the change, within one refresh of the overrides in the others. Stored rows expire by the retention window. |
| `retention_read_receipts_days` | 190     | Days both stores keep a receipt, 90 to 3,650, while the retention pass runs ([retention](#retention)).                                                          |

## Required receipts

`audit_reads_required` makes a read commit its receipts before its reply. At `bots` it
covers a bot's read: a call with a bot behind it, by the bot's own token, by a delegation
token the bot exchanged to read as a person, or by a trusted caller acting for a person on
the bot's behalf (`agents.bot_of`). At `all` it covers every read with a caller's token,
over HTTP and MCP alike. A read without a verified token is never covered: a worker's, the
command line's, or a read on a deployment with authentication off that presents no
bearer. Such a deployment still verifies a bearer it is sent, and covers that read as any
deployment does. At `off`, the default, every
read queues its receipts after the answer as [cost](#cost) describes.

A covered read builds its rows as any read does, then sends them as one waited async
insert under a majority quorum (`receipt_commit.commit_receipts`,
`store.insert_committed`): `async_insert = 1` with `wait_for_async_insert = 1`, the
buffer written `audit_receipt_commit_ms` after its first read joined it
(`async_insert_use_adaptive_busy_timeout = 0`), `insert_quorum = 'auto'`,
`insert_quorum_parallel = 1` and a 5-second `insert_quorum_timeout`. The async-insert
buffer on each ClickHouse server is the group commit. ClickHouse keys a buffer by the
insert's settings, leaving out its `log_comment`, query id and deduplication token, so
the commit sends no setting that differs between callers: no quota key. Every process's
covered reads into the table then share one buffer, and by design the table takes at
most `1000 / audit_receipt_commit_ms` parts a second per server (20 at the default
50 ms), whatever the read rate or the number of Loom processes. The wait is fixed
because ClickHouse's adaptive one writes a part for each insert while they arrive
further apart than its shortest wait. Inserts with other settings go to another buffer,
so the read batch's rows never share a covered read's part. The commit is a statement
of the request: it carries the op's query tag and counts in the request's ledger row.
Under a reply budget the commit runs when the transport has fitted the reply, before it
sends it (`flush_deferred`), so a read cut to its budget commits the rows of the items
it kept and is refused as a direct read is. The ledger row's `latency_ms` counts the
commit's wait on both paths, served or refused.

What acknowledges the commit depends on where the receipt tables live:

| ClickHouse               | A commit returns once                                                          |
| ------------------------ | ------------------------------------------------------------------------------ |
| One server               | the server has written the part: the loss of its disk loses the receipts on it |
| Two self-hosted replicas | both replicas hold the part: while one is down, every covered read is refused  |
| Three or more replicas   | a majority holds the part: one replica down refuses nothing                    |
| Shared storage           | the engine has acknowledged the part, which is its durability                  |

A covered read whose receipts are not committed answers 503 `BACKEND_UNAVAILABLE` with
reason `read_receipts_unavailable` and `retry_after_s` 5, and serves no part of its
answer: no quorum confirmed the insert within its wait, the store refused it, its rows
would bring those of the process waiting on such inserts into the table past 10,000, the
rows could not be built, or not every live replica is known to be able to erase them
yet: one is older, or the process has no recent read of the replica list ([rolling
upgrades](#rolling-upgrades)). The refused read's rows never join the read batch, and
nothing sends them again: a resent read is a new request with receipts of its own. While
fewer replicas are active than the quorum needs, as on two replicas with one stopped,
ClickHouse refuses the insert at once (`TOO_FEW_LIVE_REPLICAS`) and writes nothing. A
replica lost without a clean stop counts as active until its Keeper session lapses, so
the insert waits out its quorum timeout (`UNKNOWN_STATUS_OF_INSERT`). That insert has
already written its part on the replica that took it, and the part replicates later, so
a refused read can still leave receipts for items it never served. Such receipts share their `request_id` with the
request's ledger row, whose `error_code` is `BACKEND_UNAVAILABLE`: read the receipt
tables beside the ledger (`insights.query`) by request id to tell them apart. A
cancelled request cancels its insert; rows already in the server's buffer are still
written, and name a request whose ledger row is an error too.

`read_receipts_enabled = false` does not turn a covered read's receipts off: the read
still commits them, or is refused. Each covered read waits up to
`audit_receipt_commit_ms` in the buffer, plus the part's write and the replicas'
acknowledgement. At the default 50 ms, on replicas that are up, the commit adds at most
100 ms to a covered read's p95 against the same read at `off`.
`tests/integration/test_read_receipts_commit_rate.py` checks this bound and the part
rate's on three replicas: two Loom processes on one of them serve covered reads twice as
fast as the window writes parts, for ten minutes, and the replica writes no more parts a
second than the bound, keeps the table's active parts in a partition below a tenth of
`parts_to_delay_insert`, refuses no read, and stays within the 100 ms.
`loom.read_receipts.commit_wait` (by table) measures the wait, and
`loom.read_receipts.commit_refused` counts refused reads, which the
`LoomReadReceiptsRefused` alert reads
([alerts](../operations/alerts.md#loomreadreceiptsrefused)). A failed commit is logged
at most once a minute for each table (`read receipts not committed to <table>`).

Not every receipted op is covered alike. `memory.history`, `knowledge.grep`,
`live.query`, the code reads, `decision.pr_block`, `run.get`, `memory.timeline`,
`memory.related` and `memory.inspect` are receipted from `RECEIPT_COVERAGE_MIGRATION`
(`374_receipt_coverage_gate.sql`) on, and an older release serves them with no receipt.
While a live process is known to run one, a covered read of those ops queues its
receipts as at `off` while `read_receipts_enabled` is on, and writes none while it is
off; once every live process runs this release it commits them, and with no recent read
of the replica list it commits or is refused as any covered read is (`required_from` on
`records_receipts`, `_required_at_start`). A write that runs the conflict check
(`memory.set`, `memory.pin`, `memory.bulk_set`, `memory.set_from_messages`),
`decision.record`, and a `code.catch_up` that has kept its caller's position
(`remembered: true`) when its receipts are committed, never commits its receipts first:
it queues them as an uncovered read does, and writes none while `read_receipts_enabled`
is off. The write, or the position, has landed by then, and a refusal would not undo it;
a refused catch-up would leave the position past pull requests it never served. A
catch-up keeps its position once its reply may leave (`once_served`): where the
transport holds its receipts for the run record, on release, after it commits them, so a
refusal keeps nothing; under a reply budget, or for a call that continues a cut answer,
on release before the flush that commits them, which then queues them; and where the
transport does not hold them (`run_reads.recording` answers None), at once. Every MCP
call is under a reply budget (`mcp_reply_max_chars`, 48,000 characters by default), so
over MCP the position is kept before the commit. A catch-up that asks with `remember`
and keeps nothing (`remembered: false`) commits as a covered read does. It moved
nothing, except a `write_failed` answer whose insert landed and lost only its
acknowledgement, which may have moved the position in any of the three cases. Such an
answer still commits its receipts first: treating it as written would queue a covered
read's receipts when the position may not have moved. In the last two cases, where the
position is kept before the commit, a refused commit then answers 503 with the position
moved, and the caller lists the same pull requests again with `since` set to a date or a
commit. A write's dry run (`dry_run` on `memory.set` and `memory.pin`) writes nothing,
and commits them as a covered read does.

A value other than `off` is refused at save with 409 `PRECONDITION_FAILED`, reason
`fleet_not_ready`, until every live process runs the release that commits receipts
(`RECEIPT_COMMIT_MIGRATION`, `340_receipt_commit_gate.sql`; [rolling
upgrades](rolling-upgrades.md#the-rules), rule 639): an older build ignores the setting
and serves the reads it covers with their receipts queued after the answer, and cannot
be made to commit them. A value set in a process's environment, or a rollback to
an older build, escapes that check, so Deployment settings and `loom doctor`
(`settings_notices`) name a value other than `off` in force while the fleet is not known
to run that release. On two self-hosted replicas, a change to `bots` or `all` answers a
warning, and Deployment settings and `loom doctor` show it while the value holds
(`setting_notices`), each naming how many of the receipt table's replicas are active when
it was read: add a third replica in a third zone, or use shared storage, to keep serving
through one replica's loss. A layout that cannot be read, or notices Deployment settings
cannot read within `readiness_check_timeout_s`, give a notice that says so
(`advice_unavailable`), never none.

```bash
loom settings set audit_reads_required bots
```

| Setting                   | Default | Effect                                                                                                                         |
| ------------------------- | ------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `audit_reads_required`    | off     | `bots` or `all`: the reads covered commit their receipts before the reply, and are refused when they cannot.                   |
| `audit_receipt_commit_ms` | 50      | Milliseconds, 10 to 500, a covered read's receipts wait in ClickHouse's async-insert buffer before the shared part is written. |

## Retention

Both stores keep a receipt for `retention_read_receipts_days` (LIVE, default 190, 90 to
3,650) after `ts`, for every namespace: a namespace's or an org's `retention_days` does
not reach them, so a receipt outlives the rows it names as the record of what a read
served. Six calendar months are at most 184 days, so by default every receipt is kept
for at least six months. The floor of 90 is the longest window a copy rule's `served_to`
counts receipts over ([copy rules](copy-rules.md#conditions)), so no such window
outlives them. The retention pass (`server/storage/retention_overrides.py`) puts
`ts + INTERVAL N DAY DELETE` on both tables, and the tables drop whole monthly parts
(`ttl_only_drop_parts`), so a receipt stays up to about N + 31 days. A lowered N reaches
receipts written before at the `retention_recalc` worker's next pass. A raised N reaches
a part written before only at its next merge or a manual `MATERIALIZE TTL`: until then
the part keeps the expiry it recorded and is dropped at it. A catch-up position is read
inside the same window ([catch-up cursors](#catch-up-cursors)).

The window applies only while `retention_reconcile_enabled` is on: neither table has a
TTL of its own, so with the retention pass off no receipt expires and both stores grow
until it is turned back on, when its next pass puts the window on both tables.

```bash
loom settings set retention_read_receipts_days 365
```

## Checking that receipts are written

```sql
SELECT operation, count() AS receipts, max(ts) AS latest
FROM loom.read_receipts
WHERE org = {org:String} AND ts >= now() - INTERVAL 10 MINUTE
GROUP BY operation
```

When reads answer and this returns nothing, the server log says why:

| Log line                                                              | Meaning                                                                                                                                                                                                                                             |
| --------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `read receipts not written: a live replica is older than migration …` | A replica of an older build still serves. The line carries the answers not recorded since the process started, or says the read was refused for a read `audit_reads_required` covers.                                                               |
| `read receipts not written: no recent read of the replica list`       | The process's heartbeat has no recent read of the list of live replicas. The line carries the answers not recorded since the process started, or says the read was refused for a read `audit_reads_required` covers.                                |
| `loom.read_receipts rows dropped past the queue bound`                | The store is slower than the reads. The line carries the rows dropped since the process started. `loom.read_receipts_private` has a line of its own.                                                                                                |
| `loom.read_receipts insert failed`                                    | An insert failed. The line carries the inserts failed since the process started, the rows this insert lost and the error. `loom.read_receipts_private` has a line of its own.                                                                       |
| `read-receipt note failed`                                            | A note raised. The read answered, and that revision was not noted.                                                                                                                                                                                  |
| `read receipts of <handler> not recorded`                             | Building or queueing one answer's receipts raised. The read answered, and that answer has none. The line names the handler function of the answer it is written for, and carries the answers lost this way since the process started and the error. |

While its cause lasts, each of these is written at most once a minute in each server
process: a `not written` line (the two share the minute), the queue-bound line, the
failed-insert line and the `not recorded` line, whose minute every handler shares. Each
carries its total since the process started, so two lines of one kind subtract to the
loss between them. The `note failed` line alone is written each time. No line says that
receipts are written again: rows from the statement above are the sign.

The heartbeat's statements take a connection slot of their own beside the request pool
([the client's gates](clickhouse.md#statement-classes-deadlines-and-traffic-classes)), so
read load that fills the pool does not stop receipts. The `no recent read` line means
that no beat of the process has read the list of live replicas for three heartbeat
intervals (30 s by default). A beat writes the process's row before it reads the list,
so a failed write leaves the list unread. When the line repeats while reads answer, the
`instance heartbeat failed` log line names the error.

No line in the last few minutes and no rows: `read_receipts_enabled` is off, or the
answers are private and their rows are in `loom.read_receipts_private`.

## Erasure

A namespace erasure and a user erasure each take both stores in one `read_receipts.delete`
step over `RECEIPT_TABLES` (`server/insights/domain/audit_chain.py`), and each store has a
census row in each scope. A person erasure takes its receipts in `speaker.receipts`
([a person erasure](#a-person-erasure)). The purge of a rolling source whose credential
was revoked deletes the receipts of the source's copies by their addresses and those that
name the source, and once the release of a hold that kept a copy removes it, the purge's
next pass deletes the copy's receipts
([revocation of a rolling source](source-governance.md#revocation-of-a-rolling-source)).
A recalled document's receipt names no source, so for a copy in a mirror they also delete
the recalled documents' receipts at the address the copy is answered under in the source's
namespace, except where the namespace holds a document of its own at that address: such a
receipt cannot say which of the two it read, and it is kept. Every receipt delete writes
the audit chain's markers first, `erased` for an erasure and `revoked` for the purge
([the audit chain](#the-audit-chain)). A user erasure:

```mermaid
flowchart LR
    A["erasure recorded"] --> B["step: delete every<br/>receipt of the reader"]
    B --> C["census: count the reader's receipts stamped up to<br/>the second the erasure was recorded in"]
    R["the user's reads<br/>after that second"] -.->|"new receipts,<br/>not counted"| C
```

- A namespace erasure deletes the receipts filed under the namespace: the receipts of
  its items, whoever read them. Receipts of reads its agents made of other namespaces'
  items are filed under those namespaces and stay.
- A user erasure deletes the receipts that name the user: as the end user the read ran
  as (`user_id`), the token's subject (`actor`), the person the read was made for
  (`person`) or a member of its audience (`user:<spelling>` in `audience`), under any
  spelling the directory ties to the user, all compared lower-cased
  (`RECEIPT_READER` in `server/erasure/store/predicates.py`). Each term compares a
  lower-cased column with `IN`, which the `*_lc_bloom_idx` indexes serve. An unmapped
  person is erased as the user `unmapped:<id>`. It fails closed when the directory cannot
  be read.
- A receipt filed under a token's subject with user `-`
  ([a read scope that does not resolve](#a-read-scope-that-does-not-resolve)) names no
  end user and holds none of a user's content, so the erasure of an end user served
  through that token neither deletes nor counts it. It leaves with the erasure of its
  namespace, with a user erasure of the token's subject, or when it expires with the
  table. A receipt that names the user is deleted.
- The user step deletes every receipt of the reader it finds. The census counts the
  reader's receipts stamped up to the second the erasure was recorded in
  (`RECEIPT_READER_UP_TO`, `recorded_scope` in `server/erasure/store/mutations.py`). A
  user who keeps reading after asking to be erased writes new receipts; those stamped
  after that second are later activity, not what the erasure was asked to delete, so
  they do not fail it. They expire with the table, or leave with the user's next
  erasure. A read the user makes later in that second is counted only when its receipt
  lands after the step; the erasure then fails once and completes when run again.
- A receipt's stamp is the clock of the replica that answered the read, and the recorded
  second is the clock of the replica that recorded the erasure; the census compares the
  two with no margin. A read answered before the erasure by a replica whose clock runs
  ahead of the recorder's can be stamped after that second, and is then treated as later
  activity: the step deletes its receipt when it has landed, and the census does not
  count one that lands after the step.
- A receipt of another reader that names a row the user wrote keeps the key, version and
  hash until the retention window ends, as the exposure ledger keeps the key. The hash
  still matches the erased text, so someone who reads the table and guesses the text can
  confirm the guess. No hash is stored for a row that was labelled high-sensitivity when
  it was read. A row labelled after a read keeps that read's hash until the retention
  window ends.
- Both steps delete with a lightweight `DELETE FROM` in every mode
  (`LIGHTWEIGHT_PURGE_TABLES` in `server/erasure/store/mutations.py`). A namespace's or a
  reader's rows sit in every monthly part, so an `ALTER TABLE … DELETE` would rewrite the
  whole table for one erasure. The rows leave every read at once; their bytes leave at
  the part's next merge, when the compaction pass applies the mask, or with the part.
- A user erasure reads the reader columns of the org's receipts in both stores, which
  the sort keys do not narrow to one reader and the reader indexes narrow to the
  granules that may hold them: for the step's count, for its delete when the count is
  not zero, and for the census count. The step's count and a user census's counts run
  under the DDL deadline
  ([statement deadlines](clickhouse.md#statement-classes-deadlines-and-traffic-classes)):
  `LOOM_CH_TIMEOUT_DDL_S`, 300 s by default, and the read deadline when that is 0. The
  two counts of this table cost about one to three core-minutes per billion receipts of
  the org; the delete waits up to `LOOM_ERASURE_MUTATION_WAIT_S`. When a user erasure
  fails with `BACKEND_TIMEOUT` at `read_receipts.delete` or at `verify.residue`, raise
  `LOOM_CH_TIMEOUT_DDL_S` (a restart; a deployment that set it to 0 sets a positive
  value, since the counts otherwise stop at the read deadline, `LOOM_CH_TIMEOUT_READ_S`)
  and resume the erasure
  ([abandoned sagas](../features/memory/retention-and-erasure.md#abandoned-sagas)).

A receipt is written within about half a second of its answer, and later when its
process stalls or the store is slow. One stamped up to the second a user's erasure was
recorded in that lands between the step and the census is counted: the erasure fails
with `loom.read_receipts` in its `residue` and completes when run again. One that lands
after an erasure's census is neither deleted nor counted by the erasure, in either scope
and whenever its read answered: the erasure reports `completed` with no residue. That
row holds identifiers and a hash, and stays until a re-verify run deletes it, the next
erasure of the same scope, or the retention window.

`loom erasure-re-verify --completed-since <ISO timestamp>` counts such rows for each
completed erasure whose census ran at or after that time, and exits 1 while any are
left. With `--resume` it deletes them through `read_receipts.delete`, the erasure's own
step, run with the bound its count has
([maintenance](../operations/maintenance.md#erasure)):

- A user erasure: the reader's receipts stamped up to the second the erasure was
  recorded in, the census's predicate (`RECEIPT_READER_UP_TO`). The spellings are those
  the directory ties to the user when the command runs: a spelling it has dropped since
  the erasure is not matched, and an account it has tied to the user since has its
  receipts stamped up to that second deleted as the user's. When the directory cannot
  be read, the command counts and deletes nothing for that erasure and exits 1. The
  count reads `user_id`, `actor`, `person` and `audience` of every receipt of the org in
  both stores under the DDL deadline, once for each erasure re-verified; with
  `--resume`, when the count is not zero, the step's delete and a recount read them
  again. `--org` and `--id` narrow a run.
- A namespace erasure: the receipts filed under the erased namespaces and stamped before
  the second the census finished in (`RECEIPT_NS_BEFORE`). A receipt stamped in that
  second or later stays: the namespace may hold other items by then. A read answered
  while the census ran is stamped before that second; it served an item written to the
  namespace after the erasure's steps, and its receipt is deleted too.

What a run does not reach:

- Nothing schedules the command. A receipt that lands after a run is found by the next
  one.
- The ledger lists an erasure for 89 days after its request; the stores keep a row
  `retention_read_receipts_days`, 190 by default. An erasure that a restore replayed
  (`loom reconcile`) records no census time and is not listed.
- A read that began before the erasure and answered after the bound is stamped after it,
  and its receipt stays.
- Each bound compares a receipt's stamp, the clock of the replica that answered the
  read, with the clock of the process that recorded the erasure or ran its census, with
  no margin. A receipt stamped by a clock that runs ahead can fall after the bound and
  stay; one stamped by a clock that runs behind can fall before it and be deleted.

### A person erasure

A person erasure (a `speaker` scope) names the person by addresses, chat member ids and
transcript names, stored as hashes. Its `speaker.receipts` step, before
`speaker.purge_versions`, takes the receipts that name the person by an identifier that
is no Loom user id, as the person read for or in the audience, and name no Loom user id
in any role (`SPEAKER_RECEIPT_SQL` in `server/erasure/store/predicates.py`). A receipt
names the person read for in `person`, in `user_id` (the end user the read ran as, as
the call's ledger row names them), or in `actor`, the subject of a call a trusted
caller made acting for them. The step scrubs the matching op ledger rows of both streams
as a user erasure scrubs them, with the person's spend rollup rows. A ledger row names
the person read for in `user_id` (the end user a call named, or the unmapped person), in
`subject` (the person a trusted caller acted for, on the request's row and on a row
deferred from it such as a consistency verdict, which records no `impersonated_by`) or in
`audience` (`SPEAKER_EVENT_SQL`); the scrub rewrites each of those columns that names the
person and leaves the trusted caller's and a bot's:

- **Where.** The scope's namespaces and every mirror they have had, a deleted one
  included: a private receipt of a mirrored item is filed under the mirror's name.
- **Which spellings.** The step reads the unmapped ids and addresses the receipts
  (`person`, `user_id`, `actor`, `audience`), the ledger rows (`user_id`, `subject`,
  `audience`) and the spend rollup rows (`user_id`) of those namespaces name people by,
  and keeps those whose hash the scope holds: `unmapped:<id>` for one of the person's
  chat member ids or addresses, and each of the person's addresses. The statement hashes
  each value, so the namespaces' other users do not come back; a value with a character
  outside printable ASCII does, and the step folds and hashes it itself. A person found
  only by a transcript name has no spelling, and the step sends nothing.
- **Not a Loom principal.** An address that names a Loom principal is dropped, and its rows
  stay for a user erasure: an account whose login handle it is (verified or not, active or
  not), an account whose verified contact email it is, a grant written under it (revoked
  included), or a `request` row of the op ledger whose subject it is with no
  `impersonated_by`, the trace an operator-minted user token leaves
  (`aliases.held_by_loom_principal`). Under the Postgres authority the grants, the accounts
  and their links are read from their Postgres heads, which hold every grant written and
  every link made or dropped since the copy, and a non-ASCII capital folds there as it does
  in ClickHouse. Until the grants' and the links' copies have passed the check cannot be
  read. The check runs once per address in a run of the saga, before any statement, and the
  run's census reuses the answers; a census in a run that did not run the step (a resume
  past it, the census after a failed step, or `loom erasure-re-verify`) checks each address
  again. When it cannot be read the step fails with nothing sent and the saga runs it again.
- **What stays.** A row that also names a Loom user id (another `actor`, `user_id` or
  `person`, or another `user:` audience entry; in the ledger another `subject`, `user_id`
  or `user:` audience) stays: a user erasure or the retention window takes it. An
  unmapped person's row skips its `actor` (in the ledger its `subject`): the header is
  honoured only from a trusted caller acting as itself, whose subject is a deployment
  integration, never a Loom user. Since an address that called as itself is a Loom
  principal's and never a spelling, a receipt's `actor` or a ledger `subject` that is a
  spelling is always the person a trusted caller acted for. The newest-call row of such
  an address (`loom.subject_last_seen`, filled from the ledger's `subject`) stays too, and
  no census key counts it: it is one row per org and subject with no namespace, so an
  erasure scoped to namespaces cannot tell whether the calls it records were made in
  them. It holds the address and the time of the newest call, no content.
- **The census** counts the same rows in both stores, the ledger streams and the spend
  rollup over the same spellings and namespaces, stamped up to the second the erasure was
  recorded in: a rollup row by the ingest time its fold reached. A ledger row's count is
  reported as `events:<table>`, which reopens the step. The step scrubs the ledger before
  it deletes the spend rollup rows, so a rerun after that delete failed still finds the
  spelling in the rows it left.
- **Later reads.** Reads served for the person after that second keep adding rows: a
  trusted caller that still answers them with `X-Loom-Unmapped-Person`, a bot that names
  their address as its end user, or a call acting for them. Those are not what the
  erasure was asked to delete, so the census does not count them and they do not fail
  it. The step deletes and scrubs the ones that have landed when it runs; the rest
  expire with the tables or leave with the person's next erasure.

Where Loom holds no record of a principal, the check answers false and the person's
erasure deletes the receipts naming that address: a user token's subject with no grant
and no account row whose own last request has aged out of a ledger kept shorter than the
receipts, or that has made no request yet. An operator who mints user tokens writes a
grant under the address, of any status, so it counts.

## The audit chain

Each checkpoint of the audit chain also seals the window's receipts, both stores, so a
receipt removed, altered or moved across windows after its window closed is a break
([audit](../features/observability/audit.md#the-receipt-stream)):

- **The record hash** (`RECEIPT_HASH_SQL` in `server/insights/domain/audit_chain.py`,
  `receipt_hash` its mirror) is a SHA-256 over every column both stores hold
  (`RECEIPT_COLUMNS`), each value's text after its column's name and its byte length so no
  value can move a field boundary: `ts` as Unix seconds, never in the server's time zone,
  each audience entry length-prefixed too, a number in decimal. A value holding its type's
  zero (`''`, `0`, an empty list, the zero UUID) is left out. `receipt_id` is a random
  UUID, and a row an older build inserted gets its deterministic default over columns that
  include the request id and token id, so a hash cannot be used to test a guessed reader
  or item.
- **A new receipt column** joins both stores and `RECEIPT_COLUMNS` with its type's zero
  value as its default: the receipts stored before it hold that value, which the hash
  leaves out, so every sealed window recounts as sealed (`tests/unit/test_audit_chain.py`
  holds the other columns to the defaults they have). A build that does not list the
  column hashes a row holding another value without it, so no row is written with one
  until every live process lists it.
- **The seal** (`audit_markers.receipt_seal`) is, per hash bucket (the hash's first hex
  digit), the number and a SHA-256 over the sorted distinct hashes of the window's
  receipts in both stores together with the window's `erased` and `revoked` markers; the
  window's digest is a SHA-256 over the 16 bucket digests. One grouped statement digests
  up to 2,000,000 records (some 555 MiB of hashes in memory); a window is read one bucket
  at a time when the seal before it held more, when there is none to go by, or when its
  read in one statement failed. The recount (`audit_markers.receipt_stats_many`) gives
  each recounted window the seal's figures, in one statement per run of contiguous
  windows whose sealed counts fit that bound, so a pass hashes each record once. Each
  bucket row also carries the reasons of its markers, from which a verified window names
  its lawful removals.
- **The receipt chain** (`audit_chain.receipts_chain`) is a SHA-256 over a window's
  receipt seal and the newest receipt chain before it, stored with the checkpoint and
  signed in its note, so a later note vouches for every earlier receipt seal as
  `checkpoint_hash` does for the audit fields: a seal blanked or rewritten breaks a link
  (`chain (receipts)`).
- **What they read.** Neither statement names an org: each prunes by the monthly
  partition, by each part's `ts` range and, in the ordinary table, by `ts_minmax_idx`, with
  the `ts` bounds in PREWHERE. The window just closed lies in the newest, small parts, so a
  seal reads little. Once merges have joined a month's parts, the table's key scatters
  every window over the month, and each statement reads that month's receipts
  (`tests/unit/test_audit_receipt_stats.py` measures it on a merged month). A verifier
  pass recounts the newest four runs (`RECOUNT_MAX_RUNS`) of the last
  `audit_checkpoint_verify_windows` windows, one statement each, or 16 for a run of one
  window sealed past 2,000,000 receipts, so its recount reads the month at most four
  times while no window holds more, and 64 times at most. Its seal reads it once per
  window sealed, 16 times for a window read by bucket: the steady state seals the window
  just closed, but a pass that catches up seals up to
  `audit_checkpoint_max_seal_per_pass` windows.
- **Markers before every delete.** Every receipt delete first writes one marker per
  receipt it removes into `loom.audit_removal_markers`, with the delete's own predicate
  and parameters (`removal_markers.mark` in `server/erasure/store/removal_markers.py`): a
  namespace's, a user's and a person's (`speaker.receipts`) delete an `erased` marker
  under the erasure's id, an org's deletion an `erased` marker with an empty removal id,
  the revocation purge's deletes by address and by source a `revoked` marker under
  `<source id>@<learned_at>`. The memory store's receipt deletes take the marker writer
  as a required argument and run it before each store's statement; the purge hands them
  `receipt_markers.revoked` from `server/erasure/app/receipt_markers.py`. An erasure step
  writes them between its count and its delete, only when the count finds a receipt, so a
  bounded re-verify that finds none reads nothing more. A read counts the scope's
  receipts by hour, and the markers are written a slice of consecutive hours at a time,
  each holding at most 2,000,000 receipts (`MARK_SLICE_MAX`), an hour holding more a
  slice of its own: the first slice starts at the receipt stream's start and the last
  runs to the time its first insert begins. Each slice is one quorum insert and its
  check, each under the delete's deadline class, so marking a large scope is bounded by
  its largest hour, and each statement reads the scope's receipts of the months its slice
  touches; the predicates compare lower-cased columns with `IN`, so the marker's select
  uses the same `_lc` indexes as the delete. Each insert goes without a deduplication
  token: a token names each block by its index, so a retry after a cut attempt would drop
  as many of its own blocks, whatever rows they hold, while without one the retry writes
  every marker again and the recount's distinct set absorbs the duplicates. After each
  insert a read counts the slice's receipts in the scope whose hash no `erased` or
  `revoked` marker of the slice's hours holds. It reads the tables, not the insert's rows
  written, which cannot show a receipt the insert missed, and only the markers of the
  scope's receipts, keyed by each hash's first 128 bits, so the sets it holds grow with
  the slice, not with what other removals marked in its hours. A receipt stamped after the
  last slice lies in a window no seal holds yet (a window is sealed
  `audit_checkpoint_grace_seconds` after it closes), and the delete may take it unmarked,
  so a reader still active cannot keep the step from finishing. The read is sequentially
  consistent: on SharedMergeTree and a single server it sees the insert it follows, while
  a self-hosted ReplicatedMergeTree replica may not have fetched the markers yet
  ([read-your-writes](clickhouse.md#read-your-writes)). So a slice's insert and check run
  up to three times, a second and then two seconds apart. A later insert writes only the
  receipts whose markers it does not find, so it marks a receipt an async insert landed
  after the insert before it without writing the slice's markers again, and its check
  finds the markers on such a replica. A failed insert, a count above zero after the
  slice's last run, or a ledger that names no start for the receipt stream fails the
  step, or the purge's pass, before the delete. Only receipts from the receipt stream's
  start (migration 355's apply time, bound as a value) are marked. The verifier deletes a
  marker once the `expired` marker covers its window; its TTL, two days past the longest
  retention `retention_read_receipts_days` accepts, is the outer bound, so the `expired`
  marker covers its window first whatever the retention is later raised to.

## Rolling upgrades

An older build's erasure saga has no step for `loom.read_receipts_private`, and its user
step matches neither `person` nor `audience`, so no receipt enters the process's receipt
queue while such a replica serves: an answer's receipt enters it only when every live
replica's schema is at the migration of the private store and the reader columns or later
(`MIGRATION_V2` in `server/memory/store/read_receipts.py`, `every_live_replica_at` in
`server/core/instances.py`). A catch-up position waits on the same gate. A person erasure
is refused with 503 `OVERLOADED`, reason `rollout_incomplete`, until every live replica
of every deployment runs that migration: an older build resuming the saga would skip
`speaker.receipts`, and its census would pass with the receipts left. `audit.reads` is
refused the same way, with a 30-second retry, before it reads anything: an older build
writes its receipts without the reader columns, and a mirror leg's into the ordinary
table. An older build answers the op as unknown. `receipt_reads_wait_for_the_fleet` in
the mixed-version gate checks both answers. A receipt already
in the process's receipt queue stays there until the process's sender writes it. The gate
also closes while the process has no recent read of the list of live replicas: with none,
it cannot tell that no older replica serves. The process's heartbeat reads the list on a
connection slot of its own beside the request pool
([the client's gates](clickhouse.md#statement-classes-deadlines-and-traffic-classes)), so
read load that fills the pool does not close the gate. It closes when no beat has read
the list for three heartbeat intervals (30 s by default): a beat writes the process's
row before it reads the list, so a failed write leaves the list unread. Answers given
while the gate is closed get no receipt. The process logs which of the two causes closed
the gate, at most once a minute, with the answers not recorded since it started. That
line and its total are the sign
([checking that receipts are written](#checking-that-receipts-are-written)).

An older build writes its receipts without the reader, source and leg columns; their
defaults fill the row, and `receipt_id` reads as a hash of the row's identity columns,
the same at each read. Its receipts land in the ordinary table: it writes no private
receipt and none for a private answer. The next migration
(`277_read_receipts_remove_ttl.sql`) removes the ordinary table's fixed TTL, and the
retention pass of this build's lease holder puts the window on both tables.
An older build's pass manages neither: while it holds the workers lease the ordinary
table may have no TTL, and after a rollback the last TTL this build set stays.

Before a rollback to an older build, the operator turns `read_receipts_enabled` and
`audit_reads_required` off for the deployment (`loom settings set read_receipts_enabled
false`, `loom settings set audit_reads_required off`): a read `audit_reads_required`
covers commits its receipts whatever `read_receipts_enabled` says, and once a replica
of the older build is live, this build refuses every covered read, since that replica
cannot erase them. The operator then runs
`TRUNCATE TABLE loom.read_receipts SETTINGS max_table_size_to_drop = 0` and the same for
`loom.read_receipts_private`, and runs both again for what this build wrote in
between: a process leaves the list of live replicas
before its shutdown drain sends the receipts still in its receipt queue. The second
truncate waits until every process of this build has exited and the send bound has
passed since the last one exited (`send_bound_s` in `server/core/rmt_carry.py`, 80 s by
default). A receipt insert is not guarded and is a waited async insert, whose rows stay
in ClickHouse's async insert queue when its query ends early, so elapsed time alone does
not settle it: the operator also confirms that on every ClickHouse replica neither
`system.processes` nor `system.asynchronous_inserts` shows an insert into the table.
Without the setting, ClickHouse refuses to truncate a table above its
`max_table_size_to_drop`, 50 GB by default. Once this build serves alone again,
`loom settings reset read_receipts_enabled` turns receipts back on, and
`audit_reads_required` is set back to the value it had (`loom settings history
audit_reads_required` lists it) ([upgrades](../operations/upgrades.md#rollback)).

The run a row names differs by build too
([rolling upgrades](rolling-upgrades.md#the-rules), rule 76). Over MCP, an older build
labels no `knowledge.get`, `memory.get_by_id`, `memory.for_file` or `procedure.match`
with the session's run, and a run opened through it names no session run. It stores a
`metadata.session_run` a client sends, lets `run.complete` overwrite the stored one,
drops the server's on a begin sent again, and its truncation marker drops the key. No
gate holds the rollout for this: a run opened through an older replica is read by its
own id alone. A build without the published reads of a skill writes no receipt for a
`skill.get` (rule 93).

An older build writes its receipts without `consumer` (rule 120). The column's default
fills the row, so it reads as naming no consumer, and a look the older build served
counts as a served read until the receipt expires or is erased. The older build never
reads the column, no gate holds the rollout, and a rollback leaves the column in place
with nothing to undo. A process of this build that writes before the column's migration
ran keeps its receipts: the insert leaves out a column the table did not have when the
process first wrote to it, and those rows read as naming no consumer too. The process
reads the table's columns once, so after the migration it still stores no consumer until
it restarts or a failed insert makes it read them again.

An older build writes no receipt for a document read under a read scope that does not
resolve, and logs each such answer (rule 159). While both builds serve, such a
read has a receipt or none by the replica that answered it, and a missing receipt means
"not recorded". The older build reads and erases the rows this build wrote as any
receipt, no gate holds the rollout, and a rollback has nothing to undo.

An older build inserts a receipt without `as_of_ns` (rule 180), so a read about a past
time it serves leaves an unmarked receipt and `past_time` reads false for it. Through an
older replica `run.reliance` ignores `include_content` and `keys`, names them in
`ignored_args` and answers with no `coverage`; it refuses `request_id` without `run_id`
with 422; and `run.list` ignores `served_key` and answers the unfiltered page.
The Python client, `loom history run` and the dashboard treat an answer without
`coverage` as not answered when they sent one of those fields; a caller of another
client checks `coverage` itself. No gate holds the rollout, and after a rollback the column stays and
reads as 0.

An older build writes no receipt for a document passage that a `context.pack`, a
`memory.stack`, a `memory.ask` or a `memory.brief` shows (rule 181). It writes the
answer's memory rows, so a run it served lists no document from those four reads, and
nothing is written for them later. Both builds read and erase the rows this build
writes: a passage row has the columns of any receipt, and the older build names none it
does not know (rule 180). No gate holds the rollout, and a rollback has
nothing to undo.

An older build writes no receipt for a list read, a source's copy or a live leg, drops a
note made under private work, and over MCP labels no `knowledge.list` with the session's
run (rule 524). While both builds serve, such a read has receipts or none by the replica
that answered it, and a missing receipt means "not recorded". The rows have the columns
of any receipt, and both builds erase them by namespace and by reader. An older build's
`run.reliance` lists every kind under a run's label, so through an older replica a run
that listed a namespace also lists each entry, under its kind. No gate holds the
rollout, and a rollback has nothing to undo.

An older build writes no receipt for `memory.history`, `knowledge.grep`, `live.query`, a
code read, `decision.pr_block`, `run.get`, `memory.timeline`, `memory.related`,
`memory.inspect`, a write's `peers` or `decision.record`'s resting documents, and over
MCP labels none of `knowledge.grep`, `live.query`, `memory.inspect`, `run.get` and the
code reads with the session's run, so a session of code reads alone begins no run there
(rule 734). While both builds serve, such a read has receipts or none by the replica
that answered it, and a missing receipt means "not recorded". A `code_unit` row has the
columns of any receipt, so both builds erase it by namespace and by reader, and neither
build's `run.reliance` lists it. Under `audit_reads_required` those ops queue their
receipts until no older process is live while `read_receipts_enabled` is on, and write
none while it is off ([required receipts](#required-receipts)). No gate holds the
rollout, and a rollback has nothing to undo.

An older build files the receipt of an op run whole under private work under `-` for
each of the agent, user and session that the request named to the transport alone
(rule 615). While both builds serve, such a receipt names its reader or not by the
replica that answered it. Both builds erase the rows by namespace and by reader, and a
rollback has nothing to undo.

An older build's `run.reliance` reads the run's own id alone (rule 89). While both
builds serve, the answer for a run that names a session's run holds the session's reads
when this build serves the call and lacks them when an older replica does, and a
reported key the session read then reads `not_recorded`. The dashboard's line under the
list comes from the run's row, not from the answer, so it shows on either. Nothing is
stored, and no gate holds the rollout.

An older build's `run.reliance` has no `namespaces` (rule 134). Through an older
replica a call that names other namespaces is answered for the run's namespace alone,
with `namespaces` in `ignored_args` and no `namespace` on an item, and the dashboard
then says that other namespaces were not read. An older build has no
`run.revision_runs`: the call answers 404 there until every replica runs this build.

An older build also takes the caller of the session's run from every argument a call
names, where this build reads the keys the op's input declares (rule 78). Through an
older replica, a read that names a `user_id`, `session_id` or `read_scope` its op has no
field for is filed under `-` when that key resolves no read scope, a `knowledge.get`
that names the session of an `own_session` token begins a run, and the op ledger row of
a request that names a `run_id` its op has no field for names that run while its
receipts name the run bound to the request. No gate holds the rollout for this either,
and the rows an older build wrote stay as they are.

The ordinary table refuses a derived shadow's name as it refuses a mirror's and a code
store's (rule 678). The build before this one already picks an answer's store by the
namespaces of its items and sends one that carries such an item to the private store.
Its catch-up position is filed under the code namespace the request reads, which the
gate refuses when the name is reserved, and an erasure writes no receipt. So none of its
inserts meets the check, and no gate holds the rollout. ClickHouse checks the constraint
on an insert only, so the rows already stored stay, and a rollback keeps it.

## Invariants

- A receipt's revision is one a read of that request held. It is never looked up
  afterwards and never inferred from the item's latest value or from another row under
  the same key.
- A receipt holds no content, no prompt and no query text.
- Every op whose answer carries content (`Operation.returns_content`) writes receipts
  for the items it serves or is named in `NO_RECEIPT`
  (`server/operations/receipt_census.py`) with its reason;
  `test_every_content_op_writes_receipts_or_names_why_not` in
  `tests/unit/test_read_receipts.py` checks the registry against both.
- A request that runs a mirror leg, an answer made under private work and an answer
  that carries an item under a reserved name write their receipts to
  `loom.read_receipts_private` alone, with no content hash, under the reader any other
  receipt of the request would name.
- Over MCP the session's run labels every receipted read, not every call of one: a
  read whose input takes no `run_id`, or whose `run_id` names the run it reads, is in
  `_LABELLED_READS`, and
  [reading the table](#reading-the-table) lists the calls that are filed otherwise. A
  call has a caller for the session's run exactly when the read scope gate resolves its
  read scope from the op's input: an argument the input does not declare changes
  neither.
- An op that serves a run's receipts by `metadata.session_run` must scope them to what
  its caller may read itself: the value chooses which receipts, never whose.
  `run.reliance` is the one op that serves receipts by it: under the organization and
  the namespaces its caller named and may read, inside the run's window, for a value of
  the session-run form.
- An op that serves receipts by a request id lists every reader's only to a caller who
  administers the namespace: a request id is the caller's to choose, so it chooses
  which receipts, never whose. `audit.reads` serves no other caller. `run.reliance`
  lists any other caller its own receipts alone, as it lists an administrator in
  another person's own place, and answers a request that left none of those as it
  answers a request id that left no receipt in the namespace.
- An op that serves a run's receipts of a namespace other than the run's checks the
  caller's read of that namespace before it reads anything, and bounds those receipts
  by the run's window: a run label chooses which receipts are listed, never whose.
- A count of what an item was served to names no reader and carries no content hash,
  and is refused to a token narrowed to a user or a session.
- A receipt never fails the read it describes, and receipts hold one connection of the
  process and send at most two inserts a second, so they do not take connections from
  reads. A catch-up position is a row a request inserts itself, and only when the call
  asks. The one exception is a read `audit_reads_required` covers: it inserts its own
  rows before the reply and is refused, serving nothing, when they are not committed. A
  write is never refused for its receipts.

## Source entry points

- `server/memory/app/read_receipts.py` (`records_receipts`, the `note_*` helpers, the
  per-op item extractors, `document_item`) and `server/memory/app/read_batch.py` (the
  queue and the sender)
- `server/memory/app/receipt_commit.py` (`receipt_required`, `commit_receipts`,
  `ReceiptsUnavailable`), `store.insert_committed` and `quorum_async_insert_settings` in
  `server/core/ch_writes.py`: the required receipts; `server/core/replica_shape.py` and
  `server/insights/app/setting_notices.py`: the notices of the replica layout
- `server/memory/app/context_pack.py` (`_put_knowledge`, `_put_memory_stack`),
  `server/memory/app/stack.py` (`_render`) and `server/memory/app/ask/context_blocks.py`
  (`knowledge_block`, `AskBlock`): where a packed answer names the passages it shows
- `server/memory/domain/read_receipts.py` (`Item`, `Noted`, `revision_of`, `receipts`,
  `live_receipt_items`: the rows of an answer's live legs)
- `server/auth/unmapped_person.py` (`X-Loom-Unmapped-Person`) and
  `server/transport/_common.py` (`ledger_identity`, which files the ledger row under it)
- `server/erasure/store/predicates.py` (`RECEIPT_READER`, `SPEAKER_RECEIPT_SQL`,
  `SPEAKER_EVENT_SQL`), `server/erasure/store/steps_ledgers.py` (the receipt steps,
  `speaker_values`), `server/erasure/store/removal_markers.py`
  (`mark`, `mark_erased`), `server/erasure/app/receipt_markers.py` (`revoked`: the
  revocation purge's markers) and `server/erasure/app/speaker_saga.py`
  (`step_receipts`), with `aliases.held_by_loom_principal` in `server/auth/aliases.py`
- `server/memory/store/read_receipts.py` (`insert_cursor` and `cursor_watermark`, with
  `catch_up_watermark` and `note_catch_up` in `server/memory/app/read_receipts.py`: the
  catch-up positions)
- `server/memory/store/receipt_reads.py` (`READER`, `SERVED`, `served_params`: what
  every count of served reads shares; `revision_pairs`, `revision_counts`, `run_tally`: the
  statements `run.revision_runs` runs over the record; `run_comparison` and `runs_cost`:
  the runs of two revisions and what they cost, for `run.compare_revisions`;
  `receipt_namespaces`, `session_servings` and `served_counts`: what a coding session was
  served; `broad_readers`: the readers of every memory key
  of a namespace, for the `pin` section of `curator.status`) and
  `server/memory/app/receipt_reads.py`, which serves them to another handler
- `server/knowledge/app/read_receipts.py` (the document ops' wrapped handlers, and
  `knowledge.grep`'s), `server/code/app/read_receipts.py` (the code reads':
  `unit_items`, `cited_items`), `server/live/app/read_receipts.py` (`live.query`'s) and
  `server/tasks/app/read_receipts.py` (`run.get`'s)
- `server/operations/receipt_census.py` (`NO_RECEIPT`: the content ops that write no
  receipt, each with its reason)
- `server/insights/domain/audit_chain.py` (`RECEIPT_TABLES`, the record hash, the seal's
  digest, `classify_window`) and `server/insights/store/audit_markers.py` (the seal, the recount,
  the expiry coverage): the receipts in the audit chain
- `server/transport/mcp_runs.py` (`_LABELLED_READS`, `session_label`) and
  `server/tasks/domain/session_runs.py` (`session_run_of`): the run an MCP read is filed
  under
- `server/tasks/store/runs.py` (`receipted_items`, the statement `run.reliance` runs,
  over `RECALLED_KINDS`; `runs_by_id`, the rows of the runs `run.revision_runs` lists)
- `server/tasks/domain/reliance.py` (`revisions_of`, `reliance`: the states)
- `server/tasks/app/revision_runs.py` (`handle_run_revision_runs`) and
  `server/tasks/domain/revision_outcomes.py` (`entries_of`, `window_of`, `run_outcomes`,
  `listed_runs`, the statements' sentences)
- `server/tasks/app/revision_compare.py` (`handle_run_compare_revisions`) and
  `server/tasks/domain/revision_comparison.py` (`named_revisions`, `comparison`,
  `suite_sets`)

## Related

- [Memory architecture: erasure saga](memory-architecture.md#erasure-saga)
- [Rolling upgrades](rolling-upgrades.md)
- [Storage layout](storage-layout.md)
- [Runs](../features/runs.md)
