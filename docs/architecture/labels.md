# Labels

A row written from reads of other namespaces is a row a reader of its own namespace may
not be entitled to. A label says what a reader must hold to read such a row: the
namespaces it was derived from, each under the incarnation it was read in, and the people
whose own reads it holds. This page describes the storage, the names, the read-side
guards, how a write's label is computed and how a labelled write is stored and served:
in its target's derived shadow, only to a reader who holds every namespace it came from
([storing a labelled write](#storing-a-labelled-write)). A namespace whose settings name a
[default label](#default-label) is served only to a request that reads every namespace the
label names (`server/core/label_scope.py`, `server/auth/namespace_labels.py`).

## Derived namespaces

A labelled row is stored in its target's derived shadow, `<namespace>~derived`
(`naming.shadow_of`, `is_shadow`, `target_of` in `server/core/naming.py`). Every name that
ends in `~derived` after at least one character is reserved, so the shadow of an older name
that holds a `~` is reserved too, as mirror (`acl-<24 hex>`) and code store (`crs-<24 hex>`)
names are: no request, token, grant or registration may name one
(`naming.RESERVED_REFUSED`), and the default namespace setting refuses one. The gate
refuses a request that names one with that refusal before any grant is read, and an
org-wide read or export leaves shadows out (`naming.reserved_name_sql`). An instance
export, which carries no label, refuses a namespace whose shadow holds a live memory or
document, or a deletion refusal, instead
([every rewrite carries them](#every-rewrite-carries-them)). A model endpoint treats a
shadow as restricted, whatever the directory says
(`server/llm/endpoint_posture.py`).

A shadow sorts apart from its target by its namespace, so no label column joins a sort key
and a namespace's scan never reaches its shadow's key range. Org-wide reads leave shadows
out through `naming.not_reserved_sql`.

## Columns

| Column             | Type            | Default | Meaning                                                                                                      |
| ------------------ | --------------- | ------- | ------------------------------------------------------------------------------------------------------------ |
| `input_namespaces` | `Array(String)` | `[]`    | the sorted entries a reader must hold: `<namespace>#<incarnation>`, `user:<person>` or `user:<person>/<bot>` |
| `label_set_id`     | `UInt64`        | `0`     | the id of that set of entries in `label_sets`; `0` is an unlabelled row                                      |
| `reach_removed`    | `Array(String)` | `[]`    | the removals the row carries, `<namespace>#<incarnation>:<rule>`                                             |
| `derived_from_run` | `String`        | `''`    | the run the row was derived in                                                                               |

The head tables carry all four (`label_scope.LABELLED_TABLES`): `documents`, `memory`,
`memory_records`, `conversations`, `session_briefs`, `skills`, `knowledge_reports` and
`working_memory`. A table whose rows a read takes without their head carries
`label_set_id` and `reach_removed` (`label_scope.DEPENDENT_TABLES`): `chunks`, `chunk_ivf`
(the coded copy of chunk vectors), `memory_embeddings`, `memory_chunks`,
`conversation_embeddings` and `memory_record_fields`. The version histories
`memory_versions`, `memory_record_versions` and `session_brief_revisions` carry the head
columns their views copy (`label_scope.LABELLED_HISTORY`).

A table of rows built from several rows by a worker or a sync step is listed in
`label_scope.DERIVED_TABLES` with how its rows keep their sources' labels (see
[Derived rows](#derived-rows)). Every other table the erasure census knows as holding
content is listed in `label_scope.UNLABELLED_TABLES` with the reason it needs no label:
promoted copies, the graph index copies `chunk_vectors` and `memory_vectors` (each
candidate is read again on its base row, and no shadow is indexed), the code index,
ledgers, caches and the parts of a document read through it, among others.
`tests/unit/test_label_table_census.py` fails for a content table in none of the four,
and for a labelled table whose columns `schemas/schema.sql` lacks.

`memory.promote` and `memory.move_to_team` copy no labelled row out of its namespace, which
they would store as it is. The copy would be stored in the destination itself, whose reads
check no label set, so every reader there would be served it. A removal the row carries was
judged for the readers of the row's namespace, and can be wrong for the destination from
its first read: an `everyone` removal says that every reader of the row's namespace reads
the removed one, which the readers of a public destination need not. The destination's
summary lists none of the row's removals either, so none of them would lapse there.
`label_scope.copy_widens` decides, and `refuse_labelled_copy` in
`server/memory/domain/labels.py` refuses with 422 `LABELLED_COPY_REFUSED` before anything
is written: a row stored in a shadow, one that holds a label set or entries, and one that
carries a removal, unless the copy stays in the row's own namespace, whose summary tests
its removals. A removal of the destination itself is refused too. No reader of the
destination needs it, but a row that carries it is labelled, so the destination's
`namespace.snapshot` would refuse while an upgrade is in progress (`labels_not_in_release`).
Moving a private note that carries its team's removal into that team therefore answers 422.
`memory.promote` copies into `loom.shared`, which has no label column and so keeps no
removal: it refuses every one, its own namespace's included (`refuse_labelled_copy` with no
destination namespace). `memory.copy_to`, `memory.cross_promote` and a copy rule's run copy
a labelled row: they compute a label of their own for the copy ([lapsed
removals](#lapsed-removals)).

A copy rule's candidates are the source's own rows, read in the call's label scope: a row
whose removal lapsed for the caller is no candidate, as for a missing row, so a preview
never names it. A row of the source's shadow is never one, since a rule never copies it, so
an owner's run and the worker's scheduled run, which has no caller and reads no shadow,
count the same rows toward the bound of 1,000 candidates. A run's write reads its source
again: a read that finds another row under the key than the one evaluated, such as a newer
row of the shadow at the same identity, is `refused`, reason `changed`.
`memory.move_to_team` refuses a note stored in the home's derived shadow that the caller is
served, where its read of the home alone would answer it as missing; one the caller is not
served answers as missing. A row whose only label column is `derived_from_run` is copied
with that column cleared, since no read checks it, so the destination's snapshot takes the
copy.

`knowledge.move` copies a document's row, chunks and tables with every column
(`build_document_row`, `chunks.copy_revision`), so it moves no labelled document either. A
document that holds a label set, entries or any removal refuses the whole call with 422
`LABELLED_COPY_REFUSED`, which names every such document of the call (`labelled`), before
anything moves (`_refuse_labelled` in `server/knowledge/app/move.py`). A removal of the
destination refuses too, as on a memory copy: on a document's copy it would leave the
document out of the destination's pushed and repository sets, answer its tables as missing
to a source profile's dictionaries and leave it behind in the destination's export. The
move reads only the namespace it names, never its derived shadow, so a document stored
there answers `not_found`. A moved document keeps `derived_from_run`, which no read checks.

Under the Postgres memory authority, the `row` of `memory_current` and of
`knowledge_heads` holds the fields in its `jsonb`, and `working_memory` holds them as
columns. A Postgres `knowledge_reports` head holds none: an update there leaves the
columns it does not name as they are stored.

### Every rewrite carries them

A version row is written over the row it replaces, and every builder carries the four
columns from that row: memory versions and revisions; embeddings from their memory row,
for `memory.set`, `memory.bulk_set` and a published revision alike
(`rows.search_document_row`); documents (`STICKY_COLUMNS`); chunks from the document head
they are cut from; set chunks from the memory row the write committed; record closes and
restamps, with the restamped field rows; session briefs; report versions; and the
working-memory blocks the first boot under the Postgres authority copies. A row with a new
key takes the defaults, but a document written with `moved_from` takes the label of the
document it replaces, which is in the same org and namespace. A build that knows the
columns therefore keeps a label a later build wrote through its own appends, replacements
and deletes. A working-memory write instead stores the label it computes, with its head's
added when it keeps the head's text ([working memory](#working-memory)).

The head-state hash leaves the columns out, so it reads the same on builds with and
without them. A namespace snapshot and an instance export carry a memory's entries and
removals ([Snapshots, restores and transfers](#snapshots-restores-and-transfers)). The
instance export carries no label settings: an export that selects a namespace whose
settings differ from the defaults refuses before it writes anything
(`instance_export.refuse_label_settings`), or the target would serve a namespace with a
default label to every reader.

## Label state

| Table                      | Key                                                      | Holds                                                                                                   |
| -------------------------- | -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `label_sets`               | `(org, namespace, label_set_id)`                         | a shadow's sets: the entries each set id stands for                                                     |
| `label_removals`           | `(org, namespace, removed_namespace, incarnation, rule)` | the removal entries a target's rows carry, one row each                                                 |
| `label_item_sets`          | `(org, item_set_id, mirror, source_uri)`                 | the items of each [per-item](#per-item-entries) label, one row per set and item                         |
| `namespace_incarnations`   | `(org, namespace)`                                       | each erased namespace's incarnation, `0` for a namespace never erased                                   |
| `namespace_label_settings` | `(org, namespace)`                                       | a namespace's `default_label`, the bots a working namespace works for, who may declassify, two switches |

`label_sets`, `label_removals` and `label_item_sets` have Postgres twins with the same
keys; the first boot under the Postgres memory authority copies the label sets and removal
entries ClickHouse holds into them (`label_state_boot`), a label set with the rows of the
item set it carries in the same transaction. `namespace_incarnations` and
`namespace_label_settings` hold no content. `label_item_sets` is
`ReplacingMergeTree(first_at)` and the others `ReplacingMergeTree(version)`; the
[storage layout](storage-layout.md#the-clickhouse-tables) places them.

`run_reads` holds each namespace a run's content reads served, with its incarnation, the
people the run read as or for, and each mirrored document those reads served
([per-item reads](#per-item-reads-and-attribution)): what a write of the run is to be
labelled from. It is a `MergeTree` with a Postgres twin, where the item reads have a table
of their own (`run_read_items`); its rows expire after `run_reads_retention_days`, those
under a writer identity key after seven days when that is sooner, and it holds no content
([run reads](../features/runs.md#run-reads-and-parent-runs)). Nothing is written to it
until every live replica runs its migration. The first process to find that creates the
control key `run_reads:gate_opened` (`server/core/control_state.py`), which nothing
deletes. A process started later reads it: while that process cannot read the fleet, it
refuses a bot that can write when the key is held or cannot be read, rather than serve the
bot a read that goes unrecorded.

`namespace_labels` keeps one value per org that holds every settings row, cached as the
grant cache keeps an org's groups (`grant_cache.org_value` under the kind `labels`). A
settings write moves that watermark, so every process reads the org's settings again; the
gate reads only that value. An erasure adds an incarnation row for good, so that table
grows with every name an org ever erased: `namespace_labels.facts` reads the incarnations
of the names it is asked about by key, beside the cached settings, and no cache holds them.
A read that fails, or an org with more than `namespace_labels.ROWS_MAX` settings rows,
refuses the request with 503 `label_state_unavailable` (`retry_after_s` 5): no request is
served as if no namespace had a setting. Both writes are quorum inserts
(`ch.quorum_writes`), and both reads see every write acknowledged before them
(`ch.sequential_reads`).

The label state lives in ClickHouse alone, under the Postgres memory authority too. Every
gate check that names a namespace reads it, so once `grant_cache_ttl_seconds` passes with
ClickHouse unreachable, such a check answers 503 `label_state_unavailable`, the point reads
and writes Postgres serves included. A check of the org's own rows (`-`) or of every
namespace (`*`) reads nothing ([storage authority](storage-authority.md#failure)).

## Default label

A namespace's `default_label` names the namespaces every row of it is labelled with: a
request is served the namespace only while it reads each of them too. An org admin sets it
on a namespace with `namespace.register` and on a collection with
`collection.settings_set`. `namespace.get` and the collection list answer the settings as
`label_settings` (`label_settings.settings_out`), and so do both ops when the call sends a
label field; it is null while every setting holds its default. The names of the label the
caller cannot read are counted in `default_label_hidden` and never named.

### Setting it

A change of `default_label` or `working_for` answers a dry run first and stores nothing.
Its `label_preview` counts:

- the people who hold a grant on the namespace, directly or through a group (on a
  collection, a grant on it or on a collection above it); a bot (`sa:`) or an agent
  (`agent:`) granted there is not one;
- the people and groups among them who read every namespace of the stored label and not
  every one of the new label (`persons_losing`, `groups_losing`), each by what its own
  grants reach: only a namespace added to the label takes reach away, so a change that
  adds none judges every grant holder (`persons_judged`) and reads nobody's reach. Each
  person judged for a change that adds one is a read of what they reach, so at most 200
  are (`persons_judged`): the caller first, then by role, admins first. Past them more
  people may lose reach, and each granted group is still judged whole;
- the rows the change withholds (`rows_withheld`), the estimated rows of every removal
  entry of the namespace it lapses: those of a namespace taken out of the label, and the
  `everyone` and `org_readable` ones once the change lets the public reach the namespace
  as a working one ([lapsed removals](#lapsed-removals));
- the namespace's admins among the people losing reach, at most 20 by subject, with their
  total, who lose its administration too;
- whether the caller keeps reach (`caller_keeps`): false when the caller holds a grant
  here and loses reach by the same rule, its request judged by the gate's own check
  (`namespace_labels.holds`). The change is refused unless the caller reads each
  namespace it adds, so false means the caller's reach changed during the call;
- for a change that sets `working_for` to a new, non-empty list, what its bots then read
  there in their runs for people ([working for](#working-for)): the namespace's live rows
  the caller's label scope admits, its shadow's included, whatever read scope serves them
  (`working_for_rows`: memory rows, typed records and current documents), those the named
  bots did not write under their own names, every typed record included since a record
  keeps no writer (`working_for_rows_not_by_named_bots`), and the people whose own live
  consent lets one of the bots read as them (an org admin's group consent is not counted)
  and who are not among the grant holders above under the name they consented with
  (`working_for_delegators_without_grant`). The four reads run at once and read no person's
  grants. The consent read stops at 5,000 people, past which
  `working_for_delegators_capped` is true and the count is a lower bound. The three counts
  are null for any other change.

The call has one `preview_sha256` (`settings_preview.sha256`): a call that also changes
the attribution opt-out lists answers one value for both, and the confirm sends it back.
The label part hashes the change with the namespace's grants, its stored label and the
removal entries that would lapse (`widening.decision_hash`), never the counts. A confirm
whose hash no longer matches is refused 409 `PRECONDITION_FAILED` with reason
`preview_changed`, and nothing is stored; a call without the hash answers the dry run
again.

Each refusal comes before any count or write:

- 503 `OVERLOADED` with reason `rollout_incomplete` until every live build reads label
  settings (`label_scope.LABEL_READER_MIGRATION`);
- 403 `AUTH_INSUFFICIENT` unless an org admin changes `default_label` or `working_for`,
  after the namespace's own admin check or the collection's gate;
- 503 `BACKEND_UNAVAILABLE` with reason `label_reach_unread` (`retry_after_s` 5) when a
  grant that decides whether the caller reads a namespace the label adds could not be
  read;
- 422 `VALIDATION_FAILED`:

| Reason                             | When                                                                                                                                                                   |
| ---------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `label_namespace_unreadable`       | The label names the namespace itself, a reserved name, or a namespace the caller cannot read, in the same words whether it exists or not; only a name added is checked |
| `working_for_needs_default_label`  | `working_for` names a bot while the label is empty                                                                                                                     |
| `working_for_unknown_bot`          | A bot added is not an active bot of the org                                                                                                                            |
| `declassify_group_collection_only` | `declassify_role` names a group on a namespace that is not a collection                                                                                                |
| `declassify_group_without_grant`   | The group holds no grant on the collection                                                                                                                             |

A change that sets `working_for` to a new, non-empty list reads its counts and the bots'
consents in the dry run and again at the confirm. When one of those reads fails, both
answer a retryable 503 as any read does: `BACKEND_UNAVAILABLE` for a store that could not
be read (for the consents, `Loom could not read the consent now; retry`), `OVERLOADED`
for one too busy to answer. The confirm then stores nothing.

A confirmed change of any label setting is written through the governance journal
(`loom.namespace_label_settings`) and audited as `namespace.label_settings`, with the
fields it changed, before and after, the counts and the preview hash. It is the last
write under the namespace's account lock; document rules named in the same call are
stored after it, once it succeeds. A label write that fails fails the call with the rest
of what the lock covers stored, a new namespace's admin grant and the opt-out list's
audit row included, and the list's rewrite started once the lock is released. The call
sent again stores the label settings, after a new dry run when it also changed the
opt-out list: a new namespace's dry run hashes the admin grant the call stores, which the
retry reads back. MCP refuses every label field at field level with `OP_NOT_ON_MCP`, a
dry run's too: the dashboard's Governance tab and `loom namespace set` carry them.

### Reading a labelled namespace

The gate's last step, `namespace_labels.filter_reach` at the end of
`authz._check_authorized_claims`, admits a namespace with a default label only when the
request holds every namespace the label names: its caller reads each by its own reach
(`authz.claims_reach`), and under a narrowed audience the audience reads it too
(`authz.audience_withholds`). The default labels of those namespaces are not applied in
turn, so a cycle refuses nobody. The caller's own check of each runs once per request
(`namespace_labels.reads_memo`); the audience is asked at every check, since the gate can
check a namespace before it binds the request's audience. A check whose grant could not be
read holds nothing and marks the answer as the server's; a namespace the caller does not
read refuses the label whatever else could not be read.

- A caller who does not read one is refused in the words of a namespace that does not
  exist.
- A caller who reads them all while its audience does not is refused as an audience cut
  (`LabelWithheld`), and the namespace is noted as withheld with reason
  `labelled_namespace`. The coverage of `memory.search`, `knowledge.search`, the search
  fan-out and the context pack counts those namespaces under `withheld.labelled_namespace`
  (`reach.withheld_counts`), apart from the rows a read counts under `withheld.label`, so
  a namespace and its rows never add up to one number; a namespace the audience alone
  cuts is not counted, and only marks the legs partly searched.

Every request form passes through the step: `check_authorized`, `row_reach`,
`row_in_scope` and the cached gate. The op gate's fallbacks, an agent's own namespace, an
owner completing a registration and a repository member's write, never admit a namespace
the step refuses: the caller's own check can refuse before the step runs, so the op gate
takes it again before any fallback (`member_writes.authorize_op`). Every list of names a
read takes without asking the gate for each one leaves out each labelled namespace the
request does not hold (`namespace_labels.hidden_names`): the collections a request reads
(`sharing.readable`), so a member's namespaces, its `all_mine` fan-out and
`collection.list` too; the names an org-wide read leaves out
(`context.org_wide_read_hidden`, and `org_wide_read_shows` for one name), which
`erasure.export` and the audit log's list of the erasure rows under `-` share; an org
admin's org-wide view (`org_view.org_wide_view`), a speaker erasure's included;
`namespace.list`, `admin.users` and the unread sources an erasure's status names
(`context.listing_hidden_from`); `namespace.list_mine`, a member's own grant or request
included; and `namespace.browse`, before its page's `LIMIT`. Each one the gate would
refuse at the label step alone is noted as withheld with reason `labelled_namespace`.
`namespace.join`, which the gate does not check, answers such a namespace in the words of
one that does not exist, to a member too, as `namespace.list_mine` does not list it.
Where only a check whose grant could not be read stands in the way
(`namespace_labels.admits` answers None), the join and an org admin's erasure that names
the namespace answer the gate's retryable 403 instead, never the answer for a missing
name. Each of these reads the org's label state and is refused 503 when it cannot be
read, never answered as if no namespace had a label. Where `namespace_labels.admits`
admits a labelled namespace, the stored answer of the join or of an org admin's erasure
records the caller's read, at viewer, of each namespace the label names; an erasure of a
namespace that is not a collection records the namespace itself instead where it is
restricted or its label names a labelled namespace. A repeat of its key by a caller who
stopped reading a recorded namespace has the call run ([security](security.md)). A label
set that names a labelled namespace is held only with that namespace's label
(`_admission`). With auth off every namespace is read, so the step admits each one and
reads no label state.

A fork is stored as a plain row of its destination and carries no label, and a moved
document keeps its own label, which never names the namespace it leaves. So nothing is
forked or moved out of a namespace with a default label into another one
(`namespace_labels.refuse_labelled_source`): `procedure.fork`, `skill.fork` and
`knowledge.move` refuse such a source with 422 `VALIDATION_FAILED`, reason
`source_labelled`. A copy computes its own label, which carries the source's default label
([lapsed removals](#lapsed-removals)): `memory.copy_to`, `memory.cross_promote` and a copy
rule copy out of such a namespace, and a copy rule from one stands as any other
([copy rules](copy-rules.md#the-owners-standing)). One that stays in the namespace stays
behind its label and is made. With auth off nothing is refused.

`authz.claims_reach` does not take the label step. The step asks it of the request's
caller for each namespace a label names; `namespace_labels._gate_reads` asks it of a
lapsed removal entry's namespace and then applies the label step itself; a copy rule asks
it of its owner's kept claims ([copy rules](copy-rules.md#the-owners-standing)). An org
admin's erasure takes the label step: its org-wide view admits a namespace only where
`namespace_labels.admits` does (`handlers._refuse_hidden_namespace`), and a speaker
erasure's own check refuses one whose default label the admin does not hold
([security](security.md)).

A namespace taken out of the label leaves the removal entries its rows carry in place.
They lapse at read (`label_scope.lapsed`), so a reader who does not read the removed
namespace now is no longer served those rows ([reading labelled
rows](#reading-labelled-rows)).

## Working for

`working_for` names the registered bots a working namespace works for: such a namespace is
read, for those bots, as the namespaces its default label names ([writer
rules](#writer-rules)), so it needs a label. An org admin sets it with the same dry run
and hash as the label.

### A bot's runs for people

In a run a bot makes for a person, by the person's delegation token or acting for the
person strictly ([delegation](delegation.md)), the gate admits the bot's working
namespace at the bot's own role, never above writer, whatever the person or the audience
holds there (`working.working_admits`, the first step of
`authz._check_authorized_claims`):

- The namespace is the bot's workspace, not the person's: a person reads it through the
  bot without a grant there, and a bot writes there what it works on for many people. The
  person's grants and the audience's decide everything else the run reads.
- The label step still runs after it, so the namespace's default label must be read by the
  person within the consent and the bot's roles, and by the audience, or the namespace
  answers as missing (or is withheld for the label, when only the audience lacks it): a
  delegation token reaches a label namespace only when the person approved it. Its
  labelled rows need every namespace their label names, read by the person and the
  audience ([reading labelled rows](#reading-labelled-rows)).
- Writer is the cap: a run that administered the namespace could change its default label
  and lift the label step.
- A restricted namespace, a repository, a shadow and a personal collection are never
  working namespaces, since their gates need a grant or a join the bot's role does not
  stand in for. On a collection the bot's own live grant there caps its role.
- A person's own token, another bot, a trusted caller acting for a person by attribution,
  and a check by `authz.claims_reach` (a copy rule owner's kept claims, the label step's
  read of each namespace a label names, a lapsed removal entry's namespace in
  `namespace_labels._gate_reads`) never take the rule: a person's own read of a working
  namespace they hold no grant on answers as missing.

The same runs list the namespace among those they read (`context.resolve_my_namespaces`),
a strict run whose token claims `*` included, through the same gate, so the audience step
never cuts it there and the label step still may; `namespace.browse` reports the rule's
role there as `my_role`. A call of such a run that names no namespace may land there
(`caller_home.default_and_readable`); a namespace of the consent the run may write comes
first. That default, and the namespaces an MCP `loom_search` that names none is addressed
among, are read under the token's own reach (`reach.token_bound`), since the transport
resolves both before the call binds its own. The rule reads `working_for` on each request
from the org's cached settings above, as the rest of the gate does, so a check sends no
statement for them, and it reads whether the namespace is a repository once per request. A
bot taken out of `working_for` loses the rule once a process reads the settings again. A
delegation token carries the bot's role in a claim only the rule reads (`ns_working`,
[delegation](delegation.md#reach)), so the token admits nothing there once the rule stops.

## Declassify role

`declassify_role` names who may declassify the namespace's labelled rows: `admin`, its
admins (the default), or, on a collection only, `group:<id>`, a group granted on it.
With `declassify_review` on, the labelled rows written there are listed for review by
them. A namespace admin sets these two and `label_person_writes` ([person
entries](#person-entries)) without a dry run. The governance journal reads a group as
widening and `admin` as restrictive.

## Reading labelled rows

A read of a labelled or dependent table takes its whole namespace condition from
`label_scope`: `where` (ClickHouse), `where_pg` (Postgres), or `admits` for a row a keyed
read already fetched (`admits_row` and `kept_rows` under the request's scope of the
namespace it read). An org-wide read asks `context.resolve_org_scope(labelled=True)`,
which holds the same condition in place of its namespace term, and `key`, the filter over
the names alone for a statement that holds no label column.

The condition starts from the namespaces the gate authorized for the request. A removal
entry lapses once its rule no longer holds (`label_scope.lapsed`): the target's default
label left the removed namespace, the namespace is no longer granted to the public or to
everyone in the org, the target became reachable by the public, or the namespace was
erased since the entry was written. A caller holds a lapsed entry only when the gate
admits it to the removed namespace now at the incarnation the entry names, decided as
`authz.row_reach` decides it without the working rule (`namespace_labels._gate_reads`) and
with nothing noted as withheld, since the read does not leave that namespace out. For each
target with lapsed entries the caller does not hold, the condition adds
`NOT hasAny(reach_removed, [...])`; with none, it is the plain filter (`namespace = ...`
for one namespace, `namespace IN [...]` for several, every name but the reserved ones for
an org-wide read), so a read in an org with no removal entry tests no label column, except
a count kept for every reader (below), and a read that selects the label columns only to
test them selects none (`LabelScope.reads_labels`). A read of whole rows selects them
as it selects every other column: a namespace snapshot selects them so that
`snapshot_fields` refuses a row that carries one, which its payload cannot hold; the
report queue reads every column of a report but its search reference; and a keyed read
selects the row it then judges with `admits`. One read selects a label column to decide
what it derives: the rows a hypothesis's status is derived from (`reads.kind_heads`,
`kind_heads_for_write`) carry their `reach_removed`, since whether an experiment counts
for a row compares the entries both carry (`record_kinds.assesses`), so the status is the
same whoever reads it.

`namespace_labels.request_scope`, the loader boot installs, computes this once per request
and set of namespaces from one cached read per org of `label_removals` (the grant cache
kind `label_removals`). Where entries of those namespaces lapsed, it reads their label
state and the grants to everyone once for every target together, and asks the gate once
per removed namespace. A read that fails, or one that finds more than `label_removals_max`
entries, fails closed: the condition becomes `empty(reach_removed)`, hiding every row that
carries any entry. It then leaves rows of every namespace out, and with no entry to count a
document search still reads each graph, asking for its usual candidates, with the condition
on the keyed read: a page it leaves short is read once more at the candidate ceiling, then
ranked by the namespace's scan and named `permission` (`filtered` under a request filter),
and a namespace read through its clusters is scanned, named `filtered`, until the entries
can be read again. A failed read is logged once until a read succeeds, and tried again a
watermark poll interval later rather than on every request. A request with no caller (a
worker, auth off) has no reader to hide a row from and reads the plain filter; so does a
process with no loader, such as the CLI. A serving replica reports not ready until the
loader is installed.

The condition applies after version resolution: in the `WHERE` of a `FINAL` read, beside the
fact leg's head test (`fact_sql.head_test_sql`), at the outer level of an `argMax` read, or
on the rows a keyed read returns. `chunks` is append-only and filtered on its liveness
predicate, so its condition goes in the `WHERE`. `chunk_terms` and `chunk_vectors` hold no
label columns. When the condition leaves rows of the request's namespaces out, the postings
ranking takes it through a key set of `chunks` before it ranks. A namespace whose graph may
serve the request counts the rows of `chunks` the removals it does not hold leave
(`vector_index_read.plan`), and weighs them as a filter ([a search through the
index](clickhouse.md#a-search-through-the-index)): under
`vector_filter_postfilter_min_share` of the rows the graph counted, or when the count
fails, the namespace is ranked by its scan and named `permission`; otherwise its graph is
read with the condition on the keyed read, a short page is read once more at the candidate
ceiling, and a page still short falls back to the scan as `permission`. `permission`
tells the reader that rows of a namespace it reads are hidden from it, and so that they
are a large share of the namespace or of the rows nearest its query; it never says which
rows or how many. A graph read the removals alone widen asks for as many candidates as a
filtered one, but `applied` never names its cut at the ceiling, where it names a filtered
read's: a cut that appears only when a row is hidden would tell a reader of one namespace
that at least one of its rows is hidden from it, which is finer than `permission`. The
server's debug log keeps the cut. A namespace read through its clusters is scanned
whenever the condition leaves its rows out, since the probed clusters are the query's
nearest whatever the reader may see in them, and is named `filtered`, the reason a
withheld copy takes. The status of an index plans without the reader's removals
and names neither. Every other candidate is re-read on `chunks` under the condition, and so
is each chunk a page of a search parked: one hidden since the first call counts as
`changed_since_page`. A keyed read of a document head applies `admits` to the row it
returns, and a read of heads without text (`documents.revision_heads`, `admitted_heads`,
`document_reads.document_heads`) leaves out a head the condition hides, so a hidden document
answers as missing, at every time, and none of its drafts is served or counted. A count or
list of open drafts judges each draft against every head, and leaves out the drafts at an
address whose newest row the condition hides. An org-wide read never serves a shadow row; a
member reads a labelled row by naming its namespace. A result kept for later requests, such
as a repository's document listing, is kept and served only while the request reads the
plain filter (`LabelScope.plain`), so one reader's rows never serve another. A count kept
once per namespace for all its readers, such as the document sets of a catalogue card,
counts only rows that carry no entry, with `empty(reach_removed)` in every org, one with
no removal entry too: an entry can lapse while the count is kept, and the count would then
hold a row that a reader who does not hold the entry is not served. A write that rewrites
rows it already holds, or that refuses or scrubs by rows a plain read found, reads every
row, so each rewrite carries the row's label columns and no refusal is skipped; so do a
write's draft limits and its check that a row every reader of the namespace reads cites
no one user's document.

Stewardship names no target whose head the condition hides, a memory's or a document's,
while it lives and after it is deleted, as long as a row of it is left, since a tombstone
carries the label of the row it replaced: its list leaves the item out of its items and
counts, its other ops answer as for a key with no item, and the audit row of an assign or
a review by a reader of the label carries it ([audit rows](#audit-rows-of-labelled-rows),
[stewardship](stewardship.md#how-a-state-is-derived)). It judges a document, as a memory,
by its rows under the namespace and its shadow, live ones first (`documents.label_split`),
so a document a labelled write stored in the shadow stays hidden though its tombstone under
the namespace carries no label. The heads without text above judge a head under the name
they read and serve a live head only when its own row is admitted. The reads of an
address's drafts and past versions judge it the same way, since what they serve are its
rows under the namespace: `drafts.get_reads` and `drafts._lives` (a document's drafts),
`past_time` (a point read with a time field) and `code_drafts`.

A keyed or by-id memory read without a time field takes the condition the same way.
`get_by_key` and `get_by_id` name the namespaces alone (`key_sql`) in the `PREWHERE` and
the whole condition in the `WHERE` after `FINAL`; a fetch by exact `(memory_id, version)`
after a locate names the namespaces alone, since the located versions already passed the
condition. A read that resolves versions with `argMax` tests the condition in its
`HAVING`, and selects the newest version's label columns under their own names only while
the condition reads them (`LabelScope.reads_labels`), so a scope with nothing to leave out
renders no label column. A statement kept as text marks those label columns
`/*newest_label*/` (`/*newest_label:newest*/` for a group's row with the greatest
`newest`), and a select list whose outer level tests the condition marks the row's own
label columns `/*label_columns*/`; `label_scope.fill` renders both along with the
condition's own places (below).

A history, and the version chain `memory.backlinks` lists, reads each version under the
condition, so a hidden version is absent from it; a decision record's history does too,
and the decision extractors, which continue a record, read every version
(`held_decision_record_history`). A read at another time (`as_of` or `known_as_of`, as
`memory.get`, `memory.get_by_id` and `memory.list` take them) reads the version history
(`server.memory.store.past_time`) under the condition too, as the list below describes.

A Postgres head read puts `where_pg` beside its other terms, the search reads of the heads
(`live_versions`, `chunk_heads`, `parent_heads`, `duplicate_status`, `usage_rows`)
included; a read that loads heads by id or by key and filters them in Python
(`heads_by_ids`, the conflict check's peer heads) applies `admits` to each head.
`live_heads` judges the heads of the namespaces it is given under their scope: in the
`WHERE` of the Postgres heads, and with `admits` after ClickHouse resolves each key's head
in the namespaces `key_sql` names. Read for every namespace, as an id's holders are, it
leaves out every shadow's head, since an org-wide read serves no shadow row. It reads the
other heads' label columns and judges each by its own namespace's scope only while the
request's org-wide scope leaves rows out; otherwise that one scope keeps them all, so a
caller with nothing to leave out in its org sends no label column and loads no other
scope.

The conflict check, the dedupe reads and the pinned-peer statement take the condition
too, so a write is judged only against the rows its caller may read, and a hidden row
reads as absent to the request; a dedupe read of the rows a search pooled, or of the ids
they name, scopes each namespace by its target. A `memory.bulk_set` entry folds into a
keeper of its bytes only when the caller may read the keeper's newest version
(`bulk_set._bulk_identity_dupes`, and `admits` on the Postgres keepers' heads), and only
into a row of the batch's own namespace, where the entry is reinforced. A write by key that
first lists the key's live rows (`memory.update`, `memory.amend`,
`memory.apply_everywhere`) lists them under the condition, as its read by id does, so a
hidden row makes no key ambiguous. `memory.conflicts` and `memory.proposals` name no
conflicting peer the caller may not read, not even by its id, under any read scope
(`conflicts.ids_in_scope`), and `memory.conflicts` says that one was left out
(`conflict_with_hidden`); `memory.dedup_list` names no canonical the caller may not read.

A write that goes above a key's head, or whose refusals guard live data, reads the head
with `get_by_key_for_write`, which leaves no row out. `memory.bulk_set` lands above a head
its caller cannot read under either authority: the new version keeps the head's memory_id
and label columns. Such a head restates no value in a batch entry, so its lock refuses
every value, the head's own included, and its pin every entry that does not pin. A refusal
over it names none of its lock's reason, locker or expiry, nor its author or kind. Its
pin's refusal, and the 423 of a lock that lets a value through, name the head's id, which
the write that lands above the head answers too; a lock that refuses every value lets no
write land, so its 423 names no id. `memory.set` reads the key's versions under both names
and is guarded by the version its caller is served alone
([one current version per key](#one-current-version-per-key)): a version it is not served
meets no lock, pin or `if_match_sha256`, and the write lands above it as a new row. The
read of the pinned row that holds
a write's key under any agent or session (`conflict_candidates.pinned_key_holders`) leaves
no row out either: one the caller may not read refuses the write, its own text included,
and its refusal names no id, since no write lands above that row.

The chunks of a long value carry the new version's label columns, and the set's check
that the key's head still serves them reads every row. A redaction refuses the live
version and honours a lock whatever its caller may read, and its 423 over a hidden head
names no lock details; a consolidation never writes its summary over a live row it did not
merge. A write reads the ids it holds and rewrites with `heads_by_ids_for_write`: so do
a proposal's accept, which reads the peers its `conflict_with` names
(`capture_review.peer_heads`), the restatement probe of the rows a write retired, and a
decision review's status, edge and projection writes. An accept therefore lands
`conflicted` beside a live peer, and supersedes or flags it, whoever decides; the
proposals listing counts such a peer in `replaces_total` and `flagged_total` and names
only those its caller may read. A keep decides the retirement of the rows it replaces
that its caller may read; one its caller may not read was never shown, so it is retired
only when its standing does not outrank the kept row, and otherwise stays live and is
flagged for review.

A hypothesis's status is the namespace's, so its recompute reads every row at its keys and
at its experiments' keys (`kind_heads_for_write`), and the status a write sets does not
depend on what its caller may read. An experiment counts for a hypothesis row only when it
carries no removal entry the row does not (`record_kinds.assesses`), so every reader of the
row can read the experiment its status names, and the write answers only the status of
rows its caller may read.

A memory search computes the scope of each namespace it reads once
(`retrieval.label.labelled`, held as `SearchQuery.label`), and every leg renders that one
scope: `search_sql.names_sql` where the leg resolves versions, `search_sql.names_key_sql`
in a `PREWHERE` and in a statement that serves no row of its own: a key set (the parent
keys a date join reads, key match's pre-check) or an idf count. A leg given a query whose
scope was never loaded raises while the loader is installed, so a caller that skips
`labelled` fails instead of reading the plain filter; a leg given a scope loaded for
another namespace raises too. The chunk leg's first stage reads `memory_chunks` without
`FINAL` and carries the condition; its second stage re-reads each candidate under `FINAL`
with it, so a chunk whose newest version is hidden is not served. A chunk whose parent
memory the condition hides is left out with the parent. The query-spelling roll-up counts
every row of a namespace, so a search reads it only while its scope leaves no row of the
namespace out (`LabelScope.narrows`); otherwise it counts the rows it may read.

The agent list skips `FINAL` while the condition names the namespaces alone, which every
version of a row matches alike; once it reads a label column (`LabelScope.reads_labels`)
it merges versions first. A cache of a read's answer keys on the scope beside the read's
arguments (`LabelScope.cache_key`): a grant change moves the scope and leaves the rows and
their namespace version as they were, so one reader's `memory.list` counts, query
spellings or code search directories are never served to another. The conflicts review
counts are the exception: they key on the caller's credential and principal set
(`context.principal_of`), not on the label scope (`LabelScope.cache_key`), so a grant
change shows in them after at most `LOOM_MEMORY_CONFLICTS_COUNT_TTL_S`. The mentor's read
of an agent (`mentor._agent_read`) runs bound to no caller, so the scope of its caller,
for the token's audience claim or, without one, the audience its request reads for, is
resolved first and handed to its statements. The read keys on that scope's
`cache_key`, every plain scope as one key, and a scope that cannot be resolved, or
rests on removals, label sets or a grant that could not be read, counts no labelled
row rather than reading the plain filter. A stored `memory.ask` answer (a
precedent) keys on what the ask's search may read of each namespace it reads, that
namespace's scope read alone as the search legs read it: the namespaces it reads beside the
addressed one while every reader of each reads the same rows (`LabelScope.plain`), else
each scope whole. An answer whose window holds a row of a namespace the key does not read,
or a labelled row those scopes leave out, is not stored. Its evidence names a labelled row
by the shadow it is stored in, read again under its target's scope, so it never shares an
identity with the target's row of the same key. A search document carries its memory row's
label set and removals, which the search legs test on the document. Each leg also reads the
namespace its row is in, which the hit keeps off the wire beside the target its
reply names (`search_types.stored_namespace`). Every later read of the row by its key (the
guidance and review heads, the date window, the Postgres authority's check) reads a labelled
row in its shadow, and only for the hits the legs' condition admitted. A `bodies="source"`
passage, named by the row's shadow, is read under the label scope of the shadow's target
(`payload._source_passages`), which admits only the label sets the request holds there. A
parked page is served to whoever sends its handle, so its next read tests each row against
the label condition of the caller reading it (`guidance._label_denied`): a fact or anchor
row on its head, read in the namespace it is stored in, and a chunk, record or observation
row on the label columns its leg read with it. A row of a shadow that neither test can reach
is left out, and the page counts a row the condition leaves out with the rows it withholds,
not with the stale ones. `memory.ask`'s own lookups (identifiers, completions, a mention
window, the bridge read) read the namespace and label columns with each row, and the
observation, interval, record and chunk legs note each row they serve with its label
columns. The model's window can hold a row the answer's `results` leave out, and every
synthesis prompt names the ranked rows the window leaves out by count, dates and key, so the
ask notes each row of its settled window and each ranked row the window leaves out for the
run's record, with the label columns its leg read or, without them, its namespace's fallback
(`read_receipts.note_window`). A parked page runs no leg, so it notes each record or
observation row it serves, and each chunk with no parent memory: the receipt names no row of
either. The hit's read receipt and the run's record name the shadow, so a write made after
the search takes the row's label.

`label_scope.terms` gives a read both forms of one scope: the whole condition for the
rows it serves and the names alone for the tables beside them that hold no label column
(ledgers, projections, parses, the graph tables), and for a read before version
resolution. A statement kept as a constant marks the places instead: `/*label*/` for the
whole condition and `/*key*/` for the names alone (`/*label:m*/` over the alias `m`).
`label_scope.fill` renders a scope the read already holds into those places, and
`label_scope.filled` computes the request's scope first.

A statement that only names keys or ids, which the read then fetches again under the whole
condition, reads the names alone, and so does a guard that withholds: the `high` and
redaction checks and an edge's support check read every version of the rows a read names,
a hidden one too, since a guard that skipped a hidden version would serve what it
withholds. `reads.rows_at_keys` takes its scope as an argument: a read that serves passes
the request's, and a write passes the plain filter of the namespace it rewrites
(`label_scope.every_row`).

The other labelled tables follow the same placement:

- `conversations` is append-only, so a turn's condition applies to each row. A turn the
  condition hides reads as deleted in a session's numbering, so a window and a hit's ref
  number the same turns. The saved-state projection (`conversation_states`) and the
  presence checks that only decide which source serves a session read the names alone.
  `conversation_embeddings` takes the condition after `FINAL`. Compaction summarizes only
  the turns the condition admits: the summary row carries no label, so a hidden turn stays
  live and verbatim.
- A record query takes the condition on each record after `FINAL`, and reads its field
  rows by the names alone. A query at a past record bound applies it to the version at
  the bound, so a hidden one is absent, and a record history to each version. About a
  world time it applies to the record that applied, once it is chosen, so a hidden record
  hides its key instead of bringing back the record it superseded. The decision reads
  serve a record's writer's row beside it (`kind_records.writer_heads`) only when the
  condition admits the row, so a record whose writer's row is hidden reads as headless,
  as one whose row is gone. A record write reads that row whatever its label
  (`held_writer_heads`).
- A Postgres record head holds no label column. Its record is a typed copy of its
  writer's memory row at the key, so the head reads that serve (`pg_records.kind_heads`,
  `writer_records`, `heads_of_pairs`) leave out a head whose writer's `memory_current`
  head carries an entry the request does not hold. A write reads every head
  (`live_writer_head`).
- The session brief listing takes each brief's newest version, then the condition on it;
  a get, a delete and a close read a hidden brief as missing. A save reads the newest
  version whatever the caller may see (`held_current`), so it continues the revision
  count and carries the label columns. A revision row is a version of its brief, so a get
  by revision, the revision count, the branches a brief names and the listing's branch
  filter take the whole condition on each revision: a hidden revision is not served,
  counted or named by its branch. The last delete is found by the names alone, so even a
  hidden delete ends the revisions before it.
- The skill reads that serve read a skill's acts by the names alone and, before they fold
  them, leave out every act of a skill one act of which the condition hides, so such a
  skill reads as missing: leaving out only a hidden delete or a hidden newest publish
  would let an older version serve. The read of each skill's last acts, which reads a few
  acts of each skill, leaves out in its statement each skill that holds a hidden act,
  whichever act that is. A save, a decision and a delete read every act
  (`held_namespace_acts`, `held_skill_acts`), since a skill's next act number counts them
  all.
- The ClickHouse report reads that serve take the condition after `FINAL`. `latest` is
  shared with the writes and reads every report; `report_refs.served_report` applies
  `admits` to the one report a get serves. A Postgres report head holds no label column,
  so there is nothing to test there.
- A working-memory get reads the block's newest row under each name, which the writes
  share, and serves the one the scope admits ([working memory](#working-memory)); a render
  and the scratchpad reads take the condition after `FINAL`. The Postgres blocks hold the
  label columns as columns of their own: a get applies `admits` to the rows it reads, and
  a render and the scratchpad reads take the condition over the columns
  (`label_scope.pg_namespaces` with no `row`) and keep one row per block before the limit.
- A read at a past record time, the change feed and the upstream reads judge the version
  that decides by its own label columns, so a hidden version reads as absent where it
  decides, one withheld for its unstated start too. A hidden delete below a readable head
  answers as the delete it is, with no value: neither brings back the version before it. A
  hidden head drops its key: the past-time reads and the history read each key's head
  under the whole condition, so a key whose head is hidden answers as one that never
  existed at every bound, a bound where a readable older version decides included, and the
  history serves none of its versions. A read at a bound reads a key's versions by the
  names alone, with their label columns, and judges the version at the bound
  (`app.past_time.judge`); a holder's version at the bound is judged where it is resolved,
  so another identity's version answers. The change feed judges the two versions a change
  compares and counts only the versions the condition admits. The upstream ladder ends a
  key's list above its first hidden version, which then reads as cut, and selects and
  judges the label columns only while the condition reads them. Under the Postgres
  authority the heads the ladder is checked against are read by the names alone and judged
  by their label fields (`upstream_reads.pg_head_versions`): an identity whose head is
  hidden reads as cut with no version, never as lagging, even while the history holds only
  an older, readable version. A statement that only names keys or versions, or reads a
  fact of a key's whole history (its newest version, whether any version is `high`), reads
  the names alone, and the text of a version is read again under the whole condition.
- A Postgres document head (`knowledge_heads`) serves text only through a keyed read that
  applies `admits` to the head it fetched (`section_slice`) or that pairs it with the
  `documents` rows the caller then filters. The head lists, revisions, hashes and serving
  states hold no content, and the source-mirror reads rewrite the heads they hold.
- A namespace snapshot, the evidence export and the run manifest read only the rows the
  condition admits: an export holds what its caller may read. The analytics export is an
  operator's command with no caller to hide a row from: it counts each namespace's live
  memories and holds no content.

`tests/unit/test_label_scope_reads.py` fails for a function that reads a labelled or
dependent table without the condition and is not listed in its `LABEL_SCOPE_EXEMPT` with a
reason, for a converted read that keeps a namespace term of its own, and for a function
that takes `label_scope.every_row` without its reason in `PLAIN_SCOPE` or builds a
`LabelScope` by hand.

### Lapsed removals

A grant or setting change hides rows in place: no row is rewritten, moved or embedded
again. The lapse rule reads the org's primitives (`namespace_labels.primitives`): each
namespace's incarnation and default label, the working namespaces, the collection tree,
the collections granted to everyone and to the public, the org-readable code namespaces,
and the repositories whose audience grants name the public, with each branch that takes
the readers of one. Each comes from its own cache and moves with its own watermark, so
every replica applies a change within `acl_watermark_poll_seconds`, or
`grant_cache_ttl_seconds` where no watermark is written. A collection is granted to
everyone when it or an ancestor holds the grant (`label_scope.target_grants`), walked up
the tree as the gate walks it (`collection_tree.lineage`), while a public grant reaches
only the collection it names. The audience grants are read only when a name the rule asks
about is code, and grants that cannot be read refuse 503 rather than decide a removal. A
labelled write reads the same facts to decide its removals
(`namespace_labels.target_grants`) but no incarnation, which its label takes from its
evidence, so it adds no statement to the cached reads. An entry lapses when:

| Change                                                                           | Entries that lapse                                                               |
| -------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| `everyone` revoked on a collection, or on one above it                           | `everyone` entries of it and of each one below it that holds no grant of its own |
| a collection moved out from under a parent granted to everyone                   | its `everyone` entries                                                           |
| `public` revoked on a collection                                                 | its `public` entries                                                             |
| `public` dropped from a repository's audience grants                             | its `public` entries, and those of each branch that takes its readers            |
| a code namespace no longer org-readable                                          | its `org_readable` entries                                                       |
| `public` granted on the target, or added to its repository's audience grants     | the target's `everyone` and `org_readable` entries                               |
| `public` granted on every namespace of a working target's default label          | the target's `everyone` and `org_readable` entries                               |
| the target's default label narrowed                                              | its `default_label` entries for the names it left out                            |
| the target made a working namespace whose whole default label the public reaches | the target's `everyone` and `org_readable` entries                               |
| the removed namespace erased                                                     | every entry of the earlier incarnation                                           |

The same rule over the primitives before and after a change (`label_scope.with_change`,
`newly_lapsed`) names the entries the change would lapse. A dry run reads it
(`namespace_labels.lapse_preview`): `grants.revoke` with `dry_run` for `everyone` or
`public`, the dry run of a grant to `public`, whose confirm hashes the entries
(`lapse_entries`), the default label's dry run, and `code.repo.set_access`'s dry run of
a change that adds or drops `public` in a repository's audience grants, over the
repository and each branch that takes its readers. A preview reads the summary entries
that name the namespaces the change reaches, or those of the targets it changes, at most
`ENTRIES_READ_MAX` (100,000) or one more than `label_removals_max`, the larger. A read
that meets the bound logs the org and refuses 503 rather than undercount; only an org
past `label_removals_max`, whose rows with an entry every read already hides, meets it.
The preview lists each target with the rows its newly lapsed entries hold by estimate.
The estimate is the summary's, over the target and its derived shadow, so it can count
shadow rows the caller cannot read; an entry no count has estimated yet adds nothing, and
its target is listed as not counted (`counted: false`), its rows a lower bound. A target
is listed only when it holds rows, or entries not yet counted, and the caller reads it
(`authz.row_reach` answers yes): a target the caller does not read, or whose reach cannot
be verified, leaves no name, count or absence in the reply, and one whose reach cannot be
verified marks the answer as the server's. The gate is asked about 16 targets at a time,
in order, and none of its checks is kept for a repeat of the call. The
list is cut at `LAPSE_PREVIEW_TARGETS_MAX` (200) after that filter, and the gate is asked
about no batch past the one that lists the 201st target. The default label's dry run
applies both settings it changes, the default label and `working_for`, before it counts.

A copy carries no label column as stored: it computes its own from what the source row
passes on (`labels.label_for_copy`), so a removal the source carries, lapsed or not, stays
in the copy's label or in its removals. A copy is labelled as its writer's write into the
destination citing the source row, under the writer's rules and the destination's facts
as its `memory.set` reads them: the caller's for `memory.copy_to` and
`memory.cross_promote`, and for a copy rule's copy its owner's, the person on whose
standing the rule runs. The evidence is the source namespace's entries, its default
label's, every entry of the row's label and the holder of every removal it carries. A
person's own reach stands in for what it reads where the destination does not label
people's writes, so a person's copy there, a copy rule's among them, leaves the source
namespace itself out; every other copy, a bot's among them, names it. A copy whose label
holds a person's entry is that person's row, filed under the person as any such write is.
A labelled copy is stored in the destination's shadow after its label set and removal
entries are written, and supersedes the key's live version under the other name. Before
anything is written, a copy a caller asks for is refused where a live version of its key
at its identity, under either name, is locked (423 `LOCKED`) or pinned (409
`PINNED_CONFLICT`), naming nothing of one the caller is not served, and where a pinned row
of another identity in the destination holds the key, as the caller's `memory.set` is; a
copy rule's run writes over no live version but its own copy. A copy whose label cannot
be stored is refused with the label rule's reason (`label_too_wide`,
`derived_from_mirror`), the copy rule's refused item for a run. A copy whose writer has
no principal behind it, a caller with none bound to the request or a rule whose owner
names no subject, is labelled as a bot's, which names the source.

### The removal summary

`label_removals` holds, per entry, `est_rows`, a planning estimate of the head rows that
carry it, and `cleared`, set once a verifying count found no row carrying it, an earlier
version of a head included: `memory.history` and the `as_of` and `known_as_of` reads
serve those versions under the same predicate. A head's chunks, embeddings and fields go
with it, so the estimate counts them, and the earlier versions and derived rows that
carry the entry, only for an entry no head carries. Neither decides a read: the predicate
applies every lapsed entry, cleared or not. A dry run reports the estimates.

The `label_upkeep` worker keeps the estimates. Each pass reads, per org, the entries due
a count, the oldest count first and at most `RECOUNT_ENTRIES_PER_PASS` (500): those no
count has estimated yet, those last counted a day ago or more, cleared ones included, and
those a count cleared within `RECHECK_SECONDS` (900, three passes). For each target one
statement counts the rows of the target and its shadow that carry each entry, head rows
apart from dependent and derived ones, with `FINAL` on a `ReplacingMergeTree` table and
`max_execution_time` 120 (`COUNT_SECONDS`) for the whole count. It reads every table
whose rows carry `reach_removed` (`label_sets.CARRYING_TABLES`, which `loom reconcile`
reads too) but the link ends, which `item_links` counts. Memory heads, document heads,
working-memory blocks and thread heads are counted in Postgres under its memory
authority, where reads find them. A target is started only with room left in the pass for
its count and its daily read. Each counted entry is written back whole by a waited
insert: cleared with no row, live with its count otherwise. A cleared entry rows carry
again is re-opened, and once a day per target the entries its rows carry and the summary
lacks are added with their counts; each is counted in `loom.labels.summary_repaired`. An
added entry moves the org's removal watermark, as a write's new entry does, since no
process holds it yet; a pass's clears move it once per org, after its last target of the
org, since a clear decides no read, unless an added entry's move already followed them. A
process writes no summary entry for a row that carries an entry its summary holds live, so
a row written while a count ran is not counted and its write does not re-open the entry.
Once every process reads the clear, a write that carries the entry re-opens it; a row
written before that lands within a write's time, and the rechecks within `RECHECK_SECONDS`
find it and re-open the entry. A recheck that finds no row writes nothing, so a write's
re-open stands; a cleared entry is written again at its daily count. A count that fails or
times out, or a read of what a target's rows carry that meets `CARRIED_MAX` (10,000)
entries, leaves the target's entries as they were, and an org whose due entries cannot be
read is left for the next pass; the pass goes on with the next target or org. Before it
writes, the recount asks the erasure ledger for an erasure unfinished since it read the
entries that may reach the target, and leaves such a target as it was: the erasure deletes
its entries, and the write would bring them back. A target left as it was rests for an
hour in the worker's process: the due read leaves its entries out, so they take no other
entry's place and no pass time. A pass starts at the org the last one did not finish (the
pass's resume cursor), so an org whose counts outlast a pass keeps no later org from its
count. The recount moves `counted_at` at every count it writes, so an erasure replay does
not date the summary's writes by it: each entry is written with the rows that carry it,
which date the write. `label_upkeep.rebuild_target` recounts every entry of one target and
every one its rows carry; a read at its bound, the summary's or the rows', refuses rather
than recount a part.

## Computing a write's label

`memory.set`, `memory.pin`, `knowledge.upsert` and the working-memory writes compute each
write's label once, in the op's wire handler, before any lock or retry
(`server/memory/app/labels.py`, with the pure rules in `server/memory/domain/labels.py`);
`memory.bulk_set`, `memory.import` and `knowledge.bulk_add` compute one per entry ([each
entry of a bulk write](#each-entry-of-a-bulk-write)), and an ingest op one per item it
stores ([ingest writes](#ingest-writes)). Internal callers of the same write paths compute
none. Which ops, workers and statements store content, and how each labels it, is held by
the [derivation census](#derivation-census).

### Writer rules

A write follows the bot rules or the person rules, by the kind of credential its token is
(`labels.writer_of`). Every token the server mints names its kind in the `ck` claim
(`principals.CREDENTIAL_KINDS`); `tests/unit/test_credential_kind_claims.py` fails for a
mint, delegation or hand-built delegation in `server/` that names none. A token without the
claim, or with a kind this build does not know, is read from its other claims.

| Kind              | Rules  | Token                                                                          |
| ----------------- | ------ | ------------------------------------------------------------------------------ |
| `registered_bot`  | bot    | a registered bot's own token, and a delegation token a bot holds for a person  |
| `agent`           | bot    | an agent's token from agent sign-up                                            |
| `service_account` | bot    | a service account's token from the dashboard or the admin API                  |
| `minted`          | bot    | a token `loom mint-token` mints without `--user-token`                         |
| `workload`        | bot    | an agent's token exchanged under a workload trust                              |
| `person`          | person | a person's sign-in, and a token minted with `--user-token`                     |
| `personal_agent`  | person | a personal token that reads as its creator                                     |
| `public_client`   | person | a public client's delegation token: it acts for the person who signed in to it |

A trusted caller acting for a person (`X-Loom-On-Behalf-Of`) follows the bot rules,
whatever its token names; an assistant answer's token names its asker's kind.

The label is gathered from:

- for a bot, the reads of the request's run and the runs it continues, when the run is in
  the bot's family; when that record holds no read, the reads of the bot's token run for
  the write's delegator and audience. When the run did record reads, the namespaces only
  the token run read are left out of the label and named in the audit row
  (`token_run_excluded`, counted as `loom.write.token_run_excluded`);
- for a person, the same run reads only in a target whose label settings turn on
  `label_person_writes`, which a namespace admin sets with `namespace.register`
  (`loom namespace set <ns> label_person_writes=true --apply`) and a collection's admin
  with `collection.settings_set` or the Governance tab of its settings dialog: the
  write-label path reads it by the target's name, a collection's as a namespace's;
  elsewhere the person's own reach stands in for them, and nothing of the run is looked
  up. In such a target a run that lost reads, continues one or cites one in
  `derived_from_run` refuses the write 503 `derivation_pending` until the person writes
  from a new run that neither continues nor cites such a run, and a personal agent's write
  that names no run of its own and sends no `derived_from_run`, `derived_from` or `labels`
  is refused 422 `derivation_required` with `setting: label_person_writes`, on every op;
- the run the write cites in `derived_from_run`, once the writer may cite it: a run of its
  own family, or of a bot that names the writer its companion writer, begun within
  `LOOM_RUN_READS_RETENTION_DAYS`. That bot's run must hold a read, in it or a run it
  continues. The writer's own run that read nothing adds nothing: with no other evidence,
  the write is stored as content from outside Loom. Any other run is refused 422
  `derivation_unknown`, with one body for every case;
- each `derived_from` item the writer reads (`memory:<namespace>/<key>` or
  `knowledge:<namespace>/<source_uri>` on the memory writes, a source document on
  `knowledge.upsert`): its namespace, the namespaces that namespace's default label names,
  and the entries and removals of the item's own label. An item the writer may not read
  adds what a missing one does: nothing. An item named twice is read once, the items of
  one namespace are read together, by their namespace and label columns alone, and
  `knowledge.upsert` refuses a list longer than `knowledge_derived_from_max` before reading
  any of it. A document is read at its live head, whatever revision the write names:
  documents keep no label per revision, so the head's is the one label Loom holds for the
  address, and a deleted source, which `knowledge.get` no longer serves, adds nothing. An
  address left out only because what its namespace withholds could not be read refuses
  the write, as an item that cannot be read does;
- the namespaces `labels` names, with those their default labels name when the writer
  reads the namespace. One it does not read adds only itself, and no removal drops it, so
  neither a refusal nor the width says what its settings or grants hold. `labels: []`
  declares content from outside Loom.

Before any of it is read, `@me` in `labels` or `derived_from` is read as the writer's
personal collection, as the write paths read it, and refused 422 `label_alias` from a
writer that has none. A shadow name is refused 422 `label_shadow`, and a `derived_from`
item whose namespace starts with `user:`, the prefix of a person's label entry, 422
`label_person`. In a bot's `labels`, such a name declares a person entry
([person entries](#person-entries)); a person's label carries none, so in the `labels` of
a writer under the person rules it is refused 422 `label_person` too, never dropped.

A bot registered with `--declares-derivation` may send `derived_from_complete: true` with
`derived_from` or `labels`: its label is then built from those alone, and the namespaces
its runs read beyond them are named in the audit row (`excluded_reads`, counted as
`loom.write.derivation_declared_complete`). The flag is read from the bot's token, or from
the bot's row for a delegation or acting-for token. From any other writer it is refused 422
`declares_derivation_required` before any record is read.

### Person entries

A bot's read for one person (the audience `user:<P>`) answers that person alone, so a
write it derives from carries the person's entry in the bot's form, `user:<p>/<bot>` (the
person lower-cased, the bot's run family after the slash): from the write's own audience,
from the audiences of its run's reads, and from the person entries of the rows it read.
A companion writer that cites such a run carries the plain `user:<p>`, as does a write from
a row that carries another bot's form. A person's write carries none: what a person reads
is theirs to share. A write whose label names more than one person is refused 422
`label_too_wide` with `cause: persons`; a person entry is never removed, and counts as one
namespace towards the width.

A write that carries a person entry is that person's row: the write stores the person as
its `user_id`, spelled as the account stores its login handle, whether or not its address
is verified, so a user erasure under that handle reaches it. A write that names another
concrete user, compared in any case, is refused 422 `person_entry_user`; an address is
read as the login handle the directory ties it to. A person entry a bot's write declares
in `labels` names the person as a reader is matched: lower-cased, with an address read as
the login handle the directory ties it to, so the row is served to that person.

A working namespace (its `working_for` names the bot, and it has a default label) is read,
for that bot, as the namespaces its default label names in place of itself: in the run's
record of a reply, and in a `derived_from` item read from it.

The removals then drop what every reader of the target reaches anyway, each kept as a
removal entry (`<entry>:<rule>`): the target itself, a person's own personal collection,
the target's default label (`default_label`), what the public reaches (`public`), and,
when the public does not reach the target, what everyone in the org reaches (`everyone`,
or `org_readable` for org-readable code).

The first refusal that applies answers, 422 `VALIDATION_FAILED` with its `reason` and the
`namespaces` it names, at most 64 of them, its message counting the rest:

| Reason                | When                                                                                                                                                                                                                                                                                     |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `derived_from_mirror` | The label would name an access mirror, whose items each have their own readers                                                                                                                                                                                                           |
| `label_too_wide`      | More than `LOOM_WRITE_LABEL_MAX_NAMESPACES` (16) namespaces remain after the removals, or in the union with the version a write revises (`cause: width`), a run's record holds more reads than one label reads (`reads`), or the label names more than one person (`persons`, `limit` 1) |
| `derivation_required` | A bot's write declares nothing and its runs recorded no read, or declares `labels: []` after reading other namespaces, which the body names; a personal agent's undeclared write into a target that labels people's writes (`setting: label_person_writes`)                              |

A bot's write that declares nothing and read nothing is refused on every op, stable or
not, and stores nothing; every stored write a label was computed for answers
`label_checked: true`. Each such refusal of a write is counted
(`loom.write.derivation_missing{op, outcome}`, outcome `refused`); a dry run's is not, as
it would store nothing. The call's ledger row names the writer rule and kind that refused
it. Every stable op that labels what it stores is at contract 2, the contract
that refuses such a write ([stable contracts](../reference/operations.md#stable-contracts)).
A record, label state, grant or item that cannot be read refuses the write 503
`BACKEND_UNAVAILABLE` with reason `derivation_pending`, retryable after 5 seconds. A
person's run that lost reads, or that continues or cites a run that did, refuses it with
the same reason, but only a new run that neither continues nor cites such a run passes
it: it sends no `Retry-After` and is classed `configuration`, so no SDK resends it.

For a bot, the label reads one statement for each level of its run's chain and one for its
token run, without incomplete markers, and the run's begin row, which names its family,
once per process (`run_reads.family_of_run`, kept five minutes). A write that cites a run
(`derived_from_run`) reads that run's begin row the same way and, when another bot began
it, that bot's row, never from a cache (`run_reads.companion_of`). A person's write into a
target that labels people's writes also reads its run's incomplete markers
(`run_reads.marked_reads`), since a run that lost reads refuses it. The heads of the items
of each namespace the write cites are read together, eight namespaces at a time, as
decision statements. The incarnations of the namespaces `labels` declares and of the cited
items' namespaces are read in one statement, and one more only when a default label names a
namespace outside them. The target's default label, whether it labels people's writes, and
the grants to everyone in the org come from the org's cached values.

A write whose label is empty is stored in its target, with the label's removals in
`reach_removed`. The audit row of a stored write (`memory.set`'s receipt, and one
`knowledge.upsert` row per stored upsert) carries the writer rule and kind,
`label_checked`, the declaration (`external` for content from outside Loom, `complete` for
one built from its declarations alone) and the cited run, with `token_run_excluded`,
`excluded_reads`, a public client's bot (`act`) and the `derived_from` references the
write sent (`@me` read as the namespace) when there are any, never content. `loom doctor
--rollback-to` reads the
writer rule of these rows, those of the bulk ops and of source uploads included, to find
the bots that wrote.

### Each entry of a bulk write

`memory.bulk_set`, `memory.import` and `knowledge.bulk_add` take `derived_from`,
`derived_from_run`, `labels` and `derived_from_complete` on each entry, and compute every
entry's label before anything is written (`bulk_labels.write_labelled`,
`writes.handle_knowledge_bulk_add_op`). The run evidence is read once per call: inside
`labels.one_call`, the request run's record, the token run's, a cited run's, each
`derived_from` item and whether the target labels people's writes are each read once (a
cited run's record once per call, refused 422 `derivation_unknown` or not), and each entry
adds the items it cites and its declarations. Each entry's label also keeps the
label of the version it replaces when the writer is served that version: a memory key's
versions under the target and its shadow are read for every key at once
(`labels.key_pairs`), a document's for every address at once
(`source_claims.served_documents`), each with its version and label columns alone.
`LOOM_WRITE_LABEL_MAX_NAMESPACES` bounds each entry's label. There is no call-level
declaration: each entry sends its own.

- **Refused alone.** An entry whose label a write of it alone would refuse is answered
  with that refusal's reason and is not written; the other entries are. `memory.bulk_set`
  answers it as the entry's `conflict_verdict` with `version: 0` and the refusal's text
  in `next`, `memory.import` as a `refused` result with the reason and that text in
  `message`, and `knowledge.bulk_add` as a `refused` outcome with the code, reason and
  message. Over MCP that text and message, and those of a refused write alone (below),
  are the refusal's MCP text. A record or label state that cannot be read refuses the
  whole call 503 `derivation_pending` before any entry is written.
- **Written apart.** In `memory.bulk_set` and `memory.import`, an entry whose label names
  no namespace and drops none, over a key with no version in the shadow and none hidden
  from the writer, is written with the rest by the batch path, which reads a key's
  versions with no label scope. In `knowledge.bulk_add` the label alone decides, so such
  an entry is written by the batch path whatever its address holds under the shadow. A
  document there stays live beside the one written, and a reader admitted to both is
  served the newer. Any other entry, and every entry of its key, is written alone, as a
  single write stores a labelled one: its label stored first, then the row in the
  target's shadow (or the target, for a label that only drops namespaces), over the one
  current version of its key, with the same checks. The batch path has no shadow, so this
  keeps one way of storing a labelled row.
  The entries of one key are written one after another in request order, and four keys
  at once (`labels.ALONE_AT_ONCE`), once the batch has stored its entries: an entry's
  checks see what the batch stored and what the call's writes alone of other keys stored
  before it, in no fixed order across keys. Each such entry costs a single write, so a
  call writes the first 200 of them, and answers each one past them, and every later
  entry of its key, `labelled_entries_over_limit` on its own result, which another call
  writes.
  The bound is the most sets the Python SDK coalesces into one `memory.bulk_set`, so no
  coalesced burst meets it, and `memory.import` takes no more entries than that. A memory
  entry written alone stores no extraction-only field (`topics`, `concepts`, `derived`,
  `question_topic`, `temporal_anchor`, `temporal_confidence`), and runs neither of the
  call's `contextualize` and value-update detection (`detect_updates`, or
  `LOOM_MEMORY_EXTRACT_VALUE_UPDATES` when the call leaves it unset): its result's `next`
  names each field it sent and each option the batch would have run. It is answered as
  the batch answers an entry: a merge with `version: 0` and no `memory_id`, a dry run
  with a version above 0, a dry run over a pinned key or a pinned peer as the refusal of
  the write (below), and a merge on a call that reinforces nothing (`memory.import`)
  reinforces no row.
- **Its write refused.** A 4xx of an entry's write alone is answered on the entry: a code
  the batch answers per entry as the batch answers it, listed where the batch lists it
  (`skipped_pinned`, `rejected_pinned`, `skipped_protected`, `skipped_locked`,
  `skipped_blacklisted`, `skipped_checks_required`, `skipped_review_required`), any other
  on `memory.bulk_set` as `write_refused` with the code in `next`, on `memory.import` as a
  `refused` result with reason `write_refused` and the code in `message`, and on
  `knowledge.bulk_add` as a `refused` outcome with its code and message. An entry body the
  single write rejects answers the same way, naming the field. A stored entry is listed as
  the batch lists its verdict (`proposed`, `merged`, `duplicates`, `conflicted`,
  `retyped`), the list then in request order, each key placed by its first entry in the
  request; `knowledge.bulk_add` lists every `skipped_checks_required` entry in request
  order. A 5xx fails the call once the batch and every other key's writes alone have
  ended, the later entries of its key unwritten; a retry with the same entries restates
  them.
- **Answered.** Each result carries `label_checked` and `input_namespaces`, empty where
  the entry stored no row, and each op answers `labels_applied`, how many entries sent
  `labels` and had their label computed from them (an entry then refused for its write or
  past the bound included; on `memory.import`, the first entry of each text alone, and on
  its dry run too), which `APPLIED_FIELDS` names as the proof of each entry's `labels`,
  `derived_from_run` and `derived_from_complete`, and of a memory entry's `derived_from`:
  a server a release behind drops them unnamed and answers none. `knowledge.bulk_add`'s
  `sources_linked`, `replaces_linked` and `unchanged` count the entries written alone too.
- **Audited.** An entry written alone leaves the audit row its single write leaves, under
  the call's op (`memory.bulk_set`, `memory.import`, `knowledge.bulk_add`).
  `memory.bulk_set`'s one row for the batch (`memory.import`'s batch is written through
  it) names the call's writer rule and kind and a public client's bot, the token run's
  `token_run_excluded` once when every stored entry has the same, and, by key, the other
  label fields of each stored entry whose label it declared or that cites a run or items
  (`labels.bulk_audit_fields`). `knowledge.bulk_add`'s batch leaves one row too, with
  the addresses and revisions of the documents it stored or held as drafts and the same
  label fields by address.
- **Coalesced sets.** The Python SDK sends a burst of `memory.set` calls as one
  `memory.bulk_set`. A coalesced set whose entry wrote nothing under a verdict the SDK
  neither raises nor answers from the row (a refusal for its label, `write_refused`,
  `labelled_entries_over_limit`) goes out again as a `memory.set` of its own, in order,
  and its caller gets that answer. A Python SDK a release behind reads such a row as a
  write that changed nothing, with no error, so a bot whose sets may be refused for their
  label or by their write alone needs this release's SDK, or `coalesce_sets=False`, to
  see those refusals.
- **Undeclared.** A bot's entry that declares nothing after its runs read nothing is
  refused `derivation_required` on its own result, as a `memory.set` is: `memory.bulk_set`
  answers it in `conflict_verdict`, `knowledge.bulk_add` as outcome `refused`.

An import's re-run compares each key with the version the writer is served under the
target and its shadow, so an entry an earlier run stored apart is left as it is, and no
entry is skipped against a version the writer may not read.

### Ingest writes

An op marked `ingest` stores content an upstream carries in:
`knowledge.source.worker.put` and `knowledge.source.worker.put_batch` store a source's
copies. An item that sends `labels` or `derived_from_run` is labelled from them, as any
write is; one that sends neither declares an implicit `labels: []`
(`Declared.implicit_empty`). The implicit declaration
stands only when neither the request run nor the token run recorded a read; otherwise
those reads label the item. When it stands, the label's declaration is `implicit`, which
`loom.write.label_declared_empty{declaration="implicit"}` counts once the copy is stored.
An upload is labelled only where its copy is about to be written, so one answered
`unchanged` or `over_cap` reads no run record, and one whose write is then refused
(`over_budget`, a required suite) counts no declaration and stores no removal entry: its
label's are stored once the write is judged and prepared. Whether a mirror's upload stores
a copy depends on the copy the mirror holds, so its count is private work, which the
mirror's scope keeps from every public metric to the end of the request. The token run's
record is read for each copy written, never kept across uploads: a read recorded between
two uploads labels the later one. A put of an original that asks for its bytes computes
the label first, so a declaration the put would refuse is refused before the upload. An
audio or video original's copy is written by its transcription job, with no request to
label from: the put that queues the job computes the label and the job holds it
(`LabelSet.to_json`), and its write stores that label, its entries first, and counts and
audits it as a put's stored copy.

A table or push source whose card says `derived` (`loom.knowledge_source_cards.derived`,
set with `derived` on `knowledge.source.worker_assign` or `--derived true` in the CLI)
carries content built from Loom reads: its items take no implicit declaration, and one
that sends neither `labels` nor `derived_from_run` is refused 422 `VALIDATION_FAILED`,
reason `derivation_required`, `cause: derived_source` (`labels.source_entry_declaration`,
given the flag `source_push_turns.source_derived` reads once per put or put_batch); the
turn goes on. A copy is labelled from its upload alone, never
unioned with the copy it replaces, since it holds the upstream's text. A copy is stored,
listed, counted and retired in the source's home alone, so a copy whose label names a
namespace is refused: 422 `label_too_wide` with `cause: source_copy` and `limit: 0` on a
namespace source, and on a mirror, whose copies are read through their own access lists,
422 `derived_from_mirror` for a label that names or drops a namespace. Each copy a put
stores leaves one audit row with the label's fields, the implicit declaration's
included, and the sha256 of the copy's address, never the address. A `put_batch` call
leaves one audit row for the call: the source, the number of copies it stored, the
writer rule, and, by the sha256 of each address, the label fields of each of the first
200 stored copies whose label is not computed from the writer's reads alone
(`labels.bulk_audit_fields`).

## Derivation census

`tests/unit/test_label_derivation_census.py` holds every path content takes into a
labelled or dependent table (`label_scope.LABELLED_TABLES`, `DEPENDENT_TABLES`) to an
account of its label:

- **Statements.** Each function under `server/` that inserts into such a table is listed
  with what labels its rows: one op, one worker, a rewrite or copy that carries the label
  columns of the rows it replaces, or a table's one insert that stores the label columns
  its callers computed. A statement is a `.insert(<table>, ...)` call or an
  `INSERT INTO <table>` literal, its table read from a string, a module's constant or one
  imported from another server module (`tests/unit/_insert_sites.py`, which the chunk
  insert census shares). A client insert whose table is passed in a variable is listed in
  `_insert_sites.UNRESOLVED` with the tables it may write, and an unlisted one fails.
- **Ops.** An op that writes and may take content is marked `stores_content` (it computes
  a label per write or per entry, takes `labels` and answers `label_checked`) or `ingest`
  (it takes `labels`), or is listed with why: it stores no row of such a table, it
  rewrites or tombstones rows it read with their label columns, or it stores content
  without a computed label yet. An op may take content when its input has a field a tag
  or name rule calls content (`content_fields`), a string field no rule classifies
  (`unclassified`: input models need not classify their fields, so a text field under any
  other name counts), or when a hook sends it session text (`session_content`). An op
  that takes no content and stores rows built from rows it read (a copy, a merge, a
  promotion) is listed in `DERIVES` with whether its rows carry their sources' labels or
  are stored unlabelled; no check finds such an op, so the list is kept by review. An op
  sets at most one mark, and every marked op has an integration case
  (`tests/integration/label_store_cases.py`). An ingest op that names a source declares
  each item through `labels.source_entry_declaration`. The copies (`memory.copy_to`,
  `memory.cross_promote`, `memory.copy_rule.run`) take no content and write a row read
  from another namespace: they are listed in `DERIVES` as carrying the labels of the row
  they copy (`labels.label_for_copy`), a source's
  [default label](#reading-a-labelled-namespace) included.
- **Workers.** Each row of the worker registry has one row in
  `server/workers/derivation_census.py`: it writes no content row (`no_content`), carries
  the label columns of what it rewrites (`carries`), reads no shadow so writes no
  content a label names (`skips_shadow`), labels what it derives with the union of its
  inputs' (`union`), stores what an upstream carries in under the implicit declaration
  (`ingest`), or stores content with no label computed yet, as the op it replays does
  (`unlabelled`). A `skips_shadow` worker also leaves out a row of the namespace that
  carries removals (`reach_removed`), since what it writes carries none
  ([Derived rows](#derived-rows)).

A new op, worker or insert fails the census until it is classified.

## Derived rows

A worker that builds rows from other rows never reads a labelled row, a derived row carries
the removals of the rows it was built from, and the rows a sync step derives from an item
carry its head's label:

- A pass picks namespaces from settings that no derived shadow holds, since no op names a
  shadow, and its input rows go through `labels.derive_from` before any model call or
  text read. That drops every shadow row and every row with a label set and counts them
  in `loom.labels.derivation_skipped{worker}`. Until every live build runs
  `label_scope.DERIVED_LABEL_MIGRATION` it drops a row that carries removals too: an older
  build's rewrite of the derived row would drop them.
- No row with a label or removals feeds the entity graph, since no graph read applies
  them: the entity extractor drops such a row at every build and its candidate read leaves
  it out, and a `memory.set`, `memory.bulk_set` or revision of one states no relation and
  projects no entity or edge (`graph_holders.derives_graph`). A build that does not run
  migration 420 projects entities and edges from a row that carries removals, and the
  graph keeps them, so the graph is withheld as below.
- A row derived from heads, in `entity_summaries`, `entity_communities` or
  `conversation_threads` (and its Postgres twin), is written with `label_set_id = 0` and
  the sorted union of its sources' removals (`labels.removals_of`). The conversation
  titler titles a thread from its plain turns and stores their removals on the thread. An
  item's links, a board listing's among them, facets and derivation record (`item_links`,
  `document_facets`, `item_derivations`) copy the owner document head's label columns, its
  set id included, tombstones too, so a shadow owner's rows carry its set id;
  `item_link_ends` takes them through its view, and a source removal's facet tombstone
  takes them from the item's record, since the item-keyed facet copy holds none. An owner
  whose head took other label columns since its record was written writes its links and
  facet values again, and a board listing writes again a member link whose owner's label
  columns changed. These seven tables are the `carries_removals` tables.
- Until every live build runs `label_scope.DERIVED_LABEL_MIGRATION`, an owner document that
  is a shadow row or carries a label set or removals derives no link, facet or record: the
  rows its source wrote are tombstoned and its record reads `pending`, so the sync's
  catch-up derives it once the release is everywhere. Each such owner counts in
  `loom.labels.derivation_skipped{worker="item_links"}`. While the fleet cannot be read,
  a wave that holds such an owner refuses with `rollout_incomplete` before it writes, and
  a board listing that holds one waits `pending`: a build that copies label columns may
  have written the rows a held-back owner would lose.
- A `resolves_source` table (`session_summaries`, `derived_facts`, the entity graph
  tables, `decision_sources`, the code and document link tables, `address_aliases`,
  `link_audit_labels`) holds no label column: a read serves its rows only to a reader of
  the source rows they came from. A session summary is served only while each source head
  is admitted under the reader's scope. A worker that derives from summaries (the
  reflection distiller, the period digest) takes only a summary whose every source is a
  plain row with no removals. The entity graph of a namespace comes from rows of the
  namespace itself, never of its shadow, so a reader whose scope leaves out none of those
  rows reads every source of the graph, and the graph is withheld from any other reader,
  as below.
- A worker that writes `loom.memory` rows through a memory op (the profile fold, the
  structured profile) leaves out a row that carries removals, since the op stores none of
  them.

Reads of a `carries_removals` table take the label condition, as reads of a labelled table
do. A thread title or an entity summary whose removals hide it from the reader is not
served. No graph read tests a removal, and the graph keeps the entities, names and edges
a build that does not run migration 420 projected from rows that carry removals, so a
namespace's graph is withheld whole from a reader for whom any removal of the namespace
lapsed or whose removals could not be read (`graph_support.withheld`). Such a reader is
served no relation, neighbour, walk or path (`facts.*`), no hub or ranked entity
(`memory.outline`, `namespace.summary`), no memory by a shared entity
(`memory.backlinks`), no community, outline community or community id, and no graph-mode
expansion, relation match or entity boost of a search. Its entity identity answers each
name as written, with no alias, and `entity.decide` answers 503 `identity_unavailable`.

### Adding a derived table

A table of rows a worker or a sync step builds from several rows registers in
`label_scope.DERIVED_TABLES` with its rule. A `carries_removals` table is created with
`label_set_id UInt64 DEFAULT 0` and `reach_removed Array(String) DEFAULT []`, its writers
set them as above, and every read of it takes the label condition
(`tests/unit/test_label_scope_reads.py`). A `resolves_source` table holds no label column,
and its reads resolve their source rows' labels. `tests/unit/test_derived_tables.py`
holds each registered table to its rule.

## Snapshots, restores and transfers

A namespace snapshot reads the namespace and its derived shadow under the caller's label
condition, so it holds the labelled rows its caller may read; a shadow that holds no label
set the caller reads is not read. Each memory row carries its `input_namespaces` and
`reach_removed`; the set id is computed again on restore, and the cited run is left out.
Until every live build runs `label_scope.DERIVED_LABEL_MIGRATION`, a snapshot that would
hold a memory with a label, a removal or a cited run (`derived_from_run`), under either
memory authority, refuses with 409 `PRECONDITION_FAILED` (`reason:
"labels_not_in_release"`) and exports nothing, as the snapshot of a build that does not
run migration 420 does: such a build ignores the label fields, and would restore the row
into the target without its label.

`namespace.restore` stores a row with entries in the target's shadow under the set id of
its entries, and a plain row in the target. Before any row, it stores each label set under
the shadow and each removal entry in the target's summary (`labels.record_write`): a
removal entry the summary lacks would hide the row from no reader. A labelled row waits
for every live build to store labelled rows, and a removal for every build to apply them
(503 `rollout_incomplete`). Once the rows are in, the live version of each restored key
under the other name (the shadow for a row restored into the target, the target for one
restored into the shadow) is tombstoned (`snapshot_rows.supersede_other_names`), so the
key has one current version. A restored row keeps the payload's label: the restore adds
no entry of what its caller read, and writes no incarnation. The payload of a build that
does not run migration 420 has no label fields, and its rows restore plain. Such a build
ignores the label fields and restores every row into the target unlabelled. So a snapshot
holds labelled rows only once every live build runs the migration, and one taken since is
restored only by a build that runs it, after a rollback too: no check sees a payload its
client keeps ([upgrades](../operations/upgrades.md#rolling-back-below-the-label-releases)).

`loom instance export` exports the memories of each namespace and of its shadow, and in
its `labels` section each namespace their entries and removals name, with its incarnation
at the export. It leaves behind a document that carries removals
(`documents_with_removals` in the manifest), since a document lands through
`knowledge.upsert`, which stores none, and a document of a derived shadow
(`documents_labelled`). It carries the deletion refusals of each namespace but not of its
shadow, where `memory.delete` or an erasure records the refusal of a labelled memory's
value, which keeps that value from being written there again. So when the shadow of a
namespace whose content the export carries holds such a refusal, the export refuses
before it writes anything and names each such namespace
(`instance_export.refuse_shadow_refusals`, which reads the Postgres table under the
Postgres memory authority). On import an entry or a removal that names a namespace the plan
lands, at the exported incarnation, names that landing at the destination's incarnation
of it (`labels.remap_entries`), and the label sets and removal entries are stored before
the rows. A row with an entry or removal of an earlier incarnation, one erased since, is
held by no reader of the source and is left out (`memories_of_erased_labels`). An entry
naming a namespace the plan does not land keeps its name. The plan refuses it while the
destination org has a namespace of that name or the plan lands one; otherwise the import
gives the name a fresh incarnation first, so no namespace made under it later reads
those rows. A key the destination holds under the landing or its shadow is not imported
again, so it keeps one current version. The plan refuses a labelled row until every live
build stores labelled rows, and one with removals until every build applies them. A merge
stores a memory through `memory.bulk_set`, which labels only the import's own writes, so
the plan refuses a merge of a row that carries a label or removals: land the namespace as
a created one. A person entry (`user:<p>`, or a bot's form `user:<p>/<bot>`) names the
destination user the plan maps the person to, and keeps the bot's form only where the plan
maps the bot too; a row whose label names a person the plan drops or never planned is left
behind (`memories_of_dropped_users`), as that person's own rows are.

Neither carries a row whose label carries [per-item entries](#per-item-entries): a payload
and a bundle carry a label as its entries alone, and the restore or import would serve the
row by them. A snapshot reads its rows under `per_item_ceiling(Rows.NONE)`, and
`loom instance export` leaves behind every shadow row whose label set it did not read,
before the rows, as one that carries no items (`memories_with_items` in the manifest).

## Storing a labelled write

A write whose label names a namespace is stored in its target's shadow
(`labels.store_namespace`), with the label in its row: `input_namespaces` (the entries),
`label_set_id`, `reach_removed` and `derived_from_run` (`labels.label_columns`). The row's
search document and chunks carry `label_set_id` and `reach_removed`. Before the row,
`labels.record_write` stores what a reader needs to decide on it: the label set under the
shadow in `label_sets`, and each removal entry the target's summary lacks, or holds
cleared, in `label_removals`. Both are waited inserts (quorum, never buffered), or
Postgres rows under its memory authority. A set is inserted only when the shadow does not
hold it live: a sequentially consistent read checks first, and under Postgres the insert
reports whether it stored a row. A process remembers for an hour each set it stored or
found live, and each entry it stored while its copy of the summary holds it live, and
checks or writes none of them again in that time; an entry's estimate is never lowered. A
set or an entry made live again keeps what its row held but `removed` or `cleared`: when
it was first stored or counted, and by whom, under either authority. A
label set stored or made live again moves the org's `label_sets` watermark, and a removal
entry stored, made live again, or found live where this process's summary lacked it moves
the `label_removals` watermark, so every process reads the sets and the summary again.
Both inserts run to their end: when either fails the write is refused 503
`derivation_pending` and nothing of it is stored, and a set or an entry stored beside the
other's failure still moves its watermark, since the retry finds it live and stores
nothing. A set whose own insert failed moves it too, since the insert may have landed
before its answer was lost; an entry whose row was not stored only adds a predicate. A
write stores them once it is judged, right before its row: a `memory.set` or `memory.pin`
after its review, quota, precondition, blacklist and conflict check, a `knowledge.upsert`
once the write is judged and prepared, so a write refused by then leaves none. A write only
its commit refuses (a required suite, a deleted value) leaves them: a set no row carries
serves nothing, and an entry only adds a predicate.

Everything else the write decides runs on the target: its key lock, blacklist, conflict
check, dedupe, policies and checks. The conflict check and dedupe weigh a write against
the rows of its own readers (`label_scope.beside_write`): an unlabelled write against the
target's rows alone, and a labelled one against those and the shadow rows of its own label
set, so no write folds into, duplicates or is refused by a row some of its readers cannot
see. Under Postgres a labelled write's verdict is reached at the generations of both the
target and the shadow, and its commit judges both, so what either committed since is
checked as commits to a written namespace are (`write._verdict_generations`,
`pg_memory._judged_scopes`). A `knowledge.upsert` is judged by the target's review rules
and required suites, and keeps the source tags the target's legal holds cover
(`legal_holds.assert_tags_kept` with `holds_of`). What would derive from the row in the
target's own tables is not written: a row in a shadow flags, retires and refines no row of
the target, projects no entity edge, stated relation or entity type, and runs no restate
probe; the write answers no `ontology_notes`, since it stores none of the facts they are
about. Its `refines` verdict keeps the shadow rows of its own label set alone, which it
retires in the shadow as any write does, one of higher standing aside, and with none of
them left the write is clear. Its `conflict` verdict is clear and flags no row
(`set_commit._within_shadow`), and so is a `refines` verdict that a row of higher standing
turned into one as it landed: that row stays live and its refusal is recorded. No shadow
row is ever flagged (`conflicts.mark_peers_conflicted`): no operation settles a pair
stored in a shadow, since `conflicts.resolve` reads its rows in the target, so both rows
stay served as they were written. The conflict resolver judges no shadow row, and a
labelled write leaves none owed a judgement: a shadow holds rows of several label sets
whose readers differ, and the resolver reads a row's cluster with no label set, so it
would judge one set's row against another's. A labelled write that merges into a target
row adds that row no evidence and links none of its relations or entity types to it, since
the row's readers may not read what the write was derived from.

A memory write versions its row over the head under the name it lands in, and reads,
compares and supersedes the key's versions under both names ([one current version per
key](#one-current-version-per-key)). A document stored in a shadow keeps its head and
effects there and takes the target's source claim; a `derived_from` entry that names no
namespace still names the target; a write that sends `replaces` is refused 422, and a
write the review would hold as a draft is refused 403 `review_required`, since no reviewer
of the target reads a draft stored apart. A labelled `memory.set` the review rule would
hold as a proposal, or that sends `proposed`, is refused 403 `review_required` for the
same reason, and every other labelled write the rule covers is refused so at its commit: a
shadow has no rules of its own, and its rows answer to the target's review rule, its
[memory protection](security.md#memory-protection) and its
[required suites](regression-suites.md#every-write-of-a-memory-row). A document at the address the caller is
not served is written over as none, and the reply's `chunks_superseded` counts none of its
chunks.
No index is built, and no method, cluster or copy kept, for a shadow: `state.write_build`,
`write_method` and `write_slot` refuse one, and a chunk write takes no copy row of a
shadow's chunk (`vector_copy.holds`), which keeps its own vector, so no index, cluster or
copy holds its rows. A shadow is searched by scan: a knowledge search that reads a
target through its index, clusters or copy, whose statements name no shadow, scans the
target's readable shadow beside it (`search._shadow_scan`), and one that scans the target
reads its shadow in the same statement, so each shadow chunk is ranked once. A search
under a narrowed audience leaves out the shadow of each namespace the audience cuts with
that namespace. A shadow counts as restricted (`authz.may_be_restricted`).

The reply names the target: `namespace` is the target, and `input_namespaces` lists the
namespaces the stored label names (empty for a write stored in its target, and for one that
stored no row: a merge, a restatement or a dry run).

### Reading a shadow

`namespace_labels.request_scope` adds each target's shadow to a read that names its
targets (`_with_shadows`): the shadow's label sets (`shadow_sets`, cached per shadow as
grants are, until the `label_sets` watermark moves) whose every entry the request holds
now, at the namespace's current incarnation (`label_scope.set_admitted`). The request
holds a namespace when the gate admits the request to it (`authz.row_reach`: its caller's
reach, its audience and the label settings; an answer it could not verify holds nothing).
A namespace the caller reads and a narrowed audience does not is noted as cut by the
audience. No read counts the labelled rows it costs, so the scope says so
(`LabelScope.uncounted`), and each read that takes the scope marks its own leg of a
search, a `loom.search` or a context pack partial for the audience
(`reach.note_uncounted`), even a leg that counts what else the audience withheld from it.
No answer counts the labelled rows left out, a list's or a search's facet counts included:
each statement holds only the rows the request reads in its condition, so a count beside
its own would count none of them, and counting them would take one more statement per
read. The condition then reads `OR (namespace = '<shadow>' AND label_set_id IN [...])`
inside the target's group, and `key_sql` names the shadow beside the target; a statement
beside the rows that holds no label column, such as a chunk retirement, reads the shadow's
name too (`label_scope.read_names`). Past `SHADOW_IDS_BOUND_MAX` (1,000) readable sets,
the term reads the shadow's sets in a subquery of `label_sets` that applies the same rule,
so no statement binds an unbounded array. One read of the sets keeps at most
`SETS_READ_MAX` rows: the shadow it stopped in and every shadow after it are capped, and
their terms read the subquery; the process keeps the shadow it stopped in and reads the
later ones again. Under the Postgres memory authority, which keeps the sets in Postgres,
no subquery is built: the term binds the ids read, so a capped shadow serves only the sets
read. A read of the sets that fails serves no shadow row, keeps the removal part of the
scope and marks the scope `shadows_unread`, as a set naming a namespace whose gate answer
could not be verified does: a read serves the rows the scope holds, while an erasure's
plan refuses ([Erasure](#erasure)).

A person entry is held by whom the request reads as, never through a grant
(`label_scope.entry_admitted`). `user:<p>` and every bot's form of it are held by P read as
with no audience or the audience `user:<p>`: P's own token or personal token, a delegation
for P, or a strict caller acting for P (an attribution caller reads as nobody). A bot form
`user:<p>/<bot>` is also held by that bot's request under the audience exactly `user:<p>`,
never under no audience, where the bot's answer could reach a group. That request must read
as nobody (the bot's own token) or as P: a delegation reads no further than its person, so
a bot acting for P1 under the audience `user:<p2>` holds none of P2's entries. The reader
is compared by login handle (`aliases.canonical_subject`), lower-cased; the bot by its run
family, which the memory plane's writer rules give the loader at boot
(`namespace_labels.install`). The subquery past the bound, and the term of a capped shadow,
apply the same rule. A person entry the caller holds and a narrowed audience does not, such
as a person's own rows when they read for a group, is noted as cut by the audience, as such
a namespace is.

An org-wide read never serves a shadow row, an org admin's included: a labelled row is read
through a read that names its target. A keyed memory read over a key the target and its
shadow both hold answers one row, a served one before a retired or proposed one and then
the newest, as a wildcard read picks it (`WILDCARD_KEY_ORDER`); `memory.get` and
`memory.bulk_get` pick the same row, under either authority. A past-time read by key,
`memory.history` and `memory.changes` judge the key by that row too
(`past_time._HEAD_BY_KEY`, and `pg_memory.served_key_heads` under the Postgres
authority), so `memory.changes` lists and counts the key once.

A reply names the target wherever it would name the shadow (`label_scope.present_answer`,
applied by the transport once the read is recorded): a `namespace`, the namespace of a
reference such as `memory:<target>/<key>`, a name in text the server composed, a key of a
count by namespace. What a row's writer wrote is sent as written: its stored text
(`value`, `content`, `title`, `description`) and the clips of it a reply carries
(`content_excerpt`, `excerpt`, `span`, `section`), the identifiers it chose (a field
whose name ends in `key`, `uri` or `path`, their plurals, or `tags`), and a name after a
`/`, which is a segment of a key, a URI or a path. So a follow-up call with a key or a URI
that spells the shadow finds the row. Two values a target and its shadow both hold under
one key merge: counts add, flags join, lists join and mappings merge; for any other pair
the target's value is kept.
The stored rows keep the shadow, so the read's record and receipts tell a shadow row from a
target row, and a follow-up call that names the target reads the same row.

### Audit rows of labelled rows

An audit row is filed under the namespace its op names, the target for a shadow row, and
every reader of that namespace lists it. So the audit row of a write, a removal or a read of
a row stored in a shadow, or of one that carries a removal, holds the row's label in its
subject under `row_labels`: the name the row is stored under and its `input_namespaces`,
`label_set_id` and `reach_removed`, one entry for each such row it names
(`server/core/audit_label.py`). A row with a label set is named by its shadow, whatever name
a read presented it under. A receipt that names its rows sets the entries itself:
`memory.set`'s, `memory.set.verdict`'s (the row and each peer it names), the
`knowledge.upsert` row, `memory.bulk_set`'s, a revision's (`memory.update`,
`memory.update_by_id`, and the `memory.revision` row of a Postgres commit),
`memory.unsupersede`'s, `knowledge.restore`'s, a document's protection and hidden-text rows,
and the `memory.sensitive_read` row of a key, version, history, evidence or chunk read or of
an export. `erasure.export` reads no shadow (every export read leaves the reserved names
out), but it reads the label columns of the memory rows it exports, so its row carries the
entry of each `high` row there that carries a removal. A subject whose rows carry no label
stores no `row_labels`.

Every other audit row of a request or a worker pass, the transport's row of an audited op
among them, takes the entries of the rows the request noted that its subject names. The
memory and document builders, `memory.set`, `memory.pin` and a version delete note each
labelled row they write. The reads that serve a request its rows note each labelled row they
serve, a writer's own shadow row (`own_actor`) among them: the memory store's `get_by_key`,
`get_by_id`, `heads_by_ids` and `kind_heads`, under either authority, the version a key
pair serves (`labels.split_key`), the documents `document_pair`, `served_document` and
`served_documents` serve, and the chunk read `knowledge.synthesize` serves. So an op that
acts on a row it read there and writes nothing files an audit row that carries the row's
entry: `memory.unlock` of a row with no lock, `memory.unpin` of one with no pin, a
repeated `memory.set_aside`, a `memory.verify` revoke with nothing to revoke, a
`memory.change_request_decide` reject. A write's read that leaves no row out
(`get_by_key_for_write`, `heads_by_ids_for_write`, `kind_heads_for_write`) notes nothing.
The ops that read a row with no label condition note it only when the request's label
scope admits it (`audit_label.note_admitted`): `memory.outcome_run`, `memory.restore`
under ClickHouse, `memory.redact`, whose scrub writes no version row,
`knowledge.update_metadata`, `knowledge.dedup_resolve`, and `stewardship.assign` and
`stewardship.review`, whose head read notes the rows their target is judged by (an assign
that reads no head notes them from its label read alone): its live rows under the namespace
and its shadow, else its newest deleted one, each read with its label columns whatever the
condition leaves out. Of a memory's rows the read notes those the scope admits, and of a
document's, through `audit_label.note`, those `documents.label_split` admits. So the audit
row of an assign of a deleted target, or of a document stored in the shadow, or under
Postgres of a memory stored there, any of which reads `missing`, carries the label too,
whether or not the assign changes the item. A note of a row the caller is not served would
drop the caller's audit row of the call from its own list, which would tell it the row
exists. A row is noted under its org, its target and each of its key, id, URI, document id
and content hash, and an audit row of that org and target takes the entry of each noted row
one of whose identifiers is a value in its subject; the transport's row keeps the naming
fields of an op's input as sent (`audit.input_subject`). An entry so rides only an audit
row that names its row, or a value the row shares, which lists the audit row to fewer
readers, never to more, and a request that touches many labelled rows hides no other row's
audit row. The versions a keyed write or delete leaves behind without serving them to its
caller, under the other name or hidden from it (`tombstone_unannounced`, a document's
`_remove_unserved`), are noted for no audit row (`audit_label.unnoted`), so the caller's
own audit row of the key or address is listed as it would be with no such version.

`audit.list` (and the audit section of a compliance report, which pages through it), a
namespace snapshot's audit tail, `erasure.export` and the audit chain of `memory.lineage`
serve such a row only when the caller's label scope of each entry's target admits the
entry, as it would admit the row (`label_scope.admits`), and serve no subject with
`row_labels` in it. An entry that cannot be read serves the row to nobody, and a scope that
cannot be loaded fails the call. A request with no caller reads the plain filter, so it is
served no row whose entry names a shadow. A page of `audit.list` keeps its cursor when the
caller is served none of its rows, and `erasure.export` counts the rows it serves.

### The request ledger of labelled rows

A request's row in `loom.agent_events` is filed under the namespace the request names, the
target for a shadow row, and its readers are the target's, `erasure.export`'s `agent_events`
section among them. Its `memory_key` and the identifiers, digests and answer fields of its
`args` would name a labelled row the request touched. So the row of a request that wrote,
removed or was served such a row keeps no payload (`request_work.args_withheld`,
`ledger.emit_agent_event`), as the row of an op that retains no payload does: its op, run,
timing, outcome and spend stay, its `memory_key` is empty, and of the request's work columns
it keeps the numeric counters and waits, how its idempotency key answered it and the
writer rule and kind of its label, closed words that name no row
(`event_args.private_work_columns`), never a marked or covering section, which names a
document's address, nor the cut of its reply. Its `args` hold `args_withheld = "true"`. The
row of an op that retains no payload and touched no labelled row keeps every work column.

A request touched a labelled row when it noted one (`audit_label.note`, the same rows an
audit row takes labels from, `request_work.note_labelled_row`) or when its served record
holds a shadow row, a row that carries a removal, or a row whose namespace could not be read
(`request_work.Served`). A working-memory block is noted as a labelled row with no
identifier: the labelled head a write, a refused replace or a delete is served marks the
request, and so does the block a write stores labelled. A head hidden from the caller is not
noted, since the caller is served none of it, and the versions a keyed write or delete
leaves behind unannounced are not noted either, so the caller's row keeps its own key. A
target row a read served without selecting its label columns (`fallback_targets`) does not
count: the record cannot tell whether it carries a removal, and counting it would empty the
row of nearly every plain read. A row of another kind the request emits, such as
`memory.ask`'s deferred consistency verdict, carries no argument of the call and keeps its
closed label.

A keyed call answered without running its handler follows the call its key first answered. A
call sent with an idempotency key on an op that replays may resend a call that touched a
labelled row, and nothing tells until its key's store answers. So in an org that may hold a
labelled row its row keeps no argument until then (`gates.key_sent`,
`request_work.note_repeat_unknown`): a refusal before the key is read, by a check before
authorization (a misspelled or invalid argument, session protection, a private address, the
audience), the rate tiers, the bot's cost, the admission or the history policy, keeps none,
nor does a call whose store did not answer or whose answer is rebuilt from a commit that was
erased, nor one refused because its key's first request still runs or the key was sent with
other arguments (`request_work.note_repeat_unknown`). An org may hold a labelled row when it
holds a label set under a shadow, live or removed, or a removal entry, or when a set stored
in it moved the org's watermark of label sets (`namespace_labels.may_hold_labelled_rows`):
each set and entry is stored before the first row that carries it, so an org whose label
settings were removed after labelled writes still holds them. An erasure of a namespace
takes its label state with its rows. A user erasure takes the label sets that hold the
user's person entry in every shadow of the org and leaves the rows that carry them, so the
watermark counts too: no erasure takes it (`loom.acl_versions`, or `loom.cache_generations`
under the Postgres authority), and an org whose last sets a user erasure took still may hold
a labelled row. Each process keeps the answer until a set stored in the org moves its
watermark, and its copy of the org's removal summary as reads keep it; an answer that cannot
be read counts as a yes, warned of once and read again after a watermark poll interval. The
transports note the key and read the org the token acts in once the token is verified and
the early charge and the org's slot have passed (`gates.key_sent`), whose refusal rows, like
HTTP's unparsed body, keep no argument and carry no mark. That answer holds for a row filed
under the org read (`request_work.args_withheld`). A token that names no org (`*`), and a
platform admin's token that acts in another org than its own, have the call's org read once
it is known (`gates.note_key_org`, at the start of `gates.authorize`), and such a call keeps
no argument if refused before then, since its row is filed under the org it acts in,
whatever the token's org holds. In an org that may hold no labelled row, a keyed call's
refusal row keeps its arguments as a call's with no key does. Two answers can lag: the org's
first label set is stored inside the handler of its first labelled call
(`labels.record_write`), so a resend of that call refused while it runs, as
`IDEMPOTENT_IN_PROGRESS` or by a rate tier or the history policy, reads no set on every
process and keeps that call's `memory_key` and argument digest, once per org; and a process
that kept a "no" before the org's first set was stored keeps it until its watermark poll, or
until the grant cache's TTL (`grant_cache_ttl_seconds`) when the watermark write that
announces the set failed: `labels.set_stored` logs it and goes on, and a retry of
`labels.record_write` finds the set stored and announces nothing. Such a set leaves no
watermark, nor does a set the first boot under the Postgres authority copies from ClickHouse
(`label_state_boot`), so once a user erasure takes it as the org's last set, the org answers
no while rows that carry it remain. The stored answer records whether the call touched a
labelled row (`touched_labelled` in `loom.idempotency`, under either authority), and when it
did, every resend of the call keeps no payload once the answer is read: its replay, a resend
the answer's admission or its run's record refuses, and one that runs as a call with no key.
An answer rebuilt from what an earlier send committed under the Postgres authority is judged
by the rows it committed: it touched a labelled row when one is stored in a shadow or
carries a label set or a removal, when the memory journal holds no row object to read them
from, and when it names no revision. A key the store answered with no stored answer runs its
handler, which notes what it touches. An `assistant.ask` refused because an answer with its
turn key runs or completed keeps no argument either, since its marker does not record what
that answer read, in any org. Every row whose arguments are withheld carries
`args_withheld`, a refused call's with `success = 0`.

A history policy leaf that compares arguments (`args_equal`) cannot tell whether a row
whose arguments are withheld is the call it asks about, unless the row keeps every argument
the leaf compares: a withheld row keeps its closed labels, such as `hook_event`, and is
judged by them. The leaf counts the rows with `args_withheld` in its window that meet its
`success` condition, that its predicates did not match and that lack an argument it
compares (`policy_rules.compile_leaf`), and its verdict is unknown when they could change it
(`history_policy._settled`): a `formerly` leaf with no matching row, a `count_within`
leaf whose comparison could give another answer for any count from its matching rows to
that plus the withheld ones, and a `not_since` leaf, whose anchor or awaited event a
withheld row may be. A `formerly` leaf with a matching row holds, and a `count_within`
leaf keeps its verdict when every count from its matching rows to that plus the withheld
ones gives the same answer. An unknown verdict fails closed: an enforcing rule refuses the
call ([history policies](../features/tasks-and-decisions.md#history-policies)). A leaf
that compares no arguments counts the row.

A withheld row counts against every key of its op, since nothing in it names one. One
refused keyed call in the window leaves a `formerly` leaf with `args_equal`, no `success`
condition and no match unknown for every key until the row leaves the window, and a
`count_within` leaf within one call of its bound likewise: `forbid count_within` with the
same key `gte 2` over one plain call and a retry refused while that call ran is unknown,
and refuses, since the retry may be the second call. In an org that may hold a labelled
row, such rows come from every resend answered `IDEMPOTENT_IN_PROGRESS`, which `loom memory
import` sends in a loop until its first send's answer is stored, from every keyed call
while the idempotency store does not answer, and from every keyed call a rate tier, the
bot's cost, the admission or the history policy refuses; the Python SDK sends a key with
every call that is not read-only. A refusal the history policy gives over such a row is
another one, so a leaf with no `success` condition can keep refusing until the rows leave
its window. A leaf that judges writes and asks for `success: true` counts none of them.

The row stays listed to the target's readers, with its key empty: it still tells every
reader of the target that some request touched a labelled row, when, from which agent and
token, with what outcome and at what cost. That leftover is accepted. The ledger is the
namespace's record of the calls made in it: its spend, its budget caps, its rate checks
and its history policies read the row, and a row filed elsewhere or dropped would hide the
call from the administrators who pay for it and let a caller step around those limits.

### Recording the labelled rows a run read

A served row adds its label to its run's record (`request_work.note_served_row`): a shadow
row each entry of its label set (a person entry at incarnation 0), and every row the
namespace of each removal entry it carries. A read whose statement did not select the
label columns records what any row of its namespace could carry: on a shadow, every set
the request may read there; on a target or shadow, every removal of the target's summary.
On a capped shadow, whose statements judge its sets in SQL, a set the loader did not read
records every entry the request held there, which that set is made of; a bot's form of the
person the request reads as, held by its prefix, is recorded as the person's plain entry. A
reply whose handler noted no row records, for each shadow the request's label scopes
admitted, every set the request reads there, which over-records and never under-records. A
reply whose answer holds no row records none of them: a `memory.get` or `knowledge.get`
that found nothing, a `memory.search` or `knowledge.search` with no hit, an empty
`memory.history` page or `memory.timeline`. A `memory.get` miss that names the user who
holds the key records that row as served, since its hint is read from it.
Each such fallback is counted once per namespace and reply
(`loom.run.reads_label_fallback{kind}`, `shadow` or `target`), so a read path that does
not select the columns shows there ([monitoring](../operations/monitoring.md#watch)). A
set or summary that cannot be read refuses the record, which fails closed as any record
does.

MCP lists `labels` on the memory and working-memory writes and hides `derived_from`,
`derived_from_run` and `derived_from_complete`; the coding listing, at its ceiling, leaves
out `labels` on `memory.set` and `working_memory.set` too, and a call that sends it is
still served: the refusal of a bot's undeclared write that read nothing names `labels`,
which the next call sends unlisted. Over MCP the `derivation_required` refusal names only
`labels`.

## Per-item entries

A label can carry per-item entries: the mirrored documents its row was derived from, each
named by its mirror and source URI (`label_scope.ItemRef`). Such a row is served only to a
request that every item's current access list admits, as a read of the item's mirror
admits its copy.

The items of a label are stored once per distinct set in `label_item_sets`, one row per
set and item, under the set's id (`label_scope.item_set_id`, the id of its item keys,
whatever their order). The label set names that id and how many items it holds
(`label_sets.item_set_id`, `item_count`), and its own id covers them
(`label_scope.label_identity`: the id of its entries with `items:<set id>` beside them),
so a row's own columns do not change, and a label of items alone has an id and is stored
in a shadow as any other label is. `labels.record_item_set` stores a set by a waited
insert before the label set that names it and before any row that carries it, and answers
the id that label names; writing a set again stores nothing new. An item that lacks a
mirror or a source URI, or whose mirror or source URI holds a newline or a unit separator,
which the set's id joins its parts on, is refused before any write, so two different sets
never hash the same text. An item is never an entry of `input_namespaces`.

A privacy removal's whole purge of a document retires every item set that holds it before
it deletes the document's items: it adds the set's retired row
(`label_scope.RETIRED_ITEM`, an empty mirror and source URI), so no label set that carried
it reads again, whatever is written at the address later. `record_item_set` never stores
the items of a retired set under its id: it stores them under the id of the first
generation no purge retired (the item keys with `generation:<n>` beside them). No process
remembers a set as stored, since a purge in any process can retire it, so each call reads
whether its set was retired and then writes the set.

`_with_shadows` loads the item set of each label set whose entries the request holds
(`namespace_labels.item_sets`: read with sequential consistency, one statement per part of
the ids that fits a form field, or from Postgres under its authority), once per request. A
set that loads fewer items than its `item_count` is refused: an erasure took part of it. So
is a set holding the retired row, whatever it loads. The items of the sets left are checked
once per distinct item per request (`namespace_labels.items_admitted`) by the check the
knowledge plane installs (`server/knowledge/app/item_check.py`): each live mirror maps to
the namespace it mirrors (a decision read), the request must reach that namespace
(`authz.row_reach`), and one read plan over the namespaces left checks each item, 500 at a
time, as a fetch of a copy by its address checks it (`source_access.ReadPlan.check`): its
document still serves it, its source's listing is current, and its list admits the reader. A
copy shared with the whole org or by link admits every reader its entry admits, though
search and listing show such a copy only to a reader its list names
(`ReadPlan.discoverable`): a row derived from it is read by every reader who may fetch the
copy, the reader who derived it among them. A read narrowed to an audience, or one whose
per-item scope serves no item (`server/core/per_item_scope.py`), gets a plan that admits no
item. A set is readable when every item is admitted: it joins the shadow's
readable sets, and `LabelScope.per_item` names it. An answer that could not be verified, a
check that fails and a process with no check installed admit nothing, and an unverified
answer marks the reply the server's. A request loads at most `LABEL_ITEM_ROWS_LOADED_MAX`
(20,000) item rows, and checks only the items it loaded: in order, a set it has not loaded
counts its `item_count` once its load succeeds and one it loaded counts nothing, and a set
that does not fit is refused and `loom.labels.per_item_check_capped` counts its label sets;
no reply says so. The tasks of one request share that bound and the memo, which is bound
with the principal (`context.set_current_auth`): one loads and checks at a time, so two
scopes built at once load and check each item once, and a principal bound another way, as
a probe binds its viewer, gets a new memo on each call that is kept nowhere. The check
itself reads under a `none` ceiling, so it never loads items again. The check runs before
any statement, so no page, count or cut sees a refused row.

A read's `per_item` keyword (`per_item_scope.Rows`) says which of those rows it lets in:
`admitted` (the default) every readable one, `none` none, and `own` only those the reader
wrote (its `actor`, on a table that names the writer; elsewhere `own` reads as `none`).
`label_scope.per_item_ceiling` bounds every read inside a block, and under a `none` ceiling
the loader loads and checks no item, so its scope is kept apart from the request's others.
A write's own-writer clause is no read: under any ceiling it lets in every shadow row of
its writer, so the writer may revise or delete it.
Past `SHADOW_IDS_BOUND_MAX`, and on a capped shadow, the subquery reads only the sets that
carry no items, and the checked per-item sets are bound beside it, since no statement can
run an item's check. So the loader takes at most `SHADOW_IDS_BOUND_MAX` sets that carry
items from one shadow, the first by id, and refuses the rest unchecked, counted as the item
bound counts them; a set that carries items and that the loader did not read is never
served. A fetched row judged by its entries there (`label_scope.admits`) is kept only when
its set's id is that of its entries alone, which no set that carries items has: both label
set stores refuse such a set under any id but its `label_identity`.

A person entry has a kept form, `user:<p>#kept`, held as `user:<p>` is held.

Some surfaces cannot run the check for whoever reads them, and each decides by the row's own
namespace, never by the label state: every labelled row lives in a shadow, and a shadow's
name is reserved. The SQL surface's views serve no row of a reserved name
([SQL surface](../reference/sql-surface.md)). No webhook is registered on a reserved name,
and `webhooks.announce` drops a change in a shadow before it reads the registry, so it
raises no event and reads nothing for one. The pull request block (`decision.pr_block`) and
the instructions plan (`memory.instructions_plan`) read under `per_item_ceiling(Rows.NONE)`:
their text is published to readers no check ran for.

## Per-item reads and attribution

A content read that serves a mirrored document records it as an item read
(`request_work.note_served_item`, which `read_receipts.note_document` calls for a document
of a mirror), and so does a served shadow row whose label set carries items: the record
takes that set's items as the read loaded them. A read that only counts or checks an item
records nothing.

Each item read is a `run_reads` row of kind `item`, `namespace` its mirror and `item` its
source URI, written in the statement that records the reply's namespaces, under each key
that holds it:

- the request's run, when its reads go under it, and the MCP session's run, when its begin
  row names the caller's family or cannot be read (a bot's token run key holds no item).
  A session run with no begin row yet gets one in the same statement, as when it is the
  request's run. The session run is looked up only for a reply that may have served an
  item;
- the reader's writer identity key, `wid:<identity>`, built only by `run_reads.writer_key`:
  `ses:<sid>` for a sign-in session (a dashboard, CLI or OAuth client login),
  `bot:<family>` for a request that follows the bot rules, its run family being the bot's
  subject (`bot:sa:<name>`; a bot's own, delegated and acting-for tokens share it), and
  `tok:<jti>` for any other token.

A row names the person the read was made as (`reader_person`: the caller's own person,
the person a delegated or strict acting-for read reads as, `''` for a bot reading under its
own roles), the person a delegated or acting-for read was made for (`delegator`), and the
audience; `subjects` holds both people, so a user erasure finds the row. A process writes
an item row under a key, for one context and reader (the session, by the namespace the
request named as its own, and the `subjects`), again once 300 seconds have passed under a
run, as it writes the run's namespace rows again, and once an eighth of
`labels_token_run_window_s`, as the setting stands at the read, has passed under a writer
identity key, so the newest read that key holds is never older than that. A user or
session erasure moves the org's watermark of runs' reads, so a process records such a read
again once it hears of the erasure, as it does a namespace row. A namespace erasure or a
document purge that deletes an item row moves no watermark: a read after it, in the same
context and for the same reader, is left out of the record until that interval has passed
in the process that serves it, for up to 300 seconds under a run and for up to an eighth
of the window under a writer identity key. ClickHouse keeps every row, and a read takes an
entry's newest `first_read_at` across its readers. Under the Postgres memory authority the
item rows go to `run_read_items`, whose primary key holds the item, the person, the
delegator and the reader, in the transaction of the namespace rows, and a repeated read
moves the row's read time and expiry forward. Each reader keeps a row of its own in both
stores, so the erasure of one leaves another's read. An item row whose key Postgres cannot
index, as a long source URI makes one, is not written there: an `item_incomplete` marker
under its key stands for that read, and the reply's other rows land. A stored answer
replayed for an `Idempotency-Key` records the documents its first call served, which the
stored answer keeps (`served_items`), as that call recorded them.

Item reads are recorded once every live process runs `label_scope.PER_ITEM_MIGRATION`,
whose erasure steps and document purge take them. A reply with no run key is read for
its items as one in a run is, from its answer's rows when its handler noted none, but
reads only its shadow rows' item sets, not the namespaces' removals. A record whose insert
fails, whose answer is too large to name its namespaces, or whose label state cannot be
read for a reply that served an item or a shadow row, leaves an `item_incomplete` marker
under each of those keys: a plain insert in ClickHouse, the same upsert in Postgres, so a
later failure moves the marker's time forward. When the marker fails too, the read is
refused 503 `run_label_unavailable`, cause `items`, for a person as for a bot: a later
write could carry what it read.

A write reads its writer's item reads in the statements that already read its run
records, so item reads add no statement to a write:

- the request run's chain read (`run_reads.reads_of`) reads the MCP session's run in its
  first statement, beside the run. The session run's namespace rows join the run's
  entries, which only adds entries to a label. They do not make the run recorded, so a
  bot's write whose own run and chain recorded nothing is still labelled from its token
  run, which holds the token's reads, the session's among them. The session run's
  `incomplete` marker does not mark the run incomplete, so a new run still writes, while
  its `item_incomplete` marker counts. A run whose chain continues the session's run (a
  `parent` row names it) takes it as a run of the chain, read once, recorded by its reads
  and held by its `incomplete` marker;
- a bot's token run read takes its writer identity key, so a bot's write finds what the
  bot read whether or not it names a run;
- for any other writer, the run's chain read takes the writer identity key. A person's
  write that reads no run record of its own (made in no run of the person's, or into a
  target that does not label people's writes) reads none of its writer identity's item
  reads either.

A row or marker under a writer identity key counts only when it was written within
`labels_token_run_window_s`, which both statements bind: an older one is not returned, not
counted toward the rows one level reads, and cannot mark the record incomplete. Such a row
expires seven days after it was written, the longest the window can be, or sooner under a
shorter `run_reads_retention_days`: a window raised after a read still finds it, and the
key keeps no read that no window can count. A run's rows count at any age while they are
kept. One level reads at most 20,000 item entries with their `item_incomplete` markers
and, apart from them, 20,000 other rows: item entries past their bound mark the items
truncated (`items_truncated`) and never the namespaces, so a bot whose writer identity
read many documents across its users is not refused `label_too_wide` for them.
`labels.item_evidence` gathers what attributes a write from the records its label
computation loads, its run's, its token run's and its cited run's (`derived_from_run`):
each item entry, whether an `item_incomplete` marker was read, whether item entries were
truncated, and each mirror that a run of the run's or the cited run's record read with no
item entry of that mirror under the same run, a read a build that records no items served.
An item read in another run, or under the writer identity key alone, does not cover that
mirror, since a read records its items under the run that holds its read rows. A bot's
token run is not read for those mirrors: its namespace rows outlive the writer identity
window that bounds its item entries, so they cannot tell a mirror an older build served
from one whose item entries aged out of the window. A bot's write in no run therefore
names no mirror its token run read while no item was recorded, and only its item entries
within the window attribute it.

A bot registered with `isolates_contexts` (`loom bot create --isolates-contexts`, or the
field of `/v1/admin/bots.create`) is attributed per context: an entry under its writer
identity key attributes a write only when it was read for the write's own delegating
person and audience, while an entry under a run attributes whatever its context. Declare
it only for a bot whose host keeps those contexts apart, so that what it read for one
person never reaches a write for another. It narrows which reads label the bot's writes,
so more readers read them: the governance journal records setting it as a widening. A
platform admin signed in as a person registers it (a service account's token is refused
403), or `loom bot create` on the host, and only once every live process runs
`PER_ITEM_MIGRATION`; until then the request is refused 503 `OVERLOADED`, reason
`rollout_incomplete`.

## One current version per key

A memory key, a record key and a memory id are each one logical row across a target and
its shadow. A write reads the key's live versions under both names (`labels.key_pair`,
`labels.record_pair`; one statement over the two names, the only read of a shadow that
does not take the label condition) and splits them by the request's label scope
(`server.memory.domain.labels.Pair`): `served` is the newest version the scope admits,
under either name, and `hidden` holds the rest. After a rollback both names may hold a
live version; the newest served one wins. Under the Postgres authority the head a write's
commit is checked against is the pair read's version under the name the write lands in, a
tombstoned one included.

- **Compare.** The pin and lock guards, `if_match_sha256` (`absent` matches when nothing
  is served), `memory.record.write`'s `if_record_version`, the row's version, expiry,
  `created_at`, entities and the reply all read `served` alone. A hidden version is never
  compared, inherited, counted or named: the answer over a key whose only version is
  hidden is the answer over a key with none, but for a pinned and a protected one, whose
  refusal says that the key is held and whether by a pin or by a person's verification, and
  nothing else of it.
- **Protect.** Where only people change what a person pinned or verified, a write is judged
  against the protected version of its key under either name, hidden or served, since it
  would serve in its place: an agent's is refused 423 `memory_protected`, which names
  nothing of a hidden one ([memory protection](security.md#memory-protection)).
- **Union.** A keyed write stores its own label with the served version's entries and
  removals added (`labels.stored_label`), so a revision reaches no reader the text it
  replaces did not; a write that computes no label (a server-internal one) stores the
  served version's. `memory.consolidate` stores the union of its merged rows' labels,
  at a key no live row it did not merge holds under either name, whatever its label
  (`live_heads_of_key`). The union selects the name the row lands in. A union is held
  to `LOOM_WRITE_LABEL_MAX_NAMESPACES` where it widens a label (`labels.widened`): one
  that names more namespaces than the limit and than each label it joins is refused
  `label_too_wide`, as a computed label of that width is, and a consolidation cluster
  whose summary label would be that wide fails (`label_too_wide`). A write that adds no
  namespace to a version stored under a higher limit keeps that version's label. The
  union adds entries and removals alone, so the write's audit row carries the label
  fields the write computed, on `memory.set` and `knowledge.upsert` alike.
- **Supersede.** Once the new row is stored, each live version under the other name is
  tombstoned with its vectors and chunks (`handlers.tombstone_unannounced`, `source_trace`
  `superseded:label`), drawn over the version read. What follows the key (a procedure's
  run ledger, the summaries that cite it, its kind records) stays with the new row. The
  tombstone sends no webhook and refuses no value. On ClickHouse it writes no audit row,
  which would name a version the caller may not be served: the write's own row records
  the key. Under the Postgres authority each tombstone is a commit of its own after the
  row's, which writes the hash-only `memory.revision` row every committed version has,
  under the version's own name. It cannot join the row's commit: a commit's idempotency
  record lists every revision it committed and a retry is answered from it, and the
  erasure and refused-value checks judge every row of a commit, so either would answer
  over a version the caller is not served. A failure to tombstone is logged and leaves the
  stored row: writing first means a crash or failure between the two leaves two live
  versions, which reads resolve by the served one; the reverse order could remove a
  version without its replacement. A proposal retires no fact: it is refused
  `KEY_HOLDS_FACT` over an accepted fact in any version of the key the caller is served,
  under either name, and an accepted version under the other name that the caller is not
  served stays live. The guard reads every identity's facts under both names through the
  label scope, in one statement that stops at the first, so a fact the caller reads
  refuses the proposal and one carrying a removal the caller does not hold refuses
  nothing. On ClickHouse a record write supersedes the active
  records under both names, and one served under the shadow is superseded without
  folding its fields into the new record; with `if_record_version` it holds the key's
  record lock from its read to its insert. Under the Postgres authority a record write
  reads and supersedes the key's head under the namespace it names, in one transaction:
  no record write computes a label, so none is stored in a shadow.
- **Delete.** `memory.delete` deletes the served version and then the version under the
  other name (`source_trace` `deleted:label`), inside one governance removal whose
  record names every version's id under the target; the key's run ledger and kind
  records go once. With nothing served it deletes the hidden versions inside a removal
  of their own, whose record names their ids, with no webhook and, on ClickHouse, no
  audit row, and answers as for a missing key. When that removal's record cannot be
  written it removes nothing, and when one of its writes fails what it did not remove
  stays; either way it still answers as for a missing key, since an error would say the
  key holds a version. The `agent="*"` fallback runs over served versions alone.
  When the version under the other name cannot be tombstoned, the summaries are judged
  all the same, and the delete fails only when that version is one the caller is served,
  which reads serve next; one it is not served is logged and stays for the next delete.
  A version only a person may delete refuses an agent's delete when the agent is served it,
  and otherwise stays, in no removal's record.
  The summaries that cite the key, read under both names, are judged once, after every
  version of the key is tombstoned, on every live version of their sources under either
  name, whoever deletes, so what a delete removes never depends on what its caller
  reads; the reply counts the ones the caller reads. A delete that answers as for a
  missing key leaves the summaries the caller reads as they are. The cost is one bit:
  a summary the caller reads whose other source is live only in a version the caller is
  not served is downgraded, not tombstoned, so its state and the reply's counts tell the
  caller that such a version exists. A summary `memory.consolidate` builds carries its
  sources' labels, so this needs a source labelled after its summary was built. Judging
  on the served versions alone would instead let a caller without the label tombstone a
  summary whose evidence its readers still hold. `memory.unpin` answers a missing key
  when nothing is served.
- **Own writer.** `memory.update_by_id`, `memory.delete` and `memory.unpin` also admit the
  caller's own versions (`label_scope.OWN_ACTOR_COLUMNS`: the `actor` column of
  `loom.memory`), so the writer of a row its reach no longer admits may revise or delete
  it. Reads never take this clause: the writer still cannot read the row.
- **Ids.** `namespace_for_id` maps each stored namespace to its target, authorizes the
  target and returns it, so an id held under both names resolves to one namespace; the
  fetch then applies the label condition.
- **Names.** The key lock, the record lock and the document source claim hash the
  target's name, so a write to a target and one to its shadow serialize on one name, and
  a build that never writes a shadow takes the same name. A build that stores labelled
  writes in a shadow ships with these names. Blacklist patterns are looked up on the
  target. `blacklist.sweep` matches the namespace and its shadow, or every namespace of
  the org for an org pattern, and counts, announces and records only the matches the
  caller's scope admits: the rest (a shadow row it may not read, and for an org pattern a
  mirror's or code store's row) are tombstoned unannounced, as a delete removes a
  version it does not serve. A failure over those is logged and answered as if they had
  not matched. Under the Postgres authority the sweep's parked heads are read under the
  namespace and its shadow too, with the label columns they are judged by.
- **Documents.** A source address is one document across a target and its shadow
  (`source_claims.document_pair`). `knowledge.get` serves the newest document the request
  admits under either name; with `include_superseded` it serves a deleted one only when
  no live one is served, since the tombstone a removal writes outranks the live document
  under the other name. `knowledge.upsert` unions the label of the document its
  caller is served, read before the address's claim since the label decides where the
  write is stored, and once its revision is published, removes the document under the
  other name when it is older, read again under the claim; a newer one stays, and reads
  resolve the two by the served one. `knowledge.delete` deletes the served document, then
  the other name's; with none served it removes the hidden ones and then runs as for a
  missing document, retiring the target's orphan chunks at the address unless a hidden
  document there holds them. The target's legal holds cover the address under both
  names: the delete checks them before its claim on the address and the target's head,
  read through the request's label scope, so a head the caller is not served reads as
  none and a hold on a hidden document never refuses; under the claim it checks them
  again on the own source tags of a served shadow document, the one it deletes or one it
  removes with the target's, since a removed one a hold kept would be served next. Its
  governance records are filed under the target. A document removed unserved goes
  unjudged and unannounced, and one a hold covers stays and is not named. A failure
  removing a document the caller is not served is logged and leaves it, so the answer is
  unchanged. A served document under the other name that stays fails the call, since it
  would be served next: a hold placed since the check keeps it (423), as do holds that
  cannot be read (503), a head that moved since its read or one ClickHouse does not hold
  (409, [storage authority](storage-authority.md#knowledge-documents)) and a failure
  removing it. A document
  write's prior and compare read the head under the name the write lands in, under the
  claim: that head also carries the document's sticky columns, original, marks and
  reusable chunks, which a write under the other name does not inherit. A head there the
  caller is not served is written over as none: the write settles, is judged, inherits
  and answers as over no document, and under the claim the head is removed unserved
  before the row is stored. Its revision still numbers the write's, as the side tables
  of a document are keyed by revision, and a legal hold on its source tags still refuses
  a write that changes them.
- **Revise.** `memory.update_by_id` of a shadow row reads its write configuration on the
  target and judges it against the peers the request reads under the target, never a
  shadow row it may not read. A text that the target's version holds is answered as any
  other text is when the caller is not served that version, and so is a correction's
  ([required suites](regression-suites.md#every-write-of-a-memory-row)).
- **Promote.** `memory.promote` refuses a labelled source row with 422
  `LABELLED_COPY_REFUSED`, as a move to a team does: `loom.shared` carries no label column,
  so the copy would reach readers the label excludes.

## Working memory

`working_memory.set`, `working_memory.append` and `working_memory.replace` take every
label field except `derived_from`, and compute the block's label once, before the block's
lease (`labels.label_for_write`). Its label set is stored once the write passes the
`person_entry_user` refusal (below) and the rollout gate
([rolling upgrades](#rolling-upgrades)); a refusal after that, of the label's width, of
an `append` or `replace` past the block's limit, or of a missing block or substring,
leaves the set stored with no row. A block whose label names a namespace is stored in
the target's shadow, so a hook's note written after a restricted read reaches only
readers of that read, `context.pack` included. A block has one head across the two names:

- **Read.** A get reads the block's newest row under each name (`_block_rows`, the pair
  read that does not take the label condition) and serves the newest one the request's
  scope admits, a live row before a tombstone of the same version; a tombstone served
  reads as a missing block. A render and the scratchpad reads keep, per block, the newest
  row the condition admits (`LIMIT 1 BY` after `FINAL`, `DISTINCT ON` under Postgres)
  before their limit, and drop it when it is a tombstone. Each block an answer carries is
  noted with its label columns, so a run that reads a labelled block carries its label
  into its record, and no reply names the shadow. A get and a render note the blocks they
  answer. `context.pack` notes the blocks its section keeps: not a block whose key a
  narrower layer holds, another project's bookmark or a block past the section's cut. The
  run scratchpad of `memory.search` and `memory.ask` likewise leaves out a session block
  whose key a run block holds, and a block past its cut.
- **Write.** Under the block's lease a write reads both rows and builds on the served
  head alone. `set` stores its own label; `append` and `replace` keep the head's text, so
  they store the head's label with theirs (`labels.union`), refused 422 `label_too_wide`
  where the union names more namespaces than `write_label_max_namespaces` and than the
  head (`labels.held_to_width`), as a revision of a memory is; a label set that union
  makes is stored before the row. The row lands under the name its label selects,
  and once it is stored a live row under the other name is tombstoned at the row's
  version in a second insert; a reader admitted to one name alone then reads the block
  as missing. The row goes first because ClickHouse commits each partition of an insert
  on its own: a send that fails between them leaves two live rows, the newer served,
  and never a block with neither. A hidden head is tombstoned, never merged: a writer
  who cannot read it starts from the head it is served. Unlike a memory key's, the row's
  version is drawn above every row of the block under both names, a hidden one included:
  the tombstone that retires a row under the other name carries the new row's version, so
  it must outrank that row under `FINAL`, and a reader of both names must find the live
  row at the top. A version is a write time, so after a hidden row from a clock running
  ahead the answer's version follows that row's and names nothing it holds.
- **Delete.** `working_memory.delete` tombstones the block under both names. With no
  head served it still removes a hidden one and answers `deleted: false`, as for a missing
  block.
- **Postgres.** A write locks the block's row under the target first, so writes under
  either name queue on one row, then stores the row under its name and deletes the
  other name's row in the same transaction; a label set the union makes commits with the
  row. The boot copy from ClickHouse carries the label columns, and leaves out a shadow's
  blocks while an erasure of its namespace is unfinished, as it does the namespace's. A
  block's key is checked against the index bound under the name it is stored under, so
  a labelled write of a key that fits only under the namespace is refused 422.

A label that holds a person's entry makes the block that person's, as for a memory write,
so a user erasure of the person removes it. A block is read by its exact identity, so the
write must name as its `user_id` the person's login handle as the directory spells it
(`labels.person_user`), the user a user erasure under that handle matches: any other
`user_id`, `-`, an address and the handle in another case included, is refused 422
`person_entry_user`, whose message names the handle, before anything is stored. A memory
write sent with `user_id` `-` is stored under the person instead; a block stored that way
would be missing to its writer's next read, and an `append` resent after that read would
add a second copy to the person's block.

## Declassify

`governance.declassify` removes namespaces from the labels of selected rows of one target:
by `items` (`memory`, `working_memory` or `document`, each by its id: a memory id, the
hash of a block's key, a document's address hash, so an id never names a row's content),
by the `run` that wrote them (`''` for the rows written in no run), or by a `filter`
(tags, `source_class`, writer, run, a time range, and `lapsed` for rows carrying a removal
entry that lapsed). It rewrites the three tables a labelled write stores rows in: `memory`,
`working_memory` and `documents`. The other labelled tables keep the label columns of the
head they are built from, so no selection finds a labelled row there
(`server/memory/store/declassify.py`, `NOT_REWRITTEN`). A row whose label carries
[per-item entries](#per-item-entries) is never selected: a narrowed label holds entries
alone, so it would serve the row to readers its items refuse.

Every call is first a dry run (`dry_run` defaults to true). It answers the count, the
title of each row the caller's own label scope admits (at most 50), the other rows grouped
by how many of their label namespaces the caller does not read, the namespaces dropped,
and `preview_sha256`. The hash covers the target, the selector, the entries dropped and
each selected row's table, key and version, never counts or titles. A confirm sends the
hash back; a selection that changed since is refused 409 `PRECONDITION_FAILED`, reason
`preview_changed`. A selection past `declassify_rows_max` rows (100 by default) is
refused 422 `SCOPE_TOO_LARGE`. Under the Postgres memory authority the selection reads
memory heads, working-memory blocks and document heads from Postgres: the versions a
rewrite holds each row to. A row's written time, which the time range and the lists read,
is its version's write: a memory's or a block's `updated_at`, a document's `ingested_at`.

Who may drop a namespace:

- the caller is a person: a bot or service token is refused 403;
- the caller reads the namespace, else it answers as a missing namespace (404);
- the caller holds its [declassify role](#declassify-role), else 403 naming the role.

A lapsed filter with no namespace named drops the lapsed namespaces whose role the caller
holds; with none it answers an empty selection, never whether lapsed rows exist. A drop
removes only the current incarnation's entry and its removal entries: a person's entry and
an entry of an earlier incarnation stay.

A confirm stores each new label set first, then rewrites each row through its table's
writer: under the target's shadow while the label still names a namespace, under the
target once it is empty, with the version under the other name retired, so the key keeps
one current version. A memory row that stays keeps its vectors and chunks, relabelled; one
that moves is queued for embedding, as a copy is. A document that stays is stored again
with its chunks relabelled; one that moves goes as `knowledge.move` moves it, and a
document a source sync owns refuses. The confirm lowers each dropped removal entry's
`est_rows` by the rows rewritten that carried it, and never clears one: the label upkeep
worker's count does. A rewritten row keeps its writer as its actor, and the audit row and
the journal record name who declassified it. The actor names who wrote the content, so the
writer of a memory row left in the shadow keeps its access to revise or delete it
(`label_scope.OWN_ACTOR_COLUMNS`), the declassifier gains none to content it did not
write, and the selection's writer filter and a listed row's `writer` go on naming who
wrote it. It is not atomic across rows: a row that fails stops the confirm and leaves the
rows before it declassified, and a row that changed after the confirm's selection was
read, or a document another write holds at that moment, is left as it was, so
`declassified` counts fewer rows than `count` and the next dry run shows it. A row counts
as rewritten once its new version is stored. A memory row's version under the other name
that fails to retire is logged and left, and the confirm goes on: reads resolve the two
names by the version served. A moved memory row whose embedding fails to queue stops the
confirm, counted as rewritten; a document the move refuses for any reason but another
write holding it stops the confirm with nothing of it changed. A failed relabel of a row's
vectors or chunks is logged and leaves them under the old label, which serves fewer
readers. The confirm writes one `governance.declassified` audit row (the id of each row it
wrote, by kind, a digest of the selector, counts, never a title) and a widening governance
journal record for the rows it wrote (counts alone: the ids, up to `declassify_rows_max`,
are more than a journal record holds), also when a later row failed, each counting those
rows, and only then lowers the estimates, a failure of which is logged. The selection and
the reviewed confirm's read of the audit log decide what a confirm does, so they read with
the decision settings and sequential consistency. The lists decide nothing and read with
the default settings, but their reads of the label sets and of what waits for review (the
`labelled_output` kind, the `namespaces` view's `pending` and the backlog) read with
sequential consistency, as a read after the caller's own confirm does.

With `reviewed` and a `run` (`''` for the writes made in no run), the call marks the
target's Declared complete writes of that run reviewed as they are, which rewrites
nothing; the target's admins and its declassify-role holders may. Its hash covers each
write's time, its memory id or document source, and the document revision it stored. It
marks at most 10,000 writes since the run's last review, the oldest first, whatever
`declassify_rows_max` says, and leaves out the writes of the time where that bound falls,
since a review marks through a time; the run's item stays until another review marks the
rest. An op's audit row is an unawaited insert
stamped before it lands, so of two writes the newer can land first: the review reads only
the writes stamped a minute or more before it, by when every such write has landed, and
a later write waits for the next review. Its audit row is the review: it records the time
of the newest write the hash covered (`reviewed_through`), and a write is reviewed when
it is no later than that, never when it is earlier than the review itself, so no write
the review did not read counts as reviewed. A failure to write that row answers an error
rather than a review that settles nothing.

### Labelled outputs

`governance.labelled_list` is the dashboard's Review queue → Labelled outputs:

| view                | caller                                | answer                                                                                                                                                  |
| ------------------- | ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `namespaces`        | any viewer                            | the label namespaces whose declassify role the caller holds, and the targets it administers or holds the declassify role of, each with its waiting runs |
| `rows`              | the label namespace's declassify role | the rows labelled with it, in the targets the caller reads, with the items each write cited                                                             |
| `removal_lapsed`    | the namespace's declassify role       | the rows carrying a removal entry of it that lapsed, with why                                                                                           |
| `target_counts`     | the target's admin                    | how many of its rows the caller does not read                                                                                                           |
| `declared_complete` | the target's admin or declassify role | its writes declared complete, with the namespaces their runs read that the label left out                                                               |
| `external_content`  | the same                              | its writes of external content by writer and day, and one writer's day                                                                                  |

A title is served only for a row the caller's own label scope admits, and a row's id never
names its content; a label namespace or a cited item is named only when the caller reads
it, and the rest are counted. A document whose address a read leaves out (a copy of an
assigned source whose connection nobody verified within the bound, or a native source's
document while its withhold applies: `copy_freshness`) is listed, in a dry run too, as a
row the caller does not read, and a cited one is counted. A Declared complete row names
the namespaces of its label whose declassify role the caller holds, which its Declassify
drops. Removal lapsed lists a row for an entry that lapsed in the row's own target: one
entry can lapse in one target, where the default label was narrowed, and still hold in
another. The audit log is read by namespace, from at most 90 days back: one target, a
page's targets, or the review targets the `namespaces` view lists. The `namespaces` view
runs a fixed number of statements whatever it lists. Its `pending` counts what each role
reviews: a label namespace's runs of labelled rows, a target's runs of Declared complete
writes. A row's cited items are those its last `memory.set` or `knowledge.upsert` sent.
They are read from the page's oldest version, then, for the rows whose write that read did
not find, from when what they hold was first written (a memory's key, a document's
revision), so a later version of the row, such as a declassify, keeps them; a row last
written by either op more than 90 days ago shows none.

With `declassify_review` on a target, the worklist kind `labelled_output` lists one item
per run of its labelled rows to each label namespace's declassify-role holders, however
many of the run's label sets hold that namespace, waiting since the run's oldest such
row, and one per run with Declared complete writes since the run's last review to the
target's admins and declassify-role holders. A memory row or a block waits from its
version's write (`updated_at`), so a later version of it restarts its wait: a revision, a
lock, or a declassify of another of its label namespaces. A document waits from its
revision's ingest. A working namespace lists none. Each read of the waiting runs takes
the longest waiting first up to a bound, and the read of the review targets' label sets
stops at one too, as does the read of the org's label namespaces and shadowed targets,
where a shadow's person entries take one place however many people they name; past any of
them the kind answers `capped` and its count is a floor. Each `label_upkeep` pass first
counts the items of every org, whoever reviews them, and the age of the oldest
(`loom.governance.labelled_awaiting_review`, `..._oldest_s`), in at most half of the
pass's time, so the recount of the removal summary always has the rest. It leaves out an
org that is suspended, being deleted or deleted, whose items nobody can clear, and counts
nothing while the cell's gate is shut. The gauges
publish a whole sweep of the orgs: one the pass's share does not finish goes on in the
next pass after the last org counted, and one left unfinished for over an hour starts
again. The gauges are reported for an hour after the last whole sweep, so while a sweep
takes longer they are absent and `LoomLabelledReviewBacklog` has no data. An org whose
count fails is read once more while the pass's share has room; one still not counted is a
failed leg of the pass, so one that keeps failing shows in the worker's failures, and it
ends its sweep, which publishes nothing, as a sweep missing an org would read as a smaller
backlog; the next pass starts a new sweep.
`LoomLabelledReviewBacklog` fires once one has waited 7 days. `whoami` answers
`declassifies: true` only to a caller with labelled outputs to review.

A read served a labelled row (`memory.get`, `memory.get_by_id`, `memory.list`,
`memory.bulk_get`, `knowledge.get`) answers its `label`: the label namespaces, whether
the label holds a person's entry, and the lapsed removals whose namespace the reader
reads, each with why.

## Erasure

A namespace erasure names each namespace's shadow beside it (`saga_steps.erased_scope`),
so every namespace step and census count reaches the shadow's rows. Its first step,
`namespace_incarnations.bump`, records each named namespace's new incarnation: the second
the erasure was recorded times 10^9, also the row's version, so a resumed run writes the
same row and a replayed older erasure never takes a newer one back. A label entry of an
earlier incarnation is then held by no reader, whatever later steps leave. The erasure
ledger records whole seconds, so two erasures of one name recorded in the same second
share an incarnation: a label entry written between them is still held after the second.
`label_state.delete` deletes the namespaces' label sets and removal entries and the named
namespaces' label settings, so a later owner of the name inherits none, and the item sets'
rows of each erased mirror, so every label set that carried one of its items loads short
and is read by no one; `pg_label_state.delete` deletes the Postgres twins. A privacy
removal's whole purge of a document retires each item set that holds it and then deletes
the item rows that name it, by its mirror (`document_purge.purge_documents`, in Postgres
under its memory authority), so every label set that carried it is read by no one, even
once a document is written at the address again and a write cites it
([per-item entries](#per-item-entries)); a purge below a live head keeps them. A row of
another namespace labelled
with an erased namespace's earlier incarnation, or carrying a removal of it, is held by
no reader once the incarnation moves, and the erasure reaches it as it reaches a derived
row. `labels.label_reached_rows` answers what it reaches: each shadow holding a label set
with an entry naming the erased name, and each target, with its shadow, whose summary
holds a removal entry naming it, at every incarnation below the one the erasure writes, so
a later erasure of the name still reaches what an earlier one left.

Who may erase those rows is the requester's reach, read at request time since a step runs
with no token: `begin_erasure` stores `labels.reach_plan` in the request row's `detail`.
The plan admits every reached row with auth off or for an org-wide admin; otherwise, for
each reached namespace whose target the requester administers, the label set ids of its
rows the requester's label scope reads (0 for a target's own rows; of a shadow's sets, the
first 50,000 the scope loads, `namespace_labels.SETS_READ_MAX`), at most
`label_removals_max` of them. An admin check of a reached target that cannot be read
refuses the erasure with a retryable 503 `grants_unread` before any saga starts, and so
does a reached shadow whose label scope is `shadows_unread`: its label sets, or the grant
of a namespace one names, could not be read, so the scope may lack a set the requester
reads. Every run and replay of the saga erases by the plan, so the plan never leaves out a
target or a set because a read failed. Postgres's ledger row keeps the request row's
`detail` as the saga registered it, so after a restore of either store `loom reconcile`
runs the step again with the same plan, and the reached rows the restore brought back go
again; the step marks nothing in the ledger row, since its Postgres and ClickHouse deletes
are one step. The step `label_reached.erase`, right after `namespace_incarnations.bump`,
first deletes the admitted Postgres heads under its authority, each with every revision
(`steps_pg.delete_pg_reached`), whose delete waits out every publisher that may still land
a copy in ClickHouse. It then deletes the admitted rows from every table that carries the
label columns (`steps_labels.REACH_TABLES`), and a key whose latest version is admitted
goes whole, every version in its head, history and dependent tables
(`steps_labels.FAMILIES`), as the Postgres head does: deleting the reached version alone
would serve an older one again. A skill, whose reads fold every act and hide the skill
while one act is hidden, goes whole once the plan admits one of its acts and leaves none
of those the erasure reaches. A key whose latest version the plan leaves keeps it: its
admitted older versions go from ClickHouse, while a Postgres head keeps every revision,
which the journal holds until its horizon drops them. Each such version carries an entry
of the erased name's earlier incarnation, which no reader holds. A thread keeps its row:
the row carries removals for its title alone, the one text it derives from its turns,
while its metadata and run are the thread's own. So a reached thread's title is blanked
with its removals (`steps_labels._untitle_threads`): under the ClickHouse authority a
newer version with no title is written first, a page of threads at a time, then the
reached versions go; under the Postgres authority the head is blanked in place, in pages,
whose publication carries that version, and once every publication that may still send a
titled version read before the blanking has passed its lease, the reached versions of the
projection go. The titler titles the thread again from the turns left if one of them falls
within its window (`LOOM_CONVERSATION_TITLER_WINDOW_HOURS`) and enough of them are live
(`LOOM_CONVERSATION_TITLER_MIN_TURNS`); an older thread stays untitled.

Documents go last. A document whose latest version the plan admits goes through the
document steps as a released hold's do (`hold_waits.run_page`), a page at a time, which
take every version of the address with its chunks, postings and original. Those steps
delete by address, so each page's stored versions are read again first, sequentially
consistent: a document with a version the step's first read did not find is taken by the
versions read alone, its newer version staying, while a version written after the page's
read still goes with the page. One whose latest version the plan leaves, or does not
reach, keeps that version and loses its admitted versions alone
(`label_reach._erase_versions`). First go the originals no other stored version of the
namespace names, through the document steps under a filter that names those originals and
no document (`steps_labels.taken_originals`, `hold_waits.run_originals`). Then go each
version's chunks and postings, then its vector copies (`loom.chunk_ivf`), as the document
step `chunk_ivf.recentre` takes a document's: once no fill that read its chunks can still
write one, every cluster of the namespace's copy moves to the mean of its rows left under
the clusters lease, and the rows go. Then go the rows of each revision that no version
left holds, through the purge of named revisions (`speaker_documents.purge_revisions`):
its parse, turn map, held values, anchors, datasets, extractor audit samples and published
copies. A version that shares its revision with one that stays holds that one's text,
which stays. Each version's rows of `loom.documents` go last, since a rerun reads the
versions from them. A document a hold covers stays, with a `label_reached` wait row of the
erasure that carries the erasure's reference and whose `decision_keys` name the versions
the step would take (`version:<n>`; such a row names no decision). A derived shadow holds
no hold of its own: every target of its target's holds keeps its documents, here as in the
target's own erasure ([legal holds](legal-holds.md)). Once no hold keeps the document, the
release leg reads its stored versions and takes the named ones
(`label_reach.release_reached`): the whole document when no other version is stored, and
the named versions alone when it was written again during the hold, since the release
cannot judge a version the step never read; a version written after the release's read
goes with a whole document. Their vector copies go at the leg's index rebuild, which keeps
the row waiting until they are gone, as for every other runner. Meanwhile the receipt
counts the document in `held_skipped` and `waiting_on_holds` for a caller who reads the
holds of its namespace, a shadow's document under its target. The memory index of each
namespace that lost a row, and the document index of each that lost a document or version
with vector copies, are built again at their next audit; the document index's rebuild is
asked for once the documents are gone, also when the step stopped part way, since a rerun
no longer finds them.

The reached rows a scoped plan does not admit stay, and are counted into `detail` as
`label_outside`: each version its table keeps once merged (a key's versions in one
partition count as their newest, a document's versions of other months each), each link
once, in `item_links`, less the versions a held document's wait row names, which its
release takes. `erasure.status` answers the count as `derived_outside_scope`. An org
admin's later erasure of the name erases those rows. A rerun recomputes the same rows
whatever merged since, and the residue census counts the scope alone, since those rows live
outside it.

`namespace.delete`, which keeps the data for a restore, moves no incarnation. A user
erasure deletes the label sets that hold a person entry of the user, plain, kept or in a
bot's form, in any case, under any spelling the directory ties to the user (an entry
declared under an address too), in both stores; a run's read of a person entry names that
person among its `subjects`, so the same erasure reaches it. A run's item reads go with
their mirror's namespace erasure, the user erasure of a person they were read as or for,
and their session's erasure; a privacy removal's whole purge of a document deletes the
item reads of its address, by `item_bloom` in ClickHouse and by `run_read_items`'
namespace index in Postgres (`pg_run_read_items.delete` takes the other scopes there).

## Rolling upgrades

The migration that adds the columns refuses to run while a namespace whose name ends in
`~derived` is registered or holds live rows (`prechecks.no_shadow_names`): once this build
serves, no request reaches such a namespace, and an erasure of the name before `~derived`
would erase it too ([rolling upgrades](rolling-upgrades.md), rule 671).

During an upgrade a build that does not know the columns writes version rows without them.
Before any build writes a removal entry or a default label, every live build carries the
columns and reads the settings (`label_scope.LABEL_READER_MIGRATION`), so an older build
refuses a namespace with a default label instead of serving it. A write whose label names
a namespace waits until every live build runs the run-reads migration
(`label_scope.LABEL_MIGRATION`); until then it is refused 503 `OVERLOADED` with reason
`rollout_incomplete` and `retry_after_s` 30, and nothing is stored. A write whose label
only removes namespaces waits for the reader migration the same way. The build before this
one runs the run-reads migration too, so this build stores labelled rows while that build
still serves. That build computes no label: it names the label fields in `ignored_args`
(`labels`, `derived_from_run`, `derived_from_complete`, and `derived_from` on the memory
writes) and stores the write unlabelled in its target, where every reader of the target
reads it. Its answer has no `label_checked`, so the SDKs report the fields as not applied
(`server/operations/applied_fields.py`). It serves no shadow row, since it leaves every
shadow out of each read, so a row this build stored labelled stays hidden from it. Its
conflict resolver, which skips no shadow, finds no shadow row to judge, since this build
flags none and leaves none owed.

A token from a build before this one names no credential kind, and its writer rules are
read from its other claims; a build before this one ignores the `ck` claim. Such a build
admits no person entry, so it serves no row that carries one, and reads no person's run:
turn `label_person_writes` on once every replica runs this build, since an older one
stores a person's write there without its run's reads. It reads a person entry this build
recorded in a run as it reads a namespace's entry, with `#0` after it, so a bot's write it
serves from that run carries `user:<p>#0` or `user:<p>/<bot>#0`. This build reads either
as P's entry for a user erasure and for a write that cites the row
(`label_scope.person_of`); P reads the row only through the bot form. A user erasure that
a build before this one runs finds only the plain person entry, so it leaves a label set
that holds the user's entry in a bot's form, which a write of this build stored, and its
census does not count it: run a user erasure that ran during the rollout again once every
replica runs this build.

The build before this one stores a bot's write that declares nothing after reading
nothing, on a stable op, unlabelled in its target, answers `label_checked: false` with
`label_unchecked_reason`, and counts it in `loom.write.derivation_missing` with no
`outcome`; this build refuses it. The row the older build stores has the shape of any
unlabelled write, which this build reads as it reads the others, and the counter's sum
covers both.

A working-memory write whose label names a namespace also waits until every live build
reads a block under both names (`label_scope.LABELLED_BLOCKS_MIGRATION`, a marker
migration): until then it is refused 503 `OVERLOADED` with reason `rollout_incomplete`,
and nothing is stored. A build below that migration, after a rollback to it, reads a
block by its key (`working_memory.get`) and writes it under its target alone. Over a block
stored in the shadow it finds the target's tombstone, or no row under Postgres: its
`append` stores the addition alone, its `replace` answers 404, and each write it stores is
unlabelled, under the target, and newer than the shadow row. A reader of both names on
this build is then served that newer row, and this build's next write retires the shadow
row, so the shadow's earlier text is lost. On ClickHouse, such a build that runs
`label_scope.LABEL_MIGRATION` takes the label condition in its render and scratchpad
reads: they also serve a shadow row the reader may read, beside any live target row of
the same key, so after such a write its render can serve two blocks under one key. Do not
roll back below that migration once a working-memory block is stored in a shadow:
`loom doctor --rollback-to` names each such block (`rollback_labelled_blocks`). No row
reaches a reader its label leaves out.

A build that does not run migration 420 (`label_scope.DERIVED_LABEL_MIGRATION`) drops the
label columns of a derived row it rewrites: an entity summary, a community, a thread, a
link, a facet or a derivation record. Until every live build runs the migration, a
derivation leaves out every row that carries removals, so no derived row needs them. Such
a build has no `label_reached.erase` step, and a namespace saga it resumed would complete
without it: until every live build runs the migration, a `namespace` or `namespace_list`
erasure whose reach names another namespace answers 503 `OVERLOADED`, reason
`rollout_incomplete`, and starts no saga; one that reaches none runs at once. The reach is
read from the label state, which outlives the rows an earlier erasure deleted, so such a
name waits for the rollout too.

A build before `label_scope.PER_ITEM_LABEL_MIGRATION` reads a label set by its entries
alone, so it would serve a row whose label carries items to every reader those entries
admit: `loom doctor --rollback-to` refuses a rollback below that migration while a
shadow row's label set carries items, and under the Postgres memory authority while any
label set carries items.

A build before `label_scope.PER_ITEM_MIGRATION` records no item read: until every live
process runs it, no process records one. A mirror that a write's run or cited run read,
with no item entry of that mirror under that run, is named in `mirror_without_items`; one
only a bot's token run read is not ([per-item reads](#per-item-reads-and-attribution)).
`isolates_contexts` is refused until then, and the tokens of a bot registered with it are
refused by that build until they expire (`loom doctor --rollback-to` names each such
bot).

`ops.capabilities` and `GET /v1/whoami` answer `write_labels: "enforced"` once every
live build labels each write that computes a label, that is once each runs the
working-memory gate (`label_scope.LABELLED_BLOCKS_MIGRATION`), and `"pending"` before. A
client built with `require_write_labels` sends an op the registry marks `stores_content`
only once it reads `enforced`, from the `STORES_CONTENT` table each SDK generates; before,
the call fails with the SDK's not-applied error, naming `write_labels` with nothing stored
([upgrades](../operations/upgrades.md)). Those ops, `memory.set`, `memory.pin`,
`knowledge.upsert`, the working-memory writes and the bulk writes (`memory.bulk_set`,
`memory.import`, `knowledge.bulk_add`), are the writes that compute a label: every other
write of content, such as `knowledge.add`, `memory.update` and `memory.update_by_id`, is
stored unlabelled whatever the option. A build at the
label-write migration (`label_scope.WRITE_LABELS_MIGRATION`) labels the other writes, but
names the label fields of a working-memory write in `ignored_args` and stores the block
unlabelled, a block sent with no label field included, so while such a build serves this
build answers `"pending"`. That build answers `"enforced"` itself once every live build
runs the label-write migration, and an SDK keeps `enforced` for the client's life: during
an upgrade from that build, a client whose first read reaches one of its replicas sends
working-memory writes from then on, and one that lands on such a replica is stored
unlabelled. Finish the upgrade before relying on `require_write_labels` for
working-memory writes, or send a label field, which such a replica names in
`ignored_args`, so the SDK raises its not-applied error with the block stored. A build at
the working-memory gate that computes no label for a bulk write's entries answers
`"enforced"` as well, and so does this build beside it: during an upgrade from such a
build, a bulk write that lands on one of its replicas stores its entries unlabelled.
Finish the upgrade before relying on `require_write_labels` for bulk writes, or send a
label field on each entry, which such a replica drops and answers no `labels_applied`
for, so the SDK raises its not-applied error with the entries stored.

An op that is not read-only refuses an unknown `dry_run` or `preview_sha256` argument with
422 `UNKNOWN_ARGUMENT`, naming the keys in `ignored_args`, and changes nothing
(`server/transport/arg_check.py`). A client that sends a dry run to a replica that does
not know it gets a refusal, never a real write. A read-only op still serves and reports
the key.

An audit row without `row_labels` is served to every reader of its namespace as stored. No
release stores a labelled write before the first release after 1.4, which also writes
`row_labels`: 1.4 ends at migration 119 and computes no label, and the upgrade from it is a
full stop, so no 1.4 process reads an audit row that holds `row_labels`
([rolling upgrades](rolling-upgrades.md), rule 825). For the same reason no 1.4 process
writes the ledger row of a request that touched a labelled row, or stores the answer of
one, and a stored answer without `touched_labelled` is of a call that touched none
(rule 889).

Do not roll back below this release once a row carries `reach_removed` or a setting names
a default label: an older build drops the columns from the rows it rewrites and serves
the namespace ([upgrades](../operations/upgrades.md)).

## Related

- [Sharing](sharing.md): grants, collections and reading for an audience.
- [Storage layout](storage-layout.md), [rolling upgrades](rolling-upgrades.md).
- [Security](security.md): the gate and restricted namespaces.
