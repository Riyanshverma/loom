# Deployment moves

`loom deployment move` (`server/cli/deployment_move.py`) moves a deployment onto other
stores with every row it holds, verified: up the ladder of shapes (Loom Lite, a ClickHouse
server, ClickHouse beside the Postgres memory authority) or sideways onto other servers of
the same shape, such as ClickHouse Cloud and ClickHouse Managed Postgres. The operator's
procedure is in [moving a deployment](../operations/deployment-moves.md).

## Why a copy of the stores

A deployment is the rows of its stores: ClickHouse, and under the Postgres authority the
Postgres schema `loom` ([storage authority](storage-authority.md)). Copying them whole
keeps every identifier, hash chain, key, token and timestamp, so nothing has to be mapped,
re-keyed or re-signed, and the copy can be checked row for row. The alternatives each lose
something:

| Alternative                                                                                    | Cost                                                                                                                                                         |
| ---------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `loom instance merge`, `export` and `import` ([consolidation](../operations/consolidation.md)) | built to merge orgs into a deployment that serves others: it maps subjects to the target's accounts and leaves history, runs, tasks and conversations behind |
| the portable dump (`dev/backup_loom.py`, `dev/restore_loom.py`)                                | ClickHouse over HTTP only (no chDB, no Postgres), files on the operator's disk                                                                               |
| `pg_dump` and `clickhouse-backup`                                                              | client tools of the databases' versions on the operator's host, and no check that what landed is what was read                                               |
| ClickHouse's `remote()` table function                                                         | the target must reach the source (Cloud rarely reaches a laptop's Lite), and an `INSERT … SELECT` fires the target's views                                   |

The move streams each store's rows through the process that runs it, so the source and
the target never connect to each other, and a Lite directory, a server behind a firewall
and a managed service are all reachable.

## Shapes and the ladder

A shape is `lite`, `clickhouse` or `clickhouse+postgres`. A move goes up or sideways,
never down (`check_direction`): moving from Postgres back to ClickHouse alone would
rebuild the ClickHouse authority's tables from Postgres, a second migration with its own
verification that no deployment needs. Lite moves only to a server. A cell of a cells
deployment refuses: its placement in the router's directory moves with `loom cell`.

From the source and the target, `steps_for` picks three steps: copy ClickHouse (the
targets name another ClickHouse), copy Postgres (the source runs the Postgres authority)
and switch the authority (the source runs the ClickHouse authority and the target names a
Postgres).

The shapes and the moves open to each are defined once, in
`server/identity/domain/deployment_shapes.py`, which the CLI's direction check and
`deployment.status` both read. Loom Lite keeps its settings file and root secret in its data
directory, so `loom lite --move` runs the move as a child under them, holding Lite's lock;
`loom deployment move` refuses a Lite source with the development secret, since its
children would migrate and record under another root than the one that sealed Lite's
saved credentials.

`deployment.status` (and `loom deployment status`) reads the shape from the settings, the
authority record, each store's version, and `loom.deployment_moves`, and lists the moves
open to the shape with their commands. It answers a token that wields platform_admin, or
anyone with auth off, as the admin routes do: the store addresses it names are no
credential, and with auth off every route is open. It starts nothing. A move needs every
process of the deployment stopped, the one serving the request included, and the copy runs
for as long as the data takes, so it stays a CLI command; the alternative, a job a worker
of the target runs, would need the target's settings before the target serves and a
second way to stop the source.

Bringing two installations into one is not a move. Their rows are sealed under two sealing
roots and signed under two root secrets, some keys derive from org names, and
deployment-wide rows (accounts keyed by email, bot names, OAuth clients, revocations)
collide, so a row copy would have to re-seal every sealed column and re-sign every chain.
`loom instance merge` wraps the logical export and import instead, which map orgs,
namespaces and subjects and write through the target's own write paths. It fetches the
bundle from a Lite directory, a settings file or a running deployment's servers, and keeps
it between the reviewed dry run and the apply: a second export would be a later bundle,
with another plan digest.

## Versions

A deployment's version is what its stores applied: each store's migration ledger against
the files a build carries (`server/identity/domain/deployment_versions.py`, read by
`server/cli/deployment_version.py`). Three rules follow, so that no step changes a type and
a version at once and none reads rows another version wrote:

- **An upgrade keeps the type**, from the release line before
  (`server/core/schema/upgrade_floor.py`): `loom migrate` and the boot refuse stores whose
  ledger stops short of that line's newest migration, and name the release to upgrade to
  first. A new deployment is not an upgrade. A run that finds a ledger empty puts its aim,
  the last migration it applies, on its first file's row: ClickHouse's `applied_by` ends
  with ` (new deployment to N)`, and the Postgres ledger's `new_deployment_aim` holds N. A
  ledger below its aim is that run stopped short (a failed file, a killed boot), and the
  next run resumes it whatever the floor (`upgrade_floor.stopped_short`). At its aim the
  store may serve, or `loom backup restore` may load a backup into it after
  `loom migrate --target`, so the floor judges it as any other ledger. The mark cannot see
  an older build: a first install that stopped short and was rolled back to an older image,
  which finished the ledger or served it, is resumed by a later build as new. A run that
  applies judges a refusal again on the ledger it reads under the migration lock: the
  processes of a new deployment boot together, and one that read the ledger while another
  recorded the first files waits for that run rather than refusing. Each release sets the
  floor to the line it follows.
- **A move changes the type of a deployment at this version.** `loom deployment move`
  reads the source's ClickHouse and Postgres ledgers before its plan and refuses any
  pending or unknown migration, and never migrates the source itself. A move run with
  the build the deployment runs copies tables whose columns match by construction, and an
  upgrade that failed half way cannot hide inside a move.
- **A consolidation joins one type and one version.** An absorb compares the source's
  ledgers and this deployment's with its build, and the two shapes; an export records the
  source's shape and ledgers in the bundle manifest, and every import plan (the CLI's, the
  transfer worker's, `loom instance merge`'s) refuses another shape or version. A merge
  from a running deployment compares the servers' release before it asks them to export.
  Each refusal names the upgrade or the move that settles it.

The alternative, translating rows between versions or types inside an absorb or a merge,
would put a second migration path beside the one every upgrade runs, for data that the
ordinary upgrade and move already carry.

## The ClickHouse copy

`server/cli/move_ch.py` holds two clickhouse-connect clients of its own: one on the source
(chDB's in-process client for Lite) and one on the target. The process's one client
(`server/core/ch.py`) binds the deployment's server. The bulk copy streams Native bytes
it never decodes. The rows a move reads back and inserts again (its records, the
source's directory and `released` rows, the revocations and the resealed rows) go
through the move client, which marks every naive time UTC before an insert
(`move_ch.connect`): the driver answers times naive and would insert them in the host's
zone.

- **Both sides run this build's schema.** The source is migrated first, and the target is
  prepared by this build's `loom ch-setup` and migrations, run as child processes under
  the target's settings and the source's authority. `check_columns` refuses a table whose
  stored columns differ.
- **What is copied.** Every MergeTree-family and KeeperMap table of the database, except
  the runner's ledgers and locks, the live process tables, the target's own analyst key
  and the moves' and absorbs' records (`NOT_COPIED`, each with its reason;
  `tests/unit/test_deployment_move.py`). Views are not copied: the target's migrations
  created them, and their target tables are copied as tables.
- **The SLI roll-up.** `sli_minute` lives in a database of its own beside the schema
  (`ch_telemetry_database`) and keeps 400 days of service-level minutes, where a refold
  reads only the ledger's last 31: past those, the roll-up is the only copy. Its database
  is copied the same way after the schema's, found on each side as the one whose refresh
  view folds that schema's ledger (`move_ch.telemetry_database`), and recorded in the
  schema's `move_partitions` under the `loom_telemetry.` prefix. Where more than one
  database's view folds the ledger, as after `LOOM_CH_TELEMETRY_DATABASE` changed, which
  one holds the minutes the deployment reads is not the store's to say: the move refuses
  such a source before it prepares the target, and such a target once migrated, before
  the first row is copied. The dry run's plan marks the refusal.
- **A partition at a time.** A partition is read from the source in ClickHouse's Native
  format and written as it arrives into a staging copy of the target's table, then replaces
  the target's partition (`REPLACE PARTITION`). No materialized view fires on the target,
  so a row lands once, in its own table, and a partition copied twice is replaced, not
  doubled. The insert keeps materialized columns as stored and turns off deduplication and
  merging on insert; merges are stopped on the staging table.
- **Verified.** The source partition's active part set is read before the read and again
  after the check: unchanged, the stream and the check saw exactly those parts (else it is
  read again, up to five times). The rows written must equal the rows a read of the source
  partition returns: the parts' stored count, or a `count()` where a lightweight delete
  masked rows the parts still store until a merge (`has_lightweight_delete`). The staging
  copy must match the source partition by its row count and a sum of `cityHash64` over
  every stored column before it replaces the target's partition, which is not read back:
  the target's own refreshable views append to their tables on their schedule. A
  collapsing engine keeps, of one key's rows, the one its parts' block order decides (the
  last without a version or at a version tie, `anyLast`, a collapsing sign), and a read on
  several threads interleaves the parts: such a table is copied a source part at a time,
  in block order, each read on one thread and inserted as a part of its own
  (`move_ch.ordered_parts`), and its staging copy must also read as the source with
  `FINAL`, by count and hash. One whose staging copy merged on arrival holds fewer rows
  than the source, and is checked by what a read with `FINAL` sees on both sides instead,
  its rows and their hash.
- **Refreshable views.** A server's views keep running through a move. One that folds
  what the source took last appends to the source's table, so the next pass copies that
  partition again, and the target's own views fold, from the target's copy of the base
  tables, whatever the copied roll-ups had not. A Lite store's views start as the move
  opens it: each running refresh is let finish, then the views are stopped for as long as
  the move's process runs (`hold_views`), so the store holds still while it is read. A
  last pass from a server first waits for its views to fold what its processes took last,
  the SLI roll-up's included (`move_ch.settle_roll_ups`): until each refreshed past the
  processes' last beat, in the ClickHouse `instances` table or, under the Postgres
  authority, in the source's Postgres (`move_pg.last_beat_ms`). The checks that the
  source's processes have stopped read both stores the same way, the move's and the
  absorb's alike (`move_ch.live_processes`, `move_pg.live_processes`).
- **Recorded.** Each verified partition is recorded on the target in
  `loom.move_partitions` with the hash of the source part set it was read from. A later run
  of the same move copies only partitions whose part set changed, and drops target
  partitions the source no longer holds. That makes a stopped run resumable and a pass
  made while the source serves (`--allow-live`) a pre-copy that leaves the stop only what
  changed since. A lightweight update's patch part, listed under
  `patch-<hash>-<partition id>`, belongs to the partition it applies to: its name joins
  that partition's part set and its block number the partition's mark, and the
  partition's rows are counted by a read, which applies it.
- **Another partition layout.** Under the Postgres authority the migrations create the
  memory tables and the tenant tables without a partition key
  ([partitioning](clickhouse.md#partitioning-and-ttl)), so a table can be partitioned on
  one side and not the other. Such a table is copied whole into one staging copy of the
  target's table, whose partitions then replace the target's; it is checked and recorded
  whole, under the partition id `*`.
- **KeeperMap tables** are copied key by key after the target's keys are removed, and
  checked by their key count.

## The Postgres copy

`server/cli/move_pg.py` copies schema `loom` between two Postgres databases on asyncpg
connections of its own:

- The target is migrated by this build's Postgres migrations on a session of its own
  (`pg_migrate.migrate` with the move's connection): the deployment check of `loom
migrate` would refuse a database that records no authority yet.
- Every copied table on the target is emptied in one `TRUNCATE`, in a transaction with the
  user triggers off on each table that has any (the governance journal's refuse a
  `TRUNCATE`), then each is copied whole with `COPY`, its binary form between servers of
  one major version and its text form otherwise. The tables a foreign key references are
  copied in an earlier round than the tables that reference them. Each table's copy is one
  transaction with its user triggers off: a copied row already holds what a trigger
  derived at the source, and the task counters' statement triggers would count every task
  twice.
- A partitioned table's partitions the target lacks (the past hours of the journal and of
  the published document copies) are created first with the source's bounds; generated
  columns are left to the target.
- Every sequence takes the source's value, and every table is checked by its row count
  and a sum of `hashtextextended` over its row's text, rendered in fixed session forms on
  both sides.
- Not copied: the migration ledger (the target's own), the process leases and heartbeats
  (`instances`, `cell_heartbeats`), and the cell tables, which a deployment that is not a
  cell leaves empty (the move refuses one that is not empty).

## The switch to Postgres

Moving a ClickHouse deployment to `clickhouse+postgres` runs `loom authority switch`
([the offline switch](authority-migration.md#the-offline-switch)) under the target's
ClickHouse and the target Postgres, then `loom migrate` under the Postgres authority, which
runs the first boot's one-time steps. A target ClickHouse is migrated under the source's
authority, so the switched deployment keeps the partitions its tables had, as a switch in
place does.

## Records and fences

Each store keeps `loom.deployment_moves`, one row per move and role (`source`, `target`),
replaced as the move's state changes: `copying`, then `moved`, and for the source
`released` once the operator lets it serve again, which keeps where it moved to and when.
A row names a Postgres by `host:port/database` alone, read from the URL as asyncpg reads
it (`deployment_shapes.postgres_parts`), with the environment's `PGPORT` as the port of a
host the URL gives none: a target Postgres URL that names no host or no database, or names
a service, is refused, and so is a `PGPORT` the driver would refuse. A move that copies
the ClickHouse prepares the target, then writes the source's row `copying` before its
first copy, then the target's; one that keeps the ClickHouse writes the target's row
there. So the source's ClickHouse records every move of it that has not finished, and
every row `copying` there but an absorb's is one (`_begun`): no move or absorb copies the
table, so a row is not matched by how the source was spelled when it was written. When the
move ends, the target's row is set `moved`, then the source's; a run that finds the
target's row `moved` and the source's `copying` under its id, or missing, writes the
source's alone. Two fences keep two copies of one deployment from serving at once:

- **The source's ClickHouse.** At boot, before Postgres or the migrations, a server whose
  ClickHouse records itself the source of a completed move refuses to start, naming the
  target (`server/core/moved_away.py`). `loom deployment move --release-source` writes
  `released`; on a Loom Lite directory `clickhouse-loom-lite --move --release-source`
  (`loom lite --move --release-source` with the `loom` CLI) runs it under Lite's settings,
  and Lite's refusal names that command, with `--path` for a directory other than the
  default. `loom deployment move` refuses those stores as a boot does
  (`deployment_move.check_not_moved_away`): no process of them beats, so the check that
  the source stopped passes, and a second move would land another copy that serves.
- **The authority epoch.** A Postgres copy gives the target's authority record the next
  epoch, in the target ClickHouse first and then the target Postgres. A process pointed at
  the target ClickHouse and the source Postgres (one setting changed, another forgotten)
  finds two epochs and refuses (`pg.same_deployment`). The epoch fences the source's
  Postgres where only Postgres moved and the ClickHouse is shared, which holds no
  `source` row for it: `check_unfinished` compares the two records as a boot does
  (`postgres_mismatch`, which the absorb's check of a source Postgres shares), and refuses
  a ClickHouse record of another authority than the command's configuration.

A move that stopped part way finishes where it began (`deployment_move.check_unfinished`).
A run naming another target than an unfinished move of this source on the source's
ClickHouse is refused, whatever ClickHouse it names: the move may have written the record
it moves to, and its target may serve. A rerun naming the target resumes:

- **The records.** While the source's ClickHouse holds an unfinished `target` row of a
  move of this source to the named target, that move keeps the ClickHouse and already
  wrote there the record it moves to (a switch's freeze, the next epoch): the records are
  not compared.
- **What the target holds.** A resume needs the target's own row and the source's under
  one move id (`_resumed`), and skips the check that the target holds no other
  deployment. A target ClickHouse that holds a row `copying` this run does not resume (an
  abandoned move's, or another deployment's move under way) is refused before that check
  (`_check_unclaimed`). The record names the target Postgres by its address alone, so a
  resume refuses a target Postgres that records another deployment, and names the abandon
  when it cannot read it.
- **Taken over.** Once the target ClickHouse and Postgres hold the next epoch and the
  source Postgres does not (`_epoch_taken`), or a switch to Postgres began on the target
  ClickHouse, the targets are the deployment's (`_taken_over`): servers named with them
  start and beat there, so a resume copies neither store again, which would put the
  source's rows and authority record back over theirs, and runs the first boot steps and
  the records. Before that, the copies bring the source's records, and a resume copies
  again only while no process beats on what it copies into (`_check_target_stopped`),
  checked before the first row.

`--abandon` deletes the source's rows of its unfinished moves, after which a run may name
another target. For a move that keeps the ClickHouse it is refused once the source's
records disagree with its configuration (`_check_recorded`): the move wrote the record it
moves to, and its target serves the deployment. It is refused too while a switch to
Postgres has marked a copy of the memory (`loom.authority_copy`, which
`loom authority switch --abort` keeps), which every erasure, redaction and purge also
updates: the operator truncates the marker, as for an abandoned pre-copy. A move to another
ClickHouse writes no authority record on the source before its fence, so its abandon is
the operator's word that the target serves nothing; the target keeps what was copied and
its own row, which no later run resumes.

Nothing is deleted from the source.

A move refuses while an absorb begun on its source has not landed
(`deployment_move.check_no_absorb`): the absorb's claim, record and units are rows of
`move_partitions`, which a move does not carry (`move_ch.NOT_COPIED`). On the new stores
the absorb could neither land nor delete what it copied, and no claim would keep its orgs'
names. The refusal names each absorb and its abandon.

## Absorbing an installation

`loom instance absorb` (`server/cli/instance_absorb.py`, `server/cli/consolidate_ch.py`)
copies every row some orgs hold in another deployment's ClickHouse into this deployment's
tables, which serve other orgs. It is the move's copy narrowed to the orgs and appending
instead of replacing:

- **Which tables.** Every table with an `org` column the live schema has, read from
  `system.columns`, as an org's erasure reads them, except `NOT_CARRIED`: the moves' and
  absorbs' own records, leases and claims of the source's processes, caches, request
  replays, sign-in sessions, the governance outbox and the grants to SQL users. A grant
  names a ClickHouse user, which this deployment's ClickHouse may hold under the same name
  for someone else, so the operator grants each again here. The outbox's records of
  removals serve restores of the source's own backups and are read in its commit order: a
  back-dated row would land behind this deployment's reads, and a restore here holds none
  of the orgs' rows from before the absorb. A KeeperMap table holds only leases and is
  skipped.
- **Appending.** The orgs are new here: a first pass refuses one this deployment holds an
  account, namespace or memory of (`held_orgs`), or rows of in any table the absorb
  copies, the SLI roll-up's included (`held_rows`, such as a ledger row of a token minted
  here for it), as the Postgres side refuses its rows (`consolidate_pg.held`). A later
  pass refuses the same of each org new to the absorb's record, one the source took on
  since, before the claim names it, and one another absorb of the source began here
  (`_refuse_beside_named`): each pass deletes the orgs' rows in the units it copies as its
  own (`instance_absorb._preflight`). Every pass also refuses an org new to its record
  that an absorb from another deployment claims here and has not landed
  (`_refuse_begun_elsewhere`): that absorb claims an org before its first rows land, and
  until it lands each of its passes deletes the org's rows here, those of an org of the
  same name another absorb landed meanwhile included. Once it landed, the org's rows are
  held here, refused as above. The refusal names that absorb's source. Under the
  ClickHouse authority it offers
  `loom instance merge --from-env <source settings file> --org <org>=<another name>`,
  which keeps two teams' orgs of one name apart, with the source's other orgs by `--org`;
  an org the source took on after a `*` absorb began is merged so and deleted on the
  source (suspended with `org.update`, then `org.delete` with `immediate` and a reason,
  until `org.get` reads it `deleted`), as that absorb's next pass takes every org the
  source holds. Under the Postgres authority an absorb brings every org its source holds,
  and that source, with no org directory, lets none go: the refusal offers a merge of
  every org instead, and once an absorb began, an org its source takes on whose name an
  org here holds or another absorb claims keeps it from landing, so such a source takes on
  no org (no token is minted for a new one) while an absorb of it runs. The refusal of a
  later pass offers the way out: abandon the absorb (**Abandoning an absorb**) and merge
  the source's orgs. A pass claims the orgs before it
  checks them (`ORGS_CLAIM`, which the checks of other absorbs, imports and creates read),
  runs these checks again once its claim names them (`_check_claimed`), and records them
  only once they passed (`ORGS_RECORD`). On finding another absorb's claim, or rows an
  import or a merge wrote since, or on any other failure of the check, it puts its claim
  back as it was (none on a first pass) and stops, so of two absorbs that checked at once
  at most one copies. Should that write fail too, the claim still keeps the orgs from
  others, and since no record names them, the next pass checks them again and no pass
  deletes their rows as its own; when no next pass comes, an abandon of the absorb lets
  the claim go, as the refusal says. The checks read with sequential consistency, exact on
  SharedMergeTree and on one server; on a self-managed ReplicatedMergeTree cluster a
  replica can miss a claim no quorum wrote (`loom doctor`'s `replica_consistency` line).
  An import or a merge into such an org, and an org created or signed up under its name,
  are refused as well (`server/core/absorbs_here.py`). Two cases are not: an import or a
  create that checked before the claim and writes after the pass's second check, and N-1,
  serving beside N while a rollout runs a `--live` pass, whose `org.create`, sign-up and
  import worker read no absorb's claim: no import, merge, org create or sign-up names the
  orgs of an absorb under way. Rows of orgs new here collide with none: ids are random,
  every content key starts with `org`, and accounts are rows of their org. Each source
  partition's rows of the orgs are read into a staging copy of this deployment's table,
  checked there against the source's by count and row-hash sum (the source's part set
  unchanged across the read and the check; a collapsing engine's rows copied a part at a
  time in block order and read with `FINAL` alike, as in a move), and attached with
  `ATTACH PARTITION … FROM`, which appends parts beside the other orgs' and fires no
  materialized view; the views' own tables are copied as tables. A table the two sides
  partition differently (a deployment moved to ClickHouse and Postgres keeps the
  partitions a deployment created under Postgres lacks) is one unit, over the source
  partitions that hold the orgs' rows: its record, the part set its read is checked by and
  its verdict after the commit leave out the partitions of other orgs' rows alone, so
  their writes neither keep a pass reading nor refuse it.
- **Roll-ups.** A refreshable view folds its source tables into its own table past a
  watermark, and the absorb copies both. Most keep the watermark in a sentinel row of org
  `''`, which no absorb copies; one that reads it as the largest value across every org's
  rows has that column set to the epoch on each row copied (`RESET`), so a source's newer
  mark cannot move this deployment's past rows it has not folded. This deployment's views
  may fold a copied row beside the roll-up of it copied from the source, and it must count
  once:
  - The cost, spend and SLI roll-ups sum the ledger's rows taken past their mark
    (`agent_events.ingested_at`, `agent_events_private.ingested_at`). A row the source took
    after this deployment's mark would be folded here a second time, so each copied ledger
    row is taken at the epoch here (`RESET`), below every mark: the source's roll-ups stay
    its only fold, and a copied row's `ingested_at` reads the epoch here, in
    `sql_v1_agent_events` too.
  - The memory roll-ups fold past a value the source wrote (a memory's version, an
    exposure's time) and keep distinct sets, maxima or a row's latest version, which a
    second fold of a row leaves as they were (`tests/unit/test_absorb_tables.py`).

  The copied roll-ups must then hold the source's last rows. The last pass first waits
  until the mark of each of the source's cost, spend and SLI roll-ups
  (`move_ch.ledger_marks`) reached the newest ledger row the source took. A refresh folds
  at most an hour past the first row it has not folded, so a source whose views fell
  hours behind takes a refresh, a minute, for each hour: the wait lasts while a roll-up
  still behind writes a higher mark, and ends three minutes after none did
  (`move_ch.settle_ledger`). A roll-up that caught up writes a higher mark each minute,
  and the spend and SLI views' floors rise with the clock, so neither counts as a gain. A
  roll-up still behind then refuses the pass, since a ledger row its view had not folded
  would count in no roll-up of this deployment; the refusal names it, and a run once its
  views caught up goes on. A pass the instance transfers worker cuts off ends the wait as
  it ends a copy, to resume. The pass then waits, up to three minutes, until each of the
  source's other appending views refreshed at least `FOLD_LAG_S` after its last process
  stopped (`move_ch.settle_roll_ups`), and names any still behind.

- **The SLI roll-up.** The orgs' rows of `sli_minute`, in the database beside each schema
  (as in a move), are content: each pass absorbs them first, so before the Postgres copy
  and the identity tables, recorded in the schema's records under the `loom_telemetry`
  alias (`consolidate_ch.absorb_telemetry`). Its mark is a row of org `''`, which no
  absorb copies. Each pass refuses before any copy where this deployment holds no SLI
  roll-up and the source does, or where more than one database's view folds either
  side's ledger (`instance_absorb._check_roll_ups`).
- **Values tied to a deployment.** A credential sealed under the source's sealing root is
  opened with it and sealed again under this deployment's (`secrets_at_rest.sealed_from`);
  the crawl approval names the source's scope and signing authority and is cleared. A pass
  without the source's sealing root leaves those values out, and its unit's record says so
  (`UNSEALED`): a later pass with the root copies the unit again until the Postgres copy
  commits; from then on the orgs are served here, so the unit keeps how it was copied and
  the pass names its table, whose credentials are set again here. A bot is keyed by name
  across the deployment, so one is copied only under a name no other org's bot holds here,
  and never one that wields platform_admin, which reaches every org, each judged by the
  version of it a read with `FINAL` keeps on the source: an older version of a bot since
  made an admin, or moved to another org, stays behind too. A held document value's key
  (`knowledge_held_items.match_hmac`) is an HMAC under the source's hold key, and the
  placeholders in the copied text and the row's ids derive from it, so the rows land as
  the source wrote them, the value sealed again: a later write of the same value here is
  keyed under this deployment's hold key, does not meet the source's decision on it
  (released or purged), and holds it again. An entity record's match and person keys are
  hashes under the source's entity hash key, and no record holds those values in clear, so
  the records stay behind, as an export leaves them (`consolidate_ch.NOT_CARRIED`): a
  record comes back when its origin next writes its key here, hashed under this
  deployment's key, and until then the copied alias rows of its address lead to no record.
  The entity pairs (`loom.entity_pairs`), keyed by org and address, are copied with the
  admins' decisions they hold. An open suggestion is written again once its records are; a
  decided pair keeps its person keys under the source's key, which no erasure step reads:
  a user erasure finds the pairs its user wrote or revoked by name.
  Values derived from the org's name (person tags, personal collection names, suppression
  hashes, `audit_log.row_hash`) stay valid because the org keeps its name; renaming an org
  on the way in would have to recompute each of them, so a rename goes through
  `loom instance merge`.
- **Passes and the cutover.** Each attached partition is recorded in `move_partitions`
  under the absorb's id with the source's part set and a digest of the run's orgs. The id
  is `*` for a run that brings every org the source holds, whether it names them or not,
  and the orgs it brings otherwise. An org the source takes on between passes leaves `*`
  the same: that run's digest differs, so each partition is judged by its tally over the
  run's orgs, and one holding the new org's rows is copied again. The record also holds
  the orgs whose checks its passes passed, whose rows they copy here (`ORGS_RECORD`,
  written after the claim and the checks, before a new org's first row lands). An org the
  source no longer holds at a later pass, deleted there between passes, never landed here,
  so what earlier passes copied of it is the absorb's alone: the pass deletes the objects
  in this deployment's bucket its rows name, then its rows in every table the absorb
  copies, then under the Postgres authority the vector state this deployment's workers
  derived from them, and records the orgs without it. A run that names such an org keys
  the record its first pass keyed and leaves the org out of the pass; only a first pass
  refuses an org the source does not hold. A run of an absorb that did not land, none of
  whose orgs the source holds now, copies nothing and deletes what was copied of them,
  refusing once nothing of them is left here; a run of every org while the source holds
  none takes the `*` absorb begun here (`instance_absorb._orgs_of_whole`), which then
  fences the source it landed from, or deletes what it copied. A run whose own key no pass
  recorded takes the one begun absorb it is a run of: it names only orgs that absorb
  copied, and each of those the source still holds, and for `*` every org the source
  holds. So the run of the remaining orgs, which the refusal beside a begun absorb asks
  for, goes on with it, and one of `*`'s orgs alone, while the source holds others, is
  still refused. A run of a landed absorb answers for the orgs it brought, deleted on the
  source since or not, and an org it names that the source let go before it landed is none
  the source took on. Once the Postgres copy committed, any change of the orgs refuses
  instead, an org the source took on included, before a unit copies a row of it. Once a
  `*` absorb has begun, a first run of some of its orgs is refused until it lands, as it
  would copy them twice; once an absorb of some orgs has begun, a first run of any of them
  under another record, or of every org the source holds, is refused for the same reason,
  naming that absorb's `--org` and those of the orgs no absorb brought. A run of some orgs
  whose source has let its other orgs go since names every org the source holds: it
  resumes the record of those orgs, landed or not, unless a `*` absorb was begun that has
  not landed or that brought one of them. Under the ClickHouse authority such a run also
  keys its own record when a landed `*` absorb brought none of its orgs: the source,
  released, took them on and let that absorb's orgs go. Under the Postgres authority an
  absorb takes the whole source once, and such an org comes by a merge. A later run copies
  again only a partition whose parts or tally changed, after deleting the orgs' rows the
  earlier pass attached there (an org held nothing here when it joined, and while the
  claim names it no other absorb, import, merge or org create takes it but in the cases
  **Appending** names, so those rows are the absorb's own). Under the ClickHouse authority
  an org with no directory row here serves as its tokens claim, so a token for the orgs
  used here between passes would write rows that the next copy of their unit deletes: the
  plan of a pass while the source serves says to use none until the last run lands. A pass
  while the source serves (`--live`) holds back the identity tables (`IDENTITY_LAST`), so
  nobody signs in to an org still landing; the last pass, with the source stopped,
  attaches them and records the absorb in this deployment's `deployment_moves` (state
  `moved`). A later run of the same absorb reads that row and copies nothing: a copy then
  would bring the source's fence along. A run of every org the source holds that finds a
  landed `*` absorb refuses the orgs it did not bring, which the source took on since (a
  released source serves again: under the ClickHouse authority it is released to take on
  others, its absorbed orgs deleted there, or once this deployment no longer serves them,
  so that one deployment serves each org), naming them; each comes by its own run with
  `--org`, or, under the Postgres authority, where an absorb takes the whole source, by
  `loom instance merge`.
- **Abandoning an absorb.** `loom instance absorb --abandon <id>`
  (`instance_absorb.abandon`; `instance.absorb` with `abandon`, a transfer that holds no
  credential; **Abandon** on the dashboard's deployment page) undoes an absorb begun here
  that has not landed, which `deployment.status` lists by its claim
  (`absorbs_here.begun`). It first writes its abandon mark
  (`consolidate_ch.ABANDON_MARK`), which every pass of the absorb refuses until the
  abandon ends, then deletes its units, then, by the record alone, the objects in this
  deployment's bucket that the recorded orgs' rows name, those rows in every table the
  absorb copies, the SLI roll-up's included, under the Postgres authority the vector state
  this deployment's workers derived from them, then the absorb's `copying` row in
  `deployment_moves`, its record and its mark, and its claim last
  (`consolidate_ch.forget_absorb`), so no other absorb, import or create takes the orgs
  before their rows are gone. These rows are the absorb's own, as for a later pass that
  copies their units again. A claim that no record joined, which a first pass that stopped
  after claiming leaves, deletes no row. An abandon that stops part way is run again: it
  lists what is left from the rows that remain. Once the absorb landed, or under the
  Postgres authority once its Postgres copy committed, the orgs act here and it refuses.
- **Fencing the source.** Once no active org of the source is left, the source's
  `deployment_moves` takes the row a move writes (role `source`, state `moved`), and its
  boot refuses; under the ClickHouse authority the absorbed orgs are suspended in its own
  org directory first, so with auth on a release (`--release-source`) serves none of them
  until each is deleted there or, once this deployment no longer serves it, reactivated
  (the refusal and the release say so when the row's `from_shape` names the ClickHouse
  authority and the process gates orgs on its directory, `moved_away.orgs_held`; under the
  Postgres authority, with no directory on either side, or with auth off, the refusal
  offers a release only once this deployment is gone). When it keeps other orgs, the
  absorbed ones are suspended in its own org directory (`loom.org_directory`, as
  `org.update` would write them), which its gate and workers already refuse with auth on,
  and its row takes state `copied`, which no boot reads. An org of the source suspended
  there counts as given away only when this deployment holds it; one suspended for another
  reason keeps the source serving its rows, and so does an active org of its directory
  with no namespace yet. Either is written after this deployment's record, so a run that
  stopped between the two finishes the fence on its rerun. A rerun of an absorb that
  recorded the source `copied` judges the absorbed orgs too, so one reactivated there
  (once this deployment let it go, one deployment serving each org) keeps it serving, and
  fences it whole once no org is left, unless the source was released since
  (`instance_absorb._released_since`); a source this absorb fenced whole, or released
  since, is left as it stands. The source's row is keyed by the absorb's key, which every
  deployment gives an absorb of that source alike, so the row's target and start tell
  whose it is (`instance_absorb._same_absorb`). Another deployment's row that reads
  `moved` is that deployment's fence, whenever it was written, and refuses: both
  deployments then serve the orgs, and the refusal says to keep them on one and delete
  them on the other with `org.delete`. One that reads `released` or `copied` is fenced
  over when it was written before this absorb landed; one written after is that
  deployment's own: it stays, and the run names it. The two times are stamped by two
  deployments' hosts, so their order holds while the clocks agree to within the time
  between the two writes. Last passes of two deployments over one stopped source both
  copy, so a last pass checks the source's rows again before its identity tables and
  Postgres copy and just before the record that lands it
  (`instance_absorb._Landing.refuse_taken_meanwhile`): a pass that checks after the other
  deployment's fence is refused before it lands. That refusal names the absorb's abandon
  until a last pass committed its Postgres copy here; from then the orgs are served here,
  which no abandon undoes, and it says that both deployments serve them. A run of an
  absorb that landed here, whose key another deployment's fence names, is refused the same
  way. Any refusal of orgs another deployment took says so, naming those of them that an
  absorb of the source that landed here before the source's row of it was written brought,
  whatever that absorb's key, or that the pass's committed Postgres copy brought
  (`instance_absorb._served_from`). An absorb that landed after that row read the stores
  the source moved to, unless the row is another deployment's `moved` fence under its key:
  that landing passed its last check before the fence was written. One whose `copied`
  fence the source holds left the source refusing its orgs, except those an admin
  reactivated in the source's directory since, once this deployment let them go. The
  source served none of the others' orgs when it was taken, so none of them is named. A
  refusal of the whole source keeps its own advice for the source's other orgs, which are
  absorbed from where they went: those of no absorb that landed here, whenever it landed,
  the first 20 named (`_landed_records`).
- **Under the Postgres authority** (`server/cli/consolidate_pg.py`), both sides run it,
  the source's orgs are read from its Postgres `loom.namespaces` (its ClickHouse holds a
  mirror a delivery behind), and the last pass also copies the orgs' Postgres rows, after
  the content tables and before the identity tables (`Absorb.commit`). What grants a way
  into an org there (its namespaces, grants, admins, accounts, bots and sign-in
  connections) is Postgres's, so nobody reaches the orgs here before that copy commits.
  The identity tables land right after it, then the originals' tables
  (`absorb_objects.CH_TABLES`), in the last pass alone (`Absorb.after_copy`): this
  deployment's blob GC deletes a ClickHouse bytes row no
  Postgres catalog row names once it is `document_blob_min_age_seconds` old, the copied
  rows keep the source's write times, and the catalog comes with the Postgres copy. So the
  last pass copies every original, and takes as long as their bytes. The copy is one
  transaction on this deployment's Postgres: copy each carried table's rows of the orgs in
  foreign-key order with the triggers on (the task counts are derived from the copied
  tasks), compare each table's count and row-hash sum with the source's, write the
  absorb's row in `loom.absorb_copies` (the orgs, the bot names other orgs held here,
  whose source bots stay behind, and the source's rows of the orgs in each carried table
  that the copy brings by count and hash sum over every column), copy again the originals
  the blob GC may have taken, raise the sequences, lock `loom.machine_identities` against
  writes and refuse a bot name another org saved here while the copy ran (a name is one
  org's at a time), carry the revocations, commit. Bot saves here wait from that lock to
  the commit, each for at most its statement timeout (`pg_statement_timeout_ms`), and
  reads go on. A save locks the table before it reads which org holds its name, so one
  that waited reads the bots the copy landed, and refuses a name another org than the one
  its caller read now holds (`pg_machines.save`), which the caller sends again.
- **After the Postgres copy commits**, the orgs' bots and accounts act here, so nothing of
  the orgs is deleted here (`Absorb.committed`, from the absorb's `absorb_copies` row or
  the copy in this run). A later last pass compares the source alone with that row, as
  serving the orgs changes their rows here and the stopped source's must not change: it
  takes the copy while they match, and refuses, naming the tables, once the source wrote
  or holds other orgs (`consolidate_ch.Diverged`). Rows of the orgs here with no such row
  refuse the copy: no absorb copy wrote them. A ClickHouse unit recorded before the commit
  whose source parts changed stands while the orgs' rows read as its record keeps them,
  read with FINAL where the engine's merges collapse rows: a merge, and the org `''` marks
  a stopped source's refreshable views still append each minute, leave them so. That read
  hashes each aggregate state by its result (`move_ch.row_hash`), which no merge order
  changes. A `uniqCombined` sketch may read the same after a row folds in, and `quantiles`
  and `quantilesTDigest`, which sample, are left out, so each table that stores one also
  stores a column every write to it raises (a `count`, a version watermark, a document
  count, the SLI roll-up's `requests`), and no table those views append to sums a float
  (`tests/unit/test_deployment_move.py`). Once they read otherwise, it stands while the
  source took no write there: a TTL deletion changes them but raises no part's block
  number or mutation version (`Partition.mark`, kept in the unit's record), so the unit is
  recorded again as it reads; one the source wrote to refuses alike. In a table a
  refreshable view appends to, its views raise the marks with org `''` rows each minute,
  stopped or not, so a unit whose orgs' rows only fell in number, as a TTL deletes them,
  stands whatever its marks; one whose rows grew or changed in place took a write of the
  orgs and diverged. A unit of an identity or originals table no run recorded (the run
  stopped before it) lands beside what this deployment wrote of the orgs since the commit,
  such as the link a sign-in here writes: nothing here is deleted, and a staged partition
  is attached unless it is here already (a run that stopped between its attach and its
  record): where merges collapse rows, once each of its keys is, as a merge here since the
  attach drops the versions a newer row of their key supersedes and sums counts; elsewhere
  once each of its rows is. A content unit no run recorded refuses: the run that committed
  copied every content unit before it. The row also refuses a pass while the source
  serves. This deployment's own workers write the orgs' vector index and postings state
  (`chunk_vector_state`) from the chunks the ClickHouse passes landed, before the copy and
  after it (`WORKER_STATE`): the copy writes the source's row over theirs where both hold
  its key, as it matches the ClickHouse rows the passes copied, keeps the rest, and the
  finding of rows here does not read that table.
- **Which Postgres tables.** Every Postgres org table has one class, checked against the
  erasure's list: carried, each sealed value sealed again under this deployment's root
  (the registry's columns, and those of the repository and document-source registries,
  whose heads hold them in Postgres), a crawl approval cleared, a bot landed as in the
  ClickHouse copy, and the content keys (`content_keys`) with the memory and document rows
  sealed under them and the wraps the keys are stored under (`content_key_wraps`), so
  those rows open here, and the orgs' key retirements (`content_key_retirements`), so one
  owed or under way goes on here (each column that counts against one of the source's own
  counters takes the value this deployment's files hold, `RESTATED`: an erasure's answer
  key deletes wait on no rewrite here, as those keys stay behind, and every wrap
  generation below the oldest carried one is out of this deployment's files); a queue to
  the source's ClickHouse, which must be empty (`OWED`: a delivery there would name a
  ClickHouse whose copy is here already, a re-sent task event would land twice, and a
  security mirror the ClickHouse copy brings would stay behind its head; a records
  commit's unsent `record.publish` job refuses it too, while a finished one is carried);
  left behind (the source's sends, claims, enrolled workers, replays, cache counters,
  sign-in state, upstream budgets, read-your-writes marks, the governance outbox and the
  grants to SQL users, as in the ClickHouse copy; the content directory stays behind too:
  its rows name the source's content shards, which no pass reads); or derived
  (`task_counts`, and each org's mark in `code_repos_changes`, taken from this
  deployment's sequence so that every process reads the copied repositories). The copy
  needs the hourly partitions of the journal and of the published document copies for the
  rows' hours: its session holds each table's partition lock, adds them with the partition
  workers' statements, and keeps the drops off until it commits. Each sequence is raised
  to the source's value, never lowered. The security mirror's deliveries hold the last
  pass back whatever org they name. A source of this shape is absorbed whole: off a cell
  it keeps no org directory, so it could not refuse the orgs it gave away, and the fence
  reads none: nothing under this authority reads the ClickHouse `loom.org_directory` a
  move copied. A ClickHouse-only source moves up to this shape first: building an org's
  Postgres rows from ClickHouse is the authority switch's work, not the absorb's.
- **The caches.** The landing ends as a write of the orgs' grants does
  (`grant_cache.changed` for each kind, and under the Postgres authority a bump of the
  orgs' cache generations with its notices), so this deployment's processes serve the
  orgs without a restart.
- **On the servers.** `instance.absorb` queues the same absorb as an instance transfer of
  kind `absorb`, which the `instance_transfers` worker runs, one transfer at a time, with
  `instance_absorb.absorb` in a thread: the engine takes the request whole
  (`instance_absorb.Request`) and reports each line to a callback, which the worker saves
  in the transfer's `result` every 30 seconds. The transfer keeps the source's addresses
  with no password in `source` and the passwords and sealing root in `sealed`, sealed
  under this deployment's sealing root (`absorb_source.SEALED_PURPOSE`). A pass that ends,
  done or failed, writes `sealed` empty and drops the row's earlier versions; a delete and
  an erasure blank it as they blank an import's map. The thread asks `Absorb.stop` before
  each table and partition: when the worker's wait ends early (its pass cut off, its claim
  lost), the stop turns true and the worker waits for the thread, so no claim is let go
  while a copy runs, and the next run resumes from the record. The source's orgs are named
  in the transfer's org index before a row of them lands, so an erasure of one finds the
  absorb; they are read once the source passed the checks a pass runs first, so a source
  of another version is refused for it before a table it may lack is read. An org held
  back here (suspended) holds back no absorb, though it holds back an export of it: the
  worker's scan takes the absorb (`instance_transfers.open_transfers`), and its own check
  refuses an org held here in any state. No replica serves or runs an absorb until every
  replica runs the migration that adds the two columns (`ABSORB_MIGRATION`): an older
  worker would read one as an upload. The CLI's last pass refuses while a live replica
  runs below that migration or no heartbeat is read, since it lands the orgs' bots with
  their flags, which a build before the flags leaves out of a bot's tokens
  (`instance_absorb._refuse_before_rollout`); a pass with `--live` or `--dry-run` lands no
  bot and reads no fleet.
  One pass or abandon that applies runs at a time in a deployment, from the CLI or any
  replica's worker: each holds the lease `instance.absorb`
  (`instance_absorb.ABSORB_LEASE`) while it runs, and another is refused while it is held,
  so two passes of one absorb never land a unit twice and an abandon never deletes what a
  pass copies. `instance.absorb` also refuses to queue a pass or an abandon that applies
  while one is queued or running; a plan is neither refused nor counted.
- **Originals and offloads in a bucket.** An original the source's catalog names as an
  object (`document_blobs` under the ClickHouse authority, `document_catalog` under the
  Postgres one) is copied, inside the store, into this deployment's bucket under its own
  prefix, keeping the key's last four segments (`<org>/<namespace>/<sha256>/<write id>`),
  before the row naming it lands; every row's `location` names the copy
  (`server/cli/absorb_objects.py`, one expression in ClickHouse and one in Postgres, the
  same mapping as the Python one). An upload record (`blob_uploads`, `document_uploaders`)
  keeps naming its upload's object after the source's bucket walk deleted it (a write that
  failed, or the first of two uploads of the same bytes), as do the ClickHouse catalog's
  rows under the Postgres authority, which stopped changing at its switch: those rows land
  naming the place here, and no object of theirs is copied. The refusals below count
  every row that names an object.
  Under the Postgres authority a context offload's object goes the same way, under this
  deployment's offloads root beside its originals' (`<prefix>-offloads`, keeping
  `<org>/<namespace>/<user_id>/<write id>`); an offload whose bytes are a ClickHouse row
  (`ch:<key>`) keeps its location, as the ClickHouse passes copy that row. This deployment
  then reads and erases its own objects, and the source deleting its copy of an org
  deletes none of them. A copy whose rows took longer than half of
  `document_blob_min_age_seconds` to land is copied again, since the blob GC deletes an
  original no row names once it is that old. The copy, and the check that this
  deployment's credentials read the source's objects, take each original's latest version
  (`FINAL` on `document_blobs`): a re-upload names a new object, and once a merge drops
  the replaced row the source's bucket walk deletes the object it named, which a `--live`
  pass that listed it first would fail to copy. A replaced row still in an unmerged part
  lands naming a place here that no read serves, as a read takes a key's newest row.
- **What it refuses.** Two deployments of different types or versions, a source whose
  switch to Postgres has begun and not finished (`migrating`), a source whose stores
  `loom deployment move` moved away or whose every org an absorb into another deployment
  took (its `deployment_moves` row as source reads `moved`; refused before the source's
  version, authority and Postgres checks, whose advice of an upgrade, a move or a server
  start such stores' fence refuses), the orgs an absorb into
  another deployment took while the source kept others (`copied`), which that deployment
  serves (a row is this deployment's own only when its target and start are those of
  the absorb that landed here, `instance_absorb._own_absorb`: the key alone does not
  tell), a source Postgres whose `loom.authority` names another deployment or epoch than
  the source's ClickHouse, as a boot refuses that pair, a pass of an absorb whose abandon
  began and did not end, an org name that names no tenant, or one the source holds no
  namespace of and no earlier pass of the absorb copied (a typo would key a record no
  absorb of every org finds, and the cutover would suspend it on the source), originals in
  a bucket this deployment has no bucket to copy into, cannot read, or shares keys with
  through either root, its originals' or its offloads' beside it (an erasure deletes an
  org's objects by prefix under both), and an org or namespace with retention of its own,
  whose rows this deployment's TTLs would expire by its defaults until its reconcile
  installed the source's values. Under the Postgres authority that check reads the
  source's Postgres: its ClickHouse keeps no org retention past the upgrade's copy and
  mirrors its namespaces a delivery behind. Under that authority it also refuses while a
  one-time step of the first Postgres-mode boot has not passed on either side
  (`_check_mode_steps`, the steps `loom`'s commands refuse on): the copy carries the
  source's Postgres rows as those steps left them, and no step runs again over the copied
  rows. It refuses too while no boot of this build sealed the source's memory rows stored
  plain (`content_keys.SEALED_MARK` on the source), which `loom migrate` does not: the
  seal runs once, at a boot, so rows copied plain would stay plain once a boot here
  sealed, which may come between two passes, and a source sealed after a pass no longer
  matches what the pass copied. A source of this build that has served is sealed. The
  Postgres copy carries the org's retention row (`org_retention`) with its other settings,
  and its own SCIM tokens (`org_scim_tokens`, hashes, revoked ones too) with its sign-in
  connection.
- **Token revocations** (`server/cli/absorb_revocations.py`). `loom.revoked_tokens` has no
  org column, so the absorb reads which org a key names as the source's own listing does
  (an end user's `<org>/user:<id>` under its own key, an operator cutoff's or SCIM's, an
  org admin removal, an org SCIM deactivation, a subject's revocation in one org or its
  cutoff, whose org the key percent-encodes) and which bot, and copies the unexpired rows
  of the orgs and of the bots it carries before the identity tables: in the last pass's
  Postgres transaction under the Postgres authority, last, as each row takes the next
  revocation seq that this deployment's delta reads follow; with ClickHouse alone, just
  before the first identity table, the bots', in each last pass. The bot copy and the
  revocation copy take one read of the names other orgs' bots hold here
  (`consolidate_ch.Absorb.held`), so both leave out the same source bots. An org admin
  removal counts for every org its key starts with, as an org name kept from before the
  DNS-label rule may hold `/`. A key this deployment revokes already keeps both
  revocations: outright when either is, else the later cutoff, and the later expiry. A
  lapsed row here is replaced by the source's under a version past it, so its outright
  revocation or later cutoff does not come back. A cutoff that names neither is copied: it
  ends only tokens issued before it, in every org here, and an issuer both deployments
  trust signs tokens that verify here too. A token id of Loom's form is copied, as it
  revokes nothing else here and an org's own issuer may mint one. An issuer may also give
  a person a subject of that form, an undashed UUID, and the row records no kind, so a key
  that reads as an undashed UUID and never lapses, as a person revoked for good does,
  refuses as below: one random token id in eight reads as one, so a token id the source
  revoked for good may refuse too, which revoking it here settles. Such a key revoked
  until a given time is copied, and the copy lapses then. A person's subject of that form
  that is no UUID (a digest, say) revoked for good is copied as a token id, and revokes
  the person in every org here. Both copies leave their reason and revoker behind, as this
  deployment's org admins list such rows. An `sa:` subject of no bot the absorb carries is
  a token the source minted or another org's bot here, so it stays behind. SCIM's outright
  deactivation of a subject that names no org is a person's: it lands as the subject's
  revocation in each absorbed org (`revocation.in_org_key`), until the same time, with
  SCIM's reason and revoker, and another org's account of that name here keeps working.
  One that lands on the key of the org's own revocation of the subject is folded into it,
  under the org's reason. This deployment's SCIM does not lift it;
  `loom revoke-token --subject --org --issued-before` gives the person back in an org, and
  so ends an org revocation the deactivation was folded into as well. Any other subject
  revoked outright that names no org (a person, by name under a build before revocations
  named their org or by `loom revoke-token --jti`, or another issuer's token id) holds in
  every org of the source deployment: every pass refuses, naming each such subject, until
  this deployment revokes the same key outright too, in the same case, as the token gates
  match a key exactly (SCIM's key of the subject here does not count: this deployment's
  IdP lifts it on its own), and until as late, or for good
  (`loom revoke-token --jti <subject>`, the one command that writes a person's key of no
  org); that revokes it in every org here. A copy would make that decision for this
  deployment's other orgs, and leaving the row behind would let the person sign in here
  again. A copy as a revocation in each absorbed org would not hold for another issuer's
  token id, which the token gates check on its own key alone. The refusal offers waiting
  for the source's revocations to lapse only when each of them does.

## Tests

- `tests/unit/test_deployment_move.py`: the ladder, the steps, the URL, the tables each
  copy leaves out, the row hash, the Postgres copy order, and the record rows.
  `tests/integration/test_move_pg.py`: the Postgres copy between two databases, as the
  superuser and as a role that owns the target's tables and is no superuser, the
  append-only governance journal replaced and refusing a change again after it.
- `scripts/gates/deployment_scenario.py`: seeds a deployment over the API (memory with
  revisions, a delete, a pin, a blacklist entry, a document and its original file, a
  grant, a run, an inbox task, a conversation, a procedure, and a memory derived from
  another namespace, which a build that labels writes stores in its target's derived
  shadow) and a volume of each kind (memories spread over many end users, a grant per
  member, documents with their original files), and verifies it on another, with a new
  write read back. Each move and upgrade path runs it before and after. A deployment
  seeded by the release takes its derived memory from this build after its upgrade, and
  a merge's source has none: a merge reads an export, which leaves shadows out.
- `scripts/gates/deployment_moves.py` (CI job `deployment-moves`,
  `make test-deployment-moves`): the newest release seeds an empty ClickHouse of the
  release its chart pins and indexes a repository, a move with this build refuses the
  deployment until it is upgraded, and this build upgrades it in place; 200,000 agent
  events over three months and 3,000 memories are added; then the deployment moves onto
  another ClickHouse, takes Postgres beside it through the switch, and moves onto another
  ClickHouse and a newer Postgres major. After each step the target serves, the scenario
  verifies, a sample of the memories and the event count read back, and the stores moved
  away from refuse to boot. A Loom Lite installation moves to ClickHouse and Postgres in
  one command (`loom lite --move`), in a stage of its own, on the newest chdb-core at or
  above Lite's floor. Team deployments are then absorbed into a central one that serves an
  org of its own: on ClickHouse, one by a pass while it serves and a last one once it
  stopped, one org at a time from a team that keeps serving its other org, which then
  refuses the absorbed one, and a third merged in by its address under another org name;
  on ClickHouse and Postgres, a team whose queues drained before it stopped. A team that
  started on the newest release is refused until it is upgraded in place (on ClickHouse
  and Postgres, the upgrade of that type). The teams keep their originals in buckets of
  their own or under prefixes of their own, which they empty once absorbed. Every org
  reads back on the central deployment without a restart, an absorbed one whole with its
  code index and original files, and each source left empty refuses to boot; the first
  team's, released, serves again and answers 403 `ORG_SUSPENDED` for its absorbed org.
- `tests/unit/test_absorb_tables.py`, `tests/unit/test_absorb_postgres.py`: each table an
  absorb copies, leaves behind or derives, the refusals, the source's fence, and the order
  of the Postgres copy. `tests/unit/test_instance_absorb_op.py`: `instance.absorb`'s
  sealed credentials, the worker's run and report, a refusal, and the stop of a pass cut
  off. `tests/unit/test_absorb_objects.py`: the originals' key mapping in Python and in
  ClickHouse, the roots that share keys, and the copies made before the rows.
  `tests/unit/test_deployment_versions.py`: the version and type rules, the upgrade
  floor in both migrators, the move's and the import's refusals.
