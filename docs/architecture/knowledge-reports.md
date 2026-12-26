# Knowledge reports

A knowledge report says that a memory claim or a document is incorrect or outdated, or
that the namespace is missing knowledge. Agents and clients file one with
`knowledge.reports.submit` when they find the problem while they work. A namespace's
admins are its maintainers: they read the queue with `knowledge.reports.list`, take a
report, ask for evidence, resolve it with the revision that corrected the target, or
dismiss it with a reason. A report with no target is resolved by naming the memory or
document that now holds the knowledge. A reporter lists the reports they filed with the
same op. A report never edits its target; the fix is an ordinary memory or document write.
A participant who reads a meeting, a thread or a decision from one asks its admins to
remove it, or their words in it, with a [removal request](#removal-requests): a report of
kind `remove` that an admin resolves with what was done.

```mermaid
flowchart LR
    A["agent or client"] -->|"knowledge.reports.submit"| R["loom.knowledge_reports"]
    P["participant (viewer)"] -->|"knowledge.reports.request_removal"| R
    R -->|"knowledge.reports.list / get"| M["maintainers (admins)"]
    R -->|"knowledge.reports.list / get: their own"| A
    M -->|"knowledge.reports.update"| R
    A -->|"knowledge.reports.evidence"| R
```

## Filing a report

A report has a kind (`missing`, `incorrect` or `outdated`), the problem in the reporter's
words, an optional suggested correction and, except for missing knowledge, a target. A
missing-knowledge report is filed in the namespace that should hold the knowledge: in a
namespace whose curator mode is `assist`, a pass may draft an answer to it from that
namespace's shared documents ([a report as a question](curator.md#a-report-as-a-question)).
The target is one of:

| Target     | `target_key`   | `target_version`   | `target_sha256`                             |
| ---------- | -------------- | ------------------ | ------------------------------------------- |
| `memory`   | the memory key | the memory version | the `content_sha256` `memory.get` serves    |
| `document` | the source URI | the revision       | the `content_sha256` `knowledge.get` serves |

A document report also names `target_doc_id`, the `doc_id` `knowledge.get` returned,
which says which copy at the address the reporter read (below). A revision or hash the
reporter did not say they read is stamped with what is there at submit. A client sends
only a hash an op returned, never one it computes. A document's is the hash its row
stores on every write, over its title and text in the form `knowledge.add` dedups on
(`sha256_document_text` in `server/core/hashing.py`), so an edit of the title alone also
marks the target changed. `knowledge.get` serves it as `content_sha256`; a report that
sends none takes the row's at submit. A row with no stored hash gives the
report none, and its revision alone says whether it changed. That includes a legacy
document at revision 0, which reads as changed once it has revision 1. A reader of such a
document cannot name the revision they read: a `target_version` of `0` states none, as an
empty `target_sha256` does. Their `target_doc_id` still binds the report to the text they
read: a first filing made after the document's first numbered revision answers 409
(below), since every write that numbers a revision gives the document a new `doc_id`. It
does not bind the title: `knowledge.update_metadata` without `reindex` keeps the `doc_id`
and revision 0, so a filing made after such a title edit is not refused and takes the
edited row's hash. A
memory version is a nanosecond timestamp above 2^53, which a JavaScript number rounds, so
`target_version` also takes a decimal string and a report carries `target_version_text`,
the same version as a string, as `memory.get` carries `version_text`.
Evidence is references only, `gap:<id>`, `reflection:<id>`, `run:<id>` or
`schema_check:<result id>`, at most 20
distinct ones, never copied text. Each reference, and the report's `run_id`, is checked as
the caller would read what it points at (`server/knowledge/app/report_refs.py`): a run of
the namespace, the reflection memory at that key under the report's identity tuple, and a
gap of the latest build, which only namespace admins read, and only while
`knowledge.gaps.list` shows them one (`listed` in `server/knowledge/app/gaps.py`): with
gaps or query capture off, a build stored until its TTL ends is not read. A
`schema_check:` reference names a result of a [schema check](schema-checks.md) by the
`result_id` `knowledge.schema_checks.run` and `knowledge.schema_checks.get` serve, a UUID
in lower case with hyphens. It is read as a result of the report's own target in the
report's namespace: the shared memory row or the namespace's own document the report is
about. A report about one user's or one session's memory, about a mirrored copy of a
document, or with no target cites none, and a result that erasure removed stops being
served while the report still reads. A write that
cites one the caller cannot read is refused as not found, and a read serves only those
the caller can read then. A `run_id` of `-`, which the SDKs send on a call that names no
run, means no run, as an empty one does: no run is checked and the report stores an empty
`run_id`. Related reports name other report ids of the namespace that
the caller reads as `get` decides it: their own, or any for a maintainer. Another
reporter's report is refused as a missing one is, so a link never says whether an id
exists. The rules are in `server/knowledge/domain/reports.py`; a broken report is a 422.

The reporter is the person the token stands for, as knowledge gaps count askers
(`token_person` and `folded_person` in `server/knowledge/app/people.py`): the token's end
user, else its creator, folded onto one spelling per person. A token no person stands
behind, such as an agent's own account, reports under its own principal. When the
service-account registry or the directory cannot be read the request is a 503 to retry,
never filed under the account itself, and a token tied to two accounts
is a 403; neither is filed or matched under another spelling, since the report id and the
reporter checks would stop matching once the person folds. Reads and evidence resolve the
caller before the report, so neither answer says whether it exists; a namespace admin whose
person cannot be folded still reads as a maintainer, unmatched as the reporter. With auth
off no token names a caller, so every caller is the reporter, as every caller is a
maintainer.

The caller must be able to read the target: a memory key is read as `memory.get` reads it
under the body's identity tuple (`readable_version` in `server/memory/app/handlers.py`,
which serves nothing of the row), a document as `knowledge.get` reads it. A target the
caller cannot read answers 404, as a missing one does. `memory.get` falls back to the same
user's row under another agent or session, so a memory report takes the identity tuple of
the row the key was found in, and every later read of its target reads that row alone. An
`agent` of `*` with no `user_id` reads the key across users, so only a row of the body's
`user_id` counts: another user's row answers 404, as the fallback never finds one; with a
named `user_id` it reads that user's row. Any other report keeps
the body's `agent`, `user_id` and `session_id`. Neither tuple is the reporter. A first
filing whose `target_version` or `target_sha256` the row found now does not hold answers
409 `PRECONDITION_FAILED` and writes nothing: the reporter read another row of the key,
such as the one the fallback found before the caller's own row was written, or an older
version, and their words would be bound to this row.

`knowledge.get` answers an address with the namespace's own document, else the newest
mirrored copy the caller may see, so the document at an address can change without any
write to it. A document report keeps the copy it was read in, `target_copy`: empty for the
namespace's own document, else the mirrored copy's `<mirror>/<source id>`
(`document_copy` in `server/knowledge/app/document_reads.py`). Every later read of its
target reads that copy alone, so a document that appears at the same address later is
never taken for it. A first filing answers 409 `PRECONDITION_FAILED` when the document
found now is not the `target_doc_id` the reporter read, or holds another revision or
hash than the body names: the reporter read another copy at the address, or an older
revision, and their words would be bound to this one. Each copy counts revisions from 1,
and two copies can hold the same text, so neither the revision nor the hash names a
copy. Every write of a document's text gets a new `doc_id`, so the `doc_id` does.

The report id is a hash of the org, namespace, reporter, kind, target and problem text
(whitespace folded), and for a memory target the found row's identity tuple. A document's
copy is not part of it: the copies visible at an address change between a filing and its
retry, so a repeat finds the report after its copy is gone or another copy appears, and
never files a second report against that other copy. The same reporter filing the same
problem about the same target gets the same report back, with or without an
Idempotency-Key, and two agents whose reads find one row file one report. A repeat returns
the report as it stands, bound to the copy or row it was filed about, resolved or
dismissed included: a maintainer reopens it. A repeat after its memory target is gone
finds the report only when the key was in the row of the body's own tuple, since no read
then says which row it was. Nor does a repeat find a report filed on another agent's or
session's row once the caller's own row is written at the key: the read then finds the
new row, so a repeat that names the version it read answers 409, and one that names
none files a report on the new row. A retry with the same Idempotency-Key replays the
first answer either way.

### The search a report names

A report with no target can name the search that found nothing usable, in `search`:

| Field                                        | Holds                                                                                                                                |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `request_id`                                 | The `X-Request-Id` of the search's response: 1 to 64 letters, digits, `.`, `_` or `-`, the form the transport accepts                |
| `op`                                         | `search.query`, `memory.search` or `knowledge.search`                                                                                |
| `abstain_code`, `term_leg`, `retrieval_risk` | The verdict the caller read on the answer, each up to 40 lower-case letters and underscores, so a code a later build answers is kept |
| `degraded`                                   | Up to 8 entries of the answer's `degraded`, each up to 200 characters                                                                |
| `hits`                                       | Up to 20 of the items the search served: a `kind` (`memory` or `document`), a `key` and a `version`, a number or its decimal text    |

Any other field in `search` or in a hit is a 422, and so is a `search` on a report that
names a target. The reference holds no query and no text of an answer. It is the
caller's account of the search: the server confirms no field of it, a request id that no
search answered is stored as sent, and every read serves it with `client_reported: true`.
A hit sent twice under one kind and key is stored once, and the stored form, compact
JSON, is at most 16 KB (`check_search` and `search_text` in
`server/knowledge/domain/reports.py`).

A caller reads the request id where its transport shows it: the `X-Request-Id` header
of an HTTP answer, the response object of an SDK, or `loom call --show-request-id`. An
MCP client reads no header, so the MCP result of a `loom_search` that found nothing
usable carries the id of its call, as the last line of its text (`Request id: <id>`)
and as the key `request_id`. One function decides which results those are
(`found_nothing_usable` in `server/transport/mcp_outcome.py`; the rule is on
[MCP clients](../features/integrations/mcp-clients.md#a-search-that-found-nothing-usable)),
and a result with a usable memory or knowledge hit carries neither.

The reference is stored once, with the first filing. A repeat of the report returns it
as it stands with the search it was filed with, whatever the repeat sends, and an update
or added evidence carries the search to the next version unchanged. No op adds a search
to a filed report or replaces one.

As the report is filed, one statement reads the read record for its hits (`recorded` in
`server/memory/app/read_receipts.py`), after every check of the filing and before the
report's claim. A hit is stored `recorded: true` when a
[receipt](read-receipts.md#reading-the-table) of the last day in the report's namespace
holds its kind and key under the reference's request id and the subject of the token
that files the report. The mark is a hint:

- It is made once. A receipt is written after the search answers, so a report filed
  before its receipts land marks none of them, and a later read does not look again.
- It compares no version: a receipt holds the version of the row the answer's text came
  from, which can differ from the one the search served.
- A hit the search served from another namespace has its receipt there, and is not
  marked in this one.
- A passage hit is recorded under its parent row's key, so a passage sent by its own key
  is not marked.
- A search that read a mirrored source writes its receipts to
  `loom.read_receipts_private`, which the statement does not read, so none of its hits
  is marked.
- With authentication off every caller has the empty subject, so a receipt any caller
  left under the request id marks the hit.
- With `read_receipts_enabled` off no statement runs and nothing is marked. A read of
  the record that fails marks nothing either: the report is filed, and the answer's
  `degraded` lists `knowledge: search_hits_unmarked` with the kind of the failure.

So `recorded: false` does not say that the search did not serve the hit.

## Reading reports

`knowledge.reports.get` serves a report to its reporter and to the namespace's admins;
anyone else is answered not found. Each get checks the target again: `target_changed`
is true when it holds another hash than the report does, or it is gone. A document is
also followed by its revision. A memory row whose hash the report holds is not followed
by its version alone: an entity pass, a touch or a pin stores a served row again with
the text it had, and readers are served the reported text. Such a row has also changed
when it was stored again since the report and readers are not served it: a row that was
superseded, rejected or marked a duplicate keeps its text and its hash. A row that was
not served when it was reported has not changed while it is at the version the report
holds. A
caller who cannot read the target now sees the report with `target_readable` false and
without the words written about it, which may quote it: the problem, the correction and
a maintainer's reason. The reporter still reads their own problem and correction.
Evidence and related reports are served only while the caller reads what they point at.
`filed_by_me` is true when the caller is the report's reporter: false for an admin who
did not file it or whose person cannot be folded, true for every caller with auth off.
`target_agent`, `target_user_id` and `target_session_id` are the identity tuple of the
memory row the report is about, as this read found it, so a client can open that row
with `memory.get`. They are empty for a document, for a report with no target and for a
target the caller cannot read now, the reporter included. While an `incorrect` or
`outdated` report is open, `curator.status` lists the accepted fact at that identity to
the namespace's admins ([the `flagged` section](curator.md#flagged)).

`memory.definitions.disputes` is one more reader
(`server.knowledge.app.reports.open_requests_on_claims`). For the claims of the disputes
it serves it lists the reports that are neither `resolved` nor `dismissed`, about the
claim's key in the row saved for the whole namespace, at the claim's current
`content_sha256`. It reads them under the rule above: every one for an admin of the
namespace, and for anyone else the ones they filed. The filter by reporter is in the
statement and is checked again on its rows, so the per-claim limit of twenty and
`reports_incomplete` count only what the caller may read. It serves a report's
`report_id`, `kind`, `state` and `updated_at` and nothing else: no words, no reporter
and no assignee, which `knowledge.reports.get` serves under its own checks. One
statement reads the reports of every served claim, on the `(org, namespace)` prefix of
the table's sort key, and a read that serves no dispute issues none. A failure of the
read, of the role check or of resolving the caller's person is caught: the disputes are
served with no report and `reports_unread: true`
([disputes on reads](../features/memory/conflicts-and-refusal.md#disputes-on-reads)).

A resolved report with no target carries its reference: `resolution_kind` (`memory`,
`shared` or `document`), `resolution_key`, for kind `memory` `resolution_agent`, and in
`resolution_revision` the revision the server read there when the report was resolved.
The three fields are empty on every other report and are served where
`resolution_revision` is. A reference names only what every reader of the namespace is
served (below), so its address is not withheld. The get reads no referenced item: a
reference says where the knowledge was when the report was resolved, and the item can
change or be deleted after. The list's rows carry no reference.

A report filed with a [search](#the-search-a-report-names) carries it in `search`, with
`client_reported: true` and each hit's `recorded` mark as it was stored. Its request id,
op, verdict and `degraded` entries are served to everyone who reads the report. Its hits
depend on the reader (`_served_search` in `server/knowledge/app/reports.py`):

| Reader       | Hits served                                                                                                                                                                                                                                     |
| ------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The reporter | Every hit they sent                                                                                                                                                                                                                             |
| An admin     | A `memory` hit while the report's namespace holds a row at its key that is not deleted (`keys_held` in `server/memory/app/key_holders.py`), and a `document` hit while the namespace itself holds a document at its address (`known_documents`) |

A search can serve its caller rows of other namespaces and mirrored copies, which an
admin of the report's namespace may not read, so a hit of another namespace, a hit on a
mirrored copy and a hit whose key the namespace no longer holds are left out. Nothing
counts them: the answer is the one a report with fewer hits gives. Both checks run on
every such read of a report with hits. Under the Postgres memory authority the memory
check starts once ClickHouse holds every revision the namespace committed
(`published_reads`). A check that fails fails the read, never serving the hits
unchecked. A hit's key is an identifier, as `target_key` is, and the read serves no text
of the item. The list's rows carry no search.

A mirrored copy's access list can change with each revision its source publishes, and no
copy keeps the list of an earlier revision, so reading the copy now does not prove the
caller could read the revision reported. Once the copy holds another revision or hash
(`target_changed`), its report's words are left out for every caller, the reporter's own
problem and correction aside, while `target_readable` stays true. A change to its access
list alone keeps the revision, and with it the words: they quote text the caller reads
now. The namespace's own documents and memory rows have the same readers at every
version, so a change to one of them keeps the words.

A mirrored document's address belongs to its readers ([document sources](document-sources.md)).
An admin who may not know of a report's document sees no `target_key`, revision or
resolution for it: `known_documents` (`server/knowledge/app/document_reads.py`) knows a
report's copy when it is the namespace's own document, deleted ones included, or a
mirrored copy the caller's access list admits now. Another document at the same address
does not count. A page's own documents are checked from their row versions and its
mirrored copies together from their metadata, without reading any text, and a failed
check admits none. The reporter wrote the
address, so always reads it.

Each mirrored copy a read admits, for its words or only for its address, keeps its proof
with the response (`source_publication`). The proof is checked again before the response
is sent, as for `knowledge.get` and `knowledge.list`, so access that ends after the read
refuses the response. Submit and update read the target only to check it and answer
nothing of it, so no proof goes with their answer: a version already written is never
answered as refused.

`run.revision_runs` reads a report under the same rule, through the one function that
decides it for `knowledge.reports.get` (`report_for_reader` in
`server/knowledge/app/reports.py`): a call that names a `report_id` opens the item the
report is about for the report's reporter and the namespace's admins, and answers as
for an id that does not exist to anyone else and to a caller who may not know the
address of the report's document. For an admin it also counts the reports on the
namespace's own item under the revision each names
([problem reports on a revision](../features/runs.md#problem-reports-on-a-revision)),
from a read that selects each report's id, state, version numbers and content hash, and
none of its words. The answer serves no one's words and no content hash.

`knowledge.reports.list` (viewer) serves the namespace's queue to an admin and their own
reports to anyone else, newest change first, filtered by state, kind, target, assignee
or reporter. A caller below admin is served only the rows whose reporter is the person
behind their token, each of which `knowledge.reports.get` serves them too: the reporter
predicate is part of the statement, so no row, count or `truncated` reflects another
person's report. Naming another person in `reporter` answers the empty list without a
read, as for a person who filed nothing. A caller with no report gets an empty list.

The assignee and the reporter are stored as the person the server folds the token onto
(above), which a client cannot compute from its token's subject. `assigned_to_me` and
`filed_by_me` ask for that person: the reports the caller took, and the reports the
caller filed. Each is refused beside the name it stands for (`assignee`, `reporter`)
with a 422. A caller below admin who sends `assigned_to_me` gets the reports they both
filed and hold. With auth off no token names a caller, so neither filters anything.

The list reads the caller's role as the gate decides it now (`row_reach` in
`server/auth/authz.py`). A role that cannot be verified, because a grant or
classification read failed, fails the call with a 503 to retry before anything else is
read: taken as admin it would list other people's reports, and taken as less it would
answer a maintainer a short queue that looks whole. `knowledge.reports.get` hides the
report instead, since a 503 for existing ids alone would confirm them; the list has no
id to hide. The caller's person is resolved only where the answer depends on it, for a
caller below admin and for either person filter, and a person that cannot be resolved
fails the call as it does a submit. An admin who sends neither filter is not resolved,
so a directory outage does not close the queue to its maintainers. Every refusal is
decided before a report is read, so none says whether a report exists.

`truncated` is true when more reports match than `limit` (at most 200): the statement is
asked for one row more than the page, and the newest changes are the ones served. Under the
Postgres authority it is also true when the read stopped at its scan cap
([storage](#storage)). There is no second page; narrow the filters to see the rest. The
extra row leaves before the page's copies are checked, so it keeps no proof with the
response.

The rows carry no one's words and read no target, so
they carry no `target_changed`: both are read one report at a time. A row about a
document the caller may not know of carries no address, also when the caller filed it
(`knowledge.reports.get` serves the reporter the address), and a `target_key` filter finds
no report about one. That filter reads which copies of the address the reports are
about (`copies_at`, with sequential consistency, so no acknowledged report is missed),
keeps the ones the caller may know of and filters on them before the `limit`, so a newer
report about a hidden copy at the same address never empties a page. That check keeps no
proof. The copies of the rows on the page are checked again with their proofs, so access
to a copy the page leaves out never refuses it, and a row whose copy that second check
no longer admits leaves the page. A `memory` filter reads no copies. The list is
idempotent and keeps no replay (`replays=False`), so its answer never enters the replay
cache, where a stored page would serve mirrored addresses without their proofs, and a
retry reads the queue again. It is `read_only`: an MCP connection with the `readonly`
toolset routes it through `loom_op`, and its service-level class is `read`. It writes
nothing, so sending it again after a failure is safe, and the SDKs do.

With `group_by: ["target"]` the same call answers `targets` in place of `reports`: one row
for each revision the matching reports are about, with the number of reports
(`report_count`), of distinct reporters (`reporter_count`) and of distinct runs the reports
name (`run_count`; a report with no `run_id` adds none), and the time the newest of them
was filed (`last_reported_at`). The row reported last comes first. One statement groups,
counts, orders and cuts (`fold_by_target` in `server/knowledge/store/reports.py`), under
the filters and the reporter predicate of the list, which both statements take from one
builder: a fold counts the reports the list serves under the same filters, and a caller
below admin folds only their own. A report of missing knowledge names no target and is in
no row. `limit` counts rows of the fold, and `truncated` says that more revisions match, or
that the fold's read stopped at its scan cap.

A fold row is one revision of one item. A memory row is its key, its identity tuple and
its version; a document is one copy at one revision, so two copies mirrored at one
address are two rows with the same `target_key`. The identity tuple is the one stored
with the reports and is served without a read of the memory: the list reads no target,
and a token narrowed to an agent, a user or a session calls no `knowledge.reports` op,
so every caller of the fold reads every memory row of the namespace. For a memory row
deleted since, `knowledge.reports.get` serves no tuple and the fold still serves the
stored one. A row about a copy the caller may not know of carries its counts and no
address or revision, as a list row does, and the copies of the rows served are checked
as the list checks its page.

`target_version` keeps the reports about one revision, in the list and in the fold. It
is refused with a 422 without `target_key`: a revision alone would match reports about
a document whose address the caller is not served, and so confirm a revision the answer
withholds. Beside the key, the copies at the address are filtered to the ones the caller
may know of before any row is matched. The list sent a fold row's `target_kind`,
`target_key` and `target_version_text` serves the reports that row counted, the 200
changed most recently when it counted more. Two rows that share all three, two copies of
a document at one address and revision number or two memory rows at one key written at
one version, are served by the same list.

## Maintainers' actions

`knowledge.reports.update` (admin, audited) applies one action and may link related
reports:

| Action             | From                          | To               | Needs                         |
| ------------------ | ----------------------------- | ---------------- | ----------------------------- |
| `take`             | any but resolved or dismissed | `taken`          | sets the assignee             |
| `release`          | `taken`                       | `open`           | clears the assignee           |
| `request_evidence` | any but resolved or dismissed | `needs_evidence` | a reason                      |
| `resolve`          | any but resolved or dismissed | `resolved`       | a revision, or a reference    |
| `dismiss`          | any but resolved or dismissed | `dismissed`      | a reason                      |
| `reopen`           | `resolved` or `dismissed`     | `open`           | a reason; clears the assignee |

What a resolve names depends on the report. For a report about a memory claim or a
document, `resolution_revision` names the published revision that corrected the target,
not a draft or a recommendation: the revision number readers are served now, which must
be newer than the reported one. Memory versions come from the clock, so a number between
the two may never have been published. An unchanged or gone target is not resolved
(dismiss it with a reason). A resolve of a memory claim compares the version, where the
report's `target_changed` compares the content: a row stored again with the content it
had reads `target_changed: false` and still takes a resolve that names its new version.
For a report with no target the resolve names a reference
([below](#resolving-a-report-with-no-target)) and sends no `resolution_revision`.

A memory's revision must also be served as accepted
(`server/memory/app/accepted_revision.py`). The head of the reported row awaits no review
and has the status `active` or `conflicted`; a conflicted row is what readers are served,
and its dispute has its own queue. When the namespace's shared layer holds a live copy
under the same key that was promoted from the reported row, that copy holds the head's
text: a corrected source row whose promoted copy still serves the reported text resolves
nothing until `memory.promote` publishes the correction. The two are compared by the
content hash `memory.get` serves, so neither a stored hash nor a version takes part. A
demoted copy is no copy, a copy promoted from another row is not compared, and a row that
was never promoted needs none. A copy promoted under another key (`target_key`) is not
found and not compared: nothing scans the shared layer. A resolve of a memory report
costs the point read of the head and one point read of the shared copy by its key; a
shared copy that cannot be read or decoded fails the call and never counts as agreement.

A refused resolution is a 422 `VALIDATION_FAILED` whose `detail` carries `reason`. The
message beside it is for people; a client acts on the code and shows the message for a
code it does not know. A report about a target answers one of seven codes. The checks run
in the table's order, and a refusal writes no version:

| `reason`              | The resolve is refused when                                                                    |
| --------------------- | ---------------------------------------------------------------------------------------------- |
| `revision_missing`    | `resolution_revision` is empty                                                                 |
| `target_gone`         | the target is deleted or expired, or the caller cannot read it                                 |
| `not_a_revision`      | `resolution_revision` is not a revision number                                                 |
| `not_newer`           | the target has no revision newer than the reported one                                         |
| `not_served_revision` | the revision named is not the one readers are served now                                       |
| `not_accepted`        | memory only: the head awaits review, or its status is not `active` or `conflicted`             |
| `awaits_promotion`    | memory only: the live shared copy at the key, promoted from the reported row, holds other text |

A target the caller cannot read answers `target_gone` exactly as a deleted one does,
before the shared copy is read, so `not_accepted` and `awaits_promotion` are only said
about a head the caller reads. A refusal that is not about the resolution carries no
`reason`: a resolve of a resolved or dismissed report is refused for the report's state,
which is checked before the target is read, a stale `expected_version` is a 409 and a
missing report a 404. This `reason` is not the op's `reason` field, which holds the
maintainer's words.

An accepted [correction plan](corrections.md#reports) resolves each report it names
through this same update, as the reviewer who accepted it: a report about a memory row
on the revision the plan's item published, and a report with no target by a reference to
the row the plan added. Every rule above applies, so a resolution the rules refuse leaves
the report open and the plan's line holds the refusal's code. A report someone resolved
or dismissed meanwhile is left as it is. A plan resolves no report on a document: such a
report is resolved or dismissed here, by a maintainer.

Whether a resolve needs a revision or a reference is known only once the report is read, so
these rules run under the report's claim (under the Postgres authority, before a write
conditional on the version read), after the report is read and `expected_version` is
checked. A resolve of a report id the namespace does not hold is a 404 whatever it names.

### Resolving a report with no target

A report with no target, a missing-knowledge report, is resolved by a reference to the
memory or document that now holds the knowledge:

| `resolution_kind` | `resolution_key`          | `resolution_agent` | Names                                                         | Revision stored         |
| ----------------- | ------------------------- | ------------------ | ------------------------------------------------------------- | ----------------------- |
| `memory`          | the memory key            | the row's agent    | the row stored under that agent and no user and no session    | the row's version       |
| `shared`          | the memory key            | empty              | the namespace's live shared copy at the key                   | the copy's version      |
| `document`        | the document's source URI | empty              | the namespace's own document at the address, no mirrored copy | the document's revision |

The caller sends no `resolution_revision`: the server reads the item under the report's
claim and stores the revision it read, as decimal text, beside the three fields. A
document no write has numbered stores `0`. Key and agent are used and stored as sent; a
value of only white space counts as empty. An agent of `-` is an agent, since rows are
stored under it; the empty string and `*` are not. A `memory` reference must also be
served as accepted, as the corrected revision of a memory report is (above): it answers
`not_accepted` or `awaits_promotion` otherwise. Words a maintainer wants to add go in
`reason`.

A missing-knowledge report that an accepted [drafted answer](curator.md#drafted-answers)
answers is resolved by a `memory` reference to the fact the acceptance wrote:
`resolution_key` is the draft's `memory_key` and `resolution_agent` the draft's `agent`.
Accepting the draft does not resolve the report. The draft's review in the dashboard
offers the resolve as a second call, and `learnings.review` answers the report's id as
`report_id` for a caller that sends the two calls itself
([the review](curator.md#the-review)).

The item is read in the report's namespace alone, and only where every reader of the
namespace is served it. A memory row is read at exactly `(resolution_agent, '-', '-')`
with `readable_version`, the shared copy by its key (`shared_revision`) and the document as
the namespace's own (`document_copy` with the empty copy), so a row under a user or a
session, a key another namespace holds and a mirrored copy are never found. Each is
refused with the one `reference_gone` an absent key gets, with the same message, so the
answer confirms nothing about them. A `chunk:` key names nothing. A read that fails is
not caught: the call fails with that error, never as a 422, and the report keeps its
state and version. Nothing reads the item again after the resolve, so a stored reference
says where the knowledge was then.

A resolve by reference adds two things to what any update sends. The first is one more
read of the fleet's heartbeats, for the reference's gate, beside the one the table's
gate sends: each groups the live beats by replica. The second is the item: at most two
point reads, of the memory row and the shared copy at its key, or of the shared copy
alone, or of the document. A `document` reference is read through `document_copy`, which
with auth on first reads the namespace's active mirrored sources and, when there are
any, prepares the caller's mirror plan; the reference then reads the namespace's own
document alone. None of these statements is new: each is one the handlers of memory and
document reads already send.

A refused reference is a 422 with one of five more codes, checked in this order. The
first four compare the request's own fields and read no item:

| `reason`                  | The update is refused when                                                                                                                          |
| ------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| `reference_misplaced`     | any of the three fields is sent with an action other than `resolve`, with no action, or on a report about a target                                  |
| `reference_missing`       | a resolve of a report with no target names no `resolution_kind`; words in `resolution_revision`, and a key or an agent with no kind, are refused so |
| `revision_with_reference` | `resolution_revision` is sent beside `resolution_kind`                                                                                              |
| `reference_incomplete`    | `resolution_key` is empty, kind `memory` has no agent or the agent `*`, or an agent is sent beside kind `shared` or `document`                      |
| `reference_gone`          | nothing at the key is served to the whole namespace: no such key, a row under a user or a session, a demoted shared copy, or only a mirrored copy   |

The report's state is checked after the field rules and before the item is read, so a
resolve of a resolved or dismissed report with a well-formed reference is refused for its
state, with no `reason`. A value of `resolution_kind` outside the three is refused by the
wire model, as any malformed field is, with no `reason`.

A resolution of a report with no target whose `resolution_kind` is empty holds a
maintainer's words in `resolution_revision`; a replica one release behind writes that
form. It is served as stored and no row is rewritten.

### Reasons and their author

`reason_by` names who wrote a report's reason. An action that carries a reason replaces
the reason and `reason_by`. One without, such as `take`, `release` or a resolve, by
revision or by reference, carries both forward, so a question asked with
`request_evidence` stays after the report is released or resolved. A resolution is a
checked address and names no author. `reopen` clears the assignee and the whole
resolution, the reference included. `expected_version` refuses an update made from a
stale read (409).

`knowledge.reports.evidence` lets the reporter add references to their own report; any
other caller is answered not found, also while another change holds the report's claim,
since the reporter is checked before the claim (under the Postgres authority no claim is
waited for, and the reporter is checked on each read of the report). A report waiting for
evidence goes back to `taken` when a maintainer holds it, else to `open`.

## Removal requests

A person who reads a meeting transcript, a chat, issue, change request or email thread,
a page whose turn map names who wrote its blocks, or a decision mined from a meeting, a
chat, an email thread or an issue thread asks the namespace's admins to take it out of
Loom with `knowledge.reports.request_removal` (viewer, audited, experimental). Those
documents are the ones a person erasure acts on (`turn_mapped_doc`). The request is a
report of kind `remove`; `knowledge.reports.submit` never files one. It names its target
in one of two ways:

| `target`     | What the server reads                                                                                                                                                                                                                                                         |
| ------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `source_uri` | The address of a transcript, of a chat, issue, change request or email thread, or of a page, or a Slack or Drive link to it, resolved to the stored address. The namespace's own copy is read as `knowledge.get` reads it, and the report stores the address, never the link. |
| `memory_id`  | A decision's memory id, read as `memory.get_by_id` reads it, in the namespace the request names. Its origin is `meeting`, `chat`, `email` or `issue`. The report stores the row's identity tuple and key, as a report about a memory does.                                    |

An item the caller cannot read, or that is gone, answers 404 with one message, whatever
the reason, so a request never says whether a link names something the caller cannot
read. A mirrored copy answers so too: it is removed where its source is held, and no
admin of the namespace removes it, so the dashboard offers no request on one. A document
whose turn map names no author, and a memory that is not a decision from a meeting or a
chat, are refused 422 with `reason` `not_discussion`. `remove_what` is `item` (keep the
meeting, thread or page out of Loom) or `my_words` (remove the requester's words from
it), and `note` holds up to 2,000 characters for the admins. A token that names no person
cannot file one while auth is required.

The report's id hashes the org, the namespace, the requester, the target and
`remove_what`, and not the note: the same person asking the same thing about the same
item gets the same request back in the state it is in now, and a link and its address
are one request. A request an admin declined opens again with the new note and no
assignee, action or reason. The audit row records the report id, `remove_what` and the
target's kind; the note and the address stay in the report, which an erasure reaches.

An admin reads a removal request in the queue with the reporter's verified email
(`requester_email`) and, for a decision, the address of the meeting or thread it cites
in its own namespace (`cited_document`). Neither is served to anyone else, and neither
names a legal hold. A directory that cannot be read leaves the email empty and notes
`knowledge: requester_email_unread` as degraded.

Every reader of a removal request whose address is served also reads what its document
is (`removal_item`): `meeting` for a transcript, `chat` for a chat, issue, change
request or email thread, `page` for another page whose turn map names who wrote its
blocks; for a decision, the document it cites, in the detail an admin reads. A document
action records it when an admin resolves the request, so it still names the item once
the purge worker has deleted every row of it. Any other request reads it from the newest
stored row of the namespace's own document, deleted or not, in one read of the page's
addresses no action recorded. It is `''` for a mirrored copy and for a purged document
whose action recorded none, and a replica one release behind serves none: the dashboard
and `loom reports` then name a Slack address a thread and any other item a meeting or
thread.

### Resolving a removal request

A removal request is resolved by what was done, sent as `resolution_action` on
`knowledge.reports.update`, never by a revision or a reference:

| `kind`             | Action    | `ref`                              | Stored state                                                                          |
| ------------------ | --------- | ---------------------------------- | ------------------------------------------------------------------------------------- |
| `excluded`         | `resolve` | empty                              | `resolved` when no live head is at the item's address, else refused                   |
| `deleted_for_good` | `resolve` | empty, or the `document` rule's id | `resolved` once the item's privacy removal record is `removed` or `purged`            |
| `rule_added`       | `resolve` | a `meeting` or `thread` rule's id  | as `deleted_for_good`                                                                 |
| `speaker_erasure`  | `resolve` | a speaker erasure's id             | `resolved` once the erasure completed with no document waiting on a hold              |
| `declined`         | `dismiss` | empty                              | `dismissed`; `reason` holds 1 to 500 characters the requester reads, and no other one |

Until what was done has finished, the request is stored `taken` with the calling admin as
assignee, and the requester reads that the item is being removed: a rule change's hour
(record `candidate`), a legal hold (record `deferred`), or an erasure that runs or waits
on a hold. The requester never reads why. The item a document action took out is the
report's target, or the meeting or thread a decision cites; the stored action holds its
address and what its newest stored row said it was (`discussion`, none once it was
purged), which the server sets and never serves.

| `reason`                         | The update is refused when                                                                                  |
| -------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| `reference_misplaced`            | a removal request is sent a revision or a reference                                                         |
| `resolution_action_missing`      | a removal request is resolved or dismissed without `resolution_action`                                      |
| `resolution_action_needs_action` | `resolution_action` is sent without an action                                                               |
| `resolution_action_mismatch`     | the action, the kind, `ref` and `reason` do not pair as the table above says                                |
| `not_a_removal_request`          | `resolution_action` is sent for another kind of report                                                      |
| `removal_not_recorded`           | Loom has not done the document action: a live head for `excluded`, no privacy removal record for the others |
| `speaker_erasure_unknown`        | no speaker erasure the caller reads with this id covers the namespace                                       |
| `speaker_erasure_failed`         | the erasure failed: resume it, or start one with `report_id`                                                |
| `evidence_misplaced`             | `request_evidence` is sent for a removal request, or its reporter adds evidence to it                       |

A declined request's `resolution_action.reason` is served on every read of the request,
list rows included, whatever the target's state, while `reason` is withheld from a
reader who cannot read the target now: the decline is the answer the requester filed
for, written to them, about an item Loom kept.

`removal_not_recorded` has one message for a live item, a restorable removal only and a
decision that cites no document, and `speaker_erasure_unknown` one message for an id that
is unknown, another org's, not a speaker erasure, not readable to the caller, or does not
cover the namespace. `release` clears the action with the assignee, so no finisher
resolves a request that is back in the queue, and `reopen` clears it with the rest of
the resolution. A removal request takes no evidence: what an admin did settles it, and a
request waiting for evidence would keep its action while no finisher reads it.

Each finisher writes the request's next version as its assignee, under the report's claim,
or under the Postgres authority over the head it read. A speaker erasure's finisher that
fails to write one request, such as a write fence not taken in time, logs it and goes on to
the next, since the erasure's hooks do not run again:

- `document_removals` calls `removal_requests.after_removals` once it writes privacy
  records `removed`, `purged` or `cancelled` (`privacy_remove`, `set_state` and each
  page of `cancel_candidates`). The requests taken until one of those addresses is
  removed are read by the address in their stored action; a record `removed` or
  `purged` resolves the request, and no privacy record left (the rule change was
  cancelled, or its sweep left the item) puts it back to its assignee with no action, so
  the requester reads no outcome. A failure of the hook is logged and the removal
  stands. Records of no privacy removal cost no read.
- A speaker saga that completes with no document waiting on a hold resolves the requests
  taken by the erasure (`after_saga`, after the `erasure.completed` receipt) and replaces
  the note with `[removed with the erasure]`, since the note may quote the person. A saga
  that completes with documents waiting instead records on each of its requests that it
  completed (`saga` in the stored action), and the release of its last wait resolves
  them (`after_waits_done`). The release reads the completion from the requests, not from
  the erasure's ledger row, whose TTL drops it after 90 days while a hold may keep a
  document for longer. A release can free the last wait of a saga still running its later
  steps; none of its requests records a completion yet, and the saga's own completion
  resolves them. The saga writes its completed row and the marks, then reads the waits;
  the release writes its done rows, then reads the marks and the waits; both read with
  sequential consistency, so whichever reads second finishes the requests. Each reads the
  requests an erasure took first, so an erasure that answers none reads no hold counts.
  A saga stays completed whatever this does.
- A speaker saga the recovery worker abandons for good hands each request taken for it
  back to its assignee with no action, after the abandonment's checkpoint, as a cancelled
  rule change does: the requester reads no outcome, and the admin acts on the request
  again. A saga run again after its abandonment (`loom erasure-re-verify --resume`) finds
  no request taken; the admin records it with **Done by an erasure of their words and items
  in NAMESPACE…** once it
  completes. A failure of the hand-back is noted on the recovery pass, and the
  abandonment stands.
- An update that stored `taken` reads again what it waits on once its version is written,
  since the finisher may have run between the update's read and its write and found
  nothing taken then. Both reads use sequential consistency (the erasure's status and
  its waits, or the item's removal record), so one of the two sees the other. An update
  that records an erasure completed with documents waiting stores the completion in its
  `taken` version, and one whose erasure completed held since its read records it then
  and reads the waits again, as the saga does. One whose erasure was abandoned since its
  read hands the request back, as the abandonment does. A failure
  of this read is logged and the update answers its `taken` version, which a finisher
  or the admin's next resolve settles.

`erasure.request` with `scope_type` `speaker` takes a `report_id`: the removal request,
open, taken or waiting for evidence in a namespace of the erasure, that the erasure answers.
The request is stored `taken` with the erasure's id before the saga is registered, and is
put back as it was read when the registration fails, a write that waits for the user
erasures run since that read. A request another erasure took is taken over, so the newer
erasure resolves it. A resolved or dismissed request, or one not in these namespaces, is
refused with `reason` `report_not_open`.

## Storage

`loom.knowledge_reports` is a `ReplacingMergeTree(version)` sorted by
`(org, namespace, report_id)`: submit writes version 1 and every change the next version
of the whole row, read with `FINAL` (`server/knowledge/store/reports.py`). Each change is
a read, then a write, under the report's claim (`leases.holding`), so two writers never
both build on the same version; the second is told to retry (503). Each version is
inserted synchronously and every read, the queue included, uses
`select_sequential_consistency`, so the next read on any replica sees it.

Under the Postgres authority a report is one row of the Postgres table
`loom.knowledge_reports`, its head (`server/knowledge/store/pg_reports.py`), and no claim
is taken. Submit inserts the head; a filing of the same report meets the insert's
primary-key conflict and answers the head it finds. Every change replaces the head only
while it is still at the version the change read, so a change that finds it moved reads it
again and decides again, until the wait a claim is given (5 s) has passed, then answers
with a 503. Each write is one transaction that holds the org's report lock shared
([erasure](#erasure)). The first boot under that authority copies each report's newest
ClickHouse version to its head (step `heads_copied:knowledge_reports`,
`server/knowledge/app/reports_boot.py`); a report holding text Postgres cannot store
outside its words, or a count past bigint, gets no head and is logged by its key. The
ClickHouse rows stay, frozen: no build writes them there, and the reports' ClickHouse
erasure steps still reach them. When a speaker erasure's finish replaces the note of a
copied request, the note in its frozen versions is rewritten first ([deletes and
mutations](clickhouse.md#deletes-and-mutations)).

Every read of `server/knowledge/store/reports.py` answers from the Postgres table there,
with the same arguments and rows. A page of `knowledge.reports.list`, and a fold with
`group_by`, walks one index in its order and applies the caller's other filters to the rows
it walked, at most `knowledge_reports_scan_cap` of them (20,000 by default, live): the
reporter's reports when the caller names one, else the assignee's, the reports at one
address, the open reports, and otherwise the whole queue (for a fold, its targeted reports).
A page's walk reads in the page's order, so a page cut at the cap holds the newest changes
of the walk's range; an address named without its kind is walked one kind at a time, each in
its index's order and at most the cap of each, and their union is cut at the cap. A walk
that stopped at the cap with rows left in its range answers `truncated`, and a fold's counts
are then floors. A filter the walk's index leads with, such as `reporter`, narrows the range
the cap applies to, so such a read stops at the cap only when that filter alone matches more
reports. The reads of the open reports below read the partial indexes of the open reports
alone, so their cost follows the reports that are open.

A removal request stores what it asks in `remove_what` and what was done in
`resolution_action`: the action as JSON with sorted keys (`kind`, `ref`, `reason`,
`address` and `discussion` for a document action, and `saga` `completed` on a speaker
erasure's action once its saga completed with documents waiting), empty on every other
report and while nothing was done (`server/knowledge/domain/reports.py`). Reads serve
the action without `address`, `discussion` or `saga`. The finishers find the requests
they settle with `taken_by_erasure` and `taken_by_document`, which read the org's or the
namespace's taken removal requests by a field of the action, 100 at a time in key order,
each page after the last request of the one before, so a request a finisher could not
claim is read once. A release finds the erasures whose requests record a completion with
`completed_taking`. All three read with `FINAL` and sequential consistency.

The [search](#the-search-a-report-names) a report names is one `String` column,
`search`: the reference as compact JSON with each hit's `recorded` mark, and empty for a
report with none. Every version of the report carries the text of version 1, and a text
that does not parse reads as no search (`parse_search`). The column leaves with the
report's row in its reporter's and its namespace's erasure; the scrub of a maintainer's
words does not change it.

Server code outside the report ops that needs a namespace's open reports reads them
through two functions of `server/knowledge/app/report_counts.py` and issues no statement
of its own. Erasure is the one other reader and writer of the table (below).
`open_report_counts` answers a namespace's open reports by kind and when the oldest was
filed, in one statement. `reported_targets` answers the memory rows and documents with an
open `incorrect` or `outdated` report, most reported first, up to a cap, and says when
more exist. A memory row is the agent, user, session and key the report stored. A
document says whether the namespace itself holds one at the reported address, a deleted
one included (`held`): the function reads that from the document store a slice of
addresses at a time, after leaving out a copy of an assigned source nobody verified
within the bound
([copies of a connection nobody verified](document-sources.md#copies-of-a-connection-nobody-verified)).
Open is `open`, `taken` or `needs_evidence` (`OPEN_STATES` in
`server/knowledge/domain/reports.py`). Both read with `FINAL` and sequential consistency,
answer no word of a report and no address of a mirrored copy, and raise when the read
fails. ClickHouse-only, each reads the namespace's range of the sort key, closed reports
included, so its cost follows the reports the namespace holds, not the reports that are
open. Under the Postgres authority `reported_targets` counts the newest
`knowledge_reports_scan_cap` open `incorrect` and `outdated` reports, and says more exist
when more are open, since its counts and its order are then those of the reports it read.

[`curator.status`](curator.md#flagged) is one such reader: its `flagged` section lists
the accepted fact at each reported memory row as a `problem_reported` finding, the
reported documents the namespace holds, and the counts by kind. It shows an address only
where `held` is true, and lists none when more exist (`too_large`).

The curator's pass is the one reader of a report's words outside the report's own
operations. In a namespace whose mode is `assist`, `open_missing` reads the id, the
`problem` and the filing time of at most 10 reports a pass: `missing` reports with no
target, in the state `open` or `taken`, chosen by a hash of the report's id and the pass's
UTC date and returned oldest filed first, in one statement with `FINAL` and sequential
consistency (under the Postgres authority another hash of the two, stable for the day as
well). The pass may draft an answer to such a report from a shared document of the
namespace, as a candidate its administrators review ([a report as a
question](curator.md#a-report-as-a-question)). The draft names the report by id and holds
none of its words, and no pass reads a report in another mode.

The pass's correction step is its other read of a report's words, in the same mode.
`latest_many` reads, in one statement by id, the newest open `incorrect` or `outdated`
report on each memory row among the namespace's first 20 reported targets, and the step
keeps the reports that are still open. For a fact it takes up, the step sends the first
600 characters of the report's words to the embedder with its search of the namespace's
shared documents, and shows a model the words whole. Words that read as `high` are sent
to neither ([prepared corrections](curator.md#prepared-corrections)). The plan the step
prepares names the report by id, as its support and as the report it resolves, and holds
none of its words.

The namespace worklist is one such reader
([reports in the worklist](../features/namespaces-and-sharing.md#reports-in-the-worklist)):
its `report` kind, listed to an admin, takes its total from `open_report_counts` and its
entries from the queue's list statement, with the three open states, ordered by filing
time, oldest first (`list_reports` with `oldest_first`), bounded by the call's limit
(`server/knowledge/app/worklist.py`). It then reads which of the listed reports'
documents the namespace itself holds, deleted ones included, and names the address of
those alone: it prepares no mirror plan, serves no proof and names no mirrored copy. A
copy of an assigned source nobody verified within the bound is left out before the read
([copies of a connection nobody verified](document-sources.md#copies-of-a-connection-nobody-verified)),
so its report lists with no address. An entry holds the report's id, kind, state and
filing time and no word of the report. One read of the kind answers every call that
asked for it while another ran, and each of those answers lists the `degraded` notes the
read made, such as `knowledge: copy_stamps_unread`.

A resolution is four columns, written together by a resolve and cleared together by a
reopen. `resolution_revision` holds the target's corrected revision for a report about a
target, and the revision the server read at the reference for a report with no target.
`resolution_kind`, `resolution_key` and `resolution_agent` hold that reference and are
empty on every other row, including a row whose `resolution_revision` holds the words of
a worded resolution. A link and added evidence build on the stored row, so they
carry all four forward.

Every version carries the `actor` and `source_class` of the write that made it, stamped by
the server from the token (`writer_actor`, `source_class_for(default="asserted")`), never
from the body: a maintainer's change names the maintainer, added evidence the reporter.
`written_by` holds the person that token stands for, folded as the reporter is, so a
service account's version names its creator while its `actor` names the account. With
auth off the writer is the agent that filed the report, or `-` for an update. A review
draft, which a person's `wrong` label on an assistant answer files, carries the server's
own `actor` `process:answer-feedback` with `source_class` `derived`, while its reporter
and `written_by` name the labeler
([review drafts](assistant.md#review-drafts-and-answer-reports)).

## Read scope

A token bounded below the namespace (`read_scope` `own_user` or `own_session`) cannot call
`knowledge.reports.*` (`NARROW_REFUSED_PREFIXES` in `server/identity/domain/read_scope.py`):
the queue and a report hold other people's words. That includes the list of the caller's
own reports.

## Erasure

A user erasure deletes every version of the reports the user filed, as reporter or under
their `user_id`, by the same spellings it erases knowledge gaps with. On the reports the
user maintained it clears, in every version, what names them or is their words: the
assignee, the writer's `actor` and `written_by` (matched on `written_by`, so a write
through the user's service account or as an end user is found), a `reason`, and the worded
resolution of a report with no target: a `resolution_revision` beside an empty
`resolution_kind`, which are the words of the maintainer `reason_by` names. `reason_by`
names who wrote those words, since later versions carry them forward under another writer,
such as a maintainer who only links a related report. A resolution the server checked
stays: a target's revision number, and a reference with the revision read at it. A
reference is an address, as `target_key` is: it holds none of the item's text and stays
when the item it names is deleted or erased. A `memory` reference names a row stored under
no user. A `document` or `shared` reference can name a document a user wrote or a shared
copy promoted from a user's row, and that user's erasure removes the item and keeps the
address. What a reference's author wrote beside it is the `reason`, which is cleared. A
declined removal request's action holds the decliner's words as `reason` does: the scrub
keeps its kind, `declined`, and clears the words. The reporter's words stay
(`delete_knowledge_reports_by_user` in `server/erasure/store/steps_ledgers.py`). A removal
request leaves with its requester's erasure, as every report they filed does, and the note
of one a speaker erasure resolves is replaced as it resolves. A namespace erasure deletes
the namespace's reports. The residue census counts both scopes. A drafted answer to a
report leaves with it: the review queue's step, which runs after the reports are deleted,
deletes a draft that waits and blanks the text of a decided one whose report no longer
exists, and the census counts one that stayed ([redaction and
erasure](curator.md#redaction-and-erasure)). Both read the reports for it with
`select_sequential_consistency`: a replica behind an acknowledged report would take the
draft that answers it for one whose report is gone. Under the Postgres authority the step
reads them from the reports' Postgres table, on its own connection. The steps and the
census count reports with `select_sequential_consistency`: on a replica that has not
fetched an acknowledged report, a count of zero would skip the step's mutation and record
no residue. Under the Postgres authority the step `pg_reports.delete`
(`server/erasure/store/steps_pg.py`) does the same to the reports' Postgres table after the
ClickHouse step, a page per transaction that holds the org's report lock
(`pg.REPORTS_LOCK_KEY`) alone; a caller of the table's writes
(`server/knowledge/store/pg_reports.py`) must hold it shared. A page stops at
`pg_erasure_page_rows` rows and at 16 MiB of the stored size of what it removes, so such a
writer waits for one bounded page. A user's pages, and the residue census and
`loom reconcile` when they count a user's reports, read only the reports that name the user,
through the GIN index on `person_keys`: `<org>/<name>` for the reporter, the user id, the
assignee, `reason_by` and `written_by`, lower-cased, which every write of a row sets. The
read stays on that index whatever share of the table names the user. A user erasure clears
names in place and keeps the version, so a writer builds its change from a head it read
after it started: the version of an earlier read cannot show that it is stale. The
ClickHouse steps take no write fence under that authority: no build writes the ClickHouse
table there, so the rows they reach are the frozen ones the first boot copied. Deleting a
memory, a document or a source deletes no report: a report copies nothing from its target,
which then reads as gone, so only the reporter reads the report's words. A reference to the
deleted item stays too: its kind, key, agent and revision are served as stored, since
nothing reads the item again.

Each write takes the org's durable write fence (`writer_lease_name` in
`server/knowledge/domain/reports.py`), which both report erasure steps take too. Inside it,
while an erasure is unfinished, or has finished since the request started (`erasure_since`,
as knowledge gaps use), that reaches the report's namespace, its reporter, its user, its
assignee, the author of a reason the write carries forward or the writing maintainer,
submit, update and evidence answer 409 `ERASURE_RUNNING`. An insert whose outcome is
unknown, a cancelled send included, keeps the fence until its send bound passes, so an
erasure step never runs before a version that may still land.

Under the Postgres authority a write takes no fence. It runs in one transaction that takes
the org's report lock shared, reads the erasure ledger on its connection with the same
rule, and writes (`record_writes.committed`), so it sends Postgres statements alone while
it holds the lock. A wait for the lock, or for a head another write holds, past
`pg_commit_lock_timeout_ms` answers 503 with a retry. While a user erasure is open the
check reads the spellings of the people the write names from the directory on the same
connection, and a directory that cannot be read answers 409 as an erasure does.

## Rolling upgrades

An older build's erasure saga has no step for `loom.knowledge_reports`, so no report is
written while such a replica serves: while any live replica of any deployment kind
sharing the database has a schema below the migration that adds the table, or no
heartbeat can be read, submit, update and evidence answer 503
(`every_replica_stores_reports` in `server/knowledge/app/reports.py`), as knowledge gaps
do ([rolling upgrades](rolling-upgrades.md)). Before a rollback, the
operator deletes the table's rows, and again once every process of this build has
exited and the send bound has passed since the last one exited (`send_bound_s` in
`server/core/rmt_carry.py`, 80 s by default).

The list's person filters and the fields below store nothing, so they need no gate. A
replica one release behind ignores `assigned_to_me` and `filed_by_me` and names them in
`ignored_args`, so an admin is answered the unfiltered queue there; it answers no
`truncated`, answers `knowledge.reports.get` without `filed_by_me` and the target's
identity, and refuses a caller below admin with 403. A client that sends a person filter
reads `ignored_args`, and reads an absent `filed_by_me` or `truncated` as not known.

`group_by` and `target_version` store nothing either. A replica one release behind
ignores both and names them in `ignored_args`: sent `group_by` it answers the flat list
and no `targets`, and sent `target_version` it answers the reports about every revision
of the item. A client that sends either reads `ignored_args` before it reads the answer
as a fold or as the reports of one revision.

The accepted check of a resolve stores nothing and reads no new field, so it needs no
gate either. A replica one release behind resolves a memory report with any newer head
revision and sends no `reason` with a refusal; a client reads a 422 without `reason` as
not a refusal of the resolution.

A reference is three columns that migration `149_knowledge_report_resolution.sql` adds.
A report's row is replaced whole and each build names the columns it writes, so a replica
below that migration would write a report's next version without them. While any live
replica of any deployment kind sharing the database is below it, or no heartbeat can be
read, a resolve of a report with no target answers 503 with `retry_after_s` 30
(`_require_fleet` in `server/knowledge/app/reports.py`), after the field rules and the
state check and before the item is read. A resolve of a report about a target and every
other action are not held. A replica one release behind has no field for the reference:
sent one with a resolve, it refuses the resolve for its missing `resolution_revision` and
stores nothing; sent one beside another action, it applies the action and names the
three fields in `ignored_args`. Until the last such replica is gone it still resolves a
report with no target with words, and that row is served as stored. After a rollback an
older build serves a reference's revision without its kind, key and agent, its next
write of that report drops the three and keeps the revision's digits, which then read as
a worded resolution, and its erasure of the maintainer who wrote the report's reason
clears that revision
([rolling upgrades](rolling-upgrades.md#the-rules), rule 121).

The [search](#the-search-a-report-names) a report names is the `search` column that
migration `192_knowledge_report_search.sql` adds, and the same rule holds it. While any
live replica of any deployment kind sharing the database is below that migration, or no
heartbeat can be read, a submit that sends `search` answers 503 with `retry_after_s` 30,
after the field rules and the check for a repeat and before the read record is read. A
submit with no `search`, and a repeat of a report already filed, are not held. A replica
one release behind has no field for the search: it files the report without it and names
`search` in `ignored_args`, and a repeat that reaches a replica of this build then
returns that report, with no search. Such a replica serves a report that holds a search
without it, and its next write of that report, a take or added evidence, stores the
version without the column, so the search is gone from then on. The same holds after a
rollback.

A removal request is the kind `remove` and the columns `resolution_action` and
`remove_what` that migration `262_report_resolution_action.sql` adds. While any live
replica of any deployment kind sharing the database is below it, or no heartbeat can be
read, `knowledge.reports.request_removal`, an update that sends `resolution_action` and
an `erasure.request` that sends `report_id` answer 503 with `retry_after_s` 30
(`require_fleet`), so no replica that would drop the columns or answer 500 on the kind
serves beside a stored request. A replica one release behind has no such op, refuses
`resolution_action` on `knowledge.reports.update` with 422 `UNKNOWN_ARGUMENT` and writes
nothing, and ignores `report_id` on `erasure.request` and names it in `ignored_args`:
the erasure runs and the request stays as it was, and an admin resolves it with
**Done by an erasure of their words and items in NAMESPACE…** or
`loom reports resolve --removal speaker_erasure`. After
a rollback an older build answers 500 on a list that holds a removal request; the
operator deletes the rows of kind `remove` first, as rule 3 says
([rolling upgrades](rolling-upgrades.md#the-rules), rule 394).

A `schema_check:` reference is a value in the stored evidence list and needs no gate:
nothing a replica stores or erases depends on it. A replica one release behind refuses
the reference on `knowledge.reports.submit` with a 422, serves a report that holds one
without it, and refuses `knowledge.reports.evidence` on such a report with a 422, since
it checks the stored list together with the added one. A retry that reaches a replica of
this build is served. After a rollback an older build serves such a report without the
reference, and the reporter cannot add evidence to it there (rule 145).

## Dashboard

The dashboard files a report from three controls: **Report a problem…**, on a memory, a
document opened on the Documents page, a document passage, a row of a run's read list and a
definition on the Review queue's Definitions tab, and as **Report this result…** in a
**Schema check** section whose check is in state `drift`; **Report missing knowledge…**,
under a search on the Recall page and beside the count of the Documents page's **Find a
passage**; and a correction request in the stewardship review dialog.

**Report a problem…** opens one dialog wherever it is pressed. It takes the kind
(`incorrect` or `outdated`), what is wrong and, optionally, what the item should say, and
sends one `knowledge.reports.submit` and no other write. The report is filed in the
namespace that holds the item, which is not always the namespace the page reads: a
passage found in another place and an item a run read in another namespace are reported
there, and the control is unavailable, with the role it needs, to a person who is not a
writer of that namespace. What names the revision depends on where the dialog opens:

| Opened from                                           | The report names                                                                                                                                                                                                                                                                                      |
| ----------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A memory's **More** menu                              | The row on screen under its identity tuple, with the `version_text` and `content_sha256` the drawer's `memory.get` served. The dialog reads nothing.                                                                                                                                                  |
| A hit of the Documents page's **Find a passage**      | The revision the hit cites, and the `doc_id` the dialog reads with `knowledge.get` in the hit's namespace, since a hit carries none.                                                                                                                                                                  |
| A row of a run's **What this run read**               | The item as it reads now: the dialog reads it with `memory.get` (under every agent) or `knowledge.get` and sends that revision, with the run's id as `run_id` when the run's namespace holds the item.                                                                                                |
| A definition on the **Definitions** tab               | The row saved for the whole namespace (agent, user and session `-`) at the text on screen: the dialog reads it with `memory.get`, files nothing when its `content_sha256` is not the claim's, and sends that read's `version_text`.                                                                   |
| A document's preview on the Documents page            | The `doc_id` and the revision the preview's `knowledge.get` served, which at a record time, or for a revision picked in the preview, are those of that read. The dialog reads nothing. While the preview holds no document, the dialog reads it with `knowledge.get` and names the revision it finds. |
| **Report this result…** in a **Schema check** section | What the section's host names, the document's preview or the memory's drawer, as in their rows, with `evidence` `schema_check:<result id>` of the newest result.                                                                                                                                      |

A memory's version is sent as the decimal text the read served and never passes through a
number. A report names a run of its own namespace, and the server refuses another's as
not found, so a report filed in a namespace other than the run's sends no `run_id`. From
a run's read list the dialog says that the report is about the item as it reads now, and
for a document that it changed since the run read it when the revision the dialog read is
not among those the run was served. It says the first alone for a document with a read on
record without its revision, since that read may be of the revision the document has now,
and for every memory: a memory's recorded version can be its search document's or a
shared copy's ([the version and the hash](read-receipts.md#the-version-and-the-hash)),
which `memory.get` never serves, so it cannot show that the memory changed. The report
names the item as it reads now for the same reason, and because the read record holds no
`doc_id`: the record cannot name what a report is about. A row with no revision listed,
and a row that is neither a memory nor a document, offers no report. An item that the
read no longer finds shows that it is gone and files nothing.

Opened from a **Schema check** section, the dialog says that the report cites the schema
check result on screen, and a result the server does not find under the report's own item
is refused 422 in the server's words. At a record time the preview offers the control
only once it holds the document of that time.

The dialog sends an `Idempotency-Key` that it keeps for as long as the words stay the
same, so a second press and a retry after a failure file nothing more; other words take
another key. It then says what the answer's `state` means. `open` reads "Problem report
filed" and `taken` or `needs_evidence` reads "You already reported this", each with a
link to the report on the Reports tab of the namespace it was filed in. `resolved` or
`dismissed` says that nothing was filed, because a report in these words is closed, and
keeps the form for other words. A 409 `PRECONDITION_FAILED` says that the item changed
and files nothing: the dialog does not read the item again to send a newer revision, and
the revision on screen cannot be sent again. Any other refusal is one alert under the
form, which keeps what was typed. A server that does not serve the op answers 404 with no
error code, and the dialog then says that reports are not available on the deployment.

**Report missing knowledge…** is offered under a Recall search whose ranked answer
abstained, or that found no row by meaning or by words, unless the caller's private
notes are its only rows. It opens the same dialog with no item: the dialog asks what is
missing, reads nothing and sends one `knowledge.reports.submit` with `kind` `missing`,
no target, and [`search`](#the-search-a-report-names) built from that answer: the
`X-Request-Id` of the search's response, `op` `memory.search`, the answer's
`abstain_code`, `term_leg`, `retrieval_risk` and up to 8 `degraded` entries, and up to
20 of the memories the answer served, each with the `version_text` the search read. The
query is in no field. The report is filed in the namespace the search read. No entry is
offered for a search at another time, for a ranked search that failed, or for an answer
whose response carried no request id.

The Documents page's **Find a passage** offers the same control beside the count of a passage
search whose answer is on screen and whose response carried a request id, with passages
or with none. Its `search` holds the `X-Request-Id` of that response, `op`
`knowledge.search`, up to 8 `degraded` entries and up to 20 of the documents the answer
served, one hit a document, each with its address and the revision the passage was read
from, and no verdict field. The query and the filters are in no field. The report is
filed in the namespace searched. A collection's search, the collections inside it
included, is one place, and its report names only the collection's own hits: a hit's
address names no namespace, so a hit of a collection inside would read as the collection's
document of that address. In a search of several places the control is unavailable and
says to search one place. No entry is offered for a search at a record time, after a
search that failed, or for an answer whose response carried no request id.

A correction request in the [stewardship](stewardship.md#reviewing) review dialog
submits an `incorrect` report in
the reviewer's words, then records the review, so a refused report records no review. A
memory's report names the `version_text` and `content_sha256` that `memory.get` served
with the text on screen, under the shared row's identity tuple. A document's names the
`doc_id` and revision that `knowledge.get` served and no hash, since the `doc_id` alone
names the write that was read. A 409 `PRECONDITION_FAILED` reads the content again before
anything is recorded. Words the reviewer filed about the item before answer with that
report: when it is `resolved` or `dismissed` the dialog records no review and asks what is
wrong now, since other words file a new report. A server that does not serve the op
answers 404 with no error code: the dialog then says reports are unavailable and records
the review alone on the next press, while the op's own 404 `RESOURCE_NOT_FOUND` is shown
as a refusal.

The Reports tab of the Review queue lists reports with `knowledge.reports.list` and opens
one with `knowledge.reports.get`. An admin sees the namespace's reports and
anyone else the reports they filed: the server decides which, and the tab draws the rows
it answers, in its order. The filters by state, by kind, to the caller's own assignments
(`assigned_to_me`, offered to an admin), to the reports the caller filed (`filed_by_me`,
offered to an admin) and to one item all run in the server's statement.
The tab asks for 200 reports, and when the answer says more match (`truncated`) it says
that the 200 changed most recently are shown. The caller's role chooses only words and
whether the two person filters are offered: a caller the dashboard knows is below admin
reads the heading **Reports you filed**, and a caller whose role only the server knows
reads no heading. A read the server refuses with 403 replaces the tab with the server's
words. A refused read that carried either person filter is the exception, since the
server resolves the caller's person only for those two filters: the tab turns both off,
shows the server's words beside the filters and reads the queue without them.

`/admin/review_queue?tab=reports&report=<id>` opens one report, and
`/admin/review_queue?tab=reports&key=<target key>`, the key percent-encoded, lists the
reports about one item. A report that does not exist and one the caller may not read get
one notice above the list and no dialog. A namespace switch drops both keys.

A switch above the table chooses between **List** and **By revision**. By revision reads
the fold (`group_by: ["target"]`) under the filters in force and draws the rows the
server answers, in its order, 50 at a time: the item, the revision (a memory's as the
time it was written), the counts of reports, reporters and runs, and the time of the
last report. The tab asks for 200 revisions and says when more match. A row's item opens
the list filtered to that revision, with the row's `target_kind`, `target_key` and
`target_version_text` sent as `target_version`, under a chip that names the item and the
revision and removes the filter. A row with no address shows its counts and opens
nothing. A fold refused with 403 while a person filter is on turns both person filters
off, as the list does, and any other failed read shows a failure with Retry in the rows'
place. The view is offered to every caller the list is, since the server folds a
caller's own reports, and it loads with the Reports tab, outside the dashboard's entry
chunk. In front of a replica one release behind, the view says it is not available until
the upgrade finishes and draws no row, and an opened revision's filter is dropped with
those words above the list.

The report dialog shows the item, the revision reported (a memory's as the time it was
written, read from `target_version_text`), who filed and who took the report, the
evidence references and the related reports, each of which opens in the same dialog. A
banner says when the item changed after the report was filed, and another when it was
deleted or the caller cannot read it. A resolved report with no target shows what it was
resolved with: the memory, shared memory or document the reference names, a memory row's
agent, and the revision the server read there, a memory's as the time it was written.
The reference's key opens the item: a `memory` reference the row under its agent and no
user or session, a `document` reference the document on the Documents page. No op serves a
shared copy by its key, so a `shared` reference opens the memory at the key under any
agent, which its tooltip says.
Where the server left out the reporter's words and
the maintainer's reason, the dialog says why: the item cannot be read, or the document
changed since the report was filed. A memory opens in the memory drawer under the
identity tuple the read answered, and a document the caller reads opens on the Documents page.

Under the related reports the dialog lists the corrections opened on the report, read
with `knowledge.corrections.list` (`report_id`, 20 rows) under the caller's token, so an
admin reads the namespace's and anyone else their own. An id opens the correction under
**Reports** → **Corrections**. Past 20 a link opens that view filtered to the report
(`for_report`).
A failed read says so with Retry and never reads as none, and below `writer` the section
names the role and reads nothing. The resolve dialog and the dismiss form say when a
listed correction is open. The run and a `run:` evidence reference link to the Runs page.

A report that names a [search](#the-search-a-report-names) shows it under the reporter's
words, headed **What the search answered, as the caller reported it**: the operation,
the request id with a button that copies it, the verdict codes and `degraded` entries
that were sent, and the hits the server served this reader, each with its kind, key and
revision. A hit stored `recorded: true` reads **In the read record**. A line under the
list says why a hit can be unmarked and that hits the reader may not know are left out,
and a report with no hit to show reads **No hits to show.**, which does not say that the
caller named none. No control of the dashboard files a search with a report.

In front of a replica one release behind, the tab turns off a person filter the answer
names in `ignored_args` and says it is not available until the upgrade finishes, shows no
line about a cut list, and shows a memory's key without a link.

Under the report's facts the dialog holds the acts on it, a row of buttons and at most
one open form:

| Control               | Offered when the report is                                                      | Sends                                                                                                   |
| --------------------- | ------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| Take                  | `open` or `needs_evidence`                                                      | `knowledge.reports.update` with `action: "take"`                                                        |
| Release               | `taken`                                                                         | `action: "release"`                                                                                     |
| Ask for evidence      | `open`, `taken` or `needs_evidence`                                             | `action: "request_evidence"` and the `reason` typed                                                     |
| Resolve               | `open`, `taken` or `needs_evidence`                                             | `action: "resolve"` with the revision read, or a reference, and the `reason` typed when a note is given |
| Dismiss               | `open`, `taken` or `needs_evidence`                                             | `action: "dismiss"` and the `reason` typed                                                              |
| Reopen                | `resolved` or `dismissed`                                                       | `action: "reopen"` and the `reason` typed                                                               |
| Link a related report | any state                                                                       | `related` with the one id typed and no `action`                                                         |
| Add a suite case…     | any state                                                                       | nothing to the report: it lists the namespace's suites and opens one's page on a new case that names it |
| Add evidence          | `open`, `taken` or `needs_evidence`, and the read answered `filed_by_me` `true` | `knowledge.reports.evidence` with one reference, `run:<id>` typed                                       |

The server holds every rule: the dialog leaves out a button the state would refuse and
decides nothing else. Take is not offered on a taken report, where it would write a
version that changes nothing for its assignee: taking a report another admin holds is
Release, then Take. The seven maintainer controls take the role of
`knowledge.reports.update`; for a caller below admin they stay in view, unavailable, with
the role they need. Add a suite case… takes the role of `knowledge.suites.list`, admin as
well, and stays in view the same way. Add evidence shows only for a report the server says the caller filed,
and compares no name: in front of a replica one release behind, which does not answer
`filed_by_me`, it is not offered. An admin who filed the report also chooses between a run,
a knowledge gap, which sends `gap:<id>`, and a reflection, which sends `reflection:<id>`.
A pasted reference of the chosen kind loses its
prefix once, which a hint under the field says, and an id that is not 1 to 128 letters,
digits, `.`, `_`, `:` or `-` is said under the field and not sent. A reason is sent
trimmed, and its form sends nothing while the field holds only white space. The dismiss
form of a report whose item cannot be read says that the reason will not be shown while
the item is gone.

Every `knowledge.reports.update` the dialog sends names `expected_version`, the version
of the report on screen. One write runs at a time: the button pressed is busy, and a
second press sends nothing. Until the write ends every other button of the row, and the
open form's Cancel and send buttons, stay in reach of the keyboard, unavailable, with the
reason as their description; the form's field is read-only and the choice of the
reference's kind is disabled. After a write the form that was sent closes, a toast says
what was done, and the dialog reads the report again and the tab its list: nothing is
drawn ahead of the server's answer. A form that was open beside Take or Release stays,
with its text, while the report still offers its action.

A refusal is one alert under the form: the act that was refused, then the server's words.
The dialog stays open on every refusal but a 404:

- 409 `PRECONDITION_FAILED`: the report was changed by someone else. The dialog reads it
  again, shows it and says "This report changed elsewhere. Check it and try again." in
  the refusal's place, and the tab reads its list again. Nothing is sent again. The form
  keeps its text when the report still offers the action and closes otherwise.
- 503 `OVERLOADED` and 409 `ERASURE_RUNNING`: the server's words and its wait, with the
  form and its text kept. The dialog does not send again by itself, and does not read the
  report again, so a press after another person's change is refused as a stale read and
  that change is shown first.
- 422 `VALIDATION_FAILED` and 403 from `knowledge.reports.update`: the server's words,
  with the form kept and the report on screen as it was read.
- 422 `VALIDATION_FAILED` from `knowledge.reports.evidence`: the server's words, and the
  dialog reads the report again and the tab its list. The call names no version, so only
  a read shows whether the report is still open: one that was dismissed or resolved
  meanwhile is shown as it is, without Add evidence, and one that is still open keeps the
  form and the id typed.
- 404 `RESOURCE_NOT_FOUND`: the dialog reads the report again and the tab its list. The
  notice for a report that is not there takes the dialog's place, and the form goes with
  it.

An answer that arrives after the dialog was closed, or after another report was opened in
it, shows nothing: no toast and no refusal. After a write that was made the tab still
reads its list again.

Resolve opens a second dialog over the report, in the form the report's target chooses.
For a report about a memory or a document it reads the item once, as the caller: a memory
with `memory.get` under the identity tuple the report serves (`target_agent`,
`target_user_id`, `target_session_id`), a document with `knowledge.get` at its address.
It shows the reported revision beside the one readers are served now and sends the served
one as `resolution_revision`, a memory's as the `version_text` the read answered and a
document's as its revision number, so nobody types a revision. The read is the caller's
own: it is recorded as any read of the item is, a memory of sensitivity `high` writes its
sensitive-read audit row, and the dialog shows no content of the item. The dialog sends
nothing, and says why, when the read fails, answers no row, answers a row under another
identity tuple (`memory.get` may answer the same user's row under another agent) or
carries no exact revision; a failed read has a Retry. It compares the served revision
with the reported one as text, for equality only, and sends nothing for an item that has
not changed. Whether a revision is newer, served and accepted stays the server's rule.

For a report with no target the dialog asks what now holds the knowledge: a memory, by
its key and its agent, or a document, by its address. A memory with no agent is sent as
`resolution_kind: "shared"`, one with an agent as `memory` with `resolution_agent`, and a
document as `document`. The key is sent trimmed, an empty one is said under its field and
not sent, and no `resolution_revision` is sent. The dialog reads nothing first, so it
confirms no key: the server reads the item.

Both forms take an optional note, sent trimmed as `reason` when it is not empty and kept
through a refusal.

Resolve is unavailable, with the reason as its description, on a report whose item the
caller cannot read (`target_readable` is `false`, one answer for a deleted item and for
one the caller may not read) and on a memory report served without `target_agent`, which
is what a replica one release behind answers.

A refused resolve is one alert in the resolve dialog, which stays open with what was
typed. A 422 whose `reason` the dashboard has words for shows those words, from the one
map every surface that sends a resolve reads (`frontend/src/lib/reportReasons.ts`); a
test fails when the server declares a code the map does not list. Any other refusal shows
the server's message. After `not_served_revision` the dialog reads the item again and
sends nothing. A reference refused with `revision_missing` can only come from a replica
one release behind, which drops the reference's fields, so the dialog says the deployment
is being upgraded. 503 `OVERLOADED` and 409 `ERASURE_RUNNING` show the server's words and
keep the fields. After 409 `PRECONDITION_FAILED` the report is read again: while it still
offers Resolve the resolve dialog stays and its next press names the new version, and
otherwise it closes and the line stands under the report's controls. A 404 closes the
resolve dialog, and the report's read shows the notice. After a resolve the resolve
dialog closes, a toast says "Resolved", and the report and the list are read again.

### Removal requests in the dashboard

**Ask to remove…** shows in the Documents page's preview of a meeting transcript or a chat,
issue, change request or email thread, from the server's discussion fields, and of a page
of a page store (`synced_from.kind` `notion`), whose turn map names who wrote its blocks,
on the namespace's own copy only: a mirrored copy, served without properties, is removed
where its source is held. It also shows in
the row menu of a transcript of one of the namespace's recording sources and of a Slack
thread, which their sources write into the namespace itself, and in a memory's **More**
menu on a decision mined from a meeting or a chat. Neither the preview nor a row offers it
on a repository's trunk or at a record time. It takes the viewer role on the namespace. Its
dialog asks what to remove (**Remove my words from Loom**, the default, or **Keep this
meeting out of Loom**, a thread's and a page's in their words), takes an optional note, says that the
request goes to the namespace's admins with the requester's name and email, and sends
one `knowledge.reports.request_removal`. A toast that stays links to **Reports you
filed**, the Reports tab with Filed by me on (`filed=me` in the address, dropped once
read). A 404 says that the item cannot be read any more and that nothing was sent.

A removal request reads **Removal request** as its kind, and its row names what it asks
and the address (`remove my words · <address>`, or `remove this thread · <address>` for a
chat, issue, change request or email thread, `remove this page · <address>` for a page).
The requester's rows and dialog show
what was done, dated by the version that wrote it: being removed while the request is
taken by a document action or an erasure, then done; for an exclusion, out of Loom's
search and agents, never removed; or the decliner's reason. A request whose change was
cancelled shows nothing. No line says that a request waits on a legal hold; the line of
a request an erasure of the requester's words resolved ends: "Copies a legal hold keeps in
the namespaces this erasure covered are removed when the hold is released."

For an admin the dialog shows the requester's email, the document a decision cites
(which opens it), the note in place of the problem, and, while the request is open, these
in place of Resolve and Dismiss:

| Control                                                   | What it does                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| --------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Preview their words and items in NAMESPACE                | opens the Erasures tab of Holds and erasures on a speaker preview of the requester's email, and the erasure it starts names the request as `report_id`. A requester with no verified email gets a line that says to add their email or Slack member ID in the preview.                                                                                                                                                                                       |
| Exclude from its source…                                  | for a document of a source: the Documents page's exclusion of the item. The `document` rule's dry run opens the exclusion dialog on deleting for good; a rule the admin adds records `rule_added`, deleting for good `deleted_for_good`, and a source that takes no rules the restorable exclusion, recorded as `excluded`. On a Slack thread, deleting for good adds the `document` rule, which matches the thread at its address as a `thread` rule would. |
| Done by an erasure of their words and items in NAMESPACE… | lists the namespace's ten newest speaker erasures among the org's 1,000 newest erasures, read 100 at a time, and records the one chosen as `speaker_erasure`; when the search stops at 1,000 it says that older erasures are not listed.                                                                                                                                                                                                                     |
| Decline…                                                  | a reason of 1 to 500 characters, sent as `declined` with `action: "dismiss"`.                                                                                                                                                                                                                                                                                                                                                                                |

A request stored `taken` says what it waits on: the erasure, or Loom's removal of the
item. A refusal shows the server's words, and a stale read reads the report again as the
other acts do. Take, Release, Reopen and Link a related report stay as they are for every
report.

Every act above can also be done through the API, the SDKs and `loom call`
([work the report queue](../guides/without-the-dashboard.md#work-the-report-queue)).
