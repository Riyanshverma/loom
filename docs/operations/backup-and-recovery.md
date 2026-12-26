# Backup and recovery

A Loom backup is a ClickHouse backup, plus the document bucket while any catalog row
names an object in it, and under the Postgres authority a backup of Postgres too.
ClickHouse holds the originals' catalog (`loom.document_blobs`, and on the default store
their bytes), the token signing keys (`loom.signing_keys`) and the admin runtime overrides
(`loom.runtime_overrides`), both in Postgres under the Postgres authority. These sit outside
ClickHouse:

- `LOOM_SEALING_SECRET` (or the key manager's `LOOM_SEALING_KMS_KEY`), the sealing root.
  It seals the stored credentials, the signing keys and the audit key, so a backup
  restored without it opens none of them. Keep it with the env config.
- `LOOM_JWT_SECRET`, the signing root. Without it no token signed as kid `default`
  verifies.
- the code index's git mirrors under `var/code_repos`, a cache of the remotes recorded in
  ClickHouse. A host without a mirror clones it again.
- `LOOM_DOCUMENT_S3_BUCKET`, holding the bytes of the originals written while
  `LOOM_DOCUMENT_OBJECT_STORE=s3` (switching back keeps them there); ClickHouse keeps
  each object's location.

Loom Lite keeps all of it in one data directory: [Loom Lite](#loom-lite).

## Choosing a backup

| Method                                                | Covers                                                                          | Consistent snapshot                              | Use for                                                                                                      |
| ----------------------------------------------------- | ------------------------------------------------------------------------------- | ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------ |
| ClickHouse Cloud backups                              | every table of the service                                                      | yes (service-level)                              | disaster recovery on Cloud, beside `loom backup run` ([below](#native-backups))                              |
| `loom backup run` ([native backups](#native-backups)) | every `loom.*` table but coordination state and rebuild copies, in three groups | per group, each restorable at one migration head | disaster recovery on self-managed OSS                                                                        |
| `BACKUP DATABASE loom_telemetry TO ...`               | the SLI rollup (`loom_telemetry.sli_minute`)                                    | yes                                              | keeping SLO history past the 31 days a refold of the ledger recovers                                         |
| `dev/backup_loom.py` portable dump                    | every Loom table (below)                                                        | per table, not across tables                     | moving a deployment, an org or a namespace (originals in a bucket: [below](#the-portable-dump)); cold copies |
| `namespace.snapshot`                                  | one namespace's curated memory, types, grants, audit tail                       | one call                                         | copying or freezing a namespace through the API                                                              |

## Native backups

`loom backup run` takes ClickHouse's native `BACKUP` of Loom's tables in three table
groups, each on its own schedule, and records every attempt in `loom.backup_points`:

| Group        | Tables                                                                                                                                                                                                            | Backed up        | Recovery point |
| ------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------- | -------------- |
| `governance` | grants, holds, revocations, sign-in and service accounts, the address history, the audit log and its keys, rules, the namespaces' label settings, the erasure ledger, the governance outbox, `loom.backup_points` | every 30 minutes | 1 hour         |
| `memory`     | live memory, its versions, refusals and corrections, shared copies, records and read receipts                                                                                                                     | every 30 minutes | 1 hour         |
| `content`    | every other MergeTree table of the schema, so a new table is backed up the day it lands, and the namespaces' label settings again                                                                                 | daily            | 24 hours       |

`server/core/backup_groups.py` lists the first two groups. A table joins a group when it
lands and stays in it; one that must be backed up more often later joins a second group as
well (`MOVES`). The namespaces' label settings (`loom.namespace_label_settings`) were a
content table when native backups began and joined the governance group at backup layout 1,
so a restore loses at most an hour of their changes; a restore of a backup taken before
then still finds them in the content backup ([layouts](#backup-layouts)). The KeeperMap
tables (leases, heartbeats, latches) and the migration runner's `_` tables hold
coordination state that a restored deployment writes again, and are not backed up. Nor are a rebuild's copies of a
table, the twin `loom.<table>_rebuild` and the rollback copy `loom.<table>_pre_rebuild`: a
restore brings back only the tables the migrations create, and the rollback copy is the
rebuild tool's to keep, roll back (`--rollback`) or drop (`--drop-pre-rebuild`). A change
only the rollback copy holds is in no backup. A group's recovery point is the most data a
restore of its newest backup loses; each group is backed up at half of it or more often,
so one failed 30-minute backup stays inside the hour.

`backup_destination` (`LOOM_BACKUP_DESTINATION`) names where backups go:
`s3:<collection>` for a named collection on a bucket, or `disk:<disk>` for a backup disk of
the server's configuration. Each backup goes to `<group>/<point>Z-m<head>` under it, from
the server time of the backup's point and the migration head it was taken at, with
`-g<layout>` for the backup layout of the build that took it (none for layout 0),
`-i<time>Z` when a mutation was in flight and `-r1` for a retake. A full backup runs every
7 days or with `--full`; the runs between are incremental on the group's last full backup
at the same destination.

Loom's ClickHouse user needs `BACKUP` and `SELECT` on `loom.*`, `NAMED COLLECTION` and
`SHOW NAMED COLLECTIONS` on the collection (for `s3:`: a run looks the collection up in
`system.named_collections`, which lists it only to a user that may show it),
`SYSTEM SYNC REPLICA`, `SYSTEM FLUSH LOGS` and `SELECT` on `system.part_log`. On
replicated tables a run reads the parts, mutations, part log, running queries and backups
of every replica, through the cluster the
[deployment guide](./deployment.md#replicated-mergetree-tables) sets up.

### Patch parts

On a ClickHouse older than 26.12 the retention restamp writes a retention change onto older
rows as a lightweight `UPDATE`
([retention stamps](../architecture/clickhouse.md#retention-stamps)), which leaves a patch
part beside the parts it changes. `BACKUP`, and the tools built on `ALTER TABLE … FREEZE`
such as `clickhouse-backup`, copy no patch part
([ClickHouse issue 136109](https://github.com/ClickHouse/ClickHouse/issues/136109)): a
table restored from such a backup answers the stamps from before the restamp, while the
restored `loom.retention_restamps` records the restamp as done.

The `patch_fold` worker runs on every deployment and folds patches into their parts
(`ALTER TABLE … APPLY PATCHES IN PARTITION ID`, one partition at a time). It folds a
partition once its oldest patch part that no finished fold covers is 10 minutes old, or at
once when a table's patch parts pass half of `max_uncompressed_bytes_in_patches`, so a patch
row stays unfolded for less than one 30-minute backup interval. `loom.patch.rows_unfolded`
and `loom.patch.oldest_unfolded_age_seconds` report each table, and `LoomPatchFoldBehind`
fires past 30 minutes. While a backup of a group runs, the restamp writes no patch part into
that group's tables: a pass that is sending when the backup starts stops before its next
statement. Nor does it write one into a partition with a part that an unfinished mutation
other than a fold, such as an erasure's, has still to do: a fold runs on a part only after
every older mutation of that part, so the patch would stay unfolded until the mutation
ends. The pass leaves that statement for a later one and sends the next.
A ClickHouse-only deployment runs no restamp and writes none. A restamp on ClickHouse 26.12
and later writes none either: it rewrites the parts it changes. The
[portable dump](#the-portable-dump) reads every table through `SELECT`, which applies the
patch parts, and needs no fold.

### A backup run

`loom backup run --group <group>` (repeat `--group` for more) backs up each named group in
the order given. For each group it:

1. refuses while a backup of the group that started in the last 12 hours has recorded no
   end, and records an older one as failed;
2. records a `running` row at the server's time, the backup's point, with the migration
   head;
3. folds every partition of the group's tables that holds an unfolded patch and waits up
   to 10 minutes for the folds, then reads each part's checksum over the patched columns
   with and without its patches (`apply_patch_parts` 0 and 1); a part whose sums differ
   is folded again, three rounds at most, then the run fails. A fold runs on a part only
   after every older mutation of it, so when an unfinished mutation, such as an erasure's,
   has a part of a partition to fold still to do, the run fails at once and names it: run
   the backup again once it ends;
4. waits up to 10 minutes for a lightweight `UPDATE` already running on the group's
   tables. Any other mutation in flight does not hold the backup back: the run records
   it, the path names the creation of the oldest one, and the reconcile after a restore
   starts its replay there;
5. on a server that runs one backup at a time (`allow_concurrent_backups` off), waits up to
   10 minutes for another backup or restore. Such a server fails every governance and
   memory run while a content backup runs, and a long content backup puts both groups
   past their 1-hour recovery point (`LoomBackupOld`). Keep `allow_concurrent_backups` on,
   ClickHouse's default; `loom backup prepare` warns when it is off;
6. syncs each replicated table from its replicas (`SYSTEM SYNC REPLICA … LIGHTWEIGHT`) and
   backs up from the connected replica, so a backup runs with one replica down. The sync
   waits only for the parts the connected replica has still to fetch: when a replica that
   is down alone holds one, the backup would lack it, and the sync fails the run after
   `receive_timeout`;
7. sends `BACKUP … ASYNC` and polls `system.backups` until it ends. One still in progress
   12 hours after the point fails the run, so no later run reads its `running` row as
   stale while it goes on; the server goes on with the backup;
8. flushes the part log on every replica that answers within 30 seconds, skipping one
   that is down, and looks for a patch part written from the point until the backup
   ended. One found records the backup as failed and takes it once more with `-r1`, whose
   fold takes that part in; another part fails the run;
9. records the `completed` row and prints the path and the `loom backup restore` command.

It exits 0 only when every named group completed; `--json` prints one object per group
(`group`, `point`, `status`, `path`, `seconds`). `loom backup prepare --group <group>` checks
the destination and folds and probes the groups' tables without backing them up.

Once every group of the run completed, the run destroys the governance journal's month
data keys that no backup it recorded needs ([sealing](../architecture/governance-journal.md#sealing)):
a month that ended before the oldest replay start of a completed backup in
`loom.backup_points` younger than `governance_journal_object_lock_days`, less the
reconcile's margin and an hour. With no such backup it destroys nothing. Only the backups
`loom backup run` recorded keep a month's key: after a restore from a backup taken another
way (a Cloud service backup, `clickhouse-backup`, a `BACKUP` by hand) that is older than the
oldest recorded one, the sealed ids of the journal records appended in the months already
destroyed no longer open. Under the Postgres store Loom's Postgres role needs `DELETE` on
`loom.governance_journal_keys`. A failure here logs a warning and leaves the exit code as
it was.

`loom doctor` (its `backups` line) and `ops.health` (its `backups` check) report the
restorable set: the newest migration head at which every group with a backup has a
completed one, each group's age from its backup there, and the recovery points. A group
past its recovery point, or with no backup at that head, fails the check; a deployment with
no backup row warns. `LoomBackupOld` fires when a group's age passes its recovery point.

The check and the key retirement read only what `loom backup run` records. A deployment that
relies on ClickHouse Cloud's service backups alone has no row in `loom.backup_points`: its
`backups` check keeps warning, so `ops.health` reads `overall: warn` for every caller, and
no month key of the governance journal is ever destroyed. On Cloud, schedule
`loom backup run` to an `s3:` named collection as well.

After a migration, a governance or memory backup at the new head restores only with a
content backup at that head, so the restorable set stays at the old head until the content
backup after the deploy completes, and the governance and memory ages keep rising from
it ([upgrades](./upgrades.md#upgrade-procedure)).

### Schedules on Kubernetes

Run each schedule as a CronJob with the release's image, its environment and
`concurrencyPolicy: Forbid`:

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: loom-backup-frequent
spec:
  schedule: "*/30 * * * *"
  concurrencyPolicy: Forbid
  jobTemplate:
    spec:
      backoffLimit: 0
      template:
        spec:
          restartPolicy: Never
          containers:
            - name: backup
              image: <the release's Loom image>
              command: [loom, backup, run, --group, governance, --group, memory]
              envFrom:
                - secretRef:
                    name: <the release's secret>
---
apiVersion: batch/v1
kind: CronJob
metadata:
  name: loom-backup-content
spec:
  schedule: "0 2 * * *"
  concurrencyPolicy: Forbid
  jobTemplate:
    spec:
      backoffLimit: 0
      template:
        spec:
          restartPolicy: Never
          containers:
            - name: backup
              image: <the release's Loom image>
              command: [loom, backup, run, --group, content]
              envFrom:
                - secretRef:
                    name: <the release's secret>
```

A deploy pipeline that migrates starts the content CronJob once after the release: when
`helm upgrade --wait` has returned and `/v1/health` reports an empty `schema.pending`, run
`kubectl create job --from=cronjob/loom-backup-content loom-backup-content-<revision>`.
The content backup then lands at the new head without a manual step. A `post-upgrade` hook
would not do: Helm waits on a hook Job until it ends or `--timeout` passes, and a large
content backup takes hours.

### Backup layouts

A backup layout names which group's backups hold each table. Layout 0 is every path with
no `-g`, as each build before the first move wrote; from layout 1 the governance backups
hold `loom.namespace_label_settings` too, and the content backups keep holding it.
`loom backup restore` reads the layout from each path and takes every table from one path:
the label settings from the governance path where its layout holds them, else from the
content path. Any set of paths of one head restores the label settings, whichever build
wrote each, so a set taken while builds on either side of the move ran `loom backup run`
needs no special care for them.

The layout is the writing build's own and is not read from the database: during a rolling
upgrade the previous build runs `loom backup run` on the new build's schema and writes the
new migration head with no `-g`, and its backup holds its own lists, which is what the
restore then reads. A build refuses a path whose layout is newer than its own. A build from
before layout 1 does not know the tag and refuses every path that carries one as "not a path
loom backup run wrote". Both refuse before any statement: restore such a path with a build
whose layout reaches it. Run the `loom reconcile` the restore prints with a build that reads
every restored path: the build that ran the restore, or, after its final migrate was
refused, such a build whose newest migration is the backup's head. A build from before
layout 1 replays the label settings' records from the content point alone, and misses a
change made after a governance point that is the earlier of the two.

A table that a change creates straight into the governance or memory group is not a move
and has no layout, which leaves a known gap. During that change's rolling upgrade the
previous build does not list the table, so it backs it up with the content group, and the
governance or memory backups it takes lack it while naming the new migration head. A
restore of such a path with the new build fails at that group's `RESTORE` with
`Table ... not found in backup`. Restore that group from a path taken once every
`loom backup run` ran the new build.

### Restoring native backups

`loom backup restore --from <group>=<path>` (once per group) restores the paths
`loom backup run` printed, all of one migration head: take each group's path at the head
`loom doctor` names. It is a dry run without `--apply`, which prints each statement it
would send, with the tables this build's migrations create through the backup's head. Run
it with every server and worker of the deployment stopped, `LOOM_CH_DATABASE` set to the
source's database (a backup holds each table under the name it was taken under), and the
settings the migrations shape a table's definition from set as the source had them:
`LOOM_EMBEDDING_DIM` (the width of the embedding model the source served, which sizes the
vector tables), `LOOM_KNOWLEDGE_TEXT_INDEX_MERGES` (the merge settings of `loom.chunks`),
`LOOM_CH_REPLICATED_MERGETREE` (the table engine) and, for the codec of the vector tables,
whether the ClickHouse user may turn on `enable_quantized_codec` and
`allow_suspicious_codecs` ([gated
settings](../architecture/clickhouse.md#gated-clickhouse-settings)). The restore refuses a
table whose definition differs from the one in the backup, and its message names the
table. The target is a fresh database, either on another ClickHouse whose Keeper or
`keeper_map_path_prefix` is its own, or on the same server after
`RENAME DATABASE <db> TO <db>_damaged` (where the database engine allows it) and a
`DROP TABLE` of each KeeperMap table of the renamed copy, whose Keeper paths the restored
database takes. Keep the damaged copy until the reconcile and the census pass. The target
server needs the named collection or backup disk that `backup_destination` names, defined
as on the server the backups were taken on, and, where the source tiered its rows, a
storage policy with the warm volume its TTLs move rows to (`LOOM_TIERING_WARM_VOLUME_NAME`):
ClickHouse refuses to create a table whose TTL names a volume its policy lacks, and the
restore names that volume.

With `--apply` it:

1. refuses a server without the named collection or backup disk `backup_destination`
   names, and a database that already holds a table; a server without the database passes,
   and the migrate creates it;
2. runs `loom migrate --target <head>`;
3. refuses while a worker reported a recent pass or `loom.instances` holds a live
   heartbeat;
4. stops every refreshable view of the database and waits for its refreshes, so none folds
   a partly restored source;
5. empties each group's tables of what the migration wrote into them and restores them
   (`RESTORE … ASYNC`, with the vector codec settings the migration created the coded
   tables under), then records every `running` backup row the governance group brought
   back as failed. Two differences come from the running deployment, not the migrations,
   so each table they may touch first takes what it carried in the backup, from a copy of
   its definition alone there (`loom._restore_<id>_<table>`, dropped once read). A table
   the retention settings manage takes its copy's TTL, which no migration gives it. A
   table that held rows when a ClickHouse that sets the block-number columns only at
   creation refused its migration kept its layout without them, while the restore's
   migrate created it empty with them: it is exchanged for its copy, and the restored
   deployment rewrites its parts on a retention restamp, as the source did. `RESTORE`
   then refuses any other difference between a table's definition in the backup and the
   one the migration gave it, such as a vector index of another width. The retention
   ledgers (`loom.retention_restamps`, `loom.retention_backfills`,
   `loom.retention_tables`) come back with the content group but describe the rows of
   every group, whose points may be older: each ledger entry written after the point of
   the group its table was restored from is reset, so the restamp, backfill and
   recalculation workers apply it again over the restored rows;
6. starts the views again and prints the next step: under the Postgres authority or with a
   governance journal store, the `loom reconcile` command with each group's point
   (`--point <group>=<time>`: its backup point, or the earlier time mutations were in
   flight from), else the earliest of them, after which removals are issued again;
7. runs `loom migrate`, which applies this build's later migrations to the whole restored
   database.

A restore cut short before step 6 starts again after `DROP DATABASE <db> SYNC` of the
database it wrote. After a refused step 7 the database is complete at the backup's head,
with its views running: run `loom migrate` again, or run the printed step with a build whose
newest migration is that head and that reads every restored path
([backup layouts](#backup-layouts)), and serve with a build whose newest migration is that
head. Then run the printed step
([restoring one store](#restoring-one-store), and on a ClickHouse-only server
[connected-account authority after a restore](#connected-account-authority-after-a-restore)),
and a backup of every group
(`loom backup run --group governance --group memory --group content`): `LoomBackupOld` reads
the restored rows until each group has a backup taken after the restore.

### The restore drill

Each release, time a restore of the deployment's own native backups at the size it runs
at, on a drill deployment, against the recovery time of its capacity class: 4 hours for
`10m` (up to 10 million vectors) and 24 hours for `100m` (up to 100 million). The recovery
time runs from an empty ClickHouse to the last vector index the reconcile reset built
again.

The drill deployment holds a copy of production's data, erased people's rows included
until the reconcile erases them again. It writes to every store it is given but the backup
destination, so none of these may be production's:

- a ClickHouse of its own, empty, whose Keeper or `keeper_map_path_prefix` is its own, with
  `LOOM_CH_DATABASE` equal to production's: `RESTORE` finds each table under the name it
  was backed up with, and that name also gives it production's KeeperMap paths, which on a
  shared Keeper its migrate and rebuild would read and write;
- under the Postgres authority, a Postgres of its own, a copy of production's taken after
  the backups: the drill restores ClickHouse alone and reconciles it against that copy as
  against a live Postgres. Before the restore, whose migrations write there, the drill
  refuses a Postgres whose leases a running process keeps, or whose leases it cannot read,
  and the restore refuses live process heartbeats. Those a copy carries end once their
  terms pass;
- a document bucket of its own, or none: an erasure the reconcile runs again deletes the
  scope's objects from the bucket it is given, which in production's bucket would take
  what the person stored after the erasure.

The governance journal is read from a copy too, taken after the last of the backups so it
holds every record from their points on, since each journal store is one of those stores:

- a bucket journal sits in the document bucket, under `<prefix>/governance-journal/`
  (`LOOM_DOCUMENT_S3_PREFIX`). Copy every object under that prefix of production's bucket
  to the same key in the drill's bucket, and nothing else of production's: the drill reads
  its journal from its own document bucket;
- a Postgres journal is in the drill's Postgres copy already.

The drill opens the journal read only and appends nothing to it. It reads production's
`backup_destination` with read-only credentials, and takes production's sealing root, which
opens the journal's records, and embedder. Run it with every worker off
(`LOOM_BACKGROUND_WORKERS=off`) and no client on its address.

Then, on the drill deployment, with the paths `loom backup run` printed for each group:

```bash
loom restore-drill run --capacity-class 10m \
  --from governance=<path> --from memory=<path> --from content=<path> \
  --report drill.json
```

It runs and times each step:

1. the restore of every group ([restoring native backups](#restoring-native-backups)),
   which refuses a database that holds a table and KeeperMap paths a running deployment
   heartbeats on, so a drill never touches a deployment that serves;
2. `loom reconcile --restored clickhouse` from each group's point with the governance
   journal read only, its report written to `drill.json.reconcile.json`. It ends the
   copy's connected accounts and crawl sources on the drill deployment alone, and asks no
   provider to revoke a grant: production still serves on those grants;
3. the build of every `hnsw` vector index, and every document `ivf` index, whose build has
   not ended for its newest reset (one the reconcile reset, or one restored mid-build), by
   the build passes run in the command itself, until each is ready or failed or the
   recovery time is spent. An `ivf` index is clustered again in the documents' pass, after
   its `hnsw` turns, and counts in the documents' rebuild. Each vector class builds at the
   same time as the other and waits its worker's interval after each pass, as the two
   workers of a recovering deployment do, so the rebuild takes as long as theirs would. An
   index whose build had failed or was held for that reset is left as it was, since the
   reconcile did not reset it. So is one no worker would build: with every
   index turned off (`LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES=0`), or of an org that takes no
   work (suspended or being deleted). A pass that fails, or that notes a failure such as
   an unread memory budget, ends its vector class's rebuild, and the report names the step
   and the error type. Each statement of the build passes runs under its class timeout, as
   on a replica, not under the reconcile's longer one;
4. the load of the graphs of each `hnsw` index ready for its newest reset, as a replica's
   first search does, and a check that each still reads within the rescoring bound its
   build was called ready under: a part whose graph files did not restore is scanned whole.
   An index not reached within the recovery time is counted as not loaded. Then a check
   that each `ivf` index ready for its newest reset holds the centroids of the generation
   it serves in `loom.vector_centroids`: one whose centroids did not restore is read as
   one cluster, a scan of its whole copy;
5. on a deployment with no Postgres authority, the erasure residue census of each erasure
   the reconcile ran again. Under the Postgres authority the reconcile runs no census, so
   the drill reads none: the restored ClickHouse sits beside a Postgres that holds what
   people wrote after an erasure, and a census would count it. No check of the removed
   keys stands in for it: under that authority the reconcile applies only erasures (a
   redaction or a clear is skipped, the memory it names being in Postgres), and an
   erasure's record names a scope, not keys, so the check would be that same census of
   the scope, counting the same Postgres rows. With no Postgres authority the census is
   the whole check too: the redactions and clears the reconcile also applies there name
   no key that must be gone. A redaction scrubs one version's text and leaves its key
   live, and one of a version that is the live head again is listed `re-issue`, for which
   the reconcile exits 3. A clear names a user or an agent of a namespace and a time, and
   tombstones their rows written before it. The reconcile's report holds what each one
   did, and one that fails fails the reconcile.

The drill passes when the whole run fits the recovery time, the reconcile exits 0, the
census finds no row, every index it built is ready again, every ready index kept its graphs
or its centroids and no step failed. Backups that do not restore fail it, with both reports
written. Run it with production's `vector_index_memory_budget_bytes` and
`vector_index_builds_in_flight`, so that it times the rebuild production would wait for:
with the budget at 0 it builds no index, and fails when the restored builds show that
production builds them. The report (`drill.json`, owner-only) holds each step's seconds,
the rebuild per vector class with the count of indexes the reconcile reset and of those no
worker would build, each index that is not ready with why (`scopes_not_ready`: `failed`,
`not rebuilt`, `failed before the drill`, `held before the drill`, `switched off` or
`org takes no work`), ids and the verdict with a reason for each failed condition; it never
holds a value. The command exits 0 when the drill passed, 1 when it failed, and 2 when it
refused to start, with no report: a path or a report path it refuses, no journal store or
bucket client, a Postgres that a running deployment may hold, a drill ClickHouse the
restore cannot reach, or a refusal of the restore (a database that holds a table, KeeperMap
paths that a running deployment heartbeats on). Tear the drill deployment down afterwards.

On production, record the report:

```bash
loom restore-drill record --report drill.json
```

`loom doctor`'s `restore_drill` line then reads
`passed 2h ago (10m, 2h41m of 4h, 41 index scopes rebuilt in 1h05m)`, and
[`LoomRestoreDrillFailed`](./alerts.md#loomrestoredrillfailed) fires while the newest drill
recorded failed. The row holds the report without its per-index warm-up times and
`scopes_not_ready`, which stay in your file. On Loom Lite, whose data directory is its
backup, the line passes with no drill.

## The portable dump

`dev/backup_loom.py` writes one `JSONEachRow` file per table, then a `manifest.json`
with the source database and, per table, the file, row count, byte size, SHA-256 and
`CREATE` statement (or the error that stopped it). Exit 1 means a table failed
(`complete: false`); exit 2 means bad arguments, no ClickHouse target, or an out-dir
that already holds a backup.

It dumps every MergeTree-family table of the database, read from `system.tables`. It
leaves out the migration runner's `_`-prefixed tables, `.inner` tables, the KeeperMap
leases (live coordination, not data) and views, which `loom migrate` creates. The
manifest's `backup_version` is 3. `--org` filters every table with an `org` column and
skips the tables without one (`idempotency`, `signing_keys`, ...), which hold every org's
rows.

`dev/restore_loom.py` verifies every file against the manifest (size, row count,
SHA-256), prints the plan, creates the target database and missing tables from the
recorded `CREATE` statements, then loads each file into a staging copy of its table and
attaches the staged parts to the table. An attach fires no materialized view, so a
restored row is not copied again into a table the backup also restores (`memory_versions`
would otherwise hold every version twice), and the views keep running for the writes of a
live database. Restore into a database `loom migrate` prepared (the views exist) or into a
scratch database (tables are created from the recorded DDL). A backup holding a coded
vector table (`Quantized(` in its recorded `CREATE`) is refused before anything is
written, `--dry-run` included, where the target's codec settings cannot be read or
`enable_quantized_codec` cannot be on; where it can, the table loses a general codec after
`Quantized` if `allow_suspicious_codecs` cannot be on
([gated settings](../architecture/clickhouse.md#gated-clickhouse-settings)). The insert runs with
`optimize_on_insert = 0`, so every dumped row lands, duplicates of a
`ReplacingMergeTree` key included, and the table collapses them at its own merges.
Each table prints `… attaching <table>` before its attach and `✓` after it: if a run
is cut off, its last line names the table it was in; check that table's count before a
rerun with `--into-nonempty`, which would append it again.

The manifest records each insert-fired materialized view's source and target table.
Because an attach fires no view, restore refuses a selection that holds one end of a view
without the other: `memory` without `memory_versions` (and, in ClickHouse-only,
`memory_code_link_queue`, whose view the Postgres authority drops once the code-link
worker's first pass has run) would leave `memory.history`, `memory.redact` and
`namespace.rollback` blind to the restored versions, and `code_term_freq` without
`code_chunks` would be filled again when the code is re-ingested. No view joins `documents`
and `document_blobs`, but restore refuses one without the other too: documents without their
originals answer 410 on every download, and originals without their documents are what the
originals sweep deletes. Both tools take `documents` before every other table, so with
`--into-live` and workers running, the sweep never sees a restored original row before the
document that names it (for the bucket's objects, see below). Select both ends, or pass
`--allow-view-split` when the target already holds the rows.
`dev/backup_loom.py --exclude t1,t2` leaves out tables a pass rebuilds, together with every
table a view fills from them (`code_chunks` takes `code_term_freq` and `code_doc_stats` with
it); `restore_loom.py --exclude` leaves tables of a backup out.

Document originals (`document_blobs`) are binary. The dump writes them as raw bytes and
sets `output_format_json_validate_utf8 = 0` itself, so a profile that validates UTF-8
cannot replace them; a binary original takes about 1.6 times its size in the dump.

A row written with `LOOM_DOCUMENT_OBJECT_STORE=s3` holds only the object's location, and
the bytes are in the bucket. Back the bucket up with its own versioning or replication,
and restore it, into the bucket of the same name (each row names it), after the
ClickHouse backup that names its objects, or with `LOOM_DOCUMENT_BLOB_GC_ENABLED=false`
until both are back: a restored object may keep its old modification time (it depends on
how it is restored), so the bucket walk would delete each one whose `document_blobs` row
has not landed yet.

A versioned bucket keeps every deleted object as a noncurrent version, and replication
does not replicate deletes by default, so erased and swept originals stay in the bucket
(or its replica) until a lifecycle rule (`NoncurrentVersionExpiration`, and expiry on the
replica) removes them. That rule's window is how long an erased original can still be
restored, as a ClickHouse backup's retention is for rows. `loom doctor` checks it on its
`document_bucket_lifecycle` line:

- `PASS` with the longest an erased original's last version stays: `NoncurrentDays` plus
  two days, as the store counts from the next midnight UTC and expires asynchronously
  (72 h for `NoncurrentDays` 1). Any window passes, since it is the deployment's choice
  of restore window; the line says how long it is.
- `FAIL` for a versioned bucket with no rule that expires noncurrent versions under
  `LOOM_DOCUMENT_S3_PREFIX` (add `NoncurrentVersionExpiration`, `NoncurrentDays` 1).
- For each bucket an Enabled replication rule copies the prefix into, numbered, one more
  part: `FAIL` when the rule does not replicate delete markers (the replica keeps erased
  originals as current versions) or the replica has no such expiry rule, `WARN` when its
  lifecycle cannot be read with Loom's credential.
- `WARN` when the bucket refuses a read (`AccessDenied`), naming the permission to grant
  (`s3:GetBucketVersioning`, `s3:GetLifecycleConfiguration` or
  `s3:GetReplicationConfiguration`), and `WARN` with the store's error for any other
  failed read.

The line never prints a bucket's name.

A namespace erasure checks the bucket too: on a versioned bucket with no such rule, it
counts the erased originals' noncurrent versions as residue and ends `failed` until the
rule exists ([the receipt](../features/memory/retention-and-erasure.md#the-receipt)). Under
the rule, its receipt's `objects.noncurrent_versions` record names when they are gone
(`gone_by`, the same bound), and `dev/check_erasure_bucket.py` counts the versions left in
the bucket, and in a replica with `--replica-bucket`, once that time has passed. The
census reads the bucket's own rules only: delete-marker replication and a replica's expiry
are the doctor line's to check. A ClickHouse backup taken after the receipt's
`storage_clear_at` holds none of the erasure's rows.

A dump carries no original's bytes for such rows, so it cannot move them: rows restored
into another deployment still name the source bucket, its erasure refuses them as outside
its bucket and prefix, the source's sweep deletes the objects once the source's rows are
gone, and a target pointed at the source's bucket and prefix would sweep every object of
the source that the target's catalog does not name. Move them by re-uploading the
documents into the target, or move the whole deployment with the source stopped.

The staging copy repeats its table's engine, except that a replicated engine in a
database that is not `Replicated` becomes its local form with the same parameters (a
copy would claim the table's Keeper path again); the attach then replicates the parts.
A replicated table the restore creates keeps its recorded Keeper path only in the
backup's own database, and only once nothing replicates on that path any more (it refuses
while live replicas remain). In another database it gets an independent one: the server's
`default_replica_path` under a fresh UUID, or the database's own in a Replicated database.
It refuses when the server lacks the macros that default needs.
Each run names its staging tables `_restore_<run id>_<table>` and prints the run id
first, and each drops only its own. Restores into one database (say, two orgs) run one
at a time: a run claims `default._loom_restore_lock_<db>` (waiting up to five minutes
for another run's claim), looks at the target again, and applies the refusals below to
what the previous run left, so a second restore of the same scope refuses instead of
attaching rows that fold into the first's. The claim is a table in `default`, so on a
self-managed cluster it only orders runs through the same server: point every restore
at one. A run that crashed leaves its staging tables and its claim behind;
`restore_loom.py --database <db> --drop-staging <run id>` drops them, once no process of
that run is left.
Nothing is written before the insert step; `--dry-run` stops after the
plan. It refuses:

- the live database (`loom`, or the database the server config names) without
  `--into-live`;
- a table that already holds rows in the backup's scope without `--into-nonempty`. Inserts
  append, so the plain MergeTree tables (`audit_log`, `agent_events`) would hold every row
  twice.

The staging copy keeps its table's CHECK constraints, so a row the target refuses fails
its insert with code 469 and the run stops at that table. `loom.documents` refuses a
document that holds an access list outside a mirror
([the mirror](../architecture/document-sources.md#the-mirror)), which only a backup taken
before that constraint can hold; `documents` loads first, so such a run attaches nothing.
`loom migrate --dry-run` with the new build, pointed at the source database, names each
namespace that holds them: delete them there (`knowledge.delete`, or
`knowledge.source.remove` with `delete_documents`) and take the backup again. Without the
source, restore into a new database, whose tables take the rows: `loom migrate` on it
names them too, and refuses until they are deleted there with the build before the
constraint.

Both tools resolve their ClickHouse target like the server (`LOOM_CH_*` from the
environment or `.env`, each overridable by `--host`, `--port`, `--user`, `--database`,
`--secure`), refuse to run when no host is named, and read the password from
`LOOM_CH_PASSWORD` only.

```bash
python dev/backup_loom.py --out-dir ./backups/$(date +%F) [--org acme] [--tables memory,namespaces]
python dev/restore_loom.py --in-dir ./backups/<date> --database loom_restore --dry-run
python dev/restore_loom.py --in-dir ./backups/<date> --database loom_restore --skip-idempotency
python dev/restore_loom.py --in-dir ./backups/<date> --into-live \
  --tables memory,memory_versions,memory_code_link_queue   # one end of a view needs the other (the queue pair: ClickHouse-only)
./scripts/ops/backup_drill.sh [--full-restore] [--postgres]   # round trip into scratch databases
```

`scripts/ops/backup_drill.sh`, which needs bash 5 or later and `jq`, dumps the live
database to a temporary directory and checks the manifest against a row-count snapshot.
With `--full-restore` it restores into a scratch database `<db>_drill`, compares every
table's row count, and drops the scratch database on exit. A table that collapses rows of
one key (`ReplacingMergeTree`, `AggregatingMergeTree`, ...) may merge in the scratch
database right after its attach; fewer rows there is a warning once a merge has run, and
a failure otherwise. It only reads the live database. Run the drill on a schedule.

The dump is per table, not a snapshot across tables. Use it to move data between
clusters, not for disaster recovery.

With `--postgres` the drill also times a dump and restore of a cell's Postgres. It runs
against a restored copy or point-in-time clone of that Postgres named by
`LOOM_PG_DRILL_DSN`, never the serving database: a dump holds a lock on every table and one
snapshot until it ends, which fails a rollout's migrations and holds back vacuum. In one
repeatable-read snapshot it counts every table of schema `loom`, dumps that snapshot with
`pg_dump --schema=loom`, restores it with the cell's tenancy marker into `<dbname>_drill` on
the copy's server (the logical restore of [restoring one store](#restoring-one-store)),
compares every count and drops the scratch database on exit. It refuses a
`LOOM_PG_DRILL_DSN` with the host, port and database of `LOOM_PG_DSN` (of any of its hosts),
and a database another session is connected to. Its role needs `CREATEDB`, the privileges of
`pg_read_all_stats` (`GRANT pg_read_all_stats TO <role>`, or `pg_monitor`), without which
other roles' sessions are hidden from it, and read access to schema `loom`, its sequences
included, which `pg_dump` reads:

```sql
GRANT USAGE ON SCHEMA loom TO <role>;
GRANT SELECT ON ALL TABLES IN SCHEMA loom TO <role>;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA loom TO <role>;
```

`psql`, `pg_dump` and `pg_restore` at least as new as the server must be on `PATH`;
`PG_JOBS` sets their parallel jobs (default 4). The ClickHouse dump is removed before
`pg_dump` starts, so the temporary directory (`TMPDIR`) needs room for the larger of the
two dumps, not both. The drill ends with one line per stage giving its time.

## Connected-account authority after a restore

Stop every server and worker before restoring a deployment. Under the Postgres authority,
`loom reconcile --apply` clears restored connection authority before publishing held
documents, for either restored store; a cleanup failure leaves publication held. Its
live override does not skip the connected-account offline check. On a ClickHouse-only
deployment with a governance journal store, `loom reconcile` runs the cleanup below as
`loom restore-cleanup` does, before it makes the journal's changes again, and a cleanup
failure fails the run.

For a ClickHouse-only deployment, record the removals to issue again while the current
store still serves, before the stop above, as [step 1 of restoring Lite](#restoring-lite)
does. Then restore the configured stores and run the following (Loom Lite runs it as
`loom lite --restore-cleanup`, [below](#loom-lite)):

```bash
loom restore-cleanup
loom restore-cleanup --apply
```

Use the deployment's normal configuration. This maintenance entry accepts no arbitrary
host or database remapping: a generic loader's scratch restore must not clear another
deployment's accounts. Dry run validates the bounded history inventory without changing
it. Apply fences historical connection keys, queues owned source ids, clears credentials
and verifies deletion of historical account and source rows. Failure refuses completion;
keep the deployment stopped and rerun after resolving the cause. Owners establish their
connections again. Remote revocation is bounded and best effort after all local cleanup.

Both commands run a worker-source step before this cleanup. A source assigned to a
worker subject names no owner, so no owner's deletion can have removed it: no restore
check counts it, and it is left as restored. Every other source worker row is verified
against the store the restore did not touch
([document sources](../architecture/document-sources.md)):

- `loom reconcile --restored clickhouse` reads, for each registration in the registry,
  whether Postgres holds its worker account. An account row stays, active or revoked,
  until an erasure deletes it, so a registration whose account Postgres does not hold is
  ended for good: its copies are queued for retirement and every version of its registry
  rows is deleted, in the cleanup step, before any erasure runs again and before
  publication. A registration whose account exists is kept untouched. A row left after the
  delete fails the step with publication held, and a rerun finishes it.
- `loom reconcile --restored postgres`: for each owner the identity provider deleted over
  SCIM who holds a worker account, an enrollment challenge or a reader link in the
  restored copy, it deletes those rows again, and the owner's worker source rows, which
  the registry, a Postgres table, brought back too, by the rule the deletion ran under: an
  outright revocation deletes every row, a cutoff the rows written before it. An owner who
  was only deactivated, and one with no revocation, keeps every row. No worker is asked to
  delete a token.
- `loom restore-cleanup` has no second store, so it refuses, dry run included, a
  deployment that holds a worker row naming an owner, and no rerun clears it. Under the
  Postgres authority run `loom reconcile`.

The dry run prints `worker sources whose owner's account is gone, to remove: <n> in <m>
namespaces`, or after a Postgres restore `worker rows of deleted owners, to delete again:
<n> owners`; `--apply` prints one line for each namespace it cleared and the total, or
the rows it deleted. The lines hold counts, organizations and namespaces, never an owner,
a source name or a connection.

After a ClickHouse restore the reconcile refuses, before it holds anything and in its dry
run too, when a worker row that is no assignment names no owner, or a connection id that
is not the id of a worker account as a registration writes it; the refusal gives the
count, and no rerun clears it, since no account can vouch for such a row. It refuses the
same way when the worker rows or the accounts cannot be read, which a rerun clears once
the store answers, and when the registry names more accounts than
`LOOM_KNOWLEDGE_CONNECTED_REGISTRY_SCAN_LIMIT` reads, which a higher limit clears. After a
Postgres restore it refuses when the worker tables, the directory or the revocations
cannot be read, and when more owners hold a worker row than that limit reads.

A registration the reconcile removes may be one its owner made after their cutoff on an
account the deletion removed, or one whose account was linked after the point of an
earlier Postgres restore: either way the account is gone, the copies are retired, and the
owner registers again on a new account. Two cases are left to what follows the
reconcile. An account its owner disconnected while the deletion ran is kept by that
deletion, so after a ClickHouse restore its registration is kept too, unserved, until the
identity provider sends its delete again. After a Postgres restore a person the provider
deleted after the point and provisioned again before the reconcile keeps the worker rows
of the restored copy, whose accounts answer `reconnect` because their tokens are deleted
at the worker.

No step completes or undoes a person's account link whose row Postgres holds in flight,
restored or not: its row counts as an account row, so after a ClickHouse restore it is an
account Postgres holds, after a Postgres restore a deleted owner's is deleted again with
the owner's other rows, and any other is left for the `worker_account_link_sweep` worker,
which undoes a link past its deadline once the workers run
([worker account stores](../architecture/mcp-source-worker-boundary.md#worker-account-stores)).

After a Postgres restore the reconcile cannot tell a deletion a worker never confirmed
from a finished one. When the provider's delete was still failing on an unreachable
worker at the restore, the reconcile deletes that owner's account rows, the only record
of where the worker holds the token, and the provider's retry then asks no worker. The
token record is then one no account in Loom names: delete it in the worker's mount
([source worker](../../source_worker/README.md#a-persons-own-authorization)).

This step does not certify erasure of every mirror document, chunk, head or original.
The [mirror restore procedure](../architecture/document-sources.md#rolling-upgrades)
remains required before serving mirrored content.

`loom restore-cleanup` ends restored connections and crawl sources. A `memory.delete`
or `memory.clear` made after the backup is not in the copy: the value is served again
and its refusal is absent. A `blacklist.add`, an erasure or a `grants.revoke` made
after the backup is absent from the copy too. After the cleanup, start the server with its
workers off (`LOOM_BACKGROUND_WORKERS=off`), on an address no client is configured for,
and issue each recorded removal again as [step 4 of restoring Lite](#restoring-lite)
does: the same delete, an `erasure.request` with the same scope, a `blacklist.add` with
the same pattern, a `grants.revoke`. With the workers off, none acts on a restored row
before that removal is issued. Stop the process and start the deployment as usual once
they are issued.

Token revocations, bots and signing keys live in ClickHouse under ClickHouse-only, and in
Postgres under the Postgres authority, beside the sessions' refresh grants and owed
revocations. A restore of the store that holds them (under the Postgres authority a Postgres
restore, a point-in-time restore included) loses those written after the backup: a revoked
token, an ended session, a disabled or replaced bot and a retired key work again, and so do
the tokens a subject cutoff (an SSO adopt, an admin revoke, an org admin removal) or a SCIM
deactivation ended. With sign-in on, once every process has stopped and before the restore,
record them with the deployment's configuration as [step 2 of restoring
Lite](#restoring-lite) does: `loom revoke-token --list --json`, `loom bot list` and
`loom signing-key list`. After the restore, before the deployment serves, issue each again
by its `kind`, as steps 3 and 4 there do: `loom revoke-token`, `loom bot disable` or the
bot's last `loom bot create`, and `loom signing-key retire` from the command line, then each
other cutoff, SCIM deactivation and org admin removal through the server started with its
workers off on an address no client is configured for, as above.

## Verifying the audit log after a restore

`loom compliance verify-chain [--from DATE] [--to DATE] [--all] [--json]
[--journal | --no-journal]` recounts every audit checkpoint window of the range (the audit
rows and the read receipts), checks each signed note and link, and recomputes every
`audit_log` row's content hash. It exits 1 on a break, 2 when it could not read the chain
(bad arguments, no database, a failed query, an unreadable key history), 0 otherwise. It
prints one state per window, never a count, digest, org, namespace or person. The
`audit_verifier` worker runs the same checks on a schedule
([verifying offline](../features/observability/audit.md#verifying-offline)). The notes
verify after a reseal restore: a reseal moves the audit key's private part and keeps every
public part, retired keys included.

With a governance journal store configured, `--journal` is on by default. The command
then verifies the journal from the last record appended an hour before the range through
the head it reads after the checkpoint rows, checks each note under the journal's key
history (its genesis and rotation records), read once after that head, and matches each
window's checkpoint rows against the journal's latest `audit.checkpoint` record of the
window. Each window line ends with `journal=` and one of:

| State              | Meaning                                                                                                                                                                                                                                                                                                                                                                       |
| ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `matched`          | the row is the journal's one record of the window                                                                                                                                                                                                                                                                                                                             |
| `restored`         | the row is one of several records, each later one recorded after a signed `restore.reconciled` record whose earliest point precedes the commit of the record before it and whose run ended after that commit; a row of an earlier record only after such a restore recorded after the latest one                                                                              |
| `pending`          | the outbox holds the row's own record, its kind and body, under an id the journal does not hold yet, committed where the drainer still reads the outbox; or the verifier has not handed the window yet, and the journal holds no record of it or a restore took the latest record's row back; or a restore took the row back and the verifier has not sealed the window again |
| `journal_missing`  | the verifier handed the row to the journal, which holds no record of it                                                                                                                                                                                                                                                                                                       |
| `journal_mismatch` | a row is no record of the window, or none is its latest record and no restore is recorded after it                                                                                                                                                                                                                                                                            |
| `journal_rewrite`  | the journal holds two records of the window with no restore recorded between them                                                                                                                                                                                                                                                                                             |
| `ch_missing`       | the journal holds a record of a window the table has no row for, and no restore took it back since; the line shows `-` for the recount's state                                                                                                                                                                                                                                |

The last four are breaks: the command exits 1 and names the first on stderr. So does a
journal that does not verify, and then no window is matched. A record of a window with
no row that was committed after the command read the rows is left out until the next
run: the verifier sealed that window meanwhile. An outbox row committed before the
journal head's commit less ten hold-backs keeps no row `pending`: the drainer's watermark
is at or after that commit, so it appends such a row only when its day leaves the
outbox. A note signed by a key rotated for compromise whose own record
is past the key's last trusted record, or not in the journal yet, is a `signature` break
and covers no unsigned window. A journal store that cannot be read or holds no genesis
yet exits 2, and so does `--journal` with no store configured, before the range is read:
the notes are checked under the journal's key history alone, never the audit key
table's. `--no-journal` leaves out the match and the compromise check alone: with a
store configured, the command still reads the key history from it once and exits 2 when
it cannot. The tally adds the journal's states, and `--json` adds `journal` to each
window and to `tally`, and `journal_fault`: why the journal did not verify, by its record
id and seq, or null.

After a ClickHouse restore the `audit_verifier` worker seals the windows after the
restore point again. With a governance journal store configured, `loom reconcile --apply`
ends by handing the governance outbox a `restore.reconciled` record, so the journal shows
the restore before the checkpoint records of the windows sealed again ([evidence
records](../architecture/governance-journal.md#evidence-records)). The record names the
store restored and its point, counts the erasures listed to run again, the open erasures
left to the recovery worker and the redactions listed, counts those, the journal's
records made again and the index reset that did not complete, says whether every step
completed, names the journal head the run verified and when the run ended, and carries
the audit key's note over the run, its point and its end. `verify-chain` relies on a
restore record only when that note verifies under the journal's key history, since the
outbox takes a record from any writer: when the audit key does not sign, the run says why
on stderr and writes its record without a note, and the windows sealed again after it
read `journal_rewrite`. A signed record of a later run excuses only the windows sealed
again after it: when the line says a store did not answer, or the key did not open, run
`loom reconcile --apply` again before starting the deployment. When it says the journal's
key history does not list the key yet, or marks it rotated for compromise (after a
restore of `loom.audit_keys` to before that rotation), the key signs only once the
drainer, a worker of the deployment, records a rotation; after a compromise, to a new key
from `loom secrets rotate --audit-key`. The windows sealed again before the next signed
restore record then read `journal_rewrite`. It is written however a run past its refusals
ends, since the steps before the end may have changed a store: after a step that failed,
stopped the run (a failed read of the code repository registry among them, which comes
after the mirror steps) or raised too, with `completed` false and no listed counts when
the run stopped before listing. A run on a ClickHouse-only deployment, which replays the
journal alone, counts the journal's erasures and redactions. The run exits 1 when the
outbox refuses it. A dry run writes none, nor does a run refused before it changes
anything. A `--journal-read-only` drill writes none either, nor any other outbox row: a
drainer of its outbox would append them to the journal it reads, and `verify-chain` would
then take a window the deployment sealed again as restored ([restoring one
store](#restoring-one-store)).

## Undoing changes inside a namespace

These operations undo a bad write, a misbehaving agent or a wrong import without a
ClickHouse restore. Each is scoped to one namespace. `namespace.snapshot`,
`namespace.restore` and `namespace.rollback` are not on the MCP `all` listing; call them
by name or over HTTP, or use **Repairs** on the [dashboard](../features/dashboard.md)'s
Health page (`/admin/health?tab=repairs`), where a namespace admin downloads a snapshot,
restores one and rolls back.

| Operation            | Role                                                   | Does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| -------------------- | ------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory.restore`     | `WRITER`                                               | reverses one automatic tombstone, or the tombstone of a version withdrawn by `memory.delete_version` with `withdraw_version`, when no refusal exists                                                                                                                                                                                                                                                                                                                                                        |
| `namespace.snapshot` | `ADMIN`                                                | freezes a namespace's memories, types, grants and an audit tail (`include_audit_tail_n`, default 1000) as a JSON payload; `include_embeddings=false` (the default) lets the target re-embed under its own model                                                                                                                                                                                                                                                                                             |
| `namespace.restore`  | `VIEWER` on a fresh target, `ADMIN` on an existing one | writes a snapshot payload into `target_namespace` (optionally `rebind_agent`); idempotent by `snapshot_id`. Rows keep `version`, `content_sha256` and the attestation columns, so `verified_by` stays; a payload value its column cannot hold (a memory id that is not a UUID) is refused with 422, and so is a memory value nested more than 100 arrays and objects deep, which `memory.set` refuses too: that 422 names the memory. A collection is refused: its snapshot restores into a plain namespace |
| `namespace.rollback` | `ADMIN`                                                | returns every memory head (or `memory_keys`) to the version it had at `as_of`: reinstates the older version as the new head, tombstones keys created after it. Dry run by default (`dry_run=false` applies); at most `max_keys` per call (`truncated` says when to call again)                                                                                                                                                                                                                              |

A snapshot holds the labelled rows of the namespace's derived shadow its caller may
read, each with its label entries and removals, and a restore stores such a row in the
target's shadow under the same label, with its label set and removal entries stored first
([labels](../architecture/labels.md#snapshots-restores-and-transfers)). A row whose label
carries per-item entries is left out of the snapshot, so a restore does not bring it back
([per-item entries](../architecture/labels.md#per-item-entries)). A restored key
keeps one current version: its live version under the other name, target or shadow, is
tombstoned. A restore of a labelled row answers 503 `rollout_incomplete` until every
replica runs a build that stores labelled rows. A build before that one restores every
row into the target unlabelled, so until then a snapshot holds the namespace's own rows
alone, without their labels, as that build's snapshot does.

A snapshot row keeps the namespace and id a copy was made from only when the caller
reads that namespace, and its audit tail names a copy's source to the same callers; for
any other caller the row carries no lineage, and a restore stores it as an uncopied row.
A restore writes each row as a new version, so restoring such a snapshot over a namespace
that still holds the copies replaces each one with a row without lineage, which a copy
rule's runs and `memory.provenance` no longer read as a copy.

Under the Postgres authority a restore leaves out a memory an erasure removed from the
target while its [deletion evidence](../architecture/storage-authority.md) is kept, and
counts it in `counts.erased_skipped`. The evidence covers only the namespaces the
erasure removed the memory from, so a snapshot from before an erasure restored
elsewhere brings the erased memories back: re-run the same erasure (its scope) after
such a restore.

`namespace.rollback` and `memory.history` read `loom.memory_versions`, the mirror of
every insert into `loom.memory` (merges drop superseded versions from `loom.memory`
itself). The mirror keeps every version unless a
[memory retention window](../features/memory/retention-and-erasure.md#configured-retention)
is in force, which removes a key's versions one window after the key's first write.
A rollback and a [past-time read](../features/memory/past-time-reads.md) turn an instant
into a version stamp the same way: the last nanosecond of the microsecond named, so
`known_as_of` on a read and `as_of` on a rollback count the same versions at one
instant.
Rollback:

- refuses an `as_of` older than the namespace's retained history or in the future;
- refuses an `as_of` before the start of the retention window in force, and names the
  earliest instant it accepts;
- leaves a key the retention window has passed
  ([the plan under a window](../features/memory/history-and-provenance.md#rolling-a-namespace-back-namespacerollback));
- skips hard-deleted keys (`skipped_no_head`);
- leaves the embedding worker to re-embed the reinstated heads.

```bash
AS_OF=$(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ)   # GNU date; the instant before the bad writes
curl -s -XPOST http://localhost:7777/v1/namespace.rollback -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"org":"acme","namespace":"support","as_of":"'"$AS_OF"'"}' | jq '{dry_run, reinstate, remove, truncated}'
```

## Under the Postgres authority

With `LOOM_STORAGE_AUTHORITY=postgres`, live memory, its revision journal, the
knowledge heads, the ingestion jobs and the dataset catalog are in Postgres ([storage authority](../architecture/storage-authority.md)),
and a deployment has two stores to back up: Postgres and ClickHouse.

| Store      | Holds alone                                                                                                                                                                                                   | RPO                                                                                                                                                                                                                                                                                                                                                                                                                                                             | Backed up by                                                   |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------- |
| Postgres   | every memory head and revision, knowledge heads, ingestion jobs, the dataset catalog, idempotency answers                                                                                                     | 0 for acknowledged writes across a failover to the synchronous standby; a point-in-time restore loses what followed its point                                                                                                                                                                                                                                                                                                                                   | the HA manager's or the service's base backups and WAL archive |
| ClickHouse | search documents and vectors, the chunks of knowledge documents and of long memory values, history past what Postgres keeps, analytics, traces, audit rows, the marks of document sections whose code changed | the time since its last backup, for what only it holds; memory revisions and knowledge documents Postgres holds are published again, but not their chunks nor their datasets' rows: `loom reconcile` names each knowledge source to re-chunk, or past 20 its namespace (`loom rechunk`), and each source to ingest again: a dataset's, and an uploaded file, which `loom rechunk` skips; a long memory value is searchable by its excerpt until it is set again | the methods above                                              |

The legal holds are in both stores: ClickHouse `loom.legal_holds` serves every read, and
each hold write also records its row in Postgres `loom.legal_holds`. After a restore of
either store, `loom reconcile` writes into it the holds the other store holds at a newer
version ([a restore](../architecture/legal-holds.md#a-restore)).

The recovery time of a restore is the store's own restore time plus `loom reconcile`,
which runs again what the restored store lost of the other's record. For Postgres, the
store's restore time is what the chosen restore takes on the cell's size: the drill's
`postgres restore:` line on a copy of the cell for a logical restore, and the service's
time from the request until the new instance accepts connections for a managed
point-in-time restore. The total adds every step of
[restoring one store](#restoring-one-store), `loom migrate`, `loom cell restore` and
`loom reconcile` included. `loom reconcile` ends with `step times:`, a line for each step it
ran with its seconds and, where it counts them, the rows it handled. With `--json` it prints
them as one JSON object on stdout, each step with its start and end too, and the report on
stderr; a step that fails still prints the times of the steps before it.

### Compiler-tier upload parts

Under the Postgres authority with `LOOM_DOCUMENT_OBJECT_STORE=s3`, the parts of a
compiler-tier upload (`code.scip_ingest`) are objects in the document bucket under
`<LOOM_DOCUMENT_S3_PREFIX>-scip/`, beside the originals' prefix and outside it. Give that
prefix a lifecycle rule that expires an object 7 days after it is written, as
`code_scip_parts`' TTL drops a part kept in ClickHouse. Loom deletes a part with its batch
30 days after the batch's upload, and when an erasure or an org deletion reaches it. A put
that lands later than its upload's lease's end plus the insert bound, which an erasure
waits out, deletes its own object. Only the rule removes an object when the process stops
before that delete, the bucket refuses it (logged at ERROR with the key), or the bucket
fails the retention sweep's delete after the sweep has deleted the batch; without the rule
such an object stays. A backup need not keep the parts: a batch whose part is gone fails at
its apply, naming the part, and its producer uploads it again.

Each upload records the bucket and prefix it placed its parts under, and its apply and
retention go there. A change of `LOOM_DOCUMENT_S3_BUCKET` or `LOOM_DOCUMENT_S3_PREFIX`
while uploads keep parts under the old ones fails the erasure of their namespaces, as an
original under the old ones does, until the uploads pass their 30 days or the settings
are set back.

### Restoring one store

Under the Postgres authority, choose a ClickHouse backup as
[the Postgres journal and a ClickHouse restore](#the-postgres-journal-and-a-clickhouse-restore)
says; then:

1. Stop every server and worker of the deployment. With sign-in on, record the revocations,
   bots and signing keys the restored store loses
   ([after a restore](#connected-account-authority-after-a-restore)): a ClickHouse restore
   loses them under ClickHouse-only, a Postgres restore under the Postgres authority.
2. Restore the store from its backup, and note the backup's time from the backup's own
   metadata (for ClickHouse, the start of `BACKUP`; for Postgres, the recovery target).
   A native ClickHouse backup that did not fold its patch parts first
   ([patch parts](#patch-parts)) restores the retention stamps from before each
   restamp whose patch parts it lacks, and neither `loom reconcile` nor the restamp worker
   writes them again.
   A ClickHouse server that lacks the SQL surface's named collection refuses to restore its
   three PostgreSQL-engine tables: leave them out
   (`EXCEPT TABLES loom.sql_surface_scope_pg, loom.sql_surface_restricted_pg, loom.sql_surface_link_pg`),
   and step 3's `loom migrate` makes them again
   ([SQL surface](../reference/sql-surface.md#under-the-postgres-authority)).
3. Run `loom migrate` with the build step 5 starts: a store restored to a point before a
   migration lacks it, and `loom reconcile` reads the tables that build's migrations
   create. For a cell, run it with the cell's configuration, run `loom router migrate`
   with the router's, close the cell to new orgs with
   `loom cell limit --cell <cell> --closed` if it is open, then run
   `loom cell restore --cell <cell>` with its configuration and the router operator
   credential, keeping every process stopped. It repairs cell metadata and pending cell
   Postgres schema before reconciliation
   ([cell restore](../architecture/cells.md#restoring-a-cell)). A backup taken while a
   model change was pending restores that change, and `loom migrate` on a later build
   then refuses: restore with the build the backup was taken on, settle the change in
   Admin › Models once the restore is done, then upgrade. A failed one that stopped
   before publication can instead be discarded by
   `loom migrate --discard-failed-model-change`.
4. Run `loom reconcile --restored clickhouse --point <time>` (or `--restored postgres`),
   which prints what it would run again; then the same with `--apply`. For a set that holds
   a tagged path ([backup layouts](#backup-layouts)), run both with a build that reads every
   restored path: the build that ran the restore, or, after its final migrate was refused,
   such a build whose newest migration is the backup's head. When the release's build
   predates a layout the set's paths carry, as after a rollback, that is not the build
   step 5 starts. After a Postgres
   restore, `--apply` first empties `loom.leases`, since no process holds a lease across the
   restore, and moves its token sequence above every token drawn before it
   ([leases](../architecture/storage-layout.md#leases)). It then sets the knowledge mirror
   latch again while a mirror is live or ClickHouse holds a mirror's documents, since the
   restore may have taken back a latch set after its point
   ([the session rule](../architecture/document-sources.md#the-latch-under-the-postgres-authority)).
   A server's startup reads the mirror registry alone, never the documents, so this step
   is what sets the latch for the documents of a mirror the restore took out of the
   registry.
   Before it runs any erasure again, `--apply` brings the restored store's legal holds up
   to the other store's (the `legal_holds` step below); if that step fails it exits 1 with
   no erasure run, and is run again.
   Over the typed records written since the point, it then sends again each Postgres head
   ClickHouse lacks and closes each active ClickHouse record no head holds, after running
   the first boot's record copies if the restore predates them ([storage
   layout](../architecture/storage-layout.md#deliveries)); the dry run counts both. After a
   Postgres restore, `--apply` also stores in the label removal summary each removal entry
   a ClickHouse row carries, since ClickHouse keeps the rows published after the point and
   a row whose entry the restored summary lacks would be read by every reader its removal
   leaves out ([labels](../architecture/labels.md#snapshots-restores-and-transfers)). That
   read scans every table whose rows carry removals, so an applied reconcile of either store
   runs under the deadline of the republish's bulk statements, not the read timeout.
   After a ClickHouse restore, until the reconcile ended, a document whose head owes
   ClickHouse nothing at a version ClickHouse lacks reads as missing, or at the older
   version ClickHouse holds, and refuses a write or a delete of its source (409, with
   `detail.reason: "head_unpublished"` for a text write or a delete, or `conflict` for a
   write or a delete with `expected_revision`), a privacy removal that names it (409, with
   no removal record written), and a hold release, or the store leg, the stale-copy step or
   the owed thread purges of a governance pass, that would close a removal record, drop a
   stale-copy entry, or settle an owed purge with nothing purged, at its address (the
   namespace's release or the source's pass fails with the same 409 and runs again after the
   reconcile); the reconcile publishes it again.
   After a Postgres restore, the reconcile deletes the head of each document whose privacy
   removal record reads `purged`, with the deliveries and published copies of its address
   and its source's content key, and takes a live one from the org's document count; the
   dry run counts them ("heads of documents whose privacy removal is purged"). The record
   is in ClickHouse, which that restore left as it was. The reconcile of a ClickHouse
   restore does not publish such a head.
   The delivery worker and that reconcile's publication send no delivery of such a
   document: it is parked with the `last_error`
   `not published: a purged privacy removal at its address`
   ([parked deliveries](postgres.md#what-the-boot-checks)), and the reconcile of the
   Postgres restore, with `--apply`, deletes it where it deletes the head.
   The reconcile of a ClickHouse restore neither holds nor sends a delivery parked with
   that text.
   After a Postgres restore, until the reconcile ended, such a head that still owes
   ClickHouse its row is not served by a read of its namespace's own document while
   ClickHouse holds no row of its address: the document reads as missing, and a write or
   a delete of its source is refused (409, or `conflict` with `expected_revision`).
   A record holds the version of the head its removal read: a document written at the
   address above that version is not the purged document's, so its head is kept, its
   delivery is sent, and the reconcile of a ClickHouse restore publishes it, or, past the
   [horizon](#the-postgres-journal-and-a-clickhouse-restore), handles it as that section
   says.
   After the count the command lists the heads it matched by commit time alone, each at
   the address of a record that holds no such version, the first twenty and a count of
   the rest, in the dry run too: have the source of a document written at such an
   address after the removal write it again once the reconcile ended; the holds of the
   reconcile of a ClickHouse restore leave such a head out as well. With both stores
   restored, reconcile Postgres first, then ClickHouse.
5. With sign-in on, issue again what step 1 recorded, as
   [after a restore](#connected-account-authority-after-a-restore) says. Start the
   deployment. For a cell step 3 closed, reopen it with
   `loom cell limit --cell <cell> --open` with the router operator credential, after attach
   for a cell that is still attaching
   ([when to reopen](../architecture/cells.md#restoring-a-cell)).
6. After a ClickHouse restore, run each `loom rechunk` the reconcile printed, and upload and
   ingest again each source it names under "to ingest again": a knowledge document's chunks
   and a dataset's rows live in ClickHouse alone, and `loom rechunk` skips a file
   `knowledge.ingest` stored from an upload, which only a new ingest of its original
   (`knowledge.download` returns it) cuts again.
7. After a Postgres restore, once the deployment runs, run again each erasure the
   reconcile listed under "erasures abandoned since", with
   `loom erasure-re-verify --id <id> --resume`: the run writes the erasure's record, then
   runs every Postgres step the restored ledger row does not record.
8. After a ClickHouse restore, once the deployment runs, send `erasure.request` again, with
   the same scope, for each erasure the reconcile listed under "erasures requested before
   the days the recovery worker resumes", one with no terminal state as one abandoned since
   the point: a day after the reconcile neither the recovery worker nor
   `loom erasure-re-verify --resume` reads a request that old.

Under the ClickHouse authority the legal holds live in ClickHouse alone, and a restore
returns the holds of every org to the backup's time: a hold placed since is absent, one
released since is active, and a change of targets since is undone. After the restore, and
before any worker or deleting request runs, start the server with its workers off
(`LOOM_BACKGROUND_WORKERS=off`), on an address no client is configured for, and list the
holds of each org, as its org admin or a platform admin.
`SELECT DISTINCT org, namespace FROM loom.legal_holds` on the restored ClickHouse names
each org and namespace that holds one.
`loom holds list --server <address> --org <org> --namespace <ns> --all-namespaces --include-released`
lists the holds of every namespace of `<org>` the caller may read, and the server checks
the admin role on `<ns>`, a namespace of `<org>`. A listing that ends with "Restricted
namespaces and collections you aren't a member of are not listed." left some out without
naming them: list each namespace of that org the query names and the listing does not,
as an admin of it, with
`loom holds list --server <address> --org <org> --namespace <ns> --include-released`.
Place again each hold placed since the backup and release again each one released since.

A [cell](../architecture/cells.md)'s Postgres carries org triggers that refuse a row for an
org the cell holds no tenancy row for, and a `loom.tenancy` guard that refuses a tenancy
row, from a session that does not mark itself. A logical restore into a cell is such a
session: with every process of the cell stopped, run it as one command with the marker,
`PGOPTIONS='-c loom.tenancy_checked=on' pg_restore ...`, then run `loom cell restore` while
it stays stopped. That command applies pending Postgres schema and verifies the triggers
before reconciliation and startup. A data-only `pg_restore --disable-triggers` into an
existing schema ends by enabling every trigger as an origin trigger, which leaves
`loom.cell_first`'s two triggers off under `session_replication_role = replica`;
`loom cell restore` sets them back to `ALWAYS`, and `loom doctor` names them until it does.

On the Helm chart ([Kubernetes](kubernetes.md)), with release `loom`:

1. Stop it: `kubectl scale deploy/loom --replicas=0`, and with `workers.enabled`
   `kubectl scale statefulset/loom-workers --replicas=0`, which deletes the workers' claims
   (they clone their mirrors again after the restore); suspend the analytics export, if it
   is on: `kubectl patch cronjob loom-analytics-export -p '{"spec":{"suspend":true}}'`.
2. A managed service restores into a new service: point the release at it with
   `helm upgrade ... --set replicaCount=0 --set workers.replicaCount=0 --set autoscaling.enabled=false`
   (and the new `clickhouse.host` or `postgres.host`), so no pod starts. The point is the
   start time the service lists for the backup, or the Postgres recovery target.
3. The Jobs below run the release's image. For a set that holds a tagged path
   ([backup layouts](#backup-layouts)) when the release's build predates a layout the set's
   paths carry, as after a rollback, the `loom-reconcile` Job needs the image of a build
   that reads every restored path: add `| .image = "<image>"` after its `.command` stage,
   inside the container's closing bracket (`| .command = [...] | .image = "<image>"])}}}'`),
   for its dry run and its `--apply` run. Run the reconcile in a Job
   made from the web pod's own spec, so it has the release's environment, Secret and Postgres CA, its own
   component label (the NetworkPolicy selects it, the Service does not), and no probes.
   First run `loom migrate` in the same kind of Job, since the chart migrates only as a pod
   boots: a store restored to a point before a migration lacks it, and the reconcile reads
   the tables the image's migrations create. For a cell, also run `loom router migrate`
   where the router runs, with its configuration, then
   `loom cell limit --cell <cell> --closed` if the cell is open, and `loom cell restore`,
   each in the same kind of Job with the router operator credential
   (`LOOM_ROUTER_OPERATOR_TOKEN`) added from a Secret, while every process stays stopped:

   ```bash
   kubectl get deploy/loom -o json | jq '{apiVersion: "batch/v1", kind: "Job",
     metadata: {name: "loom-cell-restore"}, spec: {backoffLimit: 0, template: {
     metadata: {labels: (.spec.selector.matchLabels
       | .["app.kubernetes.io/component"] = "reconcile")},
     spec: (.spec.template.spec | .restartPolicy = "Never" | .containers |= [.[0]
       | del(.livenessProbe, .readinessProbe, .startupProbe)
       | .env += [{name: "LOOM_ROUTER_OPERATOR_TOKEN", valueFrom: {secretKeyRef:
           {name: "<operator-secret>", key: "<key>"}}}]
       | .command = ["loom", "cell", "restore", "--cell", "<cell>"]])}}}' \
     | kubectl apply -f -
   kubectl logs -f --pod-running-timeout=10m job/loom-cell-restore
   kubectl wait --for=condition=complete --timeout=10s job/loom-cell-restore
   ```

   Follow and rerun it as the reconcile Job's notes below describe. Then run the reconcile:

   ```bash
   kubectl get deploy/loom -o json | jq '{apiVersion: "batch/v1", kind: "Job",
     metadata: {name: "loom-reconcile"}, spec: {backoffLimit: 0, template: {
     metadata: {labels: (.spec.selector.matchLabels
       | .["app.kubernetes.io/component"] = "reconcile")},
     spec: (.spec.template.spec | .restartPolicy = "Never" | .containers |= [.[0]
       | del(.livenessProbe, .readinessProbe, .startupProbe)
       | .command = ["loom", "reconcile", "--restored", "clickhouse", "--point", "<time>"]])}}}' \
     | kubectl apply -f -
   kubectl logs -f --pod-running-timeout=10m job/loom-reconcile
   kubectl wait --for=condition=complete --timeout=10s job/loom-reconcile
   ```

   Use `"postgres"` after a Postgres restore. A `wait` that fails while the Job is still
   active (`kubectl get job loom-reconcile -o jsonpath='{.status.active}'` reads `1`; a
   dropped log stream ends `logs -f` early) means it is still running: follow its logs
   again. A Job that failed (`.status.failed` reads `1`) exited non-zero: read its
   output, delete the Job, and run it again. After a clean dry run, run it with
   `"--apply"` appended.

4. Start it again: `helm upgrade` with the release's values file, carrying step 2's new host
   and without step 2's three `--set` overrides, and resume the analytics export. Run each
   `loom rechunk` the reconcile printed with `kubectl exec deploy/loom -- loom rechunk ...`,
   and upload and ingest again each source it names under "to ingest again". For a cell
   step 3 closed, reopen it with `loom cell limit --cell <cell> --open`, after attach for a
   cell that is still attaching
   ([when to reopen](../architecture/cells.md#restoring-a-cell)).

`loom reconcile --apply`:

- runs again every erasure the other store records as completed after the point (from
  the point's whole second, as the ledgers keep whole seconds), with no census (the
  other store holds what the user wrote after the erasure), and without the steps the
  restored copy shows ran before the point: the steps of the last ClickHouse checkpoint
  written before the point (a `BACKUP` copies its tables one after another from its
  start, so only those deletes are in every table it copied; a row merged away leaves
  every step to run) less those its census reopened, or the Postgres steps the ledger
  row records in the transaction each committed in (a step a process of the previous
  build ran is not recorded, and runs again), which run again would delete what the user
  wrote after them. A replay after a ClickHouse restore runs a user erasure's rewrite of
  the user's name on other writers' documents (`document_people.scrub`) whatever that
  checkpoint lists, and rewrites only a name set up to the second the erasure completed
  in, in Postgres's heads and owed rows and on ClickHouse's versions: a name set after
  that second is a write the erasure did not cover. A replay keeps the documents a legal
  hold covers, as every run of the erasure does: it reads the holds from ClickHouse
  `loom.legal_holds`, which the legal holds step below has brought up to date,
  and after a ClickHouse restore it writes the erasure's `waiting` rows of
  `loom.erasure_hold_waits` again as its last step. Every head committed since the point is owed to ClickHouse
  again by then, so of the held documents whose head a delivery still owes it records
  those the erasure covered, read from the head's own times: a head last committed up to
  the second the erasure completed in; for a user's erasure also a head the user wrote
  whose text was written up to that second, and another writer's head that names the
  user with a name set up to that second; for a namespace's also a head first committed
  in the namespace up to that second whose text was written up to it. A commit that
  stores no new text (a metadata edit with or without `reindex`, a write that sends the
  text the document holds with no new original, `loom rechunk`, a protection, a retag)
  moves the
  head's last commit: the writer, the text's time, the first commit and the time of
  every name it does not set stay, so
  a kept document the user wrote, or any of a namespace's, is recorded however often such
  a commit followed. A document whose text was written after that second gets no row,
  at an address the erasure kept too: one first written after the erasure, a text the
  user wrote after it over their own document or another writer's, whatever name of the
  user it carries from before, and a revision published from a draft after it, which
  takes the time of its publish. A document that names the user only since after that second gets
  none, nor does one moved into an erased namespace after its erasure. Such a document
  stays once its hold is released, until an erasure requested after the release reaches
  it. Another writer's document that names the user since before is recorded whenever
  its text was written: the release leg replaces the name and leaves the text. Another
  writer's document that does not name the user is recorded, whatever its times, where
  ClickHouse stores a row of the user's at its address, or Postgres a delivery not yet
  settled that the user wrote or that names the user: the release erases the user's
  rows there and leaves the document. The
  cases with no row are for addresses the restored ClickHouse does not list. A document
  it lists is recorded whatever its head's times, and the release then erases at that
  address what the release of the scope erases there, a text written after the erasure
  included. A head
  stored before the migration that adds a head's first commit time reads the time that
  migration ran, and a head `loom authority migrate` copied reads the time of its copy,
  so for a namespace erasure completed before then the replay records the heads last
  committed up to the erasure's second. With the holds brought up first, the replay
  keeps the documents of a hold placed after the point and erases those of a hold
  released after it that the erasure does not wait on.
  Of the documents the erasure itself waits on, the replay reads from Postgres those
  whose head is one of the erasure's scope (for a user's erasure a head the user wrote)
  that the erasure covered by the head's own times, in an org whose record of the holds
  has a hold placed up to the second the erasure completed in and not released more
  than a second before the erasure was requested. The read runs on a Postgres session
  of its own, with no statement timeout. Each keeps its restored
  rows and its original and gets its `waiting` row whether its hold is active or
  released: the namespace of the head is read as a held namespace, and of its originals
  only those the erasable documents name go. Where ClickHouse stores the head's version,
  restored or published again by this run, the release leg erases the document on its
  first pass after the workers start
  that finds no active hold on it. A head of the scope committed after the erasure's last
  count of its heads and up to the end of the second it completed in, in an org with such
  a hold, is read the same way: it gets its `waiting` row, and the release leg erases it.
  These rules compare times two clocks
  stamp, a head's commit times by Postgres and the erasure's completion and a row's text
  and name times by the servers, and assume the two agree within the second: with the
  Postgres clock behind, the replay records a head committed after the erasure, and with
  it ahead, it leaves out a namespace's kept head.
  After a ClickHouse restore an erasure's document step (`documents.tombstone`) runs on
  the restored ClickHouse rows alone: it deletes the restored `loom.document_blobs` rows
  of a namespace's scope and, for a user's scope, those of the originals that the user's
  restored documents and upload records name and no other writer shares, deletes the
  scope's restored upload records and stamps the restored documents, and it deletes no
  object of the bucket and no Postgres catalog row or upload record, since neither store
  was restored. A restored `loom.document_blobs` row that holds the bytes of an original
  the user uploaded and that no restored document or upload record names stays until the
  originals sweep frees it: once its catalog row is gone or names an object, the row is
  older than `document_blob_min_age_seconds` and its namespace has no active legal hold.
  An original uploaded after the erasure completed keeps its object, its catalog row and
  its upload record.
  After a Postgres restore the replay reads the holds
  ClickHouse has, and its two Postgres document steps leave out, by address, the held
  documents of the erasure's scope that the erasure waits on (a `waiting` row of the
  erasure names their address), and no other. At a held address with no such row (one
  the erasure erased with no hold on it, one whose row reads `done`, one no run of the
  erasure recorded a row for) the restored head is deleted, and ClickHouse's rows at
  that address stay as they are. Its rewrite of the user's name also leaves out a held
  document that ClickHouse still names the user on with a name set up to the second the
  erasure completed in, so a held head keeps the name its ClickHouse versions keep. The
  deletion evidence names no version of a document
  the replay keeps. Its restored ledger row reads completed once every step ran; until
  then, after a ClickHouse restore, it reads `failed` with "replay after a restore
  pending", a row neither the recovery worker nor `loom erasure-re-verify --resume`
  runs. One whose restored row read completed before the point, or that an earlier run
  completed, is not run again. Its replay answers' step drops the org's whole replay
  cache in both stores, as any erasure does. An erasure the reconcile counts as still
  open is left to the recovery worker, its checkpoint written again with the steps the
  restore undid reopened; after a ClickHouse restore, one whose restored row shows it
  completed or abandoned has its Postgres ledger row marked so instead. After a
  ClickHouse restore the open ones are the erasures the Postgres ledger records with no
  terminal state, or as abandoned since the point, that were requested in the last 88
  days, the last five for a session erasure: a day inside the 89 and six days the
  recovery worker resumes, so its first pass after the reconcile still reads the
  request. Each is counted on the "erasures still open" line, which also says how many
  of them were abandoned since the point: the checkpoint of such a one is written again
  as the others' are, with its attempts counted from one, and its Postgres ledger row
  reads open again. One of either kind requested before those days is printed under
  "erasures requested before the days the recovery worker resumes", a line that counts
  the abandoned ones among them too, to request again once the deployment runs
  (`erasure.request` with the same scope): the reconcile writes no checkpoint for it
  and leaves its Postgres ledger row as it is, whatever the restored ledger shows of
  it, and a day after the reconcile neither the recovery worker nor
  `loom erasure-re-verify --resume` reads a request that old. The resumed saga runs as
  any does, its census included, which counts what the user wrote in its scope since;
  so does one that completed after the point while its Postgres ledger row missed the
  completion, an edge the recovery pass closes at its first pass ten minutes after the
  request, or after the completion if that is later. An abandoned one is never run by
  the reconcile's erasure steps: `loom erasure-re-verify` owns it, except one abandoned
  since the point of a ClickHouse restore, which the recovery worker runs or the
  operator requests again, as above. A governance journal the reconcile replays (after
  a Postgres restore, one held in a bucket) makes again the `erasure.request` record of
  one requested since its replay start
  ([replaying the governance journal](#replaying-the-governance-journal)), but for one
  the reconcile itself requeues or prints for a new request, whose record it skips.
  After a Postgres restore the reconcile lists each one abandoned since the point, and
  its run again (`loom erasure-re-verify --id <id> --resume`) runs every Postgres step
  the restored ledger row does not record. A session erasure runs again after a
  ClickHouse restore, which holds the session's turns, and after a Postgres restore
  runs its extraction jobs step, its thread and message head steps and its two run
  reads steps (`pg_cell_jobs.delete`, `pg_threads.delete`,
  `pg_conversation_states.delete`, `pg_run_reads.delete`, `pg_run_read_items.delete`)
  alone; `loom erasure-re-verify` counts a failed one by its session, and `--resume`
  runs it again;
- after a ClickHouse restore: first holds, as deliveries that are not yet due, every
  knowledge head committed after the point (less a writer's lease and an insert's bound, the
  margin a write drawn before the point may still commit after it) and every knowledge head
  ClickHouse holds at an older version or not at all, leaving out the head of a document
  whose privacy removal record reads `purged` and a head whose delivery of its version is
  parked with `not published: a purged privacy removal at its address`; then runs the
  erasures, skipping their Postgres
  steps (they hold, and running them again would delete what the user wrote after the
  erasure); republishes the memory revisions ClickHouse may lack, in bulk
  ([republication](#republication)), and publishes the held knowledge deliveries only
  when every erasure it ran again completed and every open one was requeued (after any
  other run they stay held, so the replay of the next run reads the addresses the
  restored ClickHouse lists, and records no document published since); then runs again
  every redaction Postgres records after the point, which scrubs what ClickHouse
  restored and the cached answers and precedents quoting it;
- after a ClickHouse restore, in the cleanup step: removes again each source worker
  registration whose account Postgres does not hold
  ([above](#connected-account-authority-after-a-restore));
- before any erasure runs again (step `legal_holds`): brings the legal holds of the
  restored store up to the other store's. Every hold write records its row in Postgres
  `loom.legal_holds` after its ClickHouse insert
  ([a restore](../architecture/legal-holds.md#a-restore)). After a ClickHouse restore the
  step inserts into ClickHouse each recorded row ClickHouse lacks or holds at an older
  version, so a hold placed after the point is active with its targets, one released
  after it is released and one changed after it has its newer targets. After a Postgres
  restore it records each hold's newest ClickHouse row the record lacks or holds at an
  older version, and neither counts nor lists as one to record a hold of an org whose
  deletion has left its stop wait, for which the record takes no row. It writes the
  restored store alone and moves no hold back to an older version. It prints the number
  of holds it wrote, split after a ClickHouse restore into those ClickHouse lacked,
  those released since and those changed since, and one line for each with its org,
  namespace, hold id and state; the dry run prints the same for what it would write. If
  it fails, the reconcile prints that the legal holds were not brought forward, runs no
  erasure and exits 1: run it again;
- after a Postgres restore with a document bucket, first, before the lease rows are
  emptied (step `originals`): relinks each catalog row that places its original's bytes in
  ClickHouse while ClickHouse holds none, the sweep having freed them after a move to the
  bucket the restore lost, to the object under its original's prefix, unless a write
  restamped the row since. Before that, and before any other step changes anything (step
  `originals_check`), it refuses while the restored Postgres has not passed the first
  boot's `heads_copied:document_catalog` step and the bucket holds an object of an
  original no `loom.document_blobs` row holds, which the next boot would not copy and the
  bucket walk would then delete: restore a Postgres backup taken after that boot. The dry
  run counts both;
- after a Postgres restore, then (step `source_states`, right after the lease rows are
  emptied): runs the copy of the document sources' sync states from ClickHouse, which reads
  only its record when the restored Postgres holds its end, and after a restore to a point
  before the copy ended copies the frozen ClickHouse rows again; nothing reads or erases a
  sync state before it has ended;
- after a Postgres restore, then (step `source_registry`): runs the first boot's copies of
  the document-source registry, its push setups and the mirrors, which after a restore to
  a point before one passed copy the frozen ClickHouse rows again, so the steps below find
  the sources;
- after a Postgres restore, before the erasures (step `access_heads`): runs the copies of
  the namespace grants, the principal groups and the collection tree from ClickHouse, each
  of which reads only its record when the restored Postgres holds its end; after a restore
  to a point before a copy ended it copies again the ClickHouse rows that copy left frozen:
  the rows as they were at the copy, less what a user erasure deleted or took the user out
  of since
  ([rolling-upgrade rules 496 and 504](../architecture/rolling-upgrades.md#the-rules)). A
  user erasure the reconcile then runs again revokes the user's grants, takes the user off
  the invitations they made and out of their groups, retires their personal collection,
  takes their id off the collections they made and blanks them as the admin who added an
  entry of a namespace's attribution opt-out list by the time the erasure completed, which
  keeps the entry;
- after a Postgres restore, in the cleanup step: deletes again the worker accounts,
  enrollment challenges and reader links of each owner the identity provider deleted;
- after a Postgres restore, after the cleanup step (step `source_requests`): records a
  full sync request, under each source's lock, for every active native or assigned
  source whose registry row, exclusion list or ClickHouse sync row was written after the
  point (less the same margin): an update's new items or an exclusion's removal survive in
  ClickHouse while the full request recorded with them was lost, so its documents' older
  files would otherwise wait for the next full listing. A request that already waits is
  kept. The dry run prints the count;
- after a Postgres restore, after those requests (step `purged_heads`): deletes the head,
  live or deleted, of each document whose privacy removal record in ClickHouse reads
  `purged`, with the deliveries and published copies of its address and its source's
  content key, keeps the document's id as deletion evidence and takes a live head from
  the org's document count. A record holds the version of the head its removal read
  (`removed_version`, 0 on a record that holds none). A head is such a document's when
  it carries the document id the record names; when it was committed before the record
  entered `purged` at a version at or below the one the record holds, as the head of a
  text written before the one the record names is, whatever ClickHouse holds; or, for a
  record that holds no version, when it was committed before the record entered `purged`
  and ClickHouse holds no row of the address at or above its version. A document written
  at the address above the version the record holds, or since the purge, is kept, and
  the reconcile of a ClickHouse restore holds it, and publishes it unless its delivery
  is one a publication does not send (below), or, where its text is past the
  [horizon](#the-postgres-journal-and-a-clickhouse-restore), handles it as that section
  says; under a head committed before the purge that is kept, the deliveries and
  published copies of older versions are deleted and the source's content key is rotated. At
  the address of a record that holds no version, a document written between the removal and
  the purge whose row ClickHouse holds is kept, and one whose delivery ClickHouse has not
  taken carries another id, was committed before the record entered `purged` and has no row
  in ClickHouse, so its head, that delivery and its key are deleted.
  A publication (the delivery worker's pass, and the publication of a ClickHouse
  restore's reconcile) judges a delivery as this step judges a head: it sends no
  delivery at such an address whose row carries the document id the record names, or a
  version older than the moment the record entered `purged` that is at or below the
  version the record holds, or any such version for a record that holds none. It parks
  the delivery with the `last_error`
  `not published: a purged privacy removal at its address`,
  and this step deletes it where it deletes its head; under a head that stays,
  [parked deliveries](postgres.md#what-the-boot-checks) says what removes it. At the
  address of a record that holds no version, a delivery ClickHouse has not taken of a
  document written between the removal and the purge is parked the same way.
  The reconcile of a ClickHouse restore neither holds nor sends a delivery parked with
  that text.
  Each
  delete of a key marks its org owed a retirement of its wrap, which the
  `content_key_retire` worker runs
  ([content keys](../architecture/storage-authority.md#content-keys)).
  The dry run prints the count. After the count, either run prints one line for each
  head it matched by commit time alone, at the address of a record that holds no
  version, with its org, namespace and source address: the first twenty, then how many
  more there are. If the step fails, nothing else runs, and the reconcile exits 1;
- after a Postgres restore, before any erasure runs again: copies back into Postgres the
  refusal rows the captures of each erasure it lists recorded, and of each abandoned since
  the point or left pending by a replay, from ClickHouse's `loom.memory_refusals`, where
  each capture page writes them. It reads every row of the erasure's scope, whatever its
  time, and keeps a row Postgres holds. A capture run again reads only what ClickHouse still
  holds, so without these rows the value of a memory written after the point and then erased
  could be written again. If the copy fails, nothing else runs, and the reconcile exits 1. A
  ClickHouse restore loses the twin rows written after its point, and nothing writes them
  again: a memory written and erased after that point keeps its refusals in Postgres alone,
  which a later Postgres restore to a point between the write and the erasure loses
  ([rolling-upgrade rule 265](../architecture/rolling-upgrades.md#the-rules));
- after a Postgres restore: runs the erasures' Postgres steps, the replay answers', a
  namespace erasure's step over the rows of other namespaces its reach plan admits
  (`label_reached.erase`) and a user erasure's step that blanks the admin who added an
  attribution opt-out entry (`namespaces.forget_optout_adder`, which rewrites the
  registry head and records itself in no ledger row, so it runs with every such erasure
  and changes only a list that still names the user on an entry added by the second the
  erasure completed in) on the restored copy, and every redaction ClickHouse records
  after the point; a redacted
  version that is the copy's live head again (the write that replaced it was lost) is
  scrubbed in place, and so is the plan item of the correction that published it, which
  the copy may still hold. A user erasure's replay ends with the Postgres side of the
  rewrite of the user's name on other writers' documents (`document_people.scrub`),
  whatever the restored ledger row records: `<erased>` stands in for a name set up to
  the second the erasure completed in, in the restored heads and owed rows but those of a
  held document the erasure waits on (one it skipped keeps the name until its release)
  or that ClickHouse still names the user on. A name set after that second stays,
  ClickHouse is sent no rewrite, and the erasure's restored ledger row reads completed,
  and the reconcile reports the erasure completed, only once the rewrite ran. What was
  written after the point is lost, as with any point-in-time restore; ClickHouse still
  holds copies of it. Search serves none under a key Postgres no longer holds; under a
  key it still holds, a hit and `memory.history` can show the lost rewrite
  ([storage authority](../architecture/storage-authority.md#erasure));
- after a restore of either store, once the erasures ran: resets every document vector index,
  `hnsw` and `ivf`, with the reason `restore`, in one Postgres statement; the listing, in
  the dry run too, prints how many. The index's state is in Postgres and its partitions and
  an `ivf` index's centroids in ClickHouse, so a restore of one leaves the other out of
  step; searches scan until each index is built again
  ([the state table](../architecture/clickhouse.md#the-index-row-is-written-first)).
  The reset is written over a user erasure's `drop: pending` reset too, which a Postgres
  restore brings back when its point falls between the erasure's two resets: an `hnsw`
  build drops every partition of the namespace before it copies the chunks again, as that
  drop would, and an `ivf` build, which waits while that reset stands, trains again on the
  copy rows the erasure left. An open erasure's resumed step still finds the user's
  namespaces by the user's rows in `loom.chunk_vectors`, and those of the vector copy by
  the user's documents;
- under the Postgres authority, after a restore of either store, once every erasure,
  redaction and the index reset ran again, before the thread projection's rebuild (step
  `shared_heads`, once the first boot has copied the shared copies into Postgres): makes
  ClickHouse's `loom.shared` and its shared-scope vectors follow the Postgres shared heads,
  one namespace and at most 1,000 keys a page, with one delete a table for the page's keys
  that fit one query parameter. A key ClickHouse lacks or holds at another version has its
  rows above the head's version deleted (after a Postgres restore, those of the commits the
  restore lost; their history rows stay) and the head queued for publication again, which
  the delivery worker sends once the deployment starts; a key with no head (a copy an
  erasure or a demote removed after a ClickHouse restore's point) has every row and vector
  deleted. After a ClickHouse restore a `loom.shared` restored from a backup taken before
  the upgrade is first rebuilt without its partition key. A head queued after a failed
  erasure or redaction would publish what it left. Under `--allow-live` it does not run and
  exits 1, naming the step: run it again with every server and worker stopped;
- under the Postgres authority, after a restore of either store, after the `shared_heads`
  step: deletes the live context offload heads whose bytes the restored store no longer
  holds (the `context_offloads` step). After a Postgres restore that is a head naming an
  object the org's offloads prefix no longer lists (a replacement after the point deleted
  it); a head naming an object outside that prefix, under another bucket or a prefix from
  before a change, is kept. After a ClickHouse restore, it is a head naming a
  `loom.context_blobs` row the restore lost. A fetch of such a key answers found=false
  either way; the step makes `context.offload` write it again instead of taking it for a
  repeat. An object no restored head names is left to the bucket walk
  (`context_offload_gc`). After a failed erasure, redaction or index reset it does not run.
  Under `--allow-live` it does not run and exits 1, naming the step: an offload written
  between the listing and the read of the heads would lose its head. Run it again with every
  server and worker stopped;
- under the Postgres authority, after a restore of either store, once every erasure,
  redaction and the index reset ran again: rebuilds ClickHouse's conversation thread
  projection from the thread heads that show the titler's work, in a twin table it then
  exchanges in (the `thread_projection` step), so no row of a thread the restore lost or
  rewound is left. A rebuild after a failed erasure would copy a head it left. Until the
  copy of the thread rows into Postgres has ended, it leaves the table as it is and starts
  that copy again, which `loom migrate` or the next boot runs. Under `--allow-live` it does
  not rebuild and exits 1, naming the step: run it again with every server and worker
  stopped;
- under the Postgres authority, after that rebuild: brings the conversation message
  heads and their projection together (the `conversation_states` step); when the rebuild
  failed or did not run, it prints that the states were not reconciled. After a Postgres
  restore it writes back into the heads each message's newer projection version from the
  point less the margin, deletes a restored head whose message's latest version is a
  tombstone nobody claimed or released (the projection is its only copy), and sends every
  head the projection lacks. The projection says whether a version holds a release but not
  whose, so a version that holds one keeps the head's release or takes one that names no
  user. After a ClickHouse restore it takes back each compaction whose summary the restore
  lost, so its turns read live as in ClickHouse-only. In each namespace where a publication
  landed since the point less the margin (Postgres `conversation_marks`), for each summary
  it kept, it tombstones again every turn the summary names that holds no tombstone and no
  head, since a tombstone can land long after its compaction. Then it sends every head
  again, writes each head's saved state from the point onto its turn's embedding rows again
  (they rewound with ClickHouse while the heads did not), and runs each removing unsave
  after the point again, up to the `ts` the release recorded;
- under the Postgres authority, after a Postgres restore, last, whether or not an erasure
  failed (the `transfers` step): ends every [instance transfer](consolidation.md) job that
  names an org for which the org index (`loom.instance_transfer_orgs`, in ClickHouse) holds
  no row of that transfer, as an erasure of the org ends one: the job is cancelled and its
  run's lease waited out, its stored parts are deleted, then the job is deleted. It deletes
  no index row. The orgs a job names are its `orgs` and, for an import, those its map names
  with them; a stored bundle names its own orgs alone, also once an import began to apply
  it into other orgs; an import whose stored map does not parse is ended too and listed by
  its id. A job the index names for each of its orgs, and a job that names no org, are left
  as they are, and the dry run prints how many it would end. A reconcile after a ClickHouse
  restore ends none. Where a Postgres restore follows one, the step ends each transfer
  whose index rows were all written after the ClickHouse restore's point and not again
  since; the worker writes an export's or an import's rows again each time it runs it.
  Under `--allow-live` the dry run still counts them, and an applied run ends none and
  exits 1, naming the step: a transfer queued under the comparison has its job before its
  index rows. Run it again with every server and worker stopped.

A dataset's rows are in ClickHouse alone, and only an ingest builds them: after a
ClickHouse restore, a dataset whose rows were written after the point (a publish, or an
approval that retyped a column) reads with rows missing, since its catalog row, in
Postgres, names them. `loom reconcile` names, in its dry run too, each source with a
catalog row written after the point, to upload and ingest again; that includes a row
an approval or a metadata edit wrote over rows that survived.

Knowledge ingestion jobs need no step of their own: a job's status, cancel and run read
Postgres's row, and an open job's next save projects it into ClickHouse again. The
projection of a job that ended after the restore point stays behind until the job
expires: `knowledge.inspect`, which reads ClickHouse, shows it at its restored state or
not at all, and its `ingestions.projection` line counts it.

A replay that did not finish leaves its ClickHouse row `failed` with "replay after a
restore pending"; run `loom reconcile` again until it exits 0 before starting the
deployment, and before rolling back to a build that predates the reconcile, whose
recovery worker would resume that row with a census.

It refuses before writing anything when the point is later than now, when a worker reported
a pass within two workers-lease terms (`LOOM_SUPERVISOR_LEASE_TTL_S`, a minute by default;
`--allow-live` runs anyway, and after a Postgres restore it then empties `loom.leases` under
live processes, so a second process can take the workers election and run the workers beside
its holder until the holder's next renewal finds no row), with `--allow-live` after a
ClickHouse restore (the republication holds no lease an erasure waits on) or on a cell, when
the point is older than `LOOM_ERASURE_LEDGER_DAYS` (ClickHouse's ledger reads keep 89 days)
and the run replays no governance journal that holds the changes since, when a source
worker row cannot be verified or read
([above](#connected-account-authority-after-a-restore)), after a Postgres restore when
Postgres holds a write committed after an erasure it would run again completed, in that
erasure's scope, or its journal dropped a memory write of that scope committed then
([after a Postgres failover](#after-a-postgres-failover)), and for
`--restored both`: without a bucket journal store, erasures and redactions made after both
restore points are in neither store, and must be issued again from the audit export; with
one, each store is reconciled in turn ([below](#replaying-the-governance-journal)). It also
refuses `--allow-live` whenever it replays the journal, since a running drainer appends
while the replay reads: with any journal store but a Postgres one after a Postgres restore,
which takes the journal back too. Both ledgers keep an erasure by when
it was requested, so a point within the longest an erasure runs of that edge can miss one
requested before the edge and completed after the point: keep backups younger than the
ledger's days by that much. An applied run reads the code repository registry after
steps that write, the repository registry's mirror among them, and after a Postgres
restore the originals relink, the lease rows, the source copies, the mirror latch and the
code-link cursors. It stops with exit status 2 when that read fails, and with a governance
journal store leaves its `restore.reconciled` record
([verifying the audit log](#verifying-the-audit-log-after-a-restore)). Every step it runs
is idempotent, so a reconcile cut off, or one that exits 1, is run again whole before the
deployment starts; the knowledge deliveries it held are listed as parked by
`GET /v1/health?include=postgres` until a run completes.
An `--apply` run rebuilds the `namespaces` mirror from the registry head before the
erasures. After a Postgres restore it rebuilds it again after them when the registry has a
delivery owed or parked, as a replayed user erasure's rewrite of a registry row owes (the
user's personal collection, the collections they made, a namespace whose attribution
opt-out list they added an entry to), so a run with every process stopped ends with the
mirror equal to the head.

### Republication

After a ClickHouse restore, once the erasures ran again (a row republished before one ran
would be deleted with it), `loom reconcile --apply` republishes memory from the Postgres
journal in bulk:

1. One `COPY` streams the journal's rows a restored copy may lack into the scratch table
   `loom.restore_backlog`: those committed after the point less the margin and 15 minutes,
   and those delivered late after the point less the margin. A delivery more than 15 minutes
   after its commit stamps the journal row, and the partition worker carries a stamped row
   into the current hour while its stamp is within the journal's horizon. A row whose
   delivery is parked owing its memory row is left out: ClickHouse refused it before the
   restore too, and `loom deliveries release` sends it once what refused it is fixed.
2. `INSERT ... SELECT` statements of up to 100 partitions each publish them: the memory rows
   (`loom.memory_versions` follows through its view); for each head that serves a search
   document ClickHouse lacks at the head's version, the document it holds of the head's
   content copied with the head's status, tags and other mirrored columns, or else a stub
   without a vector; and each revision's audit row ClickHouse lacks, its verifier window
   queued again first, since a republished row keeps the time of its first commit
   ([verifier](../features/observability/audit.md#the-verifier-worker)). Those of the search
   documents, and the retirements of step 3, run per batch of namespaces of up to a million
   rows. The embedding worker embeds the stubs once the deployment starts, so search can
   miss a republished memory until it has. With the conflict resolver on, each stub of the
   window owes it a judgement, as a delivery's does.
3. Each head that serves no search document (deleted, redacted, of high sensitivity or of a
   type search leaves out) has the vectors ClickHouse holds below it retired, and a deleted
   requirement, hypothesis, experiment or decision its record.

When the journal may lack part of that window, every head Postgres holds is republished too,
in the same way, a deleted one included; its stubs owe the conflict resolver nothing. Each
namespace's floor (`loom.memory_journal_floor.through_at`) holds the latest time a dropped
partition may have held a commit or a late delivery of, or the upgrade's time for a floor
the journal started with: the window is covered when it starts at or after the latest of
them. The dry run says which it does.

The run drops the table when it starts and when it ends, and each of its statements has six
hours. A run cut off leaves the table with the rows it copied, which `loom doctor` reports
until the next run, or the next server's boot, drops it; no erasure step reaches it, since
it holds memory content only while no erasure runs.

### After a Postgres failover

A failover promotes a standby. It keeps every write Loom answered only when three things
held: the synchronous requirement stayed in place through it, the promoted standby held
every acknowledged commit, and a standby, not the primary alone, acknowledged each commit.
Only the service's or the HA manager's own record shows that for the whole window:
`LoomSyncStandbysDropped` ([alerts](alerts.md#loomsyncstandbysdropped)) is sampled once an
export period and misses a shorter drop. Unless the service or the HA manager confirms all
three for this failover, treat it as a restore of Postgres to the promoted node's last
replayed commit:

1. Stop every server and worker of the deployment. Loom's `LOOM_PG_DSN` follows the
   manager's primary endpoint, so the deployment commits on the promoted node from the
   promotion until this stop. The stop also ends the publication lanes, which would
   otherwise keep publishing revisions whose erasure the failover lost.
2. On the promoted node, before anything restarts it, read the time of the last commit it
   replayed, `SELECT pg_last_xact_replay_timestamp()`, which the promotion leaves as it was:
   that is the restore point. If it reads NULL, use the time of the last backup: an earlier
   point only runs more again.
3. Run `loom reconcile --restored postgres --point <that time>`, which names each erasure it
   would run again with its scope, then the same with `--apply`. `loom reconcile` refuses
   while a worker reported a pass within two workers-lease terms.
4. Start the deployment.

The promoted node keeps what the deployment committed on it between the promotion and the
stop. The reconcile refuses when one of those writes is in the scope of an erasure it would
run again and was committed after that erasure completed: running the erasure again would
delete the write, which no writer asked for. The refusal names each such erasure. Then
restore Postgres to the restore point from a backup instead ([restoring one
store](#restoring-one-store)) and run the reconcile on that copy: what was written after the
point is lost, as after any restore. A grant, a group and a collection tree row are dated by
their `version`, an invitation by `created_at`, and a registry row by `updated_at`. A user
erasure's rewrite of a group or a grant takes one version above the row and keeps its date,
so it is not such a write. Nor is its rewrite of a registry row whose attribution opt-out
list names the user as the admin who added an entry: it takes one second above the row's
`updated_at`, never the clock, so the row counts for its owner's erasure only once such
rewrites, one second each, carry its `updated_at` to the second after that erasure
completed. An entry the same user added to such a list in a second after the erasure
completed is a write made after it: the erasure run again leaves that entry as it is, its
adder included. The reconcile counts no entry of a list: adding one writes the registry
row, which counts only when it is the user's personal collection or a collection that
names them as its owner. The count dates a memory revision by its oldest row in
`loom.memory_journal`, whichever partition holds it. A revision committed before the erasure
that the journal copied after it (a drop's carry-forward, a late delivery's among them)
keeps only that copy, dated then, once the partition of its commit hour has dropped, so it
counts, as does a copy migration 137 took of an older build's revision, its only row. Its
`payload->'audit'->>'ts'`, the time it was written, tells it apart: check the counted rows
before you restore. A write made before `loom authority migrate` moved its namespace, or a
revision migration 137 removed, has no row in the journal: the namespace's journal floor
holds the time of its newest version, so the reconcile treats those writes as ones the
journal dropped (below). The journal is the only dated record of a memory write, and its
partitions drop past the [horizon](#the-postgres-journal-and-a-clickhouse-restore). Once it
dropped a row of an erasure's scope dated after the erasure, of any namespace of the org for
a user's erasure, those writes cannot be counted: the refusal names the erasure with `writes
the journal dropped`. After a failover the deployment ran on for longer than the horizon,
expect to restore from a backup. A source worker approval keeps no write time, so the
reconcile sees one given on the promoted node only through the worker's enrolment that
followed it, and an erasure run again can delete every approval of its namespaces. Before
`--apply`, list on the promoted node the `loom.mcp_worker_approvals` rows (`org`,
`namespace`, `worker_id`) of the namespaces of each `namespace` or `namespace_list` erasure
the dry run names; after the reconcile, approve again those that should stay.

ClickHouse may hold rows of answered commits that Postgres lost. The reconcile removes none
of them, and an erasure still reaches them, since its ClickHouse deletes select by user or
by id. The deployment serves nothing from step 1 to step 4. With an asynchronous standby
(`LOOM_PG_DURABILITY=local`) every failover takes these steps.

## What is and is not recoverable

| Situation                                                | Recoverable?                     | How                                                                                                                                                                                                                                                                                             |
| -------------------------------------------------------- | -------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A memory tombstoned by `memory.delete` or `memory.clear` | no, while the refusal remains    | `memory.restore`, `namespace.restore` and a reimport of the value stay refused. A backup from before the delete restores the value ([below](#a-backup-from-before-a-delete))                                                                                                                    |
| A memory overwritten by a later version                  | yes                              | `memory.history` shows the versions; `namespace.rollback` reinstates one                                                                                                                                                                                                                        |
| An erasure, or an erased bench namespace                 | no, while the ledger row remains | the erasure deleted the stored content; the refusal blocks `memory.restore` and `namespace.restore`. A backup from before it is [below](#a-backup-from-before-a-delete)                                                                                                                         |
| A newer build's schema, after rolling back the image     | not needed                       | migrations are additive; the previous build reads the newer schema ([upgrades](./upgrades.md#rollback))                                                                                                                                                                                         |
| An earlier schema                                        | from a backup                    | there are no down-migrations; restore a backup taken before the upgrade                                                                                                                                                                                                                         |
| A single-node ClickHouse OSS server's disk               | from a backup                    | no replication and no point-in-time recovery: the node is durable only to its own disk                                                                                                                                                                                                          |
| Code index tables                                        | rebuildable                      | `loom code backfill` re-derives them from the git mirror ([code index operations](./code-index-operations.md#first-index))                                                                                                                                                                      |
| Document parse records and anchors                       | rebuildable                      | the `code_doc_anchors_reconcile` worker parses every document again whose record is missing or behind its text                                                                                                                                                                                  |
| Marks of document sections whose code changed            | from a backup                    | `loom.document_open_marks`, `document_marks` and `document_mark_events` record what code did while nobody looked and who handled it; a re-parse raises no mark, so nothing rebuilds them                                                                                                        |
| Vocabulary code refs and their confirmations             | from a backup                    | `loom.ontology_code_refs` holds each ref's baseline, its flag and the last confirmation, which no other table holds; the `ontology_code_refs_reconcile` worker writes a row again for a stored ref that has none, baselined at the indexed head, so a change made before the loss flags nothing |
| The documents a page was built from                      | from a backup                    | `loom.document_links` records each page's sources and the revisions it used, which no text holds; `document_link_targets` comes back with it                                                                                                                                                    |
| Rows removed by an opt-in retention TTL                  | no                               | TTL deletes are final; only a backup taken before them                                                                                                                                                                                                                                          |
| An org `org.delete` deleted, on a cell                   | no                               | the router keeps its name retired, and `loom reconcile` erases again the rows a restore brought back ([cells](../architecture/cells.md#restoring-a-cell))                                                                                                                                       |
| An org `org.delete` deleted, with no router              | from a backup                    | a restore from before the deletion rewinds the org's directory row with its rows; delete it again                                                                                                                                                                                               |

On a single self-managed OSS node, schedule `loom backup run` to a bucket or a disk off
the host ([native backups](#native-backups)). ClickHouse Cloud replicates and backs up the service itself, so
the portable dump there is for moving data, not for durability.

## A backup from before a delete

`memory.delete` and `memory.clear` write the refusal into the same store as the
tombstone. While that refusal is present, `memory.restore`, `namespace.restore`,
`memory.set`, `memory.bulk_set` and `memory.import` refuse the value. A backup taken
before the delete holds the value and holds no refusal for it, so restoring that store
brings the value back as of the backup.

Under the Postgres authority the refusal and the tombstone revision are in Postgres. A
ClickHouse restore leaves both in Postgres. `loom reconcile`
([restoring one store](#restoring-one-store)) publishes that tombstone into the restored
ClickHouse again. A Postgres restore to before the delete holds neither that revision
nor its refusal. `loom reconcile` runs again the erasures and redactions the other
store records, and a point deletion is not among them: issue the delete again.

On Loom Lite, issue the removal again in [step 4 of restoring Lite](#restoring-lite).

On a ClickHouse-only server with a governance journal store, `loom reconcile` makes the
journal's removals again ([replaying the governance journal](#replaying-the-governance-journal))
and lists those it cannot. Without one, issue deletes, refusals and erasures again by hand,
the same way as that step
([connected-account authority after a restore](#connected-account-authority-after-a-restore)).

An erasure's ledger row and its refusal sit in the stores the erasure wrote. Under the
Postgres authority `loom reconcile` runs again an erasure the other store records as
completed after the point, and after a Postgres restore copies its refusals back from
ClickHouse first. On a ClickHouse-only server and on Lite, a backup from before the erasure
brings the scope back until `erasure.request` is sent again with the same scope.

## Governance journal store

The [governance journal](../architecture/governance-journal.md#the-journal-store) is the
signed, append-only copy of every removal and governance change, which a restore reads to
take out again what a removal took out after the point. Its store has to survive what
ClickHouse loses, so it lives on the document bucket or in Postgres, never in ClickHouse.
`governance_journal_store` names it (`bucket`, `postgres`, or `''` for the bucket when
originals go to S3, else Postgres under the Postgres authority, else none), and
`governance_journal_failure_domain` declares where it runs: another zone or account for
the bucket, another cluster for Postgres. With an empty failure domain or one named
`clickhouse`, `ops.health` and `loom doctor` warn that the recovery target is not met, and
readiness passes. With no store (Loom Lite, or ClickHouse alone with originals outside S3),
they warn the same way, and readiness lists `governance_journal` as failing, not required,
which `ops.incidents` shows as a standing `warn` incident.

On the document bucket the journal writes beside the originals, under
`<LOOM_DOCUMENT_S3_PREFIX>-governance-journal/`: `seq/` holds the notes, 64 to an object,
`id/` one marker per record, `control/` one per genesis, coverage or key rotation note, and
`keys/data/` the month data keys. The bucket needs:

- object lock and versioning, which object lock needs. A new bucket takes both at
  creation (`--object-lock-enabled-for-bucket`, below). An existing bucket, such as one
  that already holds the originals, takes versioning first and then object lock
  ([upgrade step](upgrades.md#the-governance-journal-on-the-document-bucket));
- no default retention rule, which would lock document originals an erasure must delete.
  Each object under `seq/`, `id/` and `control/` is written once, create-if-absent, under a
  compliance-mode retention of `governance_journal_object_lock_days` (400 by default; at
  least the longest backup retention);
- a bucket policy that lets only the server's identity put or delete objects under the
  journal's prefix: `seq/`, `id/` and `control/`, whose lock a delete marker would hide,
  and `keys/`, where any other writer could replace or destroy a month's data key;
- the one-day noncurrent-version lifecycle on the document prefixes, with delete-marker
  replication on a replicated bucket ([above](#the-portable-dump));
- `keys/` outside the lock: a month's data key seals the person fields of that month's
  records, so destroying the key leaves the notes whole and their person fields unreadable.
  `loom secrets reseal` seals each key again under the current root, writing it only over
  the version it read, and deletes its earlier versions.

```bash
aws s3api create-bucket --bucket acme-loom-documents --object-lock-enabled-for-bucket
```

A bucket without object lock refuses each locked write, the journal's first record
included. Until it has object lock, `loom doctor` and `ops.health` fail the
`governance_journal` check, and `LoomGovernanceJournalFailing` fires once the oldest
outbox row is older than 60 seconds and keeps firing. The outbox keeps every row
meanwhile, and the drainer journals each one once the bucket takes its writes. A store
that cannot hold object lock, or does not refuse a second create-if-absent write, cannot
hold the journal: under the Postgres authority, set `governance_journal_store` to
`postgres`; with ClickHouse alone, move the originals to a bucket that can.

In Postgres the journal is `loom.governance_journal`, with its head and the month data keys
beside it. Triggers refuse every update, delete and truncate. An owner can disable them, so
give the journal table to a role the server does not run as, and grant the server's role
what it needs on it:

```sql
ALTER TABLE loom.governance_journal OWNER TO loom_journal_owner;
GRANT SELECT, INSERT ON loom.governance_journal TO loom_server;
```

The head and the month data keys stay the server role's. The chain ends at the journal
table's last row, so a head row moved off it fails verification, the drainer's passes and
the health check. A later migration that changes the journal table runs as its owner.
`loom doctor` warns while the server's role owns the table and fails while that role lacks a
privilege it needs on any of the three tables. A Postgres store covers restores of
ClickHouse only: a restore of that Postgres to an earlier point takes the journal back with
it, and replays none of it.

`loom doctor` prints a `governance_journal` line: the store, its genesis and coverage
start, the declared failure domain, then the store's setup (object lock with no default
retention, versioning and the create-if-absent refusal on a bucket; both triggers, the
journal table's owner and the server role's privileges in Postgres), once the store
answers. `FAIL` when the store is unreachable or misset, `WARN` when the recovery target is
not met. Its `document_bucket_lifecycle` line checks the lifecycle rule.

`loom reconcile` replays the journal after a restore
([below](#replaying-the-governance-journal)).

`loom governance-journal export --out DIR` verifies the chain from record 1, then writes
each note to `DIR/seq/<n>` and each audit key of the key history to `DIR/keys/<kid>.vkey`,
so a third party checks the journal offline with a standard signed-note verifier.

### Replaying the governance journal

`loom reconcile` makes again, before the first served read, the restrictive changes the
journal holds from each table group's replay start that this build can carry: a narrowed
governed field (a revoked service account, a lowered role, a removed member, a turned-off
flag, a shortened retention, a paused source), a person erasure's keep-out entry, an
erasure, a redaction and a `memory.clear`. It lists every other restrictive change for the
operator, and the recovery target is then not met. It runs with every server and worker
stopped, on a ClickHouse-only server too, where it first runs the connected-account and
crawl cleanup ([above](#connected-account-authority-after-a-restore)).

```bash
loom reconcile --restored clickhouse \
  --point governance=2026-03-01T10:00:00Z --point memory=2026-03-01T09:00:00Z \
  --point content=2026-03-01T08:00:00Z --report /secure/restore-report.json
```

`--point` takes the points `loom backup restore` printed, one per group, or one bare time for
every group. A group not named takes the earliest named point: a record made again over a
group that was not restored changes nothing, since that group holds it. A group's replay
start is its point less the write margin; an erasure, which reaches every group, starts at
the earliest. `--restored both` is refused: reconcile each store in turn,
`--restored postgres` then `--restored clickhouse`. Each run makes the journal's changes
again in its store, and the second republishes into ClickHouse the Postgres heads the
first made them again in.

Before anything is applied the reconcile:

1. verifies the key history whole, then each note from the last one appended an hour before
   the earliest replay start through the head, and opens every restrictive record after it
   and every widening record from the governance tables' replay start. On the bucket an
   object of that range with a second version or a delete marker fails it too
   (`overwritten`), whatever its current version says. A note that does not verify, or a
   record whose month data key was destroyed, stops the run (exit 4) and names the record
   and the fault, with the bucket object or the head row that shows a fault of the store. A
   store that cannot be read, or a record it opens of a kind this build does not know,
   restrictive or widening, stops it (exit 2). When the genesis records a coverage start
   after the earliest replay start and names the store the deployment journalled to
   before, that store's chain is verified and opened the same way first
   ([below](#journal-coverage-and-the-last-restore)). A journal whose coverage starts after
   the earliest replay start, or that holds no genesis, leaves the recovery target not
   met: a change made in between is in no record;
2. reads the outbox, whether or not its store was restored, for the records the journal
   does not hold: in a restored outbox, a change committed before the point that the
   drainer had not appended yet; in one that was not, a change it had not appended when the
   workers stopped. It takes each record once, from its first row: a ClickHouse outbox
   keeps a row for each attempt at a record whose id every attempt shares, such as an
   erasure's record written again or a checkpoint handed again. A record the run read from
   the store the journal followed is read from there alone, and neither appended nor counted
   again. A row of a kind this build does not know, restrictive or widening,
   stops the run before any is appended (exit 2). With `--apply` it appends them under the
   drainer's lease and verifies them; with `--journal-read-only`, as a restore drill runs,
   it appends nothing, and no step of the run leaves an outbox row, its
   `restore.reconciled` record and the erasures and redactions it runs again included.
   Either way it makes them again from the outbox rows. A journal store that fails during
   the append stops the run (exit 2) and may have taken some of the rows: the next run
   reads those back as journal records.

It then takes each selected record, every governed write before any removal, so holds and
revocations are in force first, each in journal order:

- a governed write's record writes a new version of each row it names, carrying the
  record's values, only over a restored row written before the record and not holding
  them already. A row written at or after the record holds a later change, which may be a
  reversal, and is left as it is. The pages of one change, and later records of the same
  row, are planned over the version the run planned before, so they land as one row. A
  ClickHouse row takes the version as an insert; under the Postgres authority after a
  Postgres restore, a head with the ClickHouse table's key and a version column (grants,
  namespaces, collections, sources, code repositories, retention, runtime overrides) takes
  the changed columns as an update guarded by the version, and the namespaces' and code
  repositories' mirrors are rebuilt from their heads after;
- `erasure.request` runs the erasure again in the restored store, under the requester,
  times and mirror mark of its `erasure.receipt`, the record the saga writes once every
  step ran. An erasure with no receipt did not complete: the run leaves it to the
  recovery worker, which runs its saga again once the workers start, under the requester
  and urgency its `erasure.request` names, but for one the reconcile prints for a new
  request after a ClickHouse restore, whose record it skips. Without the Postgres
  authority a speaker erasure finds the decisions that quote the person again from the
  preview record its saga erases by, since the restore took back the items its saga
  recorded, and its residue census follows, as does every erasure's, counted as the
  erasure's own census counts it and bounded at the second the erasure was recorded in:
  what the person wrote after asking is theirs. Under the Postgres authority one store was
  restored, and a census would count the person's later writes in the other. The evidence
  records (a checkpoint, a pack's manifest, a receipt, a restore) change nothing and are
  never made again;
- `memory.redact` redacts the version again, and `memory.clear` tombstones the scope's rows
  whose version was stamped by the time the clear recorded, to the microsecond, so a row
  written later in the same second stays; it weighs each lock at that second: a row a lock
  kept from the clear stays once the lock has lapsed;
- under the Postgres authority after a ClickHouse restore, a removal whose ClickHouse rows
  are all projections the reconcile writes again from their Postgres heads (memory rows
  with their search documents and vectors: a blacklist sweep) is carried by that
  republication, and a governed row Postgres holds is left to Postgres.

The run lists for the operator (`re-issue`):

- every other removal: a memory delete or a version delete (which retire a procedure's run
  ledger too), a document deletion or move (which take its datasets), a held value's or an
  opted-out person's purge, a source removal or retirement and the rest. Each retires what
  was derived from the removed rows through its own path, and this build has no replay of
  it;
- every erasure of an org with a legal hold that the run did not make again: each one
  that completed after the hold, by its receipt or by the erasure ledger under the
  Postgres authority, and each one the journal records with no receipt, which may have
  been running when the hold was placed. The restored store lacks the hold, and an
  erasure keeps the documents a hold names only through the holds it reads. Place the hold
  again, then make each of those erasures again. A hold covers documents alone, so a
  redaction or a clear runs;
- a row a record names by its key alone, which it cannot create again: a hold placed, a
  token or subject revocation, an exclusion rule added. Their records carry the key, not
  the row's columns;
- a Postgres head keyed apart from its record, or holding no version column to guard an
  update by, each written by its own path alone: a token revocation, a SCIM user, a
  machine identity, a principal group; a service account, an SSO link, an org admin, an
  invitation;
- without the Postgres authority, a redaction of a version that is the restored live head
  again, since the write that replaced it was lost: a redaction refuses a live head, and no
  other store holds it redacted. Rewrite or delete the key, then redact the version again;
- a `memory.clear` whose scope holds a
  [protected memory](../features/memory/conflicts-and-refusal.md#protected-memories): the
  run tombstones the rest and leaves it, since the record does not say whether a person
  cleared. If a person did, they clear again;
- a value the record holds by its digest, a row it deleted whole, and a lowered runtime
  override the restored store lacks or holds cleared: no override is the default, wider
  than the limit;
- without the Postgres authority, a speaker erasure whose preview record the restore took
  back too (the preview was made after the point), or that is past the age a saga copies
  it at: its saga erases the documents that record lists, and would stop at its first
  step. Preview the person again and erase again.

A dry run lists each record with what an apply would do, reading the legal holds the apply
writes back before its replay as restored. A record listed `re-issue`, a journal held in the
Postgres that was restored, a journal that does not cover the replay start, or no journal
store at all leave the recovery target not met: the run prints
[the re-issue checklist](#the-re-issue-checklist) and exits 3 when nothing else failed. A
run that ends with exit 1, 2 or 4 leaves it not met too, and its report says why.

| Exit | Meaning                                                                                                                                                                                                                                                  |
| ---- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 0    | every selected record was made again, held or skipped, and every step passed                                                                                                                                                                             |
| 1    | a step or a record failed, or a census found rows in scope; run it again                                                                                                                                                                                 |
| 2    | refused before applying anything: an argument, a refusal above, an unreadable store, or a record of a kind this build does not know; a journal store that fails during the drain's append may have taken some outbox rows, which the next run reads back |
| 3    | the run passed and the recovery target is not met: follow the checklist before serving                                                                                                                                                                   |
| 4    | the journal does not verify, or a record's month data key was destroyed; no record was replayed                                                                                                                                                          |

### The restore report

`--report FILE` writes the report as JSON to `FILE` and as text to `FILE.txt`, each a new
file readable by its owner alone; the reconcile refuses, before it connects, when either
exists or the directory is missing or not writable. Without it the text prints at the end.
It holds each group's point and replay start, the journal's coverage start and last record,
the range verified (and that of the store the journal followed, when the run read it), the
outbox records the journal lacked, one per record id, and whether they were appended
(`appended`; `append interrupted` when the journal store failed during the append, which
may have left some of them in the journal; `to append` in a dry run; or `not appended` with
`--journal-read-only` or a journal with no genesis yet), how many evidence records of each
kind it read (`evidence`), every restrictive record selected with its status (`would
apply`, `applied`, `held`, `skipped`, `re-issue` or `failed`) and why, every widening change
the restored store lacks with its audit event ([below](#widening-changes-after-a-restore)),
each window in which a change may be in no record, each census, the document vector indexes
asked to be built again, the step times, and whether the recovery target is met. An
erasure's line names its scope type, `discover` beside it when the run finds a speaker
erasure's decisions again. It names ids, kinds, orgs and namespaces, never a value. Below
the journal's last record it says that a change committed after that record is not in the
journal: if the journal store was unreachable before the failure, make those changes again
from the checklist.

### The re-issue checklist

With no journal store, or for what the run could not make again:

1. Keep every server and worker stopped.
2. Make again each change the report lists `re-issue`. When a change after the earliest
   replay start may be in no record (no journal store, a journal held in the Postgres that
   was restored, or one with no genesis or whose coverage starts after the replay start),
   make again every deletion, erasure and revocation made since then that the last audit
   export records.
3. If an audit-key rotation is recorded after the replay start (the last exported evidence
   pack or the operator's record), run `loom secrets rotate --audit-key` before serving.
4. Run `loom erasure-re-verify` for each erasure made again, then serve.

### Journal coverage and the last restore

A window in which a change may be in no record is in the report's `uncovered` list, each
with its start, end and step: before the journal's coverage start, while no journal store
was configured or the journal was the restored Postgres one, and for a governed field that
joined the journal after the replay start of the groups holding its table (the earlier one
for a moved table), until every replica ran the build that journals it. Each leaves the recovery target not met.

A journal store configured in place of another (`LOOM_GOVERNANCE_JOURNAL_STORE`, or the
document bucket moved to S3) starts a journal of its own. Its genesis names the store the
deployment journalled to before, when this deployment can still open it and it holds a
journal, with that journal's last record and its hash; while that store does not answer,
the drainer appends no genesis and the outbox keeps every row. A restore to a point before
the change opens that store read-only and verifies its chain from its own anchor through
the record the genesis names: a store that does not answer stops the run (exit 2), and a
chain that ends before that record or holds another one there stops it (exit 4, the
report's `previous_chain`). Its records are made again or listed before the journal's own
(source `previous journal`), a record the drainer appended again to the new store after
the change is taken once, and the journal's coverage starts at that store's genesis
(`journal.previous_store` names it). When that store is the restored Postgres, which took
its journal back too, the window before the change of store is not covered.

An applied run records its outcome as the last restore of the store it reconciled, one row
for each store, so the run for one store of a restore of both keeps the other's outcome.
`/v1/health/ready` lists the `restore_recovery_target` check, and `loom doctor` prints a
`last_restore` line. Both warn while the last restore of either store missed its recovery
target and no governance backup completed after it, naming the store, the restore's time
and its first reason. The check is reported and never makes a replica unready.

### Widening changes after a restore

A restore never makes a widening change again: a grant, a released hold, a raised quota, a
consent, a lifted revocation. Whether it should still hold is a decision for the people who
own it. After the restrictive records, `loom reconcile` lists each widening change the
journal holds from the governance tables' replay start that the restored store lacks, and
writes one `governance.restore_not_reapplied` audit event for each row of it (with
`--apply`; a dry run says `would write`).

- The check reads the restored rows once the outbox is drained, before any step of the run
  writes to the restored store, so a version the source cleanup or the replay writes never
  reads as holding a widening of the same row. A legal hold the run writes back from the
  Postgres record is read as the restored row, in an apply and a dry run alike: it holds
  what the record holds, a release made after the point among it. A row drawn after the
  change was recorded holds it, or a later change of the row, when the restored copy could
  hold that version: drawn before the group's point plus the write margin, and before each
  restrictive record of the row whose replay may version the row after the change. The
  replay versions a row at its record's commit time rounded up to the second, or a second
  past the version it wrote for the record before. Any other row holds the change when it
  holds its values: an older row, one drawn at the same time, and one drawn later, such as a
  row an earlier run of the same restore wrote. So a second run lists every change the first
  listed, and may list one more, as superseded: a change the first run found held in a row
  drawn before a later restriction of the same field, once the replay wrote that restriction
  over it. The outbox is never asked: a backup copies its tables one after another, so a
  restored outbox row says nothing about the table the change was made in.
- The event is filed where the change's own record was: its namespace, its org (namespace
  `-`) or the deployment (`-`, `-`). `audit.list` shows a namespace's event to that
  namespace's readers and an org's event to the org's admins and to platform admins. A
  deployment's event (a revocation lifted, a rate limit, budget or setting raised) is read
  by a platform admin whose token spans orgs (`*`), naming org `-`; a token of one org that
  names `-` reads its own org. The report of each run of the restore lists every event for
  the operator who ran it. A change filed on a namespace the restore lacks is filed on its
  org instead, with `namespace_missing` true, no key in `ids` and an empty `change_id` (a
  request id may name the namespace): that namespace's readers went with it, and the org's
  admins may not read the namespace or what it holds. The report names the namespace, the
  key and the change for the operator. A sign-in link's event is filed on its org and names
  its account's namespace, as the link's own `auth.sso_linked` event does.
- Its subject names ids: the row's key without the org and namespace it is filed on, the
  record, the request id the change was made under (`change_id`), the parent a collection
  was moved under, which the collection's readers saw as its parent once it was moved, and
  the set members the change added or removed to widen access, never a value. Members are
  named only where every reader of the org sees them: a directory group's members, a
  directory user's subjects and a service account's roles. A list of them longer than 300
  characters names its first members and counts the rest. Any other set's members are
  counted (`2 removed`): a bot's, service account's or consent's namespaces, a bot's
  audience groups and companion writer, a consent's audiences, a grant's field classes, a
  hold's targets, a repository's audience grants, a repository group's members, a source
  group's members, a namespace's released aliases, its default label and the bots it works
  for, a bot's keys, return URIs and label mappings, a source's label mappings and a
  keep-out entry's document digests. The report names every member an event counts under
  `members` for the operator to put back, except keys, URIs, label mappings and document
  digests, which are values. It names the change in plain words (`label`), the dashboard
  control that makes it again (`control`, `—` where none does) and how (`redo`). Audit log
  → Events prints it as "Not re-applied after a restore", with how to redo it. A change
  whose restored row cannot be read by its key (a Postgres head keyed apart from its
  record) has `checked` false, and both say "not checked: confirm before redoing": the
  restored store may hold it.
- A change is one write: its records share the write's id (`write_id` in each body). The
  widening part of a change that also restricted is `widening part`: a bot whose ceiling
  lost one namespace and gained another has its loss made again and its gain listed, and a
  collection moved to a parent some subjects reach less and others more is detached, with
  its attach under the new parent listed. A change that releases an earlier restriction of
  the same row and field names it in `reverses`. A change a later restriction of the same
  row and field overrides names it in `superseded_by`, and the report marks it
  `do not redo`.
- A change the deployment's configuration made, such as a repository's audience grants an
  operator entry sets, is journalled with the configuration generation that made it. It
  gets no event: the configuration writes it again at the next start, while
  `LOOM_CONFIG_GENERATION` is above the generation of the restored row, and the report lists
  it under `configuration` as re-applied from configuration, with that generation.
- Directory group members added and directory users added or reactivated are counted per
  org in the report's `scim`: a full re-provisioning from the identity provider makes them
  again.
- A second run of the same restore (the same store and points) finds the events the first
  one wrote and writes none again (`already written`). A restore that also restored the
  audit log lost them, and writes them again. A failed event, and a listing that a failed
  read or a fault stopped, fail the run (exit 1): run it again.

Redo each change through the control named, which shows its own preview before anything is
applied. [The governance journal reference](../reference/governance-journal.md#widening-changes-and-their-redo)
lists every kind of widening change with its control and redo.

## The Postgres journal and a ClickHouse restore

Under the Postgres authority, the journal (`loom.memory_journal`) holds each revision for
at least the horizon below after its commit, and every revision that still owes ClickHouse
a delivery
([the journal](../architecture/storage-authority.md#the-journal-and-the-vector-stage)).
A delivery more than 15 minutes after its commit, after a ClickHouse outage for one, stamps
its revision's journal row, and the partition worker carries a stamped row forward while the
stamp is within the horizon, so the horizon of that revision counts from its delivery.
After a ClickHouse restore, the versions committed since the backup are in the journal
and not in the restored `memory_versions`, and `loom reconcile` publishes them again from
the journal. The journal's partition worker stops with the deployment at step 1 of
[restoring one store](#restoring-one-store), so choose a backup that started less than the
horizon minus 60 minutes before that stop. Older history is in ClickHouse alone.

Knowledge documents follow the same horizon. A document head holds no text, so Postgres
keeps a published version's text, sealed, in `loom.knowledge_published` for the horizon
after its publication
([published copies](../architecture/storage-authority.md#published-copies)), dropped by the
knowledge retention worker's partition pass. After a ClickHouse restore `loom reconcile`
publishes again each head committed since the point, or that the restored ClickHouse holds
at an older version, from the delivery still held for its version or from its version's
copy. A head with neither was published before the horizon. One the restored ClickHouse
holds at its version or a newer one keeps that row; for the others neither store holds the
text, and the dry run counts them, deleted and live. Once the erasures ran, a deleted one is
published again without text, so the document stays deleted and `knowledge.restore` answers
`not_restorable` for it; a live one moves onto the row the restored ClickHouse holds of its
source, or is dropped where it holds none, the run counting the two apart, and prints it
with its writer (`to write again: ...`): ingest the file again, or sync its source in full.
After a Postgres restore, `loom reconcile --restored postgres` moves each head ClickHouse
holds a newer row of onto that row, whether or not a delivery is still owed for it, read in
one scan of the rows written since the point (`documents_ahead`).

**The horizon.** Set `LOOM_CH_BACKUP_INTERVAL_MINUTES` to how often a ClickHouse backup
starts. The journal keeps a revision for the horizon after its commit, or after its
delivery when that came more than 15 minutes later. The horizon is
`LOOM_PG_PAYLOAD_RESTORE_HORIZON_MINUTES`:

- At 0 (the default), it is twice the interval plus 60. A restore can then fall back one
  backup when the newest one failed, if the one before started on schedule.
- It is never under the interval plus 60, nor under the insert bound plus 60. A value set
  lower is raised to the larger of the two.
- A value from the interval plus 60 to just under twice the interval plus 60 covers the
  newest backup only, if it started on schedule.

Both settings are LIVE. A change takes effect at the partition worker's first pass after the
process re-reads the overrides (every `LOOM_RUNTIME_OVERRIDES_REFRESH_SECONDS`). A
ClickHouse that keeps only its newest backup (ClickHouse Cloud's default) has no backup left
to restore from when that one fails.

**Why the margin.** The 60 minutes cover what the horizon and a backup's start time do not
show:

- up to 15 minutes from a revision's commit to its delivery, since a delivery within 15
  minutes leaves no stamp;
- the replica a backup reads lagging the replica that took the insert;
- clock skew between Postgres and the backup host.

A backup that started less than the horizon minus 60 minutes before the deployment stopped
holds every revision the journal no longer holds while lag and skew together stay under 45
minutes. A backup that started late shows it in its own start time: at the smallest horizon
the newest backup passes when it started on schedule, and a late one may not. If the horizon
was lowered, use the smallest horizon that was in force at any time in the last horizon.
`BACKUP ... ON CLUSTER` takes every shard at once. With a per-node tool, count a backup's
start as its earliest node's start.

When the deployment starts again at step 5 of [restoring one store](#restoring-one-store),
check `LOOM_CH_BACKUP_INTERVAL_MINUTES` and `LOOM_PG_PAYLOAD_RESTORE_HORIZON_MINUTES`
against the backup schedule: the restore brought back their overrides from the backup's
time, so re-apply any changed since. A restore from an older backup loses the versions
committed between the backup and the oldest revision the journal still holds.

## The rollback colour

In a [zero-downtime pair](./deployment.md#zero-downtime-pair), `redeploy.sh` stops the
previous colour's containers (`loom-<colour>`, `loom-<colour>-workers`) instead of
removing them, and tags the previous image `loom:prev`. `./redeploy.sh --rollback`
starts them, health-checks them and swaps the proxy back. If the previous colour's
container is gone, the rollback refuses ("the previous build is gone"); redeploy a
known-good commit instead.

> **Warning.** Never run `docker container prune` or `docker system prune` on a host
> that runs the pair: it removes the stopped rollback colour. Free disk with
> `docker builder prune` and `docker image prune`. Never name a throwaway container
> `loom-blue` or `loom-green`: removing it by name removes a colour.

After a rollback, the rolled-forward colour's web container keeps running until you stop
it (`docker stop -t 75 loom-<colour>`, as the rollback prints). Its workers container was
already stopped before the swap, so the workers lease is with the rolled-back colour; only
when that colour has no workers container does the rolled-forward one keep running them.

## Moving a deployment

To move a deployment onto other stores (a self-managed ClickHouse onto ClickHouse Cloud,
ClickHouse onto ClickHouse and Postgres, or both stores onto managed services), run
`loom deployment move`; Loom Lite moves onto a server with `clickhouse-loom-lite --move`
(`loom lite --move` with the `loom` CLI). Each copies and verifies every row
([moving a deployment to other stores](deployment-moves.md)). The rest of this section is
what a deployment needs beside its stores.

A new Loom process pointed at the same ClickHouse (and Postgres, under
`LOOM_STORAGE_AUTHORITY=postgres`), or at a moved or restored one, gets back every
feature. To land some orgs in another deployment that keeps serving its own, see
[moving orgs into another deployment](consolidation.md). Under the Postgres authority,
stop the source before copying either store; restoring one store from a backup taken at
another time is a [one-store restore](#restoring-one-store). Carry these:

- ClickHouse: the same service, a copy with its Keeper state, or a `dev/backup_loom.py`
  dump restored into a ClickHouse that `loom migrate` prepared;
- Postgres, under `LOOM_STORAGE_AUTHORITY=postgres`: the same service, or a copy;
- the env config (`.env` or the container environment);
- `LOOM_JWT_SECRET`. Without it no token signed as kid `default` verifies;
- the sealing root. Without it the stored credentials and signing keys do not open;
- while any catalog row names an object in it, `LOOM_DOCUMENT_S3_BUCKET` under the same
  name and prefix: the same bucket reached from the new host, or a bucket of that name on
  another endpoint (`LOOM_DOCUMENT_S3_ENDPOINT_URL` is not part of a row's location).
  Every row names its bucket, and Loom has no tool to rewrite it: a copy under another
  name leaves every download and erasure pointed at the old one.

Everything else comes back from the stores: from ClickHouse, document originals stored in
it and runtime overrides; revocations, sessions' refresh grants, bots, the supervisor lease,
signing keys, sign-in attempt counts and graph-walk invalidation marks from ClickHouse, or
from Postgres under the Postgres authority. Git mirrors re-clone from their recorded
remotes on the next ingest pass, or on the first history read on the new host.

Bounded exceptions:

- The events stream (budget violations) is drained on `SIGTERM`. A `SIGKILL` or OOM loses
  at most one flush interval of that telemetry, never audit or memory rows.
- Provider reconfiguration waits on a process until guarded retirement or exact
  physical-death proof with settled queries. On its trusted host, run
  `loom participant retire --participant <id>`. Pod deletion and heartbeat expiry
  are insufficient. If its identity is unknown, keep the row until the
  [physically quiescent lifecycle recovery](../architecture/cells.md#participant-lifecycle-baseline).
- Rate-limit bucket fill is per host. It refills in seconds, so a new host starts with
  full buckets.

## Loom Lite

Loom Lite keeps everything in one data directory (`--path`, else `LOOM_CHDB_PATH`, else
`~/.loom/lite`): the engine's tables with its Keeper's log and snapshots, the document
originals while `LOOM_DOCUMENT_OBJECT_STORE` keeps its default, and `loom.key`, the root
secret that signs Lite's tokens and, with auth off, seals the provider keys saved in the
dashboard. A backup is a copy of the whole directory taken with Lite stopped: the tables
alone lose the Keeper's rows, and a directory without its key opens none of the saved keys.

The settings Lite starts with belong to the backup when they live outside the directory:
the settings file it reads (`<dir>/loom.env`, or the file `LOOM_ENV_FILE` names in its
place) and the `LOOM_*` variables of the shell or application that starts it. A set
`LOOM_JWT_SECRET` is the root secret, and Lite then writes no `loom.key`; a set
`LOOM_SEALING_SECRET` seals the keys in its place. A restore needs the embedding model and
width of the stored vectors, the document store that holds the originals and the root
that sealed the keys. With `LOOM_DOCUMENT_OBJECT_STORE=s3`, the bucket belongs to the
backup as on a server. The local embedding model in `~/.loom/models` does not: a start
fetches it again.

### Backing up Lite

1. Press Ctrl-C in the terminal that runs `loom lite`. If an application started Lite
   with `loom.lite.start`, send SIGTERM to the `pid` in `<dir>/lite.json` on Linux or
   macOS. On Windows create an empty `lite.stop` beside `lite.json`. For the default
   directory, run `New-Item -ItemType File "$HOME/.loom/lite/lite.stop"` in PowerShell.
   Wait for `lite.json` to disappear. Lite removes it after the server and extractor exit.
2. Check that no process holds the directory. On Linux and macOS, `lsof +D ~/.loom/lite`
   prints nothing. On Windows search for the directory path under Associated Handles
   in the CPU tab of Resource Monitor. The
   engine keeps its files open while it runs, so this also finds a server still
   starting, which has no `lite.json` yet, and one that a killed `loom lite` left
   running. Stop any process it lists and check again. `loom lite --path <dir>` is not
   that check: it waits for a start in progress, and on a free directory it starts Lite,
   which writes to it.
3. Copy the whole directory and its settings to private storage off the machine.
   Preserve links to the table directories under `store/`. On Linux and macOS use

   ```bash
   cp -a ~/.loom/lite ~/loom-lite-backup-$(date +%F)
   ```

   On Windows, prepare an empty destination that only your account, administrators
   and the system can access. Copy the links themselves with
   [Robocopy](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/robocopy).
   In PowerShell, with `$backup` set to that directory, run

   ```powershell
   robocopy "$HOME/.loom/lite" $backup /E /SL /SJ /R:1 /W:1
   if ($LASTEXITCODE -ne 1) { throw "Check the backup before using it" }
   ```

   `lite.json`, `lite.lock`, the logs and `tmp/` may come along: a start ignores a
   `lite.json` that names no running server and empties `tmp/`. `var/code_repos` is a
   cache of the remotes the tables record, as on a server, and may be left out.

A directory copy is Lite's whole-state backup; the ClickHouse methods
[above](#choosing-a-backup) need a server. `namespace.snapshot` copies one namespace
through the API, `clickhouse-loom-lite --move` (`loom lite --move` with the `loom` CLI),
run with Lite stopped, moves the whole of it onto a ClickHouse server
([moving a deployment](deployment-moves.md)), and `clickhouse-loom-lite --export` writes
its orgs into a bundle that another Loom Lite merges in ([moving orgs](consolidation.md)).

### Restoring Lite

A copy holds the state of its time. Restored, it brings back what was deleted, erased,
refused or revoked after it was taken, and the connections and crawl sources an owner
removed since. The restore ends both before any client reaches it:

1. While the current directory still starts, record what to issue again. For each org it
   holds (the sign-up org, `LOOM_SELF_SIGNUP_ORG`, `dev` by default, and any org an
   import brought in), list its namespaces (`namespace.list`, every page) and read in
   each the refusals (`blacklist.list`) and the grants (`grants.list`, every page); then
   read the org's erasures (`erasure.list`) and its audit since the backup (`audit.list`
   with `since`, every page). Read as the caller that sees the whole org: with sign-in
   off, any caller; with it on, an org admin of the org signed in itself, or with a namespace claim of `*`. Another
   member sees only its own namespaces. A restricted namespace is listed to an org
   admin only when the token names it and its subject holds a direct grant there, so a
   token whose claim is `*` lists none: its own admin reads it by name. The audit names
   the memories and documents an op removed, but it keeps a refusal's pattern and an
   erasure's scope value only as digests, and its rows are written best effort, so the
   values come from the current state and from the writer's own record of what it
   removed; the audit is a cross-check. When the current directory is lost, the writer's
   record is all there is.
2. Stop Lite and check that no process holds the directory, as for a backup. With sign-in
   on, record the token revocations, the signing keys and the bots too:
   `loom revoke-token --list --json` prints every unexpired revocation,
   `loom signing-key list` every key with its `retired_at` and `loom bot list` every bot,
   active or disabled, run on the directory with the settings file Lite reads (a
   `LOOM_ENV_FILE` you set in place of `loom.env`) and the sealing root Lite is given,
   `LOOM_SEALING_SECRET` or a key manager's `LOOM_SEALING_KMS_KEY` with its
   `LOOM_SEALING_KMS_COMMAND`, in that file or Lite's environment. Each first opens the
   model settings saved in the dashboard, and stops when they do not open. None needs the
   signing root. The `loom` command comes with Lite, and uvx runs it as
   `uvx --python 3.13 --from clickhouse-loom-lite loom`. A root Lite's environment gives
   takes precedence over the file's, so export it in this shell as that environment sets
   it. For a `LOOM_SEALING_SECRET`, run this line alone first and type the value;
   `read -s` keeps it off the screen and out of the shell's history:

   ```bash
   read -rs LOOM_SEALING_SECRET && export LOOM_SEALING_SECRET
   ```

   Then:

   ```bash
   export LOOM_STORAGE=chdb LOOM_CHDB_PATH=~/.loom/lite LOOM_ENV_FILE=~/.loom/lite/loom.env
   loom revoke-token --list --json
   loom signing-key list
   loom bot list
   ```

   Move the directory aside. On Linux and macOS, copy the backup to its path with
   `cp -a`. On Windows create a private destination with access limited to your account,
   administrators and the system. Use the same Robocopy command with the backup as
   the source and the empty directory as the destination. Include the key and
   coordination directory. Put the settings back.

3. With Lite still stopped, run the restore cleanup, then the same with `--apply`. The
   `loom lite` command takes the same flags:

   ```bash
   clickhouse-loom-lite --path ~/.loom/lite --restore-cleanup
   clickhouse-loom-lite --path ~/.loom/lite --restore-cleanup --apply
   ```

   It migrates the copy to this release first, dry run included, as a start would, then runs
   [the ClickHouse-only cleanup](#connected-account-authority-after-a-restore) under
   Lite's settings and `loom.key`: the connections and crawl sources that came back stop
   working, and their owners connect and register them again. It refuses while another
   `loom lite` holds the directory, and on a directory with no `loom.key` when no
   `LOOM_JWT_SECRET` is set. Just after a stop it refuses while a worker's last pass is
   within two lease terms (a minute by default): run it again. A directory whose worker
   sources are all assigned to a worker subject is cleaned up, and those sources are left
   as restored. A directory with a source worker row that names an owner is refused and
   no rerun clears it, as on a server, so this procedure cannot restore it. A copy taken
   while a model change was pending refuses the migration
   on a later release: restore it with the release it was taken on, settle the change in
   Admin › Models, then upgrade. A Lite that turned mirrored sources on follows the [mirror restore
   procedure](../architecture/document-sources.md#rolling-upgrades) before serving.

   Then, with sign-in on, issue again under the same settings each revocation step 2
   recorded whose `revoked_at` is later than the backup (the list also holds the rows
   the copy has), each by its `kind` ([revoke and
   rotate](../guides/tokens-and-grants.md#revoke-and-rotate)):

   - `revocation`: `loom revoke-token` with its jti, or its subject and `--org` its `org`
     (a subject's row that names no org, which holds in every org, with `--jti` and its
     subject, which writes the same row), its `issued_before` when it has one, and its
     `expires_at` unless that reads 2105-12-31, the date of a revocation for good, which
     takes no `--expires-at`.
   - `cutoff`: written by a bot disable or replace, an SSO adopt, or an admin revoke up to
     an instant, as its `reason` says. Never issue it with `loom revoke-token`, which writes
     the subject's own row and would replace it. The copy holds each bot as it was at the
     backup: compare its `loom bot list` with the one step 2 recorded. For a `sa:<name>` row
     with reason `bot disabled`, run `loom bot disable --name <name>` when the copy holds
     that bot; a bot it does not hold needs no disable. With reason `bot replaced`, run
     again, from your own record, the exact `loom bot create` command that last saved the
     bot, with `--replace` added when it had none, every flag included, and
     `--public-key <its public key PEM file>` in place of `--generate-key`
     (`openssl pkey -in <its private key> -pubout` prints that key). A flag left out takes
     its default, and without the replace the key or trust it replaced proves again. Each
     writes its own cutoff. A bot active in the recorded list that the copy does not hold
     was created after the backup: register it again the same way, with the last command
     that created or replaced it. A platform admin sends every other cutoff again in the
     next step.
   - `scim`: a SCIM deactivation. The identity provider's SCIM connection points at the live
     URL, so until the copy serves there it holds the user active. A platform admin ends the
     user's tokens in the next step; once the copy serves on its URL, an admin pushes that
     user from the identity provider again, or reactivates and then deactivates the user
     there, so the provider sends the deactivation again and the copy holds the `scim` row.
   - `org_admin`: an org admin removal, issued again in the next step.

   Then, for each key the copy holds whose `retired_at` is later than the backup,
   `default` included, run `loom signing-key retire <kid>`, or every token it signed
   verifies again. Besides step 2's settings it needs the signing root. Lite's environment
   takes precedence over the settings file: pass the `LOOM_JWT_SECRET` it gives. When it
   gives none, the file's applies, and when neither sets one, pass
   `LOOM_JWT_SECRET="$(cat ~/.loom/lite/loom.key)"`. A retire that would leave the copy
   no key to sign with is refused: `loom signing-key rotate` first, and retire once the
   new key signs (after `--activate-in`, five minutes by default). A key rotated in after
   the backup is not in the copy: the tokens it signed stop verifying, and their holders
   get new ones.

4. Start the copy with its workers off, on a port no client is configured for, and issue
   again every delete, erasure, refusal and grant revocation recorded in step 1: the same
   delete, an `erasure.request` with the same scope, a `blacklist.add` with the same
   pattern, a `grants.revoke`. A platform admin [every org
   admits](sso.md#deprovisioning-without-scim), a handle in `LOOM_PLATFORM_ADMINS` or a
   token from `loom mint-token --platform-admin` ([platform
   admins](sso.md#platform-admins)), sends each other `cutoff` row of step 2 again with
   `POST /v1/admin/revoke_subject`, its subject, `org` the row's `org` (for a row that
   names none, each org the subject signs in to), and `issued_before` six seconds before
   the recorded one: the route adds six seconds for clock skew, so this writes the recorded
   cutoff beside the subject's own row. For each `scim` row it sends the same route with
   its subject, `org` each org the user signs in to, and `issued_before` set to now, which
   ends every token the user holds on a cutoff that a later SCIM reactivation does not
   lift. For each `org_admin` row it reads the org's
   `version` with `org.get`, then calls `org.update` with that `version` and the same
   `remove_org_admin`.

   ```bash
   LOOM_BACKGROUND_WORKERS=off clickhouse-loom-lite --path ~/.loom/lite --port 7799
   ```

   With the workers off, none acts on a restored row before its removal is issued again
   (a scheduled copy rule would copy a memory deleted after the backup); an erasure runs
   within its request. Keep stopped any application that starts Lite with
   `loom.lite.start` on this directory: it returns the server `lite.json` names,
   whatever its port. Run the release that wrote the backup or a newer one, which
   migrates the copy; with no down-migrations, the directory keeps the newer schema. The
   refusal and erasure rows of the [table above](#what-is-and-is-not-recoverable) hold
   for a restored copy only once its removals are issued again.

5. Stop it as for a backup, and start Lite as usual.

Loom never reaches a copy outside its directory: an erasure's
[receipt](../features/memory/retention-and-erasure.md#the-receipt) does not cover
backups, so a copy keeps what was later erased until it is deleted.

## Related

- [Upgrades](./upgrades.md): the rollback procedure and the additive-migration rule
- [Maintenance](./maintenance.md#erasure): erasure sagas and their recovery
- [History and provenance](../features/memory/history-and-provenance.md): what
  `memory.history` returns
- [Failure and recovery](../architecture/failure-and-recovery.md): how the system
  behaves when a component fails
