---
description: Read earlier versions of a memory, see who wrote the value each version holds, and trace extracted facts to the turns that support them.
seo:
  title: Agent memory history and provenance
---

# History and provenance

Every write to memory makes a new version; nothing is edited in place. Versions are kept
in an append-only mirror, so a fact's history survives background merges. Each row
records who wrote its value and how it entered memory, derived rows record their sources,
and a person can attest that a row is true. How the version mirror works is in
[memory architecture](../../architecture/memory-architecture.md).

![A memory's provenance and version history in the dashboard](../../images/dashboard-memory-detail.png)

## Operations

### Using retrieved guidance

On a maintained result, `use_guidance.next_step` tells the reader what it can do with
the served revision. `reasons` lists every applicable reason in precedence order.
Inspect `source_class`, `lifecycle`, `review`, `freshness.source`, `freshness.code`
and `dispute` for the underlying facts. The first applicable rule selects the step.

| Evidence                                                                                             | Next step              |
| ---------------------------------------------------------------------------------------------------- | ---------------------- |
| Diagnostic-only lifecycle, including a quarantined procedure                                         | `inspect_only`         |
| Visible unresolved dispute                                                                           | `clarify_dispute`      |
| Changed or missing source, a source that is not syncing, or changed, unresolved or missing code      | `recheck_source`       |
| Pending review or an attestation covering different content                                          | `obtain_review`        |
| Unavailable required evidence, or a candidate procedure                                              | `validate_lead`        |
| Eligible current content with a matching human attestation and applicable freshness checks satisfied | `follow_if_applicable` |
| Other served claims, including authored claims without review and process-verified claims            | `validate_lead`        |

A procedure's lifecycle is read from its stored body. When the body of the revision a read
serves cannot be read, because reading it fails or a newer revision replaced it after the
row was read, `lifecycle.procedure_status` is `unknown`, which counts as unavailable
required evidence: a quarantined procedure loses `inspect_only` and no procedure reads
`follow_if_applicable`. A body that fails to read is also noted in `degraded`, as
`use_guidance: procedure_state_unknown`.

A memory nobody decided (`stage=undecided`, see
[stage and speaker](extraction.md#stage-and-speaker)) adds `stage_undecided` after the
rules' reasons. It changes no step: the label a printed line carries says the memory is
no rule, and the reader asks the user before acting on it. A meeting, chat, email or issue
decision no person confirmed adds `discussion_unconfirmed` after it, and one with a check flag
nobody reviewed `check_flags_open`; a decision whose document was removed while a person
kept it reads `source_removed` instead of a source recheck
([unconfirmed decisions are leads](../tasks-and-decisions.md#unconfirmed-decisions-are-leads)).

A person or process attests to a content hash. A missing hash gives `unknown`;
a successful read showing no verifier gives `none`. Freshness measures the source
or code the claim describes. A fresh link alone leaves an unreviewed claim a lead.
A reported conflict calls for investigation. When dispute evidence is unavailable,
`dispute` is `unknown`. Optional unknown dispute coverage appears in the reasons.

A document hit's lifecycle and review are not read. Its `freshness.source` says whether
the document's source is syncing, from the sync state `knowledge.search` reads for the
hit's [`synced_from`](../knowledge.md#searching). A hit of `knowledge.search`, a hit of
the knowledge section of `search.query`, a knowledge item of `context.pack` and a
knowledge entry of `memory.stack` carry the same value:

| Document hit                                                                                            | `freshness.source`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| ------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A writer's own document (`asserted`)                                                                    | `not_applicable`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| A copy an assigned source's worker uploaded                                                             | `not_syncing` when the source waits for a person (`needs_reconnect`, `blocked`, `revoked`), its last turn failed, or no turn verified it for more than a day. `unchanged` when its last turn ended `ok` or `importing` and verified it within the day. `unknown` when no verified turn was read, or its status is one the build does not know. A source that lists its container whole once per full interval (`selection: listed`, `changed_since: false`) reads `not_syncing` from a day after its last verified turn until its next turn ends without an error: at the default full interval of one day, from when that turn is due until it ends. |
| A copy an MCP worker source keeps                                                                       | `unchanged` when a turn read that resource's text and the copy matched it within the day, `not_syncing` when that is more than a day old, `unknown` when the state records no such read. The source's status is not read. A `snapshot` source reads a resource's text once, and again only on a refresh request, so its copy reads `not_syncing` from a day after that read.                                                                                                                                                                                                                                                                          |
| Any other imported document, a document of class `derived` or `external`, or one with no recorded class | `unknown`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| A copy whose sync state could not be read                                                               | `unknown`; the read answers and `degraded` lists `knowledge: synced_at_unread`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |

`not_syncing` gives `next_step: recheck_source` with the reason `source_recheck_needed`:
the copy may be behind its source. `unchanged` adds the reason `source_unchanged` and
leaves the step to the hit's other facts. `knowledge.search`, the knowledge section of
`search.query`, the knowledge items of `context.pack` and the knowledge entries of
`memory.stack` serve the value. The pack and the stack read it for the passages they
hold: the documents at the addresses of the passages that may be a copy in one read,
then the sync state of those copies' sources, and nothing when no passage is a copy. The
value is derived on each read and stored nowhere.

A definition a read serves says whether another live definition of its namespace holds
one of its names with different text. The definition must be a whole `definition` row
under a `definition/` key in the namespace the read addresses, saved for the whole
namespace; a search hit may also be its governed or shared copy. Its `dispute` reads:

- `unresolved`: another definition of the name says something else and nothing
  separates the two. `next_step` is `clarify_dispute`.
- `none`: no other definition holds its names with different text, or each one that
  does applies to another team, product or period or was recorded as applying too.
- `unknown`: the comparison was not made or could not prove the answer.

When another definition holds one of its names with different text, the guidance also
carries `use_guidance.definition_dispute`:

| Field        | Holds                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `state`      | `suspected`, `alternatives`, `allowed` or `confirmed`, as [`memory.definitions.disputes`](../../concepts/identities-and-namespaces.md#definitions-that-differ) reads it. A definition in several disputes carries the worst of their states.                                                                                                                                                                                                         |
| `names`      | The names in dispute, folded and sorted, at most eight.                                                                                                                                                                                                                                                                                                                                                                                              |
| `applies_to` | What the served definition declares it applies to: its team, product, period (`effective_from`, `effective_to`) and `note`.                                                                                                                                                                                                                                                                                                                          |
| `others`     | At most three other definitions, by key: `memory_key`, `memory_id`, `version`, `content_sha256` (the hash `memory.promote` and `conflicts.resolve` take as an approved hash), `actor` (who wrote it), `term`, `applies_to` and `body`, cut at 600 characters and null when it is not text, when a search that keeps [reviewed rows only](search-and-ask.md#reviewed-rows-only) finds that no person other than its writer attested its current text. |
| `incomplete` | True when more than three other definitions hold the names, a definition or a body was cut or left out (one comparison carries at most twenty bodies, a search that keeps reviewed rows only carries none that only its writer attested, and a stack that leaves `medium` rows out of its recent entries lists no definition labelled `medium`), the namespace holds more definitions than were compared, or a definition changed while it was read. |

The object prefers no definition: a later date does not make one replace another. Each
definition listed in `others` is recorded as a row the read served. A `memory.stack`
answer, and the `memory_stack` section of a `context.pack`, lists rows labelled `medium`
among its recent entries only when the question that seeds it (`seed_query`, or the
pack's `situation` or `query`) asks for a contact detail or a bank account; on any other
stack `others` lists no definition labelled `medium`, and the object reads `incomplete`.

One revision of a definition reads the same `dispute`, step, reason and object on each
of these reads:

| Read                                                                                               | Definitions it compares                                                                                                                                                                                                                            |
| -------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory.search`, `memory.ask`, the memory section of `search.query`, a `context.pack` with a query | Its hits. `memory.ask` returns them in `results`, `search.query` in its memory section, and the pack lists the guidance of each hit it printed in `use_guidance`.                                                                                  |
| `memory.for_file`                                                                                  | The rows of the namespace the call names in `namespace`.                                                                                                                                                                                           |
| The lessons a code answer lists for its files                                                      | The rows of the namespace each file's read addresses: the first of the one or two caller namespaces it reads beside the repository's trunk namespace. A lesson served for a branch its links were not checked on keeps its dispute and its object. |
| `memory.stack`, and the `memory_stack` section of a `context.pack`                                 | Its pinned and recent entries. The stack lists the rows saved under the `agent`, `user_id` and `session_id` it is asked for, so it serves a definition saved for the whole namespace only when all three are `-`.                                  |
| A `context.pack` with no query                                                                     | The rows its `memories` section lists.                                                                                                                                                                                                             |

The text three of these reads print for an agent says a disputed definition's dispute as
the `loom_search` text does
([reading the memory section](../unified-search.md#reading-the-memory-section)): the
`rendered` block of `memory.for_file`, the `memory_stack` section of a `context.pack` and
the `memories` section of a pack with no query. A definition whose state is `suspected` or
`confirmed` starts with the `DISPUTED with` lead when the other definition is a row of
the same text or is printed after an earlier row of it; otherwise each definition in
`others` follows it as `- [<other key> by=<writer>] <lead> <text>`, and the first such
line ends with `(every claim: memory.definitions.disputes)`. A row is the other
definition only when it is that definition's memory: a row saved for one agent, user or
session under the same key takes no lead, and the other definition is still printed after
the definition that lists it. `memory.for_file` prints that line indented under the
definition's row, with the other definition's text on one line of at most 220
characters, ending with `…` when it was cut, as a row's own text does.
The two pack sections print it as an item of its own after the definition's item, with
the text whole and its later lines indented under the item, as the later lines of every
stored value are, so no line of a stored value can pass as another definition. The
`memories` section labels the item with its citation,
`- [memory:<namespace>/<other key> by=<writer>]`, as it does with a query. Such an item
is no row of the section, whether or not the listing read the row it names: the
section's citations name it as `memory:<namespace>/<other key>`, it adds no served row
and no `use_guidance` entry, and the read's receipt names the other definition through
the definition's guidance, as it does when the text prints none. The rows of the text are
chosen first, as they are with no dispute, and the other definitions' lines are printed
in the room those rows left of the text's budget (`token_budget`, or the section's
budget). A line that does not fit is left out, and the definition it belongs to then
ends with `(disputed: the definitions of this name may not all be shown in full)`, on
its own line or on the last line printed for its other definitions, as a text does when
the object reads `incomplete`. No row is cut or left out for a dispute: when the rows
left less room than the lead and the note need, the text is longer than its budget by
the rest. A pack cut to its own budget keeps no definition without the items printed
after it for its other definitions: a cut that would fall between them falls before the
definition, as it does for a decision and its check lines, unless the definition's own
line starts with a lead. A definition that reads `none` or `unknown`, and one whose
other definition stands beside it (`alternatives`, `allowed`), prints as it does with no
object. `memory.stack` and the lessons of a code answer serve rows and no text, so they
carry the dispute in `use_guidance` alone.

A definition reads `unknown`, with no object, on every read:

- when it is saved for one agent, user or session, or is a chunk of a row;
- when its row is in another namespace than the one the read addresses: a hit of
  another namespace, a row `memory.for_file` or a file's lessons read from a second
  namespace (`extra_namespaces`, the caller's other namespaces, a taken-up namespace,
  the caller's private notes, a repository's trunk namespace read beside the caller's),
  a pin a pack lists from another namespace, and a private note a pack lists;
- among the lessons a code answer lists for a symbol, which are read across namespaces;
- for a token bounded to one user or session, which is shown no other claim and for
  which no comparison is made;
- on a search with `as_of` or a replayed page;
- when the revision served is not the one that was compared;
- when the namespace holds more definitions than one read compares and the definition
  is in no dispute found;
- when the comparison failed or took longer than its bound: 0.2 seconds, or half of the
  time left to a read that runs under its caller's deadline when that is less (a file's
  lessons in a code answer, the `memory_stack` section and the no-query listing of a
  `context.pack` with `deadline_ms`). The response's `degraded` then names
  `use_guidance: dispute_mark_unread`.

`procedure.match` and `knowledge.search` serve no such definition and compare nothing.
A hit served with another body than its guidance was built on carries no `use_guidance`.

A read that serves no definition saved for the whole of its namespace sends no
statement for the comparison. One that does locates the definitions saved for the whole
namespace, up to `memory_shared_definitions_max` of them, by key, id and version, with
whether each is redacted: about 38 KiB at 500 definitions of 4 KB. A server process
keeps the names it read for them, and reads them again only for a namespace one of whose
definitions was written or redacted since: about 2.1 MiB at that size. Where ClickHouse
is the memory authority it keeps the definitions it compared the same way; under the
[Postgres authority](../../architecture/storage-authority.md) it reads them from Postgres
at every comparison. A process keeps these for 256 namespaces, in memory only, so a
restart or another process reads them once. The decisions recorded for pairs of
definitions are read at every comparison that finds a dispute: two definitions of one
name with different text. Reads of one namespace that run at once in one server process
under one read scope and one label scope share the first locate. On a server too busy to
finish the comparison in its 0.2 seconds the definition reads `unknown`, never `none`.
`pytest tests/integration/test_dispute_mark_search.py -m slow -s` prints, at that size
and at one, two, five and fifty searches at once, how many hits read `unknown` and the
time of each statement.

A search, a `memory.for_file` answer and a `memory.stack` answer each make one
comparison, for all the definitions they serve, beside their other guidance reads or,
in the stack, after its rows are read: it adds at most 0.2 seconds. A `context.pack`
makes one for its memory search or its listing and one for its stack section, and a
code answer one for each read of a file's lessons. Each comparison carries at most
twenty bodies, so an answer made of several carries as many for each. A file's lessons
read, and the `memory_stack` section and the no-query listing of a `context.pack` with
`deadline_ms`, give their comparison at most half of the time they have left, which
leaves the rest of the read the other half: a comparison that ends later reads
`unknown`. The rows a code answer lists
as the decisions about its paths (`code.why`, `code.catch_up`, `code.review_brief`)
carry no guidance and are not compared. With `code_result_lessons_tokens` set, a
lesson's tokens count its `use_guidance`: the lesson of a disputed definition costs up
to about 850 tokens more, with three other definitions of 600 characters each, and the
cap can leave it out.

Under the Postgres authority the comparison locates the definitions in ClickHouse and
waits for no publication, on every read alike: a definition committed and not yet
published is not compared until it is, and a located definition is compared at the
text its Postgres head holds.

Hosts can validate leads against other sources and follow applicable instructions
under their own policy. They choose the answer's audience before retrieval and enforce
the permitted actions. Guidance adds no model call and changes neither publication nor
procedure matching. Older servers and results without a maintained revision may omit
the field.

| Operation               | Role   | Answers                                                                                                                        |
| ----------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------ |
| `memory.history`        | viewer | Every version of a key, newest first, including tombstoned and redacted versions.                                              |
| `memory.changes`        | viewer | The keys that changed between two record times, with the kind of each change and no memory text.                               |
| `memory.provenance`     | viewer | Where the live row came from: source trace, writer, source class, the conversation it was extracted from.                      |
| `memory.evidence`       | viewer | The source turns a fact was extracted from, with the supporting span and how each link was made.                               |
| `memory.backlinks`      | viewer | What points at a row: versions, digests, typed links in and out, evidence count, entity neighbours.                            |
| `memory.lineage`        | viewer | The promotion trail of a shared memory: who promoted it, from which rows, through which review.                                |
| `memory.verify`         | writer | Attest that a row is true as the signed-in person or service account, or revoke the attestation.                               |
| `decision.review`       | viewer | Confirm, correct or mark wrong a decision, or withdraw your own confirmation or mark; who may do each is decided per decision. |
| `decision.review_queue` | viewer | The meeting, chat, email and issue decisions that wait for a person, or the decisions marked wrong, a page at a time.          |
| `memory.redact`         | admin  | Scrub the value of one historical version, keeping the row and its audit entry.                                                |
| `namespace.rollback`    | admin  | Return every memory head in a namespace to its version at a point in time.                                                     |
| `namespace.snapshot`    | admin  | Export a namespace's curated state as a JSON payload.                                                                          |
| `namespace.restore`     | viewer | Import a snapshot into a fresh namespace, or an existing one the caller administers; never a collection.                       |

`namespace.snapshot` and `namespace.restore` are not MCP tools. Field lists are in the
operations reference under [memory](../../reference/operations.md#memory) and
[namespace](../../reference/operations.md#namespace).

## Versions: `memory.history`

`loom.memory` holds current state and is read with `FINAL`, so a merge keeps only the
newest version of each row. `loom.memory_versions` is an append-only mirror filled by a
materialized view on every insert; it is the history that `memory.history`,
`memory.redact` and `namespace.rollback` read.

A history row carries `version` (the write's nanosecond epoch), `written_at`, `value`,
`confidence`, `pinned`, `expires_at`, `tombstoned_at`, `redacted_at`,
`redaction_reason`, `content_sha256`, `agent`, `actor` and `source_class`. `created_at`
is the row's first write and repeats on every version. `actor` is who wrote the value
the version holds, which for a version that changes only the row's state is the writer
of the version before it ([who wrote it](#who-wrote-it-actor-and-source-class)).
`agent="*"` spans every writer of the key. `content_sha256` is the hash of the value
the version serves: the hash
`memory.get` answers for it as the head, which `if_match_sha256` and a required suite's
results take. Under the ClickHouse authority an object's stored text can hold a null
member, an empty object, a whole float or a dotted key that the served value drops or
renders otherwise, so the hash of that text can differ. Under the Postgres authority a
head serves its stored text. A history row's `value` is the stored text, so for such an
object under ClickHouse `content_sha256` is not the hash of `value`.

A version whose `status` is `rejected` carries `rejection_reason`: the reason
`memory.reject` was called with (at most 512 characters), or the one stored for a
rejected proposal, which is the reason `memory.proposal_decide` was given,
`proposal rejected` when it was given none, or `owner policy:` and the policy for a
proposal the namespace's `proposal_policy` rejected. Whoever can read the key's history
can read it. It is null on a version that is not rejected, on one `memory.reject` rejected
with no reason, on one `memory.update_by_id` wrote with a `value`, changed or not, and on
one `loom import-clickgap` wrote with other text over a rejected lesson. A caller's reason
can quote the value it rejected, so [`memory.redact`](#scrubbing-history-memoryredact)
clears the stored reason of each version it scrubs, and the history returns a reason only
where it returns the version's text: a redacted or anonymized version and one with
`withheld: "refused"` carry null.

```python
from loom import Agent

async with Agent(org="acme", namespace="support", agent="auditor") as agent:
    for v in await agent.memory.history("customer/4812/plan", agent_id="*"):
        print(v["written_at"], v["actor"], v["source_class"], v["value"])
```

Each row also says what the revision meant in time. `valid_from` is when its content
starts to hold, and `valid_basis` says where that time came from: the stated start, the
time the text anchors to, or the key's first write. A revision with no stated start
whose anchor and first write fall on or after its end held from an unknown time:
`valid_from` is null, and `valid_basis` says where it would have come from. `valid_to`
is the stated end.
`retired_at` is when the retirement a revision records took effect, null on a delete
and on a later write of a retired key, and `amend` marks a correction bounded to its own span. `held_for` is the record-time period the revision stood for:
`start` is when it was recorded and `end` is when the next listed revision was, null
for the newest.

`since` and `until` keep the revisions recorded after `since` and at or before `until`.
`next_cursor` is present while older revisions remain: send it back as `cursor` with the
same identity, key, `since` and `until`. A page may hold fewer rows than `limit`. A
server that does not read these three fields names them in `ignored_args` and answers
the newest revisions; the Python client raises on that answer.

```python
    page = await agent.memory.history("customer/4812/plan", agent_id="*", since=last_week)
    while page.next_cursor:
        page = await agent.memory.history(
            "customer/4812/plan", agent_id="*", since=last_week, cursor=page.next_cursor
        )
```

`loom history versions <key> --namespace <ns>` prints one line a revision with the
writer it stores after `written by`, the period it stood for and, for a rejected
revision, `rejection reason:` and the reason on the same line; `--json` prints the
answer with `rejection_reason`. `--diff A B` reads the two versions and prints when
each was recorded, the writer it stores after `written by` and a unified diff of their
texts, or says which side is redacted or withheld. In the dashboard, a memory's
**History** shows the reason under a rejected version. Tick **Compare** on two versions
there: each is read by its version, and the drawer shows the writer it stores, when it
was recorded, its source and the period it stood for, then the difference of the two
texts, or why a side has none. A delete's side names no writer.

A tombstone is a version too, so a delete shows in history. Its `actor` is the writer of
the version it removed: [the audit log names who removed it](#who-removed-a-memory).
`memory.restore` can
reverse an automatic tombstone, or the tombstone of a version withdrawn by
`memory.delete_version` with `withdraw_version`, within 14 days when no permanent refusal
exists. The row
comes back with the status it had before the delete, read from the version below a
tombstone that recorded `tombstoned` (`memory.dedup_resolve`, a blacklist sweep, a
`conflicts.resolve` `contract`). A duplicate whose canonical is no longer served, and a
`conflicted` row that no peer still in conflict lists back, come back `active`. A live row
whose status is still `tombstoned` has no delete time, so a `memory.restore` call brings
it back at any age, at its status before the delete. If it was a duplicate whose
`duplicate_of` is now empty, it comes back `active`. The dashboard lists such a row as
live and offers no Restore for it.

`memory.history` lists a revision, a delete aside, only where a read of that version
would serve it or answer with its marker, and returns its text only where that read
would. A key with no row today, a key an unfinished erasure may reach, a key past the
namespace's retention window and a key labelled `high` in any version whose row is past
its expiry list no revisions. Neither does a key whose newest write has not reached the
version history yet: a read of one of its versions answers `pending` until it has. A key
deleted and written again lists no revision of the earlier life once the retention
window has removed that life. Every revision of a key an expiry anonymized is listed as
its redaction marker, with no text or hash. The anonymized revision's `redaction_reason`
is `expired:anonymize`, followed by `|<expire_reason>` when its write gave one; an
earlier revision it redacts names `expired:anonymize` alone: the expiry reason may be
text copied from outside Loom, and only the anonymized revision names the class it was
written under. A revision whose text matches a deletion is listed with
`withheld: "refused"` and no text.

To read one key as it was at an earlier time, send `known_as_of` or `as_of` on
`memory.get`, `memory.get_by_id` or `memory.bulk_get` ([past-time reads](./past-time-reads.md)).
To search what was recorded at another time, send the same fields on `memory.search`,
`search.query` or `memory.ask` ([search and ask](./past-time-reads.md#search-and-ask)).

### Bringing an earlier version back

An earlier version comes back as a new version on top of the current one. No version is
removed or rewritten: the history then holds the text that was wrong, the versions
around it and the restore. It takes two calls: read the versions, then revise the row by
its id with the chosen `value` and the newest version's `content_sha256` as
`if_match_sha256`. A row written with a `char_limit` takes a third: a version does not
carry the cap, so `memory.get` reads it and the revision passes it back.

From a terminal, `loom history restore <key> --namespace <ns> --version <stamp>` prints
the two texts and the hash of the current one, and writes with
`--apply --if-match-sha256 <hash>`; `loom history versions <key> --namespace <ns>` prints
the stamps.

```python
from loom import Agent

async with Agent(org="acme", namespace="support", agent="auditor") as agent:
    versions = await agent.memory.history("customer/4812/plan", agent_id="*")
    head, earlier = versions[0], versions[2]
    # Needed only for a row written with a char_limit.
    row = await agent.memory.get("customer/4812/plan", agent_id=head["agent"])
    await agent.memory.update_by_id(
        head["memory_id"],
        earlier["value"],
        if_match_sha256=head["content_sha256"],
        char_limit=row.get("char_limit"),
    )
```

`memory.update_by_id` changes the value alone: the row keeps its tags, pin, files and
expiry. It writes `char_limit` as the call gives it, so a revision that leaves it out
removes the row's cap. The write is refused where any revision is:

- a row that changed since the read answers 409 `PRECONDITION_FAILED` and writes nothing;
- a `read_only` lock answers 423 `LOCKED`, and an expired row 409 `EXPIRED`;
- a row deleted since the read answers `updated: false`, and so does an id that two
  namespaces the caller can write both hold (a namespace restored from a snapshot keeps
  the memory ids): `memory.update` revises that row by its key.

A redacted version holds no value to bring back. A namespace's guide is restored the same
way: read the earlier revision with `namespace.guide_get` and its `revision`, then save
its `content` with `namespace.guide_set` and the current revision as `expected_revision`
([a namespace's guide](../namespaces-and-sharing.md#a-namespaces-guide)). The dashboard
makes both pairs of calls from a memory's and a guide's **History**
([the pages](../dashboard.md#the-pages)).

Typed records keep a version history too. `memory.record.query` with `known_as_of` returns
the records a schema held at a record time, and with `as_of` the record that applied at a
world time ([typed records and definitions](past-time-reads.md#typed-records-and-definitions)).

## What changed between two times: `memory.changes`

`memory.changes` lists the keys of a namespace whose newest version at `until` differs
from the one at `since`. Both are record times: `since` is exclusive, `until` is
inclusive and is the time of the read when it is not sent. `agent`, `user_id` and
`session_id` keep the list to one agent, user or session; without them, or with `*`,
it holds every key the token may read. A generated client sends its own agent unless
the call names one, so it passes `agent: "*"` for the whole namespace. A key whose only event in the window is its expiry has no
version there and is not listed.

Each entry names the key and its identity, the `kind` of the change, the versions
before and after with the time each was recorded, `changed_at`, the `actor`,
`source_class` and `source_trace` of the after version, `text_changed` and
`versions_in_window`. The `actor` is who wrote the value the after version holds: for a
`deleted` change it is the writer of the version that was removed, and
[the audit log names who removed it](#who-removed-a-memory). The `source_trace` is free
text its writer sent, so the op is a content read: it takes `audience` and answers only
what the caller and the audience both read, like `memory.history`. No entry carries the
memory's text: read the two versions with `memory.get` and `version`, which applies that
read's guards.
The kind is the first of these that
holds, where in force means the status is `active` or `conflicted`:

| Kind       | When                                                                           |
| ---------- | ------------------------------------------------------------------------------ |
| `deleted`  | The newest version at `until` is a delete.                                     |
| `added`    | The key had no version at `since`.                                             |
| `restored` | In force at `until`, and deleted at `since` or at some time inside the window. |
| `added`    | In force at `until` and not at `since`.                                        |
| `retired`  | In force at `since` and not at `until`.                                        |
| `revised`  | Any other change.                                                              |

A key stored again with the text and status it had has a newer version, so it is listed
as `revised` with `text_changed: false`. `memory.touch`, `memory.lock`, `memory.unlock`,
`memory.unpin`, an attestation (`memory.verify`) and the `entity_extractor` worker tagging
the row each write such a version.

A key a read by key would not serve has no entry and is not counted, as in
`memory.history`: its head is gone or one you may not read, an erasure stamped it
deleted, the retention window passed it, it is `high` and past its own expiry, or the
history has not reached its current version yet. A count then never says that a key you
cannot read changed. A head that changes while the read runs is one exception: such a
key can be counted with no entry, and a page can then hold fewer entries than `limit`.
A `high` key whose own expiry passes between two pages, with no retention window in
force, is the other: the later page keeps the first page's counts, so the key stays
counted and in `cut`, and no later page lists it.

`counts` holds the number of changed keys of each of the five kinds over the whole
window. It is the same on every page, and neither `kinds` nor `limit` narrows it.
Under a retention window each page counts again, without the keys that have passed
their deadline since the page before: no later page lists them.
`kinds` keeps the entries to those kinds. Entries are in key order, 500 a page by
default and at most 5,000. While `truncated` is true, send `next_cursor` back as
`cursor` with the same `since`, `until`, identity fields, `kinds` and audience; a read
that sent no `until` keeps the first page's time on every page.

`coverage` is on every answer and names each reason the list may be incomplete: `since`
is before the history the namespace keeps, keys past the retention window may have
left, writes near `until` may not have settled, and `cut` with the number of keys left
when more pages follow. Under a retention window or an erasure that number is a lower
bound, at least one: a later page's counts leave out a key that has left since an
earlier page listed it. A key an unfinished erasure may reach is in no page and no
count, and a namespace under erasure answers as an empty one.

```python
    page = await agent.memory.changes(last_week, kinds=["deleted", "retired"])
    print(page["counts"], page["coverage"]["summary"])
    for change in page["changes"]:
        print(change["kind"], change["memory_key"], change["changed_at"], change["actor"])
```

`loom history changes --namespace <ns> --since <time>` prints the counts, one line a
change and the coverage sentence; `--all` follows the cursor, and `--fail-incomplete`
exits 3 when the last page is not complete or a page names a gap other than `cut`. On
the Memories page, **Changed since** under a record time lists the same changes, and
the address keeps the time as `?changed_since=`. The counts are chips: pressing one
keeps the rows to that kind and leaves the counts as they are. A row opens its memory
with the change's two versions ticked for a comparison. A line and a row both show the
entry's `actor` after `written by`, and both mark a `revised` entry whose `text_changed`
is false with `text unchanged`.

For one instant, `memory.changes` with that `since` and a `namespace.rollback` dry run
to it name the same keys, with one difference: a judged retirement that took effect
after the instant is listed here as `retired`, and the dry run, which compares version
stamps, does not name it. `memory.changes` also reads any closed window, writes nothing
and adds the kind, the two versions and the writer each after version stores.

The op is experimental and is not in an MCP tool listing; an agent calls it through
`loom_op`. It adds no work to a write or to another read. A page reads the versions of
the keys up to the one that ends it, so its time follows the page size and not the keys
that come after. It reads further where the window changed few keys of a large scope,
or where few changes are of the `kinds` asked. The first page of a read also counts
the whole window, so its time grows with the keys the window changed; under a
retention window every page does.

Measured on one ClickHouse node, on 250,000 keys with ten versions each, of which
100,000 changed, in pages of 500: a page answers in 0.57 s at the median and 0.91 s at
the 95th percentile, inside the op's 1.5 s budget, and the first page in 1.9 s, past
it. For a window that changed about that many keys or more, narrow the read to an
agent, a user, a session or a shorter window.

```bash
LOOM_PAST_TIME_KEYS=100000 pytest tests/integration/test_memory_changes.py -k many_keys -s
```

## Who wrote it: actor and source class

The server sets `actor` (`human:<subject>`, `process:<subject>`, or `worker:<name>` on a
row a worker wrote under its own name) and `source_class` on every row from the token
and the operation. The `source_class` values are in [memory
concepts](../../concepts/memory.md). A request may only downgrade its class to
`external`, `imported` or `derived`. `memory.history` and `memory.changes` name
`imported` for a version that stores no class, written before rows stored one, or a
class Loom does not know, so over MCP such a version is fenced as copied text
([provenance](../provenance.md)): its `source_trace` on both, and on `memory.history`
its `value` (the keys of an object too), `tags`, `redaction_reason`, `rejection_reason`
and `lock_reason` as well. The dashboard's comparison of two versions names the source
of such a version `imported`.

`actor` names who wrote the value a version holds. A write of a value stores its caller:
`memory.set`, `memory.pin`, `memory.bulk_set`, `memory.amend`, and a caller's
`memory.update` or `memory.update_by_id`, whether or not the text changes. A fact that
extraction writes under a key that holds a row is such a write: it stores the caller of
the window, or for a queued window the writer it was queued under. An extraction that
adopts an undecided memory a user decided revises that row and keeps the row's writer. A
version that changes only the row's state stores the `actor` of the version it was
written over: a lock or an unlock, an unpin, an attestation, a restore and a delete. A
version that `namespace.rollback` reinstates stores the `actor` of the version it
reinstates, and the tombstone of a key the rollback removes stores that of the version
it was written over. `locked_by` and `verified_by` name who locked and who attested. A
row therefore stays its writer's through a delete and a restore, and a delete's `actor`
is the writer of the version it removed, not who removed it.

`memory.provenance` returns both, plus:

- `source_trace` and a `source_kind` derived from it, with a `source_label` in words;
- the `source_resource_id` the writer cited;
- the conversation `thread_id` and `thread_exists` (false when the namespace does not
  record transcripts, when the transcript is gone, when the caller's read scope does not
  read it (a token narrowed to one user or one session reads none), when none of its
  turns is in the caller's [session reach](../../architecture/security.md#session-reach),
  and when the namespace directory or the thread could not be read, which `degraded` names
  as `thread_unread`);
- the authored links (`memory.link`) touching the row;
- for a key a copy wrote (`memory.copy_to`, `memory.cross_promote`, a copy rule's run),
  `copied_from_namespace` and `copied_from_memory_id`, the lineage the copy stores, and
  `copied_from_key`, the source's key while it is live there. Later writes to the key keep
  the lineage, so the three describe the key's history, and the label describes the live
  version's own trace. All three are "" for a caller who does not read the source
  namespace, and when the read of the source fails, which `degraded` names as
  `copied_unread`. A `memory:<namespace>/<key>` trace is labelled from its text, as an
  `app` trace is: "From `<namespace>` · `<key>`".

The first rule that matches the trace names the kind. The `source` of a listed
[proposal](writing.md#proposals) names its `kind` by the same rules.

| `source_trace`                                            | `source_kind`  |
| --------------------------------------------------------- | -------------- |
| empty                                                     | `manual`       |
| `conversation:<thread>`                                   | `conversation` |
| `learning:<candidate>`                                    | `learning`     |
| `run:<run>`                                               | `run`          |
| `contrast:<session><<session>`                            | `contrast`     |
| `curated_doc://<address>#<heading>`                       | `document`     |
| `memory:<namespace>/<key>` (not `memory://`)              | `memory`       |
| `extract:...`, `pipeline:set_from_messages`               | `extracted`    |
| `observe...`                                              | `observed`     |
| `consolidate...`, `memory.consolidate`, `profile.fold...` | `consolidated` |
| any other `<scheme>://...`                                | `app`          |
| anything else                                             | `other`        |

In the dashboard, the memory drawer's **Provenance** section shows **Written by** with
the writer and the source class, such as "Reporter bot · observed". It names a person by
their subject, a service account by its bot name, any other `process:` writer by the
name its `actor` holds, such as "consolidation", and a worker that writes under its own
name (`worker:<name>`) as "Loom (code-pr-decisions)", and reads **Someone** for a writer
a user erasure removed. A `manual` row shows no **Source**: the kind says only that the
write carried no trace, whoever made it. A row records no writer when a call that
carried no token wrote it directly on a server that runs without sign-in. Such a row
shows no **Written by**, whatever its class, and with nothing else to show the section
reads "Nothing recorded about where this memory came from."

Search hits carry `source_class` and `verified`, which the optional trust term
(`LOOM_MEMORY_SEARCH_TRUST_WEIGHT`) reads.

A row that an accepted [correction plan](../../architecture/corrections.md#the-published-row)
published carries the trace `correction:<correction_id>:<item>`, the reviewer as
`actor`, the class `derived`, the first cited document as `source_resource_id`, and the
grade `cited` with the references to the cited revisions. A `memory.update` that keeps
the text keeps the trace; a `memory.set` or `memory.pin` of the row, a revision that
holds another text, a copy of the row and a restored row drop it. The server alone writes a `source_trace` that
starts with `memory.delete_version:`, `memory.withdraw_version:`, `copy_rule:`,
`correction:`, `memory.set_aside:` or `live.proven:` (a
[proven query](../live-queries.md#proven-queries)'s): a caller's write that carries one is
refused with 422.

The [knowledge factory walkthrough](../../use-cases/knowledge-factory.md#revise-the-lesson-and-verify-its-history)
shows how to revise a saved lesson after its source changes and check the new
citation alongside the old wording.

### Who removed a memory

No memory row stores who removed it. The audit log does: the call that removed a memory
leaves a row whose `actor` is the caller, the token's subject. Read it with
[`audit.list`](../observability/audit.md#reading-the-trail), filtered on the event type
and, to find one caller's removals, on `actor`.

| Removal                                                                              | `event_type`            | The row names                                                                                        |
| ------------------------------------------------------------------------------------ | ----------------------- | ---------------------------------------------------------------------------------------------------- |
| `memory.delete`                                                                      | `memory.delete`         | the key and the identity it was deleted under                                                        |
| A request to forget in `memory.set_from_messages`                                    | `memory.delete`         | the same for each key, with `via: memory.set_from_messages` and the marks described below            |
| `memory.delete_version`                                                              | `memory.delete_version` | the key and the version                                                                              |
| `memory.apply` with `action: delete`                                                 | `memory.apply`          | each key of `target.keys`, or each key and version of `target.rows`; no key for a filter or a search |
| `memory.clear`                                                                       | `memory.clear`          | the agent and the user it cleared, and no key                                                        |
| `namespace.rollback`                                                                 | `namespace.rollback`    | `as_of`, the counts of keys reinstated and removed, and `memory_keys` when the call named them       |
| `blacklist.sweep`                                                                    | `blacklist.sweep`       | the pattern's id, and no key                                                                         |
| `blacklist.add` with `sweep`                                                         | `blacklist.add`         | the pattern's length, and no key                                                                     |
| Another op that deletes (`memory.move`, `memory.dedup_resolve`, `conflicts.resolve`) | the op name             | the naming fields of its input                                                                       |

A request to forget writes one row for each key it removed. `memory.set_from_messages`
has no audit row of its own and the row of its bulk write names the keys it wrote, so
only these rows say who removed a key. The row's `actor` is the subject that the row of
a `memory.delete` call names for the same principal, so one `actor` filter finds a
principal's `memory.delete` calls and the requests to forget in the windows they sent,
queued ones included. A queued window is extracted later, with no token: its row names
the principal the window was queued under, has the time of the extraction and no request
id, and says so with `queued: true`. A window with no principal behind it that is
extracted inside its request names the one user of a single-user server that only its
own machine reaches, and `anonymous` anywhere else. Extracted from the queue it names
`process:extraction-worker` on every server. A session that one of Loom's workers
replays on its own names `process:loom` on every server: no request stands behind it.

In two cases the `actor` is not the one a `memory.delete` call of the same caller
names:

- On a single-user server the row of a queued window names `process:extraction-worker`,
  where the user's own `memory.delete` call names the server's one user: the queue
  keeps no principal for a window sent without a token, and the address its request
  arrived on is not known when it is extracted.
- A service account whose subject is the name of one of Loom's own pipeline actors
  (subject `consolidation`, which reads as `process:consolidation`) is named on a
  queued window's row as that process, `process:<name>`, so an exact `actor` filter on
  its subject misses those rows.

A delete that Loom refuses leaves no row: a locked memory, a memory only a person may
delete and, in a window that declares a `source_class`, a row revised since the window
read it are refused before a tombstone is written, so the key was not removed. A row
with `outcome: unconfirmed` is a delete that failed or was cancelled. Its tombstone may
have landed, and the next attempt of the window then finds no row to remove and writes
no audit row: `memory.history` of the key shows whether it was removed. A queued window
that fails is retried, and a delete that fails again leaves another such row, so a key
can have one row with `outcome: unconfirmed` for each attempt.

A row that names no key is matched to its deletes by time: `memory.changes` with
`kinds: ["deleted"]` over a window that ends at the row's time lists them. Under the
Postgres memory authority every committed revision also leaves a `memory.revision` row:
a delete's holds the key, the version and `tombstoned: true`, and its `actor` is the
caller as `human:<subject>` or `process:<subject>`.

An audit row is written after the call succeeds, and its insert can fail without failing
the call ([limits](../observability/audit.md#limits-and-failure-modes)), so a removal can
lack its row. The rows of a window's requests to forget go in one insert after the
window's deletes: a process that stops after a delete and before that insert loses the
row, as it loses the row of a `memory.delete` call that finished and is not yet audited.
A delete that one of Loom's own workers writes has no caller to name.

## Evidence: which turns a fact came from

Extraction links each fact to its turns in `loom.memory_belief_sources`.
`memory.evidence(memory_key)` returns those links with the turn's text (up to 600
characters), role, time, the supporting `span`, and how the link was made:

| `scope`   | `support_type`    | Meaning                                                      |
| --------- | ----------------- | ------------------------------------------------------------ |
| `cited`   | `extracted_from`  | The extractor named the supporting turn.                     |
| `lexical` | `lexical_support` | The server matched the fact to its best turn.                |
| `window`  | `window`          | Nothing matched; the whole extraction window is linked.      |
| `derived` | `derived_from`    | Consolidation lineage: the item is the source memory's text. |

The response counts links by scope, so a check can tell a cited fact from a loosely tied
one. For a conversation's exact wording, `memory.recall` searches the stored turns
([extraction](./extraction.md)).

An item also names the recorded turn it came from. A capture may send each message's
`msg_id`, its id in the conversation recorded under the request's `session_id`; the Claude
Code and Codex plugins send the transcript row's id, or the turn journal's, which their
conversation capture records the turn under. The evidence row keeps it in its metadata.
`thread_id` is the row's `session_id` when that conversation holds a live turn in the
caller's session reach, as `conversation.get` opens one
([session reach](../../architecture/security.md#session-reach)), `msg_id` is the turn while
it is live and in reach, and `recorded` says whether there is a conversation to open; it is
null when the capture named no session (`session_id` `-`), for a `derived` item, and when
the item's evidence row is not readable: deleted, or outside the user or session a token is
bounded to. A token bounded below the namespace gets no link. When the namespace directory
or the turns cannot be read, no item gets a link, the excerpts are still served, and
`degraded` names `turn_links_unread` ([conversations](../conversations-and-sessions.md)).
In the memory drawer's Evidence section, **Open turn** opens the replay at the turn,
reading up to five pages of turns to reach it, and **Open session** opens the conversation
when the turn is gone or the capture named no turn. Otherwise an item whose capture named a
session says it is not in Conversations for the reader, in one text whether it was not
recorded, was deleted or is out of reach.

## Lineage

- `memory.consolidate` and period digests write one `derived_from` link per source into
  `loom.memory_belief_sources`; `memory.evidence` returns them as `derived` items.
- A session digest lists the keys it compressed (`derived_from` on a `summary` hit).
- `memory.lineage` (`scope="shared"`) walks a shared memory's promotion: the event, who
  promoted it, the supporting rows, the learnings candidate it came from when one matches
  (`match_confidence` `exact` or `inferred`), and the audit events. `mechanism` is
  `review`, `import`, `auto` or `unknown`.
- `memory.backlinks` is the inverse: what points at a row.

`memory.delete` retires a consolidated summary whose sources are all gone and downgrades
one with surviving sources to `conflicted`.

## Attestation: `memory.verify`

`pinned` and `confidence` do not say who checked a fact. `memory.verify` records that: the
actor from the caller's token and the content hash they attested. Address the row by
`memory_id`, or by `namespace` and `memory_key` with the writer identity. It needs writer
on the row's namespace.

Send `if_match_sha256`, the `content_sha256` that `memory.get` or `memory.get_by_id`
returned for the content being attested, and the call attests only that content. A row
that holds other content answers 409 `PRECONDITION_FAILED` with `current_sha256` and
writes nothing: read the row again and attest what it says, never the returned hash
unread. The 409 of a `high` row carries no hash. `revoke=true` takes the same
precondition. Without the field the call attests the row as the server reads it, so an
edit that lands after the caller's read is attested unseen.

```bash
loom call memory.verify memory_id=<memory_id> if_match_sha256=<content_sha256>
```

`memory.get` and `memory.get_by_id` return `verification`, derived from the stored hash
and the row's current one:

| `verification` | Meaning                                                           |
| -------------- | ----------------------------------------------------------------- |
| `human`        | A person attested and the content has not changed since.          |
| `process`      | A service account attested and the content has not changed since. |
| `stale`        | Someone attested, and the content has changed since.              |
| `none`         | Never attested, or revoked.                                       |

A JSON memory restored under the Postgres authority can read `stale` with its content
unchanged: its hash is taken of the text it serves
([snapshots](#snapshots-namespacesnapshot-and-namespacerestore)).

`namespace.worklist` lists the active and conflicted rows of a namespace whose
verification went stale, under its `stale_verification` kind, the most read key first,
with who verified each and when
([the worklist](../namespaces-and-sharing.md#the-worklist)).

- An edit makes an attestation `stale` until someone re-verifies, except that a person's
  own edit of a text a person verified verifies the new text under the editor's name.
- `revoke=true` clears it; revoking a row with no attestation writes nothing
  (`changed=false`). Every attestation writes a version dated now, a repeat by the same
  actor on an unchanged row too.
- A row whose `expires_at` has passed answers `found=false`, as `memory.get` reads its
  key: it takes no attestation and no revoke.
- Without sign-in, a call with no `actor` attests as `human:you` only when it is the
  single user's own HTTP call from this machine; otherwise (over MCP, or on a server with
  no single user) it is refused with 422, and an agent passes `actor: "process:you"`.
- The `human:` prefix comes from the token, so an agent cannot mark its own write human.
  The body's `actor` is read only in dev mode without auth. On a single-user server only
  this machine reaches, the one `human:` actor is `human:you`, named or by default, and
  it is accepted only from the HTTP op transport on this machine, never over MCP
  ([the one user](../../architecture/security.md#the-one-user)).
- Snapshots and restores carry the attestation columns; a restore never strips
  `verified_by`.

### Still true

An attestation also says that the memory is still true, so it clears the marks that call
the memory out of date and were made up to that moment. No read shows them any more,
ranks the memory down or leaves it out for them:

- its [linked code](../../concepts/memory.md#memories-linked-to-code) changed, was not found
  again or is gone;
- code that its linked code calls or reads changed (`dependencies_changed`);
- [a PR or issue](../../concepts/memory.md#memories-a-pr-or-issue-made-out-of-date) it calls
  unfinished merged or closed;
- [a memory it rests on](../../concepts/memory.md#when-what-a-fact-rests-on-changes)
  changed;
- [a decision about something it names](#a-name-a-replaced-decision-was-about) was replaced
  or set aside.

A later change marks the memory again, and a code mark then names the later commit. A new
text ends the confirmation with the text it was of. A revoke brings back the marks that
still stand, and so does a review that leaves nobody standing behind a decision.
`marks_cleared` in the answer says whether the memory showed one of the two code marks before
the call.
`memory.get` keeps the state the last check left each link in under `code`, with
`confirmed: true` on a link whose mark is cleared; every other read counts that link as
`fresh`.

A person's attestation is renewed only by a person's own call: one with their own token
over HTTP, which the dashboard, the CLI and the SDKs make. When an agent or a service
account passes on that a memory is still true, and a person's attestation binds its text,
the call clears the marks, leaves `verified_by` and `verified_at` as they were, and answers
`attestation_kept: true`; the audit row carries the same field. Without sign-in every call
counts as the owner's own, but an agent's on a single-user server. A decision keeps a
person's own confirmation in the same way and also answers `attestation_kept`.

### A decision's review records

For a decision, the attestation is not the whole story. Every confirmation of a decision
is a review record in `loom.decision_reviews`, and the records are what is true:
`verified_by`, `verified_at` and `verified_sha256` are their projection. Every read of a
decision (`memory.get`, `memory.get_by_id`, search, recall, a list, `memory.chain`'s
`seed_decision`) serves `confirmation`, folded from its records:

| `confirmation` field | Meaning                                                                                                                                                           |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `state`              | `confirmed`: one or more people stand behind the current content; `corrected`: the current content is a reviewer's correction they confirmed; else `unconfirmed`. |
| `by`                 | The people who confirmed the current content and have not withdrawn, newest first, one entry each, with `actor`, `at` and `participant`.                          |
| `process_checked`    | A service account checked the current content. It is not a confirmation.                                                                                          |
| `stale_review`       | A person confirmed an earlier content: read it again and confirm.                                                                                                 |
| `needs_evidence`     | A steward asked for evidence after the newest confirmation.                                                                                                       |
| `marked_wrong`       | The standing mark that keeps the decision out, with who and when; `null` when none stands.                                                                        |

How the existing ops map onto records, for every decision:

| Call                                                            | Record                                                  | Repeated                                                                      |
| --------------------------------------------------------------- | ------------------------------------------------------- | ----------------------------------------------------------------------------- |
| `memory.verify` by a person                                     | `confirm`                                               | No record; `verified_at` moves to now                                         |
| `memory.verify` by an agent with a person's token               | `confirm`, kept as an agent's                           | No record; `verified_at` moves only while no person's own confirmation stands |
| `memory.verify` by a service account                            | `process_checked`                                       | No record                                                                     |
| `memory.verify revoke=true`                                     | `cleared`, when something stands at the current content | Nothing stands: no record, `changed=false`                                    |
| `stewardship.review result=confirmed`                           | `confirm`                                               | No record; `verified_at` moves                                                |
| `stewardship.review result=correction_requested`                | `cleared`                                               | Nothing stands: no record                                                     |
| `stewardship.review result=needs_evidence`                      | `cleared` and `needs_evidence`                          | One record per change of state                                                |
| `decision.review action=confirm` by a person                    | `confirm`                                               | No record, `changed=false`                                                    |
| `decision.review action=confirm` by a service account           | `process_checked`                                       | No record, `changed=false`                                                    |
| A person's own confirm after one an agent made with their token | `confirm`, `changed=true`                               | As the rows for a person                                                      |
| `decision.review action=correct`                                | `correct`, after the reviewer's version                 | 409: the content moved                                                        |
| `decision.review action=reject`                                 | `reject`, then the status `rejected`                    | No record, `changed=false`                                                    |
| `decision.review action=withdraw`                               | `withdraw` of the caller's standing confirmation        | No record, `changed=false`                                                    |
| `decision.review action=withdraw` on a rejected row             | `withdraw` of the mark, then the status `active`        | No record, `changed=false`                                                    |

A person's withdraw undoes their own confirmation and the ones agents made for them of the
same content.

`verified_by` names the earliest person still standing behind the current content who is
not the decision's writer; else the writer, when they confirmed it; else the earliest
service account check. `verified_at` is the newest standing record of that kind.
Confirmations people made themselves come before those agents made for them, which decide
the two fields only while no person's own stands. A second person's confirmation leaves
`verified_by` on the first and moves `verified_at`; a withdraw moves `verified_by` to the
next person who stands. The writer comes last because every reader of `verified_by`
(`reviewed_only`, a copy rule's `verified` condition) asks whether another person stands
behind the row. A correction writes the reviewer's version under their name, so they are
its writer and its `verified_by` alike: `reviewed_only` serves such a decision, when the
extractor mined it from a document, while its `correct` record's result is the current
content. A decision a person recorded passes only once another person confirms it
([reviewed rows only](./search-and-ask.md#reviewed-rows-only)). Actors are compared and
stored case-folded.

An attestation made before review records were kept, by a server build that writes
none, or restored by `namespace.restore`, reads `confirmed` at once: a read folds it as
an `upgrade` record of the attestation's actor, and the `decision_cascade` worker stores
that record. A decision holds at most 500 records; past that, `memory.verify` and
`decision.review` answer 422 `review_history_full` and the decision reads `unconfirmed`. Record it again with
`decision.record` to review it. A read that could not fold a decision's records names
`decision_trust: review_records_unread` (or `review_records_over_cap`, past the limit)
in `degraded` and serves it `unconfirmed`; the dashboard and `loom review show` then say
the decision's reviews could not be read instead of labelling it.

A review writes its record, then what the records ask of the decision: its status, its
quote's edges and the attestation. When a later write fails, a retry finishes it (a
repeat writes no record), and so does the `decision_cascade` worker's next pass, which
reconciles every decision with a new record, and every six hours every decision with a
mark. Each write the worker makes leaves an audit row `decision.review.reconcile` by
`process:loom-review-reconcile`, naming the decision, its status, the deciding record and
the cause (`reject_unapplied`, `reopen_unapplied`, `edges_refused`, `edges_live` or
`projection`).

`memory.get` and `memory.get_by_id` take `include_reviews=true` to return `reviews`,
every record of the decision in order: `action`, `via` (`memory.verify`,
`stewardship.review`, `decision.review` or `upgrade`), `actor`, `at`, `participant`,
`fields` (the names a correction changed) and, for a correction, `before` and `after`,
the decision's text at those versions as `memory.history` serves them, `null` when that
version is gone or the decision reads `high`, and `source_class`, `imported` or
`external` when one of those versions was copied from outside Loom. A reject's `reason`
and a reviewer's `note` are served only to writers of the namespace. `loom review show
<memory_id> --history` prints the same list. The field is not listed on MCP tools.

### Reviewing a decision: `decision.review`

`decision.review` is a person's review of one decision, by its `memory_id`. `confirm`,
`correct` and `reject` name the `content_sha256` the person read in `if_match_sha256`; a
review of other content than that hash answers 409 and writes nothing.

- `action=confirm` says the decision is right as written. A confirm of a meeting or Slack
  decision says the conversation decided it, as written, not that the person agrees.
- `action=correct` with `fields` (`outcome`, `reasoning`, `alternatives`) writes the
  decision's record and row again with those fields changed, under the same key and
  `memory_id`, by the reviewer, then records a `correct` that confirms the new content
  (`state: corrected`). The version is the reviewer's, which keeps the decision
  extractor from rewriting it. `category` and `scenario` must stay as they are (422
  `key_change`: a new key is a new decision, recorded with `decision.record`); a
  correction that changes nothing answers 422 `no_change`; `fields` with another action
  answers 422 `fields`.
- `action=reject` marks the decision wrong: it is rejected at the content the person read,
  leaves search, and the decision extractor never mines it again from that quote (its
  edges are refused). `reason` (up to 500 characters) is kept only on the record and
  served only to writers, and with another action answers 422 `reason`; the row's
  `rejection_reason` says `marked wrong in review <review_id>`. A lock that refuses a
  delete refuses the mark (423) before any record.
  This is the one way to mark a mined decision wrong: `memory.reject` of a decision the
  extractor mined answers 422 `use_decision_review`.
- `action=withdraw` takes back the caller's own confirmation (the text stays as it is) or
  own mark, which reopens the decision (`reopened: true`). A namespace admin's withdraw
  also reopens a decision another person marked wrong, or one no record says who
  rejected; its record holds `fields: ["as_admin"]` and the answer `as_admin: true`.

A mark or a reopen moves only the edges that name no privacy cause: an edge an erasure or
a retention keep stamped stays as it is, and the cascade still removes the decision.
`note` (up to 500 characters) is kept on the record and served only to writers.

Who may review:

- A writer of the decision's namespace confirms, corrects and marks wrong any decision.
  Marking wrong a decision another person confirmed or edited, or a pinned one, needs a
  namespace admin (403 `admin_required`).
- A person whose verified email is on the meeting's attendee list, or among the people of
  the Slack conversation, confirms that decision with read access. Loom matches the emails
  tied to the person's account (an SSO account's email, or one linked to it through an
  invitation, [Membership and grants](../namespaces-and-sharing.md#membership-and-grants))
  against the emails the item recorded, case ignored, never a display name. The record
  says `participant: true`. Correcting or marking wrong still needs write access; the
  refusal tells the participant to send the decision's link to someone who can edit there.
- A service account's confirm needs write access and is recorded as `process_checked`,
  which is not a confirmation. Only a person corrects, marks wrong or withdraws.
- On a decision marked wrong, only its marker or a namespace admin acts, by withdrawing
  the mark (422 `marked_wrong` for anyone else); a withdraw with nothing of yours standing
  answers 422 `nothing_to_withdraw`.

`memory.get` and `memory.get_by_id` of a decision serve what the caller may do:
`review_actions` (`confirm`, `correct`, `reject`, `withdraw`), `review_refusals` (each
closed action and its reason: `writer_required`, `not_participant`,
`no_participant_emails`, `admin_required` or `person_required`) and
`review_refusal_text`, the sentence a person reads for each refusal. A `not_participant`
sentence names the caller's own verified email, so a person signed in under another
address knows to link it; no refusal names anyone else's email, and the op's own error
messages name none. `caller_participant` says whether the caller is on the participant
list, and `caller_review` the action of their standing review (`confirm`, `correct`, or
on a rejected decision `reject`). The meeting's emails are read for this even when the
meeting lives in a namespace the caller cannot read; nothing else of it is served. A read
that could not decide the actions offers none and names `decision_trust: item_facts_unread`
or `roles_unread` in `degraded`.

A review runs under the decision's review lease and decides on the head it reads there:
two reviews of one decision are ordered, and a review whose decision changed while it
waited answers 409. A correction whose decision was deleted, before or during its write,
answers the 404 of a decision that is not there (`no decision with that id`); one whose
writer has no live record with the decision still there answers 404 `the decision has no
live record to correct; read it again`; one whose decision changed otherwise answers the
same 409. Both 404s carry the `memory_id`. A repeat writes no record and finishes any
write an earlier attempt left undone. A mark always beats a later write by the decision
extractor; any other write after a review's record (a person's edit, another path's
reject) wins over it. The audit row (`decision.review`) names the decision, the action,
the record, whether the caller took part, and for a withdraw whether it reopened the
decision as an admin; never the reason, the note, a field's text or the decision's
hashes, which the review's record keeps.

| Surface        | Confirm, correct, mark wrong or withdraw                                                                                                                                |
| -------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Op             | `POST /v1/decision.review`                                                                                                                                              |
| MCP            | Not listed: only the person reviews, so an agent's call is refused with where the person does it.                                                                       |
| Python SDK     | `agent.decision.review(memory_id, "confirm", if_match_sha256=sha)`; `"correct"` with `outcome=`, `reasoning=`, `alternatives=`; `"reject"` with `reason=`; `"withdraw"` |
| TypeScript SDK | The generated op call for `decision.review`                                                                                                                             |
| CLI            | `loom review confirm\|correct\|reject <memory_id> --namespace <ns> --sha256 <hash> --apply`, `loom review withdraw ...`                                                 |
| Dashboard      | **Confirm**, **Edit and confirm…** (a conversation's decisions), **Mark as wrong…** and **Withdraw my confirmation** or **Reopen** in the memory drawer                 |

`decision.review_queue` lists the decisions that wait for such a review, and those marked
wrong ([decisions that wait for review](../tasks-and-decisions.md#decisions-that-wait-for-review)):

| Surface        | List the decisions that wait for review                                                                                                   |
| -------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| Op             | `POST /v1/decision.review_queue`                                                                                                          |
| MCP            | Through `loom_op`; not listed under the `all` toolset.                                                                                    |
| Python SDK     | `agent.decision.review_queue(participant_mine=True)`, `marked_wrong=True`                                                                 |
| TypeScript SDK | The generated op call for `decision.review_queue`                                                                                         |
| CLI            | `loom review list --namespace <ns> --mine`, `--marked-wrong`                                                                              |
| Dashboard      | The Review queue's **Meetings and chat** tab, with its count; the memory drawer's **Unconfirmed** label opens it on a decision that waits |

## A name a replaced decision was about

"Sessions live in Redis" becomes "Sessions live in Postgres". An older memory, "Export
`REDIS_URL` before the integration tests", was never linked to that decision, so no
[upstream note](../../concepts/memory.md#when-what-a-fact-rests-on-changes) reaches it.
`memory.get` and `memory.get_by_id` then answer `names_replaced`:

```json
"names_replaced": [{
  "name": "REDIS_URL",
  "about": "Redis",
  "change": "replaced",
  "changed_at": "2026-12-03T09:14:07Z",
  "namespace": "acme",
  "memory_key": "decisions/session-store",
  "memory_id": "…",
  "agent": "claude-code",
  "user_id": "-",
  "session_id": "-",
  "text": "Names `REDIS_URL`. A decision about Redis was replaced on 3 December: acme/decisions/session-store. Check this note before you rely on it."
}]
```

It says what happened, not that the memory is wrong. It changes no rank and hides nothing.
`memory_key` is the memory to open: the one that took the decision's place, or the decision
itself when its own text changed or it was set aside (`change: "set_aside"`). An answer
lists the three newest, and `names_replaced_more` counts the rest of the 20 newest it checks.
Both fields are left out when there is nothing to say, and a read of a `high` memory without
its value has neither.

**Where it shows.** The hits of `memory.search`, `loom_search` and `memory.for_file` carry the
newest mark alone in `names_replaced`, with a shorter `text`, and count the others in
`names_replaced_more`. The lines printed for an agent (`context.pack`, `loom_search`,
`memory.for_file` and the coding-agent plugins that print them) say it after the label and
before the memory's own text: "names `REDIS_URL`; a decision about Redis was replaced on 3
December (acme/decisions/session-store)". On a memory copied from outside Loom that sentence
is fenced with the text, since the names it quotes are text that writers chose: it opens the
fenced text on the lines of `memory.for_file` and `loom_search` and in the reader block of
`memory.search`, on every transport, and sits inside the fence of the section that prints it
in `context.pack`. In the dashboard, the memory's drawer has a line for each mark with a link
to the decision. The memories of a namespace that carry one are listed by
[`namespace.worklist`](../namespaces-and-sharing.md#names-of-a-replaced-decision-in-the-worklist),
`loom worklist --kind names_replaced` and the Review queue. `memory.ask`, a read for a past
time and the rows a search answers in `taken_up_results` carry none. A
[private note](../namespaces-and-sharing.md#private-notes) is marked by the decisions of the
team it is about, for its owner alone, and no list names it.

**When.** A decision, a preference or a memory tagged `constraint` that applies to the whole
namespace got another text, was superseded or was set aside, after the memory was last
written or confirmed. A memory with a `repo:` tag is marked by the decisions of its own
repositories and by those with no such tag. An undecided memory, one about a stated time,
and the types `episodic` and `experiment` are not marked, and a memory linked to the decision
has its upstream note instead.

**Which names.** Products, packages, services, commands, flags, variables and paths that the
old text used and the new one does not keep in force. The new text must say that the name is
gone, or bring a name of its own: a rewording that only leaves a word out marks nothing. The
memory uses the name when it writes it, or an identifier with it as a whole part
(`REDIS_URL`, not `RedisStore`), and does not say that it is gone. A name marks nothing when
more than 20 live memories of the namespace use it, or when another live decision, written
or confirmed after the replacement, still does.

**What clears it.** Undoing the replacement, deleting or redacting the decision, _Still
true_ (`memory.verify`) or a corrected text of the memory: each at the next read, because
the mark is computed at the read and never stored. A new replacement shows within about a
minute. A server process lists a namespace's replaced decisions at its first such read; one
that cannot be listed or confirmed in time leaves the marks out and names
`names_replaced_unread` in `degraded`.

A read looks up how the namespace uses at most eight names, and the process keeps each answer
for ten minutes. A memory that uses more of them gets the marks of the first eight, with
`names_replaced_unread` in `degraded`, and its next read looks up the names after those. The
same entry stands for a mark whose texts could not all be read; the other marks are served.
Of a page of hits, the first 20 of each namespace that use such a name are checked, and the
entry stands for the rest.

Replacements made before the upgrade count too: an older note can be marked at its first
read. _Still true_ or a corrected text clears it.

Not found:

- a product written in lower case with no backticks, unless Loom knows it as a tool, and an
  unknown one at the start of a sentence;
- GitHub, Kubernetes and other words that name too many things to point at one;
- a ban on one use: "never run Terraform on a laptop" keeps Terraform in force;
- "gone" said in another language than English;
- a memory imported after the replacement: it counts as written at its import;
- a decision that was moved to another key, or deleted with nothing in its place;
- a replaced decision past the newest 4,000 of a namespace, or past the newest 2,000 that
  dropped a name (`loom.memory.names_replaced.cut`, in
  [telemetry](../observability/telemetry.md#retrieval-quality));
- a name past the first 4,000 characters of either text;
- in the hits of a search and in the lists, a name past the first 1,200 characters of the
  memory.

How often a mark is worth a look is measured on a labelled set:
[names a replaced decision was about](../../benchmarks/running.md#names-a-replaced-decision-was-about).

## Scrubbing history: `memory.redact`

`memory.redact(memory_id, version)` scrubs one historical version's text everywhere it is
copied, and every profile version a model built from the memory. It stamps `redacted_at`
and `redaction_reason`, and keeps the rows and their audit entries. Use it for a secret or
personal detail that leaked into an earlier version.

| Where                                                                 | What happens                                                                                                                                                                                                                  |
| --------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `loom.memory`, `loom.memory_versions`                                 | `value` becomes `"[REDACTED]"`; `value_json`, `evidence`, `rejection_reason`, `entities` and `concepts` are cleared, and a set-aside note (its `set-aside-note:` tag) is dropped while every other tag stays.                 |
| `loom.memory_embeddings`, `loom.memory_chunks`                        | Rows whose excerpt or chunk hash is not the live head's are deleted; the live head's rows stay.                                                                                                                               |
| The user's profile versions built from the memory                     | Every version whose trace names the memory is scrubbed the same way, the live head included, with its key's derived rows.                                                                                                     |
| `loom.shared`, a copy promoted from the key                           | Every version whose `value` is the redacted text, as stored or as ClickHouse serves it (without null members), becomes `"[REDACTED]"`, and its search rows are deleted. A live copy stays promoted until an admin demotes it. |
| The typed record of a decision, requirement, hypothesis or experiment | The record its record op wrote with a redacted version is deleted from `loom.memory_records`, `loom.memory_record_versions`, `loom.memory_record_fields` and `loom.memory_record_conflicts`. The live head's record stays.    |

Such a record holds the fields its version's text was built from, so it is deleted with
the version: `memory.record.history` of that record returns nothing, and
`records_deleted` counts the records (0 for any other memory, and on a repeat). The
redacted version row stays as the marker. A record that states the redacted text is
deleted whichever version of the key it was written with, the live head's aside. The
key's other records keep every field; a conflict row that named the deleted record goes
with it, and so does a decision proposal built on it (`loom.decision_proposals`), which
holds the record with the changes its source stated. A decision's lineage edges stay:
their quotes are the source document's words, which the decision cascade empties once
the document is removed for privacy, and so does an erasure of the document's writer or
namespace.

A record under a schema named `requirement`, `hypothesis`, `experiment` or `decision` is
that kind's record here, whether Loom or a caller registered the schema
(`memory.schema.register`). It is also retired when a row of that kind at its key is
deleted and its own writer has no live row of that kind left there, whoever deleted the
row.

A reviewer's reason can quote the value it rejects, so a rejected version that is scrubbed
loses its `rejection_reason` and stays `rejected`. That holds for the version the call
names, for the later versions of the key that copy its text and for the profile versions
it reaches. A version with other text keeps its own reason. A version that an earlier
build redacted still stores its reason
([rolling upgrades](../../architecture/rolling-upgrades.md#the-rules)), until the
redaction is made again: a repeat of `memory.redact` on the same `(memory_id, version)`
scrubs the named version again, and each copy or profile version it reaches that is
redacted and still stores a reason. `memory.history` returns no reason for a redacted
version, whatever is stored.

A set-aside note (`memory.set_aside`) is free text a person wrote about the row, so a
scrubbed version loses it and keeps its other set-aside tags. The live head keeps its
note, as it keeps its text: to take a note out of what is served, set the row aside again
with another note, or restore it.

- When a decision's row was revised without a new record (`memory.update_by_id`), the
  key's active record is the one written with the older version. Redacting that version
  deletes it, and the decision reads as a row without a record (`memory.chain` serves no
  `seed_decision` for it, `decision.outcome` answers 404) until it is recorded again.
- A record a caller wrote with `memory.record.write` under its own schema, or under the
  `decision` schema with a `memory_id`, is the caller's content, not a copy of a memory
  version: a redaction does not reach it. A record written under the `decision` schema
  with the decision's key and writer and no `memory_id` is read as the version's.
- A record `memory.set_from_messages` projected from a transcript is covered by
  [erasure](./retention-and-erasure.md#erasure), as its source transcript is: a
  redaction does not reach it.

Out of scope: tags, files, `content_sha256`, `loom.memory_evidence` (owned by erasure), the
lineage tables (ids and hashes only) and the entity graph. A shared copy is left as it is
while the live head holds the redacted text too (an edit reverted to it), stored or served.

- It refuses the memory's live head (`refused_head=true`): delete or rewrite the key
  first. A scrubbed live profile is left out of renders, packs and profile search until the
  worker rebuilds it.
- Both lock modes refuse it, on the memory's own key and on any profile key it reaches.
- It deletes cached `memory.ask` and `code.ask` answers and precedents that quoted the key
  or a shared copy's key (`cache_rows_deleted`, `precedent_rows_deleted`). For a profile key
  it reaches, the deletion is org-wide: every user's profile has the same key, so it clears
  every cached answer and precedent in the org whose window held that key, in every
  namespace.
- The namespace is checked after the fetch; a refusal answers `redacted=false`, not 403.
- A version that does not exist answers `redacted=false` and scrubs nothing, no profile
  version included.
- It runs a synchronous `ALTER TABLE … UPDATE` on the two memory tables (and on
  `loom.shared` when a copy still holds the text) and a lightweight `DELETE` on derived
  rows: an administrative call.

Writes that race the redaction of a shared copy:

- a search row the embedding worker writes after the purge, from a stub it read before,
  stays until the next redact of the key;
- a promotion of the key loses its search row until it is promoted again;
- a demote that read the copy before the scrub writes its tombstone with the text, which
  stays until that version is redacted again.

A redaction repeated on a scrubbed version finds a copy by the hash of the stored text
alone, since the served value is gone. On ClickHouse a value with a null member or an empty
object is served, and promoted, without it, so a repeat misses a copy of it that such a
demote left. Under Postgres, a redaction that fails after its commit can leave the same copy
in ClickHouse's `loom.shared_versions`. To remove either, write the same value to the key
again under the same identity, overwrite it, and redact the version you wrote.

A write that races the redaction of a decision's record: a `decision.record` of the same
key that lands while the purge runs can copy the record being deleted, as the superseded
row it leaves behind. A repeat of the redaction deletes that copy.

A copy that a later promotion of its key replaced, and that `loom.shared` has since merged
away, is found in `loom.shared_versions`, the history of shared copies, and scrubbed
there, so a search at a past record time does not return it. A copy written before that
table existed and merged away since is in neither table and is not found. Cached answers
under a key other than the redacted one stay until they expire.

A copy whose value is `"[REDACTED]"` counts as one an earlier redact scrubbed, so a memory
that holds that text itself and was promoted loses its search rows to the next redact of its
key.

The profile reach and its limits are in [security](../../architecture/security.md#sensitivity).
To remove a person's data everywhere, use [erasure](./retention-and-erasure.md#erasure).

## Rolling a namespace back: `namespace.rollback`

`namespace.rollback(as_of)` re-inserts, for each key, the highest version at or before
`as_of` as the new head, and tombstones keys created after it. The rollback is itself new
versions, so it can be undone the same way. A version it reinstates carries the `actor`
of the version it reinstates, the tombstone of a key it removes carries that of the
version it was written over, and the rollback's audit row names who rolled back
([who removed a memory](#who-removed-a-memory)).

- Dry run by default, reporting `reinstate`, `remove` and `sample`; `dry_run=false`
  applies it.
- `memory_keys` (up to 500) restricts it; `max_keys` (default 5,000) bounds one call and
  `truncated` says to call again.
- The `embedding_worker` re-embeds reinstated heads.
- The instant is inclusive to the microsecond: a rollback to the recorded time of a
  version keeps that version.
- An `as_of` older than the namespace's retained history, or in the future, is refused.
  So is one before the start of the
  [retention window](./retention-and-erasure.md#configured-retention) in force: no
  version from before it is retained, and the refusal names the earliest instant
  accepted. Both answers are the same before and after a merge removes the versions
  past the window.
- A key older than the retention window in force has no retained version: the plan reads
  none of its versions, whether or not a merge has removed them, and leaves the key as it
  is. A window that was lengthened or cleared no longer covers the keys whose history it
  removed: the plan lists such a key under `remove`, so read the dry run first.
- The plan tests the window on the `created_at` a row carries, which is not always the
  time the row reached the namespace. A row that `namespace.restore` or an import wrote
  keeps the `created_at` of its source, and a head that a rollback reinstated from an
  earlier life of its key keeps that life's. Once such a `created_at` is older than the
  window, the plan leaves the key when the history retains no version of it at or before
  `as_of`, even when it reached the namespace after `as_of`; with a retained version, the
  plan reinstates that version over a head written after `as_of`, and leaves a head
  written at or before it. The dry run shows what the plan holds.
- Where a [regression suite is required](../regression-suites.md#require-passing-results),
  the dry run lists in `held` the reinstated keys the suite holds, up to 50 in the plan's
  order, each with its suite, revision, state and the `content_sha256` to record results
  under, and counts them all in `held_total`. A key is held when the version it goes
  back to would serve text the key does not serve now and the suite has no passing
  results for that text at its current revision. A version that comes back as a
  deletion, a redacted version, a version whose text the key already serves and every
  removal are never held.
- `dry_run=false` with any held key answers 409 `CHECKS_REQUIRED` with the same `held`
  and `held_total`, and writes nothing: no memory, no audit row. Three ways on: record
  passing results for each listed hash with `knowledge.suites.submit_results`, turn the
  suite's requirement off, or roll back the keys that are not held by naming them in
  `memory_keys`. The hash of a memory graded `high` is not listed (`""`): read it from
  the key's newest version at or before the instant, with `memory.history` and its
  `until`. The key's live row holds another text and another hash.
- A requirement published while a rollback is being applied stops it at the batch of
  500 keys that holds a covered key, with the same 409. The batches before it stay, the
  audit row records what was written with `completed: false`, and the same rollback can
  be sent again: its dry run lists the held key.
- When the suites cannot be read, the dry run and the apply answer 503.
- `dry_run=false` on a plan that would reinstate a text the namespace refuses answers
  422 before its first batch and writes nothing: `BLACKLISTED` for a text a blacklist
  pattern matches, `VALIDATION_FAILED` with `reason: "forgotten"` for a text the
  namespace's writers deleted. A deletion that lands after that check refuses the
  batch that holds its text, with no row list. When a blacklist sweep deleted memories of
  a batch after that check, the rows to write over those memories are checked again, and
  a text a pattern matches refuses the batch, which lists only the refused rows among
  them. Under Postgres a change of the patterns since the check also stops the next
  batch, with 503 `ADMISSION_CONTENDED` when that second check refused nothing. The
  batches before it stay, and the audit row records `completed: false`. The refusal lists
  the refused rows in `refused_rows`, up to 50 in the plan's order, each with its
  `memory_key`, `agent`, `user_id` and `session_id`, and counts them all in
  `refused_rows_total`, as a
  [refused restore](#snapshots-namespacesnapshot-and-namespacerestore) does. Roll back
  the other keys by naming them in `memory_keys`. It names keys, so a key with a refused
  row is left as it is under every agent, user and session. It takes up to 500 keys: a
  plan of more keys takes several calls with the same `as_of`, each naming other keys.
  A key's move is read from that key's versions alone, so the calls together make the
  changes one call would, and each call that writes leaves its own audit row. The
  dashboard's rollback sends no `memory_keys`: repeat a rollback refused there through
  the API or with `loom call namespace.rollback`, with the keys named.

```bash
curl -sX POST http://localhost:7777/v1/namespace.rollback \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"local","as_of":"<YYYY-MM-DD>T09:00:00Z"}' \
  | jq '{reinstate, remove, truncated, sample, held, held_total}'
```

## Snapshots: `namespace.snapshot` and `namespace.restore`

`namespace.snapshot` exports a namespace's curated state as JSON: every memory row with
`version`, `content_sha256`, `actor`, `source_class`, validity and attestation columns,
the per-type configuration, the grants, and up to `include_audit_tail_n` recent audit
rows (default 1,000). `include_embeddings` is false by default, so the target re-embeds
under its own model.

`namespace.restore(target_namespace, payload)` writes the payload back as version rows.
It is idempotent on `snapshot_id` (a rerun answers `restored=false`). It restores into a
fresh namespace (the caller, or a delegated token's creator, becomes admin; refused for a name with no row that already
holds data or grants, unless the caller already administers it) or one the caller administers;
`rebind_agent` reassigns every row's writer. Restored rows are `imported`.

Under the [Postgres authority](../../architecture/storage-authority.md) a restored JSON
memory hashes as the text it serves. The restore keeps the hash and the attestation stored
with each row, and a row verified on ClickHouse carries the hash of the object as ClickHouse
renders it. Where the text has another hash (it holds a whole float or a null member, say),
`memory.get` answers `verification: "stale"`, and `memory.set` counts the same text as a
changed one, until a person verifies the memory again or writes its value again.
`namespace.rollback` does the same for a version it reinstates.

A restore keeps every memory's id, since links, supersession and duplicate pointers in
the payload name memories by it. A restore into another namespace of the same
organization therefore leaves each id held by two namespaces, and it writes the source's
grants on the copy, so the people who reach the source reach both. An operation
addressed by the id alone names no namespace: `memory.get_by_id`, `memory.update_by_id`
and `decision.review`, and `memory.verify` and `memory.apply_everywhere` called with a
`memory_id`, which read their `namespace` only with a key. For a caller who reaches both
namespaces it answers as for a missing memory (`found: false`, `updated: false`,
`reason: not_found`, a 404 for a review) and chooses neither row; a caller who reaches
one of them is served that one. Address such a memory by namespace and key (`memory.get`,
`memory.update`, `memory.verify`).

Deleting the copy with `namespace.delete`, or [erasing](./retention-and-erasure.md#erasure)
it, ends this. A soft-deleted namespace holds no memory id, so the id answers from the
source again: at once on the server process that served the delete, and on every other
process once its read of the organization's namespaces expires. That read lasts 30
seconds; under the Postgres authority each process hears the delete instead, and one that
missed the notice keeps its read for up to `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS`
([cache generations](../../architecture/storage-layout.md#cache-generations)). The
deleted copy's own rows are read by namespace and key, and `namespace.register` with
`active=true` brings the copy back, and with it both holders of each id, reaching each
process as the delete does. An id read in the copy while it is soft-deleted, or after it
is brought back in a process whose read has not expired, names the source's memory when
it is sent by id alone (a missing one for a caller who does not reach the source), so
`memory.update_by_id` with it revises the source's row: write the copy's row by namespace
and key (`memory.update`).

A restore into a namespace with a
[required regression suite](../regression-suites.md#require-passing-results) is refused
whole, with 409 `CHECKS_REQUIRED`, while the suite has no passing results for a text the
payload would newly serve under a covered key. The refusal lists up to 50 held keys in
`held`, each with the hash to record results under, a memory graded `high` included,
counts them all in `held_total`, and changes nothing: no memory is written, a
soft-deleted target stays inactive, no grant is written and the `snapshot_id` is not
recorded. Record the results and send the same payload again. Text a key already serves
is not held, and a namespace the restore creates has no suite.

A restore is refused whole, with 422, while the target refuses the text of a row:
`BLACKLISTED` for a text a [blacklist pattern](./conflicts-and-refusal.md#refusal-the-blacklist)
matches, and `VALIDATION_FAILED` with `reason: "forgotten"` for a text the target's
writers [deleted](./retention-and-erasure.md#delete-is-not-erase). Either refusal lists
the refused rows in `refused_rows`, up to 50 in payload order, and counts them all in
`refused_rows_total`. An entry names the row as the restore would write it: the
`memory_key`, `user_id` and `session_id` the payload holds for it, and its `agent`, which
is `rebind_agent` when the restore sends one. A deleted text is refused for the rows of
the user whose row held it, so under one key and agent the row of one user can be refused
and the row of another written. A row the payload holds more than once is listed once and
counted each time. The refusal serves no value, and of the patterns it names only the one
that matched the first listed row. No memory is written and the `snapshot_id` is not
recorded: take the listed rows out of the payload and send it again. A deleted text is
found after the target's namespace row and the caller's admin grant are written, so a
namespace that restore created or reactivated stays. A payload whose values are too long
to check against the regex patterns in one request is refused as one such value is, with
no row list.

A snapshot is not a deployment backup; see
[backup and recovery](../../operations/backup-and-recovery.md).

## Stewardship

Use a recurring review for information that people still act on and that can go out of
date. For example, a support team might check its refund policy every 90 days. A summary
of one support call rarely needs another review.

In **Review queue → Browse → Owners & review dates**, a namespace admin selects **Add for review**,
finds the shared memory or document and chooses the owner and interval. The same settings
are in the item's **Owners & review dates** menu. Saving an interval adds that item to
the queue. Age, use and conflicts never add items automatically. A backup owner covers
items already on the list when their owner cannot act.

Search by any part of a document's path, in any case, or by words in the document.
For a memory, check the writer and preview before choosing. A default writer and an
unnamed writer can hold different memories with the same key.

The first review is due immediately. A signed-in writer or admin selects **Review** to
read the content and confirm it, request a correction or ask for evidence. Confirmation
starts the interval. A content change calls for another review. **Review history** shows
who reviewed the item and when. It shows a document's revision or the time a memory
version was written. Expand that time for the exact version number. The reviewer can differ
from the owner. The review state changes nothing about how Loom serves, ranks or expires
the item.

An agent can call `stewardship.list` to find work and `stewardship.get` to read its history.
For a memory, carry both the key and the writing agent into `memory.get`. For a document,
use the source URI with `knowledge.get`. Compare the content with its source and show the
person what needs checking. Only a person can record the review. An agent with admin
access can preview an assignment with `stewardship.assign` and `dry_run: true`.

| Operation            | Role   | Answers                                                                                          |
| -------------------- | ------ | ------------------------------------------------------------------------------------------------ |
| `stewardship.assign` | admin  | Name the steward and the interval of a memory or a document, or the fallback.                    |
| `stewardship.review` | writer | Record a person's review of the content they read. It changes no value.                          |
| `stewardship.list`   | viewer | The namespace's items under stewardship you may read, those needing attention first, and counts. |
| `stewardship.get`    | viewer | One target's assignment, state and newest reviews.                                               |

```bash
loom call stewardship.assign namespace=<ns> target_kind=memory target_key=glossary/sla \
  agent=<agent> steward=ana@example.com review_every_days:=90
loom call stewardship.list namespace=<ns>
```

From a terminal, `loom stewardship list --namespace <ns>` (`--mine`, `--problems`),
`loom stewardship show --kind memory <key> --agent <agent> --namespace <ns>`,
`loom stewardship assign --kind document <source_uri> --namespace <ns> --steward <account> --every <days>`
and
`loom stewardship review --kind memory <key> --agent <agent> --namespace <ns> --result confirmed --sha256 <content_sha256>`
do the same; `assign` and `review` are dry runs until `--apply`, and
`loom reports file --namespace <ns> --kind incorrect --target-kind memory --target-key <key> --problem "<text>" agent=<agent> target_version=<version_text>`
files the report a correction request needs.

A memory target is addressed by the row's agent and key: `agent` is the agent that wrote
the memory, as `memory.list` returns it. `loom call`, the Python SDK and MCP send the
caller's own agent on a call that leaves `agent` out, which names another row, and an
assignment of a key that agent does not hold answers 404. If `loom stewardship list`
shows `''` in the writer column, pass `--agent ''` to open that memory. In a report
command, keep the empty `agent=` field. A dash names a different writer. The namespace
target is one row whatever `agent` the call carries.

A document target is `target_kind=document` with the document's `source_uri` as
`target_key`; `agent` is not read. It names a document of the namespace itself, the kind
every reader of the namespace sees. A document that belongs to one user takes no steward
and answers 404, as a missing one does. A shared copy from a
[connected source](../knowledge.md#document-sources) can have an owner when the namespace
stores the copy. A copy stored only in a source mirror can appear in `knowledge.list` but
answers 404 on assignment. Edit a synced document at its source.

```bash
loom call stewardship.assign namespace=<ns> target_kind=document \
  target_key=handbook/refunds.md steward=ana@example.com review_every_days:=90
```

A steward is a Loom account that holds a direct grant of writer or above on the
namespace, or `group:<id>` of a live group with a member. The picker lists people
from Members. For a team that rotates reviews, enter the ID of an existing group
provisioned through SCIM, for example `group:support`. A group names the team.
Members need their own access to review from the full list. Only the backup owner
sees the group’s items under Mine. A role carried only by a token
is not a grant: give the account one with `grants.create` first. `target_kind=namespace`
names the fallback steward, a person who answers for every item whose own steward cannot
act. The interval is 30 to 730 days; `review_every_days:=0` ends stewardship of the
item. A namespace holds at most 500 items under stewardship, memories and documents
together. The limit counts the items whose memory or document your label scope hides
too, so an admin refused at it can be listed fewer than 500.

`dry_run:=true` judges an assignment and writes nothing: the answer is the one the call
would get, with `dry_run: true`, and so is a refusal, such as the 422 for a steward who
holds no grant. `loom stewardship assign` without `--apply` sends it and prints the
change, or that `--apply` would change nothing, or that refusal with exit 1. A server
that does not list `dry_run` among the fields of `stewardship.assign`
(`ops.capabilities`) does not judge an assignment without storing it, so the command
sends it nothing, says so and exits 2.

Each item carries a `state`, the first of these that holds, and a `problem` when its
steward cannot act:

| `state`                | Meaning                                                     |
| ---------------------- | ----------------------------------------------------------- |
| `missing`              | The item has no content a steward can review.               |
| `never_reviewed`       | Nobody has reviewed it.                                     |
| `out_of_date`          | The content changed after its newest review.                |
| `correction_requested` | The newest review asked for a correction.                   |
| `needs_evidence`       | The newest review asked for evidence.                       |
| `overdue`              | The interval has passed since the newest confirming review. |
| `due`                  | The interval passes within 14 days.                         |
| `current`              | Reviewed, unchanged and inside the interval.                |

| `problem`          | Meaning                                                                |
| ------------------ | ---------------------------------------------------------------------- |
| `unassigned`       | The item has no steward.                                               |
| `steward_revoked`  | The steward can no longer sign in.                                     |
| `steward_no_grant` | The steward holds no direct grant of writer or above on the namespace. |
| `group_inactive`   | The steward is a group that no longer exists or has no member.         |

`responsible` names who should act: the steward, or the fallback steward when the
steward is a group or has a problem. `stewardship.list` takes `state`, `problems_only`
and `mine` (the items the caller is responsible for) as filters; its `counts` cover
every item the caller is listed, whatever the filters. `counts.nobody_to_act` is the
number of items that have a state and nobody responsible: no steward that can act and
no fallback steward that can. A document's item carries `open_marks`, the open marks on
its sections
([stale documents](../living-documents.md#the-stale-list)): null for a memory and when
the count could not be read, which the answer's `degraded` names as
`open_marks_unread`. To a writer of the namespace it also carries `open_drafts`, the
agents' drafts of the document that wait for review
([reviewing drafts](../living-documents.md#reviewing-drafts)): null for a memory, to a
viewer, and when the count could not be read (`open_drafts_unread`). A namespace that
named a reminder inbox gets a
[weekly reminder task](../../architecture/stewardship.md#reminders) while an item
waits; it also counts the namespace's document sections to recheck.

An item reads `missing` when its memory was deleted or renamed, was superseded,
rejected or left as a proposal, is a duplicate of another row, is of high sensitivity,
or is longer than 16,384 bytes; store a longer text as a document. A rename detaches the
steward, because the assignment names the key: assign the steward to the renamed key and
end the old item.

A document's item reads `missing` when the document was deleted, belongs to one user, or
its row holds no content hash; write such a document again to give it one. A document
moved to another namespace (`knowledge.move`) detaches the steward as a renamed memory
does: the assignment names the `source_uri` in the namespace it was made in.

An item whose memory or document your label scope hides
([labels](../../architecture/labels.md#reading-labelled-rows)), such as a summary a bot
derived from a namespace you cannot read, is not listed to you and is in none of the
counts, while it lives and after it is deleted or renamed. `stewardship.get` answers
`found: false`, `stewardship.assign` answers 404 as for a key nobody holds, and
`stewardship.review` answers 422 as for an item not under stewardship. Under ClickHouse
with a memory retention window set, a deleted memory's rows leave when the window
passes, and its item then reads `missing` to you. A reader of the label sees the item
as usual, except that a document stored in the namespace's derived shadow, and under the
Postgres memory authority a memory stored there, reads `missing` to a reader of its label
([stewardship](../../architecture/stewardship.md#how-a-state-is-derived)). The audit row
of an assign or a review of such an item names its key, so `audit.list` lists it only to
the readers of the label, the same way
([audit rows of labelled rows](../../architecture/labels.md#audit-rows-of-labelled-rows)).

### Recording a review

A review is three calls: list what is yours, read the content, record what you found.

```bash
loom call stewardship.list namespace=<ns> mine:=true
loom call memory.get namespace=<ns> agent=<agent> memory_key=glossary/sla
loom call stewardship.review namespace=<ns> target_kind=memory target_key=glossary/sla \
  agent=<agent> result=confirmed if_match_sha256=<content_sha256>
```

`if_match_sha256` is the `content_sha256` that `memory.get` returned with the text you
read. A memory that holds other content answers 409 `PRECONDITION_FAILED` with
`current_sha256` and records nothing: read it again and review what it says, never the
returned hash unread.

A document is reviewed the same way, with `knowledge.get` as the read:

```bash
loom call knowledge.get namespace=<ns> source_uri=handbook/refunds.md
loom call stewardship.review namespace=<ns> target_kind=document \
  target_key=handbook/refunds.md result=confirmed if_match_sha256=<content_sha256>
```

The hash covers the document's title and its extracted text, in Unicode NFKC form with
every run of spacing and line breaks counted as one space. The description, the tags and
the bytes of the original file are not part of it. So an edit to spacing or line breaks
alone keeps the review, and so does a sync that writes the same title and text again; an
edit to a word of the title or the text makes the item read `out_of_date`. The review
covers the text `knowledge.get` returned and nothing the extraction did not read: when
the answer's `coverage` names failed or lost parts, the original file holds content the
review does not cover. An answer with no `content_sha256` has nothing to send, and the
document takes no review until it is written again.

When a document's text is stored again after its review and still has the reviewed
hash, the review stays as it is and the item carries `rewritten_since_review: true`;
the **Owners & review dates** tab marks it **Text stored again since the review**, with a link to the
document. The next review clears the mark
([what sets it](../../architecture/stewardship.md#text-stored-again-since-the-review)).

`result` is one of:

| `result`               | Records                                           | Also                                         |
| ---------------------- | ------------------------------------------------- | -------------------------------------------- |
| `confirmed`            | The content is still right.                       | Attests the memory, as `memory.verify` does. |
| `correction_requested` | The content needs a correction. It holds no text. | Removes a live attestation of that content.  |
| `needs_evidence`       | The content needs a source. It holds no text.     | Removes a live attestation of that content.  |

The last column is for a memory. A document has no attestation, so its review records
the review and nothing else.

A review holds no text, so what a correction request finds wrong goes into a
[knowledge report](../knowledge.md#knowledge-reports) on the content that was read,
filed before the review:

```bash
loom call knowledge.reports.submit namespace=<ns> agent=<agent> kind=incorrect \
  target_kind=memory target_key=glossary/sla target_version=<version_text> \
  target_sha256=<content_sha256> problem="The response time is 4 hours, not 8."
loom call stewardship.review namespace=<ns> target_kind=memory target_key=glossary/sla \
  agent=<agent> result=correction_requested if_match_sha256=<content_sha256>
```

`target_version` is the `version_text` and `target_sha256` the `content_sha256` that
`memory.get` returned. A document's report names `target_doc_id`, the `doc_id` that
`knowledge.get` returned, and its `revision` as `target_version`. A memory or a document
written since the read answers 409 and files nothing: read it again, then report and
review what it says. The same words from the same reporter about the same item return
the report already filed, in the `state` it is in now: when that is `resolved` or
`dismissed`, say what is wrong now in other words to file a new one. The review does not
require a report. The dashboard's review dialog makes both calls in this order, so a
review it records as `correction_requested` has its report, and a refused report or a
closed earlier one records no review.

A review needs the writer role on the namespace and a signed-in person: sign in with
`loom login`, or mint the token with `--user-token`. A service account answers 403.
Being named the steward grants nothing, and any person who can write the namespace
reviews; the review names who did. A confirm sets `next_review_at` one interval ahead,
and the item reads `due` inside its last 14 days and `overdue` after. An edit of the
content makes the item read `out_of_date` until its new content is reviewed.
`stewardship.get` returns the item's 20 newest reviews, each with `of_current_content`.

### Verification and review

Verifying a memory and reviewing it are two acts with two records. A document is
reviewed and never verified.

|                          | `memory.verify`                                  | `stewardship.review`                                         |
| ------------------------ | ------------------------------------------------ | ------------------------------------------------------------ |
| Who                      | A writer; a service account attests as `process` | A writer who is a signed-in person                           |
| Records                  | Who attested which content                       | Who reviewed which content, and the result                   |
| Has a date that runs out | No                                               | Yes: `next_review_at`, one interval after a confirm          |
| After an edit            | `verification` reads `stale`                     | `state` reads `out_of_date`                                  |
| Repeated, unchanged      | Writes nothing                                   | Appends a review, so the date moves                          |
| Affects the other        | Records no review; a revoke undoes no review     | A confirm attests; another result removes a live attestation |

The four operations are not MCP tools of the default listings; call them by name through
`loom_op`. How the state is derived, what a review writes and what erasure removes is in
[stewardship](../../architecture/stewardship.md).

## The audit log

Every write that creates or changes memory leaves one hash-only row in `loom.audit_log`
(key, id, content hash, actor, source class, verdict; never the value, and no content
hash of a `high` row). A removal's row names its caller, which no memory row stores
([who removed a memory](#who-removed-a-memory)). Hourly checkpoints chain the log. See
[audit](../observability/audit.md).

## Labels: `governance.declassify`

A row written from reads of other namespaces is labelled with them and hidden from
readers who do not read them ([labels](../../architecture/labels.md)). A read that serves
a labelled row (`memory.get`, `memory.get_by_id`, `memory.list`, `memory.bulk_get`,
`knowledge.get`) answers its `label`: the label namespaces, whether the label holds a
person's entry, and the removals that lapsed whose namespace the reader reads, each with
why. A holder of a label namespace's declassify role removes it from the labels of
selected rows after a dry run, and reviews the labelled outputs of the namespaces it
answers for ([declassify](../../architecture/labels.md#declassify)).

## Where to use it

Where a person or a program reaches each operation of this page that is not served the same
way everywhere: the dashboard, the command line and MCP. HTTP and the five SDKs serve every
operation.

- `governance.declassify`
  ([reference](../../reference/operations/governance.md#governancedeclassify)): in the
  dashboard, Review queue → Labelled outputs → Declassify, which shows the dry run first;
  `loom compliance declassify` with `--dry-run`, then `--confirm` with the preview's hash;
  `loom call governance.declassify`. Not served over MCP: declassifying is a person's
  decision.
- `governance.labelled_list`
  ([reference](../../reference/operations/governance.md#governancelabelled_list)): in the
  dashboard, Review queue → Labelled outputs; `loom call governance.labelled_list`. Not
  served over MCP: the titles it lists go to a person.

## Limits

- **Redaction of a merged-away version is best effort** in `loom.memory`; the mirror is
  scrubbed either way.
- **History is only as complete as the mirror.** A column added to `loom.memory` must be
  added to `loom.memory_versions` and its view in the same migration.
- **A past-time read reconstructs what the mirrors hold.** Memory, shared copies,
  documents, skills, guides and a run's served items are read as recorded. The entity
  graph is read as projected today, and conversations, the code index and tracker
  observations are not reconstructed. Each answer's coverage statement says so
  ([past-time reads](./past-time-reads.md)).
- **`thread_exists=false` is not an error.**
- **A rollback does not restore hard-deleted keys** (`skipped_no_head`), and an agent's
  leaves [protected memories](./conflicts-and-refusal.md#protected-memories) as they are
  (`skipped_protected`). `truncated` says that more keys it can change remain.

## Related

- [Writing memory](./writing.md)
- [Conflicts and refusal](./conflicts-and-refusal.md)
- [Retention and erasure](./retention-and-erasure.md)
- [Audit](../observability/audit.md)
