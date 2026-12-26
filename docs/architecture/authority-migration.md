# Moving a deployment's memory authority to Postgres

`loom authority migrate` moves a deployment from the ClickHouse memory authority to
the Postgres memory authority ([storage authority](storage-authority.md)). A deployment
picks its authority at first boot. Without this command, a ClickHouse deployment that
holds memory can never become a Postgres one.

The mover copies with the source's writes stopped. Online pre-copy passes beforehand keep
that window short. There is no online fence, no dual write and no arbiter state machine.
Every state is either "ClickHouse is the authority" or "Postgres is the authority". The
switch is one durable record write after verification, and it is the only step that
cannot be undone.

## Status

| Part                                                                                                                                               | In this build |
| -------------------------------------------------------------------------------------------------------------------------------------------------- | ------------- |
| Preconditions, scope fingerprint, `--precopy`, `--status`                                                                                          | yes           |
| The copy of the memory heads and their journal floors                                                                                              | yes           |
| The copy of `knowledge_heads`, `knowledge_datasets` and `memory_refusals`                                                                          | yes           |
| A named refusal of a memory head too long for a Postgres index                                                                                     | no            |
| `--apply`'s freeze and fence, and `--abort` before or after them                                                                                   | yes           |
| `loom ch-setup` refusing on a `migrating` record                                                                                                   | yes           |
| `--apply` as a command (the fence wait, delta, switch)                                                                                             | no            |
| The offline switch of a stopped deployment (`loom authority switch`), which copies `idempotency` and `erasure_ledger` beside the pre-copy's tables | yes           |

A build refuses to boot, and a CLI command that connects to the stores for the org it writes
refuses to run, on a ClickHouse record of an authority other than the configured one. In
this build only the offline switch writes `migrating`, since `--apply` is not a command, so
every refusal on one says to finish with `loom authority switch --apply` or undo with
`loom authority switch --abort`. `loom authority migrate --abort` connects past it too, and
thaws only a freeze its copy's row records; on the switch's freeze it refuses and names the
switch's `--abort`. Every other mismatch says to set `LOOM_STORAGE_AUTHORITY` to match,
and a process configured for the Postgres authority names `loom deployment move --to-postgres`
on a `clickhouse` record ([deployment moves](../operations/deployment-moves.md)).

## Command

```
loom authority migrate --precopy    # online, repeatable; writes its marker and pass event
loom authority migrate --apply      # fences writes, copies the changed units, switches
loom authority migrate --status
loom authority migrate --abort      # undoes a pre-copy, and --apply's freeze and fence
```

The mover runs under a ClickHouse user of its own and the deployment's `LOOM_PG_DSN`.
Besides what the copy reads, that user holds `ALTER DELETE` on `loom.authority_copy`, for
`--abort`'s delete of the marker's row; `INSERT` on `loom.storage_authority`, for
`--apply`'s freeze and `--abort`'s thaw; `ALTER USER` for the fence and its lift, and
`DROP USER` for the switch; when it reads through a cluster (several configured servers, or
a `Replicated` database), `READ ON REMOTE`, to read each replica, and `CLUSTER`, to run
statements `ON CLUSTER`; `SYSTEM FLUSH LOGS`; and `SELECT` on the `system` database, whose
tables its checks read. Each command checks the grants it needs before it changes anything.
`loom instance export` and `import` are not a mover: they rewrite `source_class` and
`actor`, and they admit through `memory.bulk_set`.

## Preconditions

`--precopy` checks these, and `--apply` checks them again:

- **Postgres is empty, or holds this mover's own copy.** Either `loom.authority` is absent
  and Postgres holds no row of a table the copy fills, or `loom.authority` records
  `migrating` with this deployment's id. Before writing anything, `--precopy` applies the
  Postgres migrations itself (`pg_migrate.migrate`, under its advisory lock).
- **A second ClickHouse user exists for the Postgres deployment.** It is SQL-managed and
  holds the same `loom.*` privileges. The mover connects as it and checks that
  `CHECK GRANT INSERT ON loom.memory` returns 1. The switch never unlocks the fenced user,
  so the deployment starts on Postgres with the second user's credentials.
- **Loom's ClickHouse user can be locked.** On every server it is SQL-managed, in local or
  replicated access storage (not XML, LDAP or another storage `ALTER USER` cannot change),
  may insert into Loom's database (`INSERT` or `ALL` there or on `*.*`, held directly, with
  no partial revoke of it there), holds no privilege that changes users (`ALL`,
  `ACCESS MANAGEMENT`, `ROLE ADMIN`, `ALTER USER`, `CREATE USER` or `DROP USER` on `*.*`, or
  `IMPERSONATE` on any user), holds no role, which could carry one, and is not the mover's
  user: a user that can alter users could give itself its hosts back. The cluster the mover
  reads every replica through does not log in to its servers as that user
  (`system.clusters`): it uses an interserver secret or another user, as the lock would
  otherwise refuse the reads that check and undo it. Each server answers under a host name
  of its own, as the answers of one would otherwise stand for another's. A `Shared` database
  needs `LOOM_CH_CLUSTER`: with no cluster the mover would reach the connected server alone.
- **One Postgres primary holds everything the copy fills.** The mover estimates the bytes
  from ClickHouse's uncompressed bytes of each table the copy reads (`loom.memory`,
  `loom.memory_versions`, `loom.documents`, `loom.datasets`, `loom.memory_refusals`), each
  grown by the factor measured for it (0 for `loom.memory_versions`, of which Postgres keeps
  no row), with a margin: a jsonb row repeats each column's name, a refusal's primary key
  indexes seven columns and two more indexes cover them again, `memory_current` keeps a
  fifth of each page free, and text Postgres cannot store is kept in base64
  (`authority_mover.GROWTH`). It refuses when the estimate plus 30% headroom exceeds the
  free space the operator gives (`--pg-capacity-gb`). The count covers those five source
  tables and not `loom.chunks`: no Postgres table holds a row per chunk, and the chunks and
  their vectors stay in ClickHouse under either authority. An integration test pins each
  table's factor against the measured Postgres size. A deployment too large for one primary
  has no path.
- **No TTL that deletes rows and no retention setting on the memory content tables**
  (`loom.memory`, `loom.memory_versions`, the document heads). The mover reads
  `system.tables.create_table_query`: a table TTL element that only moves parts
  (`TO VOLUME`, `TO DISK`, which tiering sets and the Postgres authority keeps) or
  recompresses them passes; any other, and any column TTL (it clears values in place,
  which no fingerprint sees), refuses. It refuses the retention settings as the Postgres
  authority's boot does.
- **ClickHouse reads are bounded.** `LOOM_CH_TIMEOUT_READ_S` is more than 0: it bounds
  how long a copy that stopped holds the org's lock (see "Within a copy").

`--apply` also checks the following after its fence wait. An erasure that runs during a
pre-copy only makes its scopes copy again.

- No unfinished mutation on a copied table, but the usage fold's counter update and the
  deleted-mask rewrite, which a copy does not wait on either (`COUNTERS_ONLY`, `MASK_ONLY`).
- No erasure that is queued, in progress or failed. If one is, `--apply` lifts the fence and
  the freeze (`--abort`'s steps 2 and 3) and says to start the deployment and let it finish.
- No document ingestion job that is pending or processing
  (`authority_mover.check_ingestions_drained`): under the Postgres authority no worker runs
  a job only ClickHouse holds, and its status reads as not found. If one is, `--apply`
  refuses as for an erasure; `--precopy` warns while one is.

## Table classification

Every table the Postgres migrations create has a class, and a unit test
(`tests/unit/test_authority_mover.py`) fails when a table has none.

| Postgres table                                                                           | Class                          | Source                                                                                                                                                                                                                                                                                                                                                                                   |
| ---------------------------------------------------------------------------------------- | ------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `authority`                                                                              | mover record                   | `migrating` from the first pre-copy, `aborting` from an `--abort`'s emptying until its last step, then `postgres` at the switch                                                                                                                                                                                                                                                          |
| `scope_generations`                                                                      | derived at the switch          | each namespace's row is its journal floor's `through_seq`; each org's `'*'` row and the global `''` row are 0                                                                                                                                                                                                                                                                            |
| `control_state`                                                                          | empty by design                | the mover copies no control documents; the feature writes its document again in Postgres                                                                                                                                                                                                                                                                                                 |
| `cache_generations`                                                                      | empty by design                | a change bumps its row under the Postgres authority only; each process starts at generation 0 and reads every row when its listen session opens, and one with no listener reads the `blacklist` rows on the pool                                                                                                                                                                         |
| `mirror_deliveries`                                                                      | empty by design                | a head write owes its mirror row under the Postgres authority only, and no table is mirrored before it                                                                                                                                                                                                                                                                                   |
| `code_repos`                                                                             | empty by design                | the first boot under the Postgres authority copies ClickHouse's repository registry into it and rebuilds the ClickHouse table without the sealed fetch tokens                                                                                                                                                                                                                            |
| `code_repos_changes`                                                                     | empty by design                | a registry write marks its org under the Postgres authority only; each process reads the whole registry first                                                                                                                                                                                                                                                                            |
| `namespaces`                                                                             | empty by design                | a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies the ClickHouse registry into it before it serves, and the ClickHouse table stays its mirror                                                                                                                                                                                          |
| `namespace_grants`                                                                       | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies the ClickHouse grant rows, revoked and pending ones too, before it serves, as rolling-upgrade rule 496 describes, and leaves the ClickHouse rows frozen                                                                                    |
| `principal_groups` and `principal_group_members`                                         | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies the ClickHouse groups, deleted ones too, into them before it serves, as rolling-upgrade rule 504 describes, and leaves the ClickHouse rows frozen                                                                                          |
| `collections`                                                                            | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies the ClickHouse tree rows, deleted ones too, into it before it serves, as rolling-upgrade rule 504 describes, and leaves the ClickHouse rows frozen                                                                                         |
| `memory_current`                                                                         | copied, scope unit             | `loom.memory FINAL` heads, live and deleted, every column, the usage counters raised to the usage totals; a head is copied only once its own version is read from `loom.memory_versions FINAL`, and `seq` numbers the copied heads 1..n per namespace in `(version, memory_id, agent, user_id, session_id, memory_key)` order, at or below the namespace's floor                         |
| `memory_deliveries`                                                                      | empty by design                | a delivered revision has no row                                                                                                                                                                                                                                                                                                                                                          |
| `memory_unconfirmed`                                                                     | empty by design                | a marker is written by a clear or a direct write under the Postgres authority only                                                                                                                                                                                                                                                                                                       |
| `content_deliveries`                                                                     | empty by design                | a row is written by a content send under the Postgres authority only and lives for that send                                                                                                                                                                                                                                                                                             |
| `memory_journal`, `memory_vector_stage`, `memory_redactions`                             | empty by design                | a migrated revision is delivered and its vectors are in ClickHouse, and a redaction under the ClickHouse authority scrubbed its history there                                                                                                                                                                                                                                            |
| `memory_journal_floor`                                                                   | copied, scope summary          | each scope's copy writes its row: `through_seq` its copied heads' count, the highest seq, and `through_committed_at` its newest version's time, none for a scope with no version; the switch seeds `scope_generations` from it and sets `through_at` to the switch time: the journal holds no migrated revision                                                                          |
| `memory_usage_counters`                                                                  | empty by design                | the usage fold writes it under the Postgres authority only; each copied head carries its counts                                                                                                                                                                                                                                                                                          |
| `content_keys`                                                                           | empty by design                | the copy stores its rows plain, and a plain row has no key: the first boot under the Postgres authority makes the keys as it seals the rows                                                                                                                                                                                                                                              |
| `content_key_wraps`                                                                      | empty by design                | the copy makes no key: the first boot under the Postgres authority makes an org's first wrap with its first key                                                                                                                                                                                                                                                                          |
| `content_key_retirements`                                                                | empty by design                | made with an org's first wrap, and written by key deletes and retirements under the Postgres authority only                                                                                                                                                                                                                                                                              |
| `content_key_rewrites`                                                                   | empty by design                | a wrap or answer key delete under the Postgres authority counts there only                                                                                                                                                                                                                                                                                                               |
| `answer_keys`                                                                            | empty by design                | a replay answer the copy stores is plain, and the first boot under the Postgres authority makes their keys as it seals them                                                                                                                                                                                                                                                              |
| `content_seal`                                                                           | empty by design                | the first boot under the Postgres authority seals the rows the copy stored plain, then sets it                                                                                                                                                                                                                                                                                           |
| `content_namespaces`, `content_orgs`, `content_shards`, `content_warehouses`             | empty by design                | written under the Postgres authority only, once a deployment switches to content shards ([content directory](content-directory.md)); ClickHouse has no such table                                                                                                                                                                                                                        |
| `org_usage_counts`                                                                       | empty by design                | a count is raised by a commit under the Postgres authority only; the `org_usage_recount` worker counts each org after the switch                                                                                                                                                                                                                                                         |
| `org_oidc_connections`, `org_scim_tokens`, `org_token_issuers`                           | empty by design                | an org's admin sets a row with `org.sso.set`, `org.scim.issue` or `org.issuers.set`, and each refuses under the ClickHouse authority                                                                                                                                                                                                                                                     |
| `graph_inflight`, `graph_writes`                                                         | empty by design                | each projection and graph write after the switch records its own row; the switch runs with every writer fenced, so no projection is in flight                                                                                                                                                                                                                                            |
| `org_scan_slots`                                                                         | empty by design                | a search claims its scan slot rows under the Postgres authority only, and a claim that finds none adds them                                                                                                                                                                                                                                                                              |
| `leases`                                                                                 | empty by design                | a lease row is taken under the Postgres authority only, and a lease holds no state a switch copies                                                                                                                                                                                                                                                                                       |
| `upstream_budgets`                                                                       | empty by design                | budgets start empty at the switch: nothing copies the KeeperMap keys, and a budget's first draw under the Postgres authority writes its row                                                                                                                                                                                                                                              |
| `cell_heartbeats`                                                                        | empty by design                | a process writes its row under the Postgres authority only, and the next beat refills it, so no switch copies one                                                                                                                                                                                                                                                                        |
| `budget_warning_claims`                                                                  | empty by design                | a warning is claimed under the Postgres authority only, and its sender still reads the stored event, so a warning stored before the switch is not sent again                                                                                                                                                                                                                             |
| `summary_deliveries`                                                                     | empty by design                | a digest's send commits its own rows; the switch runs with every writer fenced, so none is in flight                                                                                                                                                                                                                                                                                     |
| `run_claims`                                                                             | empty by design                | a run id is claimed in Postgres under the Postgres authority only; its first boot copies the claims ClickHouse's KeeperMap still holds, then empties the KeeperMap                                                                                                                                                                                                                       |
| `tasks`, `task_counts`                                                                   | empty by design                | no build writes or reads them yet                                                                                                                                                                                                                                                                                                                                                        |
| `task_outbox`                                                                            | empty by design                | no build writes it yet; its rows are events on their way to ClickHouse                                                                                                                                                                                                                                                                                                                   |
| `suite_revisions`, `suite_result_sets`, `suite_drafts`, `suites_backfill`, `suite_sends` | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority copies the ClickHouse suite rows before it serves                                                                                                                                                                                                                                                  |
| `cursors`, `cursor_entries`                                                              | empty by design                | the switch runs with every writer fenced; the first process under the Postgres authority, or `loom migrate` run first, copies the ClickHouse document source sync rows before it serves                                                                                                                                                                                                  |
| `runtime_overrides`                                                                      | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies every override before it serves, cleared ones too, and leaves the ClickHouse rows as they were                                                                                                                                             |
| `provider_configuration`                                                                 | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority, or a `loom migrate` before it that the migration fence admits, copies the ClickHouse rows in a one-time step before it serves                                                                                                                                                                     |
| `org_model_calls`                                                                        | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority, or `loom migrate` run first, copies the ClickHouse rows in a one-time step before it serves, leaving out the orgs deleting or deleted                                                                                                                                                             |
| `namespace_types`                                                                        | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority, or `loom migrate` run first, copies the ClickHouse rows in a one-time step before it serves, leaving out the orgs deleting or deleted                                                                                                                                                             |
| `org_retention`                                                                          | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority, or `loom migrate` run first, copies the ClickHouse rows in a one-time step before it serves, leaving out the orgs deleting or deleted                                                                                                                                                             |
| `sql_access`                                                                             | empty by design                | the switch runs with every writer fenced; the first boot or `loom migrate` under the Postgres authority points the SQL surface's views at Postgres, then copies the ClickHouse rows in a one-time step before it serves, leaving out the orgs deleting or deleted                                                                                                                        |
| `instances`                                                                              | empty by design                | a process writes its row under the Postgres authority only; the first boot under the Postgres authority copies the KeeperMap rows, the newest of each schema version among them, in a one-time step before its first beat                                                                                                                                                                |
| `mode_step_passes`                                                                       | empty by design                | the first boot under the Postgres authority records each one-time step it runs                                                                                                                                                                                                                                                                                                           |
| `knowledge_mirror_latch`                                                                 | empty by design                | the first boot under the Postgres authority copies the Keeper latch before it serves                                                                                                                                                                                                                                                                                                     |
| `chunk_vector_state`                                                                     | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority copies the ClickHouse state rows before it serves                                                                                                                                                                                                                                                  |
| `conversation_threads`, `threads_backfill`                                               | empty by design                | the first boot under the Postgres authority, or `loom migrate` run first, copies the ClickHouse thread rows before it serves                                                                                                                                                                                                                                                             |
| `conversation_states`, `erased_messages`, `conversation_marks`, `saved_states_backfill`  | empty by design                | the first boot under the Postgres authority, or `loom migrate` run first, copies the messages' saved state into heads before it serves; their tombstones stay on the rows                                                                                                                                                                                                                |
| `context_offloads`, `offloads_backfill`                                                  | empty by design                | the first boot under the Postgres authority copies ClickHouse's live offloads into heads that name their rows before it serves                                                                                                                                                                                                                                                           |
| `knowledge_schema_checks`                                                                | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority copies each target's newest ClickHouse definition before it serves                                                                                                                                                                                                                                 |
| `auth_attempts`, `auth_attempt_slots`                                                    | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies the attempt counts each kind still counts before it serves, and the new-key slots start empty                                                                                                                                              |
| `oauth_signin_state`                                                                     | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies the KeeperMap's unexpired keys before it serves and drops every key from Keeper                                                                                                                                                            |
| `knowledge_reports`                                                                      | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority copies each report's newest ClickHouse version before it serves, and a report row is written here only under that authority                                                                                                                                                                        |
| `corrections`                                                                            | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority copies each correction's newest ClickHouse version before it serves, and a correction row is written here only under that authority                                                                                                                                                                |
| `signing_keys`                                                                           | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies every key and retirement before it serves, then deletes the copied rows from ClickHouse                                                                                                                                                    |
| `audit_keys`                                                                             | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies every audit key before it serves, then deletes the copied rows from ClickHouse                                                                                                                                                             |
| `working_memory`                                                                         | empty by design                | the first boot under the Postgres authority copies the live ClickHouse blocks before it serves                                                                                                                                                                                                                                                                                           |
| `label_sets`, `label_removals`                                                           | empty by design                | the first boot under the Postgres authority, or `loom migrate` run first, copies every label set and removal entry ClickHouse holds before it serves                                                                                                                                                                                                                                     |
| `label_item_sets`                                                                        | empty by design                | the first boot under the Postgres authority, or `loom migrate` run first, copies the item sets of the label sets it copies, in the same transaction, before it serves                                                                                                                                                                                                                    |
| `run_reads`                                                                              | empty by design                | a run's reads are recorded in Postgres under the Postgres authority only; a run begun before the switch reads as one with no record, as a run past `run_reads_retention_days` does                                                                                                                                                                                                       |
| `run_read_items`                                                                         | empty by design                | a run's item reads are recorded in Postgres under the Postgres authority only; an item read made before the switch attributes no write made after it, as a writer identity's read older than `labels_token_run_window_s` does not                                                                                                                                                        |
| `document_catalog`                                                                       | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies each original's newest ClickHouse catalog row before it serves                                                                                                                                                                             |
| `document_uploaders`                                                                     | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies each user's newest ClickHouse upload record of an original before it serves                                                                                                                                                                |
| `service_accounts`, `machine_identities`                                                 | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies every token and bot before it serves, revoked and disabled ones too                                                                                                                                                                        |
| `namespace_invites`                                                                      | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies, before it serves, every invitation the ClickHouse TTL still keeps, up to a week past its expiry                                                                                                                                           |
| `revoked_tokens`, `oauth_state`, `revocation_seq`                                        | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies every unexpired revocation, OAuth clients registered within 90 days, unexpired refresh grants and owed revocations before it serves, then drops ClickHouse's refresh grants; the copied revocations hold seq 0 and the counter starts at 0 |
| `conflict_allowlist`                                                                     | empty by design                | the first boot under the Postgres authority copies the live ClickHouse pairs before it serves                                                                                                                                                                                                                                                                                            |
| `scim_users`                                                                             | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies every SCIM user before it serves, deactivated and deleted ones too, every text stored escaped                                                                                                                                              |
| `sso_links`                                                                              | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies every single sign-on link before it serves, unlinked ones too                                                                                                                                                                              |
| `person_aliases`                                                                         | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies every alias row, pending and removed ones too, before it serves; an erasure still open runs its alias step on the head when it resumes                                                                                                     |
| `namespace_calibration`                                                                  | empty by design                | the first boot under the Postgres authority copies the ClickHouse rows before it serves                                                                                                                                                                                                                                                                                                  |
| `embedder_calibration`                                                                   | empty by design                | the first boot under the Postgres authority copies the ClickHouse rows before it serves                                                                                                                                                                                                                                                                                                  |
| `shared_current`, `shared_sources`                                                       | empty by design                | the first boot under the Postgres authority copies the ClickHouse shared copies before it serves (`shared_copy`)                                                                                                                                                                                                                                                                         |
| `knowledge_sources`                                                                      | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies each source name's newest ClickHouse registry row before it serves                                                                                                                                                                         |
| `knowledge_source_push`                                                                  | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies each source's newest ClickHouse push setup before it serves                                                                                                                                                                                |
| `knowledge_mirrors`                                                                      | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies each mirror's newest ClickHouse row, live or forgotten, before it serves                                                                                                                                                                   |
| `knowledge_source_retirements`                                                           | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies each pending entry of the ClickHouse retirement queue before it serves                                                                                                                                                                     |
| `knowledge_source_exclusions`                                                            | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies each source name's newest ClickHouse exclusion list before it serves                                                                                                                                                                       |
| `record_schemas`                                                                         | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, copies each record schema name's newest ClickHouse row, with its schema's fields, before it serves                                                                                                                                                |
| `legal_holds`                                                                            | empty by design                | the switch runs with every writer fenced; a one-time step of the first boot under the Postgres authority, or `loom migrate` run first, records each legal hold's newest ClickHouse row before it serves                                                                                                                                                                                  |
| `records`, `record_fields`                                                               | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority copies the newest active ClickHouse record of each typed record key, and of each writer of a requirement, hypothesis or experiment key, with its field rows, before it serves                                                                                                                      |
| `idempotency`                                                                            | copied in the window           | rows unexpired at the read                                                                                                                                                                                                                                                                                                                                                               |
| `idempotency_fences`                                                                     | empty by design                |                                                                                                                                                                                                                                                                                                                                                                                          |
| `erased_memories`, `erased_documents`                                                    | empty by design                | every writer is stopped and fenced before the switch, so no removal of the Postgres authority has run                                                                                                                                                                                                                                                                                    |
| `erasure_ledger`                                                                         | copied in the window, org unit | finished requests unexpired at the read                                                                                                                                                                                                                                                                                                                                                  |
| `speaker_erasure_items`                                                                  | empty by design                | a speaker erasure writes its items to Postgres under the Postgres authority only, and no erasure is unfinished at the switch; a replay of the erasure reads the ClickHouse items and writes back to Postgres those it lacks                                                                                                                                                              |
| `audit_outbox`                                                                           | empty by design                | the audit trail stays in ClickHouse                                                                                                                                                                                                                                                                                                                                                      |
| `governance_outbox`                                                                      | empty by design                | the records written under the ClickHouse authority stay in the ClickHouse outbox; removals after the switch write here                                                                                                                                                                                                                                                                   |
| `governance_journal`, `governance_journal_head` and `governance_journal_keys`            | empty by design                | `governance_journal_store = postgres` needs the Postgres authority: under the ClickHouse authority the journal is on the bucket, where it stays, or there is none; the head table holds only the row its migration seeds                                                                                                                                                                 |
| `knowledge_heads`                                                                        | copied, scope unit             | `loom.documents FINAL`, the row as a commit stores it; `committed_at` from the version's time; no chunks recorded; a deleted head an erasure reached left out ([document heads](#document-heads))                                                                                                                                                                                        |
| `knowledge_deliveries`                                                                   | empty by design                |                                                                                                                                                                                                                                                                                                                                                                                          |
| `knowledge_published`                                                                    | empty by design                | the first boot under the Postgres authority copies the text of each head committed within the restore horizon and stores every head without its text ([document heads](#document-heads))                                                                                                                                                                                                 |
| `knowledge_jobs`                                                                         | drained first                  | `--apply` refuses while one is unfinished                                                                                                                                                                                                                                                                                                                                                |
| `knowledge_uploads`                                                                      | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority copies the unexpired ClickHouse uploads before it serves                                                                                                                                                                                                                                           |
| `code_coverage_watches`                                                                  | empty by design                | the switch runs with every writer fenced; the first boot under the Postgres authority copies the undelivered ClickHouse watches before it serves                                                                                                                                                                                                                                         |
| `jobs`, `job_users`, `job_memories`, `job_part_hashes`, `job_headers`                    | empty by design                | a queue moves onto `jobs` under the Postgres authority only; the switch runs with every writer fenced; the first boot under the Postgres authority carries onto them what each ClickHouse queue owes (delete checks, compiler-tier batches, extraction requests, projection repairs, webhook events) before it serves, each by a `queue_carried:` step of `boot.MODE_STEPS`              |
| `learning_candidates`, `learning_supporters`                                             | empty by design                | the learnings queue is written to Postgres under the Postgres authority only; the switch runs with every writer fenced, and the one-time step `learnings_copied` of the first boot under the Postgres authority copies the ClickHouse rows                                                                                                                                               |
| `knowledge_datasets`                                                                     | copied, scope unit             | `loom.datasets FINAL`, the row as `pg_datasets.upsert` stores it                                                                                                                                                                                                                                                                                                                         |
| `memory_refusals`                                                                        | copied, org unit               | `loom.memory_refusals`, one row per Postgres key, only added; the org's deletion removes the org's ([refusals](#refusals-an-org-unit-only-added))                                                                                                                                                                                                                                        |
| cell and tenancy tables                                                                  | empty by design                | a migrated deployment is a single deployment                                                                                                                                                                                                                                                                                                                                             |
| MCP worker tables                                                                        | empty by design                | the feature is off under the ClickHouse authority                                                                                                                                                                                                                                                                                                                                        |
| `absorb_copies`                                                                          | empty by design                | an absorb writes it under the Postgres authority only, in the transaction of its Postgres copy ([deployment moves](deployment-moves.md))                                                                                                                                                                                                                                                 |
| `authority_mover_scopes`                                                                 | mover state                    | each unit's fingerprint at its last copy, a scope's or an org's refusals'; the switch truncates it                                                                                                                                                                                                                                                                                       |
| `authority_mover_copy`                                                                   | mover state                    | the id of the pre-copy this Postgres holds, which the ClickHouse marker names; once `--apply` froze the deployment, the epoch it wrote `migrating` at (`frozen_epoch`); once it fenced Loom's user, that user, the host lists it could connect from, and the ClickHouse time every server had locked it (`fenced_at`)                                                                    |

Vectors, chunks, history projections, audit and analytics stay in ClickHouse.

## The copy unit: a scope, replaced whole

The unit is one `(org, namespace)`: its memory heads and journal floor, its document heads
and its dataset catalog rows. Copying a scope deletes its rows of the four Postgres tables
and inserts them again from one ClickHouse read, in one Postgres transaction, with one set
of mover rows. A catalog approval compares the row's document version with the source's
head, so the two move together. The refusals are keyed by org and have a unit of their own
([refusals](#refusals-an-org-unit-only-added)). There is no watermark. A version is a
wall-clock time taken before the embed, so a write that started earlier can land later,
below any watermark. Erasures, redactions and merges change rows without a new version.

**Change detection** reads ClickHouse only, so neither store reproduces the other's hash.
For each copied table, the mover runs one `GROUP BY org, namespace` over its `FINAL` read,
one partition at a time, computing:

- `count()`;
- `uniqExact` of the sort key;
- `sum(cityHash64(...))` over the identity columns, `version`, `content_sha256` and the
  small columns. It reads no content bytes, and the `sum` makes a duplicate count.

For `loom.documents` the key is `source_uri` and the hash covers the version, revision,
`doc_id`, `content_sha256`, `superseded_at`, `blob_erased_at`, the author columns,
`ingestion_id` and the people columns (`published_by`, `protected_by`, `hidden_visible_by`):
an erasure stamps the two times in place, keeping the version, and a user's erasure blanks
the user's name in the people columns of any writer's document. For `loom.datasets` the key
is `(source_uri, dataset_id, doc_version)` and the hash covers the version, `snapshot_id`
and `user_id`; the table has one partition, so any change reads it whole. For
`loom.memory_refusals` the unit is the org: `count()` and a hash over every column of every
row, with no `uniqExact`.

The result is compared only with the fingerprint recorded at that scope's last copy. A
partition whose active part set is unchanged since the last pass is skipped; a merge only
causes a harmless re-check.

One read covers a whole partition, so it runs under `--fingerprint-timeout` (an hour by
default) instead of `LOOM_CH_TIMEOUT_READ_S`. With no Postgres transaction open while it
runs, a long read holds nothing an erasure waits on. On a partition of 20 million heads at 4
threads it took 6 s and 2 GiB of memory, and both grow with the partition's rows: about 100
bytes a row, which the mover's ClickHouse user's `max_memory_usage` must allow for the
largest month. The mover process holds each table's (scope, partition) pairs while it
fingerprints: what a pass keeps, and on a later pass the mover rows it read, came to about 1
KB a pair at its peak on synthetic rows, so ten million pairs in a table need about 10 GB on
the mover's host. Recording each partition's part set takes the org's lock, one org at a
time, as a change to a scope's mover rows does.

**The order.** The fingerprint recorded for a scope is the one computed before its copy
read. A write landing between the two then shows as a change on the next pass.

**A lightweight update** (`UPDATE … SET`) writes patch parts under a partition id of
their own, `patch-<hash>-<partition>`, and leaves the data partition's parts as they
were. The part set of a partition counts its patch parts, so the partition is read
again. The fingerprint leaves out `evidence_count`, `recall_count` and
`last_recalled_at`, which usage changes without a new version.

**The usage counters.** The usage fold does not write them to `loom.memory`; a read
raises the row's to the usage totals (`server/core/usage_counters.py`). The copy does
the same for each head it reads, so a Postgres head carries the counts ClickHouse served
at the copy. It reads the scope's totals once, before the heads, and holds them by
memory_id while it copies: about 450 bytes of the mover's memory per memory with usage,
450 MB for a scope of a million such memories. A read per page of heads by their ids
would read most of the namespace's totals for every page, since a page's ids spread over
all of them. Usage after a scope's last copy is not in them: a memory's counter row takes
it at the memory's next usage event under the Postgres authority, when the usage fold
folds its totals. The answer check before the switch leaves the counters out.

**Within a copy**, the mover reads each page of the scope's heads before their own versions:
the `loom.memory_versions` row of each head's identity and version, with its memory id, a
primary-key read of those heads' granules. A write's version lands with its head, through
`loom.memory_versions_mv`, so on the server that took the insert a head read first finds its
version read after it; on another replica the two parts arrive by separate fetches, and a
head's can come first. A live head whose own version, of its memory id, is not read rolls
the copy back, which counts as a failed verification, and the next try waits for the replica
to fetch the version. A head an older build's ClickHouse-authority erasure tombstoned in
place has lost its own version (the erasure deletes the history it covers, and a summary
that quoted the user may keep older ones); a Postgres-authority erasure deletes such a head,
so the copy leaves it out.

Postgres keeps no migrated version. The copy numbers the scope's copied heads 1 to n in
`(version, memory_id, agent, user_id, session_id, memory_key)` order and writes the scope's
journal floor at n, with the time of the newest version, which one count of the scope's
versions reads after the heads; a scope with versions and no copied head writes its floor at
seq 0. The count is not `FINAL`, as folding a large scope's whole history in one statement
outlasts the read deadline: a version's duplicate rows share its sort key, so they change
only the progress count. A reader serves each key's versions at or below its head from
ClickHouse's history, as it does a version a journal drop took, and `loom reconcile` dates
the scope's migrated writes by the floor's time (`steps_pg.pg_written_after`). The mover
reads no version's value, so a NUL in an old one does not stop the move.

The mover reads a scope a page at a time in sort-key order, each page after the last one's
key spelled as nested comparisons that the primary index narrows on, and stages the heads in
a temporary table of its transaction, so its memory is bounded by the page size. A document
holds up to tens of MB of text, so a page of documents also stops at 64 MB: the mover reads
the keys and text lengths first, then the rows up to the last key that fits, at least one.
Each probe asks for at most twice the documents the last one fitted, and one more, so a
scope of large documents is sized a few at a time. A length read under `FINAL` reads the
text itself, not its size stream, so the probe reads the text it sizes: a page of documents
reads its text about three times, twice in the probes and once in the page, and a scope's
first 1,000 documents (`PAGE_ROWS`, the first probe's size) about four times. The probe
bounds the mover's memory, not its reads, and `--apply`'s build measures what those reads
cost in the window. One scope is still one Postgres transaction, so the largest namespace
bounds how long a copy holds its locks and how much WAL it writes at once.

**Every read names its server.** Each statement of a pass returns `hostName()`; one that can
answer no rows is joined to a row naming its server, so an empty answer names it too. The
pass refuses when two servers answer it: a fingerprint read on one replica and a copy read
on another could record a fingerprint the copy does not hold. The mover's client must
address one ClickHouse server: `LOOM_CH_HOST` names one server of the cluster, not a load
balancer that fails over between replicas.

**Every read answers whole.** Each ClickHouse read of the mover, and the marker's read,
carries the settings the cell scan's reads carry (`cell_ch.WHOLE`), so a user's profile
cannot make it answer part of its rows, or rows a delete removed: no `limit` or `offset`, no
table or result filter, no parallel replica's share or cached result, the deleted mask and
the patch parts applied (`apply_deleted_mask`, `apply_patch_parts`), an aggregate over no
rows answering its one row, and every limit's overflow mode `throw`, so a limit exceeded
stops the run instead of leaving rows uncopied behind a verified fingerprint.

**The bookkeeping.** A copy writes the scope's mover rows, in its own transaction, as
pending fingerprints; a scope that verifies promotes them. A pass that stops at any point
leaves the scope's rows pending, which no fingerprint matches, so the next pass copies the
scope again. A pass records each recomputed partition's part set at its end, except where a
unit it left for the next pass, a scope or an org's refusals, holds rows or a mover row: its
rows there may be held by no mover row or under an older copy's verified fingerprint, which
a recorded part set would let the next pass skip. One pass runs at a time: a pass holds a
Postgres advisory lock and a second one refuses, as does a first pass binding Postgres while
another one binds it. The lock is a session's, so a pass whose connection went (an idle
timeout, a failover) holds it no more. Each of a pass's Postgres transactions therefore
first reads `loom.authority` `FOR SHARE` and checks that this Postgres still records the
move and holds the pass's copy, and the first pass writes the ClickHouse marker inside such
a transaction, kept open as long as the insert waits for its quorum, its reads before it and
its one retry after a failure included; `--abort` takes that row `FOR UPDATE`, empties the
copy and records `aborting`, so such a pass writes nothing after an abort, and a marker
written before is one the abort deletes. A Postgres failover while the insert is retried
ends that transaction early, and a retry that lands after an abort leaves a marker no
Postgres holds: every erasure, redaction, privacy purge and org deletion then fails closed
until the operator deletes the marker's row by its copy id. Nor does the lock's command
unlock it: closing its session frees it, and an unlock on a session that went would replace
the command's refusal with an error.

**An erasure, a redaction, a privacy purge or an org's deletion during the pre-copy.** The
first pass draws a copy id, which the Postgres keeps in `loom.authority_mover_copy`, and
sets a marker naming the deployment and that id, `loom.authority_copy` in ClickHouse, before
the copy holds any memory. The marker is a quorum insert, so a sequentially consistent read
on any replica sees it. On a table left with one replica whose Keeper holds a quorum
insert's state (from when it had more replicas, or from a quorum that failed), ClickHouse
hides every later insert from those reads until a quorum insert lands, which takes a second
replica, so the first pass refuses before it binds its Postgres, saying to add one back, and
every pass refuses so for the record's table, which `--apply`'s freeze writes with a quorum.
A later pass refuses a Postgres that does not hold the marked id. `--abort` removes the
marker after it has emptied the copy and recorded `aborting` in `loom.authority`; between
the two, every erasure, redaction, privacy purge and org deletion fails closed, saying the
abort has not finished. While the marker is set, an erasure (a saga step after every step
that removes memory content), a redaction and a privacy purge of documents (after its last
ClickHouse delete) under the ClickHouse authority also delete the namespaces they touch from
the copy's memory heads and journal floors, document heads and catalog rows, and mark those
namespaces to be copied again. So does the release of documents a legal hold kept from an
erasure, for their namespace whatever the erasure's scope, after it deletes them
(`server/erasure/app/hold_waits.py`). A user's erasure touches the namespaces of the user's
rows, of any writer's document heads that name the user in a people column and of any
writer's memory heads that name the user as the memory's verifier or lock holder, as the
principal who settled a conflict over it, or as the writer of a memory not their own
(matched by the user's own memories, which the erasure keeps, so a head copied before
ClickHouse's rewrite is found after it), and its census counts them all in the copy, leaving
out the documents a legal hold keeps, as it does in ClickHouse, and the names kept in base64
(below). It runs the step after its external backends and its rewrite of the name on
documents, by which the copy finds a document head: an attempt that stops before the step
leaves the copy as it was, and the next attempt reaches it. Refusals stay, as an erasure
under the Postgres authority keeps them. An org's deletion (the `org_delete` worker), once
ClickHouse holds none of the org's rows, deletes all of them from the copy, its refusals
first, then marks all its mover rows, in transactions of at most
`LOOM_ORG_DELETE_BATCH_ROWS` rows walked in primary-key order, each org in its share of the
pass's time, never less than one Postgres statement's bound (`LOOM_PG_STATEMENT_TIMEOUT_MS`)
while the pass has that much left. Its count step counts the copy's rows of the org too,
sending the org round again while any remain. Each wait of theirs, for a long Postgres
session, the record or the org's lock, and the statement after it run only while the time
left lasts; both go on at the next pass once it runs out or every long Postgres session of
the process is in use, and a deletion that cannot reach the copy otherwise counts a round
and is not closed. Each transaction of a removal:

- refuses unless `loom.authority` records `migrating` for the marker's deployment and
  the Postgres holds the marker's copy id, so a `LOOM_PG_DSN` naming another database,
  or another copy of the deployment, loses nothing;
- takes the per-org advisory lock a copy holds to its commit, so a copy that read ClickHouse
  before the erasure, the purge or the org's deletion has committed, and a user's namespaces
  are looked up after it;
- deletes and marks, for an erasure, a redaction or a privacy purge, or deletes or marks one
  batch, for an org's deletion.

A process without `LOOM_PG_DSN`, or with one naming another database, fails the step, which
the saga retries; the census counts the copy's rows too (`copy:loom.<table>`, under the same
lock) and reopens the step while they remain. A privacy purge removes the namespace after
its deletes, a call that then raised too, and a stopped pass leaves it to its next walk.
Every caller of the purge reaches the copy through it: a failed removal fails the purge,
whose ClickHouse deletes stand, and its caller keeps its work for its next run, as after a
failed delete (the worker's records stay `removed`); after the purge's own failure the
removal's is logged and the purge's error raised. A speaker erasure's census counts the
copy's rows of the versions and documents its purges removed (`versions:copy:loom.<table>`).
A privacy purge's residue counts the copy's rows of its addresses below the purge's floors,
a head below the revision floor, live or not, as the copy may hold a version from before the
removal, and a catalog row below the version floor, so a record stays `removed` while the
copy holds a version the purge removes. A removal from the copy waits for its org's copy in
flight, a scope's or the org's refusals, so the largest namespace, or the org's refusals,
bound that wait too. A build before this one lacks the privacy purge's, the org deletion's
and the release's removal and a user's erasure's removal of another writer's heads that name
the user, and one before migration 162 the marker and every removal. So `--precopy` refuses
while a live process of any deployment sharing the database reports a schema version below
297 (`COPY_MIGRATION`, a migration with no statement that marks this build), every replica
runs this build with `LOOM_PG_DSN` set to the mover's Postgres before the first pass, and no
command of an earlier build (an erasure resumed from an older install, say) runs until the
move ends.

Two first passes started at once, each on its own Postgres, both mark. Each reads the marker
again after writing it: the one that reads both rows refuses, and the other may finish its
current pass. While two rows stand, every later pass, erasure step, redaction, privacy purge
and org deletion fails closed. The operator keeps one and undoes the other with `--abort`,
its `LOOM_PG_DSN` naming the other's Postgres, which empties that copy before its marker row
goes; only when that Postgres is gone does the operator delete the row by hand. A changed
scope whose org or namespace holds text Postgres cannot store refuses the pass before any
copy, naming it; `--status` lists such scopes.

An erasure, a redaction, a privacy purge or an org's deletion on another replica waits for
its own mutation, then removes the rows from the copy, so a copy after that must not read
rows its server has not rewritten yet. Under the lock, a copy, a scope's or an org's
refusals, checks that its server applies no mutation of a copied table or of `loom.chunks`
(whose erased chunks name the document heads an erasure reached), two kinds excepted
(below), and that its replicas of them are neither read-only nor without their Keeper
session (such a replica never loads a mutation another one applied); when one is applying or
a replica is degraded, it leaves the unit for the next pass, and the pass records no part
set of the unit's partitions, so the next one reads them again. A pass first waits for both
to clear, refusing after 10 minutes and naming the mutation and its last failure or the
degraded replica, so its copies rarely meet one. A writer's own delete (a dataset's
retirement, the retired-chunk purge, a restore's undo) is a mutation too, and
`system.mutations` does not say which statement issued one, so the copy waits on it as on an
erasure's: a deployment that deletes steadily defers more copies and waits longer, and
copies nothing wrong. Two mutations it tells apart by their command text, and does not wait
on. One is the usage fold's counter update where lightweight updates are off
(`COUNTERS_ONLY`): it sets only the recall counters, which no fingerprint covers and no
erasure removes content through. The other is a deleted-mask rewrite (`APPLY DELETED MASK`,
`MASK_ONLY`), of a whole table as the compaction pass runs it or of one partition: it drops
only rows a lightweight delete already hid from every read, and that delete is a mutation
the copy waits on. On a healthy ReplicatedMergeTree replica, a mutation shows in
`system.mutations` once the replica has fetched it from Keeper, within moments; a copy in
that gap after an erasure's removal holds the erased rows until the next pass, whose
fingerprint sees the mutation's new parts, or `--apply`'s delta. A refusal copy in that gap
after an org deletion's removal adds the org's refusals back, which the deletion's count
finds once the insert bound has passed, sending the org round again. The copy, verification
and the read of the mover's rows each use a Postgres connection of their own, without the
pool's statement timeout; the copy's transaction stays open across the ClickHouse reads, and
a statement on it follows each read, so it is never idle across more than one, however many
pages store nothing. Its idle-in-transaction timeout covers one read with its retries twice
over: a mover that stops mid-copy releases the org's lock, which removals from the copy wait
on, within that time. Promoting a unit's verified mover rows takes the org's lock too, as a
removal from the copy marks the same rows. An org's refusal copy holds the same bound and
the org's lock, which the org's deletion takes to remove its refusals: a copy that read them
before the deletion commits before the removal. The pass's reads use
`select_sequential_consistency`, and `FINAL` folds a key's rows across partitions (a delete
and a later write of a key put its heads in two months).

**Verification** is the mover's alone. It hashes, with one canonical form, every row it
stored from its ClickHouse read and every row it reads back from Postgres after the copy's
commit, the memory heads among them; the two must match. This proves the Postgres round
trip, not the ClickHouse read: the fingerprint of the next pass and the answer check before
the switch cover that. Document heads and catalog rows are hashed the same way. It also
checks structure: the scope's journal floor is the one the copy wrote, no head's `seq` is
above it, and the scope has no memory or knowledge delivery row. A scope that fails
verification is copied again; three failures in a row stop the run, naming the scope.
A scope whose read-back fails after a removal from the copy marked a mover row the copy
recorded is left for the next pass instead: the copy rewrote those rows under the org's
lock, so only a removal after its commit marked them; that removal emptied the scope, and
its mark has the next pass copy the scope again. A mark a removal before the copy left on
another partition does not count. The pass records no part set of such a scope's partitions,
as for any unit it leaves for the next pass.

**The answer check before the switch.** `--apply` samples 10,000 random keys, plus 10% of
the scopes copied in its window. It compares `memory.get` as Postgres serves it with the
ClickHouse authority's answer, using 16 concurrent readers; `memory.history` reads
ClickHouse under either authority. For sampled [document heads](#document-heads) it
compares the version, revision, deleted flag, user and `access_json` with
`loom.documents FINAL`, and the chunks each head serves with those ClickHouse serves,
counting an older revision's chunks as the expected difference. A difference stops the run
before anything irreversible.

### Document heads

A document head is `pg_documents.encode_row` over the `loom.documents FINAL` row, with the
version, revision, deleted flag (`superseded_at` set) and user a commit writes, and
`committed_at` from the version's time. Its `first_committed_at` is the time of the copy,
not of the document's first version
([knowledge documents](storage-authority.md#knowledge-documents)). It records no chunks:
`chunks_revision` and
`chunks_version` stay NULL, and serving judges such a head by its revision alone ([knowledge
search](storage-authority.md#knowledge-search)). That is a lasting state, "a migrated head,
until its next write that inserts chunks", not one a later build repairs. It differs from
the ClickHouse authority in one way: a `knowledge.add` without `replace` there keeps the
older revisions' chunks served until something retires them, and after the switch those are
never served again. The runbook names this, and the answer check before the switch counts it
as expected.

A deleted head an erasure reached is left out, as a Postgres-authority erasure deletes the
head. A ClickHouse-authority erasure deletes the scope's document rows too, but first stamps
some in place (`blob_erased_at` on those whose originals it erased, and a user's erasure
`superseded_at` on another writer's versions the user's replaced), and an older build's
erasure stamped `superseded_at` in place and kept the text until
`loom erasure-re-verify --purge --resume` deletes it. So the copy leaves out a deleted head
when any chunk of its source has `doc_superseded_at` set, `blob_erased_at` is set,
`superseded_at` is later than the second of its version (a writer's tombstone takes its time
before its version), or an erasure ClickHouse still lists covers it: one of its namespace or
user, unfinished, or finished later than 60 seconds (the ledger's clock margin) before the
time the document's text was written (`ingested_at`). The pass reports the count. A head left out because
a ledger request may cover it is served as ClickHouse serves it, a source with no head, and
its delete is not reasserted by `loom reconcile` after a restore of a ClickHouse backup
older than the delete. A source tombstone `knowledge.move` wrote before this build took its
time after its version; when a second began between the two (a few microseconds of each
second), it reads as an erasure's stamp, and its head is left out and served the same way. A
deleted head with no chunk, no original and no stamp after its version, erased by a request
the ledger has expired, is copied as a writer's tombstone: a deleted head the Postgres
authority does not serve. A user's erasure blanks the user's name in the people columns of
another writer's documents without deleting them; the copy's removal takes their heads out
and the next pass copies them with the blank name. A copied head keeps a name Postgres
cannot store in base64, where no spelling matches it: while one of the user's spellings is
such a name, the removal also takes out every head holding a name in base64, and the census,
like the Postgres authority's, does not count them. That is safe: the removal runs after
the erasure's rewrite of the name and before the census, under the org's lock, and a pass
after it copies ClickHouse's blank.

The mover copies whole rows, text included, as it always has, so its capacity check prices
the peak. The first boot under the Postgres authority then runs the text copy step
(`texts_copied:knowledge_published`, `server.knowledge.app.texts_boot`): it keeps the text
of each head committed within the restore horizon as its publication's copy and stores
every head without its text, before the server serves
([knowledge documents](storage-authority.md#knowledge-documents)).

A changed scope whose org or namespace holds text Postgres cannot store refuses the pass
before any copy, naming it, and `--status` lists such scopes: leaving the scope out would
drop its memory unseen, and erasing or moving it clears the refusal. Within a scope, a
document whose key columns (`source_uri`, `user_id`) hold text Postgres cannot store, or
whose revision does not fit an `integer`, has no head under the Postgres authority either:
the copy skips it and counts it. The same holds for a catalog row `pg_datasets.storable`
refuses. Other text Postgres cannot store is kept in base64, as a commit keeps it. A live
document or a catalog row whose key text is over the bound within which a Postgres index
entry holds it uncompressed (`pg.KEY_MAX_BYTES`) may not fit: Postgres compresses an entry
before it judges its size, so no test of the text says which row it refuses. When it refuses
one, the pass refuses, naming the scope and up to five addresses with a text over that
bound, each by its first 100 characters quoted as a Python string literal, with what each
index's text over that bound holds (its address, its address and dataset, or its user id)
and the longest one's bytes, and counting the rest; a `knowledge.list` with the characters
that literal holds as its `uri_prefix` lists the documents they can be. Such a row is not
skipped, as the Postgres authority could not write its key again: every write of a document
head's key fails, a delete included, so its writer could no longer remove it, and so does a
catalog row's next version (an approval or an edit). To keep the document, it is added first
at another address, with a key that fits. A user id is the writer's own, from its token, so
where the user id is over the bound another user adds that copy, and each document the user
writes later can refuse the pass again. A source that writes the document at the refused
address is then changed or removed, as its next listing would write it back, and a
repository that writes it there leaves the path out, by a line of its ignore file
(`.loomignore` by default) or by its documents globs (`code.repo.set_documents`), as its
next commit would; deleting the document under the ClickHouse authority then clears the
refusal. A legal hold that keeps the document refuses its delete and an exclusion of its
address, and a retirement waits for the hold's release, whether a source's change or removal
or a repository's leaving the path out starts it, so the pass refuses at its scope until
then. The delete forgets the catalog rows of the version it retires, and the copy skips a
deleted head whose text is over the bound and counts it. The Postgres authority serves such
a document as ClickHouse serves it, an address with no head, deleted, and, as for a head a
ledger request may cover, `loom reconcile` does not reassert its delete after a restore of a
ClickHouse backup older than the delete. The memory copy has no such refusal yet: a memory
head whose index text is over the bound, such as one of that user, can stop the pass with
Postgres's own error, which names no scope ([Status](#status)).

### Refusals: an org unit, only added

A refusal's Postgres key is `(org, scope_kind, scope_value, user_id, kind, units, digest)`,
with no namespace, and ClickHouse's `loom.memory_refusals` is a `MergeTree` that can hold
one key twice. Only an org's deletion deletes a refusal, under either authority, and under
the ClickHouse authority it deletes the org's rows from the copy too; the Postgres authority
inserts a refusal with `ON CONFLICT DO NOTHING`. So the unit is the org, its mover rows
recorded with namespace `''`, and its copy only adds: one row per key, the earliest by
`created_at`, ties broken by the other columns, so a copy taken again picks the same row. A
key the copy holds keeps its row. Each page's insert adds, in the same transaction, the
`unmarked` hint beside each long literal whose mark neither the page nor the table holds, as
every Postgres writer of the table does ([memory consent](memory-consent.md)); a literal's
mark sorts before it, so it is in the same page or an earlier one. Verification hashes the
keys other than the hints that Postgres holds for the org and compares them with the keys
the copy read; as the copy only adds, a key Postgres holds that the read lacks is one the
server this pass read has not fetched yet (an earlier pass may have read another replica),
or one of a deleted org whose deletion has not removed it from the copy yet (the
`org_delete` worker needs `LOOM_PG_DSN` to), and the org is copied again after the torn-read
wait. Three failures in a row stop the run, naming the org and both causes, and the
fingerprint is recorded only once the whole org verified. A row whose `scope_value`,
`user_id` or another key column Postgres cannot store is skipped and counted: no write the
Postgres authority accepts can match it. Text Postgres cannot store in a column no match
reads (namespace, agent, session_id, actor, source_class) is stored as `'-'`, and the row is
counted. An org whose name Postgres cannot store cannot hold a refusal under the Postgres
authority either, and only the org's deletion clears its refusals: the pass skips the org's
refusals and goes on, counting the org apart from the changed ones, and `--status` lists it
whenever a pass reads the refusals again. A refusal whose key is longer than a Postgres
index entry holds refuses the pass, naming the org and up to five scopes and users whose key
text is over `pg.KEY_MAX_BYTES`, each once by its scope kind and the first 100 characters of
its value and of its user, quoted as Python string literals, with the bytes of its longest
key read (a long literal's `unmarked` hint, which the pass may write beside it, is one byte
longer than the literal's key), and counting the rest: the Postgres authority cannot keep
it, and a skipped refusal would let through a write it refuses. Only the org's deletion
removes a refusal, so the deployment stays on the ClickHouse authority while such a refusal
stands.

## `--precopy`

`--precopy` runs online and can repeat:

- Its first pass writes `loom.authority` as `migrating` with the deployment id, which
  binds the Postgres to this deployment.
- It runs under a ClickHouse `max_threads` cap (`--threads`, 4 by default) and reports
  rows copied per second of copying.
- For each scope, and each org's refusals, it computes the fingerprint. If that differs from
  the recorded one, it copies the unit and verifies it.
- It records each unit's fingerprint per partition, and the active part set it was read at,
  in `loom.authority_mover_scopes`.

Each pass shrinks the set of changed units (scopes, and orgs for the refusals) to those
written since the last pass.

## `--apply`

1. **Freeze.** Check that the mover may run the fence's `ALTER USER`, on a cluster `CLUSTER`
   for `ON CLUSTER`, and `INSERT` on `loom.storage_authority` for the record. Refuse unless
   the ClickHouse marker names this copy and no other: another copy's `--abort` thaws its
   freeze before it deletes its marker, and a freeze beside it could take the epoch that
   freeze recorded, which that abort would then undo. Record the next epoch on the copy's
   row, then, holding `loom.authority` `FOR SHARE` (an `--abort` that took it first leaves
   no copy to freeze for), write ClickHouse's record as `migrating` at that epoch on a
   majority of the replicas (`insert_quorum = 'auto'`, or 1 on a table with one replica,
   where `'auto'` waits out its timeout and fails), and read it back at that epoch and
   deployment. On one replica whose Keeper holds a quorum insert's state, which hides the
   write from every boot's sequentially consistent read, it refuses before it records the
   epoch, saying to add a replica back; so a ReplicatedMergeTree deployment keeps two
   replicas from the freeze until the move or its `--abort` ends, as the thaw refuses the
   same way. A run after a stop keeps a `migrating` record at the copy's epoch, and refuses
   one at another epoch, which another Postgres's `--apply` wrote. Both builds of a rolling
   upgrade already refuse to boot on an authority other than the configured one, and a CLI
   command that connects to the stores for the org it writes refuses to run, so no new
   memory writer starts.
2. **Fence.** Record on the copy's row, in a transaction of its own, Loom's user and the
   host lists it can connect from, read on every server and the same on each, once the mover
   gave the user those lists again and read them back unchanged: ClickHouse before 26.11
   lists some networks in a form it does not parse back (`::ffff:0.0.0.0/96` as
   `::ffff:/96`), and a list the lift could not give back refuses here, before the lock. A
   user with no host is refused, as a lock already. Then, in a second transaction holding
   `loom.authority` `FOR SHARE`, lock it (`ALTER USER … HOST NONE`) on every server; its
   grants stay. The record commits before the lock, so a lock that lands and then fails to
   answer (`ON CLUSTER`'s wait, the client's deadline) is given back by `--abort`, and a run
   again locks with the lists the first run recorded. Loom's clients speak HTTP, and
   ClickHouse authenticates every HTTP request, so from then on no new statement of the old
   user starts, whatever is granted to it later: an admin who runs
   `loom ch-setup --print-sql`'s grants during the move changes nothing, and `loom ch-setup`
   itself refuses while ClickHouse records `migrating`, as it would change users and grants
   under the lock; a pre-copy leaves ClickHouse's record at `clickhouse`, so `loom ch-setup`
   still runs during one. The mover checks on every replica, through `system.users`, that
   the user has no host left, then records ClickHouse's time on the copy's row
   (`fenced_at`). A statement that was running at the lock, or a native-protocol session
   opened before it, is what the wait and the switch's checks cover. Then:
   - wait out a write lease, then until no statement of the old user runs on any replica
     (`system.processes`, by `user` or `initial_user`); past a bound it refuses, naming the
     replica and the query id, and never kills one;
   - require `system.asynchronous_inserts` to be empty on every replica;
   - sync the replicated copied tables on the server the mover reads.
3. **Delta.** Check the mutation and erasure preconditions, then run one fingerprint pass
   per table. Copy again and verify every unit that changed since its last verification.
   Copy the window-only tables, then run the answer check.
4. **Switch.** Check on every replica that the old user still has no host, that no statement
   of it runs, and, after `SYSTEM FLUSH LOGS`, that `system.query_log` holds none of it
   since `fenced_at`; a replica without the log refuses. Then, in one Postgres transaction,
   write `loom.authority` as `postgres` at the epoch after the freeze, seed
   `scope_generations` from the journal floors the copies wrote, each at its namespace's
   highest seq, set each floor's `through_at` to the switch time, and truncate the mover's
   table. The journal holds no migrated revision, and the floor says so: an admission's gap
   that reaches below it is not cleared from the journal, and a reconcile after a ClickHouse
   restore to a point before the switch republishes every head ([the
   journal](storage-authority.md#the-journal-and-the-vector-stage)). After that:
   - write ClickHouse's record as `postgres` at the same epoch;
   - drop the old user on every server (`DROP USER IF EXISTS`). A session of it still open
     then fails on its next statement instead of writing through the ClickHouse authority's
     path.
5. The operator starts the deployment configured for the Postgres authority, with the
   second ClickHouse user's credentials.

**After a crash**, the operator runs `--apply` again. Steps 1-3 are idempotent. Step 4
reads `loom.authority` first. If that already says `postgres`, it only writes ClickHouse's
record.

**An idempotent write in flight at the fence.** A write whose memory insert landed before
the fence and whose idempotency row the fence refused answers as stored, and a retry runs it
again on the Postgres authority. This is the ClickHouse authority's own rule for any
idempotency row whose insert fails.

**`--abort`** undoes a move that has not switched. It refuses when ClickHouse or Postgres
records `postgres`, when `loom.authority` names another deployment, when ClickHouse records
`migrating` at an epoch this Postgres's copy did not freeze, or this Postgres holds no
pre-copy (another Postgres's `--apply` froze it), and when the ClickHouse marker names a
copy this Postgres does not hold, or several copies none of them its own; of several, it
undoes its own and leaves the others. A Postgres without Loom's tables holds nothing to
undo. It checks only the settings it needs (the ClickHouse authority configured and
`LOOM_PG_DSN`), and holds the pass lock, so no `--precopy` or `--apply` runs beside it on
this Postgres. Before it changes anything, it reads which replicas step 2 lifts the fence on
and step 4 waits for, refusing when `loom.memory` has more ReplicatedMergeTree replicas than
the servers it would read (no cluster configured on several servers, or one that lists
fewer), checks the mover's grants, with `ALTER USER` and on a cluster `CLUSTER` when the
copy's row records a fence, and `INSERT` on `loom.storage_authority` when it records a
freeze, refusing, as the freeze does, a thaw still to write on one replica whose Keeper
holds a quorum insert's state, then runs step 4's read once, so a replica down or a login
the replicas refuse stops it there, and runs step 4's delete once for a copy id no row
holds, so a profile or a replica that would refuse it (read-only, or without its Keeper
session, which still answers reads) stops it there too; a missing grant, or a statement that
ClickHouse refuses or does not answer, refuses with nothing changed. It applies no Postgres
migration, which could build an index on a full copy, or fail on a full disk, before the
copy empties. Then:

1. in one Postgres transaction, it truncates every copied table, the derived ones, the
   mover's scope rows, and `erased_messages` and `speaker_erasure_items` (empty before the
   switch, their rows reference the erasure ledger), each that exists (a Postgres an earlier
   build bound lacks the later ones, which hold nothing to undo), and records `aborting` in
   `loom.authority`, which keeps the deployment's id, refusing, with nothing changed, if
   this Postgres holds another copy than the one it read first, or if the copy's row records
   a freeze or a fence its first read did not (an `--apply` beside it). It waits for the
   record's lock without a bound, until no removal from the copy holds it: one that starts
   while it waits goes ahead of it, so removals that keep overlapping hold it back. It waits
   at most 5 s for each table another session holds, such as a dump, as every erasure step,
   redaction, privacy purge and org deletion waits on the record meanwhile: past that it
   refuses with nothing changed. An erasure step, a redaction, a privacy purge or an org
   deletion that meets the copy from then on fails closed, saying the abort has not
   finished, and the erasure's step, the privacy purge (its records left `removed` for the
   worker's next walk) and the org deletion retry: an org deletion that fails three passes
   in a row goes stuck, and `loom org erase` runs it again once the abort has finished;
2. if the fence ran, it gives the old user back exactly the host lists the fence recorded,
   on every server, and checks them on every replica through `system.users`, refusing while
   one differs;
3. if the copy's row records a freeze, it writes `clickhouse` at the epoch after it on a
   majority of the replicas (`insert_quorum` as the freeze writes it) and reads it back, so
   the deployment boots on the ClickHouse authority again. It writes also while ClickHouse
   still reads the record from before the freeze, as a freeze whose write did not answer can
   land later and the later epoch outranks it; a record above the freeze is a run before's
   thaw, and `migrating` at another epoch refuses. Then it clears the fence and the freeze
   from the copy's row;
4. it deletes the copy's marker row on every replica, whether or not it read one (a pass
   that lost its lock may have written it since, and on several replicas a row short of its
   quorum is one the wait reads and an erasure, a redaction, a privacy purge or an org
   deletion does not), leaving a marker another Postgres's first pass wrote meanwhile, and
   waits until no replica reads it, through the configured cluster when it lists several
   servers, else the one a Replicated database is named after, which logs in with the
   database's cluster credentials as the view cutover does. Otherwise, on one server or on
   ClickHouse Cloud's `Shared` database with no cluster configured, it reads the connected
   server with sequential consistency, which loads the parts the delete left. A run again
   waits again. The delete waits for a row short of its quorum to reach it. A replica still
   reading it past the wait is named; a delete or a read that a replica does not answer, or
   that times out, refuses with the error, and the run again goes on. Erasures, redactions,
   privacy purges and org deletions then leave the copy alone;
5. it deletes the copy's row, its id with it, and `loom.authority`, leaving the Postgres
   empty, then reads ClickHouse's record once more: a `migrating` record there is another
   Postgres's `--apply`, which froze the deployment after the first read or after the marker
   went, and it refuses, naming it, instead of reporting the deployment back on ClickHouse.

The copy goes before the marker, so no moment passes in which an erasure, a redaction, a
privacy purge or an org deletion skips a copy that still holds memory. The fence and the
freeze go before the marker too: while it stands, another Postgres's first pass and
`--apply`'s freeze refuse, so no other `--apply` can freeze the deployment, at this copy's
epoch or any other, or fence Loom's user, before they are undone. A deployment that boots on
`clickhouse` once the thaw lands finds its erasures, redactions, privacy purges and org
deletions failing closed until the marker goes. Once the copy's row no longer records them,
a run again leaves the fence and the freeze alone, so it never undoes another Postgres's.
Each step can repeat: after a crash the operator runs `--abort` again, and it resumes from
the state it finds. Once the record reads `aborting`, it checks the record's deployment
against ClickHouse's and no longer checks the marker, as a first pass on another Postgres
may have marked its own copy since, and deletes only its own copy's row. A `--precopy` and
`--status` refuse the Postgres a stopped `--abort` leaves until `--abort` has run to the
end, and say to run it again only when the record names their own deployment: another
deployment's they refuse as a wrong `LOOM_PG_DSN`. When the copy's Postgres is gone, neither
command can run on it, and every erasure, redaction, privacy purge and org deletion fails
closed while the marker names the copy: the operator deletes the marker's row by its copy
id, as for two markers. After a freeze, the operator also inserts `clickhouse` into
`loom.storage_authority` at the epoch after the freeze's, with the thaw's quorum
(`insert_quorum = 'auto'` and `insert_quorum_parallel = 0`, or `insert_quorum = 1` where the
table has one replica), and reads it back with `select_sequential_consistency = 1`, as every
boot reads the record: after the freeze's quorum insert, such a read misses an insert
without a quorum. After a fence, the operator gives Loom's user back the host lists the
runbook had them record. The user's host lists go back before the record, so a deployment
that boots on `clickhouse` again finds its user able to connect.

## The offline switch

`loom authority switch` (`server/cli/authority_switch.py`) switches a deployment whose
every process is stopped, so nothing writes while it copies and it needs no fence: no
ClickHouse user of its own and no user swap. `loom deployment move --to-postgres` runs it
([deployment moves](deployment-moves.md)); it runs under the ClickHouse authority with
`LOOM_PG_DSN` naming the target, as `--precopy` does, and like `loom migrate` enrolls no
provider participant, whose retirement compares the recorded authority with the configured
one. In order:

1. **Checks.** The mover's settings checks, no live process of any build, no erasure
   that will still run (queued, in progress, or failed short of abandoned), no org of
   the deployment's own directory (with no router) suspended or being deleted, and none
   deleted unless `--forget-deleted-orgs` (`UNSETTLED_ORGS`, which
   `loom deployment move` reads before it copies), no unfinished document ingestion, no
   TTL on the memory tables; it waits out the mutations of the tables step 5 reads, as
   each pass waits out those of the tables it reads (an erasure's on `loom.documents`).
   Nothing reads that directory under the Postgres authority, so each such org would
   serve again, one an absorb gave to another deployment too. A deleted org stays
   deleted, but Loom keeps no list of the tokens it minted, so an unexpired token of one
   would serve again: the flag is the operator's word that they are revoked
   (`loom revoke-token --subject <name> --org <org>` takes an org the directory holds).
   Nor is the name held back afterwards: a token minted for it after the switch (by
   `loom mint-token`, or from an identity provider's org claim) serves as a new org.
2. **Bind and mark**, as a first `--precopy` pass does, under its pass lock, which the
   switch holds through step 4: another `loom authority` command that takes the lock
   refuses meanwhile, `--abort` among them. Under the lock it reads ClickHouse's record
   again and refuses unless it is the one the checks read, since an `--abort` may have run
   between the two. It reads the epoch Postgres records for the run.
3. **Freeze.** ClickHouse records `migrating` at the next epoch, so a process that starts
   refuses.
4. **The copy.** `--precopy`'s pass copies and verifies every unit that changed: a scope's
   memory heads and journal floor, document heads and dataset catalog rows, and an org's
   refusals. Passes run until one leaves none for the next.
5. **One Postgres transaction.** It locks `loom.authority`, refuses unless it still holds
   the epoch the run read at the bind, fills three tables that must be empty and updates
   the rows the copy and the mover left:
   - `idempotency`, the stored answers unexpired at the read, as `done`, each with the
     namespaces and roles its replay checks (`handler_checks`) and the namespaces its
     handler served from and the mirrored documents it served, which a replay records
     under the resend's run (`served_namespaces`, `served_items`), and whether its call
     touched a labelled row (`touched_labelled`: true, or null for one that touched none),
     which keeps the payload out of the ledger row of a resend after the switch; plain for
     the first boot to seal; one whose body, checks, served namespaces or documents
     Postgres cannot store is left out, and a retry of its key runs the op again; the read
     turns the query condition cache off, as a replay's does;
   - `erasure_ledger`, the ended requests (completed or abandoned) in the ledger's days,
     with what a replay after a ClickHouse restore erases by: a namespace erasure's
     reach plan (`detail`, without its owner notices) and the person hashes a user
     erasure pinned (`person_hashes`);
   - `scope_generations` at each namespace's journal floor, which the copy wrote at its
     last head's seq;
   - each floor's `through_at` (`memory_journal_floor`) at the switch time, since the
     journal holds no migrated revision;
   - `loom.authority` as `postgres` two epochs above the deployment's, and the mover's
     tables emptied.
6. **Switch.** ClickHouse records `postgres` at that epoch.

The freeze, the switch and the thaw below each write ClickHouse's record on a majority of
the replicas (`insert_quorum`, as `--apply`'s freeze writes it), so a process that boots
afterwards reads it with sequential consistency. The switch checks that quorum, and the
marker's on a first pass, before it changes anything, and the abort before it moves
Postgres's record, as `--precopy` does.

A run cut off before step 5 commits runs again from the bind and copies only the scopes
that changed; after it, it writes step 6 alone, and without `--apply` says that step 6 is
left to write. Once step 6 is written, `loom migrate` under the Postgres authority runs
the first boot's one-time steps (`boot.carry_moved_queues`): with the erasure ledger in
Postgres they leave out the scopes of the erasures it holds open.

`loom authority switch --abort` undoes a frozen switch while Postgres has not taken the
authority. Under the pass lock, it locks Postgres's record, refuses `postgres` there, moves
the record to the epoch above the freeze and commits; then ClickHouse records `clickhouse`
at that epoch. A step 5 that waited on the record finds the epoch moved and refuses, and
one that committed first leaves `postgres`, which the abort refuses, so ClickHouse never
holds both records at one epoch. The copy stays bound and marked for a later switch, which
copies only what changed: the deployment's erasures, redactions, privacy purges and org
deletions reach it, so they need `LOOM_PG_DSN` until `loom authority migrate --abort`
empties it and deletes the marker. That command does not thaw a switch's freeze, which the
copy's row does not record: on a `migrating` record it refuses until the switch's own
`--abort` has run. The abort refuses a Postgres that holds no switch of the deployment:
when the copy's Postgres is gone, the operator deletes the marker's row and records
`clickhouse` above the freeze by hand, as after a freeze whose copy's Postgres is gone
([`--apply`](#--apply)).

## The window

The window is the freeze, the fence wait, one fingerprint `GROUP BY` per table, and the copy
of the changed units. The fingerprint reads no content bytes and skips partitions whose part
set did not change, so its cost follows the changed partitions, not the content. The target
is 15 minutes at a billion heads, when at most 1% of scopes changed since the last pre-copy
pass; `--apply`'s build measures it on a synthetic deployment before it ships. The runbook
has the operator run pre-copy passes until the changed-unit count predicts a window inside
the budget; `--status` prints that prediction. A full verification of every scope never runs
inside the window.

## After the move

The deployment runs on the Postgres authority. Its ClickHouse record says `postgres`, so
a build configured for the ClickHouse authority refuses to boot on it.

The ClickHouse authority stays supported, and `clickhouse` stays the default value of
`LOOM_STORAGE_AUTHORITY`: no release removes its path. A deployment on ClickHouse alone,
including [Loom Lite](loom-lite.md), keeps running on it. A deployment moves when it
wants the Postgres write path at its scale
([why two stores](storage-authority.md#why-two-stores)).

## Observability and runbook

The runbook's order:

1. backups;
2. this build on every replica, with `LOOM_PG_DSN` set to the mover's Postgres: once the
   marker is set, every removal from the copy on a replica without it fails after the
   ClickHouse work it follows. A redaction answers an error; every other removal fails its
   step, batch, turn, pass or command, to be run again, except an erasure's, which after the
   recovery worker's attempts stays failed until
   `loom erasure-re-verify --org <org> --resume` runs it again, and an org deletion's, which
   after three failed passes stays stuck until `loom org erase --org <org>` runs it again;
3. the second ClickHouse user, created before the first `--precopy`, which refuses without
   it: an administrator creates it and runs the grants `loom ch-setup --print-sql` prints
   for it;
4. pre-copy passes;
5. stop the deployment, close every native-protocol session as Loom's user, and record its
   host lists (`SHOW CREATE USER`), which give it back its hosts by hand if the copy's
   Postgres is lost;
6. `--apply` (not in this build; see [Status](#status)).

From the first `--precopy` until the move ends: no grant to Loom's ClickHouse user, and no
change to its host list. The fence's lift and `--abort` give back the lists the fence
recorded, and a privilege that changes users would let the user give itself its hosts back.

After the switch, a document's older revisions that a `knowledge.add` without `replace` kept
serving are served no more ([document heads](#document-heads)).

`--status` refuses a Postgres the mover has not bound to this deployment, and prints the
changed-unit count per table (scopes, or orgs for the refusals), the last pass's rate and
the predicted window. A `--precopy` pass prints the scopes and orgs it copied and the scopes
and orgs left for the next pass, the deleted document heads it left out, the rows Postgres
cannot store or may not index, the orgs whose name Postgres cannot store (whose refusals it
skips) and the refusals it read with such text in a column no match reads (that column
stored as `'-'` where new), and records an `authority.migrate.precopy` event in
`loom.agent_events` with those counts, whose copy rate `--status` reads.
