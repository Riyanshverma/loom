# Definition drafts

Needs `knowledge_gaps_enabled` for gap drafts or `knowledge_query_history_enabled` for
query history. Both paths put model-written definitions in the admin review queue.
The model never publishes a definition. This page describes evidence, private candidates
and review; [knowledge gaps](knowledge-gaps.md) describes recording and grouping searches.
A third private kind, a [proposed live operation](#proposed-live-operations), is written
without a model and approved into a live source's spec.

## Evidence and access

The Documents page's **Draft definition** action calls `knowledge.gaps.draft`. It rereads the
gap's questions against the current seven-day miss window and requires at least
`knowledge_gaps_min_askers` distinct askers for each question. It sends only those
normalized questions to the model. Capture consent is read uncached, and unavailable
consent refuses the draft. A threshold change or a user erasure during work invalidates
the evidence and removes that attempt's candidate versions.

`knowledge.query_history.add`, `.list` and `.remove` need namespace admin access. On the
Documents page, **Query history** opens the source list and connection form. From a terminal,
`loom knowledge query-history list`,
`add <name> --host <host> --user <user> --database <name>` and `remove <name>`, each with
`--namespace <ns>`, do the same: `add` reads the password from standard input or from
the variable `--password-env` names, never from an argument, and `remove` is a dry run
until `--apply`. A registration has
a name, host, port, TLS choice, read-only account, database allowlist and optional cluster.
Its password is sealed at rest and never returned. The connection reuses the tracker's
host checks, pinned address and read-only grant review.

A registration has one of two forms, chosen by `query_log` on
`knowledge.query_history.add`:

- **A drafting source** (`query_log` true, the default). The add needs
  `knowledge_query_history_enabled`. The account needs `SELECT` on `system.query_log`,
  its `tables` and `columns` included, and a cluster also needs `REMOTE`: the add
  refuses a credential the source denies that read with 422 `VALIDATION_FAILED` and
  stores nothing. A source that refuses the login, cannot be reached or has no readable
  query log gets the same refusal, in fixed words that carry no host, account or driver
  text.
- **A source for schema checks only** (`query_log` false). The add needs neither the
  deployment switch nor a grant on the query log, and refuses a cluster. The login, the
  host checks and the read-only grant review are the same. The worker never selects the
  registration, so its query log is never read and no draft comes from it. A
  [schema check](schema-checks.md) can name either form.

Both forms count toward `knowledge_query_history_max_sources`, and `.list` returns
`query_log` on each source. A registration does not change form in place: remove it and
add it again under the same name with the other value. An add under a registered name
is refused in either form.
Removing a registration stops subsequent turns without deleting an existing draft or
definition. Disconnect remains available when the operator disables query history.

The worker reads finished, initial `SELECT` queries whose nonempty database list lies
entirely in the registration's allowlist. A named cluster uses `clusterAllReplicas`;
otherwise only the connected node is read. Groups use `normalized_query_hash` and
`normalizedQueryHashKeepNames`, ordered by distinct `initial_user` accounts and recency.
The second hash keeps different numbered table names apart without splitting whitespace
or literal variants. `normalizeQueryKeepNames` removes comments and replaces literals,
preserving identifiers. Only this normalized SQL reaches the model.

For each group the same statement reads the `tables` and `columns` arrays the source's
log recorded for the group's latest run, so the SQL and both lists describe one log row
while the account count is the group's. The lists hold what the source read: a view and
its base tables in one flat list, every column of a `SELECT *`, both sides of a join.
Anything further, such as the column chosen to answer a `count()` or a view's filter
column, depends on the source's build. A log row that touches a database outside the
allowlist, directly or through a view, is not read, so no listed name lies outside it.

Each list is the longest prefix of the log's array within its limits, in the log's
order: 100 names and 2,000 bytes of tables, 200 names and 6,000 bytes of columns. A name
is never shortened. A list's flag is true when the log's array held more than the list
names. A run the log recorded no column for stores an empty list with its flag false.

At least `knowledge_query_history_min_users` accounts must support a group, never fewer
than three. Accounts are not people: one shared account counts once, while one person's
several accounts count separately. This floor provides no anonymity guarantee. A live
threshold increase or history-window change invalidates an in-flight result. Source
removal, a changed source UUID, feature disablement and namespace erasure also invalidate it.

Candidates use `source_kind = knowledge_gap` or `query_history`. Their model-written
text and query-history SQL remain private to namespace admins in `learnings.list`,
quality counts and both explicit and inferred lineage. Filtering precedes pagination and aggregation, including org-wide
quality reads. Read-narrowed tokens cannot call either operation prefix.

## One model attempt

The candidate ID derives from the organization, namespace, kind and evidence resource.
A gap uses its gap ID; query history uses the registration UUID and both query hashes.
A short candidate lease persists a pending claim before releasing the lease for the
model call. Concurrent and later requests return that candidate ID, including after a
decision, model error, invalid result or crash. Such failures retain a pending claim
whose rationale tells the admin to reject it and write explicitly. A policy hold before
generation removes only the unspent claim's versions so a retry can proceed when allowed.

The org's model-call switch and namespace daily cap are checked before claiming work;
an unreadable cap refuses it. Each attempt permits one bounded JSON completion. The
result validates term, aliases and body; a reply that carries any other key, is cut or
is refused stores no value and leaves the pending claim. Gap provenance in
`rests_on` holds the gap ID alone. Eligible questions reach
only the model input; the application does not copy them into the candidate. The model
may repeat a question in its drafted text. After generation, the draft and gap ID can
outlive a user erasure of the source questions. Query-history provenance holds the
normalized SQL and the source's lists ([what a draft rests on](#what-a-draft-rests-on));
the lists stay out of the model input. A final candidate lease rereads status so
completion cannot replace a rejection or restore scrubbed text. Evidence fences run
before and after model work and after insertion.

The worker limits sources, groups, attempts, query bytes, rows, memory and execution
time. It starts no further group after half the pass budget and saves the last source's
UUID before its turn, so a failing source does not prevent rotation. The fixed-size UUID
also keeps source names out of the persisted cursor. Connection failures use a bounded
per-source circuit breaker. Worker cost events retain namespace attribution.

A read the source refuses or stops at a bound (the result size, 256 MB of memory,
1,000,000 rows read or the read timeout) drafts nothing: the breaker counts it and the
pass notes `query-history source` in the worker's status. A registered source whose
grant leaves out the two arrays fails every read this way. No path falls back to a list
a model wrote. A shorter `knowledge_query_history_window_days` reduces what one read
aggregates.

## What a draft rests on

A query-history draft's `rests_on` holds `sql`, `lists_from`, `tables_capped`,
`columns_capped`, `tables` and `columns`, in that order. A gap draft's holds `gap_id`.
The row's `rationale` says in words who wrote what: a model wrote the term, aliases and
body, the SQL and lists come from the source's query log for the latest run, and a list
is cut when a flag is set.

Read the lists by the value beside them:

- `lists_from: "query_log"` means the source's query log recorded the lists when the
  draft was made. A list whose flag is true is partial.
- Lists with no `lists_from` beside them were not read from a source.
- A listed column is one the source read for that run. It is not a declared dependency.

A draft is made once, so a draft or definition that exists keeps the value it has.
`memory.history` shows whether a served definition was edited after its promotion. Every
build lists, hashes and promotes either shape whole. `learnings.list` with `source_kind`
set to `query_history` returns the rows on the HTTP API, on the SDKs and through
`loom call`.

## Review and publication

`learnings.review` accepts these candidates only for destination `memory`. Before a
write, it checks fleet capability, sensitivity, the shared-definition ceiling and name
conflicts. A draft revises the live shared definition whose folded term or alias matches
its term; ambiguous matches refuse. A new term uses the random `definition/` key persisted
with the claim. The shared rows are reread before writing so a concurrent rename cannot
redirect the write to a different term.

The review writes a namespace-wide, derived definition through `memory.set`, clearing
expiry and validity bounds. An exact, active, unexpired head needs no write, even when
pinned or locked. A changed value refuses a pinned or locked head. A revision requires
the current source text to match the shared copy; a writer's intervening edit refuses.
Retained expired heads use their hash for a conditional rewrite, and an absent head uses
`if_match_sha256="absent"`. Conditional callers serialize on the key; ordinary concurrent ClickHouse
writes resolve by version. These checks do not make writing and promotion atomic.

The review calls `memory.promote` with the approved canonical-value hash. The server
supplies candidate provenance internally and stamps the authenticated actor. A client
cannot supply trusted provenance or choose the deciding actor through `approver`.
Promotion publishes the entire definition, including normalized SQL, to readers of the
namespace, so the admin approves that text for all of them. The lists can name a view's
base table and columns that the SQL text does not show. To keep one of them private,
reject the draft and write the definition with `memory.set`.

A committed write followed by publication or promotion failure leaves an ordinary
namespace-wide definition and a pending candidate. Ordinary retrieval can read that row.
A retry promotes an unchanged exact head without rewriting it. Rejecting the candidate
leaves the source row intact. There is no automatic undo: it could overwrite a later
writer's same-text metadata revision. The admin can restore intended text through memory
history and write operations or delete an exact version explicitly.

## Erasure, audit and upgrades

Namespace erasure deletes `loom.query_history_sources` through
`query_history_sources.delete`. The registration holds configuration and a sealed
credential, so it is classified under that step without a memory-content census row.
After a root-secret rotation, `loom secrets reseal` seals each credential again from a
re-read under the namespace's registration lease, and writes it under the org's writer
fence only while no erasure has reached the namespace, so a registration an erasure
deleted is not written back. Such an erasure stops the reseal with an error that names
the namespace: run it again once the erasure finishes.
Candidates follow the learnings queue's erasure coverage. A historical definition redact
also scrubs matching private candidates by canonical text hash or the redacted version's
candidate tags, across every candidate version. It uses the review lease, refuses later
review of blank text and preserves a live head that still holds the redacted text.

The review audit identifies the authenticated deciding actor and candidate. Internal
`memory.set` and `memory.promote` emit their own audit events; the promotion event is also
the audit request ID that `memory.lineage` follows. Source mutations audit the scoped
registration name, never its password.

Private-kind production and promotion require every live server and worker heartbeat to
advertise the registration migration. Missing or unreadable fleet state fails closed.
Apply the migration and upgrade every server and worker before enabling either drafting
path. Keep both paths disabled while any serving build is older or unknown. An older
build does not filter private candidates or erase registrations. Fleet checks alone do
not protect a rollback: a request can pass its check before an older heartbeat appears.

A registration for schema checks only waits for every live replica to hold the
`query_log` column, since an older worker drafts from every live registration
([rolling upgrades](rolling-upgrades.md), rule 136).

Rollback requires a maintenance window before any older reader starts:

1. Disable `knowledge_gaps_enabled`, `knowledge_query_history_enabled` and
   `live_promotion_enabled`. Stop new private drafting, review and source-registration
   requests and query-history and live-promotion worker turns. Quiesce their queued work
   and every admitted model call, review, registration and removal. Disabling a flag does
   not cancel an existing request or review.
2. Let those operations finish or terminate, then settle their uncertain server sends
   and retained writer leases through their bounds. Do not clean the tables while an
   admitted operation can still write a candidate, decision or registration.
3. With only a supporting build running for maintenance, remove every version of
   `knowledge_gap`, `query_history` and `live_operation` candidates from
   `loom.learnings_queue`, and all `loom.query_history_sources` registrations. Wait for
   deletion to finish and verify both are absent on every storage replica a reader can
   use. Preserve ordinary candidates and published definitions. Only then start an
   older reader.

Keep private producers disabled throughout the downgrade. Enable them again only after
all serving processes support the registration migration. Governed memory and shared
rows retain their existing upgrade rules.

## Proposed live operations

The `live_promotion` worker writes a `live_operation` candidate for a statement shape
whose proven queries on a ready ClickHouse live source passed `live_promotion_min_runs`
runs by `live_promotion_min_principals` people within `live_promotion_window_days`
([proposed operations](../features/live-queries.md#proposed-operations)). No model call is
made: `propose_operation` stores the operation built from the shape's newest record, the
source's registration and id, and the run and people counts. The candidate ID derives from
the organization, namespace, kind and `<source id>/<12 hex of the shape>`, so a shape is
proposed once; its claim and its write go through the same lease and private-candidate
write as the other private kinds, and a write another pass made first is not counted. The
candidate holds the parameterised statement and the parameters' names and types, never a
record's values, and its `supporters` list is empty. A shape whose operation no spec takes
is recorded once under the same ID by `record_unproposable`: a candidate decided
`rejected` with the reason, holding no value, which a review answers as a missing
candidate. The count leaves out by name, in its statement, the shapes whose operation is
in the active spec and those with a candidate of any status, and it leaves out a shape
none of whose records may be copied into a spec, so neither a decided shape nor one that
can never be approved takes a new one's place among the shapes one pass reads.

Promoting one is not a definition write. `learnings.list` serves a pending candidate to
an admin with the golden parameters its approval would add, the values of the shape's
newest record that survives and that the admin's own request reads, and a
`content_sha256` over the candidate with them; the request's read receipts name that
record. Only a record of the live source as registered now, not classed `high`, that
carries no label set and no removal gives them: the spec they are copied into carries no
label column, so a record served to fewer readers than the namespace's never gives them
(`label_scope.copy_widens`), and the same holds for the record the candidate's statement
is built from. The review takes that hash as `approved_sha256` and computes it again from
the same read, so the values written are the values the admin was shown; a record written
since that changes them answers 409. Before the private claim and the writer fence, the
review takes a claim of its own on the candidate, sized from the golden check's bound, and
calls the live source's `set_spec` with the active spec plus the operation, then its
`approve`, which runs the golden check. Each writes the audit row its op writes on the
Live tab, with the admin as the actor. The record is read through the namespace's
ordinary memory read. The approval is refused while an erasure of the record's writer is
unfinished or has finished since that read: it asks before `set_spec` and again once the
spec is stored. On a refusal the candidate's own pending spec, one this approval set
included, is withdrawn rather than approved: its rows are retired with the operation's
golden parameters emptied, and a `live.source.spec_withdrawn` audit row names its digest
and the reason, with the admin as the actor. So the review approves a spec only with
values stored before any erasure of their writer began; from then on they are spec
content, which no user erasure reaches. A spec pending under another digest refuses
rather than being replaced. The candidate's own pending spec is approved without a
second `set_spec` while the newest record still gives its values; when a newer record
changed them it is withdrawn the same way before the spec is set again, and when no
record remains, before the refusal. Rejecting the candidate withdraws it too. The audit
row's reason says which: `ERASURE_RUNNING` for an erasure's refusal, `REPLACED` when a
newer record changed the values, `NO_RECORD` when no record remains and `REJECTED` for a
reject. An operation already active needs no write. The review then marks the candidate promoted
only while the active spec still holds the operation. Any refusal leaves the candidate
pending. `destination` is refused.

A spec the candidate left pending, after a failed golden check or a withdrawal that
could not be written (which answers its own retryable refusal), keeps its values until
the candidate is approved or rejected again, also after their writer's erasure finishes:
once that writer's records are gone, an approval takes another record's values or finds
none, and withdraws it. Approved or replaced on the Live tab before that, it is approved
with the values, or retired with them, as any spec there.

After approval the operation is spec content the approving admin read and approved, in
`loom.live_specs`, its golden parameters included; the candidate follows the learnings
queue's erasure coverage, and a user erasure finds nothing of the person in it. So the
erasure fence of the candidate's write and review counts the erasures that reach its
namespace but no user's erasure. A definition draft's fence counts every user's erasure.
The worker proposes only once every live process runs the migration that indexes proven
queries by writer, which also makes every live process hide the kind from all but the
namespace's admins.

## Source entry points

- `server/memory/app/definition_drafts.py`: durable claims and bounded generation.
- `server/memory/app/definition_review.py`: fleet gate, promotion and candidate redaction.
- `server/knowledge/app/gap_drafts.py`: current gap eligibility and consent.
- `server/knowledge/app/query_history_sources.py`: registration and credential checks.
- `server/knowledge/store/query_history_remote.py`: read-only grouped query-log reads.
- `server/knowledge/workers/query_history.py`: bounded source rotation.
- `server/live/workers/promotion.py`: proposed live operations.
- `server/live/app/proven.py`: a proposed operation's approval into its source's spec.

## Invariants

- Only an admin can read a private candidate or publish it through review.
- No model completion replaces a candidate decision or resurrects erased evidence.
- A source registration cannot outlive namespace erasure and continue producing drafts.
- A refused or interrupted promotion does not undo a writer's row.
