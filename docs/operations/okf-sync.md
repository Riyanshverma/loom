# Copying a namespace to another Loom

A job inside the private network copies one namespace from a private Loom to a public
one on a schedule: `loom export` reads it from the private Loom, and
`loom import --prune` writes it to the public Loom. The public side never gets a
route or a token into the private Loom. `deploy/okf-sync/cronjob.yaml` is the
Kubernetes example: a CronJob every 15 minutes, its ServiceAccount and a
NetworkPolicy. Two machines that each run a Loom and both write use the same two
commands in both directions:
[two machines that both write](#two-machines-that-both-write).

```bash
LOOM_API_KEY="$PRIVATE_VIEWER" loom export --server-url "$PRIVATE_URL" \
  --namespace shared-lessons --no-evidence --out /tmp/bundle
LOOM_API_KEY="$PUBLIC_WRITER" loom import /tmp/bundle --server-url "$PUBLIC_URL" \
  --namespace shared-lessons --agent okf-sync --prune
```

A public Loom that has or had
[mirrored sources](../architecture/document-sources.md#the-session-rule) refuses each
`memory.set` of a job with 409 `SESSION_PROTECTION_REQUIRED`, since a job has no terminal.
It does not refuse the deletes of `--prune`, so a memory renamed at the source would lose
its copy and get no new one. Set `LOOM_SESSION_PROTECTION=v1` in the job's environment
before the first run against such a Loom.

## What a run writes

- **Nothing, when nothing changed.** The import reads the live rows and pending proposals
  under its identity first and skips a concept whose row already holds the same value,
  type, tags, confidence, `valid_at`, `valid_to`, source resource (`sources:`),
  `source_trace` and `source_class` (the declared class, else `imported`), and the
  entities, the pin and the files when the bundle carries them. Tags `memory.set` adds
  itself (`sensitivity:`, `attribute:`) are not a difference, nor are the
  [tags the server owns](../concepts/memory.md#how-the-state-is-stored) (`kind-status:`,
  `set-aside:`, `decision:owner:`, `decision:maker:` and their companions), which the
  public Loom drops from a write, nor the `semantic` type it stores
  a `procedural` concept under when the value is not a procedure body. It skips an edge
  that is already live. When several concepts in the bundle share a key (rows of different
  writers), the most recently updated one is written. Re-sending an identical row would
  count as a reinforcement: a version row, an audit row and a higher ranking boost on
  every run. A concept the target merges into another key's row is sent again on each run,
  and the last line counts it as merged. It reinforces that row once: the public Loom
  records the merge as evidence only while the import's agent has none on the row
  ([limits](../features/integrations/okf.md#limits)). A
  duplicate at the source that a pinned copy refuses is sent again and counted the same
  way, and each run names its file in a `skipped <path>` line. A concept the public Loom
  stores as a proposal is sent once: while the proposal is pending and holds the concept,
  each run counts it as unchanged and names its key among the writes that wait for an
  administrator, and a concept that changed is sent to it as a proposal, whoever runs the
  import. A rejection at the public Loom stands until the concept's text changes: a
  concept whose copy was rejected there, as a proposal or with `memory.reject`, is not
  sent while the bundle holds the same text, whatever else of it changed at the private
  Loom (its tags, a supersession, a verification, its source). The run prints
  `skipped <path>: rejected at the target`, the last line counts it apart,
  `0 failed, 1 rejected at the target`, and the count fails no run
  ([a copy rejected at the target](../features/integrations/okf.md#a-copy-rejected-at-the-target)).
  [Import](../features/integrations/okf.md#import) names more of the concepts a run
  sends again.
- **One `memory.set` per new or changed concept**, through the conflict, blacklist and
  audit checks of any other write, with the token as its actor. A row the source marked
  `derived` or `external` keeps that class; every other row is stored as `imported`,
  which the server derives from the `okf:` trace. With the same org and namespace on both
  sides the copy carries no `origin:` tags.
- **A pin, and never its removal.** The copy of a pinned memory is pinned, and stays
  pinned when the source unpins or retires it. When that memory's text then changes at the
  source, or another memory gets a text close to it, the public Loom refuses the new text
  (409 `PINNED_CONFLICT`): the copy keeps the earlier text, if any, and each run counts
  the concept as failed and exits 1 until an admin of the public namespace runs
  `memory.unpin` on the pinned copy. The job's writer token cannot. A refused change to a
  memory's tags or other metadata alone fails no run: the text is already in the copy, so
  the run prints `skipped <path>` and counts the concept as unchanged. A pinned memory
  that the public Loom merges into another key's row does not pin that row: each run names
  the file and that key on standard error. One that the public Loom stores as a duplicate of
  another memory, because that memory holds the fact in other words, has a pin that guards
  nothing: each run names the file on standard error.
- **A memory's files, and never the removal of the last one.** The export leaves an empty
  list out, so a memory whose files are all removed at the source keeps its earlier files
  in the copy, `memory.for_file` still serves it for them, and a run that finds no other
  change counts the concept as unchanged. To clear them, add `files: []` to the `loom:`
  block of that memory's file in an exported bundle and import the bundle once with the
  job's token and flags, but without `--prune`, which refuses an edited bundle. A
  `memory.set` on the copy with `files: []` clears them too, but replaces the `okf:`
  trace, and `--prune` then leaves that row when its source is deleted.
- **A memory's source resource, and its removal.** The first mapping in `sources:` sets
  the copy's source resource when it names a `resource`, and a memory that stops naming one
  is sent once, after which its copy holds none.
- **One `memory.delete_version` per pruned row.** `--prune` deletes only rows under the
  import's `--agent`, written by its token, whose `source_trace` starts with `okf:` and
  whose key is no longer in the bundle, a pending proposal among them: it is withdrawn
  from the review queue. Rows anyone else wrote in the namespace stay. Give each bundle
  imported into the namespace its own `--agent` (`--prune` refuses without one). Pruning
  withdraws the copy (`withdraw_version`): the row is tombstoned, its version history
  stays, and its text is not refused, so a concept that returns to the bundle is written
  again by the next run. A text that must stay out of the public Loom is deleted there
  with `memory.delete` while its copy is live, or erased.
- **One `memory.link` with `tombstone` per retracted link.** `--prune` retracts the
  import's own row of a link it wrote, once the bundle no longer has the edge and both
  keys of the link are in the bundle or pruned by that run: a link removed at the source
  leaves the copy on the next run. A link another author also holds at the target stays
  live on that author's row, and a link someone made by hand there stays
  ([links that left the bundle](../features/integrations/okf.md#links-that-left-the-bundle)).

The last line reports the counts:
`500 rows from the bundle into namespace shared-lessons: 0 written, 500 unchanged, 0 failed …,
0 pruned, 0 typed edges retracted`.
A concept refused because a
[required regression suite](../architecture/regression-suites.md#a-batch-write) covers its
key is one of the failed, and the line adds the count:
`2 failed (2 refused by a required suite)`. Each prints the suite and the content hash to
record passing results under; the next sync then writes it.
A concept whose text was deleted at the public Loom is not written and is not one of the
failed: the run prints `skipped <path>: refused by a previous deletion`, the line counts
it apart, `0 failed, 1 refused by a previous deletion`, and with nothing else wrong the
run exits 0
([a text deleted at the target](../features/integrations/okf.md#a-text-deleted-at-the-target)).
An import that carries evidence leaves out a raw chunk or a session digest that holds
such a text the same way: it prints the file,
`skipped evidence/<session>/<n>.md: refused by a previous deletion`, its evidence line
counts it, `1 refused by a previous deletion`, the other chunks and digests are
written, and the count fails no run.
When an answer names fields the server did not apply, or a part it could not read, the
export and the import each end with one line for each distinct list of fields and one
for each part on standard error, with the number of calls that carried it:
`not applied by the server: <field>, ... (in <n> calls)` or
`degraded: <entry> (in <n> calls)`.
Exit 1 means the target could not be read or a write, link, retraction, delete, evidence
batch or `--verify` failed; exit 2 means the import refused before any request: a lint
finding, a prune guard, a path that is not a directory, a missing `--agent`, a token that
names no org with no `--org`, or an agent's run without a token.

## Guards

- `--prune` refuses a bundle with no concepts, and one whose concept files do not hash to
  the `loom.corpus_digest` the export wrote into `index.md`: an edited bundle, or one an
  incomplete export wrote over an older bundle, never drives deletes. A bundle
  whose `index.md` does not carry `loom.complete: true` is written but not pruned, and the
  last line says so. Export leaves the marker off when it stopped at `--limit`, ran with
  `--include-tombstoned` (deleted rows stay in such a bundle), or the source changed while
  it was read (a write while it paged, or a row deleted before its full read), and prints
  which; a bundle an older release wrote has no marker.
- The export carries the source's superseded and duplicate rows as `status: deprecated`,
  so a key the source folds into another stays in the copy instead of being pruned. It
  carries no rejected row: a row rejected at the source leaves the bundle as a deleted row
  does, and the next run prunes its copy. A later run writes the copy again once the
  source serves that row again.
- Export pages the source by offset, so a write to the source mid-listing can shift the
  pages and skip a live row. After the pages it reads `memory.keys`, the identity and key
  of every row that listing serves, in one statement (the namespace at one moment), and
  calls the listing whole only when each of those rows was listed. A row written after
  that moment is a later change, which the next run carries. It lists up to three times in
  all, and otherwise leaves `loom.complete` off, so that run copies without pruning and a
  later, quieter run prunes. A source too old to answer `memory.keys`, or one with more
  than 100,000 such rows, is never marked complete. Neither is a source too old to leave
  a rejected row out of `memory.keys`, while it holds one: the first complete export
  after that source is upgraded carries every removal made while it held one, and the
  import of that bundle prunes them.
- Before each delete it reads the row under its own identity again, and goes on only if
  that row is under its `--agent`, was written by its own token (the agent name alone is
  the caller's choice), is still the version the import's listing saw with an `okf:`
  trace, and has no `memory.lock`: anything else is counted as kept, and a row that is
  gone or under another agent by then is not counted. It deletes with
  `memory.delete_version`, which removes only that version, under that exact identity, and
  never another agent's row. A `memory.set` or `memory.bulk_set` of the key that is in
  flight when the delete lands keeps its row; the exceptions are in the [memory
  architecture](../architecture/memory-architecture.md#lifecycle).
- A public Loom whose `memory.delete_version` does not take `withdraw_version` answers
  each delete 422 `UNKNOWN_ARGUMENT` and deletes nothing. A run with a copy to prune
  prints, for each copy, that the target is older than the client, counts it as a failed
  prune, sends its writes as usual and exits 1. The first run after the public Loom is
  upgraded prunes the copies.
- While the public Loom is in a rolling upgrade from such a release, a replica on the
  release that takes the field answers each delete 503 `rollout_incomplete` until every
  replica runs it, and a replica still on the release before answers the 422. Neither
  deletes anything: a run with a copy to prune in that window exits 1 with its writes
  sent, and the first run after the upgrade prunes the copies. The job needs no pause.
  `--dry-run` sends no delete, so it shows neither answer.
- Upgrade the public Loom before the job's CLI. When the target's listing returns a row
  of the bundle (a live row or a pending proposal, not a rejected copy), the import reads
  `valid_to`, `source_class`, `content_sha256`, `entities` and `source_resource_id` of
  those rows with `memory.bulk_get`, and `files` when the bundle carries `loom.files`. A
  replica too old to serve one of those fields answers 422, and the run exits 1 before
  any write; a later run against an upgraded replica writes the changes. Of a concept the
  listing did not return, the import reads by key only `status`, `content_sha256`,
  `source_trace` and `updated_at`, and a replica that does not serve one of them by key
  answers the same way.
- A link is retracted only from a bundle whose `index.md` carries
  `loom.links_complete: true`, which the export writes when it marked the bundle complete
  and read every typed edge: not with `--no-links`, and not when a page of edges was
  answered in part or the listing ended early, which it prints. A bundle an older release
  wrote has no marker. The import then reads the links its own token's subject authored
  (`memory.export_evidence kind=edges` with `own: true`) and retracts one only when its
  explanation starts with `okf bundle: `, as the import writes it, the bundle no longer
  has the edge, and both its keys are in the bundle or are keys of rows that run pruned.
  A link at a row the prune kept stays. The retraction removes that author's row alone.
- A target replica too old to know `own` lists every author's links and names the field
  as not applied. The import trusts only an answer that says `own`, so it retracts no
  link on that run and its last line says so. A later run against an upgraded replica
  retracts the links whose two keys are still in the bundle. A link at a row the first
  run pruned stays: each later run counts it as kept, and it is retracted by hand
  ([limits](../features/integrations/okf.md#limits)).
- The import runs only when the export exited 0 (`sh -e`), and each run writes its bundle
  to a fresh `emptyDir`, so a bundle left by an earlier run is never imported.
- `--dry-run` lists what would be written, deleted and retracted, after the same checks,
  and writes nothing.
- `concurrencyPolicy: Forbid` keeps two runs from interleaving.

There is no cap on how many rows one run may prune. A source namespace that loses most of
its rows on purpose propagates on the next run without an operator. One that loses all of
them does not: the import refuses the empty bundle and the job fails on every run.
Suspend the CronJob (`kubectl patch cronjob okf-sync -p '{"spec":{"suspend":true}}'`) and
delete the copies on the public Loom with `memory.delete`, or through erasure when the
content must go.

Pruning tombstones each copy and keeps its version history. It refuses no text: a later
bundle that holds the concept writes it again, and `memory.restore` brings a pruned copy
back within its window. A text that must stay out of the public Loom is deleted there
with `memory.delete` while its copy is live, which refuses it, or erased. Review the
prune preview (`--dry-run`) before applying it.

## What a run costs

A run that finds nothing to change sends only reads. Each key read of a `sensitivity: high`
row is audited (`memory.sensitive_read`), so with high rows under the import's identity a
quiet run still adds one audit row per high row on each side that reads it by key. A
concept that a run sends again costs one `memory.set` on every run
([Import](../features/integrations/okf.md#import) names several kinds), and the public
Loom embeds a searchable text before it refuses one for a previous deletion. The import
reads by key every concept of the bundle: one `memory.bulk_get` per 500 rows of each
(agent, user, session) that the listing returned, and one per 500 concepts of each that
it did not return (a new concept, or a copy rejected at the public Loom, which no listing
returns), on every run. The second read asks only for the four fields that tell a
rejected copy. With `LOOM_CH_READ_YOUR_WRITES` on (the default), a public Loom that keeps
live memory in ClickHouse runs the locate of such a call twice when a key it names has no
row there (a new concept, one merged into another key, or a text deleted there). For a
namespace of N rows:

| Side                 | Requests                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Export, private Loom | `memory.list` pages of 100 rows (`LOOM_MEMORY_LIST_VIEWER_LIMIT` caps a viewer token's page), one `memory.keys`, one `GET /v1/health` for the build commit, one `memory.bulk_get` per 500 rows of each (agent, user, session), and one `memory.export_evidence` page per 2,000 typed edges                                                                                                                                                                                                                                                                    |
| Import, public Loom  | `memory.list` pages of 1,000 rows, one `memory.bulk_get` per 500 rows of each (agent, user, session), one more per 500 concepts of each that the listing did not return, and the edge pages again; then one `memory.set` per changed row, one `memory.link` per new edge, a `memory.bulk_get` per prune candidate (a row with an `okf:` trace whose key left the bundle, kept or not), a `memory.delete_version` per pruned row, one more `memory.export_evidence` page per 2,000 links the import's subject authored, and a `memory.link` per retracted link |

A 501-row namespace with one writer takes 16 requests in all (6 `memory.list` calls, 1
`memory.keys`, 1 health read, 2 `memory.bulk_get` and 1 edge page on the export side; 1, 2
and 1 on the import side, then 1 page of its subject's own links). At 50,000 rows under one
identity a run is about 750 requests, fewer than one a second over a 15-minute schedule;
a namespace spread over many sessions, as hooks write it, takes one `memory.bulk_get` per
session instead, and the export lists the source up to three times in all when it changed
while it was paged.

## Tokens

The job holds two tokens, each scoped to the one namespace:

```bash
# On the private Loom: read the namespace, nothing else.
loom mint-token --subject okf-sync --org <org> --namespace-role shared-lessons=viewer \
  --ttl-days 90 --save ./private-viewer.jwt
# On the public Loom: write the namespace, nothing else.
loom mint-token --subject okf-sync --org <org> --namespace-role shared-lessons=writer \
  --ttl-days 90 --save ./public-writer.jwt
```

Store them in the Secret the CronJob reads:

```bash
kubectl create secret generic okf-sync \
  --from-file=private-viewer=./private-viewer.jwt \
  --from-file=public-writer=./public-writer.jwt
```

Re-mint before the TTL runs out, with the same `--subject` and kind (a service account,
the default), and replace the Secret. Prune deletes only rows its token's actor wrote
(`process:<subject>` for a service account, `human:<subject>` for a user token), so a
token with another subject or kind leaves the earlier copies in place (the last line
counts them as kept). A link's author is the subject alone: a token with another
subject holds no row of the links the earlier token wrote and leaves them, while a
token of another kind with the same subject is the same link author, lists those links
as its own and retracts the ones that left the bundle between keys it still holds; the
copies it keeps keep their links. `loom revoke-token` retires a leaked one. On a server
with authentication off, a row written without a token carries no actor: a run without a
token prunes only such rows, and a run with one counts them as kept.

- On the public Loom, the job's token is the only writer on the namespace. Its readers
  (a bot in public CI) hold `viewer` tokens.
- On the private Loom, the namespace's writers are the people and agents who publish to
  it. Every other principal that reads it holds `viewer`, so nothing reaches the namespace
  that its writers did not mean to publish.

## The copied namespace is published

Everything in the namespace reaches the public Loom within one schedule interval. Treat a
write to it on the private side as publishing: keep anything confidential in another
namespace. Rows marked `sensitivity: high` stay on the private side (the export leaves
them out unless `--include-high`), and a row that becomes `high` is pruned from the public
side on the next run, unless it was the last row the export would carry: the bundle then
has no concepts, the import refuses it, and the public copies stay. Delete them on the
public Loom with `memory.delete`, or through erasure when the content must go. The export
knows a `high` row by its `sensitivity`, which it reads through `memory.bulk_get`, or by
the `sensitivity:high` tag `memory.set` and `memory.update` add. Against a private Loom
whose `memory.bulk_get` does not return `sensitivity`, every row stays home (the export
counts them under "no known sensitivity"), so the bundle has no concepts and `--prune`
refuses it. Pruning retains version history and does not refuse the removed value: a
later bundle that holds it is written again. Content that must leave the public Loom
goes through [erasure](../features/memory/retention-and-erasure.md).

## Network

The NetworkPolicy allows no ingress. Egress is limited to DNS, the private Loom's web pods
on port 7777, and the public Loom's addresses on 443. A NetworkPolicy matches addresses,
not host names: list the public Loom's addresses in the `ipBlock`, or use your CNI's
host-name policy or an egress proxy when they change.

When the private release sets `networkPolicy.enabled` with `ingressFrom`, add the job's
pods (`app.kubernetes.io/name: okf-sync`) or their namespace to `ingressFrom`. Otherwise
the release's own policy refuses the export.

## Two machines that both write

One person runs a Loom on each of two machines, each with its own store, and writes
memory on both. The machines exchange it through a private git repository that holds a
folder for each of them. A run on a machine imports the other machine's folder, under
an agent named for that machine and with `--prune`, and then exports the rows this
machine wrote itself into its own folder
([`loom export --own`](../features/integrations/okf.md#own-rows)).

Every row keeps one writer, and no file or row is merged. No two machines write one
file, so a pull meets no conflict. A row from the other machine is a copy: the import
stores it under its agent with an `okf:` trace, and the own export leaves it out, so it
never travels back. A search reads the copies beside the machine's own rows. A copy is
`imported`, so with `LOOM_MEMORY_SEARCH_TRUST_WEIGHT` above 0 (the default is 0) it
ranks below a first-hand row.

On the machine `dev-a`, with the other machine `dev-b` and the namespace `NS`:

```bash
cd ~/loom-exchange
git pull --rebase
if [ -d dev-b ]; then loom import dev-b --namespace NS --agent okf-dev-b --prune; fi
loom export --own --namespace NS --out dev-a/NS
git add dev-a
git diff --cached --quiet || git commit -m "dev-a export"
git push        # if rejected: git pull --rebase, then push again
```

`dev-b` runs the same lines with the two names swapped. On a single-user server, as
Loom Lite runs, neither command takes a token; on a server with sign-in,
[the token's actor](#tokens) decides which copies a prune may withdraw.

### The first run

- **The repository gets its first commit before the second machine clones it**, for
  example `git commit --allow-empty -m "Start"` and `git push -u origin HEAD` in the
  first clone. Two machines that each commit in a clone of an empty repository make two
  root commits, which are unrelated histories: a pull that merges refuses them, and
  `git pull --rebase`, the line above, replays one root commit on the other. The first
  commit is needed all the same: the lines above start with a pull, and a pull in a
  clone of an empty repository has no commit to pull and fails.
- **The import names the machine's folder** (`dev-b`), not the namespace's
  (`dev-b/NS`). A machine that has written nothing in the namespace yet, or has deleted
  the last row it wrote, exports a bundle with no concepts. `--prune` refuses such a
  bundle imported by its own path and takes it through the folder that holds it
  ([Import](../features/integrations/okf.md#import)): the copies of the rows that left
  are withdrawn and the run exits 0.
- **One agent for each machine imported from, on every run**, the first included:
  `--prune` withdraws only the rows of its `--agent`. Nothing but the import writes
  under that agent.
- **The other machine's folder appears with its first push.** Until then the `if`
  skips the import.

### What a run changes

The import writes the other machine's new and changed rows, withdraws the copies of the
rows that machine deleted, and writes nothing for a row that has not changed
([what a run writes](#what-a-run-writes)). It sends one `memory.set` for each concept
it writes, or one for the newest where several share a key: every one on the first
import of a folder, later each new or changed one, and on every run each one merged
into another key or refused by a previous deletion.
The export rewrites the files of the rows that changed on this machine and removes
those of the rows that left it. A run with
nothing new on either machine changes no concept file. The root `index.md` and
`log.md` carry the day of the export, so the first export of a day rewrites those two
files and commits them.

The export reads every row of the namespace, the copies too, before it leaves them
out, so it costs what an export of every row costs
([what a run costs](#what-a-run-costs)). The import sends every raw chunk of the folder
on every run, and of its session digests the one of the default session, `-`, of rows
with no user: the server embeds each of them again, writes the chunks again, and writes
that digest when it accepts it. `--no-evidence` on the import skips them.

The digest of a named session does not travel in this flow, and neither does a digest
of a user's rows. An import sends a digest only with its rows, into a session this
machine did not write in ([Import](../features/integrations/okf.md#import)). The copies
land under the import's agent, with no user, in session `-`, so the digest of that
session alone has its rows where the importing Loom looks for them. The import's
evidence line counts the digests it does not send
(`0/1 session digests re-embedded by the server, 1 digest(s) not sent`) and the run
exits 0. The import does not send the default session's digest either while this
machine holds a row of its own under the import's agent, with no user, in session `-`,
such as a copy rewritten here ([an edit of a copy](#an-edit-of-a-copy)).

A machine that stores the other machine's digest of the default session no longer
exports its own. The evidence export reads one digest for each session id, the one
written last. That is the copy, written again each time an import sends it and the
server accepts it, and the own export leaves a copy's digest out.

### A delete

A row is deleted on the machine that wrote it.

| Delete                                                     | On that machine                                                                                                                                        | On the other machine                                                                                     |
| ---------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------- |
| The writer deletes its row                                 | The next export removes the file from its folder                                                                                                       | The next import withdraws the copy (`1 pruned`) and refuses no text                                      |
| The holder deletes a copy (`memory.delete`)                | The copy is gone and its text is refused there: each later import prints `skipped <path>: refused by a previous deletion`, counts it apart and exits 0 | Nothing: the row and its file stay                                                                       |
| Both wrote the fact under one key, and one deletes its row | Its row is gone. Its copy of the other machine's row stays                                                                                             | The next import withdraws the copy of the deleted row. The machine's own row stays                       |
| Both wrote the fact under two keys, with one text          | Its row is gone and the text is refused there: each later import skips the other machine's concept as `refused by a previous deletion` and exits 0     | Its own row stays; it holds no copy, because its import merged the other machine's concept into that row |

A delete of a copy is local: it removes the fact from the machine that holds the copy
and tells the writer nothing. To remove a fact from both machines, delete it on the
machine that wrote it. A fact both machines wrote is two rows with two writers, and each
machine deletes its own: until both have, the fact is still served, on the machine that
kept its row and, when the two rows share a key, through the copy on the other.

### An edit of a copy

A fact is edited on the machine that wrote it; the next run carries the new text to the
other machine. An edit made to a copy does not travel:

- An edit that keeps the `okf:` trace (`memory.update`, the dashboard's edit) is
  overwritten by the next import, which counts the concept as written and prints
  nothing more.
- A `memory.set` under the import's agent replaces the trace, so the row becomes that
  machine's own. Its own export then carries the row, and the writer receives a copy of
  its own fact. Each later import names the file,
  `changed in Loom since the export, not written: export again and re-apply any edit of this file`,
  and exits 1. The line's advice to export again does not apply to a file from the other
  machine's folder, which this machine does not export. The import exits 1 until the
  writer changes the fact again, which the import then writes over the rewritten row, or
  until the rewritten row is deleted: deleting that row lets the next import write the
  other machine's text back as a copy. It ends too when the writer deletes the fact:
  the file leaves the folder, the import has no concept to skip and exits 0, and the
  rewritten row stays, because `--prune` withdraws only copies.

To state something else about the same key, write a row under this machine's own agent:
the machine then holds two rows, its own and the copy, and so does the other.

### What stays where it is

- **A machine never imports its own folder.** With `--agent` the import writes a second
  row for each row the machine wrote. With or without it, the import stores the
  machine's own raw chunks with an import's mark, and the next own export leaves them
  out.
- **Rows with `sensitivity` `high` stay home**, with the raw chunks and session digests
  linked to them, unless the export passes `--include-high`
  ([the copied namespace is published](#the-copied-namespace-is-published)).
- **Git keeps every exported version.** A delete in Loom removes a file from the
  folder and leaves its text in the repository's history, and an erasure does not reach
  the repository.
- **Two texts under one key are not a conflict.** When both machines write a key, each
  holds its own row and the copy of the other's, whatever the two say: a write is not
  compared with other rows of its own key.
- **A link between a row a machine wrote and a copy stays on that machine.** A typed
  link travels when both its keys are rows of one machine's folder and no import wrote
  it: the import marks each link it writes, and the own export leaves a marked link out.

## Related

- [Export memory to Markdown](../features/integrations/okf.md): the bundle format and the import.
- [Kubernetes](kubernetes.md): the chart whose pod security the CronJob copies.
