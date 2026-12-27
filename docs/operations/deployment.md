# Deployment

Loom is one server image plus ClickHouse (and Postgres, under
`LOOM_STORAGE_AUTHORITY=postgres`), with the document extractor service as an image of
its own ([container images](#container-images)). The server image serves HTTP, MCP and
the dashboard, and runs the background workers. Its containers keep no durable state of
their own, so you can replace or add them freely: ClickHouse holds Loom's data, uploaded
document originals included unless their bytes are kept in an S3-compatible bucket
([where originals are stored](../features/knowledge.md#where-originals-are-stored)).
Under the
[Postgres memory authority](../architecture/storage-authority.md#why-two-stores),
Postgres holds live memory and knowledge state. The code index keeps bare git mirrors on
disk, a cache of the remotes ClickHouse records. A deployment moves with ClickHouse (and
Postgres, under that authority), its env config, `LOOM_JWT_SECRET`, the sealing root and,
while rows name objects in it, the document bucket
([moving a deployment](./backup-and-recovery.md#moving-a-deployment)). The compose files
under `dev/` are the supported production files. Every setting named here is in the
generated [configuration reference](../reference/configuration.md).

## Deployment ladder

Each rung keeps the previous one's image and schema. What changes is where ClickHouse
lives and how many containers run. The installed stack and the local stack from a clone
run the document extractor beside Loom; the rungs below them do not, so point
`LOOM_DOCUMENT_EXTRACTOR_URL` at one you run ([container images](#container-images)).

| Rung                          | Start it with                                                                                          | ClickHouse                                         | Use for                                   |
| ----------------------------- | ------------------------------------------------------------------------------------------------------ | -------------------------------------------------- | ----------------------------------------- |
| Installed stack               | `install.sh` → `compose.yaml`                                                                          | bundled container, a self-managed server, or Cloud | evaluation, a single host                 |
| Local stack from a clone      | `loom up` or `make dev` → `compose.yaml` + `dev/docker-compose.dev.yml`                                | bundled container (`loom-ch`)                      | development                               |
| Web and workers apart         | `make dev-cloud` → `dev/docker-compose.cloud.yml`                                                      | a self-managed server or Cloud                     | teams; the production shape               |
| N identical replicas          | `dev/docker-compose.replicas.yml`: replicas behind nginx, rolled one at a time                         | a self-managed server or Cloud                     | scale-out, rolling restarts and upgrades  |
| Zero-downtime pair (optional) | `./redeploy.sh`: two projects of `dev/docker-compose.colour.yml` behind `dev/docker-compose.proxy.yml` | a self-managed server or Cloud                     | deploys with no refused-connection window |

Sizing (web replicas, uvicorn processes, the workers container) is in
[failure and recovery](../architecture/failure-and-recovery.md), driven by the metrics in
[monitoring](./monitoring.md#what-to-alert-on).

## Choosing the ClickHouse

`compose.yaml` is the one shipped stack. Its `clickhouse` service runs under the
`bundled` Compose profile, so `COMPOSE_PROFILES` in `.env` decides the target:

| Target                      | Install                                                                                                                               | `.env`                                           |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------ |
| Bundled container (default) | `curl -fsSL …/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh`                                              | `COMPOSE_PROFILES=bundled`, no `LOOM_CH_*`       |
| Self-managed server         | `curl -fsSL …/install.sh -o loom-install.sh && sh loom-install.sh --clickhouse http://loom@ch.example.com:8123 && rm loom-install.sh` | `COMPOSE_PROFILES=` and `LOOM_CH_*` from the URL |
| ClickHouse Cloud            | `curl -fsSL …/install.sh -o loom-install.sh && sh loom-install.sh --clickhouse https://loom@<host>:8443 && rm loom-install.sh`        | `COMPOSE_PROFILES=` and `LOOM_CH_*` from the URL |

Run each of these from a directory only you can write to
([quickstart](../getting-started/quickstart.md#fast-path-released-image-no-clone)).
`curl -fsSL …/install.sh -o loom-install.sh && sh loom-install.sh --bundled && rm loom-install.sh`
switches an install back to the bundled container.

- **A Keeper.** The server needs one. Without it `loom ch-setup` stops and prints how
  to add one; `--bundled` switches the install to the bundled ClickHouse instead.
- **The user.** Give Loom a user of its own (`loom` above) rather than an admin such
  as Cloud's `default`, which would let Loom manage every database and user on the
  service. The URL must name one.
- **The URL.** `http://` defaults to port 8123, `https://` to 8443 and TLS.
  Percent-encode `@`, `:`, `/` and `%` in the user or password; an empty password is
  `user:@host` or `LOOM_CH_PASSWORD=`. `LOOM_CH_URL` works in place of `--clickhouse`.
  A server on the Docker host is `host.docker.internal`: `localhost` inside the
  container is the container itself.
- **The password.** Set `LOOM_CH_PASSWORD`, or answer the prompt, which does not echo;
  one in the URL works too, but `ps` and the shell history see it. It is written only to
  `.env`, which is mode 600, double-quoted with `\`, `"` and `$` escaped so Compose reads
  it back exactly. That `.env` is for Compose: run Loom commands through
  `docker compose --project-directory ~/.loom run --rm loom loom …`, not by pointing a
  checkout's `LOOM_ENV_FILE` at it, which reads the escapes differently.
- **Setup.** With a server of your own the installer runs `loom ch-setup` before it
  starts Loom. By default it creates the `loom` database and the read-only `loom_reader`
  user (below), and checks the version and the grants. For [replicated MergeTree
  tables](#replicated-mergetree-tables), create both databases first. Run setup again with
  `docker compose --project-directory ~/.loom run --rm loom loom ch-setup`; what is
  already in place is left alone. A `loom_reader` whose profile or grants differ from what
  `ch-setup` gives it is rebuilt to exactly that (SELECT on `loom.*` only, the current
  caps), so a role, grant or `REVOKE` an admin adds to it does not survive a rerun; the
  installer reruns `ch-setup` on every install and upgrade. An existing `loom_reader` is
  replaced only when it has the shape `ch-setup` gives it (a password user on the settings
  profile of its own name) and logs in with `LOOM_CH_PASSWORD`; anything else of that name
  is left alone.
- **Without admin rights.** When the user cannot create the database, read the system
  tables the migrations read, hold the `loom_telemetry` grants the migrations need, or
  create the reader or its settings profile, `ch-setup` stops and prints the SQL for an
  admin, with the password as a placeholder. `loom ch-setup --print-sql` prints it
  without connecting. The SQL grants the Loom user everything the admin holds on
  `loom.*` and on `loom_telemetry.*` through `GRANT CURRENT GRANTS` (ClickHouse Cloud does
  not accept `GRANT ALL`), `SELECT` on the system tables Loom reads, and
  `READ ON REMOTE`, which `clusterAllReplicas` needs to ask every replica for its version
  (a self-managed server shows it as `REMOTE` in `SHOW GRANTS`; writes through `remote()`
  are still refused). It creates the reader with `OR REPLACE`, so check that no other
  account has that name; `ch-setup` running the SQL itself refuses one it cannot prove is
  Loom's.
- **Other users' queries.** Loom reads `system.query_log` for each request's cost and
  `system.processes` to see whether its own statements are still running, so the Loom
  user sees every user's past and running queries on that server, literals included. On
  a server Loom shares, a self-managed admin can keep both to Loom's own:
  `CREATE ROW POLICY loom_own ON system.query_log, system.processes USING user IN ('loom', 'loom_reader') TO loom`;
  ClickHouse Cloud does not allow row policies on system tables.
- **Log retention.** A self-managed server keeps the rows of `system.query_log`,
  `system.text_log` and the other logs [log retention](#log-retention) names until you
  set a TTL on them.
- **Switching.** Run the install command again with `--clickhouse` (the table above) to
  move an install to your own server; Loom starts on an empty `loom` database there. The
  bundled container keeps running on its old volume until you stop it (the installer
  prints the command); copy the data first with
  [backup and restore](./backup-and-recovery.md) if you need it.

Every boot runs the same checks before it connects (the oldest replica's version, the
database, the grants, a Keeper) and stops with one line naming the fix. Every Loom process
is checked, on every boot, for `CREATE TABLE`, `CREATE VIEW`, `ALTER TABLE`,
`ALTER VIEW`, `DROP TABLE`, `DROP VIEW`, `INSERT`, `SELECT`, `OPTIMIZE`, `TRUNCATE` and
`SYSTEM REFRESH VIEW` on `loom.*`, with boot migrations on or off: besides the migrations,
it sets retention TTLs, compacts, rebuilds provider tables, refreshes the code views after
a purge and waits on the spend rollup's refresh in a user erasure
([cost budgets](../architecture/cost-budgets.md#erasure)), and waits on the spelling
roll-up's refresh in every erasure.
`GRANT CURRENT GRANTS ON loom.*` from an admin covers all of them. The process that
migrates also needs `CREATE DATABASE`, `CREATE TABLE`, `CREATE VIEW`, `INSERT` and
`SELECT` on `loom_telemetry.*` (`GRANT CURRENT GRANTS ON loom_telemetry.*`), the database
of the request SLI rollup. Only the replica-version and system-table reads and the
`loom_telemetry` grants, which only migrations need, relax while nothing is pending or
when boot migrations are off. A server that does not migrate warns without `SELECT` on
`loom_telemetry.*`: `/v1/admin/schema.status` then reports the rollup missing, the view
refresh gauges leave its refresh out, and `loom.sli.rollup_lag_s` and
`loom.sli.rollup_missed_rows` are never reported, so `LoomSliRollupMissedRows` cannot fire.
`loom doctor` reports the checks as `clickhouse_preflight`, and the oldest replica's
version against Loom's floor as `clickhouse_version`.

### Local stack from a clone

`loom up` (or `make dev`) creates `.env` from `.env.example` (or gives an existing one
without an extractor token one and, with auth off, an existing one without a sealing root
its `LOOM_JWT_SECRET` as one, which keeps what the stack stored opening) and
`deploy/clickhouse-config/named_collections.xml` from its template, then runs:

```bash
docker compose --env-file .env -f compose.yaml -f dev/docker-compose.dev.yml --profile bundled up -d --build
```

The override builds the image from the checkout and pins Loom to the bundled ClickHouse,
because a checkout's `.env` also serves `make server` on the host. Compose reads the
`.env` beside the first `-f` file, here the root one; `--env-file .env` only says so
explicitly.

| Service      | Container        | Ports                          | Role                                                                                                |
| ------------ | ---------------- | ------------------------------ | --------------------------------------------------------------------------------------------------- |
| `clickhouse` | `loom-ch`        | `8123` (HTTP), `9000` (native) | ClickHouse OSS (pinned image), database `loom`, user `loom`, password `loomdev`.                    |
| `loom`       | `loom-server`    | `7777`                         | HTTP, MCP, the dashboard and the background workers in one process, built from the `Dockerfile`.    |
| `extractor`  | `loom-extractor` | none                           | The document extractor service, built from `extractor/Dockerfile`, on a network only `loom` shares. |

The bundled ClickHouse starts with the files in `deploy/clickhouse-config/`:

| File                                    | Why                                                                                                                     |
| --------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- |
| `lemmatizers.xml` + `deploy/lemmagen3/` | The English lemmatizer for ad-hoc `lemmatize('en', …)` queries. Loom lemmatizes in Python.                              |
| `nlp_user_settings.xml`                 | The `loom_reader` user and profile (below), the per-tenant quota, and the experimental NLP and AI SQL flags.            |
| `keeper.xml`                            | An embedded single-node Keeper, so the `KeeperMap` tables work.                                                         |
| `system_logs.xml`                       | The system logs that [log retention](#log-retention) names keep 30 days; `text_log` from Information up.                |
| `named_collections.xml`                 | Named collections for ClickHouse's `ai*` SQL functions. Git-ignored; defines none as shipped; keys come via `from_env`. |

- **Read-only user.** Loom runs the reads a caller shapes (`code.grep`, a patterned
  `code.search`, `memory.aggregate`, `memory.record.query`, `run.reliance`,
  `run.revision_runs`, `run.compare_revisions`) as
  `LOOM_CH_READER_USER`, which `compose.yaml` and the local stack set to `loom_reader`
  (set it in `.env` for `dev/docker-compose.cloud.yml`), so none of them can write,
  change schema or grant. It has SELECT on `loom.*` only (it cannot read
  `system.query_log`) and a read-only profile whose time, memory and rows-read caps each
  have a ceiling no statement can raise and a floor no statement can go under (time:
  0.05 s, `code.grep`'s statement floor), not even with a `SETTINGS` clause. Its password
  is `LOOM_CH_PASSWORD`. The bundled server defines it in `nlp_user_settings.xml`;
  `loom ch-setup` creates the same user and profile with SQL on any other server, from
  the current `LOOM_CH_CALLER_SHAPED_*` values. Raising one of those settings on the
  bundled server needs the XML profile raised too. Elsewhere, so no read fails on the
  profile's bounds in between: to raise a cap, change `.env`, re-run `ch-setup`, then
  recreate Loom (`up -d --force-recreate loom`); to lower one, change `.env`, recreate
  Loom, then re-run `ch-setup`. After
  changing `LOOM_CH_PASSWORD`, which the reader shares, drop the reader
  (`DROP USER loom_reader; DROP SETTINGS PROFILE loom_reader`) and re-run `ch-setup`: it
  replaces only a reader that logs in with the current password. The server probes the
  user at boot; `/v1/health` and `loom doctor` report `ch_reader_user_failing` when
  ClickHouse refuses it; before migrations have created `loom.memory` the probe reports
  nothing, and `loom doctor` says the reader user was not probed. Set empty
  (`LOOM_CH_READER_USER=` in `.env`), `ch-setup` makes no reader and the reads run as
  `LOOM_CH_USER`.
- **Ports.** If `8123` or `9000` is taken, set `LOOM_CH_HOST_PORT` or
  `LOOM_CH_NATIVE_HOST_PORT` in `.env`. These are compose variables for the host side
  only; containers always talk to `clickhouse:8123`.
- **Volumes.** `loom-ch-data` (ClickHouse) and `loom-code-repos` (the git mirrors).
  `make down` keeps them; `make down-all` deletes them.
- **No external systems.** The local stack runs no Langfuse or ClickStack;
  the erasure steps for them do nothing until configured.
- **From source.** `make server` runs uvicorn on `:7777` with reload against the
  ClickHouse `.env` names (localhost:8123 when unset). Build the dashboard first with
  `make frontend-build`, or its pages return 503. Contributor setup is in
  [local development](../development/local-development.md).

### Web and workers apart

```bash
cp .env.example .env    # then set LOOM_CH_*, auth and providers (below); COMPOSE_PROFILES=
make dev-cloud
```

`dev/docker-compose.cloud.yml` builds the image from the checkout and runs two
containers from it against the ClickHouse in `.env` (run `loom ch-setup` against it once):

| Container      | Role                                                 | Key environment                                                                   |
| -------------- | ---------------------------------------------------- | --------------------------------------------------------------------------------- |
| `loom-server`  | web tier on `:7777`: HTTP, MCP, the dashboard        | `LOOM_BACKGROUND_WORKERS=off`                                                     |
| `loom-workers` | background workers; `/v1/health` on internal `:7778` | `LOOM_BACKGROUND_WORKERS=auto`, `LOOM_WEB_WORKERS=1`, `LOOM_SERVES_TRAFFIC=false` |

A long worker pass never shares an event loop with client requests, so it cannot show up as
request latency. A single container gets the same: its lease holder runs the workers in a
child process ([N identical replicas](#n-identical-replicas)). Both containers read the same
`.env` and mount the same `var/code_repos` directory, so on one host they share the git
mirrors. Documents, keys and the workers lease are in the deployment's stores, so replicas
on other hosts need not share that directory: each keeps its own mirrors, and the mount only
keeps them across a restart. `LOOM_SERVES_TRAFFIC=false` keeps the workers container out of
the replica count the rate limits are divided by. Whichever boots first applies pending
migrations ([upgrades](./upgrades.md#how-migrations-run)).

## How settings are read

- Every setting is an environment variable `LOOM_<FIELD>`. Provider keys keep their own
  names (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`). The server reads them
  once at startup; a change needs a restart.
- A setting marked live also takes a deployment-wide override (`loom settings set`, the
  dashboard), which wins over the environment and every file and applies within seconds
  without a restart ([runtime settings](./runtime-settings.md)).
- `.env` in the working directory is read by default. `LOOM_ENV_FILE` names another
  file; an empty value reads none. `.env.example` is the commented template.
- Settings that are not secrets can also go in a YAML settings file, the path
  `LOOM_SETTINGS_FILE` names (`loom.example.yaml`, generated, lists every setting at its default,
  `schemas/loom-settings.schema.json` its schema). The environment and `.env` win over
  it. A secret, a key given twice, an unsupported `version` or a value of the wrong
  type or outside its bounds (also one the environment overrides) stops the server
  at startup; a name no setting has is logged and ignored, so a replica of the previous
  build starts on a file that names a new setting. `LOOM_SETTINGS_FILE` can be set in
  the environment or in `.env`. Under compose it names a path inside the containers:
  mount the file into every Loom service, or they refuse to start on a file that does
  not exist. In `compose.yaml`, add `./loom.yaml:/app/config/loom.yaml:ro` to the
  `loom` service's `volumes:`. In `dev/docker-compose.cloud.yml`, add
  `../loom.yaml:/app/config/loom.yaml:ro` (its relative paths resolve from `dev/`) to
  `x-loom-common`'s `volumes:`, which both services share; a `volumes:` key on one
  service replaces that list rather than adding to it.
- The compose file's `environment:` wins over `.env`. `dev/docker-compose.dev.yml` pins
  the ClickHouse connection and `LOOM_SELF_SIGNUP=open`, so those lines in `.env` do
  nothing on the local stack. `compose.yaml` and `dev/docker-compose.cloud.yml` take
  them from `.env`.
- Validate before every start. This catches quoting errors in JSON-valued settings
  without starting anything:

  ```bash
  docker compose --env-file .env -f dev/docker-compose.cloud.yml config >/dev/null
  ```

- `/v1/health` and `loom doctor` report the resolved providers, the identity mode and
  every configuration problem with its fix.

## Required environment

A deployment anyone else can reach needs at least:

```bash
LOOM_CH_HOST=...
LOOM_CH_PORT=8443                  # 8123 for plain HTTP to a self-managed server
LOOM_CH_USER=...
LOOM_CH_PASSWORD=...
LOOM_AUTH_REQUIRED=true
LOOM_IDENTITY_PROVIDER=trust-network        # or gateway
LOOM_JWT_SECRET=<32+ random bytes>          # python -c 'import secrets; print(secrets.token_urlsafe(32))'
LOOM_SEALING_SECRET=<32+ random bytes>      # another draw: never the LOOM_JWT_SECRET value
LOOM_PLATFORM_ADMINS=alice                  # SSO emails, or login handles once their account exists
LOOM_REQUIRE_REAL_PROVIDERS=true            # a fake provider or a keyless LLM makes /v1/health degraded
# providers: see below
```

### ClickHouse connection

| Variable           | Default     | Set it to                                                                            |
| ------------------ | ----------- | ------------------------------------------------------------------------------------ |
| `LOOM_CH_HOST`     | `localhost` | Your service, outside the local stack.                                               |
| `LOOM_CH_PORT`     | `8123`      | `8443` for ClickHouse Cloud or any HTTPS endpoint.                                   |
| `LOOM_CH_SECURE`   | unset       | `true` for HTTPS on a port other than `8443` (unset infers TLS from the port).       |
| `LOOM_CH_USER`     | `loom`      | A user that may create tables in Loom's database. Cloud's default user is `default`. |
| `LOOM_CH_PASSWORD` | `loomdev`   | A real password. The default is a development placeholder.                           |
| `LOOM_CH_DATABASE` | `loom`      | The database Loom's schema lives in; set it before the first migration, see below.   |

`LOOM_CH_DATABASE` names the database that holds every table, view and the migrations
ledger, and `LOOM_CH_TELEMETRY_DATABASE` (default `loom_telemetry`) the one that holds
the telemetry Loom derives from its own tables. Statements and migrations are written
against `loom.<table>` and `loom_telemetry.<table>`, and Loom maps both names to these
settings where each statement reaches ClickHouse (`server/core/ch_names.py`); the
KeeperMap tables' Keeper paths move with the schema (`/<database>/task_leases`). Two
deployments can share one ClickHouse service with a database pair each.

Choose the names before the first migration. A new name points Loom at an empty schema,
so while a Loom schema exists in `loom`, a server or worker process, migrating or not,
refuses to start when the named database does not exist or holds tables but no Loom
ledger. To start a second schema on
purpose, create its database empty first. A renamed schema names its own
`LOOM_CH_TELEMETRY_DATABASE`. Names start with a letter or `_`, hold letters, digits, `_`
and `-`, and are never
`default`, `system`, `information_schema`, or a name the schema uses for a table or an
alias (`memory`, say), which Loom could not tell from a database in the DDL it reads
back.

### Identity and authentication

| Variable                 | Default                                | Set it when                                                                                                             |
| ------------------------ | -------------------------------------- | ----------------------------------------------------------------------------------------------------------------------- |
| `LOOM_AUTH_REQUIRED`     | `true` (the stock `.env` sets `false`) | Keep `true` for anything other people can reach.                                                                        |
| `LOOM_IDENTITY_PROVIDER` | empty (inferred)                       | Always, in a deployment: `trust-network` or `gateway`. `single-user` turns auth off whatever `LOOM_AUTH_REQUIRED` says. |
| `LOOM_SELF_SIGNUP`       | `off`                                  | `open` enables browser sign-up in the dashboard; a non-loopback bind needs `LOOM_IDENTITY_PROVIDER=trust-network` too.  |
| `LOOM_SELF_SIGNUP_ORG`   | `dev`                                  | You want signed-up accounts in your own org.                                                                            |
| `LOOM_DEFAULT_NAMESPACE` | `local`                                | Choosing where a `single-user` call naming no namespace lands and the dashboard opens. Ignored when auth is required.   |
| `LOOM_JWT_SECRET`        | the checked-in development secret      | Always, when auth is on.                                                                                                |
| `LOOM_SEALING_SECRET`    | empty                                  | Always, when auth is on: at least 32 bytes, different from `LOOM_JWT_SECRET`.                                           |
| `LOOM_PLATFORM_ADMINS`   | empty                                  | Naming the operators. With SSO, `LOOM_OIDC_PLATFORM_ADMIN_GROUP` also confers `platform_admin`.                         |
| `LOOM_TRUSTED_CALLERS`   | empty                                  | In `gateway` mode, a subject may send `X-Loom-On-Behalf-Of` to act for an end user.                                     |

- **`LOOM_JWT_SECRET`** is the signing root: it signs tokens as kid `default` (HS256)
  and seals the cookies and cursors a caller hands back; it opens no stored value. A
  deployment (`LOOM_DEPLOYMENT=1`, set by the compose files) with auth on refuses to
  start with the checked-in value. Only the local stack (`LOOM_INSTANCE_LABEL=deploy:dev`)
  may use it; other processes are flagged by `/v1/health` (`dev_jwt_secret`) and
  `loom doctor`.
- **`LOOM_SEALING_SECRET`** is the sealing root: stored credentials, signing keys and the
  audit key are sealed under it and open under it alone, so a leaked signing root opens
  none of them, and replacing `LOOM_JWT_SECRET` leaves every stored value opening
  ([the sealing root](../architecture/security.md#the-sealing-root)). At least 32 bytes,
  different from `LOOM_JWT_SECRET`; a server with auth on does not start without one. With
  auth off and none set, nothing sealed can be stored, and each write that would store it
  answers 422 `NO_ROOT_SECRET`: a credential, the model settings, a document whose
  screening holds a span. The insights analyst's secrets cannot be drawn either, so
  insights queries are unavailable. The installer draws one into a new `.env`. A root
  held by an external key manager is `LOOM_SEALING_KMS_KEY`, unwrapped by
  `LOOM_SEALING_KMS_COMMAND`, in its place. Carry both roots when the deployment moves.
- **Rotating the signing key.** `loom signing-key rotate [--algorithm HS256|RS256]`
  writes a new key to ClickHouse; it starts signing `--activate-in` seconds (300) later,
  once every process has loaded it. Old tokens verify by
  the `kid` in their header until `loom signing-key retire <kid>`. No env change or
  restart is needed ([tokens and grants](../guides/tokens-and-grants.md#revoke-and-rotate)).
  Replacing `LOOM_JWT_SECRET` itself re-keys the tokens it signed (kid `default`), which
  stop verifying: mint new ones. No stored value is under it, so nothing else changes.
  The order: put the new root in `LOOM_JWT_SECRET` in `.env`; in a container with that env
  run `loom signing-key record-root && loom deployment publish --yes`; and recreate the
  containers.
- **Replacing the sealing root.** Put the new root in `LOOM_SEALING_SECRET_PREVIOUS` beside
  the current `LOOM_SEALING_SECRET` and recreate the containers; swap the two and recreate
  them again; run `loom secrets reseal`; and remove `LOOM_SEALING_SECRET_PREVIOUS` once
  `loom secrets reseal --check` exits 0. Each replica then holds the new root before any
  replica seals under it. The check also fails while a value opens under neither root,
  naming it: a previous root that is not the one replaced opens none of the values under
  that one. Keep the previous root until each named value is entered again, or until the
  reseal moves it with the replaced root as `LOOM_SEALING_SECRET_PREVIOUS`.
- **Before removing a previous root,** the operator who runs the tracker feed syncs it:
  the reseal and its check do not reach a feed's token, which is kept in the team's own
  record database, and `--check`, `--dry-run`, `--check-open` and `loom doctor` each say
  so in one line. For each tracker source a feed writes, run
  `loom tracker-feed sync --repo <repo>` once for every repository
  `loom tracker-feed documents --source <source>` lists (a record written before issue
  documents is brought up first with `loom tracker-feed init`, as that command's refusal
  says). A run reseals only the token of the repository it writes, so each repository's own successful run is the evidence; the tracker
  source's row on Users › Credentials shows only the last run of any of its
  repositories. A repository on an application key reseals nothing, and its run does no
  harm; an allowlisted repository the feed does not configure, and a tracker source no
  feed writes, need no run. This release opens no token sealed under `LOOM_JWT_SECRET`,
  so run the same syncs on the previous release, once its sealing root is set, before
  upgrading ([GitHub feed](../features/tracker/github-feed.md#with-a-sealed-token)).
- **Refusals.** Each `loom secrets reseal` refuses with exit 3 while a model change is
  pending, writing nothing: let a rebuild finish, and retry or discard a failed one in
  Admin › Models first. It refuses with exit 2 while no sealing root is set or the key
  manager has not unwrapped it. Under the Postgres authority it also refuses, `--dry-run`
  and `--check` included, until the upgrade's first boot or
  `loom migrate` has copied the signing keys, the sessions' refresh grants, the model
  provider configurations, the repository fetch tokens and the audit keys into Postgres,
  so the upgrade that copies them publishes no root change ([the full stop from 1.4](./upgrades.md#the-full-stop-from-14)). The keyring
  commands and `loom mint-token` refuse to run with any other root secret than the one
  recorded; `/v1/health` (`keyring_root_mismatch`, `signing_keys_unsealable`,
  `sealing_root`) and `loom doctor` (`signing_keyring`, `sealing_root`) flag a process
  that holds another.
- **`LOOM_PLATFORM_ADMINS`.** Tokens and grants carry only `viewer`, `writer` or
  `admin` on namespaces. A login handle promotes that password account; an email
  promotes only an OIDC sign-in whose provider verified it (a self-signup email never
  does). `loom set-host <handle-or-email>` writes the variable into `.env` (`--append`
  extends the list); the person signs in again to pick up the role. Self-signup refuses
  a listed handle as a new name, so create the account first, then list its handle.
  With SSO, an identity-provider group can confer the role instead
  ([platform admins](sso.md#platform-admins)).

### Public URL and clients

| Variable               | Default          | Set it when                                                                                                                                                   |
| ---------------------- | ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_PUBLIC_BASE_URL` | empty            | Always, off loopback: a non-loopback `LOOM_BIND_HOST` refuses to start without it. Empty uses the request's own `Host`.                                       |
| `LOOM_BIND_HOST`       | `127.0.0.1`      | Loom must be reachable by others. In a container it is the address the port is published on.                                                                  |
| `LOOM_TRUSTED_PROXIES` | `127.0.0.1`      | Required behind a proxy or load balancer: its addresses or CIDRs. Only those peers' `X-Forwarded-For`/`-Proto` count.                                         |
| `LOOM_ALLOW_INSECURE`  | `false`          | Never on a reachable port. Lets a non-loopback bind skip the startup refusals in [Proxy and TLS](#proxy-and-tls), all but the missing `LOOM_PUBLIC_BASE_URL`. |
| `LOOM_OAUTH_ENABLED`   | `false`          | You want one-click MCP connect (OAuth 2.1 browser sign-in instead of a pasted token).                                                                         |
| `LOOM_OAUTH_ISSUER`    | empty            | OAuth is on: the public HTTPS base URL the discovery metadata advertises. Empty derives it per request.                                                       |
| `LOOM_CORS_ORIGINS`    | empty (CORS off) | A browser application on another origin calls Loom directly. List exactly those origins; `*` refuses to start.                                                |
| `LOOM_ORG_HOST_SUFFIX` | empty            | Each org gets the host `<org>.<suffix>`, acting in that org alone ([org hosts](../architecture/cells.md#org-hosts)).                                          |

Sign-in through your identity provider (dashboard, `loom login` and OAuth) needs
`LOOM_OAUTH_LOGIN_PROVIDER=oidc` and the `LOOM_OIDC_*` settings; [single sign-on](sso.md)
walks through it.

### Process and scale

| Variable                         | Default                     | Set it when                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| -------------------------------- | --------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_BACKGROUND_WORKERS`        | `auto`                      | Leave it `auto` on every replica: one process per deployment, elected through a lease (a KeeperMap key, or a `loom.leases` row under the Postgres authority), runs the workers. `on` skips the election and writes no lease row: the others report `workers_lease_absent` unless an `auto` process holds the lease. `off` never runs them.                                                                                                          |
| `LOOM_WORKERS_PROCESS`           | `child`                     | `inline` runs the workers on the serving event loop (a container that serves no traffic).                                                                                                                                                                                                                                                                                                                                                           |
| `LOOM_SHUTDOWN_READY_DELAY_S`    | `15`                        | Your load balancer needs longer than 15 s (probe interval × failure threshold) to take a replica out after `/v1/health/ready` turns 503.                                                                                                                                                                                                                                                                                                            |
| `LOOM_READY_REQUIRES_MIRRORS`    | `false`                     | `true` keeps a replica unready until the mirror warm-up has queued its clones and while a clone runs or waits (a failed clone does not hold it; doctor names it). Needs `LOOM_CODE_MIRROR_WARMUP` on: without it nothing is cloned at boot.                                                                                                                                                                                                         |
| `LOOM_WEB_WORKERS`               | image: one per CPU, up to 8 | uvicorn processes per container. Unset, the image starts one per CPU the container may use (its cpuset, lowered by a `--cpus` quota), at most one per GiB of its memory and at most 8. Set a number to leave cores for ClickHouse on a shared host. The standalone stack, whose ClickHouse shares the host, defaults to 2 and the web tier of `dev/docker-compose.cloud.yml` and `dev/docker-compose.colour.yml` to 1, unless `.env` names a count. |
| `LOOM_REPLICA_COUNT`             | `1`                         | The floor of the replica count rate limits are divided by (the live serving `loom.instances` rows), and the count while those rows cannot be read.                                                                                                                                                                                                                                                                                                  |
| `LOOM_LATENCY_BUDGET_MULTIPLIER` | `1.0`                       | ClickHouse is across a WAN: about `20`, or every call reports a budget violation and name-matching reads (`facts.*`, `memory.timeline`, `memory.related`, search) list `identity_unavailable`, since it also scales the identity read's 50 ms slice.                                                                                                                                                                                                |
| `LOOM_LOG_FORMAT`                | `text`                      | `json` for a log pipeline.                                                                                                                                                                                                                                                                                                                                                                                                                          |

A process started outside the compose files (`make server`, `loom serve`, a test server)
must set `LOOM_INSTANCE_LABEL=<who>:<what>:<port>` or it refuses to boot. The compose
files set `LOOM_DEPLOYMENT=1` and label their services `deploy:web`, `deploy:workers`
(with `:<colour>` in the zero-downtime pair) or `deploy:dev`, so leave `LOOM_DEPLOYMENT`
out of `.env`.

## ClickHouse requirements

Loom sets the table settings it relies on in `032_table_settings.sql`. By default,
`loom ch-setup` creates the database and the reader user with SQL.

| Requirement                 | Why                                                                                                                                                                                                                                                                                                                                                 | ClickHouse Cloud                                                                                                              | Self-managed                                                                                                                                                                                                         |
| --------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Version 26.8.66.20 or later | the oldest release Loom runs on: the first 26.8 patch with verified per-shard vector plans; a later line is admitted from its first patch. Boot, `loom ch-setup` and `loom migrate` refuse an older one, `loom doctor` fails its `clickhouse_version` line, and `/v1/health/ready` turns `clickhouse_floor` unready while a replica below it serves | the service's version; the oldest replica counts. A service on line 26.8 below that patch is refused: move it to a later line | upgrade the server. CI tests the latest release and the release-dependent integration cases on the newest 26.8 patch (`dev/clickhouse_release.sh`); a release bundle names the one that was latest when it was built |
| Grants                      | everything on `loom.*` and `loom_telemetry.*` (`GRANT ALL`, or `GRANT CURRENT GRANTS` on Cloud): the migrations create, alter and drop tables and views, and Loom rebuilds tables and refreshes views at runtime; `SELECT` on the system tables it reads; `READ ON REMOTE`                                                                          | the user `ch-setup --print-sql` grants                                                                                        | an admin, or the same SQL                                                                                                                                                                                            |
| Keeper                      | required: it holds Loom's KeeperMap tables, the migration lock among them, and under ClickHouse-only the workers lease and every lease and claim ([leases](../architecture/storage-layout.md#leases)); Loom refuses to start without one                                                                                                            | present                                                                                                                       | the bundled stack runs an embedded Keeper (`deploy/clickhouse-config/keeper.xml`); for your own server, add that file to its `config.d/` (or a `<zookeeper>` section naming your Keeper) and restart it              |
| `Quantized` codec           | codes-first vector search: a fresh install creates its vector columns coded when `LOOM_EMBEDDING_DIM` is a multiple of 8                                                                                                                                                                                                                            | with `enable_quantized_codec` on ([recommended settings](#recommended-clickhouse-settings))                                   | nothing to configure                                                                                                                                                                                                 |
| `aiEmbed`                   | only `loom reembed --in-database`                                                                                                                                                                                                                                                                                                                   | present                                                                                                                       | needs a named collection (`named_collections.xml.template`)                                                                                                                                                          |

- **Memory.** ClickHouse needs at least 4 GiB of memory, with or without the Postgres
  authority. A smaller server runs fewer merge threads (2 at 2 GiB, 3 at 3 GiB, 16 from
  4 GiB), and an erasure's mutations rewrite every part of each ClickHouse table they
  change through them, so below 4 GiB an erasure takes several times as long.
  [Loom Lite](../architecture/loom-lite.md#the-engine-directory) sets its engine's merge
  pool to a server's 16 and needs a machine with 4 GiB as well.
  For a server, the 4 GiB is the memory it sees: its container's limit, or what its
  machine's kernel reports, which is less than the size the machine is sold with.
  `loom doctor` warns on its `clickhouse_memory` line while the memory limit of the
  ClickHouse server that answers it is below 3686 MiB, the nine tenths of 4 GiB that a
  server seeing 4 GiB sets itself. The limit is `max_server_memory_usage` as the server
  applies it: by default nine tenths of the memory it sees. A configuration changes it
  with another share (`max_server_memory_usage_to_ram_ratio`) or a lower limit, and a
  higher share passes the line on less memory. A server that recomputes the limit while
  it runs (`memory_worker_dynamic_hard_limit`) lowers it while other processes on its
  machine hold that memory. A server alone in a container of 4 GiB reads 3686 MiB, idle
  and under load, and passes.
  For Loom Lite the line reads nothing and passes as skipped.
- **Newer servers.** Features a server may hold off are probed where they are used:
  `enable_quantized_codec`, `aiEmbed`, lightweight `UPDATE` (Loom falls back to a mutation
  where it is off). Before 26.12 a read can return too few rows after another statement
  leaves wrong entries in the query condition cache: a `JOIN`, or a filter above `LIMIT`
  or `LIMIT BY` on a join side. Every Loom connection to an older server turns the cache
  off when it connects, and on every release a statement that decides access, erasure or
  existence runs with it off ([decision statements](../architecture/clickhouse.md#decision-statements)).
- **Nothing sends a request again.** Nothing between a Loom process and ClickHouse may
  send a request again by itself, to the same server or to another replica: no proxy or
  service-mesh sidecar that retries, and no forward proxy that does, which the driver
  takes from `HTTPS_PROXY` or `HTTP_PROXY`, in either case, in the process's environment.
  A second send hides the first from Loom, which then cannot tell a refused memory write
  from one that may have landed
  ([publication](../architecture/storage-authority.md#publication)).
- **Run id claims.** A claim key lives only while a `run.begin` runs; one
  left by a begin that failed or died before writing its row stays until the same user
  and session re-begin and complete that id, or an erasure of its namespace or user.
- **Run ids while Keeper fails.** While Keeper fails a narrowed
  token's `run.begin` with a new caller-supplied `run_id` gets a server-made id
  instead, so a client that makes the id itself must use the returned `run_id` (the
  Claude Code and Codex plugins switch to it once run.begin answers). Known gap: a namespace-wide caller whose claim
  hits a Keeper error while a narrowed user wins the claim on the same new id at the
  same moment can end up sharing that id with them.
- **Another ClickHouse image.** An installed release bundle runs the ClickHouse release
  that was latest when it was built, and a newer Loom release moves it; the repository's
  compose files run `latest`, as CI does. Set
  `LOOM_CLICKHOUSE_IMAGE` in `.env` to run another, such as a release tag or
  `clickhouse/clickhouse-server:head` for a build of ClickHouse master. CI does not test
  master, and Loom uses experimental features master can change. A newer server can also
  write data in a format an older release cannot read, so switching back to an older release may
  need a fresh ClickHouse volume.
- **ClickHouse Cloud.** Loom's DDL uses plain `MergeTree` engines, which Cloud runs as
  `SharedMergeTree`, so replication and durability come with the service. The
  experimental NLP flag is read-only there; the runner drops it, and `stem()` runs
  without it.
- **Self-managed.** A single node is durable only to its own disk and has no
  point-in-time recovery. For high availability, configure a Keeper ensemble and
  [replicated MergeTree tables](#replicated-mergetree-tables).

How Loom uses ClickHouse is in [ClickHouse](../architecture/clickhouse.md).

### Replicated MergeTree tables

On a fresh self-managed installation, set `LOOM_CH_REPLICATED_MERGETREE=true` to
create MergeTree-family tables with replicated engines.

1. Configure ClickHouse so it can create `ReplicatedMergeTree` tables without explicit
   Keeper paths or replica names. The default settings use the `shard` and `replica`
   macros. Replicas of the same shard share a shard name and have distinct replica names.
2. Before `loom ch-setup` or the first migration, create the database named by
   `LOOM_CH_DATABASE` (default `loom`) with `ENGINE = Replicated` on every replica.
   Some refreshable materialized views replace the entire contents of a table. The database
   coordinates each refresh so only one replica runs it.
3. Before setup, also create the database named by
   `LOOM_CH_TELEMETRY_DATABASE` (default `loom_telemetry`) with `ENGINE = Replicated`
   on every replica. The telemetry table `sli_minute` uses the same replication settings.
4. Configure remote authentication for the cluster ClickHouse creates automatically with
   the name of `LOOM_CH_DATABASE`. Loom reads every replica through this cluster, even
   when `LOOM_CH_CLUSTER` names a different cluster: a [view
   cutover](../development/migrations.md#runner-directives) checks for running refreshes,
   the [compaction
   pass](../features/memory/retention-and-erasure.md#the-compaction-pass) reads each
   replica's parts and mutations, and the `patch_fold` worker and
   [`loom backup run`](./backup-and-recovery.md#native-backups) read each replica's patch
   parts, mutations, part log, running queries and backups, and flush its part log. The
   user on each remote replica needs `SELECT` on `system.view_refreshes`, `system.parts`,
   `system.mutations`, `system.part_log`, `system.processes` and `system.backups`, and
   permission to see the tables of both Loom databases, such as `SHOW TABLES` on `loom.*`
   and `loom_telemetry.*`. Every compaction pass fails (code 497) while a remote user lacks
   `SELECT` on `system.parts` or `system.mutations`.

Once the refreshable views exist, run this query as the migration user. Replace both
occurrences of `loom` with your `LOOM_CH_DATABASE` value. Expect a row for each view
on every replica. Missing permissions can hide rows without a query error.

```sql
SELECT hostName() AS host, view, status
FROM clusterAllReplicas('loom', system.view_refreshes)
WHERE database = 'loom'
ORDER BY view, host;
```

In replicated mode, Loom refuses to apply migrations if either database is missing
or uses another engine.
Later migrations follow the engine of `_migrations` even if you omit the setting.
Loom rejects an explicit value that conflicts with that engine. Changing the setting
does not convert existing tables.

Set `LOOM_CH_HOST` of every Loom process (each server, the workers and the command
line) to the same ClickHouse replica, through an address that does not spread
connections over replicas, and move every process together when that replica fails. On
self-managed `ReplicatedMergeTree` tables a read with sequential consistency waits only
for inserts written with `insert_quorum` and `insert_quorum_parallel = 0`, which most
of Loom's inserts do not use, so a read on one replica can miss a row that another
replica acknowledged a moment before. Two servers on different replicas then disagree
for that moment: a skill archived through one can still be served by the other.
[Read-your-writes](../architecture/clickhouse.md#read-your-writes) lists the guarantees
that need one replica, and the `replica_consistency` line of `loom doctor` warns while a
table they rest on has more than one replica.

### Recommended ClickHouse settings

These settings let Loom store and search compact vector codes. Make sure Loom's ClickHouse
user can have both on before the first `loom migrate` or the first server start with
`LOOM_BOOT_MIGRATE` on (the default): a fresh install codes its vector columns only if the
codec can be on at that moment.

| Setting                   | Value | What it gives Loom                                                                                                                  |
| ------------------------- | ----- | ----------------------------------------------------------------------------------------------------------------------------------- |
| `enable_quantized_codec`  | `1`   | Vector columns stored with the `Quantized` codec, so searches scan compact codes first and rescore the best rows at full precision. |
| `allow_suspicious_codecs` | `1`   | With `Quantized` on, `entity_vectors` keeps `LZ4` after it to compress repeated vector data.                                        |

Check what Loom's user gets with:

```sql
SELECT name, value, readonly, min, max, disallowed_values
FROM system.settings
WHERE name IN ('enable_quantized_codec', 'allow_suspicious_codecs')
```

A setting is fine at `value = 1`, read-only or not, and blocked at `value = 0` when this
user may not set it to 1 (the rules are in
[gated settings](../architecture/clickhouse.md#gated-clickhouse-settings)).

- **Self-managed ClickHouse.** Both settings are user-settable by default
  and Loom sends them with each `CREATE` that needs them, so a fresh install needs
  nothing. Check that no settings profile or constraint blocks them.
- **ClickHouse Cloud.** A service holds both read-only at 0. `enable_quantized_codec` is
  enabled for the service with a settings-profile override; `allow_suspicious_codecs` is
  enabled for Loom's user. Loom cannot change either itself. Run the query again
  afterwards: both should show `value = 1`.

With `LOOM_VECTOR_CODEC_REQUIRED` on, `loom migrate` and the boot migration refuse while
new vector tables would be created plain, so a deployment can require the coded layout
([vector codes on a multi-org deployment](clickhouse-cloud.md#vector-codes-on-a-multi-org-deployment)).

Leave the query cache (`use_query_cache`) and the query condition cache
(`use_query_condition_cache`) at their server defaults, in Loom's user profile and in
`LOOM_CH_SETTINGS_BY_TRAFFIC_CLASS`: the query cache can answer a read with a result
stored before a write, and Loom turns the condition cache off itself where an answer
decides access, erasure or existence
([decision statements](../architecture/clickhouse.md#decision-statements)).

If Loom was installed before the settings were on, or before the server ran 26.8, its
vector tables are plain (or `entity_vectors` lacks its chain). Turning the settings on or
upgrading the server does not change existing tables; rebuilding them does. Tables stay
plain, and cannot be coded by a rebuild, when the width the dry run prints
(`dimension <n>`) is not a multiple of 8.

Apply rebuilds during a maintenance window. Every Loom server, worker and direct table
writer must be stopped, and all in-flight writes, erasures and ClickHouse mutations must
have finished before copying starts. Keep them stopped through rebuilding, read-only
checks, rollback and cleanup: a copy can restore erased rows, and erasure does not fully
cover the rebuild and rollback copies. Before copying starts, this returns no rows (`loom`
here and in every statement below is your `LOOM_CH_DATABASE`):

```sql
SELECT table, mutation_id, command FROM system.mutations
WHERE database = 'loom' AND NOT is_done
```

A `<table>_pre_rebuild` copy left by an earlier run blocks that table's rebuild. A copy
from the current window is removed with that table's line and
`mode="--drop-pre-rebuild --yes"`, as in step 3. Once writers have run since the copy
was made, `--drop-pre-rebuild` refuses it: the live table holds changes the copy lacks
(new rows, an erasure's deletes, a re-embed delete). Remove such a copy
with the read in
[what the checks after a swap find](./maintenance.md#what-the-checks-after-a-swap-find),
then `DROP TABLE loom.<table>_pre_rebuild SYNC` by hand. A mutation on
the copy since the copy started does not finish while the tool keeps its merges stopped,
and while there is one, `--drop-pre-rebuild` refuses and names `--rollback`. To keep the
new layout, run the read in
[what the checks after a swap find](./maintenance.md#what-the-checks-after-a-swap-find),
check in `system.mutations` that the live table already carries that mutation's effect,
then drop the copy by hand. To keep the change only the copy holds, run
`--rollback --yes`.

1. Check that Loom's ClickHouse user gets the settings above before starting the rebuild.
2. Rebuild each coded table with `scripts/ops/vector_codec_rebuild.py`, run from a clone
   of the repository at the deployed version, after `uv sync --locked`, with the
   deployment's `LOOM_*` environment (its `.env`), so `LOOM_CH_*` and `LOOM_EMBEDDING_DIM`
   match the running Loom. The image carries the tool too, but no Loom container serves
   during the window, and a run keeps the record a later run reads in `LOOM_REBUILD_DIR`
   (default the directory you run from), which a one-off container drops. Run the block in
   bash.
   `mode` holds the action: run the block with `mode=--dry-run` to see each plan, then
   again with `mode=--yes` to rebuild. Set `cluster` to your cluster's name, or to `''` to
   check this server only:

   ```bash
   mode=--dry-run
   cluster=default
   rebuild() {
     uv run python -P -m scripts.ops.vector_codec_rebuild "$@" --cluster "$cluster" $mode
   }
   rebuild --table memory_embeddings --columns embedding,memory_key_embedding
   rebuild --table memory_chunks --columns embedding
   rebuild --table code_chunks --columns embedding
   rebuild --table entity_vectors --columns entity_embedding --chain LZ4
   rebuild --table session_summaries --columns summary_embedding
   rebuild --table conversation_embeddings --columns embedding
   rebuild --table chunks --columns embedding --plain
   rebuild --table entity_summaries --columns summary_embedding
   rebuild --table code_answers --columns question_embedding
   rebuild --table categories --columns embedding
   rebuild --table code_summaries --columns embedding \
     --index-granularity 256 --gate-fetch-multiplier 10
   rebuild --table qa_item_embeddings --columns embedding --gate-fetch-multiplier 10
   ```

   Check the list against `CODED_TABLES` (`server/core/schema/vector_codec_ddl.py`), which
   names every coded table and its vector columns, before you run it. The `chunks` line
   moves the other way, off the codec: `chunks.embedding` holds the vectors of access
   mirrors and derived shadows alone, every other one being in `chunk_ivf`
   ([moving `chunks` off the codec](./maintenance.md#moving-chunks-off-the-codec)); on a
   plain `chunks` it does nothing. The
   `--gate-fetch-multiplier` values are the defaults the search legs serve. Where the
   deployment sets one (its environment, `.env`, the settings file, or a live override),
   pass that value on its line: `LOOM_CODE_SEARCH_CARDS_FETCH_MULTIPLIER` on
   `code_summaries`, `LOOM_TRACKER_EMBED_FETCH_MULTIPLIER` on `qa_item_embeddings`, and on
   every other line the `LOOM_VECTOR_CODES_FIRST_MULTIPLIER_<CLASS>` of the column's vector
   class (`server/core/vectors/index/classes.py`): `MEMORY` for `memory_embeddings` and
   `memory_chunks`, `CODE` for `code_chunks` and `code_answers`, `CONVERSATIONS` for
   `session_summaries` and `conversation_embeddings`, `ENTITIES` for `entity_vectors` and
   `entity_summaries`, `DOCUMENTS` for `chunks` and `OTHER` for `categories`. Where
   `allow_suspicious_codecs` cannot be on, the tool refuses `--chain`. Skip the
   `entity_vectors` line and it stays as it is, plain or coded without the chain; or,
   where it is plain, rebuild it without `--chain` and keep quantization without the
   additional `LZ4` compression.

   An empty table is rebuilt too. A table with rows but no real vectors (only the zero
   placeholders of rows without an embedding) fails the recall gate (exit 5) and keeps its
   layout. This query, with the line's first column and the dry run's `dimension <n>`,
   counts the real vectors the gate can probe:
   `SELECT countIf(length(<column>) = <n> AND arrayExists(x -> x != 0, <column>)) FROM loom.<table> FINAL`.
   Skip this table's line while the query returns 0 on a table with rows. Placeholders
   beside real vectors do not affect the gate. The tool refuses (exit 3), `--dry-run`
   included, while a plain named column holds real vectors of a width other than
   `LOOM_EMBEDDING_DIM`, the width it codes; the re-embed that clears the refusal is in
   [the maintenance guide](./maintenance.md#compaction-and-optimize).

   To stop the block, create `ABORT_REBUILD` in `$LOOM_REBUILD_DIR` as exported in the
   shell that runs it (the tool does not read it from `.env`; default: the directory you
   run from): the running line stops before its copy or its swap, and each later rebuild
   line stops before it starts. `--drop-pre-rebuild` and `--rollback` lines do not read
   it. Ctrl-C stops only the line that is running, and bash goes on to the next. Remove
   the file before the next run.

   A run that stops (a failed gate, an abort file, an interrupt, a lost session) can leave
   `loom.<table>_rebuild`, a copy of the table's rows that erasure does not fully cover (a
   namespace erasure purges only the `code_*` copies). A run that stopped between its
   exchange and its rename leaves the old table under that name. Run the table's line with
   `mode=--dry-run` and follow the `next` it prints, as the cleanup below describes: drop
   `loom.<table>_rebuild` by hand only when `next` starts `not swapped`, or pass
   `--restart --yes` when you run that line again.

3. After the tool's checks pass, inspect the tables with read-only ClickHouse queries and
   drop the old copies: run the lines of the tables you rebuilt again with
   `mode="--drop-pre-rebuild --yes"`. Until then each rebuilt table keeps its old copy as
   `loom.<table>_pre_rebuild`, a full second copy, its merges stopped by the tool. To go
   back instead, run that table's line with `mode="--rollback --yes"`; the coded copy then
   sits in `loom.<table>_pre_rebuild`, so drop it the same way. `--rollback` compares the
   two tables first and refuses, exchanging nothing, when the live table holds a change
   it would lose. Repeat the flags the table
   was rebuilt with: the tool checks the layout it built, so `entity_vectors` needs
   `--chain LZ4` only if its rebuild had it.

   `--drop-pre-rebuild` compares the two tables before it drops the copy. When it refuses
   (exit 3), or a rebuild fails its check after the swap (exit 7), keep writers and
   erasure stopped and follow the step the run prints (`next` in its summary line), as
   [what the checks after a swap find](./maintenance.md#what-the-checks-after-a-swap-find)
   describes. Drop a `_pre_rebuild` copy by hand only after the read that section gives.

Before restarting Loom or resuming traffic, remove every leftover `<table>_rebuild` and
`<table>_pre_rebuild` copy for the tables you processed, including copies left by an
aborted run or rollback. This lists them (the `_rebuild` suffix also matches
`_pre_rebuild`):

```sql
SELECT name FROM system.tables
WHERE database = 'loom' AND endsWith(name, '_rebuild')
```

Drop a `<table>_pre_rebuild` copy with `--drop-pre-rebuild --yes` as in step 3. Before
dropping a `<table>_rebuild` twin, run that table's line with `mode=--dry-run` and follow
the `next` it prints; an earlier run may have stopped before printing one. When `next`
names `RENAME TABLE loom.<table>_rebuild TO loom.<table>_pre_rebuild`, the exchange ran
without the rename and `<table>_rebuild` is the old table, the rollback copy: run that
step instead of a drop. In that state every run of the table's line refuses with exit 3,
the same line with `--yes`, `--reuse` or `--restart` included, whatever layout or columns
it names, and so does `--drop-pre-rebuild`. When `next` asks to compare `<table>` and
`<table>_rebuild`, both are coded and either may be the old table: compare their rows
before dropping either. When `next` names `scripts.ops.table_rebuild`, the twin has
another sorting or partition key and may be that tool's old table: run its `--dry-run`
and follow its report, never a drop. When `next` names the twin a leftover never
exchanged in, no
exchange ran: rerun with `--restart --yes` or drop it. The tool tells a leftover by the
twin's UUID, which it records in `$LOOM_REBUILD_DIR`, so run every line from the same
directory. When `next` starts `not swapped`, drop the twin with
`DROP TABLE IF EXISTS loom.<table>_rebuild SYNC`; for any other `next`, drop nothing and
inspect both tables by hand.

Start Loom again after cleanup; each process reads the codec settings when it starts.

### Measure codes-first recall

`scripts/ops/vector_codes_recall.py` reads each codes-first read twice on the cell's largest
namespaces, exact and codes-first, with the model, width, tables and shortlists the cell
serves: each read's `LIMIT` × its fetch multiplier, at least
`LOOM_VECTOR_SEARCH_QUANTIZED_MIN_SHORTLIST` rows. A read passes when each of at least 20
probes keeps at least 0.95 of the exact top hits and their mean is at least 0.99; a
namespace under 25,000 rows does not count. Like the rebuild tool, it runs from a clone at
the deployed version with the deployment's `LOOM_*` environment, and it sends only reads.
Name the query cache's label of the served embedder; without `--cache-model` the tool lists
the labels:

```bash
uv run python -P -m scripts.ops.vector_codes_recall --cache-model <label>
```

It exits 0 when every read with a namespace of 25,000 rows passed, 1 when one failed,
and 2 when it could not measure: too few probes, a refused precondition, an error, or no
such namespace. After a pass its last line gives the largest
`LOOM_NAMESPACE_SCAN_CEILING_ROWS` the passed reads cover. A deployment that holds
`LOOM_VECTOR_SEARCH_QUANTIZED_CODES` off turns it on only after a run without `--org`
exits 0. Run it again at each upgrade, and with `--org` and `--namespace` for a namespace
that reports `namespace_over_scan_ceiling`; turn the setting off again when a read that
has grown a namespace of 25,000 rows fails.

### Document vector index

A namespace whose document vector search method is `hnsw`
([document vector search](../features/document-vector-search.md)) keeps an HNSW index
in `loom.chunk_vectors`. No namespace has one until its administrator sets the method,
so a deployment that never does needs none of this. ClickHouse loads an index's whole
graph to search it, and builds graphs on its own thread pool. Both are server settings
of ClickHouse (`config.xml`), not of Loom:

| ClickHouse server setting                            | Default | What to give it                                                                                                                                                                                 |
| ---------------------------------------------------- | ------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `vector_similarity_index_cache_size`                 | 5 GiB   | Room for every graph that is served. The vector index memory budget is 80% of it unless set; Loom refuses `hnsw` for a namespace whose graph would not fit and holds a build that grew past it. |
| `max_build_vector_similarity_index_thread_pool_size` | 16      | The threads that build graphs during merges. More threads shorten a build and take CPU from queries while it runs.                                                                              |

`knowledge.vector_search_status` answers the bytes one namespace's graphs take loaded
(the documents scope's `memory_bytes`, `observed` or from the block model), and a dry
run of `knowledge.vector_search_set` the bytes before it is built. The memory is the
ClickHouse server's: size its memory limit for the cache beside what queries use. Read
both with:

```sql
SELECT name, value FROM system.server_settings
WHERE name IN ('vector_similarity_index_cache_size',
               'max_build_vector_similarity_index_thread_pool_size')
```

`LOOM_VECTOR_INDEX_MEMORY_BUDGET_BYTES` (unset: 80% of the cache) bounds the loaded bytes
of every graph of the deployment, and `0` turns every index off: no server writes or
reads an index and the index builds drop every index's storage.
`LOOM_VECTOR_INDEX_MEMORY_ORG_SHARE_MAX` (1.0) bounds one org's share of it, and
`LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT` (2) and `LOOM_VECTOR_INDEX_BUILDS_IN_FLIGHT_PER_ORG`
(1) the builds running at once ([the memory
budget](../features/document-vector-search.md#the-vector-index-memory-budget)).
`LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS` (200,000) is the size from which a graph pays
off. A documents namespace that follows the documents default, `hnsw`, gets its graph
with no admin step: the index worker queues its build within an hour of the namespace
passing that size, once each of its sources has completed its first full listing
([automatic graph builds](../features/document-vector-search.md#automatic-graph-builds),
[graphs of the class default](../architecture/vector-index-methods.md#graphs-of-the-class-default)).
A graph that would not fit the memory budget or the org's share of it, beside the
graphs loaded and the org's graphs still to load, is not queued, and the namespace
stays on its scan with the status reason `over_budget`, so size
`vector_similarity_index_cache_size` (or the budget) for the graphs of every namespace
past the minimum. The index needs the `knowledge_vector_index` worker, and `hnsw` is
refused while a replica runs a ClickHouse release older than 26.8.66.20, the oldest
release Loom runs on.

A search reads a namespace's graphs only once every replica of `LOOM_CH_CLUSTER` has
loaded them, and the build and the search read that list through `clusterAllReplicas`
([warm-up](../features/document-vector-search.md#warm-up-after-a-restart)). A ClickHouse
of more than one replica sets `LOOM_CH_CLUSTER` to the cluster that holds
`loom.chunk_vectors`, or document graphs do not serve on every replica: under a name the
server does not know, the check covers only the server each read reaches, and a cluster
with a replica that does not answer leaves every graph cold.

### Check the vector indexes at cell scale

`scripts/gates/p1h_check.py` reads a cell's vector index numbers from ClickHouse and judges
each against its pass line. Run its document half (`--documents`) on a cell before it takes
its first org, once a test load has built document indexes of the size the cell will hold
(`hnsw` set on namespaces of at least `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS` chunks, each
build `ready`) and run document searches over them that reach every replica: (c) judges the
misses of those searches on each replica that holds graph parts, so on a cell with no ready
document index, or with such a replica that has no read since its start or in the window,
the run exits 2, which says only that the cell cannot be measured yet. Run the whole check
on a cell whose memory index is on, after a day of traffic, before setting memory
namespaces to `hnsw` on other cells. Like the recall
tool above, it runs from a clone at the deployed version with the deployment's `LOOM_*`
environment and sends only reads. It reads each system table on every replica of
`LOOM_CH_CLUSTER`, and every replica must answer; a server that does not know the cluster is
read alone, and the run says so.

```bash
uv run python -P -m scripts.gates.p1h_check --documents
uv run python -P -m scripts.gates.p1h_check --prometheus <url> --prometheus-job <job>
```

| Check                                      | What it reads                                                                                                                                                                                                                                              | Pass line                                                                                                                           |
| ------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| (a) ready indexes a build pass covers      | the age of each `ready` build row in `loom.memory_vector_state`, leaving out the orgs the build refuses (suspended or deleting), and each `memory_vector_index` pass in `loom.worker_status`, beside the count of indexed namespaces                       | every ready stamp within 600 s, and no pass cut at the worker's 420 s deadline                                                      |
| (b) merge cost                             | the CPU of each merge of `loom.memory_vectors` in `system.part_log`, beside each replica's `max_build_vector_similarity_index_thread_pool_size`; recorded with it, the new parts each writer's inserts made and the index inserts that failed              | each merge into 51,100 rows or more within 25% of 19.64 CPU-s × (rows / 51,100) ^ 1.22-1.33, the cost measured on 3,072-dim vectors |
| (c) cache fit                              | each replica's `vector_similarity_index_cache_size`, `VectorSimilarityIndexCacheBytes` and start (`uptime()`), the `VectorSimilarityIndexCacheMisses` of document searches and of the memory build's statements, and the builds held for the memory budget | no replica misses more than once per graph part since its start, and no held build                                                  |
| (d) the window after an erasure or a purge | the time from each indexed namespace's newest erasure reset or purge request in the window to the ready row of the build that answered it, `loom.vector_index.builds` by reason from Prometheus, and the build's and the merges' CPU                       | none: recorded                                                                                                                      |

`--documents` runs (c) over `loom.chunk_vectors` alone. A replica that keeps its graphs
misses once on each part whose graph it loads, so (c) bounds its misses by the graph parts
it holds plus the parts with a graph that the window's part events name; one whose cache
drops graphs misses again on every read. A start empties a replica's cache, so (c) counts
each replica's reads from its start, and says so for one that started within the window; a
replica that holds graph parts and has no read since its start or in the window leaves (c)
not measured. The bytes each cache holds are printed, not judged: an outdated part's graph
stays held until ClickHouse removes the part. The budget counts each graph at its loaded
bytes; a cache shared with other indexes, or a budget set above the cache, can still drop
graphs: (c) then fails on its misses, and the cell needs a larger
`vector_similarity_index_cache_size` or a smaller budget. Under the Postgres authority,
each failed index insert in (b) left a delivery owed to the delivery worker. In (d), the
build that answers an erasure begins within 900 s of it (two passes to the worker's
deadline and an interval), and the one that answers a purge within an audit period more;
when the newest build began later than that, the window's end is reported as unknown.

The logs are read over the last 24 hours (`--hours`). The tool exits 0 when every check
passed or was recorded, 1 when one failed, and 2 when one could not be measured: nothing to
judge in the window (no ready index, no merge into 51,100 rows, no read on a replica that
holds graphs), no `--prometheus` for (d) or a Prometheus that did not answer, or a read that
failed. A failed (b) means the cell's merges cost other than the measured law: size the
cell's ClickHouse from the figures it printed before turning the memory index on.

### Log retention

ClickHouse records each statement in `system.query_log` and its server log in
`system.text_log`. A refused statement's error can quote the value it failed on, such as
a memory key, a title or a user id, and [erasure](../features/memory/retention-and-erasure.md)
reaches neither log. ClickHouse's default configuration keeps both logs' rows with no TTL,
as it does for these logs, which grow while the server runs: `system.query_views_log`
takes a row for each materialized view an insert feeds, `system.query_metric_log` rows
for a long statement, and `system.trace_log`, `system.part_log`, `system.metric_log`,
`system.asynchronous_metric_log` and `system.error_log` grow by the second or by the
part. `system.text_log` takes every level the server logs: at the default trace level
nearly every row is Trace or Debug, several for each statement.

The bundled ClickHouse and the Helm chart's dev ClickHouse keep 30 days of each of these
logs, and `system.text_log` from Information up, from
`deploy/clickhouse-config/system_logs.xml`. The server's log file still keeps every
level, and `send_logs_level = 'trace'` returns one statement's lines to the client.
ClickHouse reads the file when it starts. A `helm upgrade` that changes it rolls the dev
ClickHouse, but an installer upgrade that keeps the ClickHouse image does not restart it:
after one that changes the file, run
`docker compose --project-directory ~/.loom restart clickhouse`. On a self-managed
server, put the same file in `/etc/clickhouse-server/config.d/` and restart the server:

```xml
<clickhouse>
    <query_log>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl>
    </query_log>
    <query_views_log>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl>
    </query_views_log>
    <query_metric_log>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl>
    </query_metric_log>
    <text_log>
        <level>information</level>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl>
    </text_log>
    <trace_log>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl>
    </trace_log>
    <part_log>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl>
    </part_log>
    <metric_log>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl>
    </metric_log>
    <asynchronous_metric_log>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl>
    </asynchronous_metric_log>
    <error_log>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl>
    </error_log>
</clickhouse>
```

Each block turns its log on, on a server whose configuration had that log off; keep only
the blocks of the logs the server writes. A server whose configuration gives a log an
`<engine>` does not start with a `<ttl>` for it: drop the `<ttl>` from that log's block
and put the TTL in the engine.

When a log's definition changes, ClickHouse renames the existing table on the next start
to the first free name of `<log>_0`, `<log>_1` and so on, keeps it with its rows and its
old TTL, and creates the log again. A TTL is part of the definition, and so are the
columns a ClickHouse release can change; a `<level>` is not. The first start with this
file renames each log whose TTL it adds or changes, and a server that ran with no TTL
keeps those rows until you drop them. List the renamed tables, their size and the
statement that drops each:

```sql
SELECT name, formatReadableDecimalSize(total_bytes) AS size,
       concat('DROP TABLE system.', name) AS drop_statement
FROM system.tables
WHERE database = 'system' AND match(name, '_log_[0-9]+$')
ORDER BY name;
```

Read what you need from a table, then run its statement. ClickHouse refuses to drop a
table larger than `max_table_size_to_drop` (50 GB by default): end that table's
statement with `SETTINGS max_table_size_to_drop = 0`.

### Analyst queries apart from serving

`insights.query` statements and SQL-surface reads scan wide and can hold ClickHouse's
threads that memory reads and writes need. Three settings keep them apart:

| Variable                  | Default | Set it to                                                                                         |
| ------------------------- | ------- | ------------------------------------------------------------------------------------------------- |
| `LOOM_CH_PROFILE_ANALYST` | unset   | A settings profile of your own that the analyst and SQL-surface profiles inherit first.           |
| `LOOM_CH_ANALYST_HOST`    | unset   | A second compute that shares the serving one's storage and access entities.                       |
| `LOOM_CH_PROFILE_LIVE`    | unset   | A settings profile every [live ClickHouse](../guides/live-clickhouse-registration.md) user holds. |

Create the profile as a ClickHouse admin, with the workload and priority your scheduler
uses, and name it on every replica:

```sql
CREATE SETTINGS PROFILE analyst_work SETTINGS workload = 'analyst', priority = 5;
```

```bash
LOOM_CH_PROFILE_ANALYST=analyst_work
```

The next write of the analyst's entities (a boot, a probe's repair or `loom ch-setup`)
puts it first in the analyst's main profile, and the next `loom sql-access grant` puts it
first in the two SQL-surface profiles; Loom's own pins and caps come after it and win. The
name is a ClickHouse identifier, never one of Loom's own profiles (`loom_analyst`,
`loom_analyst_caps`, `loom_sql_surface`, `loom_sql_surface_views`), which the server
refuses at start. Every replica holds the same value: a replica with another rewrites the
profile to its own. A profile that does not exist, or that pins a setting against one of
Loom's (a `CONST` Loom cannot override), fails the write and leaves `insights.query`
unavailable, named by `loom doctor`, until the profile is fixed.

`LOOM_CH_ANALYST_HOST` sends every statement run as the analyst to that host, on the
serving connection's port, user and TLS, and keeps every other statement on
`LOOM_CH_HOST`. On ClickHouse Cloud that is a second compute group of the same service.
Point SQL-surface clients at the same host. While the host does not answer,
`insights.query` answers 503 (`BACKEND_UNAVAILABLE`, or `OVERLOADED` until a probe reaches
the host), which a client retries; Loom never runs the analyst's statements on the serving
compute in its place. When the host refuses the analyst's login while the serving
ClickHouse accepts it, `loom doctor` names `LOOM_CH_ANALYST_HOST`: the host must share the
serving one's access entities. When both refuse it, the probe writes the analyst user
again, as it does without the setting. Loom Lite (`LOOM_STORAGE=chdb`) refuses the
setting.

## Providers

For ready-to-use configurations and the distinction between agent subscriptions and
server API keys, start with [Configure models and API keys](../getting-started/models-and-keys.md).

The embedder turns text into vectors. The LLM extracts facts, tags entities, judges
conflicts and writes `memory.ask` answers. With nothing set, both are fakes that need no
network; the stack's `env.example` and a checkout's `.env.example` embed with `local` and
keep the fake LLM.

| Embedder (`LOOM_EMBEDDING_MODEL`) | Width (`LOOM_EMBEDDING_DIM`) | Needs                                                  |
| --------------------------------- | ---------------------------- | ------------------------------------------------------ |
| `fake-ngram-3072`                 | 3072                         | nothing; character n-grams, for tests and wiring only  |
| `local` / `local:bge-small`       | 384                          | the `local-embedder` extra (fastembed, CPU); see below |
| `local:bge-base`                  | 768                          | same                                                   |
| `local:minilm`                    | 384                          | same                                                   |
| `local:arctic-m-v2`               | 768                          | same; [larger](#local-embedding-models)                |
| `local:qwen3-0.6b`                | 1024                         | same; [larger](#local-embedding-models)                |
| `text-embedding-3-small`          | 1536                         | `OPENAI_API_KEY`                                       |
| `text-embedding-3-large`          | 3072                         | `OPENAI_API_KEY`                                       |
| `gemini-embedding-001`            | 3072                         | `GEMINI_API_KEY` (or `GOOGLE_API_KEY`)                 |

| LLM (`LOOM_LLM_PROVIDER`) | Needs                                                          | Default `LOOM_LLM_MODEL`        |
| ------------------------- | -------------------------------------------------------------- | ------------------------------- |
| `fake`                    | nothing; extraction produces nothing                           | `fake-echo-1`                   |
| `openai`                  | `OPENAI_API_KEY`                                               | `gpt-6-luna`                    |
| `anthropic`               | `ANTHROPIC_API_KEY`                                            | `claude-sonnet-5-5`             |
| `local`                   | a chat-completions server at `LOOM_LOCAL_LLM_BASE_URL`, no key | `qwen3:4b-instruct-2507-q4_K_M` |
| `none`                    | nothing; no server-side LLM job runs (see below)               | no model; leave it unset        |

- **No server-side LLM.** `none` turns off fact extraction, entity tagging, conflict
  resolution, summaries and generated answers, and the server refuses to start with a
  `LOOM_LLM_MODEL` beside it ([no server-side
  LLM](../getting-started/models-and-keys.md#no-server-side-llm)).
- **Width.** `LOOM_EMBEDDING_DIM` must equal the model's width. It is fixed when the
  tables are created. The server probes the embedder at boot; a mismatch shows as the
  `embedding_dim_mismatch` problem.
- **Local embedder.** The image includes it and the default model's files (`bge-small`),
  pinned to one revision and checked by sha256 at build and at a process's first load,
  and again once a file's stat changes (at every load on Windows or where the file's
  change time is a whole second, and within two seconds of its last change), so a server
  with no network embeds ([run with no network](run-with-no-network.md) gives the
  settings and the copy of a model directory). The image keeps them in `/app/models`,
  outside `/app/var`, which the Helm chart mounts its cache volume over. The stack's
  `env.example` embeds with it. A file that does not match its pin is refused, and a
  server with a `local` model and no `fastembed` installed refuses to start, which
  `loom doctor` reports as `local_embedder_extra_missing`, graded as a missing key is,
  except that it stays an error where the environment's search rerank default names
  `builtin:local`.
- **Another local alias.** `local:bge-base`, `local:minilm`, `local:arctic-m-v2` and
  `local:qwen3-0.6b` are fetched at their pinned revision into
  `LOOM_LOCAL_EMBEDDING_MODEL_DIR` on the first embed, which needs network.
  In the image that directory is in the container's own layer, so a recreated container
  fetches again. Under the chart, set `LOOM_LOCAL_EMBEDDING_MODEL_DIR: /app/var/models` in
  `env`: the image sets the variable, so a `settingsFile` key does not apply. Each new pod
  fills it again unless the cache volume starts from a snapshot
  (`cache.ephemeral.dataSourceRef`). The variable moves every alias, `bge-small` too, so
  a pod set this way fetches `bge-small` instead of using the copy the image carries;
  leave it at `/app/models` to embed with `bge-small` and no network. The files come from
  `huggingface.co` directly, with no mirror setting. A file it or its gateway answers 429,
  502, 503 or 504 for is asked for twice more, after its `Retry-After` (at most 10 s),
  else after 1 s and 2 s; any other error fails the fetch at once.
- **Local reranker.** `LOOM_LOCAL_RERANKERS` lists the `builtin:local` aliases the
  deployment serves: `jina-v1-tiny` by default, `jina-v1-tiny,jina-v1-turbo` for both, or
  none when empty. A request or namespace naming another gets a 422 naming the setting,
  and a code or knowledge search default naming one stops startup; a live change of the
  knowledge default naming one is refused, and a stored override a replica cannot run is
  ignored there. Without fastembed (the `local-embedder` extra, which the image has), a
  request naming `builtin:local` gets a 422, a server refuses to start with either
  default naming it, and a live change of the knowledge default to it is logged once as
  not used; a script that only reads the settings, run from a clone with no extras, still
  loads them. A namespace row stored before its alias left the list, or naming
  `builtin:local` without fastembed, searches as with no reranker (no wider pool, no
  unmatched rows) and says so in `degraded`, with no model loaded. The image carries
  `jina-v1-tiny` (134 MB of files), beside `bge-small`: it reranks with no network,
  under the chart's read-only root filesystem and behind a gateway with no egress. The
  larger alias, `jina-v1-turbo` (153 MB), is fetched at its pinned revision into
  `LOOM_LOCAL_EMBEDDING_MODEL_DIR/rerank/jina-v1-turbo/` when a search first names it,
  which needs network and a directory the server can write. To serve it under the chart,
  add it to `LOOM_LOCAL_RERANKERS` and either build an image from Loom's that runs
  `python -m server.embedding.local_models fetch-reranker jina-v1-turbo` with
  `LOOM_LOCAL_EMBEDDING_MODEL_DIR=/app/models`, or set that variable to a directory
  under `/app/var` as for another local embedding model above (every local model is then
  fetched there). `fetch-reranker` checks each file's hash and runs the model once. While
  a model loads, and for a minute after its load failed, each search keeps its fused
  order at once and names the reason in `degraded`.
- **Local reranker memory and CPU.** Each web process loads its own copy of each alias a
  search has named. Measured on one machine, a process's resident memory grew by about
  175 MB when `jina-v1-tiny` loaded (205 MB for `jina-v1-turbo`) and peaked about 75 MB
  higher while it scored 30 candidates of 300 to 800 characters one at a time, as a
  process with up to six threads does; with more threads it scores them four at a time,
  which peaked about 155 MB higher on dense text. ONNX Runtime keeps that working
  memory. Multiply by `LOOM_WEB_WORKERS` and the aliases in use. Text dense in tokens
  costs more than prose: hashes and symbols run to a token every character or two, and
  code is denser than prose too. The aliases share a tokenizer that reads about seven
  dashes a token (27 for a table rule of 190), so docs with tables cost less than prose.
  On one thread, as in a pod of two CPUs and two web workers, `jina-v1-tiny` took 1.0 s
  for 30 excerpts of 300 characters of prose and 0.8 s for docs with tables, 2.4 s and
  1.8 s for knowledge.search's 30 of 800, and 6.3 s with every excerpt at the 512-token
  limit its tokenizer files state; `jina-v1-turbo` takes about one and a half times as
  long (9.4 s at that limit), and four threads under a third of the time. So on one
  thread `jina-v1-turbo` cannot score 30 mostly dense excerpts within knowledge.search's
  8 s rerank timeout. The first search after the alias loads stops before a candidate it
  expects to end past it, with as few as about 25 scored, and later ones score the head
  the last inference's rate fits. Either names `partly_reranked` in `degraded`. A
  candidate slower than expected can still pass the timeout, and the search then serves
  its fused order and names `rerank:local: input_order_kept (TimeoutError)` in
  `degraded`. That timeout is knowledge.search's own deadline, so it counts no provider
  failure there. Memory search counts one, as code.search does unless its `deadline_ms`
  cuts the stage first, which names `rerank cut at the deadline` in `partial_reason`
  instead. To score every candidate, give each web process more threads (fewer web
  workers per pod, or more CPUs) or raise `LOOM_KNOWLEDGE_SEARCH_RERANK_TIMEOUT_S`.
- **Local reranker turns.** A process runs one inference at a time over at most the
  first 30 candidates, on its share of the CPUs (the CPUs divided by
  `LOOM_WEB_WORKERS`), and lets one more search wait for it; a search from another org
  than the running inference's takes the wait from a waiter of the running org. A
  search's deadline is its rerank timeout counted from the rerank's call, or, in
  `code.search`, what the request's `deadline_ms` (`LOOM_CODE_SEARCH_DEADLINE_MS` when
  it sends none) leaves the rerank stage when that is sooner. Once the alias has run in
  the process, a search scores only as many of its first candidates as the last
  inference's speed says will finish in time, and an inference that runs slower stops
  between batches with the scores it has. A search that finds the slot taken keeps its
  fused order and names `busy` in `degraded` at once when another search holds the wait
  and it may not take it, or when the last inference's rate says not even its first
  candidate would finish, after the running one, before its deadline or a fixed cut of
  its caller's less 500 ms, or, for a search of another org than the running
  inference's, when its wait would end before the running inference should; a waiting
  search does the same when its time runs out. A search that finds the slot free scores
  at least its first candidate, unless the time spent before it, such as a store read,
  left too little for even that, where the time from the rerank's call to its end would
  have been enough; it then names
  `rerank:local: input_order_kept (timeout spent before inference)` in `degraded`, or
  `cut spent before inference` when its caller's cut set the end, or, when
  `code.search`'s deadline set the end, only
  `rerank scored no candidate in the time left` in `partial_reason`. None of these
  counts a provider failure. To have searches score more of their candidates, give each
  web process more CPUs (memory and CPU, above), or raise
  `LOOM_MEMORY_SEARCH_RERANK_TIMEOUT_S` (`LOOM_KNOWLEDGE_SEARCH_RERANK_TIMEOUT_S` for
  `knowledge.search`) or, for a `code.search` over several namespaces,
  `LOOM_CODE_SEARCH_FANOUT_TIMEOUT_MS`. A `code.search` that names its rerank in
  `partial_reason` needs a longer `deadline_ms`, or `LOOM_CODE_SEARCH_DEADLINE_MS`, and
  not a longer rerank timeout. The rules for each check are in
  [local reranker turns](../architecture/llm-architecture.md#local-reranker-turns).
  - **A short head.** A search that scores fewer than the candidates it reads keeps the
    rest in fused order and names `rerank:local: partly_reranked (first K of N scored)`
    in `degraded`, whether its rerank timeout or a caller's fixed cut, such as a
    fan-out's timeout, set its end. One exception is a `code.search` head that its
    deadline shortened, the end it set coming before the rerank timeout and any fixed
    cut, in one namespace or several. That head is the request's budget at work, named
    in `partial_reason` (`rerank first 12 of 30 scored`) and not in `degraded`. A
    `context.pack` section's share of the pack's `deadline_ms` is a request deadline
    too, but a head it shortens is `partly_reranked`: memory search has no `partial` to
    name it in, and the section finishes, so nothing else would say the head is short.
    No answer with a short head is cached.
- **Inference.** When `LOOM_LLM_PROVIDER` is empty it is inferred once at load: from the
  model name (`gpt*`, `o1*`, `o3*`, `o4*`, `chatgpt*` → openai, `claude*` → anthropic,
  `fake*` → fake), else from the key present (`OPENAI_API_KEY`, then
  `ANTHROPIC_API_KEY`), else fake. An explicit value is never overridden. The boot log
  and `loom doctor` (`llm_provider`) say what was chosen and why.
- **Missing key.** An embedder without its key (`text-embedding-3-*` without
  `OPENAI_API_KEY` and no keyless inference gateway, `gemini-embedding-001` without
  `GEMINI_API_KEY` or `GOOGLE_API_KEY`) refuses to start: the server and workers log the
  missing key's name and stop. They start anyway while model work is held: the gateway
  check refuses the configuration saved in Settings → Models & keys
  (`model_configuration_refused`), or that configuration is sealed under a sealing root
  they do not hold (`sealing_root`: the key manager has not unwrapped it, or the root it
  answered is refused). The configuration refresh applies a configuration held sealed once
  the root opens, with no embedder check: where its embedder lacks its key, model work
  resumes, each embedding call answers 503 `PROVIDER_REFUSED` and `/v1/health` reports
  `embedder_key_missing` as an error, until a restart refuses. A server stops right after
  connecting to ClickHouse, before it enrolls as a provider participant, where neither the
  environment's embedder nor a configuration saved in Settings → Models & keys can embed
  and the server could read the saved configurations; otherwise, including a read that
  failed or a configuration committed after that read, and in the workers, the refusal
  comes once the saved configuration loads. `loom doctor` reports `embedder_key_missing`:
  an error when the embedder that serves lacks its key, the environment's or the saved
  configuration's, which the doctor opens with its sealing root; a warn when only the
  environment's embedder lacks one while a saved configuration serves, when the doctor
  cannot open that configuration or read which serves, or while the gateway check refuses
  the saved configuration. `/v1/health` reports it as a warn while model work is held
  either way, and once a configuration a server holds sealed opens under no root. An LLM
  without its key falls back to the fake client and reports `llm_key_missing`, a warn
  that `LOOM_REQUIRE_REAL_PROVIDERS=true` makes an error (`/v1/health` then reads
  `status: degraded`). A `compatible` embedding endpoint takes
  `LOOM_EMBEDDING_API_KEY` only if it asks for one.
- **Fallback.** `LOOM_LLM_FALLBACK_MODEL` names a second model (any provider) that
  answers when the primary keeps failing after retries. Set its provider's key too: a
  model that has its key gets no fallback without one, with a warning in the log and
  `job_model_key_missing:llm_fallback_model` in `/v1/health`.
- **Changing defaults.** Run `make bench-quick` before changing the model or embedder
  ([benchmarks](../benchmarks/running.md)). A new embedder is a new vector space: run
  `loom reembed` afterwards ([maintenance](./maintenance.md#re-embed-and-re-extract)).

### Local embedding models

`local:arctic-m-v2` and `local:qwen3-0.6b` are multilingual and an order of magnitude
larger than `bge-small`. Each server process that embeds loads its own copy, so size the
container by its process count (`LOOM_WEB_WORKERS`; the image's default starts one per
CPU and at most one per GiB of memory, which is too many for these models).

| Alias               | Download | Memory per server process, loaded and at its peak | Input limit | One text, 4 threads (Arm CPU)                         |
| ------------------- | -------- | ------------------------------------------------- | ----------- | ----------------------------------------------------- |
| `local:arctic-m-v2` | 1.23 GB  | about 2.2 GB, up to 3.8 GB                        | 512 tokens  | under 0.4 s for 64 tokens, under 1.4 s for 510        |
| `local:qwen3-0.6b`  | 1.12 GB  | about 2 GB, up to 3.2 GB                          | 2048 tokens | about 0.5 s for 63 tokens, 3 s for 511, 27 s for 2048 |

The memory was measured on a 32-CPU Arm (aarch64) machine at 4 threads, in a server
process with a workers child beside it, as in a pod that leads the workers: loaded is
after the boot, and the peak is the process's while it embedded texts of up to 90% of the
input limit (16 at a time for `local:arctic-m-v2`) with searches beside them, plus what
the last 10% added in a bare process. A workers child loads about 0.2 GB less and peaks at
about 2.8 GB for `local:qwen3-0.6b` and 3.7 GB for `local:arctic-m-v2`. A process keeps
its peak resident after the embed ends. In a bare process, `local:qwen3-0.6b` loads at
about 1.7 GB and a 2048-token text adds about 0.9 GB, the same at 2 threads as at 4. The
times were measured on a shared Arm server and are upper bounds. On x86 the only memory
measured is `local:arctic-m-v2`'s, in a bare process: 2 GB loaded, and up to
2.66 GB and 3.3 GB with 8 and 16 texts embedded at once, one thread each (the backfill's
[streams](./code-index-operations.md#first-index)). On a CPU, a long text costs far more
than a short one: attention memory and time grow with the square of the input.

- **Prefetch.** The first check of either model downloads over a gigabyte. Fetch the
  files ahead, checked against their pins, with
  `python -m server.embedding.local_models fetch <alias>` in the server's environment,
  into the same `LOOM_LOCAL_EMBEDDING_MODEL_DIR` the server reads.
- **Batches.** `local:arctic-m-v2` pads a batch to its longest text: a batch of 16 texts
  of 510 tokens (the default `LOOM_LOCAL_EMBEDDING_BATCH_SIZE`, and code chunks come near
  that length) adds about 1.4 GB to a bare process on Arm, at 2, 4 or 32 threads, and
  took 11 s at 4 (a server process goes from about 2.2 GB to 3.8 GB in the table above).
  A process embeds one such batch at a time, on every thread it has, so that batch is
  the most a process adds whichever requests and workers send batches, plus about 0.1 GB
  for each query embedded beside it: a query, one text, does not wait for the batch,
  and a rebuild embeds up to eight stored queries at once. The next batch waits its
  turn. A lower batch size lowers the peak. `local:qwen3-0.6b`
  [splits each batch](../architecture/llm-architecture.md#selection) so it holds at most
  2048 padded tokens and runs one inference at a time in a process, so its activations
  stay within about one 2048-token text's: the 0.9 GB above in a bare process, and from
  about 2 GB to 3.2 GB in a server process (the table). A search's short query adds
  little beside them (below). On either model, a batch embedded while serving a
  request takes its turn too, one turn per batch of its own: before each, it waits for
  the batches already queued in its process, one for each document embed in flight
  there (other requests' writes and request-time batches, and the background workers'
  only where they run in the serving process: Loom Lite, `LOOM_WORKERS_PROCESS=inline`
  or `LOOM_BACKGROUND_WORKERS=on`). The vectors
  `loom_search`'s profile section makes for values that have none yet and
  `memory.instructions_plan`'s close-match check fall back at their own timeouts. A
  knowledge search with `narrow_spans` has none, so a page of hits waits that long once
  per batch of its sentence windows, and nor do `tracker.similar` or
  `tracker.duplicate_check` given an `issue_number` whose item has no stored vector, or
  `namespace.register_category`, which each wait it once.
- **Searches beside a long text.** A long text holds `local:qwen3-0.6b`'s one inference
  for seconds (3 s for 511 tokens and 27 s for 2048 in the table above), longer than the
  2.5 s a search gives each try at its query's vector (`LOOM_MEMORY_SEARCH_EMBED_BOUND_S`).
  So a search cuts its query to 96 tokens, its instruction (20 tokens) included, which
  leaves about 60 English words, and runs it on a second thread beside that inference,
  sharing the process's threads with it: a search does not wait behind a document that
  any request of the process sends. In a bare process the query adds under 0.05 GB to
  the 0.9 GB above.
- **A query's time beside a long text.** Beside a 2048-token text at 4 threads, a query
  of 30 tokens took 0.6 to 1.1 s and one of 96 tokens 1.0 to 1.5 s (2.0 s at 2 threads,
  and 2.1 s at 1 thread with a core to itself, as long as with no text beside it), where
  one of 255 tokens took up to 3.4 s.
- **What the cut leaves out.** With `local:qwen3-0.6b`, a longer query searches by its
  head, without the dates a search appends to a query that names some. So does a search
  with HyDE on (`hyde: true`, the `quality` recipe, some searches of a `deep` budget),
  which embeds its query, a hypothetical answer of up to 128 tokens and then those
  dates, and a `knowledge.search` with `rewrite: "on"`, which embeds its query and the
  model's answer: the answer keeps what the query leaves of the lane. `local:arctic-m-v2`
  cuts such a query at its 512-token input limit instead.
- **Searches at once.** With `local:qwen3-0.6b`, at 1 thread a query takes most of the
  2.5 s and queries take turns on their thread, so a second query at the same moment, a
  slower host, or cores the other processes hold may need a higher
  `LOOM_MEMORY_SEARCH_EMBED_BOUND_S`. One search can itself make several:
  `memory.search` embeds its query with the dates it names, a respelled identifier or a
  HyDE passage where other legs embed it bare, and embeds its sub-queries and the
  entities it boosts. At any thread count a process runs these queries one at a time on
  that thread, whichever search sends them, and a try's wait for it counts in the try's
  bound, so searches that arrive together on one process queue there: to serve several
  at once, run more processes on more CPUs (`LOOM_WEB_WORKERS` divides the container's
  CPUs between its processes) or more replicas. A retry after the bound takes the vector
  of the inference its cancelled try queued, which the org's requests share, or the
  request alone under [private work](../architecture/live-broker.md#private-work): it
  waits for the queries ahead of that inference and for the inference itself, not for a
  second one behind it, and a query whose callers have all been gone for one bound when
  its turn comes does not run. In the chart's default (`workers.enabled: false`) the web
  pod that leads the workers runs the workers child beside its server processes, each
  process with its own session on the pod's CPUs, so a search's query shares the CPUs
  with the child's document inferences. On 4 Arm CPUs, with one server process and the
  workers child each embedding a long text in windows of 90% of the input limit with
  `local:qwen3-0.6b` (4 threads each, so 8 ONNX threads on the 4 CPUs), a search sent
  one at a time took 3.3 to 4.95 s at a bound of 4 s, and none of 30 failed. At the
  2.5 s bound up to 4 of 30 failed, each after 5.1 to 5.16 s, and the slowest answer
  took 5.35 s. Sent one a second, each queued behind the ones before it on the query
  thread: up to 29 of 30 failed at 2.5 s, the slowest after about 5.2 s, and up to 28 of
  30 at 4 s and at 5 s. To keep that pod's searches within the bound, set
  `workers.enabled` to move the workers to pods of their own, give the web pods more
  CPUs, or, where searches arrive one at a time, raise
  `LOOM_MEMORY_SEARCH_EMBED_BOUND_S`.
- **Legs that cut a search's query.** With `local:qwen3-0.6b`, every leg that embeds a
  search's query cuts it to the query lane, inside that bound or not: `memory.search`,
  `memory.search_trace` and `knowledge.search`, the memory, knowledge, catalogue,
  conversations and profile sections of `loom_search`, `context.pack` and `memory.stack`,
  `conversation.search`, `memory.ask`, `procedure.match`'s goal and
  `namespace.search_categories`; `local:arctic-m-v2` has no lane, so they send its query
  whole, up to the input limit. They share one vector where `memory.search` embeds the
  bare query: across the org's requests, or, under private work on a model with a query
  lane (`local:qwen3-0.6b`), within the request while its inference is queued or running,
  or, if a caller left without the vector, until one search bound after the inference's
  last caller left (a caller that takes the kept vector does not extend that).
- **Queries up to the input limit.** Other callers embed a query up to the input limit:
  `code.ask`'s question, `code.search`'s query (an issue body it searches by its first
  512 words) and hypothetical passage, `tracker.similar`'s pasted text, the duplicate
  check's draft (which `loom_search`'s tracker section builds from a query shaped like a
  defect report), a bisect's report and extraction's context, and the queries no
  request waits on: the curator's question searched against the shared documents,
  calibration's query side and `loom code backfill`'s credential check. With
  `local:qwen3-0.6b`, a query within 96 tokens runs on the second thread; a longer one
  takes its turn with the documents and may wait behind them, so a tracker section can
  reach its deadline while the process ingests. `local:arctic-m-v2` runs every query
  beside its document batches.
- **Memory under the chart.** The chart's default `resources.limits.memory` is 4Gi with
  2 CPUs, so the image starts 2 server processes, and the pod that leads the workers runs
  them in a third, a child process that loads its own copy of the model. Any web pod can
  take the lead, so size every web pod for it. Neither model fits: with one server
  process, it and the workers child held 5.6 GB together with `local:qwen3-0.6b` and
  7.1 GB with `local:arctic-m-v2`, embedding texts up to 90% of the input limit. Give
  each server process about 4 GiB with `local:qwen3-0.6b` and 4.5 GiB with
  `local:arctic-m-v2`, and the workers child 3.5 GiB and 4 GiB. Each figure is the
  process's peak above, plus 256 MiB in a server process for its cache of live results
  (an eighth of its share of the limit, at most 256 MiB; the child serves no requests
  and fills none), plus 0.5 GiB for what a busy process holds beyond the measured one,
  rounded up to half a GiB. With the default 2 server processes the limit is then
  11.5 GiB for `local:qwen3-0.6b` and 13 GiB for `local:arctic-m-v2`. `webWorkers: "1"`
  lowers the count to one server process, two in the pod that leads the workers: 7.5 GiB
  and 8.5 GiB. With `workers.enabled` the workers run in their own pods, and a web pod
  holds only its server processes, in its memory and on its CPUs: the workers' document
  inferences then take no CPU from a search's query (searches at once, above).
- **Rebuilds.** A rebuild to a local model loads the target model beside the one being
  served, in whichever process runs each of its steps (one step at a time in the
  deployment), so leave room for both in one process. A Models & keys save that keeps
  the local embedder (a new LLM, a rotated key) keeps each process's loaded model, and
  the check before each such save embeds on it, so it needs no room for a second copy.
  A rebuild to either model embeds each stored text in an inference of its own, one at a
  time, but for `local:arctic-m-v2`'s stored queries, up to eight at once (above), and for
  `local:qwen3-0.6b`'s stored `code.ask` questions, one within 96 tokens beside one past
  it. It lasts about the stored texts times the table's time for their length, where a
  memory has two, its text and its key: with `local:qwen3-0.6b` about 7,000 texts of 63
  tokens an hour, or 1,200 of 511, and with `local:arctic-m-v2` about 9,000 of 64 tokens
  or 2,500 of 510, at the table's upper bounds. Those are at 4 threads: a step embeds on
  its process's share of the CPUs, and at 1 thread, as with the chart's 2 CPUs and 2
  server processes, a text takes about three times as long. Each step embeds a page of 64
  rows after the 3 s wait between configuration refreshes, and loads the target model
  again for it: on a 32-CPU Arm machine, at 4 threads or 32, 2 to 2.7 s where its process
  loaded the model before (up to 5.4 s right after a cold load), and 3.1 to 5.4 s at the
  process's first step (16 to 19 s from a cold page cache). With the wait, a page takes 5
  to 6 s beyond its texts' embedding time: at the table's times a rebuild of a table of
  short texts, one to a row, takes about a fifth longer, and about twice as long where a
  short text embeds in 0.09 s (`local:arctic-m-v2` on a lightly loaded host), longer on a
  faster one. A process's first page and the page after a cold load take up to 8.4 s
  beyond that time, and a first page from a cold page cache 19 to 22 s. Until the rebuild
  ends, data-plane requests get a retryable maintenance response ([provider
  reconfiguration](../architecture/provider-reconfiguration.md)), so switch a large store
  when it can wait.

### Models per job

Every setting that names a model is in the `Models` section of
[`server/settings/catalog.py`](../../server/settings/catalog.py), one per job. Set any
of them in `.env` to move that job to another model. The provider comes from the name,
so a job can run on Claude while the rest run on GPT, as long as both keys are set; a
job naming `LOOM_LLM_MODEL` itself, or a name with no provider prefix, runs on
`LOOM_LLM_PROVIDER`. An empty value uses `LOOM_LLM_MODEL`.

The calls of a job whose model has no key are refused; the job does not move to the main
model. Only the session brief does. `/v1/health` lists each such job as
`job_model_key_missing:<setting>`, with what stops and the ways out. The conflict
resolver does not move because it can retire memories and its confidence limits were set
on its own model
([the rule](../architecture/memory-architecture.md#the-conflict-resolver)).

| Job                                   | Setting                                 | Default           |
| ------------------------------------- | --------------------------------------- | ----------------- |
| Extraction, rerank, entities          | `LOOM_LLM_MODEL`                        | provider default  |
| Conflict resolver                     | `LOOM_CONFLICT_RESOLVER_MODEL`          | `gpt-6.1-sol`     |
| Answer when the primary keeps failing | `LOOM_LLM_FALLBACK_MODEL`               | off               |
| Embeddings                            | `LOOM_EMBEDDING_MODEL`                  | `fake-ngram-3072` |
| `memory.ask` synthesis (strong tier)  | `LOOM_MEMORY_ASK_SYNTH_MODEL`           | `LOOM_LLM_MODEL`  |
| `memory.ask` cheap tier               | `LOOM_MEMORY_ASK_SYNTH_MODEL_CHEAP`     | off               |
| `memory.ask` mid tier                 | `LOOM_MEMORY_ASK_MID_MODEL`             | off               |
| Coding-capture durability check       | `LOOM_MEMORY_EXTRACT_VERIFY_MODELS`     | `claude-opus-5-5` |
| Profile fold                          | `LOOM_PROFILE_CONSOLIDATION_MODEL`      | `LOOM_LLM_MODEL`  |
| Structured profiles                   | `LOOM_STRUCTURED_PROFILE_MODEL`         | `LOOM_LLM_MODEL`  |
| Reflection distillation               | `LOOM_REFLECTION_DISTILL_MODEL`         | `LOOM_LLM_MODEL`  |
| Session briefs                        | `LOOM_SESSION_BRIEF_LLM_MODEL`          | `gpt-6-luna`      |
| `code.ask` synthesis                  | `LOOM_CODE_ASK_LLM_MODEL`               | `LOOM_LLM_MODEL`  |
| `code.search` HyDE passage            | `LOOM_CODE_SEARCH_HYDE_MODEL`           | off               |
| `code.search` concept expansion       | `LOOM_CODE_SEARCH_CONCEPT_EXPAND_MODEL` | off               |
| `code.search` pick and cause sentence | `LOOM_CODE_SEARCH_PICK_MODEL`           | off               |
| `code.bisect_candidates` rerank       | `LOOM_CODE_BISECT_LLM_RERANK_MODEL`     | `gpt-6-luna`      |
| File and module summary cards         | `LOOM_CODE_SUMMARY_MODEL`               | `LOOM_LLM_MODEL`  |
| Duplicate check rerank                | `LOOM_TRACKER_DUPCHECK_RERANK_MODEL`    | `gpt-6-luna`      |
| Duplicate check judge                 | `LOOM_TRACKER_DUPCHECK_JUDGE_MODEL`     | `LOOM_LLM_MODEL`  |
| Sampled retrieval judge               | `LOOM_RETRIEVAL_JUDGE_MODEL`            | `gpt-6.1-sol`     |

For example, a deployment with both keys set can run `gpt-6-luna` as `LOOM_LLM_MODEL`
and for the cheap `memory.ask` tier and HyDE, `claude-opus-5-5` for strong `memory.ask`
synthesis, and `gpt-6.1-sol` for `code.ask`.

Provider internals (retry, fallback, caching) are in
[LLM architecture](../architecture/llm-architecture.md).

### Memory behaviour

These defaults decide what a user sees first: whether a write is flagged and whether a
search abstains.

| Variable                                      | Default                                                                   | Effect                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| --------------------------------------------- | ------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_ADAPTIVE_THRESHOLDS`                    | `true`                                                                    | Derives the search and conflict gates from the embedder's cosine distribution at boot. Leave it on.                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `LOOM_CONFLICT_THRESHOLD`                     | `0.85`                                                                    | Fallback cosine at or above which a write is flagged `conflicted`. `1.0` disables. A namespace can override it.                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED`       | `true` unless the LLM provider or the resolver model's provider is `fake` | The leader's conflict resolver judges each write that has a live peer of its type at cosine 0.60 or more, or a `conflicted` flag, once per written version: about $0.005 a judged row on `gpt-6.1-sol`, inside a quarter of the namespace's daily cost cap (`LOOM_MEMORY_CONFLICT_RESOLVER_CAP_SHARE`). `false` turns it off. The default is resolved from the environment: an LLM saved in Models & keys turns it on only over `LOOM_LLM_PROVIDER=none`, and over `fake` or no provider it stays off, and health lists `conflict_resolver_off` unless that LLM is local. |
| `LOOM_MEMORY_SEARCH_MIN_SIMILARITY`           | `0.22`                                                                    | Fallback cosine floor under which hits are dropped.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `LOOM_MEMORY_SEARCH_ABSTAIN_THRESHOLD`        | `0.3`                                                                     | Fallback top-hit similarity under which a search abstains.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `LOOM_MEMORY_SEARCH_TRUST_WEIGHT`             | `0.0`                                                                     | Weight of provenance (`source_class`, `verified`) in ranking; `0` is off.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `LOOM_MEMORY_ASK_EXCLUDE_UNVERIFIED_EXTERNAL` | `true`                                                                    | Keeps unattested `external` rows, and the chunks, session digests, observations and shared-scope lifted facts that repeat one, out of `memory.ask` synthesis; they still appear as hits.                                                                                                                                                                                                                                                                                                                                                                                  |
| `LOOM_ENTITY_EXTRACT_ENABLED`                 | `true`                                                                    | Background LLM entity tagging. Turn it off to save LLM spend on a quiet instance.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `LOOM_DEFAULT_DAILY_COST_CAP_USD`             | `1.0`                                                                     | Per-namespace LLM spend cap over the current hour and the 24 before it; `0` disables. A namespace overrides it with `daily_cost_cap_usd`.                                                                                                                                                                                                                                                                                                                                                                                                                                 |

The fallback gates apply when adaptive thresholds are off or the embedder is a fake. If
you pin `LOOM_ADAPTIVE_THRESHOLDS=false`, re-bench them after every embedder change.
Over the cost cap, the [guarded workers and request paths](../features/observability/cost-and-usage.md#daily-spend-caps)
skip or refuse their model work. Plain reads and writes are never refused for cost.

### Turning on an LLM-backed worker

Several workers are off by default because they spend on the LLM
([workers reference](../reference/workers.md)).

1. Configure a real LLM provider.
2. Set the worker's `LOOM_*_ENABLED` flag on the one workers container and recreate it.
3. For per-namespace workers, opt the namespace in (`namespace.register` or the
   namespace settings): `consolidation_enabled` for `profile_consolidation` and
   `entity_communities`.

Any number of Looms can share one ClickHouse service behind one URL: every one is a full
replica serving the same data and ops and accepting the same tokens, and the
once-per-deployment work follows the deployment's leases ([running N
replicas](replicas.md)).

**One workers process per deployment.** In `auto` mode the processes of every host contend
for one supervisor lease, `workers_supervisor` (a KeeperMap key, or a `loom.leases` row
under the Postgres authority), so exactly one runs the workers. Only `LOOM_DEPLOYMENT=1`
processes contend for it: outside the deployment (an iso or branch server on the same
ClickHouse) `auto` runs no workers, and the boot log says so. `on` runs them there too, as a
second copy beside the deployment's, but never the leader's work (retention ALTERs, tracker
namespace rows, the published configuration). A replica whose configuration differs from the
deployment's published one is not ready and does not contend either. The holder renews it
every `LOOM_SUPERVISOR_LEASE_TTL_S / 6` and stops its workers once half the TTL passes
without a renewal; when it dies, another `auto` process takes over after
`LOOM_SUPERVISOR_LEASE_TTL_S` (default 30 s; the timings are in [failure and
recovery](../architecture/failure-and-recovery.md#background-workers)).
`LOOM_BACKGROUND_WORKERS=on` skips the election: a second `on` process doubles the LLM
workers' scans and their spend.

### Optional planes and integrations

Each is off until configured; `.env.example` has a commented block for each.

| Area                     | Start with                                                                                                         | Read                                                                                                        |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------- |
| Code index               | `LOOM_CODE_REPO` or `LOOM_CODE_REPOS_JSON`, `LOOM_MCP_CODE_TOOLS`                                                  | [Repositories](../features/code-index/repositories.md), [code-index operations](./code-index-operations.md) |
| Tracker records          | `LOOM_TRACKER_SOURCES_JSON` (an `org` per namespace), `LOOM_TRACKER_CREDENTIALS_JSON`                              | [Tracker](../features/tracker/overview.md)                                                                  |
| Telemetry                | `LOOM_OTEL_EXPORTER`: `ch` (the `otel_*` tables), `otlp` (a collector); empty picks `otlp` when an endpoint is set | [Telemetry](../features/observability/telemetry.md)                                                         |
| Erasure in other systems | `LOOM_LANGFUSE_URL`, `LOOM_CLICKSTACK_DATABASE` and their credentials                                              | [Retention and erasure](../features/memory/retention-and-erasure.md)                                        |

### Memory and documents only

The code plane's ops are served by default (`LOOM_CODE_INTEL_ENABLED=true`), even with no
repository configured. A deployment that serves memory, documents and conversations, and
no code index, turns them off with `LOOM_CODE_INTEL_ENABLED=false`. What that changes,
and what it leaves:

- Boot still applies every migration. An empty table costs nothing to serve, and erasure
  covers every table whatever is in use.
- Every `code.*` operation but `code.repo.remove` and `code.repo.remove_all` answers a
  precondition error. Retire any code index before turning the switch off: [code-index
  operations](./code-index-operations.md#rollout-and-shutdown) covers retirement,
  erasure and what stays on disk. The dashboard's code pages show the precondition
  error.
- The server's default MCP tool list (`LOOM_MCP_TOOLSET=core`, `LOOM_MCP_CODE_TOOLS`
  off) leaves the code tools out, but any client entry whose toolset includes `coding`,
  `tracker` (`code.bisect_candidates`, `code.pr_check`, `code.impact`) or `assistant`
  (`code.search`, `code.symbol`) lists code tools that refuse. The plugins,
  `loom install` for Claude Code, Codex and Cursor, the lines `loom up` and `loom init`
  print, and the dashboard's Claude Code, Codex and Cursor snippets ask for `coding`. In
  the Claude Code plugin's full `server_url`, use
  `toolset=coding&schema_profile=plugin&mode=memory` to list no code tool
  ([modes](../features/integrations/claude-code.md#modes)). Point the other entries at
  `core` (with `tasks` added where agents use the task inbox):
  `loom install --toolset core`, or for the Codex plugin a `[mcp_servers.loom]` override
  in `~/.codex/config.toml` that keeps the plugin's `http_headers_helper` line, since
  the override replaces the entry whole ([the
  server](../features/integrations/codex.md#the-server)).
- The plugin hooks find a session's repository through `code.repos`, which is refused,
  and ask again about once a minute. The session-start primer then adds a code-index
  line that points the agent at the `loom_code_*` tools. Memory mode (the `mode=memory`
  query parameter under Claude Code or `LOOM_MODE=memory` for the Codex hooks) sends no
  code request and prints no such line. In any other mode, set `LOOM_CODE_MAP=false` in
  the hooks' environment to leave the line out.
- The switch also stops the coverage workers (`code_coverage_notify`, which delivers
  coverage watches, and `code_coverage_import`). Every other code and tracker worker has its
  own `LOOM_*_ENABLED` setting, which this switch does not change; with no repository and no
  tracker source configured, they find nothing to do: each pass reads a few rows and ends.
  The git mirror warm-up and host loop do not run, and a process probes the repository-job
  sandbox only once a repository is configured with `LOOM_CODE_INGEST_ENABLED` on, or
  with `LOOM_CODE_SANDBOX_REQUIRED` on. Every
  process still re-reads the repository registry while `LOOM_CODE_SELF_SERVICE_ENABLED` is
  on and the tracker sources while `LOOM_TRACKER_SELF_SERVICE_ENABLED` is on: one small read
  per interval (`LOOM_CODE_REPOS_REFRESH_SECONDS`, `LOOM_TRACKER_SOURCES_REFRESH_SECONDS`).
- `memory.*`, `knowledge.*`, `conversation.*`, `context.pack` and `search.query`
  (`loom_search` over MCP) serve as on any deployment; `search.query` has no code or tracker
  results to add.

## Identity modes

**OSS supports both single-user and multi-user deployments.** The stock Docker installer
selects `single-user` and binds to `127.0.0.1`: one person, no login, with multiple agents
sharing local context. For a shared team server, opt into `trust-network` or `gateway`
with `LOOM_AUTH_REQUIRED=true`, namespace grants and [TLS](#proxy-and-tls).
Agent count and user count are independent; multiple agents do not require multi-user mode.

`LOOM_IDENTITY_PROVIDER` selects the mode. When it is empty: auth off → `single-user`;
auth on with `LOOM_SELF_SIGNUP=open` → `trust-network`; auth on otherwise → `gateway`.
An explicit `single-user` value disables authentication even when
`LOOM_AUTH_REQUIRED=true`; change both settings when enabling team access.
The model is in [identities and namespaces](../concepts/identities-and-namespaces.md#identity-modes);
claims and grants are in [tokens and grants](../guides/tokens-and-grants.md).

| Mode            | Who authenticates people                          | Tokens come from                           | Account lifecycle                   | Use for                        |
| --------------- | ------------------------------------------------- | ------------------------------------------ | ----------------------------------- | ------------------------------ |
| `single-user`   | nobody                                            | none; every call is the default identity   | n/a                                 | one person on one machine      |
| `trust-network` | Loom (email + argon2id password in the dashboard) | sign-in (365-day token), `loom mint-token` | first claim wins; operator releases | a team that trusts its members |
| `gateway`       | your identity layer                               | your minter, signed with the shared secret | yours                               | an organisation with SSO       |

### Trust-network: self-signup

```bash
LOOM_AUTH_REQUIRED=true
LOOM_IDENTITY_PROVIDER=trust-network
LOOM_SELF_SIGNUP=open
LOOM_JWT_SECRET=<...>
```

When switching an installed local stack, edit `~/.loom/.env` (or the checkout's `.env`)
and keep its existing random `LOOM_JWT_SECRET`; replacing it would invalidate tokens and
sealed credentials. Recreate the Loom container to load the changes, as shown in the
[quickstart](../getting-started/quickstart.md). Preserve the data
volumes. Signing up does not automatically give a new account access to existing local
memories: provision the appropriate namespace grants through an operator.

Anyone who reaches the port can sign up and gets a writer token on a namespace of
their own, so the network is the access boundary. On a non-loopback `LOOM_BIND_HOST` the
server refuses to start with sign-up open unless `LOOM_IDENTITY_PROVIDER` is
`trust-network`, and `loom doctor` and `/v1/health` list the open sign-up either way.

People sign up in the dashboard. The first person to claim a namespace name becomes its
admin. Sign-up refuses a name that is already in use, registered or not, with the same
answer as a registered one ([what a new name may claim](../architecture/security.md#what-a-new-name-may-claim)).
Agents sign themselves up with `loom init --agent <name>`, which returns a claim code a
person later enters once at `/oauth/agent-claim`, with a password of their own, to take ownership.
An agent account whose password is a plain hash of its code and that has no claim tag is
unclaimed even when a person has signed in with that code: its owner claims it at that page
with the same code at once, since whoever holds the code and claims first wins. The claim
ends every token minted under the account before it; mint those again. See
[agent claims](../architecture/security.md#identity-modes).

Self-signup requires a well-formed email address. Loom checks its format. The address
remains self-reported. There is no self-serve password reset. For a lost account the
operator runs `loom claim-release --org <org> --namespace <ns>`: it revokes the grants,
clears the owner and deactivates the namespace. The memories and the name stay, so a new
signup cannot take the name and become admin over the old data. `erasure.request` with
scope `namespace` removes the data but keeps the registry row. For a full account
lifecycle, use `gateway`.

### Single-user: laptop, no auth

```bash
LOOM_AUTH_REQUIRED=false
LOOM_IDENTITY_PROVIDER=single-user
LOOM_DEFAULT_NAMESPACE=local   # optional
```

A call that names none resolves to `LOOM_DEFAULT_NAMESPACE` in org `LOOM_SELF_SIGNUP_ORG`
(default `dev`): on MCP for every op but `code.*` and `tracker.*` (a tracker op takes
the org, never the namespace); over HTTP, for a call with no token, the org on every op
but `code.*`, and the namespace on the everyday memory and search ops
([which ops](../reference/http-api.md#request)). The server provisions it
at boot as a real namespace with an admin grant, so it stays administrable if auth is
turned on later. Changing the setting leaves the previous namespace's memories in place
but out of view (the boot log names them).

On a server only this machine reaches, a call without a token acts as the one user,
`you`, and the decisions a signed-in server takes from a person (publishing a skill,
accepting a proposal or a correction, verifying as `human:`) are taken from the user's
own calls over HTTP from this machine, never over MCP
([the one user](../architecture/security.md#the-one-user)). That needs a server
listening on loopback: `loom serve` or `make server`. The container stack (the stock
installer, `compose.yaml`) publishes its port on `127.0.0.1` but listens on
`LOOM_LISTEN_HOST=0.0.0.0` inside the container, where every peer on its network reaches
it, so it runs as plain auth off: it takes no person's decision from a call without a
token.

> **Warning.** Never expose `single-user` mode to a network. Anyone who can reach the
> port is the admin of its namespace. Do not forward its port either: a caller that a
> relay on this machine carries over loopback without an `X-Forwarded-For` is the user.
> That is a port forward (`ssh -R`, `socat`, an editor's port forward), a reverse proxy
> on this machine that does not append `X-Forwarded-For`, and a container that reaches
> the host's loopback through `host.docker.internal` (Docker Desktop, OrbStack, Lima).
> The frontend's dev server adds the header, so a caller of `vite --host` from another
> host is that host while `LOOM_TRUSTED_PROXIES` includes `127.0.0.1` (the default).

### Gateway: an upstream identity provider

```bash
LOOM_AUTH_REQUIRED=true
LOOM_IDENTITY_PROVIDER=gateway
LOOM_JWT_SECRET=<shared with the upstream minter>
LOOM_TRUSTED_CALLERS=oauth2-proxy,my-mcp-gateway
```

Your authentication layer (an OAuth2 proxy, an OIDC or SAML provider, a custom minter)
authenticates the person and mints a short-lived HS256 Loom token with `sub`, `org`,
`namespaces`, `roles` and `exp`, signed with the shared secret. Loom verifies it on every
call and never sees a password. A subject in `LOOM_TRUSTED_CALLERS` may send
`X-Loom-On-Behalf-Of` to act for another principal; the real caller is recorded on every
ledger row.

## Proxy and TLS

Put a TLS-terminating proxy or load balancer in front: it holds the certificate clients
see, and the checks below assume it. The image serves plain HTTP on its port unless
`LOOM_TLS_CERT_FILE` and `LOOM_TLS_KEY_FILE` name a certificate and key; then the port
serves HTTPS only, which encrypts the hop from the proxy to Loom
([TLS on the Loom port](#tls-on-the-loom-port)).

- Loom sends `Strict-Transport-Security` itself, with `max-age` from
  `LOOM_HSTS_MAX_AGE_SECONDS` (default `31536000`, one year); a browser honours it only
  over HTTPS. It covers the whole host name on every port, so give Loom its own host name,
  or set `0` when the name is shared with a service that must stay reachable over plain
  HTTP. Set `0` too to let the terminator send its own, with `includeSubDomains` or
  `preload` if the domain wants them. Frame denial and `Referrer-Policy` come from Loom
  too ([response headers](../architecture/security.md#response-headers)).
- uvicorn honours `X-Forwarded-For` and `X-Forwarded-Proto` only from the peers in
  `LOOM_TRUSTED_PROXIES` (default `127.0.0.1`); set it to your proxy's address or
  network. `X-Forwarded-Host` is never read: client-facing URLs come from
  `LOOM_PUBLIC_BASE_URL`.
- Behind a load balancer (several replicas behind one URL) `LOOM_TRUSTED_PROXIES` is
  required: set it to the balancer's addresses or CIDRs. Left at the default, every
  request arrives from the balancer's address, so all clients share one sign-up and
  sign-in limit (`signup.agent` allows 5 an hour for the whole deployment) and one
  caller's failed sign-ins lock everyone out. `loom doctor` warns (`trusted_proxies`)
  when the setting is the default and a day's sign-in and sign-up attempts all came
  from one non-loopback address.
- With `compose.yaml` or `dev/docker-compose.cloud.yml` and a proxy on
  the host, the proxy reaches Loom through the published port, so Loom sees the Docker
  network's gateway as the peer, not `127.0.0.1`. Set `LOOM_TRUSTED_PROXIES` to that
  gateway, which
  `docker network inspect <project>_default -f '{{range .IPAM.Config}}{{.Gateway}}{{end}}'`
  prints. Left at the default, forwarded headers are dropped, URLs say `http://` and
  every client shares the proxy's address for rate limits and sign-in lockouts. Every
  process on the host also arrives from that gateway, so trust it only on a host you
  control.
- A non-loopback `LOOM_BIND_HOST` refuses to start without `LOOM_PUBLIC_BASE_URL`, and,
  unless `LOOM_ALLOW_INSECURE=1`, with auth off, `LOOM_MCP_AUTH_MODE=open` (every MCP tool
  would run with no principal), `LOOM_SELF_SIGNUP=open` (unless OIDC sign-in closes it)
  without `LOOM_IDENTITY_PROVIDER=trust-network`, the dev JWT secret, or a key below the
  minimum size (an HMAC `LOOM_JWT_SECRET` shorter than 32 bytes, or an RSA root,
  `LOOM_JWT_PUBLIC_KEYS_JSON` or inline end-user issuer key under 2048 bits; only the
  length is checked; a key fetched from `jwks_url` is not checked). With auth off, any
  request whose `Host` is not a loopback host or the public URL's host gets `421` (DNS
  rebinding). A request from a page on another origin (an `Origin` that is not the
  server's own, or a `Sec-Fetch-Site` of `cross-site` or `same-site`) gets `403` unless
  `LOOM_CORS_ORIGINS` lists that origin: every request with auth off except following a
  link to a page, and every non-GET request with auth on, since in proxy mode the proxy
  adds the bearer itself. With `LOOM_PUBLIC_BASE_URL` set the `Origin` must be exactly
  that scheme, host and port; without it, an `Origin` with the request's `Host` (host and
  port, any scheme) counts. A proxy that rewrites `Host` needs `LOOM_PUBLIC_BASE_URL` set
  for the dashboard's own calls to count as same-origin.
- In a container the server listens on every interface, so the check trusts the
  declared `LOOM_BIND_HOST`, not the socket: it must match the address the compose
  file publishes the port on.
- Raise the file-descriptor limit on anything that holds many connections; the compose
  files set `nofile` to 65536.
- `/docs`, `/redoc`, `/openapi.json` and `/v1/api/openapi.json` answer without a token.
  They describe the API and return no data. There is no setting to turn them off; deny
  those paths at the proxy if the API surface should not be visible.

Carry the choices in `deploy/proxy/nginx.conf` over to your own front end:

| Setting                                             | Why                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `client_max_body_size 64m`                          | Above `LOOM_MAX_REQUEST_BYTES` (32 MiB), so Loom's own JSON 413 answers an oversized request.                                                                                                                                                                                                                                                                                                                                         |
| `client_max_body_size 2g` on `/v1/knowledge.upload` | Loom bounds an upload itself (`LOOM_KNOWLEDGE_UPLOAD_MAX_BYTES`, a source worker's original `LOOM_KNOWLEDGE_SOURCE_WORKER_MAX_ORIGINAL_BYTES`, at most 2 GiB) and answers its own 413. The proxy spools each body to its temp path before Loom, and so its auth, sees the request: give that disk room for the uploads in flight at this size, or lower it to your largest upload cap, or bound each client's uploads (`limit_conn`). |
| `proxy_read_timeout 600s`                           | A strong-tier `memory.ask` can run for minutes.                                                                                                                                                                                                                                                                                                                                                                                       |
| `proxy_request_buffering` on (the default)          | A body reaches Loom whole, so a client that stalls mid-body holds none of Loom's body pools.                                                                                                                                                                                                                                                                                                                                          |
| `proxy_buffering off`                               | Streams responses as Loom writes them.                                                                                                                                                                                                                                                                                                                                                                                                |
| `proxy_next_upstream off`                           | Never replays a POST on another upstream.                                                                                                                                                                                                                                                                                                                                                                                             |
| `X-Forwarded-For $remote_addr`                      | Replaces any client-sent chain, which this hop cannot tell from a forged one.                                                                                                                                                                                                                                                                                                                                                         |
| `X-Forwarded-Proto` from the terminator             | Keeps the client-facing scheme, so Loom hands clients `https://` URLs.                                                                                                                                                                                                                                                                                                                                                                |
| `access_log off`                                    | The request ledger (`loom.agent_events`) is the access log.                                                                                                                                                                                                                                                                                                                                                                           |

### TLS on the Loom port

- `LOOM_TLS_CERT_FILE` is a PEM certificate chain and `LOOM_TLS_KEY_FILE` its PEM key, not
  encrypted (a key that needs a passphrase is refused); set both or neither. With both, the
  port answers TLS only: a plain HTTP request gets no answer, so the proxy and every health
  check use `https://`.
- Turning TLS on or off on a running deployment changes the port for every client at once:
  a replica that restarted answers only the new scheme, one that did not only the old. Plan
  a window for the switch, or start a second deployment with TLS on and move the clients to
  it.
- `LOOM_TLS_MIN_VERSION` is the lowest TLS version the port accepts: `1.2` (the default)
  or `1.3`. Choose `1.3` when every client of the port speaks it.
- Each web process checks both files at every handshake and loads them again after a
  change, so a renewed pair is served without a restart; a connection already open keeps
  the certificate it started with. A pair that does not load (a key that does not match
  the certificate, or one file replaced before the other) logs a warning and leaves the
  last good pair in place until the files change again; files the server cannot read yet
  (their mode, a missing file) leave it in place until a handshake can read them. Replace
  each file in one rename, or both at once as a Kubernetes Secret mount does. A server
  that starts while the pair does not load refuses to start. A web process that uvicorn
  starts in place of one that exited, while the pair does not load, logs it, waits 10 s
  and exits, and uvicorn starts it again; the other web processes keep serving their last
  pair.
- A key file every user on the host can read logs a warning at start.
- The pair is loaded once before the web processes start, so one that does not load stops
  the start. `scripts/serve.sh` (the image) and `loom serve` serve it; a server started
  another way (`uvicorn server.main:app`, `make server`) refuses to start with the
  settings set rather than serve plain HTTP.
- The server's user must be able to read both files (`loom`, uid 999, in the image).
- The image's health check reads `LOOM_TLS_CERT_FILE` from the container's environment
  to choose `https://`, and does not verify the certificate of its own loopback port:
  set the pair in the environment, not only in a settings file, or the check fails.
- The compose files serve plain HTTP: their health checks, which replace the image's, and
  `loom up` use `http://`.
- The proxy verifies Loom's certificate against the CA that issued it, under the name it
  connects to. With nginx: `proxy_ssl_verify on`, `proxy_ssl_trusted_certificate`,
  `proxy_ssl_name` and `proxy_ssl_server_name on`.
- The cell probe listener (`LOOM_CELL_PROBE_PORT`) serves plain HTTP, and `loom router
serve` refuses to start with the settings set.

## Container images

The repository [`Dockerfile`](../../Dockerfile) builds the server image every rung uses:

| Stage              | Produces                                                                                                                                                                                                                                                                                          |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `py-builder`       | the server with the `aws`, `code`, `lemma` and `local-embedder` extras                                                                                                                                                                                                                            |
| `local-models`     | the pinned files of `bge-small` and of the `jina-v1-tiny` reranker, fetched and checked by sha256 (`python -m server.embedding.local_models fetch bge-small`, `fetch-reranker jina-v1-tiny`)                                                                                                      |
| `frontend-builder` | the dashboard bundle in `frontend/dist/` (without it its pages return 503; `/v1/admin/*` still answers)                                                                                                                                                                                           |
| `go-builder`       | a pinned, checksum-verified Go toolchain and scip-go for the Go compiler tier                                                                                                                                                                                                                     |
| `node-builder`     | pinned Node and npm, scip-typescript and pnpm for the TypeScript compiler tier; scip-python for the Python tier                                                                                                                                                                                   |
| `jvm-builder`      | the pinned, checksum-verified JDK, Maven and scip-java in `/opt/loom-jvm` for the JVM harness (`scripts/install-jvm-toolchain.sh`)                                                                                                                                                                |
| runtime            | Python 3.12, non-root user `loom` (uid/gid 999), `git`, the `dev/` operator tools, the `scripts/ops` tools the server names (`table_rebuild`, `vector_codec_rebuild`, `materialize_partitions`), the migrations, `bench/fixtures` for `code.calibrate`, the `local-models` files in `/app/models` |

The runtime exposes 7777, has a built-in `/v1/health/ready` healthcheck (10 s interval,
over HTTPS when `LOOM_TLS_CERT_FILE` is in its environment), and
runs `scripts/serve.sh`, which starts uvicorn through `python -m server.core.web_server`
(which also serves the TLS pair) with `LOOM_WEB_WORKERS` processes (unset: one per CPU the container may use, at most one per GiB of memory and at most 8). `LOOM_UVICORN_LOOP`
(`asyncio`, `auto`, `uvloop`) and `LOOM_GRACEFUL_SHUTDOWN_S` (default 10) are read by
that script. Unset, the loop is `asyncio`, in `loom serve` and `make server` too: the
workers and the code ops spawn git, and uvloop forks the whole process for each spawn,
holding its event loop for tens of milliseconds once the heap is a few GB.
`LOOM_BUILD_COMMIT`, stamped at build time, is what `/v1/health` reports as
`build_commit`.

The web processes share small files (rate-limit table, runtime overrides, graph marks) in
`/run/loom`, which the compose files mount as a tmpfs owned by the image's user. With a
plain `docker run`, mount it the same way, `--tmpfs /run/loom:uid=999,gid=999,mode=0700`:
a bare `--tmpfs /run/loom` is root's and open to everyone, so the server passes it over
for `/tmp/loom-<uid>` in the container's writable layer. There, as without a tmpfs, the
files stay in the writable layer, and a restarted container
does not remove an earlier one's; remove the container (`docker run --rm`) rather than
restarting it. With a read-only root filesystem and no tmpfs, several web processes have
nowhere to share: with `LOOM_WEB_WORKERS` unset `scripts/serve.sh` starts one and says
so, and with it set above 1, or with `LOOM_RUNTIME_DIR` pinned to a directory it cannot
use, it stops and says why. Mount the tmpfs, or pin `LOOM_RUNTIME_DIR` to a writable
directory only the server's user can enter (mode 0700: a looser one is refused, not
changed).

Every release publishes a multi-arch image (linux/amd64 and linux/arm64) to
`ghcr.io/clickhouse/loom`, tagged `X.Y.Z`, `X.Y` and, for a stable release, `latest`.
Every image (`loom`, `loom-extractor` and `loom-transcriber`, below) includes build
provenance and an SBOM, and carries a keyless signature from the release workflow (a release
published before the workflow signed carries none). Check one with cosign 3 or later:

```bash
cosign verify ghcr.io/clickhouse/loom:X.Y.Z \
  --certificate-identity https://github.com/ClickHouse/loom/.github/workflows/release.yml@refs/tags/vX.Y.Z \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

The signature is on each image's multi-arch index, so verify the tag or the index digest
(the `Digest:` line of `docker buildx imagetools inspect ghcr.io/clickhouse/loom:X.Y.Z`), not
one architecture's. The one-line installer pins `X.Y.Z` in its generated `.env`; pin an immutable
version (or that index digest) in production rather than tracking `latest`
([release process](../development/release-process.md)).

The document extractor service (the parsers, apart from the server: [document
extraction](../architecture/document-extraction.md)) is an image of its own, built by
[`extractor/Dockerfile`](../../extractor/Dockerfile) from `extractor/uv.lock` and
published as `ghcr.io/clickhouse/loom-extractor` with the same tags. It runs as uid
10001, which owns nothing in the image, listens on 8790 and has a `/healthz`
healthcheck. `compose.yaml` runs it as the `extractor` service, at `LOOM_VERSION` like
the server: on a network of its own that is internal (no route out) and that only the
`loom` service shares, with no published port, a read-only root filesystem, every
capability dropped, `no-new-privileges` and a memory, CPU and process bound. That
network lets the service's process reach `loom`; each extraction's process can make no
socket at all, so the one a hostile file could take over reaches neither `loom` nor
anything else while extractions run one at a time, as the compose stack runs them
([document extraction](../architecture/document-extraction.md#the-service-boundary)).
The service gets one variable, the token; the server reads `LOOM_DOCUMENT_EXTRACTOR_URL`
(`http://extractor:8790`) and `LOOM_DOCUMENT_EXTRACTOR_TOKEN` from `.env`, which the
installer writes, a new token per install, and adds to an install from before the
service (a URL already there is kept). `LOOM_EXTRACTOR_IMAGE_REPOSITORY` names another
image, as `LOOM_IMAGE_REPOSITORY` does the server's. The development stack (`make dev`)
builds it from the checkout. The stacks that bring their own ClickHouse
(`dev/docker-compose.cloud.yml`, `dev/docker-compose.replicas.yml`, the blue/green
colours) run none: point `LOOM_DOCUMENT_EXTRACTOR_URL` and
`LOOM_DOCUMENT_EXTRACTOR_TOKEN` at an extractor you run, or the server reports every
format unavailable.

The transcriber, the same Dockerfile's `stt` target, turns audio and video into timed
transcripts with its bundled models, or sends the speech of each file to an
OpenAI-compatible transcription endpoint you name. It is published as
`ghcr.io/clickhouse/loom-transcriber` with the same tags, runs as uid 10001, listens on 8790
and answers `/healthz` once its startup check has transcribed a bundled clip. The Helm chart
runs it when `transcriber.enabled` is set ([Kubernetes](kubernetes.md#transcriber)); the
compose stack does not.

The matching GitHub Release carries `loom-stack.tar.gz`, its SHA-256 file, and
`install.sh`. The bundle is the supported source-free laptop deployment: it contains
Compose plus the ClickHouse configuration/dictionary the stack needs, while the UI and
server stay in the image. Each release's `install.sh` installs that release; running the
install command again preserves `.env` (apart from advancing the pinned `LOOM_VERSION` and
giving an `.env` without an extractor token one, and the extractor URL unless it names its
own) and volumes. An older release's `install.sh` run over a newer install refuses; a
downgrade on purpose follows [downgrading an installer
install](./upgrades.md#downgrading-an-installer-install).

## Release files

Each file on a GitHub Release has a keyless signature from the release workflow, in a Sigstore
bundle beside it named `<file>.sigstore.json` (a release published before the workflow signed its
files has none). While the workflow publishes a release again, a replaced file verifies once its
new bundle is attached; one that still does not verify after the release run finished is reported
as [SECURITY.md](../../SECURITY.md) describes. Download a file with its bundle and check it with
cosign 3 or later:

```bash
url=https://github.com/ClickHouse/loom/releases/download/vX.Y.Z
curl -fsSLO "$url/loom-stack.tar.gz" -O "$url/loom-stack.tar.gz.sigstore.json"
cosign verify-blob loom-stack.tar.gz --bundle loom-stack.tar.gz.sigstore.json \
  --certificate-identity https://github.com/ClickHouse/loom/.github/workflows/release.yml@refs/tags/vX.Y.Z \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## N identical replicas

Every replica runs the same image and the same environment, with
`LOOM_BACKGROUND_WORKERS=auto`, and keeps nothing on disk another replica needs:
documents, keys, configuration and the worker lease are in ClickHouse, and each replica
clones its own git mirrors. A load balancer sends any request to any replica; no
session is sticky.

```mermaid
flowchart LR
  C[Clients] --> P["load balancer / nginx :7777"]
  P --> R1["loom-1"]
  P --> R2["loom-2"]
  P --> RN["loom-N"]
  R1 --> CH[(ClickHouse)]
  R2 --> CH
  RN --> CH
```

The replica that holds the `workers_supervisor` lease runs the background workers in a
child process, so it answers requests as fast as the others. When it stops, another
replica takes the lease.

`dev/docker-compose.replicas.yml` is the reference: two replicas behind nginx
(`deploy/proxy/replicas.conf`), ClickHouse from `.env`, no shared volumes. Its nginx is
not readiness-gated: open-source nginx has passive checks only, so it skips a replica
whose connect is refused but keeps routing to one that is up and not ready (keys not
loaded, configuration drift, warm-up) or draining. In production, put the replicas
behind a balancer that probes `/v1/health/ready`: a Kubernetes readiness probe, HAProxy,
Envoy, a cloud load balancer's target group or nginx Plus.

| Probe     | Path               | Configure                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| --------- | ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Startup   | `/v1/health/ready` | Allow 900 s: a boot can wait that long on another replica's migration lease.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Liveness  | `/v1/health/live`  | After startup only. No ClickHouse call, so a ClickHouse outage does not restart healthy replicas.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| Readiness | `/v1/health/ready` | Every 5 s, with a probe timeout above `LOOM_READINESS_CHECK_TIMEOUT_S` (2 s): a probe waits up to that bound for a required check whose read does not answer, and a prober that gives up sooner counts a failure, on every replica when the store they share is what does not answer. 503 lists the failing checks; `/v1/health` shows the same list under `readiness`. The ClickHouse ping and the migrations ledger are checked only until they first pass; a check that is reported, not required (`keeper`, which keeps reading ClickHouse, `governance_journal` and `restore_recovery_target`), answers a probe from its last answer while one read replaces it. The probe waits for that read only as the first probe of a web process or when that process's last answer is more than 60 s past the check's cache time. Each web process takes its share of the probes, so the gap one process sees is on average the probe period times the web processes; where that exceeds the check's cache time plus that minute, many probes wait, within the same bound. |

A replica that passed its startup checks stays in rotation through a ClickHouse outage,
and its requests answer the retryable 503 `BACKEND_UNAVAILABLE` with `Retry-After`. With
auth required, that lasts until the revocation snapshot or the signing keyring is older
than `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS` (600 s); then every replica is unready. When
one replica alone answers `BACKEND_UNAVAILABLE` (its share of
`loom.request.errors{loom.error_code="BACKEND_UNAVAILABLE"}` by `service.instance.id`),
its own path to ClickHouse fails: its node, resolver or network.
Readiness does not remove it and liveness does not restart it: cordon the node or delete
the pod.

Kubernetes (the container's probes; the [Helm chart](./kubernetes.md) sets them):

```yaml
startupProbe:
  httpGet: { path: /v1/health/ready, port: 7777 }
  periodSeconds: 10
  timeoutSeconds: 3
  failureThreshold: 90 # 900 s
livenessProbe:
  httpGet: { path: /v1/health/live, port: 7777 }
  periodSeconds: 10
  timeoutSeconds: 3
  failureThreshold: 3
readinessProbe:
  httpGet: { path: /v1/health/ready, port: 7777 }
  periodSeconds: 5
  timeoutSeconds: 3
  failureThreshold: 2
```

HAProxy:

```text
backend loom
  option httpchk GET /v1/health/ready
  http-check expect status 200
  default-server inter 5s fall 2 rise 1
  server loom-1 loom-1:7777 check
  server loom-2 loom-2:7777 check
```

Envoy (on the cluster):

```yaml
health_checks:
  - timeout: 3s
    interval: 5s
    unhealthy_threshold: 2
    healthy_threshold: 1
    http_health_check: { path: /v1/health/ready }
```

With a 5 s interval and 2 failures, a draining replica is out of rotation in about
10 s, inside the 15 s `LOOM_SHUTDOWN_READY_DELAY_S`.

A stop is a drain. On SIGTERM a replica answers 503 on `/v1/health/ready` and keeps
serving for `LOOM_SHUTDOWN_READY_DELAY_S` (15 s), closing each kept-alive connection after
its response. Then uvicorn closes the port and waits up to `LOOM_GRACEFUL_SHUTDOWN_S`
(10 s) for requests in flight, the lifespan drains get at most 40 s, and the process
retires its provider participant row last. Give the container 75 s
(`stop_grace_period: 75s`, Kubernetes `terminationGracePeriodSeconds: 75`).

Behind a load balancer, set `LOOM_TRUSTED_PROXIES` to its address, or every client counts
as the balancer for the sign-in limits.

## Zero-downtime pair

`redeploy.sh` runs two copies ("colours") of the stack and switches traffic between them
at a proxy. It deploys the tip of `origin/main` by default. To deploy a qualified
source commit, use `--target-commit <full-sha>` from a clean checkout at that commit.

```mermaid
flowchart LR
  C[Clients] --> P["nginx loom-proxy :7777"]
  P -->|"upstream.conf names one"| B["loom-blue :7781 + loom-blue-workers"]
  P -.->|idle or stopped| G["loom-green :7782 + loom-green-workers"]
  B --> CH[(ClickHouse)]
  G --> CH
  B --- V["shared: .env, code mirrors, loom-shared"]
  G --- V
```

- `dev/docker-compose.colour.yml`, started once per colour as its own compose project
  (`LOOM_COLOUR=blue|green`, `LOOM_COLOUR_PORT=7781|7782`), gives each colour a web
  container (`loom-<colour>`, workers `off`) and a workers container
  (`loom-<colour>-workers`, workers `auto`, no published port). The colours share `.env`,
  the code mirrors and a `loom-shared` volume with the rate-limit table. The supervisor
  lease is in the deployment's stores.
- `dev/docker-compose.proxy.yml` runs nginx (`loom-proxy`) on host `:7777` with
  `deploy/proxy/nginx.conf`. It forwards to the colour named in
  `var/proxy/upstream.conf` (template: `deploy/proxy/upstream.conf.example`). A swap is
  a file write plus `nginx -s reload`; no port is rebound. nginx re-resolves the colour's
  name through Docker's DNS, so a colour container that restarts on a new address is
  reached again, within about 30 s of coming back (nginx answers 502 meanwhile).

Once per host, before the first redeploy, load the AppArmor profile the colours run the
repository-job sandbox under, then check it in a throwaway container built from the
checkout about to be deployed
([repository-job sandbox](./code-index-operations.md#repository-job-sandbox) has both
commands):

```bash
sudo install -m644 deploy/apparmor/loom-repo-sandbox /etc/apparmor.d/loom-repo-sandbox
sudo apparmor_parser -r -W /etc/apparmor.d/loom-repo-sandbox
```

Prepare the [writable git mirror directory](./code-index-operations.md#prerequisites)
before the first redeploy.

[`redeploy.sh`](../../redeploy.sh), run from the deploy checkout:

1. in ordinary mode, fetches `origin/main` and rebases onto it, refusing a dirty tree that is behind and
   asking before it ships changes to migrations, compose files, the proxy, the
   `Dockerfile`, `.env.example`, the dependency manifests or itself;
2. runs [`dev/apparmor_check.sh`](../../dev/apparmor_check.sh): the colour compose
   names the AppArmor profile `loom-repo-sandbox`, so the host must run AppArmor and
   have the profile loaded, or Docker would refuse to start the colour;
3. runs [`dev/redeploy_preflight.sh`](../../dev/redeploy_preflight.sh): the running
   `build_commit` against the target (exit 3 means nothing to deploy), who holds the
   port, and `loom migrate --dry-run --strict`;
4. builds and starts the idle colour while the active one serves;
5. waits, within `LOOM_REDEPLOY_READY_TIMEOUT_S` (default 180 s), for its `/v1/health`
   to report `status: ok` with an empty `schema.pending`, and for its workers container
   to be healthy;
6. runs [`dev/sandbox_probe.sh`](../../dev/sandbox_probe.sh) to check mirror directory
   access and the repository-job sandbox in both containers. If either check fails,
   the deploy removes the staged containers and leaves the old colour serving;
7. rewrites `upstream.conf` and reloads nginx;
8. tags the old colour's image `loom:prev` and stops the old colour (15 s not ready,
   uvicorn drains for up to 10 s, then the lifespan; `docker stop -t 75`). The old containers are **stopped, not removed**;
9. checks health through `:7777` and records the deploy in `var/deployed.json`.

| Command                    | Does                                                                                     |
| -------------------------- | ---------------------------------------------------------------------------------------- |
| `./redeploy.sh`            | the sequence above; exits without a change when already at `origin/main`                 |
| `./redeploy.sh --force`    | rebuild and swap even with no new commits                                                |
| `./redeploy.sh --rollback` | start the stopped previous colour, health-check it, swap the proxy back (no schema step) |
| `./redeploy.sh --status`   | which colour serves, each colour's build, container state and workers lease              |
| `loom deploy-delta`        | after about 30 minutes: ledger and ClickHouse statement shapes on each side of the swap  |

To deploy a qualified commit independently of later changes on main, prepare a clean
deployment checkout at its full commit SHA and run:

```sh
./redeploy.sh --target-commit <full-commit-sha>
```

This mode fetches main without rebasing or changing HEAD. Tracked edits and untracked
files refuse deployment. Keep staged configuration files outside that checkout; the
ignored deployment `.env` and `var` remain its normal configuration and state bindings.
The build and health identity use the full commit, and a mismatched idle build cannot
take traffic. Source identity is checked again after building and before booting.

To apply another configuration at the same source commit, update the deployment's
`.env` through the normal configuration procedure and run:

```sh
./redeploy.sh --target-commit <same-full-commit-sha> --reapply-config
```

This is another ordinary blue/green deployment, with all migration, readiness,
provider, sandbox, proxy, worker and rollback checks. It admits an intentional
same-build deployment; it does not permit an unhealthy swap. Keep the same full
commit for every stage and start final observation after the final configuration.
Each invocation builds an image: equal source commits do not prove equal image digests.
The selector does not fetch a release image or select an image digest.

`LOOM_PREFLIGHT_STRICT=0` turns ledger-only rows and checksum drift into a report instead
of a stop. `LOOM_PUBLIC_HEALTH_URL`, when set, is probed last.

Rollback needs no schema step because every migration is additive
([upgrades](./upgrades.md#rollback)). The stopped colour is the rollback: never run
`docker container prune` on the host
([backup and recovery](./backup-and-recovery.md#the-rollback-colour)). Across
[the full stop from 1.4](./upgrades.md#the-full-stop-from-14) the pair does not swap, and
the stopped 1.4 colour starts again only on the restored backup the stop took. The new
colour's workers take the supervisor lease within seconds of the old one stopping.

To adopt the pair from a single container: `redeploy.sh` refuses to start while
`loom-server` holds `:7777`. Bring up `loom-blue`, stop `loom-server`, then start the
proxy (`docker compose -p loom-proxy -f dev/docker-compose.proxy.yml up -d`).

## Production checklist

| Step            | Do                                                                                                                                                                                                                                                                                                                                                                        |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| ClickHouse      | Cloud or a self-managed server with a Keeper, 26.8.66.20 or later, prepared with `loom ch-setup` ([requirements](#clickhouse-requirements)). `LOOM_CH_*` set; TLS on; nothing between Loom and it retries a request. Across a WAN, `LOOM_LATENCY_BUDGET_MULTIPLIER≈20`. On a self-managed server, `system_logs.xml` in `config.d/` ([log retention](#log-retention)).     |
| Providers       | Real embedder and LLM with keys; `LOOM_REQUIRE_REAL_PROVIDERS=true`. Choose the embedder once. Only the LLM workers you want; check the cost cap.                                                                                                                                                                                                                         |
| Identity        | `LOOM_AUTH_REQUIRED=true` and `LOOM_IDENTITY_PROVIDER` set explicitly. Platform admins named with `loom set-host`. Know `loom claim-release` before you need it.                                                                                                                                                                                                          |
| Keys and tokens | A generated `LOOM_JWT_SECRET`, stored where a moved deployment can get it; a rotation plan (`loom signing-key rotate`). Service tokens minted with `--ttl-days` and a re-mint schedule; a token without `exp` is retired only by `loom revoke-token`.                                                                                                                     |
| Proxy           | TLS terminator in front; container port not reachable directly; the nginx choices above; CORS off or listed. `LOOM_TRUSTED_PROXIES` set to the proxy or load balancer.                                                                                                                                                                                                    |
| Replicas        | Identical replicas with `LOOM_BACKGROUND_WORKERS=auto`; startup, liveness and readiness probes as in [N identical replicas](#n-identical-replicas); 75 s stop grace. `.env` validated with `docker compose … config`.                                                                                                                                                     |
| Deploys         | A pinned image or commit. With the pair, keep the stopped colour. Read the [upgrade procedure](./upgrades.md#upgrade-procedure) once before the first cut.                                                                                                                                                                                                                |
| Host            | For the pair, an AppArmor host with `deploy/apparmor/loom-repo-sandbox` loaded and its throwaway-container check passed ([repository-job sandbox](./code-index-operations.md#repository-job-sandbox)).                                                                                                                                                                    |
| Backups         | Cloud's native backups, or `BACKUP DATABASE` / a backup tool on OSS ([choosing a backup](./backup-and-recovery.md#choosing-a-backup)). Rehearse with `./scripts/ops/backup_drill.sh`, and with `--postgres` on a restored copy or point-in-time clone of a cell's Postgres (`LOOM_PG_DRILL_DSN`) to time its restore; after a restore run `loom compliance verify-chain`. |
| Monitoring      | Route on `/v1/health/ready`, alert on `/v1/health` ([watch](./monitoring.md#watch)); run `loom doctor` after each configuration change; wire [the alerts](./monitoring.md#what-to-alert-on); set `LOOM_OTEL_EXPORTER` and `LOOM_LOG_FORMAT=json`.                                                                                                                         |
| Size            | Scale web replicas and `LOOM_WEB_WORKERS` by signal. The live `loom.instances` rows count the replicas the rate limits divide by; `LOOM_REPLICA_COUNT` is only their floor ([failure and recovery](../architecture/failure-and-recovery.md), [performance tuning](../guides/performance-tuning.md)).                                                                      |

## Related

- [Monitoring](./monitoring.md), [upgrades](./upgrades.md),
  [backup and recovery](./backup-and-recovery.md), [troubleshooting](./troubleshooting.md)
- [Security](../architecture/security.md): the threat model
- [Configuration reference](../reference/configuration.md): every setting
