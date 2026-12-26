# Entity identity

Which stored entity names a read treats as one entity, and how a person corrects it. This page
explains the two layers identity is made of, how a read combines them, how `entity.decide` records
a decision and `entity.history` lists them, and how the dashboard drives both. It then describes
entity kinds, the identity records a namespace keeps for each, how a mention of an entity address
resolves to them, and how the suggestion pass proposes pairs for an admin. Caller behaviour is in
[a name's cluster](../features/entity-graph.md#a-names-cluster) and
[correcting identity](../features/entity-graph.md#correcting-identity).

| Term         | Meaning                                                                                                                            |
| ------------ | ---------------------------------------------------------------------------------------------------------------------------------- |
| Name         | A stored entity name, in its canonical form (`canonical_entity_text`). Rows store each name as written.                            |
| Map row      | One row of `loom.entity_canonical_map`: a name points at one canonical name, its head, or at itself.                               |
| Star         | A head and the names that point at it.                                                                                             |
| Decision     | One person decision in `loom.entity_decisions`: `same`, `different` or `not_entity`, in force until revoked.                       |
| Cluster      | The names a read treats as one entity: stars after the cuts of `different` decisions, joined by `same` decisions.                  |
| Display name | The name a cluster is shown under: the `keep` side of its newest `same`, else the head of its star with the largest summed degree. |

## Two layers, combined on read

The machine layer is the alias map. The resolver (`server/memory/app/entity_resolution.py`) maps a
name once, when a write first brings it: it joins a stored name its blocking keys
(`loom.entity_name_keys`) make a candidate, or maps it to itself. It never rewrites an existing map
row. The person layer is the decision log. A read combines the two for the names it gathered and
nothing else. No combined state is stored, so a revoke is exact, a decision needs no rewrite of any
memory or graph row, and an erasure cannot leave a wrong cluster behind.

`loom.entity_decisions` is a `ReplacingMergeTree(version)` keyed `(org, namespace, name,
decision_id)`: one row per name a decision names, so a read by name is a primary-key read. A revoke
inserts a new version of each row of the decision. The table also holds the one-time pass's
`upgrade_separated` entries and its `pass_summary` row, which change no read
([the one-time identity pass](../features/entity-graph.md#the-one-time-identity-pass)).

## The gather

`server/memory/app/identity.py` gathers the identity of the names a read asked for. Each round
reads, concurrently, the forward map rows, the members that point at a gathered name (the
`by_canonical` projection of the map) and the decisions naming the round's new names. Canonicals,
members and `same` decisions add names; rounds repeat until no name is new, or until 1,024 added
names or 8 rounds cut the gather, which then reads the `not_entity` decisions of the names no round
read and marks the answer `identity_capped`. The whole gather runs in a 50 ms slice
(`LOOM_LATENCY_BUDGET_MULTIPLIER` scales it); a read error or the end of the slice answers each name
as written with `identity_unavailable` in `degraded`. A namespace whose graph the request reads
none of, because a removal of the namespace lapsed for it or its removals could not be read
(`graph_support.withheld`), gathers nothing and answers each name as written: the map holds the
names of rows the request may not read ([labels](labels.md#derived-rows)).

The algebra (`server/memory/domain/entity_identity.py`, pure) then:

1. follows each name's map rows for at most three hops and folds back (`star`), stopping before a
   join the identifier gate refuses, so a chain a race left still reads right;
2. applies each `different` in decision order: of two names that read one head, the one that is not
   the head leaves alone (`cut`);
3. joins clusters by each `same` in decision order, unless a `different` in force would end inside
   the union: a `different` always wins (`clusters`);
4. marks the names a `not_entity` hides; they stay in the structure, so the other members of a
   partly hidden cluster stay one cluster.

A read matches at most 256 names of a cluster, the asked name first. Names a result reaches that
the gather never read (a walk's far sides, the taxonomy's community names) are checked for
`not_entity` in one more read (`hidden_among`).

## Reading a decision just made

A plain read on ClickHouse can miss a row another replica inserted a moment earlier. `entity.decide`
lands the namespace's identity key before it inserts its rows. Every read of decisions reads the
keys of its namespaces once, concurrently with its first round; where a key landed within
`LOOM_CH_READ_YOUR_WRITES_WINDOW_S`, that namespace's decisions are read again, and in later rounds,
with sequential consistency. A read that starts after `entity.decide` answered therefore shows the
decision on any replica. Map reads stay plain. `namespace.taxonomy`'s kept answer is keyed by the
namespace's decision version, so a decision makes the next call compute it again.

## `entity.decide`

`server/memory/app/entity_decide.py` validates the names, then gathers both with every statement
sequential (a strict gather: an unreadable identity, or that of a namespace whose graph the
caller reads none of, answers 503 `identity_unavailable` and writes nothing). The checks read
the clusters it gathered: `identifiers_differ` for two commits or versions,
`identifier_mismatch` unless acknowledged, the decisions in force a `same` or a `different`
would contradict (409 with `blocking_decisions`), and a capped gather (409
`cluster_too_large` for `same` and `different`). The preview compares the clusters with and without
the decision (`with_decisions`) and counts, concurrently within 150 ms, the facts and memories per
name, the single-valued values that stop being current, the entity types and the rows a separation
cannot reach; a count the slice ends before is null and named in `preview_incomplete`.

A commit writes its audit row, lands the identity key and inserts the decision rows under committed
insert settings, bounded by 5 s so they land inside the read-your-writes window. The decision id is
a UUIDv5 of the org, namespace, kind, names, `keep` and generation (how many decisions of that kind
those names have had), so a retry or two admins at once write one decision and a decision revoked
and made again gets a new id.

The op's declaration names where a namespace admin decides identity (`Operation.refused_instead`).
The shared role gate (`gates.authorize`) ends its refusal with that text when the caller reads the
namespace (`authz.reads_for_wording`), so the HTTP 403 and an MCP role refusal carry it alike. A
caller the gate keeps out of the namespace gets the refusal unchanged, so it learns nothing about
the namespace. MCP keeps the op off (`OP_NOT_ON_MCP`), and its refusal builds its text from the
same field.

## `entity.history`

By `entity`, it answers the name's cluster (at most 50 members, the asked name first, then by
degree, with `members_total`), the decisions naming any name of the cluster, the automatic joins
the algebra placed in a star, each with the person decision in force that applies to it
(`join_decision`), and the upgrade's separations. By `prefix`, it reads the name keys of whole
names and of path segments and words, ranks whole-name matches first and then by degree, and
gathers the top 20 to list each one's other members. Without either, it pages the namespace's
lists: decisions by `(name, decision_id)`, separations by the same key with their per-reason counts,
and joins lowest confidence first within one window of the map. Each list pages with its own
position in one `next_cursor`, signed with the filters it was made under, so paging or filtering one
list never moves another.

## The dashboard

`frontend/src/api/entity.ts` holds the calls; `frontend/src/lib/entityIdentity.ts` holds every word
the surfaces print and the list merge, pinned by its test.

| Surface               | File                                 | Reads and writes                                                                                                             |
| --------------------- | ------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------- |
| Identity section      | `views/explorer/IdentitySection.tsx` | `entity.history entity` on selection; the decision dialog for each control                                                   |
| Graph search notices  | `views/explorer/notices.ts`          | the walk's `identity` block; `entity.history entity` for **Revoke all**                                                      |
| Entity chip           | `components/EntityChipIdentity.tsx`  | `entity.history entity` when the popover opens                                                                               |
| Decision dialog       | `components/EntityDecisionModal.tsx` | `entity.decide`: the dry run, then the commit; a batch runs each name's, 4 at a time, 50 names at most                       |
| Name picker           | `components/EntityNamePicker.tsx`    | `entity.history prefix` with `only: "matches"`, from 2 characters, 200 ms after the last keystroke                           |
| Entity identity panel | `views/EntityIdentityPanel.tsx`      | one `entity.history` call per list, `namespace.taxonomy` for the Names list under 2 characters, `memory.health` for the pass |

The dialog is a lazy chunk. Every surface that records decisions mounts a host for it
(`components/entityDecisions.tsx`); a toast's **Revoke…** tells the surface that raised it only
while that surface's host is mounted. One that outlives its surface opens in the newest host still
mounted, or else on Settings → Structure, and the Entity identity panel reads its lists again after
such a commit it hosts. Controls ask `callReason` (`entity.decide` is an admin's op,
`entity.history` a viewer's), and an `UNKNOWN_OP` or `SCHEMA_PENDING` answer from a server a release
behind turns them off with the rollout line. A commit made from one of the panel's lists patches its
rows from the answer, then reads the list's first page again behind them and merges it by the list's
order (`mergeReRead`): shown rows up to the answer's last position give way to the answer's, later
rows stay, and **Show more** keeps the cursor of the furthest row shown. A batch sends only the names
whose dry run is not already in force, and counts and offers to revoke only the decisions its
commits applied. After a commit in the Graph, the canvas walks again (`afterDecision` in
`views/explorer/notices.ts`) from the current seed, or from the node it lands on when the seed was a
name of the changed cluster: the joined node after a `same`, the node the Inspector showed after a
`different` or a revoke, and what is left of the node after a `not_entity`, or nothing once every name
of it is hidden. In path mode the path is read again and selects the same node when the path holds
it.

## Entity kinds and records

An entity kind is namespace data: an accepted `entity_type` entry of the namespace's ontology whose
`entity` field holds a spec. `namespace.register_ontology` takes it on an entity type only
(`field_not_allowed` on a relation), and only for a name an entity address can hold: lower-case
letters, digits and underscores, starting with a letter, at most 64 characters
(`kind_name_invalid`). The spec is stored as JSON in `loom.namespace_ontology.entity_spec`; a
register that omits `entity` keeps the stored spec, and `null` clears it. The spec
(`EntitySpec` in `server/memory/domain/entity_kinds.py`) holds patterns and field names, never a
value:

| Field                 | Meaning                                                                                                            |
| --------------------- | ------------------------------------------------------------------------------------------------------------------ |
| `key_pattern`         | The RE2 pattern every key of the kind matches in full.                                                             |
| `names`               | The record fields that hold display names.                                                                         |
| `match_keys`          | The verified keys records are joined by, each `name` and `contact`; a contact key is an email-like identifier.     |
| `context`             | The attributes a tie between records is broken by.                                                                 |
| `identity_attributes` | The other attributes that identify a record. A record stores these and `context`, nothing else.                    |
| `tie_rule`            | `context`, one of the context attributes, and `window_s`, the lead in seconds the newest tied record needs to win. |
| `suggest_min_score`   | The lowest name score a suggestion is made at, 0.5 to 1.                                                           |
| `person`              | The kind's records are people.                                                                                     |
| `live`                | `registration`, `operation` and `key_param`: the live operation a read of a record carries as the call to make.    |

A register checks the whole spec and answers 422 with the first refusal's `reason` and `field`
and every refusal in `refusals`: `key_pattern_invalid`, `field_name_invalid`, `duplicate_name` (a
field declared twice), `contact_attribute` (a contact key stored as an attribute too),
`contact_needs_person_kind`, `tie_context_undeclared` and `person_needs_contact_key`. A build that
cannot read a stored spec leaves its kind out, as one with no spec, and logs a warning on each
snapshot it builds. Each process caches a namespace's specs and each kind's namespaces for
`LOOM_NAMESPACE_ONTOLOGY_CARDINALITY_TTL_S`, and a register clears only its own replica's caches,
so a changed spec reaches another replica's writes and reads once that time has passed.

`loom.entity_records` holds the records, a `ReplacingMergeTree(version)` keyed
`(org, namespace, kind, key)`. A record's address is `entity:<kind>/<key>`
(`server/knowledge/domain/addresses.py`). One origin owns each key: a catalogue's operation
(`catalog:<source>/<operation>`) or an identity stream (`stream:<source>`).

A catalogue's origin is an [entity catalogue](../features/knowledge.md#entity-catalogues): a
live source's approved spec declares which columns of one of its operations hold a record's
key, names, aliases, match keys and identity attributes, and the `entity_catalog` worker
(`server/knowledge/workers/entity_catalog.py`) runs it under the registration's service
identity. A run keeps only the declared columns of its live call's rows, builds the records
with `record_input` and writes them through `put_records` as the pipeline actor
`process:entity-catalog`, holding a lease per catalogue across the live call and its commit.
Its state (counts per partition, the last failure's code, the times of the last attempt and
the last accepted run) is a `loom.code_index_state` row keyed
`entity_catalog:<source>:<operation>`. A second lease spans the commit: the state row read
again with sequential reads, the removal guard, the records write and the state row write. A
failed live call changes no record; a write that fails part way may leave some of its chunks of
records written and the state as it was, which the next accepted run completes. Either failure
waits for the next refresh. The removal guard judges each partition's count against its last
accepted one: a partition that shrank past `LOOM_KNOWLEDGE_ENTITY_CATALOG_PARTITION_KEEP_RATIO`
is held, and the run applies only the partitions it accepted, retiring their records it no
longer returned ([a held partition](../features/knowledge.md#a-held-partition)). A kind's `live`
binding is checked against the registration's approved spec when a register sets or changes it
(an operation with an `audience`, or whose key parameter is not a string, is refused, since every
reader of a record is handed it with the key); a register that sends the stored binding again,
or a spec without `live`, keeps it unchecked. A later spec that gives the bound operation an
`audience` is refused, and a read of a record (`entity_read.served_records`) carries the binding
with the record's key as the parameter, never running it.

The caller builds each record with `record_input`, after loading the entity hash key: the key,
trimmed, matches `key_pattern` and holds no contact (`contact_in_clear`); attributes are the
declared ones only (`attribute_undeclared`). A contact match value is kept only as its person key
and match key. Any other match value is kept as its match key, and its address
`entity:<kind>/<value>` becomes the record's lookup alias. A name, alias or non-contact match value
that holds a contact is dropped and counted. `server/memory/app/entity_records.py` then writes a
batch of one origin's records of one kind:

1. It waits until every live replica runs migration 325 and writes links (503
   `rollout_incomplete`), and loads the entity hash key.
2. It refuses a mirror's or code store's namespace (`namespace_kind`), a kind with no spec
   (`kind_unknown`), an origin of another form (`origin_invalid`), an actor that is no
   pipeline's own (`actor_invalid`: an erasure finds a record by its person keys, never by its
   actor, so a principal stored on one would outlive its person's erasure) and more than 50,000
   records (`limit`). A person kind's records wait until every live replica runs migration 391,
   which [erases](#erasure) them (503 `rollout_incomplete`).
3. It holds the cluster lease of the kind in the namespace from here to its last insert, so two
   writes of one kind never interleave: of two origins writing the same new key, the second
   reads the first's row. A write that finds the lease held past 30 seconds answers 503 with a
   retry hint.
4. The newest row of each key is read with decision settings. A key another origin owns live is
   refused and named; a live row of the same origin with the same digest (a hash of the
   identity content) is left as it is; every other record is written. A record that takes over a
   retired key keeps its first sighting.
5. Each chunk of 5,000 records asserts its alias rows first, through the link writer, owned by the
   record's address: each declared alias as `external_key` and each lookup alias as
   `lookup_form`. The record rows follow. When the batch holds a person's contact, each chunk
   first reads the namespace's keep-out entries again and compares them with those the
   records were refused by: when they changed (an erasure started meanwhile) the write answers
   503 with a 30-second retry hint, and when they cannot be read, 503 with a 60-second one. The
   chunks stored before the stop stay written.

Before the lease, each record is checked against the spec the write read, which may not be the
one the record was built from, and against the form `record_input` builds, whatever built it: a
key not in the form its address holds or that the key pattern does not match, a record past one
of `record_input`'s bounds, an attribute or match key of a name the spec does not declare, a match
key that is no keyed hash, a person key that is not the hash of one of its contact match keys, an
alias not in canonical form or of another kind, or a contact in any value stored in clear is
counted as `spec_mismatch` and not written. A record holding a contact of a person a speaker erasure
keeps out of the namespace (an active keep-out entry names its email hash) is counted as
`person_excluded` and not written; a write that cannot read the namespace's keep-out entries before
its lease answers 503 with a 60-second retry hint and writes nothing. A key given twice in one batch
is counted as `duplicate_key`. The answer counts what was written, what was unchanged, what was
refused by reason (`foreign_origin` included) and what was dropped.

### Retired records

A catalogue's write names the partitions it applies. Under the kind's lease, once its rows are
written, it reads the origin's live records in key order, 50,000 at a time (key and partition,
with decision settings), and retires each one stored in an applied partition whose key
the snapshot no longer holds in any of its partitions: a new version of its row with
`state = 'retired'` and `retired_at`. Its version comes from the application's clock, as
every live version does, and passes the live row's, so it replaces the row under `FINAL`
whatever ClickHouse's clock says. A key that moved to another partition stays live, and a
held partition's records are left as they are, however many the other partitions gain. A
retired record stays readable for
`LOOM_KNOWLEDGE_ENTITY_CATALOG_HISTORY_DAYS` days (default 180), so an old mention still
resolves, and a record the snapshot returns again is written live with its first sighting.

A catalogue no approved spec declares any more is marked removed and its live records retire at
once, in pages under the kind's lease, with the removal time as their `retired_at`, so no record
outlasts the catalogue's window. After the run that applied, and on the worker's pass for
a removed catalogue, the records of the origin retired before the history window go, in batches
of 2,000 keys under the kind's lease: the alias rows each record owns are tombstoned up to its
retired version by the link writer, as the catalogue actor, and a lightweight delete takes every
version of each key up to that version. Every write of the kind holds the same lease, so no key
is written again between the read and the delete, and a version past a key's own cut would stay
all the same. A pass that removes nothing marks the removed catalogue `purged`, never read
again, only once the origin holds no retired record at all, in the window or past it: the window
ends on ClickHouse's clock, which may lag the worker's.

## The entity hash key

No entity table holds a contact identifier or a match value in clear. Each is stored as an
HMAC-SHA256 under the deployment's entity hash key (`server/core/keyed_hash.py`), under a separate
label for person keys and match keys, so a value never hashes alike under the two:

- a match key is `<name>:<hmac of org, name and the value trimmed and case-folded>`;
- a contact's person key is the HMAC of its person hash, the one erasure computes for the address,
  so a person erasure can find the person's records by key; its match key is `<name>:<person key>`.

The key is 32 random bytes. The first boot, or the first write that needs it, draws it under the
`entity.hash_key` cluster lease and stores it sealed under the current seal root in
`loom.entity_hash_key`, one row (`server/memory/app/entity_key.py`). Every process loads it at boot,
and every caller that hashes loads it first, so a boot that could not load it is retried by the
next write. A replica that finds the lease held answers 503 with a retry hint. A stored key that opens
under none of the roots the process holds is refused, never replaced: a new key would orphan every
stored hash. `loom secrets reseal` reseals the row under the seal target, under the same lease, and
never changes the key. A leaked key exposes only what an unkeyed hash would: each stored hash
becomes as strong as an org-salted hash of its value, the strength of the person keep-out entries,
so a reader of the tables can test a guessed value but still reads none.

## Person identities

A turn map's participant can hold a person identity: the sorted person keys of its own
verified identifiers (`Participant.person_keys`), never one found by a name. The map's
participant list holds each participant's keys, and the row's `person_keys` column, with
its index `idx_person_keys`, their union, which only a speaker preview reads. A key is
drawn from an email's person hash, as a record's contact key is
(`server/memory/domain/person_identity.py`, `email_keys`), so a participant and a person
record that hold one verified email share its key, and the email hashes a stored speaker
scope holds give the keys of the clear emails (`saga_steps.scope_entity_keys`).

A sync write identifies each participant by its own identifiers alone
(`server/memory/app/person_identity.py`, `identify`):

- Its email, when the composer marks it verified (`Participant.email_verified`): a chat
  member's email that the workspace's member directory says the member confirmed, or the
  email of a meeting store's participant row that carries the store's user id. An
  unconfirmed directory email is only what a profile shows, an uploaded transcript's email
  is its uploader's claim, a meeting export names no account, and a mail header's address
  is unattested, so none of them is verified.
- Its upstream account id, for a participant the speaker erasure matches by that id (an
  upstream author id, such as a chat member id): the contact keys of the person record the
  writing source's own identity stream keyed by it, under origin `stream:<source>` in the
  source's registration namespace (a mirrored source's too), live or retired within
  `LOOM_KNOWLEDGE_ENTITY_CATALOG_HISTORY_DAYS`. A store id names an account only inside its
  store, so no other origin's record is read, and a record with names and no contact key
  links nothing: a display name never identifies anyone. A sync turn does not read again
  a store id's record it has read, however many of its items the member is in. Only a
  source whose identity stream is on reads a record, so a link needs a source that both
  syncs through `write_item` and runs an identity stream, and no source kind does both
  yet: only a source assigned to a worker runs an identity stream, and its maps arrive
  through `record_turn_map`, which stamps nothing. Until one does, no write reads a
  record and `upstream_id` counts no participant.

A participant keeps at most 16 keys, its email's first, and stores them sorted. A name, a
turn label, an unverified email and a directory alias are never read, so a participant
with no verified email and no linked record keeps its quoted name and no key.

Only the writes that hold their source stamp identities, after the speaker suppression
and the attribution opt-out: `discussion_writes.write_item`, before the document write,
and the turn backfill, before its insert. The backfill never changes a stored text, so a
map whose text the opt-out list would change keeps its listed participants for the
stored-map rewrite to relabel, and stamps none of them. A move's copy, a carried rewrite
of the same text, an upload and a source worker's transcript or recording store the keys
their map holds, so a moved copy never links through its new namespace's identity streams. Nothing is stamped until
every live replica runs migration 395 (`person_identity.identities_open`), so every
replica that may answer a speaker preview finds the keys. A map written before then holds
no keys until its item is written again: nothing stamps stored maps afresh. A map is never
refused or deferred for its identities: when the entity hash key cannot load, it is stored
without keys, and when the record read fails, its participants keep their emails' keys
(`loom.person.identified` counts each case).

An account's keys come from the directory (`identify_principal`): the keys of every
email-shaped spelling and verified alias `aliases.verified_tie` ties to it, or none when
no account holds the subject verified, so a sent email alone is only a claim. A
deactivated account is read only when the caller asks for it. A verified alias keys an
account and never a participant: a participant holds only its own identifiers' keys,
which the speaker erasure, its keep-out entries and a hold's release match it by.

A person's erasure removes a participant with its keys. The speaker preview finds every
participant whose stored identity holds one of the person's keys by its own upstream id:
a Slack thread's or channel-day's member id, or the store id of a code-host, tracker or
wiki author (`discussion.UID_KINDS`). The confirmation adds each id it found to its stored
scope, the member ids beside the request's member ids and the others beside its upstream
ids ([speaker erasure](speaker-erasure.md#upstream-ids-and-how-they-were-found)), so the
keep-out entries and a hold's release match that participant as they match any other, and
no later sync stores it again.

A participant with neither, such as a meeting store's attendee, is not found by its keys.
Its keys must come from its own email, which it also stores: an erasure by that email
matches it and removes its keys with it. So a writer stamps such a participant's keys
only from its own email; keys linked through an upstream id go only on a participant the
preview finds by that id, else no erasure path would find it and its turns would outlive
the person's erasure.

### One person address per reader

An identity is turned into a person address when it is read, never when it is written, so
an address never names a record its reader cannot read
(`server/memory/app/person_identity.py`, `addresses`). The read serves a record while it is
live and for `LOOM_KNOWLEDGE_ENTITY_CATALOG_HISTORY_DAYS` days after it retires (default
180):

1. The candidates are the served records of the org's person kinds (`EntitySpec.person`),
   in the namespaces the reader may read (viewer, under the request's audience), that hold
   one of the identity's keys, and one hop on: the records holding a key those records
   hold, at most 32 keys an identity, its own first. Only that one hop is taken, so a
   chain of shared addresses never joins two people. A namespace whose grant cannot be
   verified is not read and is noted (`identity: entity_reach_unverified`).
2. Within one namespace and kind, several holders of one key count only when they are one
   identity (`verified_join`: distinct origins, at most 8, no `different` decision
   between two of them), so a reused address resolves nobody through that key. No holder
   of a key more than 64 readable records hold counts, so such a key one hop on adds no
   candidate.
3. The kept end of a `same` decision between two candidates stands for its other end. An
   end that several `same` decisions keep another record over stands for none when any of
   those records is a candidate, whatever order the decisions are read in.
4. The address is the candidate first seen earliest, then by address. `first_seen`
   survives refreshes and takeovers, so the address holds while that record is served:
   live, or retired within the history window. Once a retired record leaves the window it
   is no candidate, and the address is the candidate first seen earliest among the rest,
   or none.
5. With no candidate, no address is served and the quoted name stands. More than 64
   candidates, or a key of the identity's own that more than 64 readable records hold, is
   a shared identity and is served none (`loom.person.address` counts each outcome).

Keys are compared as stored, so the read needs neither the entity hash key nor the
directory. A lookup reads the holders of its keys, then the holders of the keys one hop on
that it has not read, then the decisions between the holders that can count (none of a key
more than 64 records hold): one decisions statement per person kind, its addresses bound
in as many parameters as they need. A holders statement takes as many keys as one form
field carries, up to four run at once, and serves 65 rows of each, so no statement is read
again. The decisions statement serves 1,000 rows a page and is read on from the last
decision a full page served, so the lookup never chooses an address with a decision left
unread. A `different` read after the hop can narrow it, but the narrowed hop keeps within
the identity's own hop as first read, so it never takes a key that hop's bound left out. An
identity's address therefore depends on its own holders alone, never on the other
identities read in the same call.

A `knowledge.get` of several documents looks up each document's participants alone, and
its lookups share the holders they read (`HoldersMemo`): each key's holders are read once
in the call, for the reader's reach, and dropped when the call ends. Each document is still
served the addresses its own lookup chooses.

The person records of the readable person-kind namespaces are ordered by record, and the
keys they hold are hashes, so the rows that hold a key are spread over the whole table and
a holders statement that binds hundreds of keys reads nearly every one of those records.
Its cost therefore grows with the number of person records the reader can read, not with
the number of participants alone: about 170 ms a million records a statement, so past about
a million readable person records a read of a meeting with hundreds of keyed participants
overruns the `persons` budget of `knowledge.get`. Only a read of the records by person key,
such as a table of each key's holders ordered by key, bounds a lookup by its participants.

Two readers may get two addresses for one participant: each gets the oldest record it can
read. `keys_of_address` goes the other way, from an address to the keys a filter by it
matches: each key whose one-key identity is not shared and counts a readable record at the
address among its candidates. Such an identity reaches the record through a key the record
counts as a holder of: from that key itself, or from a key of any record holding it, whose
hop takes the record's key. The lookup reads the holders of the record's keys, then those
of the keys of every record holding one the record counts for, and judges each of those
keys as `addresses` judges a one-key identity, so a filter by the address a one-key
identity is served matches its key. A key more than 64 records hold, one a reused address
shares, and every key of an identity with more than 64 candidates are left out. More than
500 such keys fail the lookup.

An identity holds its own email's keys or its linked record's, which are hashed and cannot
be expanded through the directory. Two emails of one person meet only where a person
record holds both, such as an identity stream's record of a user with two verified emails.
Once a person's records are erased, no record holds their keys and no address is served
for them, whatever an item still stores.

## Resolving a mention

`server/memory/app/entity_read.py` is the read API other planes call. A link to an entity address
resolves when it is read, for the caller who reads it; nothing is derived into storage from it. An
extractor writes every mention as `entity:<kind>/<value>`. `resolve_links` takes the links of one
answer, each with the item that mentions it; `resolve` takes at most 500 addresses no item
mentions, with a tie context given rather than read.

The reads it binds:

1. The namespaces of each address's kind are those whose accepted entity type of that name has a
   spec (`kind_namespaces`, cached per process, at most 100 per kind, past which the answer
   carries `entity_namespaces_capped`). Of those, a read keeps the ones the caller bound to the
   call may read (`authz.readable_among`, viewer). One whose grant cannot be checked is left out
   and noted `entity_reach_unverified`. A record, alias, decision or suggestion row outside the
   readable namespaces is never read or counted, so an unreadable namespace changes neither the
   targets nor the outcome. With sign-in on and no caller bound, no namespace is readable and
   nothing resolves; with sign-in off, every namespace of the kind is.
2. One read of `loom.address_aliases` by the addresses' keys finds the entity alias rows in
   those namespaces, at most 32 per address by namespace and canonical address. An address with
   more is cut there and the answer carries `entity_aliases_capped`.
3. A read per kind, on the sort key and in chunks of keys, binds the kind's readable namespaces
   and the keys of every target: each address's own key and each alias row's canonical address.
   An alias row's target counts only in the alias row's namespace. A record retired more than
   `LOOM_KNOWLEDGE_ENTITY_CATALOG_HISTORY_DAYS` days ago (default 180) reads as absent.
4. A read per kind of the decisions in force between the records one address reached in one
   namespace, from `loom.entity_pairs`, binding the records of every address in as many
   parameters as they need, one form field each, and read in pages of 1,000 decisions;
   none before every live replica runs migration 379.
5. A read of the mentioning items' facets for the links that tie (below), and a read of the
   open suggestions for the name-only addresses, each in chunks that fit one form field.

When a namespace's identity key landed within the read-your-writes window, as a decision lands it,
the alias and decision reads run with sequential consistency. A call with more than 500 distinct
addresses takes these reads once per 500.

Each link then resolves in this order:

1. **Aliases and keys.** An alias a decision on the address owns (`decision:<id>`) answers alone
   in its namespace: `exact`, its rule `decision:<id>`. A declared alias (`external_key`) or the
   record's own key gives `exact`. A lookup alias gives a verified-key holder: a record that holds
   the value as a non-contact match value, `verified`.
2. **Decisions.** A `same` decision between two records reached keeps its `keep` record, its rule
   `decision:<id>`. A `different` decision keeps two records apart: they are never one identity.
3. **Verified join.** When every record reached in one namespace is a lookup holder, they number
   2 to 8, each comes from a different origin, no `different` is in force between two of them, and
   each holds the value under the same match key (the value hashed with `match_key` under each of
   its key names), every holder is a target, `strong`, `verified`. A person seen in chat, on the
   code host and in a third source under one verified email is one identity. Holders that share an
   origin hold a reused key; more than 8 hold a shared address. Both stay a tie, and the
   suggestion pass pairs them.
4. **Ties.** Several records in one namespace go to the kind's tie rule (`tie_break`). Its context
   is the mentioning item's facet of the field the rule names, such as `partition`: an item with
   no value of it, or with several, gives none, and the rule falls to recency. A pick is `strong`,
   its rule `context:<attribute>` or `recency:<seconds>`, `exact` or `verified` by how the record
   was reached. No pick leaves every record a `lead`, `tied`. Records in several namespaces are
   never tie-broken: two admins' catalogues are separate authorities, and a key two namespaces
   hold is two records, its address named once.
5. **Names.** An address no alias or record answers is a name-only mention. It never resolves to a
   record: it is `suggested` when an open suggestion names it in a readable namespace, else
   `unresolved`. Suggestions are stored for a namespace admin, and no answer names their records.

A resolution names at most 10 records, by strength, namespace and address; a tie past that is cut
there and the answer carries `entity_targets_capped`. Every link counts once in
`loom.entity.resolution` by its outcome. An entity node of a links read is `live` when its link
resolves strongly and `unresolved` otherwise: every links read sets it once the answer's links are
served (`item_links_read._with_entities`, `entity_read.node_state`), so two reads never show two
states for one link. A links read carries the resolution on each entity edge (`entity`), and the
live call of a node one record answers strongly ([fetching an entity](#fetching-an-entity)).

`describe_served` describes the record a read serves with the records joined to it: the others
of its namespace and kind that hold one of its match keys or that a `same` decision in force
joins it to, less those a `different` keeps apart (at most 8, one hop). `joined` answers the
same for a list of addresses, with one read of the holders and one of the decisions per kind.

`entity.decide` and `entity.history` take entity addresses as well as stored names; the
[decisions](#decisions-on-entity-addresses) section covers what they do with them.

## Fetching an entity

`knowledge.get` of an entity address answers the record `served_records` serves the caller
(`server/knowledge/app/entity_fetch.py`): of the address's records in the namespaces of its kind
the caller may read, the one last changed, by namespace on a tie. The answer's `entity_record`
holds the record's identity alone, the fields `loom.entity_records` keeps: its address, kind, key
and namespace, names, identity attributes, state, the times a write first and last recorded it,
its origin and the records joined to it. Nothing else of an upstream reaches it, since a catalogue
stores only declared identity columns, and the read stores nothing of the record: no row, no cache
entry, and no read receipt, since the record is no document. The one row it can leave is the
audit row of a restricted namespace that holds the record, below. A `fields` that leaves the
record out, as a cut graph's `next` does, reads neither the records joined to it nor its masking.
The answer's `source_class` is the one the record's writer stored, as a document's answer names
its own: `imported` for a catalogue's record and `external` for an identity stream's, so its label
in `_meta.ifc` says it holds copied text with no live call run. The rows of a
[fresh read](#fresh-reads-of-an-entity) make it `external`.

The record's names and identity attributes are masked by the field classes its namespace hides
from the reader, by each attribute's own name and by the column of the catalogue's live
operation it is read from ([field classes](sharing.md#field-classes)), and its joined records
when the catalogue's key column is hidden, since each joined address holds a key. The names and
attributes are fenced as data over MCP whatever their class, as a catalogue read them from an
upstream ([provenance](../features/provenance.md)).

The record's namespace may be another than the one the call names, so it passes the gate of a
namespace a reference names before the record is served, as the namespace of an item of a read of
several does (`fetch_items.NamespaceGate`): `restricted_access.named_namespaces`, which leaves the
audit row of a restricted namespace, then that namespace's rules (`policy_gate.gate_namespace`). A
record whose namespace the gate refuses answers as missing. The namespace is then noted as one the
reply serves from (`request_work.note_served`), so a run's record of its reads names it and a
later write of the run that restates the record is labelled with it.

An address no readable record answers, one of a kind no namespace registers and a key no entity
address can hold (a contact address, for which nothing is read) answer `found: false` through
the same constructor a missing document's answer uses, so no answer tells a record the caller
cannot read from none. The fields of a document's text, past, drafts or turns are refused with 422
`entity_option` before anything is read. `loom.entity.fetch` counts each read as `found` or
`missing`, with no kind, so its series stay few.

An entity address is never a document's: a write of a caller's text that would store a new
document at one is refused with 422 `entity_address` (`document_review.refuse_reserved_address`),
as one at a catalogue card's `catalog://` address is with `card_address`. A document an earlier
release stored at such an address is still listed, searched, written and deleted, and
`knowledge.get` reads its address as the entity's.

The answer's `graph` walks from the record as a links read walks from an item, the record's node at
hop 0. Its seed keys are its address's and those of the aliases its namespace asserts for it, and
the scope is the call's namespaces with the record's. The default walk is the items that mention
it, `mentions` read inward at both authorities: the seed relation `mentions` is lead-class, so every
stored mention is a lead and a strong-only walk would find none. A `links` the caller sends
replaces that default, with every rule of a links read but derived links, which a read of a record
does not compute: a `links.derived` sent is named in `ignored_args`. An item the caller cannot read
is absent and counted nowhere.

A read of several items finds the records of all its entity items before it reads any item, 500 at
a time (`entity_fetch.gated_records`), and passes each record's namespace through the same gate,
once for the call. A denial of any of them refuses the call whether the reply budget serves the
entity item or defers it. Each entity item's read answers from those records, reading only the
records joined to its own, and with `links` the call's one graph walks from each record as from a
document. An entity item names the namespace that holds its record, as a read of its address alone
does; only its own `lines` and `chars` are refused, since the call's other fields are meant for its
documents.

`live` is the call the record's kind binds ([a live binding](../features/knowledge.md#a-live-binding)):
the registration, the operation and, as its only parameter, the record's key under the binding's
`key_param`, so no other value of the record reaches a query log upstream. A links read sets the
same `live` on an entity node one record answers strongly, from one `live_calls` call per 500
records; the node names no namespace, so the namespace `live.query` addresses the operation in
is the `entity_record.namespace` a `knowledge.get` of the node's address answers. Search,
`expand`, a walk and a fetch without `fresh` only carry it as a value, and the caller's own
`live.query` runs it under the caller's reach.

### Fresh reads of an entity

A fetch of an entity address with `fresh` runs the record's `live` call once, in the same call
(`server/knowledge/app/entity_fresh.py`), after `entity_read.served_records` served the record
and its namespace passed the call's gate, and beside the walk of the items that mention it: an
address no readable record answers runs nothing, writes no audit row and answers as an unknown one
does. The call is one leg of the [live broker](live-broker.md), built from the binding's
registration and operation in the record's namespace with the record's key as its one parameter,
read from the upstream rather than the broker's cache, and cut at the fetch's fresh deadline:
`knowledge_live_search_timeout_s`, or what is left of the request's latency budget when that ends
first. It runs under the request's live reach: the caller's role on the record's namespace, read
before the registry, and the operation's audience, both under the effective reach of a delegated
or audience-bound request, and the registration's own credential mode. A caller who may read the
record but not run the call reads `not_permitted`, beside the record, whose `live` already names
the call.

The answer's `fresh` holds the rows the operation read, one object per row keyed by column, as the
broker served them to the caller (field classes masked, within the registration's byte bound), cut
to what the reply budget leaves beside the record with `rows_cut` set, before the mentions take the
rest. `state` is `present` when there are rows and `unknown` when there are none, and `changed` is
false: there is no stored copy to compare. Rows make the answer's `source_class` `external`,
whatever class the record stores, so its label says the answer holds upstream text and MCP fences
every text value. A call that does not read
answers `fresh_unavailable`, never an error: `no_binding` for a kind with no binding, a binding
whose registration or operation is gone, or an operation that refuses the key before the call
starts; `not_permitted`; `rate_limited`; `deadline`; or `unavailable` (a breaker open, an upstream
error, a call the engine refuses once started, such as one over the operation's cost ceiling, or a
reach or registry that cannot be read). The rows are stored nowhere: the leg's `live.leg` audit row,
which names the source, its credential mode and the entity's address in `locators`, holds counts and
digests only, and the ledger's `out_fresh` counts the outcome as `entity:<outcome>`. Each entity
item of a read of several counts against `knowledge_fetch_fresh_max_items` as a document does.

## Decisions on entity addresses

A namespace admin decides on two entity addresses of one kind with `entity.decide`
(`server/memory/app/entity_address_decide.py`): `same`, `different`, or `revoke`. Whether an
address names a record is read in the request's namespace only, where the transport checked the
admin role, so a record of another namespace answers as no record: paired with a record of the
namespace it is the mention end, and two such addresses are refused as `pair_invalid` whether the
records exist or not. A pair whose ends are a name-only mention and a record is `mention_record`;
two records, `record_record`. A `same` keeps the record of a mention, or the address `keep` names
of two records. A decision is judged on its pair's rows alone, read by the pair's key
(`entity_pairs.pair_rows`, a point read on the sort key), so however many pairs name one of its
records, the decisions in force on it are all read.

The decision's id is `entity_identity.decision_id` over the namespace, the kind, both addresses,
the kept address and the count of revoked decisions of that kind and kept address on the pair, so
a retry, or two admins sending the same decision at once, make one decision, and one revoked and
made again is the next. Another decision in force on the pair refuses the call (409
`blocking_decisions`); the check is not a compare-and-set, so two different decisions sent at once
both land and stay in force until one is revoked. A commit writes, in this order and each fatal:

1. the audit row, strictly (`audit.emit_strict`); a failure answers 503 and writes nothing;
2. the namespace's identity key (`namespace_write_marks.land_identity_key`), so a read on any
   replica that starts after the answer reads decisions and aliases with sequential consistency;
3. the decision row in `loom.entity_pairs`, with the admin as `actor` and their reason;
4. for a `same` on a mention and a record, the decision's alias: the mention's address names the
   record, `lookup_form`, owned by `decision:<id>` and written by `process:entity-decision`, so
   no person's principal is in a link row;
5. the pair's suggestion row as a new version in state `decided`, its evidence kept.

A failure after the audit row answers 503 with `outcome_unknown`; the name branch audits and
answers the same way (`server/memory/app/entity_decide_commit.py`). A retry finds the decision row
in force and writes steps 4 and 5 again, which write nothing once they are there. A revoke writes a
new version of the decision row with `revoked_at`, `revoked_by` and `revoke_reason`, tombstones the
decision's alias and opens the suggestion again, in the same order; a revoke of a revoked decision
writes its tombstone and suggestion again. Until the retry, `entity.suggestions` lists a pair a
decision in force holds as decided, whatever its suggestion row says; a decided pair no decision
holds is one a revoke left, and a revoke by both addresses targets the newest revoked decision and
finishes it. A revoke by `decision_id` looks in `loom.entity_pairs` first (`idx_decision`), then
among the name decisions. Nothing is decided, and no dry run is answered, until every live replica
runs migration 379 and writes links (503 `rollout_incomplete`).

Where the release before this one already runs migration 379, the new build decides on addresses
while replicas of that release still serve. Those resolve mentions through a decision's alias and
rows alike, but their `joined` and record reads leave out decisions on two records: a `same`
partner is not listed there, and two records a `different` keeps apart still list each other when
a verified key joins them, until the last of them is replaced. Where it does not, the fleet gate
refuses every decision until they are replaced.

A resolution applies a decision alias alone in its namespace, and a `same` between two records an
address reaches keeps the kept one; a `different` stops a verified join and leaves both out of
each other's joined records. `joined` and `describe_served` list a `same` partner only while the
record read serves it, one key read of the partners outside the records asked about. A decision
names its two ends only: no read joins A and C from decisions on (A, B) and (B, C).

The dry run reads the `mentions` links of the affected addresses (the mention's, or both records'
and the live aliases they own) from `item_link_ends` in its sort-key order, in blocks of one
granule, bound to the namespaces the caller's links read reads, at most 1,001 rows. The owners'
heads and the links read's visibility rule (`item_links_read.visible`) leave out what the caller
may not read. The readable links resolve twice (`entity_read.preview_links`), now and with the
decision assumed, its pair's suggestion row as the commit leaves it, settled or open again, so the
preview and the read after the commit are one code path. The preview lists the first 50 whose
resolution changes, named as a links read names its item, and counts them, a lower bound when the
read reached its limit. `re_resolved_capped` is set only when that read reached its limit and
every row it read is one the caller may read: a flag set from the raw count would tell the caller
that links it cannot read exist. The preview counts nothing in `loom.entity.resolution`, which
counts served links. A revoke opens the pair's suggestion again only while no other decision
holds the pair, so a stale revoke of a decision another one replaced leaves the suggestion settled.

`entity.suggestions` lists a namespace's suggestion rows by when they opened, with an anti-join
against the decisions in force; its counts and the worklist's `entity_suggestion` kind read the
same anti-join, so a decision whose suggestion row was not settled neither lists nor counts the
pair. Each reads with sequential consistency while the namespace's identity key is within the
read-your-writes window. What each end of a page is takes one record read per kind, one read of
the first three mentioning items of each name-only end (one `UNION ALL` arm per end, so an end many
items mention is read only to its own limit), and one head read per namespace those items sit in,
filtered by the same visibility rule. An admin read under the caller's access, it keeps no replay
of its answer.
`entity.history` with an address pages the decision rows that name it, newest first, in the read
(`entity_pairs.history_rows`: the left end on the sort key, the right on `idx_right`, ordered and
cut there), and to an admin, on the first page, at most `limit` of the suggestion rows naming it,
the open ones first, with the decisions in force on them read by the pairs' keys in the same
consistency. Only the first page asks `row_reach` whether the caller administers the
namespace; a check that cannot be read leaves the suggestions out, is noted
`identity: address_suggestions_unverified` and marks the request the server's.

## The suggestion pass

The `entity_resolution` worker (`server/memory/app/entity_suggest_pass.py`) proposes pairs of
entity addresses for a namespace admin to decide on. It writes nothing until every live replica
runs migration 379. Each pass walks the namespaces that hold an entity kind, from where the last
stopped, leaving out the orgs the registry refuses; past the last namespace it starts again. A
pass starts no namespace with less than a minute left of its 240-second deadline, so a long walk
ends behind, its outcome recorded, and the next pass goes on from there. A namespace left a full
window is passed again, a window at a time, while the pass has time, so a large catalogue write is
planned without walking every other namespace again for each window. A pass that ends behind, or
still leaves a namespace a full window, is followed by the next after
`LOOM_KNOWLEDGE_ENTITY_RESOLUTION_BEHIND_INTERVAL_SECONDS` (default 15) rather than the interval.

A namespace's pass reads from its watermark, a `code_index_state` row
(`entity_resolution:cursor`) holding where it stopped: the `(version, address)` of the last
mention address it read and the `(version, kind, key)` of the last record. One write gives many
rows one version, so a window ends at a row, not at a version, and the next pass reads on from
that row. A window leaves out rows less than 2 minutes old, since such a row may still land
behind one already read (a slow insert, a replica behind); they wait for a later pass. The
watermark is read with sequential consistency, since the window before may have moved it a moment
ago on another replica, and so are both windows:

1. **Mentions.** The entity addresses the namespace's live `mentions` links wrote since the
   watermark, at most 2,000 a pass. An address that an alias row or a record key of the namespace
   answers is skipped. Each other address is a name-only mention: its blocking read (`by_name_keys`)
   serves up to 500 records, one statement per 200 mentions, and the scorer keeps the best
   `LOOM_KNOWLEDGE_ENTITY_NAME_CANDIDATES_MAX` (default 4) at or above the kind's
   `suggest_min_score`, passing over each record whose pair with the mention a decision or a decided
   or dropped suggestion holds, so such a pair takes none of the mention's places; the pairs so held
   are read by the addresses of the mentions with a candidate, one statement per 200 mentions. A
   record files each name under its blocking keys and its words, and the read takes the mention's
   alike, a word being a run of letters and digits as the scorer splits names, so "Lovelace,Ada"
   finds "Ada Lovelace".
2. **Records.** The records written since the watermark, at most 2,000 a pass. A record pairs
   with each record whose names score at or above the floor and that shares no match key with
   it, and with the other holders of each match key it shares without one identity (a reused
   key, or more than 8 holders): those of its own origin first, then by name score. Per 200
   records one statement reads their name pools and one the holders of their match keys.
3. **Filter.** A pair planned from both its records is written once: it names every match key
   both records hold whose holders are not one identity, so its evidence is the same whichever
   record planned it. A pair a decision holds, or whose suggestion was decided or dropped, is
   left, and takes no place in its mention's open set. An open suggestion with the same evidence
   is left as it is; new evidence writes a new version that keeps when it opened. The planned
   pairs' rows are read by both ends, the sort key, so no bound cuts a decided pair out of the
   read.
4. **Evidence.** Each pair carries its name score, the match key names it shares, and the items
   that mention both ends, counted up to 1,000: a record end is named by its address and the
   live aliases it owns, one count per 500 pairs.

The scorer is deterministic and runs no model: two names score 1 when their compact forms are
equal, else the share of words they hold in common, the best over every pair of names, ties
broken by address. A pair is planned only between a mention and a record, or between two records
that share a name key or a match key, never from two other pairs, so suggestions never chain.
Each pool is scored off the event loop, a batch of 200 at a time, each record's compared names
worked out once a batch, and all of it let go before the next batch is read.

A mention keeps its best open suggestions among those no decision or drop holds; one a better
candidate outranks, or whose new evidence ranks it out, is dropped. When a mention is planned again,
an open suggestion its new plan leaves out ranks past the planned ones, since its record no longer
scores at the floor or has left the pool; it keeps its stored score only when the mention's pool
read came back full, where a record past the 500 read may still be a candidate. The open suggestions
of a namespace are capped at `LOOM_KNOWLEDGE_ENTITY_SUGGESTIONS_MAX` (default 10,000): past it the
oldest are dropped and counted, at most 2,000 a pass, so a lowered cap drains over passes. A dropped
suggestion keeps its pair from opening again for 90 days; then the pass deletes every version of it,
and new evidence may open it again. Decisions are never aged. The watermark is written last and only
when it moved, so a pass cut before it plans the same window again and writes the same rows. A
namespace that fails is noted and passed, after three tries on a transient store error, so one
cannot stop the walk; it waits for the next walk.

`loom.entity_pairs` is a `ReplacingMergeTree(version)` keyed `(org, namespace, kind,
left_address, right_address, decision_id)`. Its two ends are canonical addresses, the lesser on the
left, so a pair has one key whichever end the pass started from. A suggestion row has
`decision_id` ''; a read by either end runs two branches, the left on the sort key and the right on
`idx_right`, never an `OR` across the two columns. Every list a statement binds is cut where it
outgrows one form field.

## Erasure

Decisions are namespace policy, like the ontology. A user erasure keeps every decision the user made
or revoked in force: it sets `actor` and `revoked_by` to `<erased>` and empties the reasons
(`entity_decisions.scrub`), and the dashboard shows that actor as "a removed account". A namespace
erasure deletes the namespace's decisions (`entity_decisions.delete`), the records of its entity
kinds (`entity_records.delete`) and its entity pairs (`entity_pairs.delete`). Record-owned alias
rows are link rows, which the namespace's link step deletes.

A person's erasure removes what the entity plane holds of them. A user erasure finds the person
by the person keys of the user's verified emails (`aliases.verified_spellings`: an address the
account only claims reaches no one's rows, since it may be another person's) and by their user
id; a speaker erasure by the person keys of the emails its confirmed scope stores, already as
`person_hash` values. A user saga pins the `person_hash` values of the verified emails before
its first step, while the directory still ties them: in its ledger row (`detail`), and under
Postgres in its Postgres ledger row (`person_hashes`) too. `personal.retire` unties them later
in the saga, and the census, a resume, `loom erasure-re-verify` and a replay after a ClickHouse
restore key the pinned ones. The recovery pass copies into `person_hashes` a pin only
ClickHouse's ledger holds, such as that of a row a Postgres restore, or a lost commit, left
without the pin its saga wrote after recording it, and keeps a pin the row already has. The
offline switch to Postgres copies each ended request with its pin itself. The plan
(`server/memory/app/entity_person_erasure.py`) is read again on every run:

- the person's records: every record a version of which held one of the person keys, or that was
  written under the user id, read without `FINAL` so an older version counts;
- one hop from those: the other holders of one of their match keys in the same namespace and kind
  when the key names one identity (two to eight holders, each from its own origin, with no
  `different` decision between two of them) and one of the person's records is among them,
  judged over the holders the reads judge it over, those live or retired within the history
  window, and the other end of an unrevoked `same` decision between one of the person's records
  and another. Each key's holders are read to one past eight, enough to tell a shared key. No hop
  starts from a joined record, so a chain of decisions stops after one;
- the addresses a mention of the person names: each record's address and declared aliases, every
  alias address the planned records and the decisions naming them own in
  `loom.address_alias_owners`, retracted ones too (the only place a lookup value is held in clear),
  and the mention end of each `same` decision between a mention and a planned record, revoked or
  not. A mention only suggested is no one's yet. A `same` decision that ties a mention to a record
  outside the plan is someone else's, though a planned record has since taken the mention's address:
  its pair rows, its pair's suggestion row and its alias stay, and while the alias is live, the
  address is someone else's. Each address is the person's in the namespace of the record, owner or
  decision it came from: an entity address names no namespace, and the same value in another
  namespace may name someone else. Nor is an address the person's where a record outside the plan
  holds it too, by its key or by a live alias that resolves the address to that record, or where
  more than eight records hold it: a mention of it may name someone else, so the alias rows of other
  owners keyed by it and the pair rows naming it stay, and only the rows that tie it to the person
  go. A planned record's own address still names the pair rows of the record where someone else's
  alias holds it. The plan reads the live aliases of each address in every namespace the erasure
  reaches, by `alias_key`, the record under its kind and key in its own namespace, by the sort key,
  and the records under that kind and key in the other namespaces that hold the kind, the only ones
  a mention resolves through, on the sort key's prefix, up to one more namespace than the plan holds
  a key in. A record counts only as a mention resolves it, live or retired within the history
  window. The namespaces that hold the kind are read from the ontology as the plan runs rather than
  from a process's cache, every one of them, 100 at a time by name, and under a namespace admin's
  confirmation only among the confirmation's namespaces. A mention link names no namespace and
  resolves through every namespace its reader can read that holds its kind, so the mention links of
  an address that is someone else's in any such namespace the erasure reaches stay, wherever they
  are. Under a namespace admin's confirmation these reads stay in its reach too: an address that
  only a record outside the scope also holds counts as the person's, so its mention links in the
  scope go, though a reader of both namespaces would resolve them to that record.

The step (`entity.erase_person` in a user saga, `speaker.entities` in a speaker saga, right after
`speaker.decisions`) then deletes, in order: the mention links naming one of the addresses, both end
rows, the link row and its target check (`loom.link_target_checks`, keyed as the link is), each
batch's checks after its links, since the check pass's erasure fence reads the link gone first; the
entity alias rows the planned records and decisions own or that are keyed by one of the addresses in
the namespace where it is the person's, by whole key from both alias tables, each predicate's keys
read from the table whose sort key serves it and deleted there last, so a cut run leaves rows where
the read finds them: by owner from `loom.address_alias_owners`, deleted last as the link step does,
where the plan's read by owner finds them too, and by alias key from `loom.address_aliases`, since
the owner-keyed copy's sort key serves an alias key only within a whole namespace; every pair row
naming one of the addresses in the namespace where it is the person's, except those of someone
else's decision the plan keeps and its pair's suggestion row, so a revoke of that decision still
reopens the suggestion, and every one holding one of the person keys; in a user saga, the user as
the principal of the pair rows left; and the records last, the joined ones by key, then the person's
by key, every version, then any record still holding a person key or written under the user id. The
check pass's erasure fence counts a user erasure in every namespace and a speaker erasure in every
namespace its entity step reaches (`scopes.may_cover_links`), so the check row of a page that read
before the delete and inserted after it is withdrawn. A mention link goes by its address alone, in
any namespace the erasure reaches, when no one else holds the address there. Before the records go,
the step counts what the earlier deletes left, each row once in each table, an alias row in the
table its statement reads; a row left fails the step with the records in place, and the saga runs it
again. No statement ORs two columns, which neither the sort key nor a skip index serves: each
predicate is a statement of its own. A count leaves out the rows an earlier count of its table
matched. A delete leaves out none, since what an earlier delete reached is gone, so the alias-key
delete also takes an alias row of the person's whose owner-keyed copy is missing, which the delete
by owner cannot read. Each delete binds at most 1,000 values per list, and every read and delete
fits each list in one form field. A plan past 10,000 records, 10,000 joined records (by a key or a
decision), 100,000 pair rows or 200,000 addresses, or whose rows of decisions of others it keeps
pass 1,000 or one form field, fails the step and deletes nothing. The step binds no legal hold: a
held document's mention links of the person go with the rest. The plan is read from the records the
step deletes last, so a release leg would have nothing left to find the held links by; the held
document itself, and its text, stay.

A user erasure reaches every namespace of the org: a document anywhere may mention the person. A
speaker erasure reaches every namespace under an org-wide confirmation, a namespace that holds only
the person's records included, and the namespaces of its stored scope and the mirrors it includes
under a namespace admin's; there, a mention link in a namespace outside that reach, and a record
outside it, stay until an org-wide confirmation, and the receipt neither counts nor names them. The
user census counts the records (`user_id` or a person key) and the pair rows (a person key, or the
user as a principal). The census and the step read the two record columns apart, through `idx_user`
and `idx_person_keys`: the census in two counts, the second without the first's rows, and the plan's
first read in two branches of one statement. The step's own count is the residue check of the links
and alias rows, which carry `user_id` `-` and so match no user predicate. A speaker erasure's census
plans again in the same reach and counts the seven tables the step deletes from: records, pairs,
links, end rows, target checks and both alias tables.

The keep-out entries a speaker erasure writes refuse a later record of the person in its stored
scope's namespaces (`person_excluded`). A user erasure writes no keep-out entry, and an org-wide
confirmation writes none in the namespaces outside its scope where it erased the person's
records: there, a later catalogue or identity-stream write that still returns the person stores
their record again, until the source drops them.

## Upgrades

A build that predates identity decisions ignores `loom.entity_decisions` and answers both ops with
`UNKNOWN_OP`, which the dashboard reads as the rollout. A build that predates entity kinds ignores
`entity_spec` and the two entity tables; no spec or record is written until every live replica
runs migration 325 ([rule 605](rolling-upgrades.md#the-rules)). A build that predates entity pairs
answers links without `entity` and never reads `loom.entity_pairs`; no suggestion or decision on
entity addresses is written until every live replica runs migration 379
([rule 745](rolling-upgrades.md#the-rules)). A build that predates the person erasure's entity step
leaves a person's entity rows behind; no person kind's record is written until every live replica
runs migration 391 ([rule 771](rolling-upgrades.md#the-rules)). A build that predates person
identities ignores a participant's `person_keys` and `email_verified`; no participant's keys are
written until every live replica runs migration 395, and a map such a build writes again loses them
until the item's next write here ([rule 779](rolling-upgrades.md#the-rules)). A build without the
entity suggestions list answers `entity.suggestions` as an unknown op, which the dashboard reads as
the rollout. One that refuses entity addresses answers `entity.decide` and `entity.history` on an
`entity:` address with 422 `entity_address_unsupported`, `detail.field` naming the field, and writes
nothing; the call succeeds on a replica of this build. A build that reads no entity record answers
`knowledge.get` of an entity address as a missing document, which confirms nothing, serves
entity nodes without `live`, and stores a new document at an entity address, which this build
lists, searches and writes as one an earlier release stored
([rule 876](rolling-upgrades.md#the-rules)). One that does not run an entity's live call answers
a fetch with `fresh` with `fresh_unavailable` and never with `fresh.rows`, so it claims no
current state. What an older build does with decisions, and what an erasure it runs leaves,
while it serves beside this one is in [rolling upgrades](rolling-upgrades.md).

## Related

- [Entity graph](../features/entity-graph.md): the caller's view.
- [Memory architecture](memory-architecture.md#entity-identity): where identity sits among the projection writers.
- [Rolling upgrades](rolling-upgrades.md).
