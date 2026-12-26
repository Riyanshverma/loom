# Source governance

A namespace admin sets how long a source's documents live: its retention, in days after
each item's own time (a meeting's start, a document's last change). A change that deletes
stored documents is previewed, confirmed with the source's name, and waits one hour as a
pending change anyone with the admin role can cancel. Once it applies, the documents past
retention are deleted for good with the decisions mined only from them, and the source
never fetches them again.

A namespace admin also adds exclusion rules: a typed rule (a title, an attendee, a
meeting series, one occurrence, one document, an author, a label, a container, a path, a
length) keeps matching items out before they are fetched, or a length rule before they
are written, and deletes the stored items it matches for good. A person removes one
document for good with a `document` rule, or a whole source with its documents
([removing a source for good](#removing-a-source-for-good)); each records why and who
asked.

This page covers the controls, change and rule tables, the preview and its hash, the
pending change, a source assigned to a worker, exclusion rules, the sync gate that keeps
items out before a fetch, the governance pass, a recording source's follow-the-store,
the blocked sync state, the rolling-upgrade gate, both memory authorities, what removing
a source does and removing one for good. The
documents a removal leaves and how they are purged is
[decision lineage](decision-lineage.md#purge); legal holds are
[legal holds](legal-holds.md).

## Tables

| Table                         | Key                                                                 | Holds                                                                                                                                                                                                                                |
| ----------------------------- | ------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `knowledge_source_controls`   | `(org, namespace, source_name)`, RMT(version)                       | a served or assigned source's retention, its scope, the explicit scope the person sent, a recording source's `recording_links` switch, an assigned source's first-run window (`backfill_days`), and the source id it was written for |
| `knowledge_source_changes`    | `(org, namespace, source_name, change_id)`, RMT(version)            | each confirmed change: its cause, state (`pending`, `cancelled`, `applied`), when it applies, the values it sets and keeps, its counts by item type, who confirmed it, and a removal for good's reason and requester                 |
| `knowledge_source_kept_items` | `(org, namespace, source_name, item_id)`, RMT(version), TTL 90 days | items a recording or gdrive source read to recognize and kept out: past retention, or under the id of the rule that matched after `describe` or an export's parse; with their item time, so a later listing does not read them again |
| `knowledge_source_rules`      | `(org, namespace, source_name, rule_id)`, RMT(version)              | each exclusion rule: its kind, typed value, normalized match keys, note, state (`active`, `removed`), who added and removed it, a `document` rule's reason and requester, and the source id it was written for                       |

The controls are their own tables and not fields of the source's `options_json`. Every
writer of a source row rewrites `options_json` whole, and a build a release behind would
write back a row without fields it does not know, dropping a retention the newer build
set. A table no older build reads cannot lose a value that way. All four tables are
retired with the source's other rows by the erasure step `knowledge_sources.retire`.

The governance pass keeps one row per governed source in `loom.code_index_state` under
the key `knowledge_source_governance:<source name>`: when the source was last governed,
its counts (`retention_pending`, `retention_unknown_time`), the ids of changes whose
candidate records are not settled yet, the purges chat thread rewrites still owe
(`purge_owed`, each address with the revision below which its versions go), where the
retention and thread legs stopped, and for exclusion rules the rules swept, where an
unfinished sweep goes on, and what each rule deleted. A recording source's store check
keeps its row under `knowledge_source_store_check:<source name>`
([follow-the-store](#follow-the-store)). Neither prefix is `knowledge_source:`, so no
sync state read finds them.

## Retention and its scope

A source's retention reaches its items by scope. On `recording` every item is a meeting
transcript; on `gdrive` the default scope is `discussions` (Meet transcripts) and `all`
reaches every document; `notion`, `linear` and `github` hold no transcripts and take
`all`, sent explicitly; on `slack` every item is a discussion. Each item's time is its
own: a meeting's start, a page's, file's or issue's last change, a thread's or a
channel-day's last message. A GitHub issue's time is its `updated_at`, which a new
comment, a label or a state change moves, so an old issue with a recent comment is kept.
Retention on a `github` source is written once every live process runs
`376_github_retention_gate.sql` (`GITHUB_RETENTION_MIGRATION`): before that,
`knowledge.source.set_retention` and `knowledge.source.add` with `retention` answer 503
`OVERLOADED`, since an older build reads the row as unreadable and blocks the source's
turns. A document with no item time is never deleted by retention and is counted as
`retention_unknown_time`.

A chat thread kept for its newer messages loses those older than the cut-off, as its
own rewrite rather than a removal: the thread is written again without them, and every
version below the new revision is purged with its chunks and vectors, whatever the
retired-version purge waits. The sync writes such a thread without them when it reads
it, and the governance pass cuts a stored one no read reaches; either records the purge
in `purge_owed`, and the pass runs it. A channel-day is kept or removed whole. A held
thread is left as it is and records no deferral, since a release removes a deferred
document whole; it counts in `retention_pending` and `retention_pending_held` until the
hold ends, and the next pass rewrites it then. A hold covers a thread by its address,
by its own source, or by any other source the thread is tagged with, and the sync, the
preview, the counts and the pass test it the same way. The preview counts the threads no
hold keeps as `would_delete.shortened` and the held ones as
`would_delete.shortened_on_hold` (admins), apart from the documents it deletes, and the
hash holds the count of both. The cut cannot be undone, so a change that shortens a
thread, a held one included, takes the confirm and the pending hour, as one that
deletes documents does
([preview, confirm and the pending hour](#preview-confirm-and-the-pending-hour)).

The retention that deletes a source's documents first is answered as
`effective_retention`: the source's own (counted from item time), or its namespace's or
org's (counted from when Loom stored the copy).

Only a source whose copies live in the namespace takes retention: a shared-credential
source, or a source assigned to a worker whose access is `namespace`
([assigned sources](#assigned-sources)). A connected or crawl source, a source worker's
own registration and a mirrored assigned source keep their copies elsewhere:
`set_retention` and an add with `retention` refuse them with `BAD_CONFIG`
(`not_governable`).

## Assigned sources

A source assigned to a worker subject whose copies live in the namespace (a worker,
mapped, table, push or feed source; `sources.retention_governed`) takes retention and a
first-run window. It takes no exclusion rules, and its retention reaches every document:
`set_retention` refuses `retention_scope: discussions` on it with `BAD_CONFIG`
(`retention_scope_not_supported`), and the window on any other source with
`backfill_not_supported` (a Slack source sets its window when it is added). A mirrored
assigned source takes neither: its copies live in the mirror, and a controls row it kept
from before an access switch is not applied to it. The switch to the mirror cancels a
retention change that waits its hour, whose candidates the next pass cancels, so no
change waits where no view shows it and none applies on a switch back. A
`set_retention` planned before such a switch reads the source again under the sources
lease and answers `not_governable`, also when the switch found no change to cancel and
so left the plan's fingerprint as it was. Removing an assigned source drops its controls
and cancels its pending change, as for a served source
([removing a source](#removing-a-source)).

An upload's item time is its `modified_at`, the item's last change upstream. The worker
lists and fetches on its own host, so retention applies in three places:

- **The floor.** `knowledge.source.worker.claim` answers the turn `item_floor`: the later
  of the retention cut-off and the window's start (`created_at` less `backfill_days`), as
  an ISO 8601 UTC time, or `""` when neither applies. The worker skips a listed item
  changed before the floor that has no copy, without fetching it, and keeps it in what
  it has seen, so it is not reported gone; its turn log counts it as `kept_out`. A
  worker that does not know the field fetches every item, and the put keeps the item
  out.
- **The gate at put.** `put` and each `put_batch` entry answer `unchanged`, storing
  nothing, for an upload whose item time is past retention, or before the window with no
  copy at its address, nor at the listed id a moved document's upload names
  (`moved_from`). A copy already stored is written again when its item changes, however
  far before the window, since the window says how far back the first run reads and
  deletes nothing; a change past retention is not written, and the governance pass
  removes that copy. Both decide in one order, the exclusion list, then retention and
  the window, then a person erasure's keep-out, all before the secret screen, so an
  upload kept out is never screened. Every worker already reads `unchanged` as nothing
  to write. The turn reads the controls once, with its secret policy, and uses them for
  at most 30 s; controls that cannot be read refuse the put with `PRECONDITION_FAILED`
  (`retention_unreadable`), which reads the controls row alone (`turn_controls`). The
  claim starts no turn of the source, and names it in `attention` as `blocked` with the
  same reason, as for an exclusion list it cannot read, when the controls or an acting
  change row cannot be read (`controls_for_turn`).
- **Retirement.** A copy the worker reports gone whose item time is already past
  retention, and that no legal hold keeps, is removed by the retention funnel
  (`document_removals.privacy_remove`, cause `retention`) for good, as the governance
  pass would remove it. Every other reported copy retires as reported, a held one with
  the reported path's deferral, which retires it once the hold is released whatever
  the retention says then, since the upstream reported it gone. Every copy retires as
  reported when the controls, the copies' heads or the holds cannot be read, and holds
  that the reported path cannot read either refuse the commit before its checkpoint
  moves ([a worker subject's turn](document-sources.md#a-worker-subjects-turn)). A last
  commit that reports revoked access is recorded first: the funnel then removes its
  reported copies past retention, and its revocation retires the rest. The
  commit reads the controls for this itself, not from the turn's cache: a retention
  cleared or lengthened is in force at once.

A worker that follows moves (a sitemap reader that follows redirects) is asked where a
listed document it sent no put lives only when a full listing leaves a copy unnamed,
and only until each such copy is found. When the documents the floor kept out
outnumber those copies, the worker first asks its reader which copies it reports gone
and looks only for the rest, since a move ends where a document is found: a page
removed from the site costs one question, not one about each document the window keeps
out, and the search asks at most two questions for each listed document with no put.
A held document the reader finds moved to an id with no copy is uploaded there with its
listed id as `moved_from`: the source holds the document, so the window does not keep
it out, and the listed copy is reported gone once the moved one is stored. A moved
document the source holds nowhere, changed before the floor, gets no put and counts as
`kept_out`.

The governance pass visits such a source for retention as it visits a served one
([the governance pass](#the-governance-pass)), so a change that deletes stored documents
is previewed, confirmed and waits its hour. An item with no item time never expires and
is never kept out. `backfill_days` is null until set, which reads every item; `0` reads
only items changed after the source was added. A wider window, or a longer retention,
lets the next full listing fetch the older items no copy holds: an incremental turn
lists only what changed since its checkpoint, a full listing comes each full interval,
and `knowledge.source.sync_now` with `full` asks for one. A push source stores them only
when its owner pushes them again. A narrower window deletes nothing stored. A save that
changes only the window is in force at once, even while a retention change waits its
hour, and its answer names that change. A save that sends no `retention_days` (the one
field whose save rewrites the whole row), such as the window, the scope or either
`follow_store` switch alone, to a source whose controls row does not decode answers 409
`PRECONDITION_FAILED` with `reason` `retention_unreadable`, a dry run too: the defaults
it would be saved beside would undo the retention, scope and secret policy the row
holds, so the retention is set again first.

## Rolling sources

A rolling source derives each copy of one of its items again before it is N days old,
its window, whatever its retention says. It is a mode, not a retention: retention
deletes what is older than a time counted from the item, while a window bounds the age
of a derived copy (its text, chunks and vectors), counted from when it was derived.
Every source of a kind whose terms bound how long a copy may be kept (the kind's
`bounded` ceiling, whose rung is `rolling`) is rolling. Drive is the one such kind, and
every Drive source the sync worker writes is rolling: shared, mirrored, connected and
crawl sources, but not one assigned to a worker subject. N is the source's
`kind_options.rolling_days`, 28 by default and 2 to 30 days; a longer window is refused
(`BAD_CONFIG`, reason `kind_options`, naming the limit). A connected or crawl source
takes the defaults only, since it takes no `kind_options`: its window is 28 days with
re-derivation on. A rolling source's contract card shows `rolling(N)` as its admin's
choice, and `modes` for it is refused (reason `rolling_days`).

**The clock.** A copy is stamped `source_terms: rolling` and `derived_at`, the second it
was derived, and its age counts from then. Its expire age is N days less 24 hours, the
latest a purge of it could start and still be done by the window's end. Before then it
is derived again at its re-derive age, `LOOM_KNOWLEDGE_SOURCE_ROLLING_MARGIN_HOURS` (48
by default, 25 to 168) before the window ends, and never below half the expire age. The
window starts applying to a source at its first sync turn once every replica runs a
build that keeps it (`sync.rolling_since`), and that start stays while the source is
rolling. A copy derived before then, or one with no `derived_at`, is due at a point of
the first re-derive age after `rolling_since` that a hash of its address picks, so a
source's copies are derived again spread over that span and not in one turn. A change of
window applies to every copy at once, counted from its own derivation (from
`rolling_since` for a copy derived before it): a shorter one never makes a copy due or
expire later than the longer one did, and the copies already past its re-derive age are
due at the next turn that reaches them. A longer one makes each copy due later.

**Re-derivation.** A due copy is fetched, converted and embedded again with no stored
vector reused, and written as a new version, even when its text is unchanged; every
write of a rolling source embeds again, since a stored vector is a copy derived earlier.
The turn that writes a new version purges the versions below it with their chunks and
vectors (the vector index's purge window closes within 22 hours); what a cut or a
failure the turn records leaves waits in the source's `rolling_purge_below` for the next
turn, at most 200 addresses a turn. Under the Postgres authority a new version still owed
to ClickHouse leaves its address queued, so the version ClickHouse serves stays until a
later turn finds the new one published. A turn that raises still purges but records none of
its state, and a cancelled turn (the pass's deadline, a shutdown) stops without purging:
an address either one wrote and did not purge keeps its older versions until it is next
written. A legal hold on an address keeps its older versions, and the address leaves
the queue: beside the set it read at its start, the turn reads the holds by address for
those it is about to purge (`legal_holds.held_documents`), and holds it cannot read
there purge nothing and keep the queue.
Since a purge takes every version below the head, an address where another
writer's text lies below (a copy another source retired, an upload) keeps all its
versions, this source's among them. A full listing that walks every folder reaches
every due copy. A turn that lists only changed files reads every copy four times
between a copy's due time and its expire age, counted from the last whole full listing
or sweep, and looks up at most 200 due files it did not list, none of them a file given
up on at its stored revision (one over the size limit, say), which waits for its retry
as any file given up does; a sweep that a rate limit, a refused credential or the pass
bound cuts short runs again at the next turn.
A file that is gone, trashed or out of the source's reach is not derived again, and the
next full listing retires its copy. Each re-derivation counts in
`sync.rederived_total` and `loom.knowledge.rolling.documents`, and its embeddings are
charged to the org like any sync write. With `kind_options.rolling_rederive: false`
(strict mode) nothing is derived again.

**Machine transcripts.** The copy of an audio or video file is a transcriber's: a due
one is not fetched by the turn but handed to transcription again as a new
[source media job](document-sources.md#source-media-jobs) at the file's same revision,
counted in `sync.rederive_queued` and never in `sync.rederived_total`. The job writes
the new version when it runs, stamped and embedded as any rolling write. It writes
outside a turn, so no turn purges below it: the version below is purged by this pass's
rolling leg at its expire age, below. A job that the namespace's daily audio quota
(`LOOM_KNOWLEDGE_STT_DAILY_AUDIO_SECONDS`) or its cost share holds past the copy's expire
age leaves the copy to be removed with cause `rolling_expired`, as any copy not derived
again; the job writes it again when it runs. While that job is open, the sweep of a turn
that lists only changed files does not look the file up (`media_sources.job_open`), so held
transcripts do not spend the lookups the due documents need. A strict source's transcript
is handed to no job: it goes at its expire age, as any strict copy. A dry run of the add,
and a check, project whether the quota transcribes every file within its copy's expire
age ([transcribed audio and video](../features/knowledge.md#transcribed-audio-and-video)).

**Removal at the window's end.** The governance pass's rolling leg
(`server/knowledge/app/rolling_sweep.py`) removes what was not derived again in time: in
strict mode, or because a fetch failed, was held or the turns fell behind. It runs after
the per-source legs and starts no source past 70% of the pass's deadline, so the release
leg runs in every pass. Each rolling source is swept at most once an hour, least recently
swept first, under its turn lease, so no turn rewrites a copy the leg removes, and only
once every replica keeps the window. A sweep reads the source's live copies and, in
keyset pages of 10,000, the addresses holding a chunk older than the expire age, then
privacy-removes with cause `rolling_expired`, mechanism `retention`, 200 addresses a call:

- each live copy at its expire age (a copy derived before `rolling_since` at
  `rolling_since` plus the expire age), counted in `sync.purged_unrederived`;
- each retired copy whose chunks are past it, once every copy derived before
  `rolling_since` is past its own: a deleted head only, never one another writer holds,
  and never an address whose newest removal is a privacy one, whose purge is under way;
- and, through the purge, each version past it below a newer live copy, as a turn's purge
  does, never at a held address, below a new version still owed to ClickHouse under the
  Postgres authority (a later sweep finds it again), or where another writer's text lies
  below. Beside the set the sweep read at its start, the holds are read by address before
  each purge call of at most 1,000 addresses (`legal_holds.held_documents`): an address
  one covers then keeps its versions and counts in `rolling_deferred`, and holds that
  cannot be read there end the sweep as a failure does.

The purge worker then deletes every version and copy before the window ends. A sweep
starts no read, removal or purge past the leg's deadline; one cut there records no sweep
time, so the next pass takes its source first. Whatever stops a sweep once it has read
the copies, a failure included, what it removed counts in the pass, the metric, the log
line and the source's state. A strict source's due revisions are kept in its sync state
(`rolling_expired`, by file id) before its first removal, so a process stopped
mid-sweep loses none, and no turn fetches that revision again; a new revision is fetched
as usual. A source that derives again fetches a removed copy at its next turn that lists
the file, as a new file.
Legal holds that cannot be read remove nothing; a held document gets a `deferred` record
and its audit row, once, and the hold's release removes it while its copy is still past
its age or its source is gone, and cancels the record once a derivation since wrote the
address again or the source keeps its copies. A record in a mirror names no source of
its namespace, so its release removes the copy, and the mirrored source's next turn
fetches the file again. Each sweep records the age of the oldest copy within its window
(`sync.max_derived_age_s`, a copy derived before `rolling_since` left out). As the rest
of a source's sync counts, it and `sync.purged_unrederived` are shown for a shared source
in its namespace alone; another source's age is read in the log line below. An active
source whose oldest copy waits two hours past its re-derive age (halfway to its expire
age, where the margin leaves less than four hours between the two), once every copy
derived before `rolling_since` is past its expire age, counts in the gauge
`loom.knowledge.rolling_overdue_sources` ([LoomRollingCopiesOverdue](../operations/alerts.md#loomrollingcopiesoverdue))
and logs `rolling copies of <namespace>/<source> overdue: oldest derived <n> s`. A strict
source derives nothing again and is never counted.

**Removed sources.** No turn reaches a removed source again, so the leg also sweeps each
removed Drive source whose clock had started, by its last registry row, with the same
steps: each copy it left, live or retired, is removed at its expire age. Once a complete
sweep that started at least the expire age after the removal found every live copy due,
the decisions stamped and nothing cut, the source is done (`rolling_removed_done`) and no
later pass reads more than its state.

**What a rolling copy feeds.** A decision outlives the copy it was mined from, so a
rolling source is never mined: `mine_decisions: true` is refused for one (reason
`mine_decisions`), an add that sends none stores false, and `loom decisions extract`
refuses a copy of one before any model call. Nothing else is kept apart from a copy:
a `memory.ask` whose knowledge passages may be a rolling copy (any Drive copy, stamped
or not, or one whose row was not read) skips the LLM response cache and stores no
precedent, and the curator drafts no answer from such a copy (`rolling_source`). A query
Loom composed from records can hold a rolling copy's words, which the search trace log
would keep to its 180-day TTL and the query nodes with no TTL, so neither stores one
unless its composer read those records as no copy that may be rolling. The restatement
check of a mined decision reads the mined document by the response cache's test, so the
statement of a decision mined from a Drive copy is not stored. The name an entity
`memory.ask` follows, and the query the judge of a `quality` search writes from its hits'
excerpts for its retry, are drawn from memories, and no read tells whether a memory
holds a rolling copy's words, so neither is ever stored. A search that records itself
still writes its trace row, with its keys, scores and class and an empty query, as for a
query not captured, and no query node. Any
query is stored only where its store is on (`search_trace_log_enabled`,
`memory_query_nodes_enabled`, both off by default) and query capture is on, which a
namespace's `capture_generation_io` sets, else `langfuse_capture_io_level` (off by
default). Rows an earlier build wrote, before an upgrade or from a replica still serving
during one, keep the composed queries they hold: a trace row to the log's TTL, and a
query node with no TTL, which a provider rebuild embeds again from its stored query. No
step removes them sooner, since neither store tells a composed query from a caller's in
every row (a query node keeps no class, and a trace row logged before the log stored one
names none); only erasing the namespace does.
`knowledge.restore` and the hold answers read the removal cause `rolling_expired`, a
copy removed at the end of its window.

**Decisions mined before the window.** Since no rolling copy is mined, every extractor
decision that cites a rolling source was mined before its window. Once a window, at the
first sweep at least 6 hours after `rolling_since` (the decision cascade's backfill gives
an edge to any decision mined before then whose edge write failed), the leg stamps the
markable edges of the extractor's decisions in the source's namespace that cite its
documents with the privacy cause `rolling_expired`, state and keeper unchanged
([decision lineage](decision-lineage.md)). The decision cascade then decides each by its
own rules: it purges an unfrozen decision and keeps, with its edges' quotes emptied, one
a person stood behind. The step stamps nothing a second time in the window, so a kept
decision is not judged again; a source that leaves rolling and comes back is stamped in
its new window. A hold on the source defers the step; an address a document hold covers
is left and stamped by the first sweep after the release. A sweep the deadline cuts
between two pages of edges leaves the rest to the next sweep, which resumes past the last
page stamped whole (`rolling_decisions_after`) and reads none of those pages again; a
page with an edge rewritten since its read is read again. No extractor mines a mirrored source, so
its step is done at once: the edges citing its name in its namespace are another
source's.

## Recording links

A recording source's controls row also holds its `recording_links` switch: whether a
citation of its transcripts carries the meeting's Zoom share link, kept with no
passcode. `knowledge.source.add` writes it with `recording_links` in the controls row it
writes before the source row, and `knowledge.source.update` changes it under the sources
lease, from the row as it is then and after every other refusal of the update, so a
refused update leaves it as it was; turning it on needs `confirm` equal to the source's
name (`CONFIRM_REQUIRED` with the number of transcripts otherwise), turning it off needs
nothing. Another kind refuses the field with `BAD_CONFIG`, and an update whose controls
row does not decode answers 409 `PRECONDITION_FAILED` with `reason`
`retention_unreadable`. Every discussion read checks the switch
(`discussion_hits.links_allowed`): search hits, `knowledge.get`, citation checks,
synthesized answers, `context.pack` and decision quotes serve a stored link only while a
live recording source of that name has a controls row of its own source id with the
switch on. No row, a row of another source id, a row that does not decode or a failed
read serves none. The source's sync turn then makes storage follow
([knowledge](../features/knowledge.md)).

## Exclusion rules

`knowledge.source.set_rules` adds, previews, removes and cancels a governed source's rules
(namespace admin; not on MCP): a served source's, and a mirrored source's `document` rules,
which delete its copy in the namespace's mirror. A mirrored source takes no other kind
(`rule_kind`): the governance pass serves namespace sources only. Each source kind takes these kinds, once its turn feeds
every listed item to the gate:

| Kind             | Value                                                                                                | Match key                             | Sources                                  |
| ---------------- | ---------------------------------------------------------------------------------------------------- | ------------------------------------- | ---------------------------------------- |
| `title_contains` | `text`, 3 to 64 characters                                                                           | `t:` and the normalized text          | recording, gdrive, notion, linear, slack |
| `participant`    | one of `email`, `slack_user_id`, `speaker_name`                                                      | the turn map's speaker key            | recording, gdrive, slack                 |
| `meeting`        | `meeting_id`, 9 to 12 digits                                                                         | `m:<id>`                              | recording                                |
| `occurrence`     | `meeting_id`, `date` and `timezone`                                                                  | `o:<id>:<from>:<to>`, the UTC day     | recording                                |
| `thread`         | `permalink`, or `channel_id` and `thread_ts`                                                         | `c:<channel>:<ts>`                    | slack                                    |
| `document`       | `address`: a stored address, or a Drive or Slack link resolved to it                                 | `a:<address>`                         | recording, gdrive, notion, linear, slack |
| `author`         | `author_id`, an upstream account id of at most 256 characters with no space; or `non_human` `"true"` | `u:` and the lower-cased id; `u:*bot` | slack                                    |
| `label`          | `label`, 1 to 100 characters                                                                         | `l:` and the normalized label         | a kind whose spec declares it            |
| `container`      | `container_id`, at most 256 characters, case kept                                                    | `k:<id>`                              | slack                                    |
| `path_prefix`    | `path`, at most 1,024 characters, stored with one leading `/` and no trailing one                    | `p:<path>`                            | a kind whose spec declares it            |
| `min_length`     | `chars`, 1 to 1,000,000, stored without leading zeros                                                | `n:<chars>`                           | recording, gdrive, notion, linear, slack |

The last five are field rules: each compares one field an item carries, where its kind
first carries it ([where a kind checks a field
rule](document-sources.md#where-a-kind-checks-a-field-rule)). An `author` rule matches
the account that started a thread or wrote an item, compared without regard to case, and
`non_human` any bot, app, integration or webhook; a `participant` rule matches any thread
the person wrote in. A `container` rule compares a chat item's channel id. A
`path_prefix` rule matches the path and everything below it, `/` every path. A
`min_length` rule matches an item whose text is shorter than `chars` characters, and is
decided once the text is read, before the write. An item that does not say the field is
never matched and stays.

A participant key is the turn map's own `speaker_keys` value, built by the same
normalizer, so a rule and a stored transcript agree on who attended. A recording's title
rule reads the meeting topic only: the listing's title is Loom's `Meeting <id> <time>`,
which a short text would match by its id or time, so an instance without a topic is
decided after `describe`, and a stored transcript without one is counted `no_topic` and
never matched. Drive attendees are read for the check and never stored. A Slack title
rule reads the first 200 characters of a thread's first message, and a Slack participant
rule by email or name needs the token scope that reads it (`users:read.email`,
`users:read`), checked when the rule is saved (`RULE_UNCHECKABLE`). A source holds at
most 100 active rules, a call adds or removes at most 20, and a note holds at most 200
characters.

A dry run answers one preview per added rule (stored matches, up to 20 samples, items the
rule cannot be decided on and why, and the `name_only` and `over_half` warnings) and, when
an added rule matches a stored item, `would_delete` with a `preview_sha256`; a removal's
answers `returns_now`, the items it excluded that the store still lists inside retention.
Adding a rule that deletes needs the name in `confirm` and the hash, as a retention change
does; removing a rule needs the name. The confirm writes the rule under the sources lease,
from a fresh read of the rules and changes, and opens one pending change per matching
rule (cause `rule:<rule id>`), which waits the hour; `cancel_pending` with its id removes
that rule and deletes nothing. A rule's pending change is written before the rule's row,
and a removed rule's row before its change is cancelled; the governance pass reads rules
before changes, and reads both again with sequential consistency before it sweeps. A
change whose rule is not active deletes nothing, so a write that fails part way, or a
pass that reads between two writes, never deletes before the hour ends. A new rule's
number is past every rule row and every rule id a change names, so the change a failed
rule write leaves never names a later rule. A `document` rule deletes its copy at once,
or defers it when a legal hold covers the copy, and its note is the document's title, the
only place an admin later reads which document it names. It records why (`reason`:
`privacy`, the default, `legal`, `quality` or `other`) and who asked (`requester`: an
email address or a `human:`, `process:` or `user:` principal, the caller by default,
stored case-folded so a user erasure finds it); free text is refused
(`requester_invalid`) and any other kind refuses both (`field_not_for_kind`). The preview
hash binds both, so a confirm with another reason or requester answers `preview_stale`.
The source's admins are emailed which source lost how many documents and why, one email
for each reason that removed any. A mirrored source's document rule deletes at the
confirm, since the governance pass does not visit a mirror: when a confirm fails after
its rule is written, the sync gate keeps the document from being fetched again, and
sending the same rule again removes the copy, as it does for any rule the governance row
does not mark swept. A mirrored source's rule keeps no note and its preview samples name
no title: every admin reads the rules, and a mirrored copy's title is only for the
readers its access admits. Whether the mirror holds a copy at an address is not withheld
from who may remove it: a `document` rule or an exclusion of an address with no live
copy is refused (`unknown_document`, `not_a_copy`), and one with a copy is counted, so
a namespace admin, and for an exclusion the owner of a connected source, learns whether
an address they already have holds a mirrored copy, never its title or text. That is on
purpose: a privacy removal says whether it found the document, since one that accepted
an address holding no copy would leave a mistyped request's document in place while the
person who sent it reads it as removed.

From the moment a rule is saved the sync never fetches what it matches, and never writes
what a length rule matches:

- each listed item is checked before its fetch, and again after `describe` and after an
  export is parsed when only those say who attended or what the topic is; an item a rule
  excludes is recorded in the sync state's `kept_out` under the rule id (at most 500 per
  rule), which is what `returns_now` counts;
- a rule decided at write (a length) is checked before each write, on what the fetch
  read, after that write's read of the rules version: an item it matches is recorded in
  `kept_out` the same way and not written. A recording or Drive item is also remembered
  at its item time, so the next listing skips it with no fetch while that time is
  unchanged; an item of another kind is fetched again when a listing names it again: a
  full listing, or an incremental one once it changed;
- a turn notes the rules version when it opens and reads it again before each fetch and
  each write, so a rule saved during a turn applies to the rest of that turn;
- an item the listing excludes whose stored copy is at another revision, and an item a
  write refuses whatever its copy's revision, is noted for governance (`rule_stale`),
  which removes that copy: a page edited below a length rule does not keep serving its
  older text. A refused write notes a copy at the same revision too, since what the
  fetch read can differ from it there: a chat thread's revision, its newest reply's
  time, does not move on an edit or a deleted reply. A later write at the address takes
  the note away, so governance never removes a copy the rules let through; a chat read
  that finds a noted copy current (an item edited back) writes it again rather than
  skip it, so that write's check keeps or drops the note.

The governance pass's rule leg deletes the stored matches of each rule whose change has
applied, decided on the document's head, through the document funnel. A held match is
deferred under a record that names the rule, the last that swept it when two match, and
the `("*", "rule")` evaluator removes it when the hold is released while the rule its
record names is active, or, once that rule is gone, when another rule of the source
whose change has applied matches the copy. The table is deleted with the namespace and
never by a user erasure: a rule that names a person is what keeps that person's meetings
out. A user erasure's step `source_rules.blank_requester` blanks the user where they are
a rule's or a change's requester and writes `<erased>` where they added, removed or
confirmed one, in every version of both tables, then counts both again and fails while a
row still names them, since the census does not count these tables. A speaker erasure rewrites a document rule's note that names the person
(`retitle_document_notes`), since the copy that carried the title is usually purged
before it runs. A rule row this build cannot decode blocks the source
(`exclusion_rules_unreadable`) until a removal names it with `confirm`. An occurrence
key's UTC window is not compared when a row is decoded: it comes from the time-zone
database, which an update can move, and the match computes it from the value.

Source details' **Excluded** is the one list of what a source excludes: the restorable
exclusions with **Let back in**, then each rule by number with what it deleted, then each
`document` rule newest first under the title its note holds, all with **Open the rule**,
which opens **Privacy and retention…** at that rule's **Remove…**. A reader who is not an
admin is told how many rules there are, never their values or notes.

### Profile rows

The kinds `reference`, `facet`, `machine_block`, `boilerplate`, `trust` and `profile` of
`knowledge_source_rules` are reserved for source-profile rows. `profile` and `trust`
hold a source's [link profile](links.md#profiles-and-trust), which
`knowledge.source.update` and `add` write and the link derive reads; this build neither
writes nor applies the others. A profile row never keeps an item out, so every exclusion
reader leaves these kinds out in its statement
(`server/knowledge/store/source_rules.py`): the sync gate, the governance pass,
`knowledge.source.set_rules`, list and inspect. A row of one of these kinds therefore
never blocks a sync as an unreadable rule, never moves the rules version a turn
rechecks, counts toward neither the 100 rules nor a read's row limit, and is never
listed among a source's rules; `set_rules` answers `rule_not_found` for its id. A kind
that is neither an exclusion kind nor a profile kind still blocks the source. The next
rule number and the next version still pass every row of the table, and removing a
source blanks its profile rows with its rules. A profile reader takes the rows of the
source's own id alone, as the rules' readers do, so a later source of the name starts
from the defaults whatever rows an earlier one left. The namespace erasure step deletes
them with the table's other rows (`knowledge_sources.retire`).

## Preview, confirm and the pending hour

`knowledge.source.set_retention` is a partial update. A change that deletes nothing (a
longer retention, turning it off) is in force at once and answers `previous`. A change
that deletes stored documents, or cuts older messages from a chat thread, held ones
included, takes three calls:

1. A dry run answers `would_delete`: documents by item type, the mined decisions deleted
   with them and those a person kept, the documents in scope with no item time, the held
   documents (admins), the chat threads that lose older messages (`shortened`, the held
   ones in `shortened_on_hold` for admins), and a `preview_sha256`.
2. The confirm sends the source's name in `confirm` and the hash. Without the name it
   answers `CONFIRM_REQUIRED` with the counts in `detail.would_delete`. A hash that no
   longer matches answers `PRECONDITION_FAILED` (`preview_stale`) with fresh counts.
3. The change waits one hour as a pending change. `cancel_pending` with its id, sent
   alone, cancels it and answers `restored`, a sentence of what stays. A change that only
   shortens threads is a pending change of no documents and records no candidate.

A dry run reads at most 200,000 of the source's documents in scope past the cut-off,
and at most 200,000 chat threads it shortens; past either it answers 422
`SCOPE_TOO_LARGE` and changes nothing. Documents with no item time are counted, never
read, since retention never deletes them. A longer retention puts fewer documents past
its cut-off, so a source that large sets one first and shortens it in steps.

The hash covers the change's values and the addresses it deletes, as of a 5-minute
bucket. The confirm recomputes the plan for each bucket of the last hour and accepts the
one that matches, so a confirm a few minutes after the preview is answered as the person
saw it; one an hour later, or after documents changed, is refused with the new counts.
The hash is never stored.

While a retention change is pending, another change of that source answers
`PRECONDITION_FAILED` (`change_pending`, with the change). A cancel of a change that
already applied answers `change_applied`; an id the source does not hold answers
`RESOURCE_NOT_FOUND` with `detail.reason` `change_not_found`. A change row this build
cannot decode answers `change_unreadable` with `change_ids`; cancelling each id clears
it.

### Lease discipline

Every write of controls, changes and governance rows, and of the sync state's `blocked`
key, is made under the namespace's sources lease after a re-read, so a confirm and a
pass never write over each other. Plans and counts are read outside the lease. Inside
it, the confirm compares the state it planned against with a fresh read (controls,
changes, source id) and refuses with the current counts when it moved. Statements under
the lease are bounded: a confirm that deletes nothing takes at most 7, one that opens a
change at most 8 (10 when it also rewrites an unreadable controls row), a cancel 7.
Turning `follow_store` on also re-reads the store check: at most 8 when it deletes
nothing (10 when the check found transcripts whose copies are gone already, since it
writes `unsettled`, 2 statements), 9 when it opens a change.
Turning it off takes at most 9, since it also writes `unsettled`; starting a check takes 5.
Governance takes the source's turn lease first, then the sources lease, the same order a
sync turn takes them.

The change's candidate records (`document_removals`, one per document it deletes) are
written after the lease. The pass applies a change only once its hour has passed, and
deletes only documents still due on their head, so a candidate record the cancel left is
cancelled by the next pass's settle step.

## The sync gate

A sync turn of a served source, Slack's included, opens a gate before it lists: it reads
the controls and the acting change rows, the namespace's held set, and the source's
exclusion rules with their version. When any of them cannot be read the turn lists
nothing and the source shows `blocked` (below). A Slack turn checks each thread on its
listing and each channel-day's messages one by one ([a Slack
source](document-sources.md#governance-on-a-slack-turn)). With the gate open, each listed
item is checked right after its address and before any fetch:

- An item past the source's retention is kept out: never fetched, never written, none of
  the pass bound. The turn records its id in the sync state's `kept_out` by reason, at
  most 500 per reason and 2,000 in all; a full complete turn drops ids no longer listed.
- `recording` and `gdrive` describe an item's type only after the fetch (a Drive export
  may be a Meet transcript). A gdrive item under `discussions` is fetched once, recognized
  and not written, and recorded in `knowledge_source_kept_items` with its modified time.
  The next full listing reads those rows and skips an item whose time is unchanged; a
  changed time fetches it again.
- An item an exclusion rule matches is kept out the same way, under the rule's id
  ([exclusion rules](#exclusion-rules)).

The gate keeps a past-retention item out whether or not a legal hold covers it: a hold
keeps the copy already stored and defers only its removal, in the pass, which runs every
removal through the document funnel.

## The governance pass

The `knowledge_source_governance` worker (every 15 minutes, a pass of at most 10 minutes)
runs the revocation leg first, starting no entry past a quarter of the pass
([revocation of a rolling source](#revocation-of-a-rolling-source)), then the sources leg,
then the rolling leg ([rolling sources](#rolling-sources)), then the release leg (what
released legal holds let go), then the catalogue leg ([card tags](#card-tags)), then the
opt-out leg ([attribution opt-out](#attribution-opt-out-leg)), then the floor leg, which
counts the current extractor versions below the precision floor
([extractor audits](links.md#extractor-audits)), and last the advice leg
([mode advice](source-contract.md#mode-advice)), which starts no namespace in the pass's
last 5 minutes. The sources leg starts no source past half the pass's deadline and the
rolling leg none past 70% of it. A failed revocation, sources or rolling leg is noted on
the pass and the release leg still runs; a failed catalogue, opt-out, floor or advice leg
is noted and the other legs' counts stand. A pass whose only failures are the advice leg's
waits the worker's interval, not the sooner retry a failed pass gets: a namespace whose
advice failed is due again a day later. Five deployment-wide reads (the active sources,
the governance rows, the controls that can delete, the sources with an active exclusion
rule, the due changes) decide which sources a pass takes, and why:

- work, every pass: a source with no governance row or one written for another source id,
  a due pending change, `unsettled` ids, removals the last visit left, or `blocked`
  reasons;
- a recheck: a source whose controls can delete, that has an active exclusion rule
  (only a visit finds a rule's sweep and its stale copies) or that owes a thread purge
  (`purge_owed`), last governed 14 minutes ago or more;
- a recount: any other source, last governed 6 hours ago or more.

Work comes first, then rechecks, then recounts, each least recently governed first. A
source with none of these is not visited, and an idle namespace costs no statement.

For each source, under its turn lease:

1. Apply the due pending changes: a retention change's controls take its `next` values,
   and the change becomes `applied`.
2. Remove the documents past retention, in pages of 500, at most 1,000 per source per
   pass for this step and the next two together, each decided on the document's head
   (`_still_due`) and removed through `document_removals.privacy_remove`. A held document
   is deferred, not removed. Every removal of one call shares one pass id.
   On a chat source, once that step ends on a short page, rewrite each thread whose first
   message is past the cut-off and whose last is not, oldest first message first, 500 to
   a page as that step reads, 50 at a time with the controls version read before each,
   and the holds of the threads a chunk would rewrite read by address before its writes
   (`legal_holds.held_documents`: a thread one covers then is left as it is and owes no
   purge, and holds that cannot be read there end the visit as a failure does),
   and within the same per-source bound. A visit that stops before a short page keeps
   where it stopped (`thread_after`), and the next goes on from there, so a thread the
   leg cannot rewrite is read once a sweep. Each is decided on its head and its turn map:
   its turns past the cut-off are cut (`speaker_text.remove_turns` with no placeholder,
   so the text reads as a write of the kept messages), and the new revision is stored
   through the document funnel against the version read, with the head's description, the
   first kept message's time, the kept count and the new text's hash, and audited as
   `knowledge.document.rewritten` with `cause` `retention`, the pass id and counts, never
   a word of the text. Once the leg stops, `document_purge.purge_documents` purges every
   version below each of the visit's rewrites with `vectors="now"`, at most 1,000
   addresses (`document_purge.MAX_ADDRESSES`) to a call; after a call that fails, the
   rest wait for the next visit. Each call, of a visit's rewrites or of the owed purges,
   follows a read of the holds for its addresses: one a hold covers then keeps its
   versions and stays owed, and a call whose holds cannot be read purges nothing and
   leaves its addresses owed. A head that moved since the read waits for the next
   sweep; a head whose map keeps no message is removed through `privacy_remove`. Each
   rewrite is stored without the sync gate, so it is judged as a sweep judges a stored
   copy: one that a rule whose sweep already passed the thread (swept, or its cursor
   past it) matches, such as a cut shorter than a length rule, is noted in the sync
   state's `rule_stale` for step 3 to remove. The notes are written right after their
   page's writes, so a later page that fails leaves them noted. A rule whose sweep is
   still to reach the thread judges the cut copy once that sweep gets there. Each
   rewrite's purge is recorded in `purge_owed` before the page's writes and leaves once
   the purge ran, so a visit that ends between the two (an error, a stopped worker)
   leaves it to the next. A purge that fails stays owed, and so does a write whose
   delivery to ClickHouse is still owed under the Postgres authority, since a purge then
   would leave ClickHouse no live row of the thread. Each visit runs the owed purges
   first, in calls of the same bound, once no delivery of the head is owed and no hold
   covers the thread; one whose document is gone, or whose head is below its revision
   (the write never committed), is settled with nothing purged. Under the Postgres
   authority, before a visit purges or settles any of them, it asks, in the read a list
   delete uses, whether an address it would settle with nothing purged has a head above
   the row it read, or a head and no row; with one the source's pass fails with 409
   (`HeadUnpublished`, or `HeadMoved` for a head a write committed since that read), no
   purge of the visit runs and every one stays owed ([storage
   authority](storage-authority.md#knowledge-documents)). A thread whose purge is
   still owed is not rewritten again until it ran, and while more than 1,000 purges are
   owed (`OWED_MAX`) the leg rewrites nothing until fewer are. The sync owes the purge
   of each thread it writes without a stored version's older messages in the same key,
   under the sources lease and before the write, rather than in its own purge queue,
   which keeps at most 500 entries and drops a held one; a thread whose purge it cannot
   owe is not written and waits for a later turn. A source that owes a purge is a
   recheck, not work, so a purge a hold keeps for months never puts it ahead of the
   sources with work. The thread page leaves out the held addresses and sources'
   documents in its statement, so held threads never fill a page.
3. Sweep each active exclusion rule not swept yet whose change is not pending. The rules,
   then their pending changes, are read again with sequential consistency, so a rule
   whose change the namespace read missed waits. A sweep scans the stored copies from
   the rule's cursor until it holds what the visit may still remove, and removes those
   its head still matches at the revision scanned, in batches, under the rule's id; the
   rules version is read before each batch, so a rule removed meanwhile stops. A scan
   that reaches the end marks the rule swept and drops its cursor, and the mark and
   cursor of a rule no longer active are dropped. Then each copy a turn or step 2 noted
   under a swept rule (`rule_stale`) is removed, and its entry leaves the sync state.
   Under the Postgres authority, before an entry whose address holds no live copy of the
   source leaves, the leg asks, in the read a list delete uses, whether that address has
   a head above the row it read, or a head and no row; with one the source's pass fails
   with 409 (`HeadUnpublished`, or `HeadMoved` for a head a write committed since that
   read) and every entry stays
   ([storage authority](storage-authority.md#knowledge-documents)).
4. On a recording source that follows the store, remove what Zoom deleted: the
   candidates of an applied `store_check` change and those of its follow sweeps
   ([follow-the-store](#follow-the-store)). With the switch off the leg removes nothing:
   an applied `store_check` change turned it on, so off means it was turned off since, and
   step 5 cancels those candidates. A follow id in `unsettled` is a turn-off governance
   has not settled yet: step 5 cancels it, again if the op's own cancel finished, before
   the leg reads it again.
5. Settle each of the row's `unsettled` change ids: an applied rule change once its rule
   is swept or no longer active (removed, or never written); another applied change once
   the visit's legs, the store leg among them, have finished (a short page, or nothing to
   remove); either once it is more than 8 days old; a cancelled change, or an id with no
   change row that reads (such as the follow and check ids that turning `follow_store`
   off leaves), at once. Its candidate records are cancelled once, by the change id (a
   Zoom store check's by its check id), and the id leaves the row. A change still pending
   is left.
6. Write the counts, and clear or set `blocked`.

Before the sources, the leg retracts the item links that a source
`knowledge.source.remove` retired in the last day still holds: what a sync wave that
raced the removal wrote when the removal's last retraction failed or was cut. It takes
at most a tenth of the leg's time, so a backlog of sources never starves it. Only a
source whose sync state carries the removal's mark is taken: any other retirement (with
its namespace, for its owner, a disconnected account) is left alone. It takes an org at
a time, its marks one keyed read counted against the tenth, and those not done oldest
removal first, each under its turn lease, where the source's items are probed and, when
any is held, retracted, cut at the end of that tenth. A cut lets the lease expire rather
than releasing it. Once the source holds nothing its mark records the repair done, and
later passes skip it; a busy lease, a cut retraction or an org the tenth did not reach
marks the pass behind, and the next pass starts at the org the budget ended in, which the
worker stores, so a new leader starts there too
([links](links.md#repairing-a-removed-sources-links)). After the sources, the leg
settles the governance rows of removed sources.

A source the pass cannot finish (its budget ran out) is first in the next pass. The
pass's public counts are `removed`, `deferred`, `shortened`, `candidates_cancelled`,
`sources`, `blocked` and `retired_links`, with the rolling leg's `rolling_sources`,
`rolling_removed_sources`, `rolling_purged_unrederived`, `rolling_expired_retired`,
`rolling_versions_purged`, `rolling_deferred`, `rolling_decisions_marked`,
`rolling_decisions_held` and `rolling_overdue`, the catalogue leg's `tags_rewritten`,
`tags_pending`, `cards_refreshed`, `cards_probed` and `index_refreshed`, the opt-out leg's
`optout_namespaces` and `optout_rewritten`, and the advice leg's `advice_namespaces` and
`advice_moves`;
the counters `loom.knowledge.governance.removed` and `.deferred`
carry the source kind, the cause and, for a removal a person asked for (a `document`
rule's or a source's removal for good), its reason ([telemetry](../features/observability/telemetry.md)).

### Released holds

A legal hold defers a removal; when the hold is released, the worker's release leg asks
the evaluator registered for the deferral's cause. The `("*", "retention")` evaluator
answers `remove` for a document still past its source's retention, `cancel` for one that
is not (retention shortened away, the source gone, the head changed), and `keep` when
the controls or the head cannot be read. The `("*", "rule")` evaluator answers `remove`
while the rule its record names is active on the source, without judging the match
again; when that rule is gone it judges the copy on the source's other rules whose
change has applied, since the record names only the last of two rules that swept it,
and answers `remove` on a match. It answers `cancel` once no rule holds (the rule
removed, its change cancelled, the source gone, the copy no longer the source's), and
`keep` when the rules, the head or the copy cannot be read. The
`("recording", "store_deleted")` evaluator answers `remove` for a document whose head
is gone, while the source follows the store, or when the record belongs to the check of
an applied `store_check` change; `cancel` otherwise and once the source is gone; `keep`
while the controls or the applied changes cannot be read. It never asks Zoom again.

A hold's answers carry `conflicts.past_retention`, how many documents the hold keeps
that their source's retention would delete, and `conflicts.rule_matched`, how many of
the documents its targets cover an exclusion rule deletes once no hold covers them:
the rule deferrals whose rule is still active on their live source. A deferral whose
rule was removed is not counted, though the release removes it if another rule matches
the copy then; that takes reading the copies, more than a count reads. The dashboard
and the CLI warn with both before a hold is placed. `conflicts.revocation_purge` counts
the deferred records of cause `credential_revoked` the hold covers: copies whose purge a
revoked credential asked for, a Slack source's once its token stayed revoked or a rolling
source's ([revocation of a rolling source](#revocation-of-a-rolling-source)).

### Card tags

Every copy of a source, and every document of a repository's document set, carries its
card's tags (`server/knowledge/domain/card_tags.py`): the admin's tags, the item tags of
its item (a Slack copy's `channel:<id>`), and the facet tags Loom computes for a native
kind: `channel:<name>` on a Slack copy, `created:<YYYY-MM>` from its item's creation time,
`author:<name>` on the item types the source's `author_tags` covers, and a served source's
`repo:<id>`. A write stamps them, and lists the admin and item tags it added in the
copy's metadata (`source_catalog_tags`); a worker source's put keeps the worker's own tags
beside them. A facet tag is never listed, since its prefix finds it, so the list holds no
person's name: an erasure that takes an author and their `author:` tag off a copy, under
any build, leaves their name in no metadata value. A tag the writer gave the copy itself
is never listed either, even when the card holds it too.

A card edit, a channel rename or a changed `repo` or `author_tags` reaches the copies
already stored through the catalogue leg (`server/knowledge/app/catalog_leg.py`). It takes
each card owner whose copies are in its namespace: an active source shown to every reader
of the namespace, and a repository set with a card, of an org that takes work. The active
sources and the inactive namespaces are read once per pass for the sources leg and this
one. It reads the cards and the states of every owner across orgs, one statement each for
as many keys as a parameter carries, and a chat source's channel names in one read of the
sync states per org, eight reads at a time. An owner is due when the digest of its wanted
tags or its card's version differs from the one it last applied, when its last scan did
not finish, or when its last full check is older than
`knowledge_source_sync_full_interval_seconds`; unfinished owners go first, then the
oldest check, four at a time, each under its lease (a source's sync turn lease), and none
starts past 95% of the pass's deadline. A visit reads its
source's registration, its card, its channel names and its state again under the lease,
with sequential consistency, since an edit, a sync turn or another replica's visit may
have moved them after the pass's first read; a source removed or replaced since is left.

A write path reads a card through a cache of `runtime_overrides_refresh_seconds`, so
another process may stamp a copy from the card as it was for that long after an edit.
The first scan after a card edit therefore waits until that long has passed since the
card's write, leaving the owner pending for the next pass. An edit that changes no tag is
scanned for as well: one undone within that window leaves the digest as it was, and a
copy stamped from the version between would otherwise keep its tags until the full
check. A source's writers hold its sync turn lease, which its visit takes, so a scan that
starts later sees every copy a cached card stamped. The code index writes a repository
set's documents under no lease the visit takes, and a write that stamped from a cached
card may store its copy after the scan passed its address; a repository set's first full
scan after a card edit therefore leaves the owner pending for one more.

A scan pages the owner's copies by address, 2,000 at a time, and rewrites up to 200 that
differ under one claim hold, one read of their heads, one suite admission, one copy of
their chunks to the new versions with the new tags, and one insert of their rows. A copy's
text never changes and nothing is embedded again, so the `tags` filter of a search follows
the card at once. A copy keeps every other column of its head, its permission list
among them. A rewrite takes off a tag the last stamp listed and any tag under the
owner's facet prefixes, so a worker's own tags and a kind's own tags stay, those it shares
with the card among them. When another write holds one copy of a batch, the batch is
tried again in halves, down to single copies, and a copy that another write holds, or
that a required suite holds, waits for the next pass. When a rewrite's publication falls
to the delivery worker, the anchor reconcile it asks for brings the rewrite's anchors and
marks, as for any write a request did not publish. The leg's state of each owner is one
`loom.code_index_state` row (`catalog_tags:<source id>`, or
`catalog_tags:repo:<repository>`) with the digest, the card's version, when the last scan
ended, where an unfinished one stopped and whether one more scan is owed.

A mirrored source's copies are brought to its card at the end of its sync turn, under the
turn's lease and inside its private scope, since nothing of a mirror leaves it: the
governance pass, whose counts are public, never reaches one. That retag has bounds of its
own, set when the turn ends: it starts no page or batch 5 seconds later, nor within 5
seconds of the sync pass's deadline, writes 5 batches of 200 copies at most, and reads at
most as many pages of 2,000 as check the current copies of a mirror of
`knowledge_source_max_documents` within `knowledge_source_sync_full_interval_seconds` when
the source takes a turn each sync pass (passes at most the sync interval plus a pass's
deadline apart: 5 pages at the defaults). The rest waits for the source's next turn, so a
large mirror holds the other mirrored sources' turns back by about 5 seconds. Rewrites are
bounded more tightly than the check: 1,000 copies a turn, about 57,000 a day at the
defaults, so a card edit that changes every copy of a larger mirror reaches them all over
more than one full listing interval, and a source that misses turns takes longer.
`knowledge.source.list` and `.inspect` answer `card.tags_pending` for a source shown to
every reader of its namespace, true while its copies may not all carry the card's tags;
the gauge `loom.source.tags_pending` counts the owners the last pass left so
([telemetry](../features/observability/telemetry.md)).

Before its retags, the leg refreshes the [catalogue](../features/knowledge.md#catalogue)'s
rows of each source it takes (`server/knowledge/app/catalog_stats.py`): its items, its
copies counted per item and access list, and its four clocks, one generation of
`loom.knowledge_source_stats` rows. A source is due when its newest clocks row is missing
or 15 minutes old; missing rows go first, then the oldest, four at a time, each under its
sync turn's lease, and none starts past 85% of the pass's deadline, a share no retag can
take, so a large retag never holds a source's clocks back. A due source left marks the
pass behind. The clocks row is written at every refresh and names the item and count
generations that stand, so a read takes their rows by key rather than grouping over every
generation the TTL keeps; the item rows and the count rows are written only when they
changed or the generation that stands is a day old. A generation stands six days at most:
a count kept through failed count reads stops standing then, and the card answers no count
rather than one of rows the table's 7-day TTL took. A failed read of the stats themselves
is noted and marks the pass behind, and the retags run all the same.

Counting the copies is the costly read: a `FINAL` read of the copy namespace's documents.
The first visit of a copy namespace reads it once for every due source whose count is due
there, the groups split by ownership tag and writer, at most 20,001 groups a source; the
namespace's other visits wait for that read. The due sources are visited one copy
namespace at a time in turn, so the four visits running at once start in different
namespaces and their count reads run side by side. A visit that starts writes its clocks
row however long the count takes, so a slow count never leaves a pass with nothing
refreshed. A count is due when there is none, when it is a day old, or when the source's
copies changed since: one cheap read per namespace gives each source's mark, the row count
and newest row version of the rows that carry its ownership tag, which any write or delete
of its copies moves, whichever path made it, and another source's write does not. A
background merge that drops a copy's older versions moves the row count too, so a write can
cause one more count of its source once its versions merge. A mark that merges leave alone
would count distinct addresses, about twice the read and six times the memory on every
pass, to save one count after a write. A sync turn that wrote nothing leaves the mark as
it was, so it causes no count. A source with
more than 20,000 item and access-list groups gets no count rows and is not counted again
for a day. A mirrored source's rows are refreshed at the end of its sync turn, in its
mirror, after its retag, its copies counted there under the same rule, so one mirrored
source's write recounts that source alone. Nothing is written until every live replica
runs the table's migration, so every build that erases a namespace deletes its rows; the
pass counts the sources it refreshed as `cards_refreshed`.

Beside the retags, a probe lane runs the examples of each active source's card
([card examples](../features/knowledge.md#card-examples-and-field-checks)) when they
changed since their last run or that run is a day old, and once more for a card that no
longer has examples while its last probe still flags it, which clears it. Mirrored
sources are included: the probe searches as a plain reader of the namespace, which a
mirror's access list admits only where it admits anyone. One probe runs at a time, the
oldest first, in no retag slot, so a probe waiting on the embedder holds no owner back;
none starts past 95% of the pass's deadline, and one still running then is cut with
nothing written and marks the pass behind. A retag that raises stops the lane too, so no
probe outlives the pass. The pass counts the cards it probed as `cards_probed`, and the
gauge `loom.catalog.cards_probe_failing` counts the active sources whose newest probe
flags their card ([telemetry](../features/observability/telemetry.md)).

Beside the retags and the probes, an index lane refreshes the
[catalogue index](../features/knowledge.md#catalogue-hits)
(`catalog_section.refresh_index`) of each active namespace that holds an active source or
a marker row in `loom.knowledge_catalog_index`, of an org that takes work, so the lines
of a namespace whose last source was removed become tombstones too. An inactive namespace
that holds a marker, such as one erased by a build that predates the index, is refreshed
as retired: each of its lines becomes a tombstone, with no card read and nothing
embedded, and the tombstones are purged 30 days later. A namespace is refreshed only
when it is due (`catalog_leg.index_due`): it has no marker row, its last refresh did not
finish, a source of it has a registry row written in or after the second its last
refresh started, or its marker is an hour old (`INDEX_REVISIT_S`). A namespace not due
is not refreshed and never marks the pass behind.

These ops refresh their namespace at once, beside the op: `knowledge.source.add` (shared,
crawl or connected), `knowledge.source.remove`, and a `knowledge.source.update` that
changes a field an index line holds (`description`, `item_descriptions`) or the card's
contract (`modes`, `lag_bounds`, `terms`). An update of `tags`, `item_tags` or
`authority` changes no line and starts no refresh. Every other change waits for the lane
until the namespace is next due: a `knowledge.source.worker_assign`, a
`knowledge.source.worker_register`, the contract a done `knowledge.source.worker.commit`
stores, a namespace's deactivation, and the item lists, modes and tiers a sync changes.
That is the next pass when the change wrote the source's registry row, and an hour after
the namespace's last refresh at most otherwise.

The lane's cost per pass:

- one read of the namespaces' markers, one row a namespace grouped by `org, namespace`.
  It reads the `card_type` column of every row of the table, and the other columns it
  names of every granule that holds a marker row: the key starts with `org, namespace`,
  so no key prefix narrows it;
- the active sources the pass already read;
- one directory read of the due namespaces that hold a marker, which tells an inactive
  one;
- one refresh per due namespace: a `FINAL` read of the namespace's index rows, the
  catalogue's reads of its cards (registry, shown cards, states and item rows) and the
  embeds of its changed lines.

A namespace not due costs only its part of the marker read. In steady state each
namespace is due about once an hour, so n namespaces cost n refreshes an hour, four at a
time; with a refresh of c seconds the lane keeps up while n × c stays under four times
the lane's running time in an hour. Past that the due namespaces wait for later passes,
oldest first, and the passes are marked behind.

Four namespaces refresh at once, each under its index lease, in no retag slot. A refresh
embeds the lines whose text, model or emitted width changed, inside the pass, in batches
of 64; it starts no batch once 20 seconds have passed since it took its lease or past 95%
of the pass's deadline, so a batch started before then can run past it. Each refresh
writes the namespace's marker row (card type `refresh`, no line and no vector, written as
removed so no search reads it) with the second it started, whether a line changed or not
and whether its cards' read or its embedding finished or failed; the table's key keeps
one marker a namespace, and a refresh that leaves a namespace no other row deletes its
marker, when it has one. A refresh that raised, stopped embedding at its bound or left
tombstones past their keep to purge names its marker `incomplete`, so the next pass takes
the namespace again, behind those refreshed before it. The state is in the `name` column,
since a marker row stands for no card and has no card name. The refresh that an op above
starts waits up to the index lease's 60-second TTL for a refresh the lane is running, so
the change is not lost behind that refresh's marker. The lane takes the due namespaces
with no marker first, then the others by their marker's time, the oldest first and by
name among equals, so a pass with time for four refreshes takes the four due namespaces
refreshed longest ago, and n due namespaces are each refreshed within ceil(n / 4) such
passes. The order is read from the index table, so the lane keeps nothing in the
worker's cursor, which the release leg's walk uses. A namespace whose rows lost their
marker, which only a failed marker write leaves, is found again through its active
sources. Nothing is read or written until every live replica runs the index table's
migration. A refresh that fails is noted on the pass and keeps the lines it had; it marks
no owner's tags pending and does not mark the pass behind, and the other namespaces go
on. A retag that raises stops this lane too. The pass counts the namespaces it refreshed
as `index_refreshed`; a namespace whose index lease another refresh holds is not counted.

### Attribution opt-out leg

A namespace's attribution opt-out list
([namespaces and sharing](../features/namespaces-and-sharing.md#attribution-opt-out))
rewrites its stored meeting maps right after the change is confirmed, and after a
meeting is moved into the namespace, for up to 60 seconds. The leg finishes what that
left: it reads the namespaces whose list is not empty with a digest of each list, 5,000
at a time in key order until it has read them all, and runs the rewrite
(`attribution_optout.rewrite_namespace`) of each whose digest differs from the one it
last recorded, or that it last ran 24 hours ago, which catches maps a released hold let
go and a rewrite that stopped.

A run rewrites each free map whose head names a listed person, then purges the versions
below every free head that no longer names one while a version below it does
(`speaker_matches.VERSIONS_NAMING`): the run's own rewrites, a meeting a sync wrote again
after the confirm, which `write_item` already relabelled, and a rewrite ClickHouse holds
since its publication. The leg records the digest and the time in a
`loom.code_index_state` row of the namespace, `attribution_opt_out`, under either memory
authority, only for a run that settled. A run that left a purge owed (a rewrite whose head
moved since its load, or one ClickHouse is still owed), or that could not read the list
or the holds over a page, is run again at the next pass. A namespace whose run failed is
noted on the pass and the leg goes on to the next. It starts no namespace once the pass's
deadline has passed, and a namespace it leaves with maps to rewrite marks the pass behind.

### Audit rows and pass ids

Each document a pass removes or defers leaves one `knowledge.document.removed` or
`knowledge.document.deferred` audit row with the sha256 of its address
(`address_sha256`), its item time and type, the cause, the source's name and the pass id;
the purge worker's `knowledge.document.purged` row carries `address_sha256`,
`purge_cause` and the purge's own pass id. The opt-out leg's purge of the versions below
a rewritten map's head writes the same row with `older_versions: true`, since the map
stays. No row holds a title, an address or an upstream id. The release leg's
`knowledge.delete` row names its documents by their hashes in `address_sha256s`, with
reason `legal_hold_released` and its pass id, and so do a
source retirement's `knowledge.delete` row and a `knowledge.source.exclude` row
(`address_sha256s` for the addresses excluded, `released_sha256s` for those let back in).

The Events tab of the audit log draws the rows of one pass as one line, grouped by
namespace, event type and pass id, and for a removal or a deferral by cause too: one pass
id covers one `govern_source` call, whose retention, follow-the-store and rule legs each
remove, and one line names one cause. Purges of older versions alone are a line apart
from whole purges, since one erasure id names both. The client builds the groups from the
rows it has loaded and reads a pass back when it is expanded; nothing is stored for a
group.

`audit.list` with `document` (an address, or a Drive or Slack link) matches the address's
forms against these hashes and the clear addresses of person deletes, moves and restores,
on the `(org, namespace, event_type)` prefix for ten event types; with `document_source`
and `document_day` it first reads the hashes of that source's `.removed` and `.deferred`
rows whose item time falls on the day, from the day's start less an hour, since no such
row is older than its meeting
([checking a document](../features/memory/retention-and-erasure.md#checking-whether-a-document-was-deleted)).
Both need a namespace admin.

## Blocked sources

A served source whose governed state cannot be read is `blocked`: its sync state's
`blocked` key lists the reasons, and `sync.status` reads `blocked` with the first reason
as `sync.reason`. Nothing is listed, fetched, written or deleted for it until the state
reads again. A source of any kind whose environment tier differs from the deployment's
is blocked the same way, first among the reasons
([environment tiers](security.md#environment-tiers)).

| Reason                       | Cause                                                                                | Remedy                                                               |
| ---------------------------- | ------------------------------------------------------------------------------------ | -------------------------------------------------------------------- |
| `retention_unreadable`       | the controls row, or an acting change row, does not decode                           | set the retention again, on or off, or cancel each unreadable change |
| `holds_unreadable`           | the namespace's legal holds could not be read                                        | check again (a sync request)                                         |
| `exclusion_rules_unreadable` | a rule row does not decode, or the rules could not be read                           | remove the unreadable rules, named with `confirm`; check again       |
| `suppression_unreadable`     | reserved for the words kept out after erasures                                       | —                                                                    |
| `optout_unreadable`          | a recording or Drive source's namespace's attribution opt-out list could not be read | check again (a sync request)                                         |
| `tier_mismatch`              | the source's environment tier differs from the deployment's with no override         | set its tier, or a namespace admin records an override               |

A sync turn and a pass both write the reasons they checked and found, so a reason clears
at the first turn or pass that reads the state.

## In the dashboard

A namespace admin opens **Privacy and retention…** from a source's row menu, before
**Retire**, or from the source's details. On a source whose copies live elsewhere the
item stays in the menu, unavailable, and says that retention applies to a source whose
copies live in the namespace. The dialog reads the source with `knowledge.source.inspect`
as it opens and names it by its name. Its Retention section moves through these steps:

| Step        | What it shows                                                                                                                                                                                                                  | What it sends                                                                                                                                                 |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| loading     | a loading line, no field                                                                                                                                                                                                       | nothing                                                                                                                                                       |
| load failed | the error and **Try again**                                                                                                                                                                                                    | the read again                                                                                                                                                |
| unreadable  | a warning that the values are defaults, not what was saved; **Delete automatically** as **On** and **Off** with neither picked, and on gdrive a scope with neither picked; **Save** stays off until one is                     | **On**: a dry run of the days (and scope) picked; **Off**: the turning-off step                                                                               |
| editing     | **Delete automatically**, the days inside the kind's sentence, **Applies to** on gdrive, the namespace's or org's retention when it deletes first; a pending change that does not decode adds **Cancel the unreadable change** | **Save**: a dry run of the fields that changed (notion, linear and github always name `all`); the unreadable change's dry run, then a `cancel_pending` per id |
| quiet       | the dry run deletes nothing now: "No meeting transcript is older than 30 days."                                                                                                                                                | **Save**: the change, with no confirm                                                                                                                         |
| confirming  | the counts of the dry run, never a clock time (the hour starts at the confirm), and "Type _name_ to confirm"; **Delete and save** stays off until the name is typed                                                            | the change with `confirm` and the dry run's hash; `preview_stale` previews again and says the documents changed                                               |
| turning off | what keeps the documents without retention, by kind                                                                                                                                                                            | `retention_days: 0`, with no dry run                                                                                                                          |
| waiting     | a retention change already pending, when it applies, **Stop the deletion** and **Keep it**                                                                                                                                     | `cancel_pending`, or nothing                                                                                                                                  |

Its **Exclusion rules** section lists every rule with who added it, what it deleted and
**Remove…**, which counts what comes back before the typed confirm (a `document` rule's
asks to let its document back in). **Add a rule** offers the kinds the source takes,
previews the matches and asks for the source's name when the rule deletes stored items;
the row's **Cancel** of a rule's pending change removes the rule through `set_rules`, and
a source blocked on unreadable rules offers **Save the exclusion rules again**.

The Documents page's **Exclude from its source…** sends an admin's `document` rule as a dry run
first, with the copy's title as the note; that one call says whether the source takes
rules, what deleting the copy removes, whether a legal hold covers it, and a Zoom
transcript's series (`meeting_id`). A source that takes none (`not_governable`,
`kind_not_ready`), a server without the op, and a writer get the restorable exclusion's
one-step confirm. Otherwise a dialog offers the restorable exclusion
(`knowledge.source.exclude`), **Delete for good now** (the `document` rule with `confirm`
and the dry run's hash) and, with a meeting id, **Never read this meeting series**, a
`meeting` rule whose own dry run is sent only when it is picked. A held copy cannot be
excluded, since excluding retires it and the hold refuses that, while a `document` rule's
deletion waits for the hold: the dialog opens on **Delete for good now** with the
restorable choice unavailable. A dry run that names a stored `document` rule for the copy
counts nothing, and a copy that rule names is still listed only while a hold keeps it, so
the dialog treats it as held, with nothing to add. A refused dry run leaves **Delete for
good now** unavailable with its words.

A recording source's dialog adds a Links section: turning **Recording links** on asks for
the source's name under the number of transcripts the server counted; turning them off
sends at once. Its **Delete transcripts Zoom has deleted** switch moves through the store
check: with no check, a failed or a stale one it offers **Check Zoom now**
(`start_store_check`); while one runs it shows "Checked 512 of 1,030." and reads the
source again every 10 seconds; from a done check, **Review and turn on…** sends the dry
run and then the same typed confirm as a retention change. Another kind shows that
documents deleted at the store are always removed. Each recording source's row shows the
check to admins: running, done (with **Review and turn on…**), failed or stale (with
**Check again**), and nothing once the source follows the store. The row of a served
source with no retention and no pending deletion says what keeps its documents ("No
retention: kept while Drive has them"), as `loom sources show` does, and Source details
summarise the retention, the pending deletions and what removals did to the decisions
mined from the source. The add form's **Delete automatically** sends `retention` with a
shared credential; on an answer whose `ignored_args` names it, the dialog stays open with
an alert that the source was added without retention and that **Privacy and retention…**
sets it after the upgrade, and offers only **Close**. The Zoom add form's **Delete
transcripts Zoom has deleted** sends `retention.follow_store`, and the form reads the
source back to say when the server did not apply it. Retiring a source without its
documents says that its retention ends and that its pending deletions are cancelled.

## Follow-the-store

Zoom deletes cloud recordings after the account's retention period, and its listing shows
only recent meetings, so a recording missing from a listing says nothing. A recording
source that follows the store (`follow_store` on its controls row) asks Zoom about each
stored transcript and removes those Zoom answers it deleted. Other kinds follow their
store always: a document deleted in Drive, Notion, Linear, Slack or GitHub is removed by
the sync, and `follow_store` on them answers `BAD_CONFIG` (`follow_store_fixed`). A
recording source that reads people's meetings (`config.scope: "users"` or `"account"`) follows the store
as one of meeting ids does: the check judges its transcripts by the person each was listed
for ([evidence](#evidence-of-deletion)), and its sync records the meetings it finds
deleted ([from the sync](#evidence-from-the-sync)). An update moves a source between the
two configs whether or not it follows the store.

### Evidence of deletion

Loom acts on positive evidence only. The store check asks about each stored transcript;
a meeting's summary is not asked about, since it retires with its transcript. For a cloud
transcript it asks Zoom's "get meeting recordings" (`GET /meetings/{uuid}/recordings`,
`recording.recording_state`) about its meeting instance (`metadata.ingested_from`), and
reads the answer as Zoom's API reference defines it (`recording.recording_answer`):

| Zoom's answer                                                                    | Series visible to the credential | Verdict                                                    |
| -------------------------------------------------------------------------------- | -------------------------------- | ---------------------------------------------------------- |
| a completed transcript file with no `deleted_time`                               | any                              | present                                                    |
| 200 whose transcript files (every file, with none listed) carry a `deleted_time` | any                              | missing (deleted or in the trash)                          |
| 200 with code 200 ("You do not have the right permissions")                      | any                              | unknown, counted in the log by its status and code         |
| any other 200 with no code: no completed transcript file                         | yes                              | missing (the transcript file was deleted)                  |
| 404 with code 3301 ("There is no recording for this meeting")                    | yes                              | missing                                                    |
| no transcript file, or 404 with code 3301                                        | no, or not known                 | unknown                                                    |
| any other 4xx but 401, 403 and 429: 404 with code 1001 or 400 with code 1010     | any                              | unknown, counted in the log by its status and code         |
| 403 on the recording                                                             | any                              | unknown                                                    |
| a server error or a timeout                                                      | any                              | unknown, asked once more at the end of the sweep           |
| 429                                                                              | any                              | none: the slice ends and the credential waits 60 s         |
| 401, or a refused token exchange                                                 | any                              | the check fails: "Zoom refused the credential: rotate it." |

Zoom's reference defines a file's `deleted_time` as the time the recording was deleted, and
documents it on the trash listing; an answer that marks every file the copy could be read
from deleted is evidence whatever the series. Codes 1001 and 1010 name the user, not the
recording, the reference gives a 200 with code 200 to a credential without the permission,
and a 404 with no code, or a code the reference does not give this endpoint, says nothing:
each is unknown. The server counts such answers for each source by status and code, and
logs a source's counts at its first such answer, then at most once a minute, and once more
as its store check or follow slice ends with what it still holds
(`zoom recording: <org>/<namespace>/<source>: answers that are no evidence since the last line: status <status> code <code> x<count>`),
so an operator sees every such answer and which source met it without a line per
transcript.
A stored instance's lookup (`ZoomDiscussionSource.gone`) reads the same answers: gone on a
404 with code 3301 or files marked deleted, still there on any other 200 that names no
code, and no answer on the rest.

A series is visible when Zoom answers its instance listing for the meeting id. A
transcript's meeting id is `metadata.source_meeting_id`, else the one its title names
(`sources.meeting_id_of`), else the instance listings' uuid-to-id map, else the source's
one configured id. A meeting id the source no longer configures is listed too, once a
slice, the first time Zoom answers 404 with code 3301 or no transcript for one of its
transcripts; a transcript with no meeting id is visible only when every configured id is.
When no configured id is visible the check fails: "Zoom no longer shows this source's
meetings to its credential." Only a missing verdict writes a candidate record
(`document_removals`, cause `store_deleted`); the check itself never deletes.

A copy read from a meeting transcript (revision `<start>#meeting`) has no cloud recording
to ask about, so the check asks Zoom's meeting transcript of its instance
(`GET /meetings/{uuid}/transcript`, `recording.meeting_transcript_state`) instead. Zoom
answering it `DELETED_OR_TRASHED` is missing whether or not the series is visible: it is
the answer the sync records ([from the sync](#evidence-from-the-sync)). A transcript Zoom
can give is present. Every other answer is unknown: a 404 or `NO_TRANSCRIPT_DATA` may mean
Zoom does not know the meeting, and one it is still making or answers `UNSUPPORTED` for
is no deletion. Errors are judged as for a cloud transcript.

A transcriber's copy of a meeting with no transcript (revision `stt:<start>`) was read
from the recording's audio or video, which has no transcript file by definition, so the
check asks "get meeting recordings" whether that media is still there
(`recording.recording_state` with `media`): a completed audio (`M4A`), video (`MP4`) or
transcript file is present, the last because the store's transcript replaces the copy at
a later listing. Each of those files carrying a `deleted_time` is missing at once, as in
the table. Recordings with none of them, and a 404 with code 3301, are judged as the table
judges a cloud transcript's absence, by the series.

A source that reads people's meetings configures no meeting id. Its transcripts name the
person they were listed for (`metadata.source_host_key`, the key the walk gives each
person; a transcriber's copy takes it from its job, which the listing that queued it
named), and a person stands for the series: the series is visible while Zoom's user
lookup (`GET /users/{user}`, `recording.get_user`) answers for that person, asked once a
slice and only when one of their transcripts is answered 404 with code 3301 or no
transcript. A 404 or a 403 on the lookup is not visible; a 429, a 401 and a server error
end the slice as they do for an instance listing. A slice opens by looking up the source's
people in walk order, at most 20 (`OPEN_HOSTS`), until Zoom knows one; when it knows none,
the check fails as above. A transcript that names no person (written while the source
listed meeting ids) is judged by its meeting id, as a source of meeting ids judges a
meeting it no longer configures; with none, its verdict is unknown.

A source that reads the whole account (`config.scope: "account"`) stands each person for
the series the same way, but reads them from one listing of the account's active users
(`GET /users`, `recording.list_users`) when a slice opens, with the excluded people left
out as the walk leaves them: a listed person is visible with no lookup. Each page of the
listing waits its turn on the credential's pace as any other request does. The listing
reads up to one person past the lower of two limits: the people of the pages that half of
the slice's time left can read at that pace (`LISTING_SHARE`), so a slice keeps as long
again to ask about its transcripts and never spends its time on a listing it cannot
finish, and `knowledge_recording_account_max_users`, as the turn's listing reads. An
account within both limits is read whole, and one with more people than either is read
from its first page alone. A listing read whole serves the lane's later slices in that
pass, which share the credential and so the account. A transcript of a person the listing
does not name (one who left the account, an excluded one, or one past the bound or past
what the slice could list) is judged by its meeting id, as above. A listing read whole
that names no one fails the check as above; with one read in part, every transcript is
then judged by its meeting id. A 429 or a server error on it ends the slice as for an
instance listing, and a 401 or a 403 (a credential without the users scope) fails the
check as a refused credential does.

#### A recording in Zoom's trash

Moving a recording to the trash is how its owner deletes it: Zoom's reference lets the
owner recover it for up to 30 days. The reference documents a `deleted_time` on each file
of a trashed recording in the trash listing, and code 3301 on a 404 for a meeting with no
recording, but not which of them "get meeting recordings" answers while the recording is
in the trash, and no live answer is recorded here. Loom reads each answer the reference
defines:

- 404 with code 3301: missing while the series is visible, so the check and the follow
  sweeps count the recording missing from the trash on, and Loom removes its copy while
  the owner could still recover the recording.
- 200 whose files carry a `deleted_time`: missing whatever the series, as above.
- 200 with the files and no `deleted_time`: present while the recording is in the trash.
  Loom removes its copy at the first follow sweep after Zoom answers one of the two above,
  then the next governance pass; a meeting more than 30 days old is asked about by the
  weekly sweep alone.
- Anything else: unknown, counted in the log by its status and code, and the copy stays.

A source that reads people's meetings also finds a trashed recording in its person's
trash at its next full listing ([from the sync](#evidence-from-the-sync)), so Loom removes
its copy by then whatever "get meeting recordings" answers, unless
[the share guard](#the-share-guard) holds it.

`dev/check_zoom_trash.py` records the live answer. It takes the recording source's own
credential and the credential of a server-to-server app of the same account that may also
trash and recover recordings (`cloud_recording:delete:meeting_recording:admin`,
`cloud_recording:update:recover_meeting_recordings:admin`) in environment variables, and
the `uuid` of a test meeting's instance with a cloud transcript (from
`GET /users/{userId}/recordings`). Record a meeting for the run: one that ends with exit 1
leaves its recording in the trash, which Zoom empties after 30 days.

```bash
ZOOM_SOURCE_CREDENTIAL='{"account_id": "…", "client_id": "…", "client_secret": "…"}' \
ZOOM_ADMIN_CREDENTIAL='{"account_id": "…", "client_id": "…", "client_secret": "…"}' \
LOOM_API_KEY=<namespace admin token> LOOM_BASE_URL=https://loom.example.com \
  python dev/check_zoom_trash.py --uuid '<instance uuid>' \
    --org acme --namespace legal --source zoom-trash-check
```

It asks "get meeting recordings" with the source's token, then reads the Loom source and
stops with nothing trashed when the source follows the store or holds a pending change
that turns following on, since its sweeps would count the trashed recording missing and
governance would remove the copy. It moves the recording to the trash
(`DELETE /meetings/{uuid}/recordings?action=trash`), asks again, starts a store check of
the source and waits for it to end, up to `--wait` (900 s by default). It then recovers
the recording (`PUT /meetings/{uuid}/recordings/status`) unless Zoom refused the trash
with a 4xx other than 429, whatever happened once the trash request was sent, a Ctrl-C, a
SIGTERM or an unexpected error included, and asks a last time. Once Zoom answers the
recording again it starts another store check, since following turned on from the one
that found the recording missing would remove the copy of a recording that exists. When
the report's `next_check` says `started: false`, or the run stopped before it, run a store
check to its end before turning following on for the source.

It prints each answer's status and error code, the names of the body's fields and of each
file's, each file's type, status and `deleted_time`, and how the store check reads it. It
keeps no link, id or person of Zoom's: not the uuid it was given, and not Zoom's error
message, which can name a user, an account or a meeting. It prints the store check as
`knowledge.source.inspect` answers it. The source should hold only that meeting's
transcript, so `missing_at_store` 1 says the check found it missing; the server must run
the `knowledge_store_check` worker. When every start answered a check already running
(`store_check_started` false), the check recorded may have begun before the trash, and
when the check was still running at `--wait` its counts are partial: the report's `error`
names either. Without `--source` it records Zoom's answers alone. Exit 0 says Zoom answers
the recording with its transcript again, 1 that it may still be in the trash (recover it
in the Zoom web portal), and 2 that nothing was trashed. An answer the rows above do not
name is one Zoom's reference does not define, which Loom reads as unknown, and a field
name the report lists that this section does not name is a mark the reference does not
document.

#### Evidence from the sync

A sync turn of a source that follows the store, as its turn's controls say, records Zoom's
deletions itself, on Zoom's word alone:

- A meeting instance with no cloud transcript whose meeting transcript Zoom answers
  `DELETED_OR_TRASHED` (`recording.meeting_transcript`), on either config.
- On a full listing of a source that reads people's meetings, each person's trash for the
  same window (`GET /users/{user}/recordings` with `trash=true` and
  `trash_type=meeting_recordings`): a meeting there that none of the turn's live listings
  names, with a transcript file, or with the audio or video file a stored transcriber's
  copy (`stt:` revision, from the copies the full listing read at its start) was read
  from. A meeting in both listings moved between the two requests, so it is kept, and the
  next full listing settles it. Any other trashed recording with no transcript file is no
  evidence: it says nothing of the meeting transcript a copy may have been read from,
  which the store check, or the turn when it reads that meeting transcript, asks about. A
  trashed meeting whose summary Zoom still lists is recorded and never written from its
  meeting transcript first. A person's trash is recorded once their window is written: a
  window the turn does not finish records none of it, and the next turn lists it again. A
  meeting two of the source's people list (one person named by id and by email) is
  recorded once a turn. A trash listing Zoom refuses records nothing; a rate limit ends
  the turn as on any listing, before the person's window is written. An incremental
  listing reads no trash, and a source that does not follow the store sends no trash
  request.

When the turn found any, after each person's window and at the turn's end, it reads the
controls again, and while the source still follows the store it records a
`store_deleted` candidate under `follow_store:<source id>` for each live copy of those
meetings, the transcript and the summary (`record_store_deleted`), with the `lookup`
mechanism. It then reads the controls once more, after the write whether or not it
completed, and cancels the follow id's candidates if following went off meanwhile.
`sync.store_deleted` counts the meetings recorded since the last full listing began: the
first turn of a full listing starts it again from 0, a turn outside one adds to it, and a
turn of a source that no longer follows the store writes 0. The governance pass removes
them with the follow sweeps' candidates, unless [the share guard](#the-share-guard) holds
them.

A full listing that reads the trash also cancels, at the turn's end, the open follow
candidates of each meeting it listed live with a transcript file, or with the audio or
video of a transcriber's copy, the transcript's and the summary's
(`document_removals.cancel_candidates_at`, which pages the follow id's open candidates,
usually none, rather than reading every address listed): Zoom shows the meeting, as after
its owner restores it from the trash, so a candidate a trash listing or a follow sweep
recorded is stale, however long the share guard held it. Any other meeting listed with no
transcript file keeps its candidates: the listing says nothing of the meeting transcript
its copy may have been read from.

#### The share guard

The governance leg that removes the follow id's candidates first counts the open ones
(`document_removals.count_candidates`) beside the source's live copies
(`count_documents`). When they are more than `LOOM_KNOWLEDGE_SOURCE_ABSENT_SHARE_MAX` of
the copies and the source holds at least 20 (`absent_over_share`, the rule an assigned
source's absent copies follow), the leg removes none and writes their number to the
governance row's `counts.store_deleted_held`; list and inspect answer it in
`sync.store_deleted_held` while the source follows the store. The candidates stay open,
so a later pass that finds them inside the share removes them and writes 0. A confirmed
check's candidates are not held: an admin reviewed their count. That review is the way
out: turning following off cancels the follow candidates and writes the held count 0,
and a store check then finds the same deletions for the admin to review and turn on
again. The check finds a meeting transcript Zoom answered deleted or trashed at once, as
the turn did. It finds a cloud recording held on the trash listing's word only once Zoom
answers it missing ([a recording in Zoom's trash](#a-recording-in-zooms-trash)): at once
when Zoom answers a trashed recording 404 with code 3301 or marks its files deleted, and
otherwise only after Zoom deletes it for good, up to 30 days after it was trashed. Until
then the check finds none of those, turning following on again takes effect at once when
nothing else is missing, and the next full listing records the same meetings from the
trash and holds them again while they are over the share.

### The store check and its states

`set_retention` with `start_store_check`, sent alone, starts a check (`sc_` and 12 hex
characters): it writes the state row `running`, with `total` from the source's document
count and the id of the check it replaces, under the sources lease (five statements). The
new check's first slice cancels the replaced check's open candidates before it records
any, since an open record of an address hides it from a new one; when that cancel fails,
the id stays for the next slice. A running check is answered as is; a pending
`store_check` change refuses with `change_pending`, since a new check would cancel the
candidates that change is bound to; a source that follows the store refuses with
`BAD_CONFIG` (`follow_store_on`), since its sweeps ask Zoom already and governance removes
only the follow and confirmed candidates; source syncing off on the deployment refuses
with `BAD_CONFIG` (`sync_off`). The answer's `store_check.check_id` is the id a later
`store_check` change names in `next.check_id`; the audit row of a start has the action
`store_check` and the same `check_id`, and a call answered with the running check reads
`unchanged`.

The state row in `loom.code_index_state` holds the source id in `state_value` and a JSON
`detail`: the check's id, the id of the check it replaced until its first slice cancels
that one's candidates, state, `checked`, `total`, `missing_at_store`, start and end,
error, keyset cursor, the retry list (at most 200), `next_attempt_at`, and the two follow
sweeps. A row of another source id reads as `none`; a row that does not decode reads
`failed` ("Loom couldn't read this check; check again."), never `done`. Every write is a
read, merge and write under the sources lease, so a start and a worker slice never write
over each other. The answer's `stale` is computed at read: a `done` check whose
`usable_until` (7 days after it finished) has passed.

### Turning it on

`follow_store: true` is saved in a change of its own (`one_change` with a retention
field) and needs a done check: otherwise a dry run answers `store_check` with no
`would_delete`, and a confirm answers 409 `PRECONDITION_FAILED` (`store_check_required`).
From a done check, the plan is the check's candidates whose documents are still live
copies of the source, the same at every `as_of`, so the preview hash and its buckets work
as for retention. With no item it is on at once, and when the check found transcripts
whose copies are gone already, the check id goes into `unsettled` under the lease and
its candidates are cancelled after it: no change settles them, and their open records
would hide those addresses from the follow sweeps. Otherwise the confirm opens a pending
change of cause `store_check`, `previous` `{"follow_store": false}` and `next`
`{"follow_store": true, "check_id": …}`. The confirm also re-reads the check under the
lease, so a check replaced or gone stale after the preview refuses. The check wrote the
candidate records, so the confirm writes none.

Cancelling a pending `store_check` change cancels by its `pc_` id, which names no
candidate: the check stays done with its candidates, and **Review and turn on…** previews
the same documents until the check goes stale or is replaced. `follow_store: false` is in
force at once. Under the lease it puts the follow id and the ids of the checks that turned
the switch on into `unsettled`, then writes the controls; after the lease it cancels their
candidates. A retry finds the switch off and answers unchanged, so governance finishes a
cancel the op did not. A governance pass that reads the new controls removes nothing, and
one that read the old ones stops at its next batch's version check. A held transcript that
check found stays deferred and is removed when its hold is released
([released holds](#released-holds)). Beside a pending retention change it answers
`change_pending`, since that change's `next` carries `follow_store: true` and would turn it
back on when it applies. A follow sweep reads the controls again when it ends, a failed one
too (its records are written before a later page or its save can fail), and cancels the
follow id's candidates when the source no longer follows, since the op's cancel may have
run before its records.

Either switch over a controls row that does not decode, a dry run too, answers 409
`PRECONDITION_FAILED` with `reason` `retention_unreadable` and writes nothing: saved beside
the defaults, it would undo the row's retention, scope and secret policy, so the retention
is set again first.

### The worker

The `knowledge_store_check` worker (every 300 s, a pass of at most 240 s, 15 s after a
pass that left work, `LOOM_KNOWLEDGE_STORE_CHECK_BEHIND_INTERVAL_SECONDS`) finds its
sources with three statements: the controls rows with `follow_store` on, every store check
row that names a source id, and the active sources. A served recording source with a
running check or with `follow_store` on is due. A store check row no active source holds
(a removal by a build without follow-the-store leaves one, as does a slice that saved
after its source was removed) is settled first: under that name's store check lease, the
candidates of its source's follow id, its check and the check that one replaced are
cancelled, then the row is emptied unless it changed meanwhile. One statement more finds
which of their namespaces are inactive, and those rows are left alone. A source added
again under such a name waits until its row is settled. It serves the due sources in
lanes, one
per credential (the first 16 hex characters of the credential's sha256, held in memory
only), at most 32 lanes side by side; with more credentials, those left out come first in
the next pass, from a cursor that names a lane by its first source's id. The next pass
starts at the lane that holds that source, else at the first lane named after it, so a
lane whose sources changed between passes keeps its turn. Each lane asks
Zoom twice a second (`PACE_S` 0.5 s), well under Zoom's per-account limit beside the
sync's own calls, and stops at 80% of the pass. Within a lane the running checks go first,
oldest first, each taking an equal share of the time left; follow sweeps keep at least a
quarter of the lane's time (`FOLLOW_FLOOR`) while a check runs. A follow sweep reads the
stored transcripts of the last 30 days every day and every stored transcript every week,
each resuming from its cursor, and writes `store_deleted` candidates under the change id
`follow_store:<source id>`.

A source the store made wait has no slice and is not counted as work left, so it does not
keep the worker on its 15 s cadence. A 429, or a server error on the token exchange or an
instance listing, makes the credential wait 60 s: the slice ends, and the later sources of
its lane take the same wait without asking Zoom. A follow source whose credential Zoom
refused, or which sees none of its meetings, waits an hour (a check fails instead). The
first pass after the wait takes it up. A slice that changed nothing writes no state row,
and a slice that raised is noted as the pass's failure, which takes the supervisor's retry
wait.

The worker never deletes and never takes a source's turn lease: the governance pass
removes the candidates (step 4 of [the pass](#the-governance-pass)), decided on each
document's head. A document whose head is gone is removed (the record closes, with no
tombstone); a live head is removed only when it still carries the source's tag and, if the
record names a document id, that id; any other is cancelled, since the sync writes a
transcript again only when Zoom lists it. Under the Postgres authority, before the leg
cancels a candidate it asks, in the read a list delete uses, whether its address has a
head above the row it read; with one the source's pass fails with 409 (`HeadUnpublished`,
or `HeadMoved` for a head a write committed since that read) and the candidate stays a
candidate ([storage authority](storage-authority.md#knowledge-documents)). A controls
version that moved between batches stops the leg until the next pass.

Each verdict counts on `loom.knowledge.store_check.checked`, by `mode` (`check` or
`follow`) and `verdict`; the pass's public counts are `checked`, `missing` and `failed`
([telemetry](../features/observability/telemetry.md)).

### Throughput

A lane serves about 0.8 × 240 / 0.5 ≈ 384 requests a pass. A busy cycle is 240 + 15 =
255 s, about 14 passes an hour, so a lane asks about 5,400 times an hour; with more than
32 credentials, each gets 5,400 × 32 / M. A check of 10,000 transcripts alone on its
credential takes about 1.9 hours, about 2.5 hours beside follow sources, and two checks on
one credential beside follow sources about 4.9 hours. Follow mode at 10,000 stored
transcripts (1,000 of them recent) needs about 2,400 requests a day per source. The floor
of a quarter of a lane, about 32,000 requests a day, keeps about 13 such sources per
credential on schedule while a check runs and about 50 without one, so every stored
transcript is asked about at least every 7 days.

## Owner-managed copies

A table or push source copies documents its owner keeps in a system of its own: the
team's table, or the store the owner's service pushes from. Retention, an exclusion, a
removal and an erasure remove Loom's copy and never the owner's. Such a source may name
an owner webhook on its card (`knowledge.source.worker_assign` with `owner_webhook`): a
webhook of the namespace that takes `source.erasure_notice`, the event that tells the
owner an erasure removed documents of the source, so the owner erases its own copy. Its
body names the source, its id, how many documents the erasure reached and the erasure,
with `raw_copy: "owner_managed"`, and holds no document text, upstream id or person
([the guide](../guides/document-worker-as-a-service.md#owner-webhook-and-derived-documents)).

A `namespace`, `namespace_list` or `speaker` erasure tells the owner of each such source
whose copies it reached. Its step `source_owner.capture` records one notice a source in
the ledger row's `detail`: a namespace erasure's before its sources retire, counting each
source's live copies across the erased namespaces, their derived shadows and mirrors; a
person erasure's once its documents are rewritten, counting the copies it recorded
rewriting or removing. Each notice takes the source's owner webhook when the card names
one that still takes the notice, else an email to the verified address of the account
that assigned the source when the server sends mail, else none, which is recorded failed
with `reason: "no_channel"`. The record holds no address: the email's is read again when
it is sent, and a read that fails fails the step, which runs again. One erasure records
1000 notices at most; the sources past them are counted by namespace and answered as
`owner_notices_cut`, and their owners are not told. Once Loom's own deletes are done, the
outbox's among them, `source_owner.notify` enqueues each webhook notice
(`state: "enqueued"`) and sends each email (`delivered`, or failed `mail_off` or
`mail_refused`); the external backends, which hold no source copies, run after it. A
webhook notice is enqueued only once every live process runs migration 423
(`machines.fleet_at`), since an older build's delivery worker reads the event as a memory
event ([rolling upgrades](rolling-upgrades.md), rule 852); until then it stays `pending`.
What the step sent is checkpointed before it ends, also when the call's write deadline
stops it, so a run again sends none of it twice. A notice that cannot be stored fails the
step, which runs again; a repeat has the same event id, one per webhook, erasure and
source, so even a repeat after a crash reaches the receiver as one event, while an email
sent just before a crash may go out again. Each `erasure_recovery` pass
reads up to 200 completed erasures with open notices, on from where the last full pass
stopped. It settles each webhook notice by its delivery: `delivered`, or failed
`webhook_missing` (the webhook was removed), `webhook_dead` (the delivery was given up)
or `webhook_unknown` (no outcome within the 3 days the delivery records are kept from the
notice's enqueue). It sends each notice still `pending`, one held for the rollout or one a
build without the notify step completed past. The row is rewritten only while its
`detail` reads as it did, so a run of the saga that wrote since keeps its own, and the
pass logs and counts a row once it reads what the pass wrote. Two passes that overlap, as
two colours do during a deploy, may both send an email a completed erasure left pending,
as a crash just after the send may. `erasure.status` answers the notices as
`owner_notices`, a person receipt's limited to the namespaces in the reader's view and a
mirror receipt's without counts; a notice is no residue: the census leaves the outbox's
notices out, and under the Postgres authority each is a job filed in namespace '' as
`memory.erased` is. A restore's replay sends none again: the owner steps are no step it
replays, and the Postgres ledger keeps a namespace erasure's `detail`, which a replay
writes the request row again from, without the notices.

The card's `derived` flag says the source's documents are produced from Loom reads: every
document it stores declares the namespaces it came from (`labels`) or a run whose reads
it derives from (`derived_from_run`), and one that declares neither is refused
`derivation_required`. Both columns are written only once every live replica runs
migration 418, which adds them; until then the assignment that sets either answers
`OVERLOADED` with `reason: "rollout_incomplete"`, as does `webhook.register` of
`source.erasure_notice`.

## Rolling upgrades and the fleet gate

Migration 254 adds the three tables. A build a release behind reads neither and never
rewrites them, so it cannot drop a retention set here, and it never fetches by them. So
that no such build syncs an item past a retention it does not read, every write of
source controls (`set_retention` that writes or starts a store check, an add with
`retention` or `recording_links`, an update of `recording_links`) answers `OVERLOADED`
with `retry_after_s` 30 until every live replica runs migration 254; a dry run is
answered. The governance worker runs on the leader only. The rule is
[rolling upgrades](rolling-upgrades.md) rule 334. Migration 260 adds the rules table,
and every rule write waits for it the same way (rule 367). A build that reads every
row of the rules table as an exclusion rule takes a [profile row](#profile-rows) for one
it cannot decode and blocks the source, so no profile row may be written while such a
build serves: a profile write waits for the link writers' gate, migration 324, which no
such build reports. For the same reason a rule of the kinds `author`, `label`, `container`,
`path_prefix` or `min_length` is written, by `set_rules` or by an add, only once every
live replica runs migration 295 (rule 530); a dry run, and a call that adds only the
earlier kinds, are answered. A replica without follow-the-store keeps the switch as
stored but neither checks Zoom nor removes what Zoom deleted (rule 401). Retention and the
first-run window of an [assigned source](#assigned-sources) are written only once every
live replica runs migration 421, which adds `backfill_days`; until then `set_retention`
on such a source answers `OVERLOADED` with `reason: "rollout_incomplete"`, and a dry run
is answered (rule 850).

The thread cut needs no gate (rule 483). Its two keys of the governance row,
`thread_after` and `purge_owed`, hold no change id, and a build a release behind keeps
both as stored when it writes the row, so an owed purge waits for this build's next pass
rather than being lost. That build writes a thread whole and applies a change that only
cuts threads at once; this build's next pass cuts them.

## Memory authorities

Under the Postgres memory authority document lifetimes are bounded by source retention
and namespace retention, never by table TTLs: governance removes through the document
funnel (`knowledge_heads` first), and the purge worker finishes. The four tables and the
governance rows stay in ClickHouse in both modes, placed with `knowledge_sources` for the
move to Postgres ([storage authority](storage-authority.md)).

## Removing a source

Retiring or deactivating a source, under the sources lease, writes its pending changes
`cancelled`, writes its controls back to the defaults (so a governance leg that is running
stops before its next batch), and resets its governance row, keeping the `unsettled` ids
and adding the changes just cancelled. A recording source's row also gains its follow id
(`follow_store:<source id>`, when it followed), its store check's id and the id of the
check it replaced, when that check has not run yet, and its store check row is written
empty. A removal cancels those ids' candidate records after the lease; what it could not
finish, and the ids of sources retired with their namespace or repository, the next
governance pass settles while the namespace is active. A store check row a removal left
(by a build without follow-the-store) is settled by the store check worker
([the worker](#the-worker)), and a check started on a source added again under the name
cancels that row's candidates before it writes its own. A source added again under the
name reads none of it: every row names the source id it was written for. Erasing the
namespace deletes the four tables' rows once every sync turn and governance visit of its
sources has ended.

## Removing a source for good

`knowledge.source.remove` with `delete_documents` removes every copy of a source's
documents for good (a person's act: MCP refuses the field). It waits for the fleet
([rolling upgrades](rolling-upgrades.md) rule 522), then, under the sources lease, counts
the live copies where they live (the namespace, the mirror for a mirrored source, the
source's key range for an assigned one) and writes a change of cause `source_removed`,
state `applied`, with the count, the reason, the requester and who confirmed it, before
the retired source row, and stamps the change and the queue entry with one time, to the
millisecond. The retirement queue takes the change only at its entry's own time, so a
change left by an earlier request that failed before it retired the source never turns
a later removal that keeps the copies restorable into one for good, even within the
same second. After the lease it removes copies
through `document_removals.privacy_remove` for up to the request's bound and answers
what is left, then emails the source's admins (a mirrored source's count withheld). The
sync worker's retirement of the removed source and the retirement queue's entry read the
change first: with it, they remove the rest the same way, page by page, skip what is
already deferred under the change, and clear the request once only held copies are left;
a held copy waits under cause `source_removed`, and the `("*", "source_removed")`
evaluator removes it at the release. Once the live copies are gone, each removal also
records the source's copies deleted restorably inside the restore window (by a removal
that kept them, an exclusion or the sync), no earlier than the source's registration, so
an earlier source of the same name keeps its own: a restore of one answers `purged`, and
the purge deletes every version. A copy a privacy record already covers is left alone. A change they cannot read skips the source with a
logged error and never falls back to a restorable retirement; without one (a removal
that kept its documents), they retire restorably. A worker pass removes inside its
time budget and its document bound, which each removed copy lowers. The audit row names
the reason, the requester sent (a principal, or an email address as `{"hmac"}`: a hash
keyed by the root secret and bound to the org and namespace, `removal_audit.requester_hmac`;
none when the caller is the requester, whom the row names as its actor), what is left and
the change id; the change row holds the requester in full. The rows of
`knowledge.source.exclude` and `knowledge.source.set_rules` name a requester the same way,
and the ledger rows of a removal, an exclusion and a rule change keep none of it.

The keyed hash is the hex HMAC-SHA-256 of
`json.dumps([org, namespace, address], separators=(",", ":"), ensure_ascii=False)`
encoded as UTF-8, the address case-folded as the requester is stored, under a key that is
the HMAC-SHA-256 of the label `removal-requester-audit` under the root secret
(`LOOM_JWT_SECRET`; `server.observability.audit.keyed`). Without the secret, a reader of
the rows confirms a guessed address only by making the server hash it in that namespace:
whoever may change a source's exclusion list there, by an exclusion that changes nothing,
or a namespace admin, by a `knowledge.source.set_rules` dry run, and each call writes a
row naming its caller. The same address gives another value in another namespace, so one
requester's rows in two namespaces do not match, and rows written before and after a
rotation of the root secret no longer match.

## Revocation of a rolling source

A rolling source's copies are kept only while its owner's credential stands. When Loom
learns that the credential was revoked, it removes and purges every copy derived from the
source within `LOOM_ROLLING_REVOCATION_PURGE_S` (3600 s by default, at least 1800 s: one
governance interval, one pass and the wait for the purge's deletes).

Two triggers queue the source, each under the sources lease it already holds: a connected
account stopped (a disconnect, a refused refresh, or a reconnect under another provider
identity, which revokes the old credential with the provider; cause `credential_revoked`)
and a source worker's report that its access was withdrawn (cause `access_revoked`). A
refused refresh is the provider's 400 answer `invalid_grant`, a refresh token the owner
revoked or that expired. A refresh that fails otherwise once its request went out (a
timeout, a provider fault, a cancel, a failure of Loom's own) stops the account too, as
the old refresh token may be spent, but queues no purge: the owner's grant still stands.
Nor does a reconnect under the same provider identity, which stops the old account while
its owner still grants the credential: the stopped sources keep their restorable
retirement. Each trigger first queues the source's restorable retirement, and writes the
revocation entry only when the source's card computes the rung `rolling`, or when its mode
cannot be read. An entry already pending keeps its earlier time and its walk; a revocation
from a newer registry row (the source assigned again since) moves the entry to that row
and adds the homes that row reaches after the entry's own, so copies synced to a mirror
since are walked too. The leg takes the same lease for each decision on an entry and each
write of it, which it makes over the stored entry read again, so it keeps such a move: a
home added while it walks is walked in the same pass, and one added after the walk ended
leaves the entry pending for the next. A connected source the stop finds stopped already
queues nothing: it learned of its revocation when it stopped, and a connected source is
never active again (its sources are added anew after a reconnect). The entry is due
`LOOM_ROLLING_REVOCATION_PURGE_S` after the moment Loom learned of the revocation, and the
write leaves a `knowledge.source.revocation_learned` audit row whose actor is the
trigger's principal.

The queue is one `loom.code_index_state` row per source, keyed
`knowledge_source_revocation:<source id>` under the source's registry namespace, under
either memory authority. The retirement worker pages its own prefix alone, so no build
without the queue reads an entry. A revocation such a build handles during a rolling
upgrade is not purged: its disconnect or `access_revoked` report queues only the restorable
retirement, and no catch-up queues the purge later, because that retirement entry reads the
same as one a removal that keeps its copies leaves, which a purge must not delete. The
entry holds the source's name and id, its kind, every namespace its copies can be in (the
namespace or a mirrored source's mirror, and for a worker source both while its namespace
has a mirror, since a switch of its access leaves its copies at the previous home), how
they are found (a native source's tag, a worker source's address prefix), whether its mode
read `rolling` when it was queued, the registry row's version then, the times to the
second, the walk's and the receipts delete's positions and the counts: no document content.

The governance pass runs the revocation leg first. It reads the pending entries in key
order, 40 a page, and takes each page's entries in order of `due_by`. A row this build
cannot read is skipped and counted, and the next page starts after it. Once the leg's
share is spent it starts no more entries and counts what is left in one statement. Before
each batch it purges, the leg reads whether a purged table has an unfinished mutation
(another writer's, or one a replica has yet to apply), as the document purge worker does;
when one has, it purges nothing more that pass and leaves the entries pending. An entry
whose source read its upstream again after Loom learned of the revocation ends
`cancelled`, with no copy walked: a turn of its worker ended without an error since (the
sync state's `verified_at`) and no turn after it reported the access revoked, so the
copies are the source's own again, as the release evaluator below decides for a deferral.
A newer registry row is no such evidence: a pause or a discovery switch writes one, and a
paused source takes no turn that would queue the purge again. A source assigned again
syncs its copies again after the purge. For each other entry the leg reads the source's
mode again: a source no longer rolling ends `not_rolling` and keeps its restorable
retirement. A source whose mode or legal holds cannot be read keeps its entry and purges
nothing. An entry whose registry row is gone or whose name a new registration now holds
cannot be read again: the mode read when it was queued decides, and the copies are found
by the entry's own fields. One whose mode was unread then, or whose copies carry the
name's tag that a new registration's copies share, ends `not_rolling`. Otherwise the leg
walks the copies the source's sync wrote at each of its homes, tombstoned ones included,
200 addresses at a time (a document a member wrote, even at a copy's address, is the
member's and is not walked). A walk by the name's tag leaves a copy deleted before the
source was registered: the tag also marks what an earlier source of the name retired, and
`add` refuses the name while one of those is live, as the removal for good bounds its
restorable deletions. Each slice goes through `document_removals.privacy_remove` with
cause `credential_revoked` and mechanism `revocation`, then
`document_removals.purge_batch` purges its records with the vector window closing at the
entry's `due_by`. After the walk, records a purge left `removed` are purged again.

A held address gets a `deferred` record naming its holds, and the
`("*", "credential_revoked")` release evaluator removes it when the last hold is released,
unless the registration that wrote it read its upstream again after the record; a newer
row, or a later registration of the same name, does not cancel it. A mirror holds no
registry row, so a record there is judged by the row of the namespace the mirror serves,
and a Slack source's by Slack's own evaluator. The held copy stayed live, and the receipts
of its reads while the hold kept it would otherwise outlive it. Each pass of the leg reads
the done entries that count deferred copies, 40 a page, and sends one probe for each:
whether a record of the source at any of its homes changed state since the entry last
looked (from the start of its finish on), one statement with no `FINAL` and a `LIMIT 1`,
since a record's change time moves only with its state. Only after such a change does it
read the counts, delete the receipts of each copy whose record is `removed` or `purged`
since then (by address, as the finish below does), and write the entry's counts and holds
again. While no hold lets a copy go, a pass reads one page of the queue and sends one
probe per such entry. A failed delete leaves the entry as it was, so the next pass deletes
them; a copy the release returned to its source keeps its receipts. A finish that a later
pass resumes (its receipts delete cut by the share, a home added since its walk, a step
that failed) deletes the same way the receipts of each copy released since the earlier
pass began it: the finished entry looks for changes only from the start of the finish that
wrote it. A revocation queued over a done entry that still counts deferred copies writes a
new entry that takes over following their release: it keeps the done entry's homes, counts
its deferred records from that entry's learned time and, as a resumed finish does, deletes
the receipts of the copies released since that entry last looked.

The records of what the leg purged are written once it has walked every entry it reached. A
batch whose write fails writes none of its own, and the next pass purges those records
again. Then the leg finishes each entry whose walk ended, none once its share is spent:
those left are walked and recorded, and the next pass finishes them with nothing to purge.
When no record of the source is left `removed`, the entry deletes the read receipts of each
home's copies from both receipt tables, keeping its position on the entry: a delete the
share cuts goes on from there in the next pass, and a retry of the finish deletes nothing
again. First those of each copy its records name, by the copy's address whatever source they
name, 1,000 addresses a statement: a recalled document's receipt (a search hit, a passage
`memory.ask` gave the model) names its address and no source. A mirror's copy is also
answered under the source's namespace at its address without the mirror's `#<source id>`, so
the recalled documents' receipts at that address there go too, except where the namespace
holds a document of its own at that address: such a receipt cannot say whether it read the
copy or that document, and it is kept. Then those that name the source (a fetched or listed
copy's, of a copy the walk did not reach too). The governance record of each delete names
the source and, for one by address, the addresses' SHA-256. Each delete first writes the
audit chain's `revoked` marker of every receipt it takes, under `<source id>@<learned_at>`,
and is not sent when a marker cannot be written, so a sealed window's recount reads the
removal as lawful ([the audit chain](read-receipts.md#the-audit-chain)). Each home where a
record was purged then has its vector purge window pulled in to close by the entry's
`due_by`: the document purge worker takes `removed` records of every cause, and while an
unfinished mutation held the leg back it can have purged some of the source's, its own
window closing hours later. One `knowledge.source.copies_purged` audit row in the registry
namespace is the receipt: the source, the cause, the mechanism, the counts, the times
(`learned_at`, `due_by`, whether it ran `late`) and the holds that keep the deferrals it
counted. The receipt is filed and the entry written `done` under the sources lease, unless a
home was added since the walk ended. A pass cut anywhere is run again whole:
`privacy_remove` writes its records before its tombstones, the next pass reads them, and a
pass that finds the entry's receipt filed already files no second one.

The leg marks the pass behind, so the next one runs
`knowledge_source_governance_behind_interval_seconds` later, only for work it can go on
with at once: its share spent, records a purge left `removed`, or a home added after a walk
ended. An entry whose mode or legal holds cannot be read, one that failed, one an
unfinished mutation stopped and one whose org's records the pass failed to write do not: a
stuck entry would otherwise run every leg of the worker at the shorter interval for as long
as it stays stuck. The pass outcome counts the first three (`mode_unread`, `holds_unread`,
`failed`), and an entry left past its `due_by` shows on the overdue gauge.

`knowledge.source.list` and `knowledge.source.inspect` answer the entry of a listed source
as `sync.revocation`: its state, times and, once done, counts. It is shown to whom the rest
of the sync block is (an assigned source's to every reader of the namespace, any other's to
a caller shown the source's details) and to a namespace admin, whose audit log holds the
receipt. The counts and the deferring holds go to the admin, and the counts to anyone else
only for a source whose copies are not in a mirror. A source the list no longer shows, such
as a connected source whose account was disconnected, has its pending entry in the list's
`revoked_sources` (its name and `revocation`, the first 100 by name): an assigned source's
to every reader of the namespace, any other's to a namespace admin alone, as a stopped
source's details are shown to no one. A read narrowed to an audience is answered throughout
as a reader who is no admin is, so it names no hold. Once such a source's purge is done it
leaves the list, and its receipt is in the audit log. The gauge
`loom.knowledge.revocation_purge_overdue` counts the pending entries past their `due_by`
once the leg has run
([`LoomRevocationPurgeOverdue`](../operations/alerts.md#loomrevocationpurgeoverdue)), and
the worker's `revocations_done` and `revocations_pending` count each pass. A legal hold
placed on a rolling source answers a warning that its revocation purge waits for the
release ([legal holds](legal-holds.md#revocation-purges)).

## Every action on every surface

| Action                                        | Op                                                        | MCP      | Python SDK                                    | TypeScript SDK                                   | CLI                                                                                 | Dashboard                                                                                                   |
| --------------------------------------------- | --------------------------------------------------------- | -------- | --------------------------------------------- | ------------------------------------------------ | ----------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| Read retention, pending changes, counts       | `knowledge.source.list`, `knowledge.source.inspect`       | yes      | `agent.client.knowledge.source_inspect`       | `loom.call("knowledge.source.inspect", …)`       | `loom sources show`; `loom knowledge source list`, `inspect`                        | the source's row; Source details' **Privacy and retention**                                                 |
| Preview, confirm, cancel                      | `knowledge.source.set_retention`                          | no       | `agent.client.knowledge.source_set_retention` | `loom.call("knowledge.source.set_retention", …)` | `loom sources retention`                                                            | **Privacy and retention…**; the row's **Cancel**                                                            |
| Add, preview, remove an exclusion rule        | `knowledge.source.set_rules`                              | no       | `agent.client.knowledge.source_set_rules`     | `loom.call("knowledge.source.set_rules", …)`     | `loom sources rules`; `loom knowledge source add --rule-json`                       | **Privacy and retention…** → Exclusion rules; Source details' **Excluded**                                  |
| Delete one document or its series for good    | `knowledge.source.set_rules` (`document`, `meeting`)      | no       | `agent.client.knowledge.source_set_rules`     | `loom.call("knowledge.source.set_rules", …)`     | `loom sources rules add --document --reason`, `--meeting`                           | the Documents page's **Exclude from its source…**                                                           |
| Remove a source with its documents for good   | `knowledge.source.remove` `delete_documents`              | no       | `agent.client.knowledge.source_remove`        | `loom.call("knowledge.source.remove", …)`        | `loom knowledge source remove --delete-documents --reason`                          | a source's **Retire…** → **Remove its documents for good**                                                  |
| Set retention when adding                     | `knowledge.source.add` `retention`                        | no       | `agent.client.knowledge.source_add`           | `loom.call("knowledge.source.add", …)`           | `loom knowledge source add --retention-days`, `--retention-scope`, `--follow-store` | the add form's **Delete automatically**; the Zoom add form's **Delete transcripts Zoom has deleted** switch |
| Turn recording links on or off                | `knowledge.source.add`, `update` `recording_links`        | `update` | `agent.client.knowledge.source_update`        | `loom.call("knowledge.source.update", …)`        | `loom sources links`; `loom knowledge source add --recording-links`                 | the Zoom add form's **Recording links** switch; **Privacy and retention…**                                  |
| Check Zoom, follow Zoom's deletions           | `set_retention` `start_store_check`, `follow_store`       | no       | `agent.client.knowledge.source_set_retention` | `loom.call("knowledge.source.set_retention", …)` | `loom sources retention --check-store`, `--follow-store`                            | **Privacy and retention…**; the row's **Review and turn on…**                                               |
| Set an assigned source's first-run window     | `set_retention` `backfill_days`, `backfill_all`           | no       | `agent.client.knowledge.source_set_retention` | `loom.call("knowledge.source.set_retention", …)` | `loom sources retention --backfill-days`, `--backfill-all`                          | **Privacy and retention…**'s **First run reads back (days)**                                                |
| Warn of documents a hold keeps past retention | `knowledge.legal_hold.place`, `get`, `list` (`conflicts`) | yes      | `agent.client.knowledge.legal_hold_place`     | `loom.call("knowledge.legal_hold.place", …)`     | `loom holds`                                                                        | the hold dialog and the hold page                                                                           |
| Recently deleted past retention               | `knowledge.list` `deleted_only` (`past_retention`)        | yes      | `agent.client.knowledge.list`                 | `loom.call("knowledge.list", …)`                 | `loom docs deleted`                                                                 | Recently deleted (Restore unavailable)                                                                      |
| Check whether a document was deleted          | `audit.list` `document` or `document_day`                 | yes      | `agent.audit.list(document=…)`                | `loom.call("audit.list", …)`                     | `loom audit document`                                                               | Audit log, **Check a document**                                                                             |

`set_retention` and `set_rules` are not served on MCP, nor `remove` with
`delete_documents` or `exclude` with `mode: privacy` (`OP_NOT_ON_MCP`, naming where a
person does it): they delete documents for good, and only a person decides that, at a
surface that shows the counts and asks for the source's name. An agent reads the retention and the rule counts through
`knowledge.source.inspect`. Nor is `knowledge.source.add`, whose input can carry a
credential: an agent turns recording links on or off with `knowledge.source.update`.
