# Tracker record contract

The `tracker.*` ops, and the tracker legs of `code.*` and `loom_search`, read a team's
issues, pull requests and incidents live from the team's own ClickHouse with a read-only
credential. Loom does not copy the record. Every statement is written against one logical
model, the **contract**: the tables and columns below.

A team connects its schema in one of two ways:

| Mode    | How                                                                                                                                        |
| ------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| Views   | The team creates views with the contract's table and column names. Loom reads them as they are.                                            |
| Mapping | Loom lists the tables the credential can read and proposes a mapping. The confirmed mapping is saved as data; nothing is created remotely. |

A mapping is only a projection in front of the contract, so the same statements, tests and
privacy predicates run for every source. The contract as code is
`server/tracker/domain/contract.py` (`REQUIRED`, `OPTIONAL`, `FEATURES`, `ALIASES`), the
mapping is `server/tracker/domain/mapping.py`, and the columns read per table are
`COLUMNS_READ` in `server/tracker/domain/columns.py`.

## Adding a tracker source

1. **Create a read-only ClickHouse user for Loom** with `readonly = 2`. `readonly = 1`
   refuses the per-query settings Loom sends with every read, so no read would run
   (`CREDENTIAL_READONLY_MODE`).

   ```sql
   CREATE USER loom_ro IDENTIFIED BY '…' SETTINGS readonly = 2;
   GRANT SELECT ON system.columns TO loom_ro;
   -- views mode: the views only
   GRANT SELECT ON loom_tracker.* TO loom_ro;
   -- mapping mode instead: each mapped table
   GRANT SELECT ON tracker_db.tickets TO loom_ro;
   ```

2. **Views mode only: create the views.** A database (say `loom_tracker`) with
   `github_issues`, `github_prs` and `edges`, plus any optional tables you have data for.
   Create them `DEFINER = CURRENT_USER SQL SECURITY DEFINER`, so `loom_ro` needs `SELECT`
   on the views and nothing on the tables behind them. A plain view reads with the
   reader's own rights, and every read would fail with `ACCESS_DENIED`; the registration
   check catches this and names the fix. A source outside ClickHouse can sit behind a
   `PostgreSQL`, `MySQL` or `S3` engine table. `tracker.contract` returns every table and
   column with what it holds and a blank view template per table, including the
   `loom_item_id(family, key)` and `loom_uuid5(name)` SQL functions for the ids.

3. **Register the source.** Any signed-in member of the org can, from the dashboard's
   _Add a tracker_ flow ([tracker overview](overview.md#adding-a-tracker-from-the-dashboard))
   or with the ops below; the registrant becomes the first `admin` of the tracker
   namespaces. A sign-in carries the `writer` role, which `tracker.source.add`,
   `set_mapping`, `rotate` and `remove` ask of the token itself: they name no namespace,
   so no grant raises a token whose own role is `viewer`. Before anything is written
   Loom checks that the host resolves to a public address (`HOST_REFUSED`), that the
   credential is read-only (`CREDENTIAL_NOT_READONLY`,
   `CREDENTIAL_READONLY_MODE`), that it can connect (`SOURCE_UNREACHABLE`) and that the
   schema or mapping meets the contract (`CONTRACT_FAILED`). Read-only means every access
   type `SHOW GRANTS` and `SHOW GRANTS FINAL` list, the granted roles' types included,
   is `SELECT`, a `SHOW` of databases, tables, columns or dictionaries, `dictGet` or
   `CREATE TEMPORARY TABLE`, and nothing is granted `WITH GRANT OPTION` or
   `WITH ADMIN OPTION`, on a nested role either; any other type is refused. Every role
   granted to the user must be a default role, so the check sees its whole chain. A
   server that does not accept `SHOW GRANTS FINAL` is refused (`SOURCE_UNREACHABLE`). With
   `dry_run: true` a failing schema comes back as the report instead, with a
   `CREATE OR REPLACE VIEW` draft per failing table.

   | Op                           | Does                                                                                                                                                                                                                                                            |
   | ---------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
   | `tracker.contract`           | The contract and view templates, before any connection.                                                                                                                                                                                                         |
   | `tracker.source.inspect`     | Connects and lists every readable table with its columns, plus a proposed mapping. Writes nothing.                                                                                                                                                              |
   | `tracker.source.add`         | `name`, `host`, `port` (8443), `secure` (true), `database`, `user`, `password`, `namespaces`, optional `mapping`; `dry_run: true` runs every check and writes nothing. With `store: loom`, `namespaces` and `store_spec` alone ([Loom's store](loom-store.md)). |
   | `tracker.source.set_mapping` | Replace a registered source's mapping (`dry_run` too); `mapping: null` returns it to views mode. With `store`, switch the store it reads ([switching stores](loom-store.md#switching-stores)).                                                                  |
   | `tracker.source.check`       | Re-run the contract check now.                                                                                                                                                                                                                                  |
   | `tracker.source.rotate`      | Replace the credential, also the one a binding on Loom's store keeps for switching back.                                                                                                                                                                        |
   | `tracker.source.remove`      | Retire it and its namespaces (`confirm`).                                                                                                                                                                                                                       |
   | `tracker.source.list`        | Every source of the org: contract verdict, breaker state, namespaces and the caller's standing in each. No credential is ever returned.                                                                                                                         |

   Each entry of `namespaces` is `{namespace, repos, restricted, join_policy}`: `repos` are
   the `Org/repo` prefixes of `source_id` the namespace may read (a repository not listed is
   never read); `restricted` makes it a private record; `join_policy` is `open` (default) or
   `approval` for a standard namespace. An entry of `repos` is `Org/repo`, each part at most
   100 characters of ASCII letters, digits, `_`, `.` and `-`; the white space around an
   entry is stripped and an empty entry is dropped. `tracker.source.add` and
   `tracker.source.inspect` refuse any other entry with `BAD_REPO` and name its position in
   the list as sent, counted from 0 (`namespaces.0.repos.2`, or `repos.2` for `inspect`),
   without quoting it; the dashboard's mapping editor sends only the entries the rule
   accepts. Self-service registration is on by default in every org
   (`LOOM_TRACKER_SELF_SERVICE_ENABLED`, at most `LOOM_TRACKER_SELF_SERVICE_MAX_SOURCES` per
   org, default 10; `LOOM_TRACKER_SELF_SERVICE_ALLOW_PRIVATE_HOSTS=true` for a local
   development ClickHouse). The password is stored encrypted and never returned, and a
   removed source's row keeps none. It is sealed under the deployment's sealing root
   (`LOOM_SEALING_SECRET`, or the root `LOOM_SEALING_KMS_KEY` unwraps). When neither that
   root nor `LOOM_SEALING_SECRET_PREVIOUS` opens it,
   Loom does not connect to the source: its namespaces answer as unavailable, and `inspect` by
   name, `check` and `set_mapping` answer `CREDENTIAL_REFUSED`. Enter the credential again with
   `tracker.source.rotate`, or have the operator set `LOOM_SEALING_SECRET_PREVIOUS` to the root
   that sealed it and run `loom secrets reseal`. `inspect` by name needs `admin` on one of the
   source's namespaces; `set_mapping`, `rotate` and `remove` need it on every one, since
   each changes what every namespace of the source reads. A standard namespace is decided by
   the gate at `admin`, and a restricted one by the restricted gate's rules except that the
   token need not name it; registering the source is not enough once the registrant's grant is
   revoked ([restricted namespaces](../../architecture/security.md#restricted-namespaces)). A
   dashboard session of anyone but an org or platform admin is a `writer` token, so it cannot
   change or retire a source with a private (restricted) namespace: that takes a token with
   the `admin` role, which an operator mints with `loom mint-token --roles admin`. The page
   shows those buttons disabled with the reason; the server decides.

   A source's changes take turns. `tracker.source.add`, `set_mapping`, `set_audience`,
   `rotate` and `remove` run their checks first, then hold the source while they read its
   registry row again and write it with their one change. A change made during another
   call's checks is kept: two namespaces' audiences declared at once both hold, and an
   audience declared during a rotation is stored with the new credential. A call answers
   503 `GRANT_BUSY` and writes nothing when another change of the source holds it for more
   than 10 seconds, or when what the call checked was replaced meanwhile: for
   `set_mapping`, `set_audience`, `rotate` and `remove` the source itself, removed and
   registered again under its name; for `set_mapping` and `rotate` the source's endpoint,
   credential, mapping or store (a rotation, another mapping, a store switch or a new store
   spec, or the stored password sealed again under the sealing root, which
   `loom secrets reseal` does and so does another change's write while a previous root
   opens it); and for those two and `remove` the namespaces the source feeds. Send the
   same call again: it checks the source as it is then. On `add` and `rotate`, which are
   not idempotent, the refusal carries `retryable: false`;
   the call wrote nothing and is safe to send again. A call that cannot read the registry
   while it holds the source answers 503 `BACKEND_UNAVAILABLE` with
   `reason: "sources_registry_unread"` and `retryable: true`, on any of the five ops:
   nothing was written, so send it again. A call that finds the source removed since it
   began answers `NOT_A_SOURCE`, and an `add` whose name another add registered meanwhile
   answers `SOURCE_EXISTS`; neither writes anything.

   An operator can configure the same source instead ([configuration](#configuration)); a
   configured entry wins over a registered one of the same name and is changed only in
   configuration (`SOURCE_FROM_CONFIG`).

   A removed source leaves its namespaces soft-deleted. A later add that names one, by an
   admin of it, registers it again, live, before it stores the source; a soft-deleted
   namespace of another kind is in use (`NAMESPACE_TAKEN`). A restricted one is taken back
   only with `restricted: true` (`BAD_NAMESPACE` otherwise), keeping a `closed` join rule
   it had: its restriction decides what the source reads, and an add never widens a name's
   restriction. Its grants come back with it, those of readers who joined it while it was
   standard included: an add that takes a standard name back restricted is followed by
   `grants.list` and a revoke of the readers it no longer wants.

4. **Loom creates the namespaces' directory rows**: `kind = tracker`, private,
   `classification = restricted` for a restricted namespace, `join_policy` `open` (or
   `approval`) for a standard one and `approval` for a restricted one, or `closed` when
   its name is taken back from a closed restricted namespace.

5. **Readers join.** `namespace.join` with `role: "viewer"` on an open tracker namespace
   admits at once, service accounts included. A restricted one takes no join from a reader
   with no grant or request there, and answers as for an absent name: its admin adds the
   reader (`grants.invite` for a person, `grants.create` for a service account), and the
   reader's token must name the namespace
   ([identities and namespaces](../../concepts/identities-and-namespaces.md)).

6. **Link the tracker to a repository** so agents working in that checkout read it:
   `code.repo.set_source` with `tracker_namespaces` (repository `admin`), the repository
   card in the dashboard, or, for the operator's own repositories only,
   `LOOM_TRACKER_CODE_NAMESPACE_BINDINGS_JSON`. A repository may link several trackers in
   order; the first is the primary, whose numbers are the repository's issue and PR numbers
   ([linking a tracker](overview.md#linking-a-tracker-to-a-repository)).
   `tracker.binding` reports what a code namespace resolves to for the caller.

## Configuration

The operator's form of the same entry:

```bash
LOOM_TRACKER_SOURCES_JSON='{
  "sources": {
    "widgets": {"host": "abc.clickhouse.cloud", "port": 8443, "secure": true, "database": "loom_tracker"}
  },
  "namespaces": {
    "tracker-widgets":         {"org": "acme", "source": "widgets", "repos": ["acme/widgets"]},
    "tracker-widgets-private": {"org": "acme", "source": "widgets", "repos": ["acme/widgets-private"],
                                "restricted": true, "audience": {"containers": ["acme/widgets-private"]}}
  }
}'
LOOM_TRACKER_CREDENTIALS_JSON='{"widgets": {"user": "loom_ro", "password": "…"}}'
LOOM_TRACKER_CODE_NAMESPACE_BINDINGS_JSON='{"code-widgets*": ["tracker-widgets", "tracker-helpdesk"]}'
```

Credentials sit in their own variable, apart from the map, so the map can be shown and
diffed without the secret. A binding value is one tracker namespace or an ordered list,
primary first; keys are globs over the code namespace names of the operator's
repositories (a self-service repository is linked by its maintainer). A maintainer's
`code.repo.set_source` links replace the map for that repository.

Each namespace entry names the Loom `org` it belongs to, and a call reads only the
namespaces and sources of its own org. A source serves the one org its namespace entries
name. An entry without `org` serves nothing, and so does a source whose entries name two
orgs; each is logged once. A source name holds no `/`. Within an org, an operator source
wins by name over a self-service source of the same name, and an operator entry wins
over a self-service entry for the same namespace. Two orgs may each have a source of one
name: they are separate sources, with their own client, breaker and contract report.

### Source entry options

A source entry may also carry:

- `"mapping"`: the saved mapping ([mapping mode](#mapping-mode)); absent means views mode.
- `"checks": {"from": "<table or table function>", "repo": "Org/repo"}`: where the
  tracker's CI results live, read by `tracker.flaky` and `tracker.test_signal`.
  Resolution: this entry, else the source's own `checks` table, else
  `LOOM_TRACKER_CHECKS_FROM` / `LOOM_TRACKER_CHECKS_REPO` (both empty by default: no CI
  checks). Name a table function rather than a view over it: a view's filter runs on the
  remote side after the scan. With no `repo`, a namespace with a single repository uses
  that one.
- `"bisect": {"code_prefixes": ["src/"]}`: which paths count as source code for bisect;
  absent means any path not under docs, tests, CI, examples or benchmarks. A repository
  with no tracker still bisects over Loom's own PR history (the answer then says
  `candidates_from: "code_history"`).
- `"columns": {"<table>": {"<contract column>": "<your column>"}}`: contract columns your
  tables hold under another name, for example
  `{"github_issues": {"triage_bisect_outcome": "bisect_result"}}`. The live column is
  checked like the one it serves; only plain identifiers are accepted.

Rules:

- A namespace naming an unknown source does not serve (one error line at boot, never a
  guess).
- Each source has its own connection, circuit breaker and time budget, so one team's slow
  service never trips another's breaker.
- Registered sources (`loom.qa_sources`) are re-read every
  `LOOM_TRACKER_SOURCES_REFRESH_SECONDS` (60); a write in the same process refreshes at
  once. A read that began before a write is never applied over the refresh that followed
  that write.
- A server's connection to a source follows what it last read: after a rotated
  credential or a changed address, its next read of the source connects again, and the
  connection to a removed source is closed. A connection that is replaced or closed ends
  once the reads in flight on it have, each within its own budget; no later read waits
  for them. A rotation that stores the user and password a server already connects with
  opens no connection. The breaker of a rotated source is kept.

Every tracker setting is in the [configuration reference](../../reference/configuration.md#tracker).

## Public and private

A tracker namespace is either **standard** or **restricted** (private in the dashboard),
enforced by Loom statement by statement. Every statement reads only the namespace's
`repos`. A row's container is the part of its `source_id` before `#`: `acme/widgets` for
`acme/widgets#12`.

| Table                                                    | Standard namespace         | Restricted namespace                                                                                                             |
| -------------------------------------------------------- | -------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `github_issues`, `github_prs`                            | the public rows of `repos` | the public rows of `repos`, and their private rows in a declared container                                                       |
| `core_incidents`, `support_cases`, `slack_threads`       | refused                    | rows in a declared container, or whose `audience` column holds a declared value                                                  |
| `slack_incidents`                                        | refused                    | every row when the audience declares the incident repository (`LOOM_TRACKER_RESTRICTED_REPOS_JSON.incident`), else by `audience` |
| the instance table ([optional tables](#optional-tables)) | refused                    | rows whose `audience` column holds a declared value                                                                              |
| `qa_bugs`                                                | its public issues          | its public issues, its private issues in a declared container, and its incidents and escalations reached as the tables above are |

A restricted namespace declares its **audience**: `containers` and `values`, up to 300
entries each. Without one it serves nothing. Each `tracker.answer` section answers
`not_provided` with `lacking: ["audience"]`. Every other op that reads the tracker answers
as for a source that cannot serve, without the reason: `tracker.item`, `tracker.release`,
`tracker.component` and `tracker.flaky` answer `tracker_unavailable: true`.
[The check](#checking-a-source) reports the namespace failing, naming it. A table the
audience reaches by nothing is refused, never answered as empty: a `tracker.answer`
section names it under `lacking` as `audience:<table>`. The repositories, containers and
values are bound as query parameters, never written into a statement, and a cached read
is keyed by them, so a changed audience applies on a server's next read once that server
has refreshed its sources: at once on the server that took the change, within
`LOOM_TRACKER_SOURCES_REFRESH_SECONDS` on the others.

`edges` and `rel_instance_mentions` are read only by the ids of rows already admitted,
and an edge counts only when the namespace reads both of its ends: an edge from a row the
namespace reads to one it does not changes nothing it answers, not even a count. The
snapshot tables hold no item rows.

```json
"namespaces": {
  "tracker-widgets":         {"source": "widgets", "repos": ["acme/widgets"]},
  "tracker-widgets-private": {"source": "widgets", "repos": ["acme/widgets"], "restricted": true,
                              "audience": {"containers": ["acme/widgets", "acme/incidents"], "values": ["widgets"]}}
}
```

Here `tracker-widgets-private` reads the private issues and PRs of `acme/widgets`, the
incidents numbered in `acme/incidents`, and the escalations, threads and instances whose
`audience` is `widgets`. In a registered source an admin of the namespace sets the
audience (`tracker.source.set_audience`, or Edit audience in the dashboard); in the
operator's JSON it is the namespace's `audience` key. A restricted namespace is also
gated by the restricted-namespace rules: a direct grant, and a token that names it or
the person's own sign-in.

Three layouts work:

- one view set with an `is_private` column, read by both namespaces (a row policy on
  `is_private` for the read-only user adds a check on the ClickHouse side);
- two view sets with two users, one holding only public rows, registered as two sources;
- a restricted namespace alone.

## The contract

Types are compared by **family**: `String`, `LowCardinality(String)`, `Nullable(String)`,
`FixedString` and `Enum` are one; `DateTime`, `DateTime64` and `Date` are one; the `UInt*`
and `Int*` types and `Bool` are one; `Array(x)` compares on `x`. A view over another store
may differ in codec and nullability, never in shape. The view templates write each family
as its widest type (`UInt64`, `DateTime64(3)`, …).

### Required tables

A source without these does not serve.

**`github_issues`**: one row per issue.

| Column                                                                                       | Family        | Meaning                                                                                                            |
| -------------------------------------------------------------------------------------------- | ------------- | ------------------------------------------------------------------------------------------------------------------ |
| `id`                                                                                         | UUID          | `loom_item_id('issue', key)`, the key `upstream_id` when the view has it, else `source_id` ([item ids](#item-ids)) |
| `source_id`                                                                                  | String        | `Org/repo#number`; the repository must be one the tracker namespace lists                                          |
| `number`                                                                                     | UInt          | the issue number                                                                                                   |
| `url`, `title`, `body`, `author`                                                             | String        | a link a person can open; the title every search reads; the text the duplicate check reads; who opened it          |
| `labels`, `assignees`                                                                        | Array(String) |                                                                                                                    |
| `primary_component`, `severity_level`                                                        | String        | the team's taxonomy; `''` when none                                                                                |
| `state_reason`                                                                               | String        | `completed`, `not_planned`, `duplicate` or `''`                                                                    |
| `affected_versions`, `fix_versions`                                                          | Array(String) | versions the issue affects; versions that carry the fix                                                            |
| `is_flaky_test`, `is_crash_ci`, `is_performance`                                             | UInt          | 0/1 flags; `0` when unknown                                                                                        |
| `has_test`                                                                                   | UInt          | a linked test exists; NULL when unknown                                                                            |
| `error_code`                                                                                 | UInt          | the server error code the report names; `0` when none                                                              |
| `is_private`                                                                                 | UInt          | `1` for a private-repository row                                                                                   |
| `created_at`, `updated_at`, `closed_at`                                                      | DateTime      | `closed_at` is epoch 0 while open                                                                                  |
| `triage_bisect_outcome`, `triage_introduced_commit`, `triage_component`, `triage_confidence` | String        | a triage bot's verdict; served as `''` when the tracker has none                                                   |
| `triage_reproduces_on`, `triage_clean_on`                                                    | Array(String) | likewise, served as `[]`                                                                                           |

**`github_prs`**: one row per pull request.

| Column                                                                                       | Family        | Meaning                                                |
| -------------------------------------------------------------------------------------------- | ------------- | ------------------------------------------------------ |
| `id`                                                                                         | UUID          | `loom_item_id('change', key)`, the key as for an issue |
| `source_id`, `number`, `url`, `title`, `body`, `author`                                      | as above      |                                                        |
| `pr_number`                                                                                  | UInt          | equal to `number`                                      |
| `primary_component`, `severity_level`, `is_private`, `created_at`, `updated_at`, `closed_at` | as above      |                                                        |
| `state`                                                                                      | String        | `open`, `closed` or `merged`                           |
| `is_merged`, `has_test`, `review_requests_test`                                              | UInt          |                                                        |
| `test_types`, `reviewers`, `src_components`                                                  | Array(String) |                                                        |
| `ci_result`, `changelog_category`, `minor_version`, `base_branch`                            | String        |                                                        |
| `is_backport_pr`, `is_cherrypick_pr`, `is_sync_pr`                                           | UInt          | derivative PRs, left out of activity reads             |
| `upstream_pr_number`                                                                         | UInt          | the PR a backport repeats; `0` when none               |
| `additions`, `deletions`, `time_to_merge_days`                                               | UInt          |                                                        |

**`edges`**: links between items.

| Column                 | Family   | Meaning                                                                                                                                                                                   |
| ---------------------- | -------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `from_id`, `to_id`     | UUID     | the end's id over its `source_id`: `loom_item_id` for an issue or pull request, its type read without a `_private` suffix, `uuid5(NAMESPACE_DNS, type \|\| ':' \|\| source_id)` otherwise |
| `from_type`, `to_type` | String   | `github_issue`, `github_pr`, `core_incident`, `support_case`; the template drops a `_private` suffix                                                                                      |
| `rel_type`             | String   | `fixes`, `references`, `duplicate_of`, `caused_by`, `backport_of` (from the backport PR to the PR it repeats), `reverts`, or an alias the namespace registers                             |
| `created_at`           | DateTime |                                                                                                                                                                                           |

Each `rel_type` value is a relation of the namespace's relation registry
(`namespace.register_ontology`, [relation registry](../../architecture/links.md#relation-registry)):
its name or one of its aliases, such as `related_to` for `references` or `backports` for
`backport_of`. Loom answers the relation's name whichever spelling the view writes, and
rows of one relation between the same two items are one link. Loom matches the stored
value exactly, without the case folding the registry applies to an upstream spelling: a
view writes `fixes`, not `Fixes` or `fixed-by`. A spelling that no accepted or retired
relation in the registry maps to is not served, and neither is an inverse such as
`fixed_by`: write the edge from the PR to the issue as `fixes`. A decision relation's
spelling, such as `supersedes` or `decided_in`, is never served: only Loom writes those
links, from decision lineage.

A view writes an item's `id` with the template's expression and an edge's ends by the
ends' `source_id`, since an edge carries no upstream id; [item ids](#item-ids) lists every
form a reader binds. ClickHouse has no `uuid5()`; the `loom_item_id` and `loom_uuid5`
functions `tracker.contract` returns are the RFC 4122 version-5 construction in SQL, equal
to Python's `uuid.uuid5` over the item namespace and the DNS one.

### Item ids

An issue's or pull request's id is `uuid5(TRACKER_ITEM_NS, 'issue:' || key)` (`'change:'`
for a pull request), whose key is `upstream_id` when the source has it ([feature
columns](#feature-columns)) and `source_id` otherwise. `TRACKER_ITEM_NS` is
`uuid5(NAMESPACE_URL, 'loom:tracker-item')`, `09891ca3-7e00-51e5-a5cc-5cdee0d90e71`, and no
visibility enters the id, so an item made private or public keeps it, and an item moved to
another repository keeps it when its `upstream_id` does. A mapped source, the
[GitHub](github-feed.md) and [Linear](linear-feed.md) feeds and the view templates derive
it so. A source without `upstream_id` gets a new id with a move, and `item_aliases` keeps
its edges.

An edge row keeps the id its writer gave each end, so Loom reads an item's edges under
every id an edge row may name it by:

- the row's `id`;
- the stable id;
- the stable id over `source_id`, the form an edge end names the item by;
- the older ids, `uuid5(NAMESPACE_DNS, 'github_issue:' || source_id)` and its
  `github_issue_private:` twin (`github_pr` for a pull request);
- the stable and older ids of each earlier `source_id` `item_aliases` lists for a moved
  item, the eight newest by `moved_at`, a blank one and the item's own left out.

An earlier `source_id` is the item's that moved from it last (the latest `moved_at`, then
the greatest `source_id`), and none of an item's when a current issue or pull request row
holds it, in the namespace's scope or not: a repository renamed and its name reused keeps
each item's edges its own.

The other end of an edge resolves to an item row in the namespace's scope by its `id` or,
where the row's id follows `upstream_id`, by its stable id over `source_id`, or through
`item_aliases` when it names an earlier `source_id` of an item, by the same rule; an end
that resolves to nothing is dropped with its edge. A link held under two ids of an item is
answered once.

A view that writes the older ids keeps resolving: its rows and its edges hold the same
form. An end written under the other visibility form of a current row (while the item was
private, read now that it is public) resolves to nothing, and [the
check](#checking-a-source) counts it as dangling. A view moves to the stable id by
replacing its `id` expression and its edges' end expressions with the template's; do it
once every replica runs a release that derives ids from `upstream_id`
([upgrades](../../operations/upgrades.md#tracker-item-ids)).

### Optional tables

A present table missing one of its minimum columns (`OPTIONAL` in `contract.py`) is
reported `incomplete` and treated as absent. A present table needs only its minimum: any
other column a statement reads on it (`columns.py`) that the source lacks reads its alias,
or else a typed default, and `tracker.source.check` lists it under `defaulted`.

Each `tracker.answer` template declares the inputs it decides on: tables, `table.column`s
and the restricted repository setting. A template whose input the source lacks, or reads
as a default (an alias with no columns of its own), answers `not_provided`, unread: a
default would answer "nothing exists". A part of an answer whose input is lacking is left
out and named, and the rest is served. A column a template only displays, such as a title,
a URL or an excerpt, renders blank when it is a default and never decides a row or a count.

| Template             | Needs                                                                                                                           | Needs one of, or with a parameter                                                                                                                                   | Parts left out and named                                                                                                                                                                                         |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `escalation_context` | `support_cases`; `LOOM_TRACKER_RESTRICTED_REPOS_JSON.escalation`                                                                | —                                                                                                                                                                   | `instances`: `rel_instance_mentions`                                                                                                                                                                             |
| `incident_context`   | —                                                                                                                               | one of: `core_incidents` and `LOOM_TRACKER_RESTRICTED_REPOS_JSON.incident`, or `slack_incidents`                                                                    | `rca`: `core_incidents` (`rca_confidence`, `rca_caused_by_prs`, `rca_fix_prs`); `lifecycle`: `slack_incidents`; `instances`: `rel_instance_mentions`                                                             |
| `customer_state`     | —                                                                                                                               | one of its parts                                                                                                                                                    | `escalations`: `support_cases` (`org_name`, `created_at`); `instances`: the instance table (`snapshotted_at`, `is_retired`, `org_name`, `state`); `incidents`: `slack_incidents` (`affected_orgs`, `created_at`) |
| `area_incidents`     | `core_incidents`                                                                                                                | with `component`: `core_incidents` (`primary_component`)<br>with `path_prefix`: `core_incidents` (`top_function`)<br>with `untested`: `core_incidents` (`has_test`) | —                                                                                                                                                                                                                |
| `area_escalations`   | `support_cases` (`created_at`)                                                                                                  | with `component`: `support_cases` (`primary_component`, `body`)<br>with `term`: `support_cases` (`body`)                                                            | —                                                                                                                                                                                                                |
| `customers_in_area`  | `support_cases` (`org_name`, `created_at`, `severity_level`, `closed_at`)                                                       | with `component`: `support_cases` (`primary_component`, `body`)<br>with `term`: `support_cases` (`body`)                                                            | —                                                                                                                                                                                                                |
| `similar_bugs`       | `qa_bugs` (`body`)                                                                                                              | with `component`: `qa_bugs` (`primary_component`)<br>with `version`: `qa_bugs` (`affected_versions`)                                                                | —                                                                                                                                                                                                                |
| `area_open_issues`   | `github_issues` (`primary_component`)                                                                                           | with `severities`: `github_issues` (`severity_level`)                                                                                                               | —                                                                                                                                                                                                                |
| `component_risk`     | `component_risk_snapshot` (`computed_at`, `total_bugs`, `gap_ratio`)                                                            | —                                                                                                                                                                   | —                                                                                                                                                                                                                |
| `release_blockers`   | `release_items` (`issue_repo`, `status`, `issue_state`)                                                                         | —                                                                                                                                                                   | `fixes`: `github_prs` (`is_merged`)                                                                                                                                                                              |
| `changelog`          | `github_prs` (`is_merged`, `changelog_category`, `minor_version`)                                                               | with `term`: `github_prs` (`changelog_entry`)                                                                                                                       | —                                                                                                                                                                                                                |
| `prs_touching`       | `github_prs` (`affected_file_paths`, `is_merged`)                                                                               | —                                                                                                                                                                   | —                                                                                                                                                                                                                |
| `person_activity`    | —                                                                                                                               | one of: `github_issues` (`author`), or `github_prs` (`author`)                                                                                                      | `merged`: `github_prs` (`author`); `reviewing`: `github_prs` (`reviewers`); `opened_issues`: `github_issues` (`author`); `escalated`: `support_cases` (`author`, `created_at`)                                   |
| `test_gaps`          | `component_risk_snapshot` (`computed_at`, `total_bugs`, `gap_ratio`, `bugs_without_test`)                                       | —                                                                                                                                                                   | —                                                                                                                                                                                                                |
| `flaky`              | `github_issues` (`is_flaky_test`)                                                                                               | —                                                                                                                                                                   | —                                                                                                                                                                                                                |
| `slack_threads`      | `slack_threads` (`created_at`, `is_bot`)                                                                                        | with `channel`: `slack_threads` (`channel_name`)                                                                                                                    | —                                                                                                                                                                                                                |
| `version_exposure`   | the instance table (`snapshotted_at`, `is_retired`, `clickhouse_version`, `org_id`)                                             | —                                                                                                                                                                   | `running`: the instance table (`state`); `by_tier`: the instance table (`tier`, `cloud`, `state`); `top_orgs`: the instance table (`org_name`)                                                                   |
| `version_limits`     | the instance table (`snapshotted_at`, `is_retired`, `has_version_limit`, `version_limit_max`, `version_limit_reason`, `org_id`) | —                                                                                                                                                                   | —                                                                                                                                                                                                                |
| `severity_board`     | `github_issues` (`primary_component`)                                                                                           | —                                                                                                                                                                   | `untested`: `github_issues` (`has_test`); `flaky`: `github_issues` (`is_flaky_test`); `bisected`: `github_issues` (`triage_bisect_outcome`)                                                                      |

The instance table is the optional table keyed by `instance_id`
([optional tables](#optional-tables)). `item` and `duplicates` read only required columns.
A column with a parameter is needed only when the question sets it: `area_escalations`
without a component or a term reads no `body`. An incident's `rca` and `instances` are read
with the incident and need what it needs too: without `core_incidents` or
`LOOM_TRACKER_RESTRICTED_REPOS_JSON.incident`, the lifecycle row is served alone and both
parts are named with what is lacking. A table the check left undescribed is read rather
than answered `not_provided`, and a part on it is left out. A template that is only its
parts, `customer_state`, answers `not_provided` naming every part's inputs when it holds
none of them; on a namespace whose audience refuses the parts the source holds, it names
those refusals (`audience:<table>`) with the inputs of the rest. `tracker.contract` lists
each template's inputs, and with `source` its readiness on that source
([checking a source](#checking-a-source)).

A `not_provided` section of `tracker.answer` lists what its read needs and does not have
under `lacking`; a served section lists each part it left out under `parts_not_provided`.
Each gets a line:

```json
{
  "template": "incident_context",
  "status": "served",
  "parts_not_provided": {
    "rca": [
      "core_incidents.rca_confidence",
      "core_incidents.rca_caused_by_prs",
      "core_incidents.rca_fix_prs"
    ]
  }
}
```

```text
Incident, its lifecycle and the PRs that fix it: rca not provided, it needs core_incidents.rca_confidence, core_incidents.rca_caused_by_prs, core_incidents.rca_fix_prs (template incident_context).
```

The `tracker.similar` incident frames leg answers `not_provided` without
`core_incidents`. The release health row (`tracker.release`, `memory.ask`) and the
component risk row (`tracker.component`, `memory.ask`) are left out when their table is
absent or their counts are defaults. The other reads of an optional table answer
`tracker_unavailable` when it is absent, and read its defaults when it holds only its
minimum.

| Table                                        | Minimum columns                                                                                                                                                                                        |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `core_incidents`                             | `id`, `source_id`, `title`, `body`, `primary_component`, `severity_level`, `stack_functions Array(String)` (stack-frame matching), `error_code`, `created_at`, `has_test` (the incidents-in-area read) |
| `support_cases`                              | `id`, `source_id`, `title`                                                                                                                                                                             |
| `slack_threads`                              | `source_id`, `title`, `body`                                                                                                                                                                           |
| `component_risk_snapshot`                    | `computed_at`, `component`                                                                                                                                                                             |
| `release_items`                              | `release_version`, `issue_number`                                                                                                                                                                      |
| `release_health_snapshot`                    | `computed_at`, `release_version`                                                                                                                                                                       |
| `version_history`, `version_history_private` | `commit_sha`, `version`                                                                                                                                                                                |
| `checks`                                     | `check_name`, `test_name`                                                                                                                                                                              |
| `cloud_instances`                            | `instance_id`                                                                                                                                                                                          |
| `rel_instance_mentions`                      | `from_id`, `instance_id`                                                                                                                                                                               |
| `slack_incidents`                            | `incident_id`                                                                                                                                                                                          |
| `qa_bugs`                                    | `source_id`, `title`, `source`, `created_at`                                                                                                                                                           |
| `item_aliases`                               | `source_id`, `earlier_source_id`, `moved_at`: one row per earlier `source_id` of a moved item ([item ids](#item-ids))                                                                                  |

`core_incidents`, `support_cases`, `slack_threads`, `slack_incidents` and the instance
table are read only through a restricted namespace. `qa_bugs` is one view of
bugs across classes, read by the `similar_bugs` section of `tracker.answer`; its `source`
names each row's class (`github_issue`, `github_issue_private`, `core_incident`,
`support_case`), which decides who reads it ([public and private](#public-and-private)).

Those tables and `qa_bugs` may carry an `audience` column (`String`): a restricted
namespace reads a row whose value its audience declares. Without the column a declared
value admits nothing there, and the check notes it. A view whose rows all belong to one
audience can add the column as a constant, such as `'acme' AS audience`.

### Current-state rule

A snapshot table holds a row per key per snapshot run, so the reads count each key once,
from its latest row. Per key they take the row with the latest snapshot time within a
window measured back from now, and every column they read comes from that row. A
snapshot pipeline that stopped therefore answers empty, never with old rows presented as
current. The rules are part of the contract, one per table (`CURRENT` in
`server/tracker/domain/current.py`):

| Table                     | Counted once per  | Latest by        | Window   | Left out                                                                                 |
| ------------------------- | ----------------- | ---------------- | -------- | ---------------------------------------------------------------------------------------- |
| the instance table        | `instance_id`     | `snapshotted_at` | 7 days   | a key whose latest row has `is_retired = 1`, or an `environment` other than `production` |
| `component_risk_snapshot` | `component`       | `computed_at`    | 7 days   | —                                                                                        |
| `release_health_snapshot` | `release_version` | `computed_at`    | 365 days | —                                                                                        |

The instance table has two optional columns for the rule:

| Column        | Family | Meaning                                                                                                                                                                                                                                                        |
| ------------- | ------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `is_retired`  | UInt   | `1` for an instance that no longer runs; NULL reads as `0`. A source without it and with a `state` column reads `1` for `deleted`, `terminated` and `retired` (an alias, see [Aliases](#aliases)); a `stopped` instance resumes on the same version and counts |
| `environment` | String | the deployment tier, such as `production` or `staging`, compared in any case; `''` or NULL counts as any                                                                                                                                                       |

The filters apply to a key's latest row, so an instance retired at its latest snapshot is
left out even when an older snapshot shows it running. A source without `environment`
counts every environment, and each answer says so. A source without the snapshot time,
or without both `is_retired` and `state`, cannot say which rows are current: the
templates over the table answer `not_provided` naming the column
([optional tables](#optional-tables)). A mapped source derives `is_retired` from a mapped
`state` in the same way.

Each answer over a snapshot table gives `snapshot_at`, the newest snapshot it counted,
and `counted`, what it counted: the fleet answers (`version_exposure`, each
`version_limits` row and a customer's `instances`), each `component_risk` and
`test_gaps` row, and the `risk` of `tracker.component`:

```json
{
  "version": "3.4",
  "instances": 1,
  "running": 1,
  "orgs": 1,
  "snapshot_at": "2026-09-15T06:00:00",
  "counted": {
    "latest_per": "instance_id",
    "window_days": 7,
    "retired": "left out",
    "environments": ["production"]
  }
}
```

```text
Release 3.4: 1 instance(s) (1 running) across 1 org(s) at 2026-09-15; counted: latest per instance_id in 7 days, retired left out, environments production or unset.
```

Without an `environment` column, `environments` reads
`any (the source has no environment column)`. A section that found no current row has no
row to say what it counted, so the section carries `counted` itself:

```text
Components by untested-bug ratio: none (searched test_gaps; counted: latest per component in 7 days).
```

In the same way, the `risk` of `tracker.component` and the `health` of `tracker.release`
hold `counted` alone when the component or release has no snapshot in the window, and the
`memory.ask` answer says so (`Widgets: no risk snapshot (counted: latest per component in 7 days).`).

**Versions.** A version a question names matches the stored version that equals it and
every version that extends it at a dot: `3.4` matches `3.4` and `3.4.1.7`, never `3.40`. A
trailing dot is dropped (`3.4.` is `3.4`). `version_exposure` matches the instance's
`clickhouse_version` this way, and `version_limits` its `version_limit_max`, where one is
set. `tracker.contract` states the rule under `version_rule` and each table's rule under
`current`, and the check prints a `current:` line per snapshot table the source provides
([checking a source](#checking-a-source)).

### Issue documents of a feed record

A record the [tracker feed](github-feed.md#issue-documents) maintains also has a
`documents` view: one row per issue with its whole body and every comment. It is not
part of the contract. No tracker op reads it, the contract check ignores it, and a
source without it is complete. Its shape is that of a table of documents:

| Column                     | Type                   | Holds                                                            |
| -------------------------- | ---------------------- | ---------------------------------------------------------------- |
| `item_id`                  | `String`               | the document's address within the table, `<repository>#<number>` |
| `repository`               | `String`               | the repository, as the source's allowlist spells it              |
| `title`, `body`, `link`    | `String`               | the title, the whole text and the issue's page                   |
| `tags`                     | `Array(String)`        | `repository:<repository>`, the labels and `state:<state>`        |
| `created_at`, `updated_at` | `DateTime64(3, 'UTC')` | upstream times                                                   |
| `changed_at`               | `DateTime64(3, 'UTC')` | when the row was last written; rows are listed by it             |
| `content_sha256`           | `String`               | the hash of `body`                                               |
| `is_private`               | `UInt8`                | 1 for a row that only a restricted audience may read             |
| `deleted`                  | `UInt8`                | 1 for a row that is gone upstream or that the feed ignores       |
| `fresh_until`              | `DateTime64(3, 'UTC')` | after this time the rows are stale                               |

Grant a reader `SELECT` on the view alone, never on `feed_documents`.

The document worker's `table` reader copies the view into a namespace as searchable
documents, one source for each repository
([a table of documents](../../guides/document-worker-as-a-service.md#a-table-of-documents-in-a-teams-own-clickhouse)).
Its profile maps `id` to `item_id`, `updated_at` to `changed_at`, `date` to
`updated_at`, `revision` to `content_sha256`, `private` to `is_private` and `container`
to `repository`; `title`, `body`, `link`, `tags`, `deleted` and `fresh_until` keep
their names. The reader keeps the first 32 tags of a row, each of at most 64
characters, and its log counts the rest. `repository:<repository>` comes first, so the
labels cannot push it out, but a repository whose `owner/name` passes 53 characters
has none in its copies.

### Feature columns

Optional columns on required tables. A feature column the source lacks reads its alias,
or else a default (see [Aliases](#aliases)): the statements that read it answer as for a
row without it, and the feature stays absent.

A column can be present and hold nothing, such as an `embedding` of empty or all-zero
vectors. The check reads the first `LOOM_TRACKER_FEATURE_SAMPLE_ROWS` rows (1,000) of
each table of a present feature, in no order, within half the check's budget, and counts
how many hold each column and how many hold real data: a non-empty array, a vector with a
non-zero element, a non-empty string, a time after the epoch, a non-zero number. A string
or an array of strings is judged by its size alone, which ClickHouse reads from the size
subcolumn without reading the text. A feature is advertised only when its columns are
present and at least one table's sample holds real data. The report's `feature_samples`
gives each table's verdict: `real`, `zero` (held, never real), `empty`, `no_rows`, or
`unsampled: <error kind>` when the sample could not be read, which also caches the report
for 60 s instead of the full TTL. A sample reads whichever rows come first, so a table
whose first rows are empty and later ones are not reads as empty. A source that fails the
contract serves no read, so its check samples nothing and advertises no feature.

| Feature      | Columns                                               | Unlocks                                                                   |
| ------------ | ----------------------------------------------------- | ------------------------------------------------------------------------- |
| `bisect`     | `github_prs.diff`, `github_prs.affected_file_paths`   | bisect candidates and culprit scans                                       |
| `merge_time` | `github_prs.merged_at`                                | merge-time facts                                                          |
| `vector`     | `github_issues.embedding`, `github_prs.embedding`     | reported only; `tracker.similar` uses the embeddings Loom computes itself |
| `stable_ids` | `github_issues.upstream_id`, `github_prs.upstream_id` | the key of the stable [item id](#item-ids), which holds across a move     |

### Aliases

A source that lacks a contract column still meets the contract when `ALIASES` in
`contract.py` names an accepted expression for it over columns the source does have. The
check verifies the alias's own columns by family and reports it as `aliased`; statements
keep reading the contract's name, because the table reference is replaced by a projection
that adds the alias (the query analyzer prunes it to the columns a statement reads). An
alias with no columns of its own is a **default** (`defaulted`): every row reads `''`, `0`,
`[]` or `NULL`, and the report says so, so a default is never mistaken for data.

| Table                             | Column                                                                                       | Accepted forms, in order                                                   |
| --------------------------------- | -------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| `github_issues`                   | `severity_level`                                                                             | `severity`                                                                 |
| `github_issues`, `core_incidents` | `has_test`                                                                                   | `toUInt8(metadata.has_test.:Bool)` (a JSON `metadata` column), else `NULL` |
| `support_cases`                   | `has_test`                                                                                   | `toUInt8(metadata.has_test.:Bool)`, else `NULL`                            |
| `github_issues`                   | `triage_bisect_outcome`, `triage_introduced_commit`, `triage_component`, `triage_confidence` | `''`                                                                       |
| `github_issues`                   | `triage_reproduces_on`, `triage_clean_on`                                                    | `[]`                                                                       |
| `github_prs`                      | `has_test`                                                                                   | `toUInt8(metadata.has_test.:Bool)`, else `toUInt8(tests_added > 0)`        |
| `github_prs`                      | `upstream_pr_number`                                                                         | `ifNull(toUInt32(metadata.original_pr_number.:Int64), 0)`, else `0`        |
| `github_prs`                      | `review_requests_test`                                                                       | `NULL`                                                                     |
| `github_prs`                      | `ci_result`                                                                                  | `''`                                                                       |
| `github_prs`                      | `test_types`, `src_components`                                                               | `[]`                                                                       |
| `github_prs`                      | `merged_at`                                                                                  | `if(is_merged = 1, closed_at, toDateTime64(0, 3))`                         |
| `github_prs`, `core_incidents`    | `severity_level`                                                                             | `''`                                                                       |
| `core_incidents`                  | `rca_confidence`, `rca_caused_by_prs`, `rca_fix_prs`, `rca_notes`                            | `root_cause_confidence`, `caused_by_prs`, `fix_prs`, `root_cause_notes`    |
| `qa_bugs`                         | `severity_level`, `has_test`                                                                 | `severity`; `toUInt8(metadata.has_test.:Bool)`, else `NULL`                |
| the instance table                | `is_retired`                                                                                 | `toUInt8(lower(toString(state)) IN ('deleted', 'terminated', 'retired'))`  |

The root-cause columns have no default: a source without them, under either name, does
not provide an incident's `rca` part, and the incident is served without it.

A rename the contract does not list is still a missing column. Declare it in the source
entry's `columns` map ([source entry options](#source-entry-options)), or add an `Alias`
in `contract.py` to accept another spelling for every source.

## Mapping mode

A mapping says, for each logical table, which of the team's tables it reads and, for each
logical column, an expression over that table's columns:

```json
{
  "version": 1,
  "tables": {
    "github_issues": {
      "source": "tracker_db.tickets",
      "final": true,
      "columns": {
        "source_id": { "concat": [{ "lit": "acme/widgets#" }, "ticket_no"] },
        "number": "ticket_no",
        "title": "summary",
        "body": "description",
        "created_at": "opened_at",
        "state_reason": { "lower": "resolution" }
      }
    }
  }
}
```

- **Expressions are data, never SQL**: a column name the live table has (or
  `{"col": …}`), `{"lit": …}`, or one of `concat`, `coalesce`, `eq`, `in`, `has`, `cast`
  (`[expr, family]`), `lower`, `digits` (the trailing number of a key: `PROJ-1234` →
  `1234`). Loom renders them with identifiers back-quoted and literals quoted, converts
  each to the family the statements read, and runs them with the read-only credential.
- `source` is `db.table`, or `table` in the tracker's database. `final: true` reads the
  table with `FINAL` (proposed for Replacing, Collapsing, Aggregating and Summing
  engines).
- Loom derives each issue's and pull request's `id` from the mapped `upstream_id`, else
  the mapped `source_id` ([item ids](#item-ids)), each incident's and case's from its
  `source_id`, and an edge's `from_id` / `to_id` from the mapped `from_ref` / `to_ref`
  (`Org/repo#number`), a `_private` suffix of its type dropped. They are never mapped.
  Map `upstream_id` to an item's own key that a move keeps, and `item_aliases` where the
  tracker records the moves of items without one.
- Each mapped table needs its core columns: `github_issues` `source_id`, `number`,
  `title`, `created_at`; `github_prs` `source_id`, `pr_number`, `title`, `created_at`;
  `edges` `from_ref`, `to_ref`, `from_type`, `to_type`, `rel_type`; `core_incidents`
  `source_id`, `title`, `created_at`. A mapping must map `github_issues`. Unmapped columns
  take a default or are derived (a PR's `state` from its merged and closed fields), and
  the report lists them; a logical table the mapping does not name reads as an empty
  table.
- The report's capabilities (`items`, `duplicate_check`, `duplicate_calibration`,
  `pull_requests`, `links`, `severity_board`, `bisect`, `incidents`, `ci_checks`) say what
  the mapped data lets Loom answer.

At read time each logical table reference is replaced by the mapped projection, so the
same statements, tests and privacy predicates run for every source.

### Loom's store

A source added with `store: loom` maps no table of a database: its projections read the
documents, facets and strong links of the namespaces its `store_spec` names. An item's
core columns come from the document, its other columns from the facet fields the spec
maps, an edge from a strong link between two items the caller reads, and a derived table
from item facets. Its report is mode `loom`, and a table it does not project reads as
empty. See [tracker binding over Loom's store](loom-store.md).

## Checking a source

```bash
loom tracker-contract-check                           # every source, every org's
loom tracker-contract-check --source widgets          # one source
loom tracker-contract-check --namespace tracker-widgets
loom tracker-contract-check --json
```

The command reads the self-service sources from the deployment's ClickHouse and checks
them with the operator's. `--source` and `--namespace` name one of an org's: the org
`--org` names, by default the one org the sources name.

The server runs the same check on the first tracker read of each process: it reads the
schema through the source's own credential (`system.columns`, or `DESCRIBE` per table when
that is hidden) and caches the verdict for `LOOM_TRACKER_CONTRACT_TTL_S` (3,600 s), a
failed one for 60 s so a fixed view is picked up within a minute. A source that fails
answers every read `tracker_unavailable` naming what is missing, never a partial answer.
When a `DESCRIBE` of an optional table fails for a reason other than its absence, the
check describes no further table. A table the credential is refused is not provided, as
if absent, and the report lists it under `refused`. A table whose `DESCRIBE` failed
another way, such as a timeout, and the tables not yet described are unknown, listed
under `undescribed`: a `tracker.answer` section that needs one is read, not answered
`not_provided`, and the parts of a read listed under [optional tables](#optional-tables)
are left out. `tracker.source.check` runs the check on demand. The check also samples the
[feature columns](#feature-columns).

The check reports each template's **readiness**: `ready`, or `not_provided` with the
deciding inputs the source lacks, the parts a ready template leaves out
(`parts_not_provided`) and the inputs a parameter would need (`when_not_provided`). A
template not provided does not fail the check or change its exit code. After the tables,
the report of a source with every optional table but `support_cases`, whose
`core_incidents` has no root-cause columns and whose `embedding` columns hold no real
vector, reads:

```text
  templates: 18 ready, 3 not provided
  not provided: escalation_context, it needs support_cases
  not provided: incident_context, it needs core_incidents.rca_confidence, core_incidents.rca_caused_by_prs, core_incidents.rca_fix_prs (part rca)
  not provided: customer_state, it needs support_cases, support_cases.org_name, support_cases.created_at (part escalations)
  not provided: area_escalations, it needs support_cases, support_cases.created_at
  not provided: customers_in_area, it needs support_cases, support_cases.org_name, support_cases.created_at, support_cases.severity_level, support_cases.closed_at
  not provided: person_activity, it needs support_cases, support_cases.author, support_cases.created_at (part escalated)
  current: component_risk_snapshot latest per component in 7 days
  current: release_health_snapshot latest per release_version in 365 days
  features: vector=no (github_issues zero, github_prs empty), bisect=yes, merge_time=yes
```

The count is of templates not provided; a line ending in `(part ...)` names a part a
ready template leaves out. A `current:` line says how the reads count a snapshot table
([current-state rule](#current-state-rule)); the instance table's line, left out above,
ends `latest per instance_id in 7 days, retired left out, environments production or unset`.
`tracker.source.check` returns the same text under its report's `current`.

`--json` adds `readiness`. `tracker.source.check` returns it as a list, and
`tracker.contract` with `source` returns the same list for a caller who can view one of
the namespaces of the source its org knows by that name, from the cached report or a check within
`LOOM_TRACKER_CONTRACT_CHECK_BUDGET_S`; any other caller gets the answer an unknown name
gets, `NOT_A_SOURCE`. A source that does not answer reports every template `unchecked`.

The check also reports each restricted namespace's audience: whether it declares one
(`ok`), what admits each restricted table's rows (`containers`, `values`,
`containers+values`, `configured container` or `not covered`), and the declared containers
no row carries, named for an admin of the namespace and counted for anyone else. A read
the check could not finish is a note. `tracker.source.add` answers the same check for
each restricted namespace it names, under `audiences`; its dry run leaves the containers
unchecked, since the source is not stored yet. `loom tracker-contract-check` prints one line
per restricted namespace, exits 1 when one declares no audience, and lists them under
`audiences` with `--json`.

It says what item ids follow (`id_basis`): `upstream_id` when the source has the
`stable_ids` feature (both columns, through its views or its mapping, and a sampled row
that holds one), else `source_id`, with the note `ids follow source_id; moves need
item_aliases` (and `(item_aliases present)` when the source holds that table). For an
admin of one of the source's namespaces it also counts the dangling edges
(`dangling_edges`): among the first `LOOM_TRACKER_FEATURE_SAMPLE_ROWS` (1,000) rows of `edges`, read in no order, those with an
end that matches no row of a table an edge type names nor an earlier id of a moved item
that no current row holds, across every namespace. Each counts once, under the reason of
its first unmatched end, the `to` end first: `issue`, `change`, `restricted` (an
incident, case or thread) or `unknown_type`. A sample it could not read is a note. The
counts are added to the `loom.tracker.edges_dropped` counter; a read drops such an edge
uncounted. `loom tracker-contract-check` prints both, and lists them under `id_basis`,
`id_note` and `dangling_edges` with `--json`.

## Where to use it

Where a person or a program reaches each operation of this page that is not served the same
way everywhere: the dashboard, the command line and MCP. HTTP and the five SDKs serve every
operation.

- `tracker.contract` ([reference](../../reference/operations/tracker.md#trackercontract)):
  the contract, its view templates and each template's inputs; with `source`, each
  template's readiness on that source and the inputs it lacks. In the dashboard, the
  Trackers list on the Repositories page shows readiness under Check now, with each
  snapshot table's counting beside it, and a
  repository card's Details count the templates ready and not provided; from a terminal,
  `loom call tracker.contract source=<name>`; over MCP, through `loom_op`.
- `tracker.source.set_audience` ([reference](../../reference/operations/tracker.md#trackersourceset_audience)):
  a namespace admin declares a private namespace's repositories and audience values in the
  dashboard's Trackers list on the Repositories page (Edit audience, Check, Save);
  `loom call tracker.source.set_audience`. Not served over MCP: a person decides what a
  namespace reads.
- `tracker.source.add` ([reference](../../reference/operations/tracker.md#trackersourceadd)):
  Add a tracker in the dashboard's Trackers list on the Repositories page, with a private
  namespace's audience under Advanced; `loom call tracker.source.add`. Store `loom` binds
  the namespaces' code-host documents with `store_spec.read_namespaces` and default
  columns ([Loom's store](loom-store.md)), through `loom call` only. Not served over MCP:
  its input carries a credential.

## Related

- [Tracker overview](overview.md): what the ops answer, linking, the dashboard flow
- [Tracker binding over Loom's store](loom-store.md): the contract from Loom's own
  documents, facets and links
- [History and PRs](../code-index/history-and-prs.md): the code-plane ops that read a tracker
- [Configuration reference](../../reference/configuration.md#tracker)
- [Operations reference](../../reference/operations.md#tracker)
