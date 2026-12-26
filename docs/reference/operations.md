# Operations reference

An operation (op) is one named unit of work on the Loom wire, such as `memory.set` or
`code.search`. Each op is declared once, in the operation registry. The HTTP route, the MCP
tool, the OpenAPI document, the capability catalogue and both SDKs' op tables are derived from
that declaration. The table at the end of this page is generated from the same registry.

## The registry

Each op is an `Operation` (`server/operations/base.py`) in a group module's `OPERATIONS` list,
an `ops*.py` module in its domain's `api/` package (`server/memory/api/ops_memory.py`,
`server/code/api/ops.py`). `server/operations/registry.py` joins the groups in
`_OPERATION_MODULES` into `ALL_OPERATIONS`, which the transports iterate. An `Operation`
carries:

| Field                                   | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| --------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`                                  | Dotted `<group>.<verb>`. The group is the text before the first dot.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `input_model`, `output_model`           | Pydantic models: the request body and the 200 response.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `handler`                               | The async function that runs the op, in its domain's `app/` package (`server/<domain>/app/`).                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `required_role`                         | The minimum role the caller's token must hold on the namespace.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `idempotent`                            | Safe to retry with no key. Any op that is not `read` and not declared `replays=False` takes an idempotency key; see [HTTP API](./http-api.md#idempotency).                                                                                                                                                                                                                                                                                                                                                                                               |
| `audit`                                 | A successful call writes a row to `loom.audit_log`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `writes`                                | Set on the few viewer-callable, idempotent ops that still change stored state (a feedback row, a watch), so they are not read-only.                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `maturity`                              | `stable` or `experimental`. It decides the [MCP `all` listing](#mcp-all-listing), and `op_reach_census.py --check` fails a stable op nothing reaches.                                                                                                                                                                                                                                                                                                                                                                                                    |
| `contract`                              | The op's contract number, 0 until its schema is pinned. The op's line in its group page and in the offline `loom call <op> --help` ends with `contract <n> (<maturity>)` once it is set, and with the maturity alone while it is 0.                                                                                                                                                                                                                                                                                                                      |
| `budget_p99_ms`, `shape_budgets_p99_ms` | The target p99 latency, overall and per request shape. A successful call over budget emits a `budget.violated` event.                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `skip_namespace_authz`                  | The op acts _on_ a namespace (join, leave, register) rather than in one, or its target is one only the handler can resolve (an id, an erasure scope); the handler enforces its own rules. The role check still runs.                                                                                                                                                                                                                                                                                                                                     |
| `deployment_scoped`                     | The gate has no namespace to check: the op reads facts about the deployment or the org (build, registry, incidents, an org-wide aggregate its handler authorizes), or only its handler can authorize the namespaces it names (`memory.copy_to`, `namespace.register`, `namespace.join`). A namespace-scoped token passes the gate on its best role in its own org, and the handler acts for it only where its role map reaches ([security](../architecture/security.md#operations-whose-handler-checks-the-namespaces)).                                 |
| `row_scoped`                            | The op is addressed by an org-wide id (`memory_id`, `erasure_id`, `pattern_id`), or names a namespace only its handler can authorize (`extraction_policy.get`; an op addressed by id or by key, such as `memory.verify`, whose `namespace` a transport may fill on a call by id), or lists rows of every namespace the caller reads (`audit.list`, `erasure.list`), where the handler scopes the statement. The handler authorizes the row's scope and hides a foreign row ([row-scoped operations](../architecture/security.md#row-scoped-operations)). |
| `client_timeout_s`                      | The attempt timeout in seconds the TypeScript and Python SDKs give the op while its caller set none; 0 keeps their 60 s.                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `criticality`                           | How the op's requests are shed as a process nears its request limit: `batch` (bulk writes, imports, re-embeds) first, `background` (the source worker protocol, work handed off after a session) next, `interactive` (the default) only when the pool is full. See [process admission](../architecture/failure-and-recovery.md#criticality).                                                                                                                                                                                                             |

[Adding an operation](../development/adding-an-operation.md) walks through declaring one.

## Names and addresses

One op has one name and one address per surface:

| Surface    | Address                                                                          | Example                      |
| ---------- | -------------------------------------------------------------------------------- | ---------------------------- |
| HTTP       | `POST /v1/<name>` (`Operation.http_path`)                                        | `POST /v1/memory.set`        |
| MCP        | the tool `loom_` + the name with dots as underscores (`Operation.mcp_tool_name`) | `loom_memory_set`            |
| Python SDK | a group-client method, or `await agent.call("<name>", {...})`                    | `await bot.memory.set(...)`  |
| TypeScript | `client.call("<name>", input)` or the camel-cased group accessor                 | `client.memory.bulkSet(...)` |

The ledger (`loom.agent_events`), the audit log and the latency budgets record the dotted
name, so a `GROUP BY operation` lines up with this page.

## Reading the table

- **Operation** is the dotted name.
- **Summary** is the first sentence of the input model's docstring, else of the op's MCP
  description (`server/transport/mcp_descriptions.py`), else of the handler's docstring. The
  full contract is the schema.
- **Role** is the minimum role: `viewer` < `writer` < `admin` < `org_admin` <
  `platform_admin` (`Role` in `server/operations/base.py`). `org_admin` and `platform_admin`
  are covered in [Tokens and grants](../guides/tokens-and-grants.md).
- **Kind** is one of:
  - `read`: `Operation.read_only` is true (idempotent, viewer, not audited, not `writes`). MCP
    sets `readOnlyHint` only on these, and the `readonly` toolset lists only these.
  - `idempotent`: changes state; a retry with the same input is safe.
  - `idempotent, no replay`: an `idempotent` op declared `replays=False`. The server stores no
    answer of it, so a call repeated with one [idempotency key](./http-api.md#idempotency)
    runs again.
  - `write`: a state transition; a blind retry can apply it twice unless the op takes a
    content-hash precondition (`if_match_sha256`) or the call sends an
    [idempotency key](./http-api.md#idempotency), whose retry with the same input replays
    the first answer (a dry run of `knowledge.source.update` and a call whose answer was
    checked against a mirrored document run again).
  - `write, no replay`: a `write` declared `replays=False`. The server stores no answer of
    it, so a call repeated with one idempotency key runs again.
- **Listed under `all`** is `yes` when an MCP connection on the `all` toolset lists the op,
  and `hidden` when MCP hides it.
- **Audit** is `yes` when a successful call leaves an `audit_log` row.

## MCP `all` listing

`LOOM_MCP_TOOLSET=all` (or `?toolset=all`) lists every op that is not hidden from MCP and is
either `stable` or on the core or atomic roster (`listed_under_all` in
`server/operations/toolsets.py`). The `code.*` ops also need `LOOM_MCP_CODE_TOOLS=true`.

An op left out of that listing behaves like any other op: it is served at `POST /v1/<op>` and
from both SDKs, and, unless MCP hides it, callable by name over MCP or through `loom_op`. Role
checks, rate limits, audit and serving do not depend on `maturity`.

The label is set by hand in the op's declaration. The reach census
(`scripts/codegen/op_reach_census.py`, gated by `tests/unit/test_op_reach_census.py`) reports
each op's reach and, with `--call-counts`, its calls; it never rewrites the declaration, and
its `--check` (in `make lint`) fails a stable op hidden from MCP that nothing else reaches.

## Toolsets

A toolset decides which ops an MCP connection lists in `tools/list`, never what it can call.
The rosters, the synthetic tools and what hidden ops answer are in
[MCP toolsets](./mcp.md#toolsets). `ops.capabilities` reports each op's `toolsets`.

## Schemas

The table gives a summary. The exact fields come from the op's Pydantic models:

| Source                                                          | Gives                                                                                                                                   |
| --------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /v1/api/openapi.json` (no token)                           | The full input and output JSON Schema of every op, for code generation.                                                                 |
| `POST /v1/ops.capabilities` (any token)                         | Per op: `request_fields`, `response_fields`, role, budget, idempotency, audit, `mcp_tier`, `toolsets`, `contract`, plus `build_commit`. |
| `loom export-actions --format json` or `--format cedar`         | An MCP `tools/list`-shaped manifest with `inputSchema`, `outputSchema` and a `loom` block per tool, or a Cedar schema.                  |
| `sdk/python/loom/ops.py`, `sdk/typescript/src/generated/ops.ts` | Generated per-op `TypedDict`s and TypeScript interfaces, plus the `OPS` spec table.                                                     |

The MCP listing trims each schema: `org` and every field marked `MCP_HIDDEN`
(`server/operations/base.py`) are left out, because every listed property costs tokens on every
turn. A hidden field is still accepted by name. See
[Exporting the action schema](./mcp.md#exporting-the-action-schema) for the manifest and Cedar
output, and [HTTP API](./http-api.md#discovering-what-a-deployment-serves) for reading the
catalogue at start-up.

## Announced changes

Each change below is announced in the release notes of a minor release before the one that makes
it ([removing something](../operations/supported-versions.md#removing-something)), and is not made
yet:

| Operation         | Change                                                                                                                                                                                                                                                 | Notice                                                                               |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------ |
| `erasure.request` | The `speaker` scope takes `preview_id`, `mirrors` and `added_left_out`, ignores `preview_turns`, is confirmed only from a preview Loom still holds, erases more of what the preview lists, and `include_naming_decisions` covers every derived record. | [the speaker erasure request](../operations/upgrades.md#the-speaker-erasure-request) |

An op with a contract number announces a change as a deprecation row, and the table under
[Stable contracts](#stable-contracts) lists the rows: `knowledge.get` announces its contract 2
there.

## Stable contracts

A stable op can carry a contract number. Its line on the group page ends `contract N (stable)`,
its `loom_op` help row carries `contract`, and `ops.capabilities` reports `contract` for every
op (0 for an op without one).

Within one contract an op changes only in ways a client written against it keeps working
with: a new optional input field, a new output field, a new output enum value, a looser input
bound. A breaking change raises the number by exactly one: an input field removed, narrowed,
made required or given another default, or an output field removed, retyped, made optional
or made nullable. It needs two things:

- a row in `server/operations/deprecations.py`, carried by a final release before the
  change, that names the field, and
- a changelog entry under Backward Incompatible Change that names the op and says
  `contract N`.

`tests/unit/snapshots/stable_op_contracts.json` pins the input and output schema of every op
with a contract, path by path. `tests/unit/test_stable_op_contracts.py` fails when the
registry differs from it, and its update mode refuses to write a change that breaks a
contract without raising it. `scripts/gates/stable_contract_changelog.py` compares a pull
request with its merge base and checks its changelog entry and the released row. A read op
with a contract answers the shared envelope: `coverage`, `applied`, `truncated`, `cut`,
`ignored_args`, `namespaces_unread_count` and `set_changed`, with every `next` a call to send
as is. `knowledge.get` is the one exception: its `coverage` holds the extraction report, the
same as `extraction`, until its contract 2, announced below, makes it the shared block. An
answer may leave out a field it leaves unset: read a missing one as its default (null, an
empty list or false).

A route outside `/v1/{op}` can carry a contract number as well, under the same rules: the
snapshot pins its request, response and error bodies and the events it streams, keyed by
its path, and a changelog entry names the route by its path. The routes with a contract:

<!-- BEGIN GENERATED: stable_routes -->
<!-- Generated by `python scripts/codegen/docs_reference.py`; edit the source, not this region. -->
<!-- prettier-ignore-start -->

| Route | Contract | Pinned |
| --- | --- | --- |
| `/oauth/token` | 1 | response, error |
| `/v1/assistant/chat/completions` | 1 | request, response, event `loom.chart`, event `loom.citations`, event `loom.done`, event `loom.step`, event `loom.text_done`, event `loom.text_retry`, event `mirrored` |
| `/v1/whoami` | 1 | response |
<!-- prettier-ignore-end -->
<!-- END GENERATED: stable_routes -->

The Python, TypeScript, Ruby, Rust and Go SDKs check every input field of an op with a
contract but the fields marked deprecated, `memory.set`'s `wait_for_verdict`, which changes
only when the answer returns, `knowledge.catalog`'s `lint`, which a server names in
`ignored_args` for a caller who is no admin of a namespace it read, or who reads for an
audience, and the identity and transport keys, which they check only where the op names one
itself, as `knowledge.get` names `explain`. When the answer names a field the call sent in
`ignored_args`, the server did not apply it, and the call raises the SDK's not-applied
error. A server a release behind names each field it does not know; `knowledge.get` at a
past time names `links` and `explain`, which it serves only as they stand now, and names
`links` for a catalogue card, which no link names. A field sent as null is not checked, and
neither is a name the op does not have.
`sdk/testdata/stable_op_vectors.json` holds, per op with a contract, one request per input
field, each nested model holding every field unless an example gives its value, and one
answer with every output field. The Python, TypeScript and Ruby tests send every request
through the generated method and read every answer back; the Rust and Go tests round-trip
every request and answer through the generated types.
`scripts/gates/stable_contract_changelog.py --check-base-requests` validates the requests at
a pull request's merge base with the head's input models for each op the head leaves at that
contract, so within one contract a build takes every request of the base's stable-op
vectors.
Each group page lists, per MCP toolset, the options the op's listing leaves out; a call that
sends one is served under that option's own rules ([MCP toolsets](mcp.md#toolsets)).

The changes announced or made at a contract:

<!-- BEGIN GENERATED: deprecations -->
<!-- Generated by `python scripts/codegen/docs_reference.py`; edit the source, not this region. -->
<!-- prettier-ignore-start -->

| Op | Field | Side | Status | Contract | Instead |
| --- | --- | --- | --- | --- | --- |
| `knowledge.bulk_add` | `entries` | input | changed | 2 | An entry of a call under the bot rules (an agent, registered bot, service account, minted or workload token, or a trusted caller acting for a person through `X-Loom-On-Behalf-Of`) that sends no `derived_from`, `derived_from_run` or `labels` while its run recorded no read is refused alone, as outcome `refused` with reason `derivation_required`; `labels: []` declares content from outside Loom. |
| `knowledge.bulk_add` | `outcomes` | output | changed | 2 | Each outcome drops `label_unchecked_reason`, and `label_checked` is true on every stored entry: the entry it explains is `refused` with reason `derivation_required` instead. |
| `knowledge.get` | `coverage` | output | changed | 2 | `extraction` holds the extraction report; `coverage` becomes the shared coverage block. |
| `knowledge.get` | `items` | output | changed | 2 | Each item's extraction report is under `extraction`; an item's `coverage` goes, and the answer's `coverage` describes the whole read. |
| `memory.bulk_set` | `entries` | input | changed | 2 | An entry of a call under the bot rules (an agent, registered bot, service account, minted or workload token, or a trusted caller acting for a person through `X-Loom-On-Behalf-Of`) that sends no `derived_from`, `derived_from_run` or `labels` while its run recorded no read is refused alone, with `conflict_verdict` `derivation_required`; `labels: []` declares content from outside Loom. |
| `memory.bulk_set` | `written` | output | changed | 2 | Each entry drops `label_unchecked_reason`, and `label_checked` is true on every stored one: the entry it explains is refused with `conflict_verdict` `derivation_required` instead. |
| `memory.search` | `bodies` | input | changed | 1 | `bodies: "excerpt"` keeps the excerpt tier; an unset `bodies` serves the write-time clip at every `top_k`. |
| `memory.search` | `explain` | input | changed | 1 | `explain: true` keeps each hit's explanation; an unset `explain` is off at every `top_k`. |
| `memory.set` | `label_unchecked_reason` | output | removed | 2 | `label_checked` is true on every stored write: the write this field explains is refused 422 `derivation_required` instead. |
| `memory.set` | `labels` | input | changed | 2 | A write under the bot rules (an agent, registered bot, service account, minted or workload token, or a trusted caller acting for a person through `X-Loom-On-Behalf-Of`) that sends no `derived_from`, `derived_from_run` or `labels` while its run recorded no read is refused 422 `derivation_required`; `labels: []` declares content from outside Loom. |
| `working_memory.set` | `label_unchecked_reason` | output | removed | 2 | `label_checked` is true on every stored write: the write this field explains is refused 422 `derivation_required` instead. |
| `working_memory.set` | `labels` | input | changed | 2 | A write under the bot rules (an agent, registered bot, service account, minted or workload token, or a trusted caller acting for a person through `X-Loom-On-Behalf-Of`) that sends no `derived_from_run` or `labels` while its run recorded no read is refused 422 `derivation_required`; `labels: []` declares content from outside Loom. |
<!-- prettier-ignore-end -->
<!-- END GENERATED: deprecations -->

### Consumer census

A deployment that moves its bots onto Loom keeps a census of what each bot calls: one YAML
file, kept with the deployment's own CI, that lists each bot and, for each op it calls, when
it calls it and why the call keeps working across releases. `loom contracts check` holds
the file against the ops of the build it runs in, and `loom contracts report` holds it
against the calls each bot made.

```yaml
version: 1
principals:
  - principal: example-support-bot # the bot's name; its subject is sa:example-support-bot
    org: acme
    migrated: true # from the bot's cutover on, its report's findings fail
    ops:
      - op: search.query
        disposition: stable
      - op: knowledge.get # a stable op needs no disposition
      - op: memory.keys
        disposition: remapped
        remapped_to: memory.list
        parity_check: tests/test_support_bot.py::test_key_listing_answers_alike
      - op: memory.import
        use: migration_time
        disposition: migration_time
        reason: loads the history once, before the cutover
        window_end: 2027-01-31
```

A file holds at most 1 MiB, 200 bots and 500 ops a bot. A bot is listed once, an op once
a bot, and a key the format does not name is refused. Both commands exit 2 on a file they
cannot read or refuse, naming the file and each refused field. The fields of an op:

| Field                         | Meaning                                                                                                                        |
| ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `op`                          | The op's name.                                                                                                                 |
| `use`                         | `run_time` (the default), or `migration_time` for an op only the bot's migration calls, with the disposition of the same name. |
| `disposition`                 | Why the call keeps working, below. An op that is stable needs none.                                                            |
| `maturity`                    | `stable` or `experimental`: the maturity the census was written against, checked against the build when given.                 |
| `remapped_to`, `parity_check` | With `remapped`, and only with it: the stable op the bot calls instead, and the test that shows it answers the same question.  |
| `reason`, `window_end`        | With `migration_time`, and only with it: what the migration calls the op for, and the last day (UTC) it may.                   |

The dispositions:

- `stable`: the op is stable and carries a contract number, so its schema is pinned.
- `remapped`: the bot calls a stable op instead, which `parity_check` shows answers the same
  question. The command checks that the field names a test; it does not run it.
- `migration_time`: the bot's migration calls the op until `window_end`, and the bot never
  calls it after.
- `optional_until_adopted`: the bot calls the op only once it is stable.

`loom contracts check --census FILE` connects to nothing. It prints one line per finding,
`principal`, `op`, `code` and the message separated by tabs, and exits 1 when there is one:

| Code               | Finding                                                                           |
| ------------------ | --------------------------------------------------------------------------------- |
| `unknown_op`       | The build has no op of that name.                                                 |
| `maturity_stale`   | The entry's `maturity` differs from the build's.                                  |
| `no_disposition`   | The bot calls an experimental op at run time, and the entry gives no disposition. |
| `not_stable`       | `stable` names an op that is experimental or carries no contract number.          |
| `remap_not_stable` | `remapped_to` names an op that is not stable, or no op of the build.              |

`loom contracts report --census FILE` first looks up each bot in the file (or the one
`--principal` names) in the bot registry. It exits 2, naming the bot, when the registry
does not hold the bot or holds it in another org than the census names, since a report read
from the wrong org would find none of the bot's calls and pass. It then reads the calls the
ledger holds of each bot in its org over the last 14 days (`--days`, at most 90), the calls
that read a mirror included, in one read of each org's ledger for all of its bots. A call
is the bot's when the ledger names the bot behind it, or, on a row written before the
ledger named one, when it came from or acted for the bot's subject (`sa:<name>`, or an
agent of its CI trust). The report prints a row per op the bot called or the census names,
its fields separated by tabs, or one JSON document with `--json`: principal, op, maturity,
disposition, calls, the last call and the verdict. The verdict is `ok`, or the code of the
row's first finding. A name the build has no op of, such as an MCP connection's
`mcp.initialize`, is listed with no maturity and no verdict, and not judged. A field with no
value, such as the last call of an op not called, is `-` in a tab line and `null` in the
JSON document. A call's findings:

| Code                                               | Finding                                                                                                                                           |
| -------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `not_in_census`                                    | The bot called an experimental op the census does not name.                                                                                       |
| `window_passed`                                    | The bot called a `migration_time` op after its `window_end`. The call counts as a run-time call, so an experimental op also has `no_disposition`. |
| `optional_adopted`                                 | The bot called an `optional_until_adopted` op that is still experimental.                                                                         |
| `remap_pending`                                    | The bot still calls an experimental op the census remaps.                                                                                         |
| `no_disposition`, `not_stable`, `remap_not_stable` | As `check` finds them, for an op the bot called.                                                                                                  |

The findings are printed to stderr. Those of a `migrated` bot fail the report with exit
code 1; before its cutover a bot's findings are printed as warnings. When the bot registry
or the ledger cannot be read the report exits 2 with `the bot registry could not be read:
<reason>` or `the call ledger could not be read: <reason>`, and prints no rows. A
ClickHouse it cannot reach, or another failure before or after the reads, also exits 2 with
its reason and no rows, except a shutdown that does not complete: as for every connected
command, that exits 1 with a line naming the command that retires the process left behind.

## How the table is generated

`scripts/codegen/docs_reference.py` imports `ALL_OPERATIONS`, groups ops by the text before
the first dot, and rewrites the region between the markers below. `make lint` runs it with
`--check`, so a registry change that does not regenerate this page fails CI. Edit the op's
docstring or declaration, never the table.

Each group also has a generated field page, `operations/<group>.md` (for example
[operations/memory.md](operations/memory.md)), with every input and output field's type,
default and meaning. The meaning is the comment above the field in its Pydantic model.

```bash
python scripts/codegen/docs_reference.py          # rewrite the regions
python scripts/codegen/docs_reference.py --check  # exit 1 when a region is stale
```

## Operations

<!-- BEGIN GENERATED: operations -->
<!-- Generated by `python scripts/codegen/docs_reference.py`; edit the source, not this region. -->
<!-- prettier-ignore-start -->

627 operations in 62 groups. Every op is served at `POST /v1/<op>` and, unless its line says otherwise, as the MCP tool `loom_<op>` (dots become underscores).

Columns: **Role** is the minimum role (`viewer` < `writer` < `admin` < `org_admin` < `platform_admin`); **Kind** is `read` (idempotent, viewer, unaudited, writes nothing — MCP `readOnlyHint`), `idempotent` (safe to retry), `idempotent, no replay` (safe to retry, and the server stores no answer of it), `write` or `write, no replay` (the server stores no answer of it); an `idempotent` or `write` op answers a call repeated with one [idempotency key](http-api.md#idempotency) from its stored answer (a dry run of `knowledge.source.update` and a call whose answer was checked against a mirrored document run again), and an op of any other kind runs again; **Listed under `all`** says whether an MCP connection on the `all` toolset lists the op in `tools/list` (`code.*` ops only with `LOOM_MCP_CODE_TOOLS=true`); an op marked `no` is still callable by name or through `loom_op`; an op marked `hidden` is not served over MCP, except where its line on its group's page names the one place that serves it; **Audit** marks ops that leave an `audit_log` row.

Groups: [`admin`](#admin) · [`agents`](#agents) · [`assistant`](#assistant) · [`audit`](#audit) · [`blacklist`](#blacklist) · [`calibration`](#calibration) · [`code`](#code) · [`collection`](#collection) · [`compliance`](#compliance) · [`conflicts`](#conflicts) · [`connection`](#connection) · [`consolidations`](#consolidations) · [`content`](#content) · [`context`](#context) · [`conversation`](#conversation) · [`cost`](#cost) · [`credentials`](#credentials) · [`curator`](#curator) · [`decision`](#decision) · [`delegation`](#delegation) · [`deployment`](#deployment) · [`entity`](#entity) · [`erasure`](#erasure) · [`experiment`](#experiment) · [`extraction_policy`](#extraction_policy) · [`facts`](#facts) · [`governance`](#governance) · [`grants`](#grants) · [`help`](#help) · [`hypothesis`](#hypothesis) · [`identity`](#identity) · [`inbox`](#inbox) · [`insights`](#insights) · [`instance`](#instance) · [`knowledge`](#knowledge) · [`learnings`](#learnings) · [`live`](#live) · [`memory`](#memory) · [`memory_schema`](#memory_schema) · [`mentor`](#mentor) · [`namespace`](#namespace) · [`observe`](#observe) · [`ops`](#ops) · [`org`](#org) · [`person`](#person) · [`policy`](#policy) · [`procedure`](#procedure) · [`profile`](#profile) · [`profile_schema`](#profile_schema) · [`question`](#question) · [`requirement`](#requirement) · [`run`](#run) · [`search`](#search) · [`session`](#session) · [`skill`](#skill) · [`stewardship`](#stewardship) · [`task`](#task) · [`tracker`](#tracker) · [`ui`](#ui) · [`usage`](#usage) · [`webhook`](#webhook) · [`working_memory`](#working_memory)

### admin

Fields for every `admin` op: [operations/admin.md](operations/admin.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`admin.users`](operations/admin.md#adminusers) | The org's users, each with their namespace grants, last activity and whether they are an org or platform admin; for the org's admins. | org_admin | idempotent, no replay | hidden |  |

### agents

Fields for every `agents` op: [operations/agents.md](operations/agents.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`agents.connected`](operations/agents.md#agentsconnected) | The agents active in a window: last seen, operations and cost per agent. | viewer | read | yes |  |

### assistant

Fields for every `assistant` op: [operations/assistant.md](operations/assistant.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`assistant.ask`](operations/assistant.md#assistantask) | Ask the Loom assistant one question about this namespace and get one cited answer: what it holds, how it is used, counts over its rows, and how to write it better. | viewer | write, no replay | yes |  |
| [`assistant.feedback.close`](operations/assistant.md#assistantfeedbackclose) | Close the labeler's label on the run when it waits as an answer report. | admin | idempotent | hidden |  |
| [`assistant.feedback.list`](operations/assistant.md#assistantfeedbacklist) | One page of the namespace's labelled answers, newest first. | admin | idempotent, no replay | hidden |  |
| [`assistant.feedback.submit`](operations/assistant.md#assistantfeedbacksubmit) | Label an assistant answer's run: correct, partly_correct, wrong, unsure, or retracted, replacing your earlier label. | viewer | idempotent, no replay | hidden |  |

### audit

Fields for every `audit` op: [operations/audit.md](operations/audit.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`audit.list`](operations/audit.md#auditlist) | Query the audit log (tamper-evident per-row hashes). | viewer | read | hidden |  |
| [`audit.reads`](operations/audit.md#auditreads) | List the read receipts of the namespaces the caller administers, a page at a time. | viewer | read | hidden |  |

### blacklist

Fields for every `blacklist` op: [operations/blacklist.md](operations/blacklist.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`blacklist.add`](operations/blacklist.md#blacklistadd) | Refuse future memory writes whose value matches a pattern. | writer | idempotent | yes | yes |
| [`blacklist.list`](operations/blacklist.md#blacklistlist) | List patterns that suppress memory storage. | viewer | read | hidden |  |
| [`blacklist.remove`](operations/blacklist.md#blacklistremove) | Remove a previously-added blacklist pattern. | admin | idempotent | hidden | yes |
| [`blacklist.sweep`](operations/blacklist.md#blacklistsweep) | Tombstone the live rows an existing pattern matches. | writer | idempotent | hidden | yes |

### calibration

Fields for every `calibration` op: [operations/calibration.md](operations/calibration.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`calibration.get`](operations/calibration.md#calibrationget) | The search and write thresholds calibration gives this namespace, and whether its own, the deployment's or the settings set them. | viewer | read | no |  |

### code

Fields for every `code` op: [operations/code.md](operations/code.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`code.agent_sessions`](operations/code.md#codeagent_sessions) | The coding-agent sessions of a scope the caller may see, latest activity first. | viewer | read | hidden |  |
| [`code.agent_use`](operations/code.md#codeagent_use) | How coding agents used the code index, per repository, client and week. | viewer | read | hidden |  |
| [`code.ask`](operations/code.md#codeask) | Ask a QUESTION about this codebase and get a grounded answer with [file:line] citations — 'how does TTL drop old rows', 'where is the memory limit enforced'. | viewer | read | yes |  |
| [`code.backport_gap`](operations/code.md#codebackport_gap) | Which release branches still carry the bug this fix removed, and the exact PR to cherry-pick there? | viewer | read | no |  |
| [`code.backport_gaps`](operations/code.md#codebackport_gaps) | The set-wide backport report: which merged fixes labelled for backport does a release branch still owe? | viewer | read | no |  |
| [`code.bisect_candidates`](operations/code.md#codebisect_candidates) | Rank PRs that may have introduced a bug; Loom does not test or reproduce it. | viewer | read | no |  |
| [`code.blame_range`](operations/code.md#codeblame_range) | Which merged PRs last touched these lines, between release A and B? | viewer | read | no |  |
| [`code.branch.diff`](operations/code.md#codebranchdiff) | The files, then the definitions, that `namespace` has and `against` lacks or holds differently: both branches' indexed heads compared tip to tip, files by blob. | viewer | read | no |  |
| [`code.calibrate`](operations/code.md#codecalibrate) | Derive this namespace's calibration and persist it: the code-specific abstention thresholds and the confident-hit cosine at the top of the `retrieval_confidence` scale. | admin | write | hidden | yes |
| [`code.callees`](operations/code.md#codecallees) | What does this symbol call — forward call edges (depth&lt;=3), tier-marked like code.callers. | viewer | read | no |  |
| [`code.callers`](operations/code.md#codecallers) | Find callers before editing shared code; code.diagram kind=calls draws them as a Mermaid diagram. | viewer | read | yes |  |
| [`code.catch_up`](operations/code.md#codecatch_up) | What merged in an area since you last caught up there: the merged pull requests, oldest first and grouped by module, each with its stored review brief's headline, the changed definitions others call… | viewer | read | no |  |
| [`code.changed_paths`](operations/code.md#codechanged_paths) | Paths that differ between a commit the checkout holds and the indexed commit. | viewer | read | hidden |  |
| [`code.context_pack`](operations/code.md#codecontext_pack) | Briefing at the START of a task, instead of exploring file by file. | viewer | read | yes |  |
| [`code.context_packs`](operations/code.md#codecontext_packs) | List the stored per-PR context packs of a repository, optionally for one PR. | viewer | read | hidden |  |
| [`code.conventions`](operations/code.md#codeconventions) | The repository's recurring maintainer checks as facts over one PR's diff: a setting added or re-defaulted without a SettingsChangesHistory entry; the same setting's docs mention; a new… | viewer | read | no |  |
| [`code.coverage`](operations/code.md#codecoverage) | What the index holds per language and how far it reads each: a language's `tier` is `compiler`, `fast` or `text_search_only`. | viewer | read | yes |  |
| [`code.coverage.unwatch`](operations/code.md#codecoverageunwatch) | Cancel a coverage watch on a commit. | viewer | idempotent | hidden |  |
| [`code.coverage.watch`](operations/code.md#codecoveragewatch) | Ask for a task-inbox message when the index covers a commit, instead of polling for it. | viewer | idempotent | hidden |  |
| [`code.coverage_claim`](operations/code.md#codecoverage_claim) | Is this already tested? | viewer | read | no |  |
| [`code.diagram`](operations/code.md#codediagram) | One Mermaid flowchart drawn from index rows. | viewer | read | no |  |
| [`code.draft_doc`](operations/code.md#codedraft_doc) | Draft a cited document of a directory, a file or a tree of modules. | viewer | write | no | yes |
| [`code.draft_targets`](operations/code.md#codedraft_targets) | The scopes Explore offers to draft for the file a person views. | viewer | read | no |  |
| [`code.edit_context`](operations/code.md#codeedit_context) | Before editing, read source, tests and notes. | viewer | read | no |  |
| [`code.enclosing`](operations/code.md#codeenclosing) | Batched `path:line` -> enclosing function. | viewer | read | yes |  |
| [`code.examples`](operations/code.md#codeexamples) | Real call sites of a symbol, ranked test-covered-first — a current, tested usage example beats the deprecated one grep finds first. | viewer | read | no |  |
| [`code.files`](operations/code.md#codefiles) | Which indexed files have this NAME — an rg-style glob (`tests/queries/0_stateless/05138_*`, `/*Parquet*.cpp`), a basename stem (`05138_with_fill` matches the stem exactly or as its leading prefix… | viewer | read | no |  |
| [`code.first_build`](operations/code.md#codefirst_build) | Which CI build first carried this commit? | viewer | read | no |  |
| [`code.grep`](operations/code.md#codegrep) | Literal or regex search of indexed source with enclosing symbols and coverage. | viewer | read | yes |  |
| [`code.history`](operations/code.md#codehistory) | The merged PRs that most recently touched a symbol or path: number, title, author, labels, and what reviewers said about that file — up to `reviews_per_pr` (default 3, 0 = none) human review comments… | viewer | read | yes |  |
| [`code.hook_events`](operations/code.md#codehook_events) | Record what a code hook decided about the local reads and searches of one session. | viewer | idempotent | hidden |  |
| [`code.impact`](operations/code.md#codeimpact) | Symbol-shaped (name/symbol_id) or diff-shaped (files/diff) blast radius. | viewer | read | yes |  |
| [`code.index_errors`](operations/code.md#codeindex_errors) | List the files the code index failed to parse or ingest, with the error and the commit. | viewer | read | yes |  |
| [`code.index_status`](operations/code.md#codeindex_status) | Health of the code index: indexed head commit, compiler-tier commit, row counts, watermarks, and the weekly tables' state (symbol_stats_rows/at, unit_risk_rows/at; 0 = not written yet). | viewer | read | yes |  |
| [`code.map`](operations/code.md#codemap) | PageRank-ordered orientation map of the indexed repository with per-file summary cards, token-budgeted. | viewer | read | no |  |
| [`code.outcome`](operations/code.md#codeoutcome) | Tell loom what you did with a code answer, by its trace_run_id: 'used_in_answer', 'opened_file' (targets = the paths), 'fell_back_grep' or 'ignored'. | viewer | idempotent | hidden |  |
| [`code.outline`](operations/code.md#codeoutline) | "What is in this file?" — the question a whole-file read answers at the price of the whole file. | viewer | read | yes |  |
| [`code.path_guards`](operations/code.md#codepath_guards) | The conditions that stand on the call path from `from_symbol` to `to_symbol`: the verify(reaches) chain, and for each hop the guards the call site sits under inside its caller… | viewer | read | no |  |
| [`code.paths_ingest`](operations/code.md#codepaths_ingest) | Accept one part of an index that another Loom instance built and ships for an entry. | writer | idempotent | hidden | yes |
| [`code.paths_status`](operations/code.md#codepaths_status) | Report a shipped index: a batch's parts and how far it is applied, and, asked with no batch id, the entry it ships to and its newest batch. | viewer | read | hidden |  |
| [`code.pr_check`](operations/code.md#codepr_check) | A PR draft asks whether a PR like it already exists. | viewer | read | no |  |
| [`code.read`](operations/code.md#coderead) | Read path:start-end or path + [[start,end]]. | viewer | read | no |  |
| [`code.recent_commits`](operations/code.md#coderecent_commits) | List the most recently indexed commits of a repository, decorated with subject and time from the clone. | viewer | read | yes |  |
| [`code.refresh`](operations/code.md#coderefresh) | CI calls this right after a merge lands: run one ingest pass now instead of waiting for the poll interval. | writer | write | hidden | yes |
| [`code.reindex`](operations/code.md#codereindex) | Operator repair: move the git watermark (e.g. back N commits after a bad pass, or to a specific sha). | admin | write | hidden | yes |
| [`code.rename_plan`](operations/code.md#coderename_plan) | Rename a symbol: a git-apply diff of every reference the index binds, plus what it could not bind. | viewer | read | no |  |
| [`code.repo.add`](operations/code.md#coderepoadd) | Add a repository's branch as a new read-only index. | writer | write | hidden | yes |
| [`code.repo.add_branch`](operations/code.md#coderepoadd_branch) | Index another branch of a repository the caller maintains. | admin | write | hidden | yes |
| [`code.repo.remote_branches`](operations/code.md#codereporemote_branches) | What a Git remote shows before anything is written — every branch with its head, the default branch, the ones that look like release branches, and the ones indexed here already — so the add dialog… | viewer | read | hidden |  |
| [`code.repo.remove`](operations/code.md#codereporemove) | Retire a repository index. | admin | idempotent | hidden | yes |
| [`code.repo.remove_all`](operations/code.md#codereporemove_all) | Retire the listed `namespaces`, branches of one repository, in one call. | admin | idempotent | hidden | yes |
| [`code.repo.set_access`](operations/code.md#codereposet_access) | A maintainer sets a repository's access — its classification (`standard` \| `restricted`) and join policy (`open` \| `approval` \| `closed`) — or whether a branch takes its trunk's readers. | admin | idempotent | hidden | yes |
| [`code.repo.set_documents`](operations/code.md#codereposet_documents) | A maintainer turns a repository's Markdown files into documents, or off again. | admin | idempotent | no | yes |
| [`code.repo.set_pr_decisions`](operations/code.md#codereposet_pr_decisions) | A maintainer turns decision offers or read-back on or off for one repository. | admin | idempotent | no | yes |
| [`code.repo.set_source`](operations/code.md#codereposet_source) | A maintainer sets the trackers this repository reads (the registered records of its issues, PRs, tests and incidents), in order. | admin | idempotent | no | yes |
| [`code.repo_group.delete`](operations/code.md#coderepo_groupdelete) | A maintainer (admin) of every member deletes a repository group. | viewer | idempotent | hidden | yes |
| [`code.repo_group.list`](operations/code.md#coderepo_grouplist) | The repository groups the caller can see: those with a member the caller reads. | viewer | read | no |  |
| [`code.repo_group.set`](operations/code.md#coderepo_groupset) | A maintainer (admin) of every member, old and new, creates or replaces a repository group: a named set of 2 to 16 code namespaces of one org. | viewer | idempotent | hidden | yes |
| [`code.repos`](operations/code.md#coderepos) | List readable repositories and permitted request-only or adoption metadata. | viewer | read | yes |  |
| [`code.review_brief`](operations/code.md#codereview_brief) | A merged PR's review brief: the point read of what the ingest built at merge — touched symbols with callers and fan-in, coverage verdicts, setting facts, regression history, blame of the deleted… | viewer | read | no |  |
| [`code.scip_ingest`](operations/code.md#codescip_ingest) | Accept one part of a SCIP index upload (compiler-tier symbols and references) for a batch. | writer | idempotent | hidden | yes |
| [`code.scip_status`](operations/code.md#codescip_status) | Report the progress of a SCIP upload batch: parts received and apply status. | viewer | read | hidden |  |
| [`code.search`](operations/code.md#codesearch) | Find implementations with `query`. | viewer | read | yes |  |
| [`code.session_timeline`](operations/code.md#codesession_timeline) | One coding-agent session's code calls and code hook decisions in order, across every code namespace you read: every session on a namespace you maintain, your own elsewhere. | viewer | read | hidden |  |
| [`code.setting_facts`](operations/code.md#codesetting_facts) | One ClickHouse setting, the four places that define it: its declaration and tier (production / important / beta / experimental / obsolete), every default change with the release it shipped in… | viewer | read | no |  |
| [`code.symbol`](operations/code.md#codesymbol) | Find an exact definition by name or path:line. | viewer | read | yes |  |
| [`code.symbol_history`](operations/code.md#codesymbol_history) | The regression history of one function: the merged PRs that touched it (with linked issues, reverts, inline review comments inside its span), and — through the tracker namespace bound to this code… | viewer | read | no |  |
| [`code.test_gate`](operations/code.md#codetest_gate) | The pre-PR question in one call: for THIS change, which tests must run, and which touched definitions no test is shown to run. | viewer | read | no |  |
| [`code.test_home`](operations/code.md#codetest_home) | Where does a new test case belong? | viewer | read | no |  |
| [`code.tests_for`](operations/code.md#codetests_for) | Which stateless tests carry EVERY named facet: the tests that `SET` a setting, call a function, create an `ENGINE`, read a `system.*` table, use a `FORMAT`, carry a `-- Tags:` tag, or expect an error… | viewer | read | no |  |
| [`code.trace`](operations/code.md#codetrace) | Paste a stack trace / backtrace; get each frame resolved to its definition in one call — the incident-workflow entry point. | viewer | read | yes |  |
| [`code.verify`](operations/code.md#codeverify) | Verify one closed-form claim against the index and return a three-valued verdict. | viewer | read | yes |  |
| [`code.verify_citations`](operations/code.md#codeverify_citations) | Every citation a draft carries, resolved against the index before the draft is posted somewhere public and irreversible. | viewer | read | no |  |
| [`code.why`](operations/code.md#codewhy) | Why these lines exist: the merged pull requests that last changed them, the runs that made each one, with their goal, summary, decisions, checks and requirement coverage, and the decisions linked to… | viewer | read | no |  |

### collection

Fields for every `collection` op: [operations/collection.md](operations/collection.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`collection.budget_set`](operations/collection.md#collectionbudget_set) | Change only a collection's spend caps and warning destination. | admin | idempotent | no | yes |
| [`collection.create`](operations/collection.md#collectioncreate) | Create a collection: a namespace read and written only through grants. | viewer | idempotent | no | yes |
| [`collection.delete`](operations/collection.md#collectiondelete) | Delete a collection with what it holds: a purging erasure of the namespace (documents, chunks, originals, memory leave the disk), then it leaves the directory and the tree, and its name is never used… | admin | idempotent | hidden | yes |
| [`collection.document_rules_set`](operations/collection.md#collectiondocument_rules_set) | Set a collection's rules for its documents: Agent drafts, protected prefixes, automatic anchors and the repository its documents describe. | admin | idempotent | hidden | yes |
| [`collection.list`](operations/collection.md#collectionlist) | List the collections the caller can read, by name. | viewer | read | no |  |
| [`collection.move`](operations/collection.md#collectionmove) | Put a collection under another one, or detach it. | admin | idempotent | no | yes |
| [`collection.settings_set`](operations/collection.md#collectionsettings_set) | Change only the settings sent of a collection: its archive (the date it is archived from, the namespaces that replace it and the factor a down-ranked search multiplies its hits by), the categories… | admin | idempotent | no | yes |

### compliance

Fields for every `compliance` op: [operations/compliance.md](operations/compliance.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`compliance.export`](operations/compliance.md#complianceexport) | Plans one org's evidence pack and writes no file; POST /v1/compliance/pack streams it. | org_admin | idempotent, no replay | hidden |  |

### conflicts

Fields for every `conflicts` op: [operations/conflicts.md](operations/conflicts.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`conflicts.allowlist_list`](operations/conflicts.md#conflictsallowlist_list) | List (memory_key, memory_key) pairs marked as known-non-conflicting so the conflicts worker stops flagging them. | viewer | read | hidden |  |
| [`conflicts.allowlist_remove`](operations/conflicts.md#conflictsallowlist_remove) | Revoke an allow decision; the pair will re-flag on future writes. | admin | idempotent | hidden | yes |
| [`conflicts.bulk_accept`](operations/conflicts.md#conflictsbulk_accept) | Accept reviewed update suggestions, each on its own. | admin | idempotent | hidden | yes |
| [`conflicts.list`](operations/conflicts.md#conflictslist) | List unresolved conflicts: memories flagged as contradicting another, each with its peers' ids in `conflict_with`. | viewer | read | yes |  |
| [`conflicts.propose_revision`](operations/conflicts.md#conflictspropose_revision) | Return non-destructive revise/contract/allow suggestions. | viewer | read | hidden |  |
| [`conflicts.resolve`](operations/conflicts.md#conflictsresolve) | Settle a conflict for one `memory_id`: `revise` keeps it and supersedes the peers flagged against it, `contract` tombstones it and reactivates them, `allow` keeps it and them as distinct facts. | admin | idempotent | yes | yes |

### connection

Fields for every `connection` op: [operations/connection.md](operations/connection.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`connection.disconnect`](operations/connection.md#connectiondisconnect) | Disconnect the caller's own provider account and stop its connected sources. | viewer | idempotent | no |  |
| [`connection.list`](operations/connection.md#connectionlist) | List the signed-in caller's own connected provider accounts. | viewer | read | no |  |

### consolidations

Fields for every `consolidations` op: [operations/consolidations.md](operations/consolidations.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`consolidations.list`](operations/consolidations.md#consolidationslist) | A namespace's consolidation runs, newest first. | viewer | read | no |  |

### content

Fields for every `content` op: [operations/content.md](operations/content.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`content.screen`](operations/content.md#contentscreen) | Check text a host is about to post where more people than the caller read it: what to redact, or whether to post nothing. | viewer | read | no |  |
| [`content.screen_terms.list`](operations/content.md#contentscreen_termslist) | List the org's outbound screen terms by id, a page at a time, with each detector's action, the count and the list's revision. | org_admin | idempotent | hidden |  |
| [`content.screen_terms.set`](operations/content.md#contentscreen_termsset) | Change the org's outbound screen terms and each detector's action: add a term, give one another action, or remove one. | org_admin | idempotent | hidden | yes |

### context

Fields for every `context` op: [operations/context.md](operations/context.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`context.fetch`](operations/context.md#contextfetch) | Read back a parked result by key: a character slice (offset/limit) or only the lines matching a regex (pattern, with context_lines). | viewer | read | no |  |
| [`context.offload`](operations/context.md#contextoffload) | Park a large tool result (log, page, diff, query output) outside the model context. | writer | idempotent | no |  |
| [`context.pack`](operations/context.md#contextpack) | Retrieve task context by passing the task as `query`. | viewer | read | yes |  |

### conversation

Fields for every `conversation` op: [operations/conversation.md](operations/conversation.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`conversation.append`](operations/conversation.md#conversationappend) | Log one chat turn (role + content) to a thread. | writer | idempotent | yes |  |
| [`conversation.compact`](operations/conversation.md#conversationcompact) | Summarize old turns into one embedded system turn and tombstone the originals. | writer | idempotent | no | yes |
| [`conversation.create`](operations/conversation.md#conversationcreate) | Open a thread container. | writer | idempotent | no |  |
| [`conversation.delete`](operations/conversation.md#conversationdelete) | Delete one session for good: its recorded turns, thread row and embeddings, and the turns kept for memory extraction, every agent's. | writer | idempotent | no | yes |
| [`conversation.get`](operations/conversation.md#conversationget) | Fetch one thread by id, or the turns around a search hit's `ref`. | viewer | read | no |  |
| [`conversation.import`](operations/conversation.md#conversationimport) | Historical turn import payload (keeps `conversation.append` wire-unchanged). | writer | idempotent | no |  |
| [`conversation.list`](operations/conversation.md#conversationlist) | Enumerate stored conversation threads for an agent / namespace. | viewer | read | no |  |
| [`conversation.list_saved_messages`](operations/conversation.md#conversationlist_saved_messages) | Page through the messages a user saved, newest first, with no query: the first view of a "Saved" panel before anything is typed. | viewer | read | no |  |
| [`conversation.save_message`](operations/conversation.md#conversationsave_message) | Save one chat message a user picked for search, whether or not the namespace records transcripts. | writer | idempotent | no |  |
| [`conversation.saved_status`](operations/conversation.md#conversationsaved_status) | Which of a conversation's messages a user has saved, in one call: a chat client draws every message's saved state when it opens the conversation. | viewer | read | no |  |
| [`conversation.search`](operations/conversation.md#conversationsearch) | Find past-session user and assistant turns by words, phrase or meaning. | viewer | read | no |  |
| [`conversation.search_saved_messages`](operations/conversation.md#conversationsearch_saved_messages) | Hybrid search over only the messages one user saved with conversation.save_message, not the whole transcript. | viewer | read | no |  |
| [`conversation.set_logging`](operations/conversation.md#conversationset_logging) | Toggle whether this namespace records conversation transcripts. | writer | idempotent | no | yes |
| [`conversation.threads`](operations/conversation.md#conversationthreads) | Recent conversation threads of a namespace, newest first. | viewer | read | yes |  |
| [`conversation.undo_import`](operations/conversation.md#conversationundo_import) | Tombstone the turns one `loom ingest-transcript` run wrote, by its batch id. | writer | idempotent | hidden | yes |
| [`conversation.unsave_message`](operations/conversation.md#conversationunsave_message) | Withdraw one message from a user's saved-message search. | writer | idempotent | no |  |
| [`conversation.update`](operations/conversation.md#conversationupdate) | Update one thread's title/metadata/run_id. | writer | idempotent | no |  |

### cost

Fields for every `cost` op: [operations/cost.md](operations/cost.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`cost.agent_summary`](operations/cost.md#costagent_summary) | The coding agent's own spend (loom.agent_turn_usage) over a date window — the series `cost.summary` does not cover, which prices what LOOM spends upstream. | viewer | read | yes |  |
| [`cost.budget_status`](operations/cost.md#costbudget_status) | This namespace's daily upstream spend against its cap. | viewer | read | yes |  |
| [`cost.record_turns`](operations/cost.md#costrecord_turns) | The coding agent's own spend for one session, a batch of turns per call. | writer | idempotent | no |  |
| [`cost.summary`](operations/cost.md#costsummary) | Cost rollup over a date window. | viewer | read | hidden |  |

### credentials

Fields for every `credentials` op: [operations/credentials.md](operations/credentials.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`credentials.list`](operations/credentials.md#credentialslist) | List the credentials the caller answers for, cut to its view, with each one's age and uses and never its value. | admin | idempotent, no replay | hidden |  |

### curator

Fields for every `curator` op: [operations/curator.md](operations/curator.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`curator.opinions_request`](operations/curator.md#curatoropinions_request) | Ask the deployment's model whether each named pending proposal fits the namespace's guide, for a namespace admin. | admin | idempotent | no |  |
| [`curator.status`](operations/curator.md#curatorstatus) | Report what in a namespace needs a person and what its sessions start with. | admin | idempotent | no |  |

### decision

Fields for every `decision` op: [operations/decision.md](operations/decision.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`decision.outcome`](operations/decision.md#decisionoutcome) | Close the loop on a decision once reality has answered: record what actually happened and whether it worked (success). | writer | write | no | yes |
| [`decision.pr_block`](operations/decision.md#decisionpr_block) | Render the Loom decisions block of a pull request's description: the current decisions of the runs linked to the PR that the caller may read, spliced into `body`. | viewer | read | no |  |
| [`decision.precedents`](operations/decision.md#decisionprecedents) | BEFORE deciding, ask what was decided in similar situations: semantic search over past decisions (optionally within a category), each with its reasoning, rejected alternatives, and — when known… | viewer | read | no |  |
| [`decision.record`](operations/decision.md#decisionrecord) | Record a DECISION as a first-class object — call it whenever you choose between options that matter later (a vendor, a design, a fix, a rollback). | writer | idempotent | no | yes |
| [`decision.review`](operations/decision.md#decisionreview) | Confirm, correct or mark wrong a decision, or withdraw your own confirmation or mark. | viewer | idempotent | hidden | yes |
| [`decision.review_queue`](operations/decision.md#decisionreview_queue) | The discussion decisions of `namespace` that wait for a person, newest item first; with marked_wrong, the decisions whose mark stands, newest mark first. | viewer | read | no |  |

### delegation

Fields for every `delegation` op: [operations/delegation.md](operations/delegation.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`delegation.admin_consent.list`](operations/delegation.md#delegationadmin_consentlist) | List the org's live group consents, each cut to your view of the org. | org_admin | idempotent | no |  |
| [`delegation.admin_consent.revoke`](operations/delegation.md#delegationadmin_consentrevoke) | End a bot's group consent for every member of the group. | org_admin | idempotent | hidden |  |
| [`delegation.admin_consent.set`](operations/delegation.md#delegationadmin_consentset) | Let a consented bot read as any member of one group, with no approval of theirs, until `expires_at`. | org_admin | idempotent | hidden |  |
| [`delegation.consent_link`](operations/delegation.md#delegationconsent_link) | Ask for a link a person opens to approve this bot reading as them. | viewer | idempotent, no replay | yes | yes |
| [`delegation.grant`](operations/delegation.md#delegationgrant) | Approve the consent a bot's link asks for, from the person's own sign-in session. | viewer | write, no replay | hidden | yes |
| [`delegation.list`](operations/delegation.md#delegationlist) | List the live consents that let bots read as people, each cut to the caller's view of the org: the caller's own, or as an org admin every person's. | viewer | read | yes |  |
| [`delegation.revoke`](operations/delegation.md#delegationrevoke) | End a consent: the bot no longer reads as the person under it. | viewer | idempotent, no replay | no | yes |

### deployment

Fields for every `deployment` op: [operations/deployment.md](operations/deployment.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`deployment.status`](operations/deployment.md#deploymentstatus) | This deployment's shape, stores, memory authority, moves and absorbs (platform admin). | platform_admin | idempotent | hidden |  |

### entity

Fields for every `entity` op: [operations/entity.md](operations/entity.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`entity.decide`](operations/entity.md#entitydecide) | Record that two names, or two entity addresses, are the same entity, that they are not, or that a name is not an entity; or revoke such a decision. | admin | idempotent, no replay | hidden |  |
| [`entity.history`](operations/entity.md#entityhistory) | A name's cluster, the decisions people made and the automatic joins: by name (`entity`), by name prefix (`prefix`) or for the whole namespace; or the decisions and suggestions of one entity address… | viewer | read | no |  |
| [`entity.suggestions`](operations/entity.md#entitysuggestions) | List a namespace's entity suggestions with their evidence (namespace admin). | admin | idempotent, no replay | hidden |  |

### erasure

Fields for every `erasure` op: [operations/erasure.md](operations/erasure.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`erasure.export`](operations/erasure.md#erasureexport) | Export the rows about a user, a namespace, a list of namespaces or a person from a preview, at most `section_limit` rows a section a page; a section's `next` reads its next page. | admin | idempotent, no replay | yes | yes |
| [`erasure.list`](operations/erasure.md#erasurelist) | Audit-shaped roll-up of the org's erasures the caller may see: the org-wide view for an org admin, the namespace sagas of the caller's own namespaces otherwise. | viewer | read | no |  |
| [`erasure.request`](operations/erasure.md#erasurerequest) | Erase one scope's rows everywhere Loom keeps them (the audit trail is kept). | writer | idempotent | yes | yes |
| [`erasure.speaker_preview`](operations/erasure.md#erasurespeaker_preview) | Preview one person's words and items across the sources of one or more namespaces: the meeting, chat and issue documents and turns that match, each upstream id matched with the step that found it, a… | writer | idempotent, no replay | hidden | yes |
| [`erasure.status`](operations/erasure.md#erasurestatus) | Check the status of an in-flight erasure request (queued, running, completed, failed). | viewer | read | hidden |  |
| [`erasure.suppressions_list`](operations/erasure.md#erasuresuppressions_list) | The words kept out after speaker erasures in one namespace: one entry per erased person, with counts and never an identifier. | admin | idempotent | no |  |
| [`erasure.suppressions_remove`](operations/erasure.md#erasuresuppressions_remove) | Let one erased person's words back into later syncs, or, with `address`, one document. | admin | idempotent | hidden | yes |

### experiment

Fields for every `experiment` op: [operations/experiment.md](operations/experiment.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`experiment.record`](operations/experiment.md#experimentrecord) | Record an experiment: what was tried, under which conditions, and its result. tests links it to each hypothesis it tests with supports, refutes or inconclusive; a supports or refutes outcome sets the… | writer | idempotent | no | yes |

### extraction_policy

Fields for every `extraction_policy` op: [operations/extraction_policy.md](operations/extraction_policy.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`extraction_policy.clear`](operations/extraction_policy.md#extraction_policyclear) | Remove the scope's policy. | org_admin | idempotent | hidden | yes |
| [`extraction_policy.get`](operations/extraction_policy.md#extraction_policyget) | The scope's policy and the one its extractions run under: the org's admin reads either scope, an admin of a namespace reads that namespace's. | viewer | read | no |  |
| [`extraction_policy.set`](operations/extraction_policy.md#extraction_policyset) | Set the scope's policy, replacing the one it held. | org_admin | idempotent | hidden | yes |

### facts

Fields for every `facts` op: [operations/facts.md](operations/facts.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`facts.expire_by_adapter`](operations/facts.md#factsexpire_by_adapter) | Delete for good one extractor adapter's triples, leaving the memories they came from. | admin | write | no | yes |
| [`facts.list`](operations/facts.md#factslist) | Facts from the entity graph; relation takes a registered name, alias or inverse, and a type filter includes subtypes. | viewer | read | yes |  |
| [`facts.path`](operations/facts.md#factspath) | Find how two entities are connected: a bounded bidirectional breadth-first search over the same validity-filtered edge set `facts.traverse` walks, meeting in the middle. | viewer | read | no |  |
| [`facts.related`](operations/facts.md#factsrelated) | The entities that share a relation with entity, ranked by co-occurrence; neighbor_type takes a type name or alias and includes subtypes. | viewer | read | no |  |
| [`facts.traverse`](operations/facts.md#factstraverse) | Walk the entity co-occurrence graph N hops out from a seed, one bounded query per hop. | viewer | read | yes |  |

### governance

Fields for every `governance` op: [operations/governance.md](operations/governance.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`governance.declassify`](operations/governance.md#governancedeclassify) | Remove namespaces from the labels and removals of a target's rows, selected by item, by the run that wrote them, or by a filter. | viewer | write | hidden |  |
| [`governance.labelled_list`](operations/governance.md#governancelabelled_list) | The labelled outputs a caller reviews: the label namespaces whose declassify role it holds and the targets it answers for (`namespaces`), a label namespace's labelled rows (`rows`) and rows whose… | viewer | read | hidden |  |

### grants

Fields for every `grants` op: [operations/grants.md](operations/grants.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`grants.accept_invite`](operations/grants.md#grantsaccept_invite) | Accept an invitation link as the signed-in person. | viewer | write, no replay | no | yes |
| [`grants.approve`](operations/grants.md#grantsapprove) | Approve (or reject) a pending grant request. | admin | idempotent | no | yes |
| [`grants.cancel_invite`](operations/grants.md#grantscancel_invite) | Cancel an open invitation, so its link admits nobody. | admin | idempotent | no | yes |
| [`grants.create`](operations/grants.md#grantscreate) | Grant another subject (user or service-account) viewer / writer / admin role on a namespace. | admin | idempotent | yes | yes |
| [`grants.invite`](operations/grants.md#grantsinvite) | Give a person a role on a namespace by login handle or email. | admin | write, no replay | no | yes |
| [`grants.list`](operations/grants.md#grantslist) | List active grants on a namespace — who has access, at which role. | viewer | read | yes |  |
| [`grants.list_invites`](operations/grants.md#grantslist_invites) | List a namespace's open invitations. | admin | idempotent | no |  |
| [`grants.pending_for_me`](operations/grants.md#grantspending_for_me) | The pending requests the caller can decide, newest first. | viewer | read | no |  |
| [`grants.resolve`](operations/grants.md#grantsresolve) | For each spelling of a person, the live grant on the namespace it folds onto. | admin | idempotent, no replay | no | yes |
| [`grants.revoke`](operations/grants.md#grantsrevoke) | Remove a subject's grant on a namespace. | admin | idempotent | no | yes |
| [`grants.share_agent`](operations/grants.md#grantsshare_agent) | Let another agent of the caller's trust read, or write, the caller's own namespace. | writer | idempotent | no | yes |
| [`grants.unshare_agent`](operations/grants.md#grantsunshare_agent) | Take back what the caller lent another agent of its trust. | writer | idempotent | no | yes |

### help

Fields for every `help` op: [operations/help.md](operations/help.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`help.get`](operations/help.md#helpget) | Read one page of this build's documentation, or one section of it. | viewer | read | no |  |
| [`help.search`](operations/help.md#helpsearch) | Search this build's documentation. | viewer | read | no |  |

### hypothesis

Fields for every `hypothesis` op: [operations/hypothesis.md](operations/hypothesis.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`hypothesis.record`](operations/hypothesis.md#hypothesisrecord) | Record a hypothesis: a claim the team expects to test, with what would show it wrong. | writer | idempotent | no | yes |

### identity

Fields for every `identity` op: [operations/identity.md](operations/identity.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`identity.members_in`](operations/identity.md#identitymembers_in) | Whether every person in a list is a member of `group`, one of this bot's audience groups. | viewer | read | yes |  |

### inbox

Fields for every `inbox` op: [operations/inbox.md](operations/inbox.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`inbox.list`](operations/inbox.md#inboxlist) | Inboxes the caller may see: those owned by ``namespace`` (the authorized namespace) plus, with ``mine_everywhere``, every inbox in the org the caller may post to: one whose owner namespace the caller… | viewer | read | no |  |
| [`inbox.policy_list`](operations/inbox.md#inboxpolicy_list) | List an inbox's trust policies. | viewer | read | no |  |
| [`inbox.policy_set`](operations/inbox.md#inboxpolicy_set) | Set the trust mode an inbox owner chose for a poster and task kind (Loom stores it, never changes it). | admin | idempotent | no | yes |
| [`inbox.principals`](operations/inbox.md#inboxprincipals) | The identities loom already knows in the org — the poster picker's source. | admin | idempotent | no |  |
| [`inbox.register`](operations/inbox.md#inboxregister) | ``namespace`` is the owner namespace (the caller must be its admin). | admin | idempotent | no | yes |

### insights

Fields for every `insights` op: [operations/insights.md](operations/insights.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`insights.catalog`](operations/insights.md#insightscatalog) | List the tables `insights.query` can read: each column with its type and meaning, how to read the table correctly (one live row per key, or one row per event), and the caps a statement runs under. | viewer | read | yes |  |
| [`insights.query`](operations/insights.md#insightsquery) | Run one read-only SQL SELECT (or WITH) over the tables `insights.catalog` lists, for questions no other read answers: counts, rankings and trends over memories, conflicts, usage, documents and the… | viewer | read | yes |  |
| [`insights.sql_access`](operations/insights.md#insightssql_access) | List the SQL users whose `loom sql-access` grant covers this namespace: the views each holds, whether the grant names the namespace, its organization or the whole deployment, and the answer in one… | viewer | read | no |  |

### instance

Fields for every `instance` op: [operations/instance.md](operations/instance.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`instance.absorb`](operations/instance.md#instanceabsorb) | Queue an absorb of another deployment's orgs, read from its stores (platform admin). | platform_admin | write, no replay | hidden | yes |
| [`instance.bundle.get_part`](operations/instance.md#instancebundleget_part) | One part of a stored bundle's tar, base64 (platform admin). | platform_admin | idempotent, no replay | hidden | yes |
| [`instance.bundle.put_part`](operations/instance.md#instancebundleput_part) | Store one part of an uploaded bundle's tar; the last queues its check (platform admin). | platform_admin | idempotent, no replay | hidden | yes |
| [`instance.export`](operations/instance.md#instanceexport) | Queue an export of whole orgs into a bundle the server stores (platform admin). | platform_admin | write, no replay | hidden | yes |
| [`instance.import`](operations/instance.md#instanceimport) | Queue an import of a stored bundle: a plan, or the reviewed plan written (platform admin). | platform_admin | write, no replay | hidden | yes |
| [`instance.transfer.delete`](operations/instance.md#instancetransferdelete) | Drop an instance transfer's stored bundle, map and result (platform admin). | platform_admin | idempotent, no replay | hidden | yes |
| [`instance.transfer.get`](operations/instance.md#instancetransferget) | One instance transfer, with its map and result (platform admin). | platform_admin | idempotent, no replay | hidden |  |
| [`instance.transfer.list`](operations/instance.md#instancetransferlist) | The newest instance transfers first, without maps or results (platform admin). | platform_admin | idempotent, no replay | hidden |  |

### knowledge

Fields for every `knowledge` op: [operations/knowledge.md](operations/knowledge.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`knowledge.access.explain`](operations/knowledge.md#knowledgeaccessexplain) | Say why a person can or cannot read one item of the namespace, as reason codes. | admin | idempotent, no replay | no |  |
| [`knowledge.add`](operations/knowledge.md#knowledgeadd) | WHAT: Ingest a document into the knowledge base for later retrieval via loom_search. | writer | idempotent | yes |  |
| [`knowledge.bulk_add`](operations/knowledge.md#knowledgebulk_add) | Batched ingestion: many documents in one CH round-trip. | writer | idempotent | yes |  |
| [`knowledge.bulk_delete`](operations/knowledge.md#knowledgebulk_delete) | Soft-delete multiple documents by source_uri, in one commit. | writer | idempotent | no | yes |
| [`knowledge.catalog`](operations/knowledge.md#knowledgecatalog) | Each source's card in the namespaces you read: what it holds, its items, how it is read and how current it is, then the repository and pushed document sets. | viewer | read | yes |  |
| [`knowledge.citations.check`](operations/knowledge.md#knowledgecitationscheck) | Check, without a model, whether each quote is in the document revision it cites. | viewer | read | no |  |
| [`knowledge.composite.approve`](operations/knowledge.md#knowledgecompositeapprove) | Approve a pending composite read by its digest: it serves to every reader of the namespace and its catalogue card is published. | admin | idempotent | hidden | yes |
| [`knowledge.composite.list`](operations/knowledge.md#knowledgecompositelist) | List the namespace's approved composite reads with their parameters and parts. | viewer | read | no |  |
| [`knowledge.composite.remove`](operations/knowledge.md#knowledgecompositeremove) | Discard a pending version of a composite read by its digest, which leaves the approved one serving; or, without a digest, retire the name and its card. | admin | write | no | yes |
| [`knowledge.composite.set`](operations/knowledge.md#knowledgecompositeset) | Declare a composite read of the namespace, or check one with `dry_run`. | admin | idempotent | no | yes |
| [`knowledge.corrections.apply`](operations/knowledge.md#knowledgecorrectionsapply) | Accept a change plan by its hash: each item is published as your own write, under the target row's identity, with the correction as its trace: a memory row through `memory.set`, a definition then… | admin | idempotent | hidden | yes |
| [`knowledge.corrections.cancel`](operations/knowledge.md#knowledgecorrectionscancel) | End an open correction, or reject the change plan of a closed one, with a reason. | writer | idempotent | no | yes |
| [`knowledge.corrections.checkpoint`](operations/knowledge.md#knowledgecorrectionscheckpoint) | Record one stage of an open correction you opened: what it inspected, what it read outside Loom, how it ended and what it cost. | writer | idempotent | no |  |
| [`knowledge.corrections.close`](operations/knowledge.md#knowledgecorrectionsclose) | End an open correction you opened with a result. | writer | idempotent | no |  |
| [`knowledge.corrections.get`](operations/knowledge.md#knowledgecorrectionsget) | One correction, for its opener or an admin of the namespace; anyone else is answered as for an id that does not exist. | writer | idempotent | no |  |
| [`knowledge.corrections.list`](operations/knowledge.md#knowledgecorrectionslist) | The namespace's corrections, newest change first: all of them for an admin of the namespace, your own for anyone else. | writer | idempotent | no |  |
| [`knowledge.corrections.open`](operations/knowledge.md#knowledgecorrectionsopen) | Open a correction: the record of one investigation of doubtful shared knowledge, with the revision of each input as you read it now. | writer | idempotent | no |  |
| [`knowledge.covering`](operations/knowledge.md#knowledgecovering) | The sections that describe one file or one symbol of a repository. | viewer | read | no |  |
| [`knowledge.dataset_approve`](operations/knowledge.md#knowledgedataset_approve) | Approve a dataset's schema, retyping the columns named: its rows are typed again from the stored extraction under a new snapshot. | writer | write | no | yes |
| [`knowledge.dataset_get`](operations/knowledge.md#knowledgedataset_get) | The typed datasets an ingested file's tables became: their schemas, what needs a person's answer, the rows rejected and, on request, the first rows. | viewer | read | no |  |
| [`knowledge.dedup_list`](operations/knowledge.md#knowledgededup_list) | List cross-URI doc duplicates and (optionally) chunk-overlap clusters. | admin | idempotent | no |  |
| [`knowledge.dedup_resolve`](operations/knowledge.md#knowledgededup_resolve) | Resolve one document duplicate pair. | admin | idempotent | no | yes |
| [`knowledge.delete`](operations/knowledge.md#knowledgedelete) | Soft-delete a document by source_uri: writes its tombstone. | writer | idempotent | no | yes |
| [`knowledge.draft_decide`](operations/knowledge.md#knowledgedraft_decide) | Publish or reject a document draft: an agent's edit held under Agent drafts. | writer | idempotent | hidden |  |
| [`knowledge.formats`](operations/knowledge.md#knowledgeformats) | The document formats this deployment reads, as `knowledge.ingest` sends them to its extractors, and the upload's limits. | viewer | read | no |  |
| [`knowledge.gaps.draft`](operations/knowledge.md#knowledgegapsdraft) | Draft a definition from a knowledge gap for an admin to review. | admin | idempotent | no | yes |
| [`knowledge.gaps.list`](operations/knowledge.md#knowledgegapslist) | The questions people keep asking in a namespace that nothing answers. | admin | idempotent | no |  |
| [`knowledge.get`](operations/knowledge.md#knowledgeget) | Fetch a single document by source_uri, or a `catalog://` catalogue card, or several by `items`. | viewer | read | yes |  |
| [`knowledge.grep`](operations/knowledge.md#knowledgegrep) | Every line of the namespace's documents that matches a pattern, in path and line order. | viewer | read | no |  |
| [`knowledge.ingest`](operations/knowledge.md#knowledgeingest) | Extract an uploaded file (the extractor service parses it, the server checks what it returns; the server converts a transcript upload, `.vtt` or `.transcript.json`, itself) and publish it as a… | writer | write | no |  |
| [`knowledge.ingest_cancel`](operations/knowledge.md#knowledgeingest_cancel) | A pending job is cancelled at once; a running one stops before it publishes; a finished one, or one that published and waits only to write its turn map, stays as it is. | writer | idempotent | no |  |
| [`knowledge.ingest_retry`](operations/knowledge.md#knowledgeingest_retry) | Run a failed knowledge.ingest job again from its stored upload, so no content is sent again. | admin | idempotent | no | yes |
| [`knowledge.ingest_status`](operations/knowledge.md#knowledgeingest_status) | A knowledge.ingest job's state, stage, coverage, failure and published revision. | viewer | read | no |  |
| [`knowledge.inspect`](operations/knowledge.md#knowledgeinspect) | Report a namespace's documents, read-only. | viewer | read | no |  |
| [`knowledge.legal_hold.get`](operations/knowledge.md#knowledgelegal_holdget) | One legal hold, released ones too, and with `documents` a page of the documents it covers. | admin | idempotent | no |  |
| [`knowledge.legal_hold.list`](operations/knowledge.md#knowledgelegal_holdlist) | A namespace's legal holds, newest first, with what each covers. | admin | idempotent | no |  |
| [`knowledge.legal_hold.place`](operations/knowledge.md#knowledgelegal_holdplace) | Preserve a namespace's documents for a legal matter: the documents of each source target (now and while it writes, a mirrored source's copies in the namespace's mirror included), each document target… | admin | write | no | yes |
| [`knowledge.legal_hold.release`](operations/knowledge.md#knowledgelegal_holdrelease) | Release a legal hold: its documents can be deleted and moved again. | admin | write | hidden | yes |
| [`knowledge.legal_hold.update`](operations/knowledge.md#knowledgelegal_holdupdate) | Add or remove a hold's targets, or change its matter. | admin | write | hidden | yes |
| [`knowledge.links.audit`](operations/knowledge.md#knowledgelinksaudit) | Audit one extractor version of a source: read its label counts and Wilson interval (status), draw samples of its live links with their source span and both ends (sample), or label one sample (label). | admin | write | hidden | yes |
| [`knowledge.links.confirm`](operations/knowledge.md#knowledgelinksconfirm) | Confirm an agent's finding: the link gains the calling admin's decided assertion. | admin | idempotent | hidden | yes |
| [`knowledge.list`](operations/knowledge.md#knowledgelist) | Paginated listing of the documents of one namespace or several, for curation tools. | viewer | read | yes |  |
| [`knowledge.move`](operations/knowledge.md#knowledgemove) | Move documents to another namespace of the org: a collection, `@me` (an end user's own collection), or a namespace. | writer | idempotent | no | yes |
| [`knowledge.outline`](operations/knowledge.md#knowledgeoutline) | A document's table of contents, as recorded on its chunks at ingest, and optionally one section's assembled text. | viewer | read | no |  |
| [`knowledge.query`](operations/knowledge.md#knowledgequery) | Calculate over the live snapshots of ingested datasets with a typed plan: filters, inner joins, groups and aggregates, or the rows themselves. | viewer | read | yes |  |
| [`knowledge.query_history.add`](operations/knowledge.md#knowledgequery_historyadd) | Register a read-only ClickHouse source: for definition drafts from its query log, or with `query_log` false for schema checks only. | admin | write | hidden | yes |
| [`knowledge.query_history.list`](operations/knowledge.md#knowledgequery_historylist) | List the namespace's registered query-history sources. | admin | idempotent | no |  |
| [`knowledge.query_history.remove`](operations/knowledge.md#knowledgequery_historyremove) | Remove a query-history source registration from the namespace. | admin | idempotent | no | yes |
| [`knowledge.reads`](operations/knowledge.md#knowledgereads) | How often agents opened each document over the last `days` (`knowledge.get` ledger rows; dashboard, assistant and bench traffic left out). | viewer | read | hidden |  |
| [`knowledge.reports.evidence`](operations/knowledge.md#knowledgereportsevidence) | The reporter adds evidence to their own report, for example after a maintainer asked for it. | writer | write | no |  |
| [`knowledge.reports.get`](operations/knowledge.md#knowledgereportsget) | One report, with the problem, the suggested correction and the evidence, when you can read its target. | viewer | read | no |  |
| [`knowledge.reports.list`](operations/knowledge.md#knowledgereportslist) | The namespace's report queue, newest change first: every report for an admin, the reports you filed for anyone else. | viewer | read | no |  |
| [`knowledge.reports.request_removal`](operations/knowledge.md#knowledgereportsrequest_removal) | Ask this namespace's admins to remove a meeting, a thread (a chat, issue, change request or email thread) or a page, or your words in it. | viewer | idempotent | no | yes |
| [`knowledge.reports.submit`](operations/knowledge.md#knowledgereportssubmit) | Report that a memory claim or a document passage is incorrect or outdated, or that knowledge is missing. | writer | idempotent | no |  |
| [`knowledge.reports.update`](operations/knowledge.md#knowledgereportsupdate) | A maintainer takes, releases, asks for evidence on, resolves, dismisses or reopens a report, or links related reports. dismiss, request_evidence and reopen need a reason. resolve names the published… | admin | write | no | yes |
| [`knowledge.restore`](operations/knowledge.md#knowledgerestore) | Undo a `knowledge.delete` or `knowledge.bulk_delete` of one document. | writer | idempotent | no |  |
| [`knowledge.schema_checks.get`](operations/knowledge.md#knowledgeschema_checksget) | The schema check attached to a shared memory or a document, with its state. | viewer | read | no |  |
| [`knowledge.schema_checks.list`](operations/knowledge.md#knowledgeschema_checkslist) | Every schema check attached in the namespace, ordered by target, each with its state. | viewer | read | no |  |
| [`knowledge.schema_checks.run`](operations/knowledge.md#knowledgeschema_checksrun) | Run the schema check attached to a shared memory or a document against its source now. | writer | write | no |  |
| [`knowledge.schema_checks.set`](operations/knowledge.md#knowledgeschema_checksset) | Attach a schema check to a shared memory or a document: the tables and columns of a registered source its content depends on. | admin | idempotent | no | yes |
| [`knowledge.search`](operations/knowledge.md#knowledgesearch) | Search the user's uploaded document library — bills, contracts, receipts, resumes, policies, manuals, technical docs. | viewer | read | yes |  |
| [`knowledge.source.add`](operations/knowledge.md#knowledgesourceadd) | Register a document source on a namespace, read with a shared credential, the caller's connected account, or a delegated Workspace crawl. | writer | write | hidden | yes |
| [`knowledge.source.check`](operations/knowledge.md#knowledgesourcecheck) | Probe a registered document source with its stored credential or its owner's connection now (a check of every item, or of the 20 added last, and a listing). | writer | idempotent | no |  |
| [`knowledge.source.exclude`](operations/knowledge.md#knowledgesourceexclude) | Keep documents of one source out of it, or let them back in. | writer | write | no | yes |
| [`knowledge.source.held`](operations/knowledge.md#knowledgesourceheld) | List the values a source's documents hold aside (`hold` secret policy), or release or purge one. | admin | write | hidden |  |
| [`knowledge.source.import_archive`](operations/knowledge.md#knowledgesourceimport_archive) | Preview, confirm, cancel or undo a chat source's import of its platform's workspace export. | admin | write | hidden |  |
| [`knowledge.source.inspect`](operations/knowledge.md#knowledgesourceinspect) | One document source: its items, sync state, documents and who reads its copies. | viewer | read | no |  |
| [`knowledge.source.list`](operations/knowledge.md#knowledgesourcelist) | A namespace's document sources, each with its sync state and who reads its copies. | viewer | read | no |  |
| [`knowledge.source.list_org`](operations/knowledge.md#knowledgesourcelist_org) | Every source of the org, a page at a time, for an org admin. | org_admin | idempotent, no replay | hidden |  |
| [`knowledge.source.live`](operations/knowledge.md#knowledgesourcelive) | Read one selected resource through the caller's current worker connection. | viewer | read | no |  |
| [`knowledge.source.locate`](operations/knowledge.md#knowledgesourcelocate) | Where Loom stands on links or stored addresses: every document each names, with its source, state and address, read from stored state alone, with no upstream call. | admin | idempotent, no replay | no |  |
| [`knowledge.source.parse_links`](operations/knowledge.md#knowledgesourceparse_links) | Read pasted links as a source's items, with no request to any store and nothing written: each link answers its kind and item, or why it is unreadable. | viewer | read | no |  |
| [`knowledge.source.push_configure`](operations/knowledge.md#knowledgesourcepush_configure) | Enable provider sync hints for an existing source, or disable its setup. | admin | write, no replay | no | yes |
| [`knowledge.source.push_confirm`](operations/knowledge.md#knowledgesourcepush_confirm) | Activate the exact pending setup. | admin | write, no replay | hidden | yes |
| [`knowledge.source.push_status`](operations/knowledge.md#knowledgesourcepush_status) | Read push setup as a namespace admin. | admin | idempotent, no replay | no |  |
| [`knowledge.source.remove`](operations/knowledge.md#knowledgesourceremove) | Retire a registered document source: its registry row goes inactive and its credential is cleared. | writer | write | no | yes |
| [`knowledge.source.rotate`](operations/knowledge.md#knowledgesourcerotate) | Replace a registered document source's credential. | admin | write | hidden | yes |
| [`knowledge.source.set_retention`](operations/knowledge.md#knowledgesourceset_retention) | Set, preview or cancel one source's retention: a partial update. | admin | write | hidden | yes |
| [`knowledge.source.set_rules`](operations/knowledge.md#knowledgesourceset_rules) | Add, preview, remove or cancel one source's exclusion rules. | admin | write | hidden | yes |
| [`knowledge.source.sync_now`](operations/knowledge.md#knowledgesourcesync_now) | Record a request to sync one document source in its sync state. | writer | idempotent | no | yes |
| [`knowledge.source.update`](operations/knowledge.md#knowledgesourceupdate) | Add items to a registered document source or remove them, change a gdrive source's file kinds, turn a shared source's decision mining on or off (`mine_decisions`), a recording source's recording… | writer | write | no | yes |
| [`knowledge.source.worker.claim`](operations/knowledge.md#knowledgesourceworkerclaim) | Ask for one turn of one document source assigned to the calling worker subject. | writer | write, no replay | no |  |
| [`knowledge.source.worker.commit`](operations/knowledge.md#knowledgesourceworkercommit) | Record a claimed turn's progress, and with `done` its outcome, which ends the turn. | writer | write | no | yes |
| [`knowledge.source.worker.put`](operations/knowledge.md#knowledgesourceworkerput) | Upload one document of a claimed source: its text becomes the source's copy of `document_id`, an imported document every reader of the namespace can search. | writer | write, no replay | no |  |
| [`knowledge.source.worker.put_batch`](operations/knowledge.md#knowledgesourceworkerput_batch) | Upload 1-500 documents of a claimed source in one call, each decided as a put decides one. | writer | idempotent | no |  |
| [`knowledge.source.worker.put_identities`](operations/knowledge.md#knowledgesourceworkerput_identities) | Send one page of a claimed identity turn: the source's users become entity records of its `identity_kind` in its namespace, a verified email the one contact match value, and on a mirrored source each… | writer | write, no replay | no |  |
| [`knowledge.source.worker.renew`](operations/knowledge.md#knowledgesourceworkerrenew) | Renew a claimed turn's share of its source's upstream budget, and report the rate-limit answers the turn met since its last exchange. | writer | write, no replay | no |  |
| [`knowledge.source.worker.stored`](operations/knowledge.md#knowledgesourceworkerstored) | Read one page of what a claimed source holds: for each copy the host's document id, the revision it was uploaded at, its stored hash and whether it is searchable. | writer | idempotent | no |  |
| [`knowledge.source.worker_accounts`](operations/knowledge.md#knowledgesourceworker_accounts) | List the worker profiles the collection approves, with the caller's own account. | viewer | read | no |  |
| [`knowledge.source.worker_approve`](operations/knowledge.md#knowledgesourceworker_approve) | Set or revoke the collection's approval of one provisioned worker profile. | admin | write | hidden | yes |
| [`knowledge.source.worker_assign`](operations/knowledge.md#knowledgesourceworker_assign) | Assign a document source to a worker subject, or change that assignment: the subject's own token then syncs the source into this namespace, where every reader of the namespace reads its copies, or… | admin | write | no | yes |
| [`knowledge.source.worker_assign_preview`](operations/knowledge.md#knowledgesourceworker_assign_preview) | Preview an assignment of a document source to a worker subject and write nothing. | admin | idempotent, no replay | no |  |
| [`knowledge.source.worker_capabilities`](operations/knowledge.md#knowledgesourceworker_capabilities) | Read what the server behind the caller's own worker account supports; nothing is stored. | viewer | read | no |  |
| [`knowledge.source.worker_disconnect`](operations/knowledge.md#knowledgesourceworker_disconnect) | Disconnect the caller's own worker accounts on one profile of a collection. | viewer | idempotent | no | yes |
| [`knowledge.source.worker_enroll`](operations/knowledge.md#knowledgesourceworker_enroll) | Link the caller's own operator-provisioned worker account to an approved profile. | viewer | write, no replay | no | yes |
| [`knowledge.source.worker_link`](operations/knowledge.md#knowledgesourceworker_link) | Link the caller's own enrolled worker account to a collection's team worker source. | viewer | write, no replay | no | yes |
| [`knowledge.source.worker_preview`](operations/knowledge.md#knowledgesourceworker_preview) | Preview a worker source on the caller's linked account; nothing is written. | writer | write, no replay | no |  |
| [`knowledge.source.worker_profiles`](operations/knowledge.md#knowledgesourceworker_profiles) | List provisioned source worker profiles and their current collection approval. | admin | idempotent | no |  |
| [`knowledge.source.worker_register`](operations/knowledge.md#knowledgesourceworker_register) | Register the worker source a preview showed, with its fingerprint and evidence. | writer | write, no replay | no | yes |
| [`knowledge.source.worker_resources`](operations/knowledge.md#knowledgesourceworker_resources) | List or search the resources of the caller's own worker account; nothing is stored. | writer | idempotent, no replay | no |  |
| [`knowledge.source.worker_unlink`](operations/knowledge.md#knowledgesourceworker_unlink) | Unlink a reader's worker account from a worker source. | viewer | idempotent | no | yes |
| [`knowledge.suites.add_draft`](operations/knowledge.md#knowledgesuitesadd_draft) | File a draft case for the regression suite that covers a memory key. | writer | idempotent | no | yes |
| [`knowledge.suites.decision_label`](operations/knowledge.md#knowledgesuitesdecision_label) | Claim, read, label, adjudicate or give back the sampled items of a namespace's decision sample, as a labeller. | writer | idempotent | hidden | yes |
| [`knowledge.suites.decision_sample`](operations/knowledge.md#knowledgesuitesdecision_sample) | Draw, read, report on or close a namespace's measurement task of mined decisions. | admin | write | hidden | yes |
| [`knowledge.suites.dismiss_drafts`](operations/knowledge.md#knowledgesuitesdismiss_drafts) | Dismiss pending drafts of one suite. | admin | idempotent | hidden | yes |
| [`knowledge.suites.get`](operations/knowledge.md#knowledgesuitesget) | One revision of a suite with its cases; the current one by default, and with it the suite's pending drafts, and the ids of its cases whose pinned evidence drifted. | admin | idempotent | hidden |  |
| [`knowledge.suites.list`](operations/knowledge.md#knowledgesuiteslist) | The current revision of every suite of the namespace and how many drafts of it are pending, with no case text or id. | admin | idempotent | hidden |  |
| [`knowledge.suites.publish`](operations/knowledge.md#knowledgesuitespublish) | Publish one frozen revision of a namespace's regression suite: the memory keys, key prefixes and documents it covers, and the cases a change to them must not break. | admin | idempotent | hidden | yes |
| [`knowledge.suites.results`](operations/knowledge.md#knowledgesuitesresults) | The state of one content of a memory key or of a document under the suite that covers it, with the newest result set for that content at the suite's current revision. | admin | idempotent | hidden |  |
| [`knowledge.suites.submit_results`](operations/knowledge.md#knowledgesuitessubmit_results) | Record how every case of a suite's current revision went for one exact content of a memory key or a document the suite covers. | admin | idempotent | hidden | yes |
| [`knowledge.synthesize`](operations/knowledge.md#knowledgesynthesize) | Complete a task over WHOLE documents, not a search slice: every active chunk of the named documents is read in order, in windows that respect section boundaries, each window is noted once, and the… | viewer | idempotent, no replay | no | yes |
| [`knowledge.update_metadata`](operations/knowledge.md#knowledgeupdate_metadata) | Edit doc-level metadata (title, description, tags, automatic anchors, content checks, the documents it replaces), or confirm that a stale section still holds after its code changed (`confirm`). | writer | idempotent | no | yes |
| [`knowledge.upsert`](operations/knowledge.md#knowledgeupsert) | The fields of knowledge.add, and what the write declares it came from beside what its run recorded. | writer | idempotent | no |  |
| [`knowledge.vector_search_set`](operations/knowledge.md#knowledgevector_search_set) | Set the vector search method of one class and scope of a namespace. | admin | idempotent | no | yes |
| [`knowledge.vector_search_status`](operations/knowledge.md#knowledgevector_search_status) | Read a namespace's vector search method of every class and scope. | viewer | read | no |  |

### learnings

Fields for every `learnings` op: [operations/learnings.md](operations/learnings.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`learnings.list`](operations/learnings.md#learningslist) | List learnings candidates by status (pending by default, promoted, rejected). | viewer | read | hidden |  |
| [`learnings.quality`](operations/learnings.md#learningsquality) | Per-namespace approve-ratio rollup of the learnings queue. | viewer | read | no |  |
| [`learnings.review`](operations/learnings.md#learningsreview) | Approve or reject a pending learning. | admin | idempotent | hidden | yes |

### live

Fields for every `live` op: [operations/live.md](operations/live.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`live.catalogue.confirm`](operations/live.md#livecatalogueconfirm) | Confirm a held partition of a live source's entity catalogue. | admin | write | hidden |  |
| [`live.query`](operations/live.md#livequery) | Run approved live operations and get current rows from a namespace's live sources. | viewer | read | yes |  |
| [`live.source.add`](operations/live.md#livesourceadd) | Register a ClickHouse or Postgres database, a Prometheus-compatible API, or a mapped source whose operations the source worker runs, for live reads, or re-add one to change it. | admin | write | hidden | yes |
| [`live.source.approve`](operations/live.md#livesourceapprove) | Approve a live source's pending spec by its digest. | admin | write | hidden | yes |
| [`live.source.check`](operations/live.md#livesourcecheck) | Run a live source's checklist again with its stored credential, and store what it found: a passing run keeps the source serving for live_registration_check_max_age_s, a failing one refuses it until a… | admin | write | no | yes |
| [`live.source.list`](operations/live.md#livesourcelist) | List the namespace's live sources. | viewer | read | no |  |
| [`live.source.remove`](operations/live.md#livesourceremove) | Remove a live source, its stored credential and its schema cards: every document under `live-card:<name>:`, whoever wrote it and whether or not a source holds the name, except one a legal hold keeps. | admin | write | hidden | yes |
| [`live.source.rotate`](operations/live.md#livesourcerotate) | Replace a live source's credential. | admin | write | hidden | yes |
| [`live.source.set_spec`](operations/live.md#livesourceset_spec) | Set a live source's spec, its named operations, for approval. | admin | idempotent | no | yes |

### memory

Fields for every `memory` op: [operations/memory.md](operations/memory.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`memory.agents_list`](operations/memory.md#memoryagents_list) | Distinct agent names that have ever written into (org, namespace). agent + user_id are forced sentinels — we aggregate ACROSS them to discover which agents exist. | viewer | read | yes |  |
| [`memory.aggregate`](operations/memory.md#memoryaggregate) | Templated SQL aggregation over typed records in loom.memory. | viewer | read | no |  |
| [`memory.amend`](operations/memory.md#memoryamend) | Correct what a memory says about a past period that is over. | writer | write | no | yes |
| [`memory.append_batch`](operations/memory.md#memoryappend_batch) | Append distinct episodic occurrences atomically on the Postgres authority. | writer | idempotent | hidden |  |
| [`memory.apply`](operations/memory.md#memoryapply) | One scope grammar for every write that can touch more than one row. | writer | idempotent | no | yes |
| [`memory.apply_everywhere`](operations/memory.md#memoryapply_everywhere) | Make a memory kept for one session, branch or person apply everywhere, as a new version that drops its scope tags; `undo` restores the scope the last one removed. | writer | idempotent | no |  |
| [`memory.ask`](operations/memory.md#memoryask) | Ask a question and get a grounded answer synthesized from the caller's recalled memories (or, with allow_synthesis=False, just the memories). | viewer | read | yes |  |
| [`memory.assign_category`](operations/memory.md#memoryassign_category) | Link a memory to one of the namespace's registered categories. | writer | idempotent | no | yes |
| [`memory.auto_retirements`](operations/memory.md#memoryauto_retirements) | The memories Loom retired on its own (the conflict resolver, `newest_wins`), newest record first, inside the request's read scope. | viewer | read | no |  |
| [`memory.backlinks`](operations/memory.md#memorybacklinks) | What points at one memory: its version chain, the digests whose lineage names it, the typed links in and out of it, how many evidence turns support it, and the memories that share its entities. | viewer | read | no |  |
| [`memory.brief`](operations/memory.md#memorybrief) | A task or question to orient on. | viewer | read | yes |  |
| [`memory.bulk_get`](operations/memory.md#memorybulk_get) | Fetch many memory entries by key in one CH round-trip. | viewer | read | hidden |  |
| [`memory.bulk_set`](operations/memory.md#memorybulk_set) | Insert many memory entries in one batched CH insert. | writer | idempotent | hidden |  |
| [`memory.chain`](operations/memory.md#memorychain) | The rows a memory rests on and the evidence about it, or the rows resting on it. | viewer | read | no |  |
| [`memory.change_request_decide`](operations/memory.md#memorychange_request_decide) | Accept or reject what an agent asked for. | writer | idempotent | hidden | yes |
| [`memory.change_requests`](operations/memory.md#memorychange_requests) | What agents ask a person to change on the namespace's pinned and protected memories: one card a memory, the one asked about last first. | viewer | read | no |  |
| [`memory.changes`](operations/memory.md#memorychanges) | List the keys of a namespace that changed between two record times and how each changed. | viewer | read | no |  |
| [`memory.clean_up`](operations/memory.md#memoryclean_up) | The memories of a namespace to consider removing, and why; it changes nothing. | viewer | read | no |  |
| [`memory.clear`](operations/memory.md#memoryclear) | Bulk-tombstone memories in one scope. | admin | idempotent | yes | yes |
| [`memory.consolidate`](operations/memory.md#memoryconsolidate) | Periodic consolidation pass — merges fragmented memories about the same subject that slip past hash-dedup and extraction-time dedup. | writer | write | yes | yes |
| [`memory.consolidate_apply`](operations/memory.md#memoryconsolidate_apply) | Write the clusters a `memory.consolidate` dry run previewed, with no model call. | writer | idempotent | no | yes |
| [`memory.copy_rule.delete`](operations/memory.md#memorycopy_ruledelete) | Delete a copy rule. | writer | idempotent | hidden | yes |
| [`memory.copy_rule.list`](operations/memory.md#memorycopy_rulelist) | List the namespace's copy rules by id, or the one named. | viewer | read | no |  |
| [`memory.copy_rule.run`](operations/memory.md#memorycopy_rulerun) | Preview a copy rule memory by memory, or with `dry_run: false` propose each new match for review. | writer | write | no | yes |
| [`memory.copy_rule.set`](operations/memory.md#memorycopy_ruleset) | Save a copy rule in the namespace it writes into, or consent to its schedule; a field left out stores its default, except `schedule_hours`, which keeps the schedule. | writer | idempotent | hidden | yes |
| [`memory.copy_to`](operations/memory.md#memorycopy_to) | Write a live copy of a memory into another namespace now, with no review. | writer | write | no | yes |
| [`memory.cross_promote`](operations/memory.md#memorycross_promote) | Cross-namespace promotion with provenance. | viewer | write | no | yes |
| [`memory.dedup_collapse`](operations/memory.md#memorydedup_collapse) | Collapse every duplicate pair of a namespace onto its canonical — no LLM, every key kept, nothing tombstoned. | writer | idempotent | hidden | yes |
| [`memory.dedup_list`](operations/memory.md#memorydedup_list) | List clusters of status='duplicate' rows in a namespace. | admin | idempotent | hidden |  |
| [`memory.dedup_resolve`](operations/memory.md#memorydedup_resolve) | Resolve one duplicate pair. | admin | idempotent | hidden | yes |
| [`memory.definitions.disputes`](operations/memory.md#memorydefinitionsdisputes) | Names whose current definitions differ; none is preferred, so show both or ask which applies. | viewer | read | no |  |
| [`memory.definitions.list`](operations/memory.md#memorydefinitionslist) | The namespace's shared definitions and whether each is governed. | admin | idempotent | no |  |
| [`memory.delete`](operations/memory.md#memorydelete) | WHAT: Tombstone a memory by key (no undo: its value stays refused). | writer | idempotent | yes | yes |
| [`memory.delete_version`](operations/memory.md#memorydelete_version) | Tombstone one version of a key under this exact identity, or nothing when the row under it has moved on. | writer | idempotent | hidden | yes |
| [`memory.demonstrate`](operations/memory.md#memorydemonstrate) | Test-time learning from memory: the nearest memories tagged as examples (default tag `example`, label carried as `label:<value>`), a similarity-weighted vote over their labels, the predicted label… | viewer | read | no |  |
| [`memory.demote`](operations/memory.md#memorydemote) | Take a shared memory back to the namespace's own rows. | admin | idempotent | no | yes |
| [`memory.digests`](operations/memory.md#memorydigests) | List the session digests of a namespace. | viewer | read | yes |  |
| [`memory.evidence`](operations/memory.md#memoryevidence) | List the source turns a memory was extracted from, with the supporting span and whether each link was cited by the extractor, matched lexically, or fell back to the whole window. | viewer | read | yes |  |
| [`memory.export_evidence`](operations/memory.md#memoryexport_evidence) | The raw chunks and session digests behind a namespace's memories, as portable rows (paged). | viewer | read | yes |  |
| [`memory.exposure_summary`](operations/memory.md#memoryexposure_summary) | Per-(actor, agent) distinct memory keys returned by reads of a namespace over a window — how many distinct records each token has extracted — computed for every token, from… | admin | idempotent | no |  |
| [`memory.extraction_retry_mine`](operations/memory.md#memoryextraction_retry_mine) | Replay your failed deferred memory.set_from_messages batches once more, by queue_id. | writer | idempotent | no |  |
| [`memory.extraction_status`](operations/memory.md#memoryextraction_status) | State of deferred set_from_messages batches. | viewer | read | hidden |  |
| [`memory.extraction_status_mine`](operations/memory.md#memoryextraction_status_mine) | Your deferred memory.set_from_messages batches, by the queue_id each call returned. | viewer | read | no |  |
| [`memory.for_file`](operations/memory.md#memoryfor_file) | What Loom knows about ONE file, shaped for the moment before an edit: memories whose files[] facet names the path (the path itself, a tail of it such as a bare file name, or an absolute path ending… | viewer | read | yes |  |
| [`memory.get`](operations/memory.md#memoryget) | WHAT: Fetch one memory by exact `memory_key`. | viewer | read | yes |  |
| [`memory.get_by_id`](operations/memory.md#memoryget_by_id) | Fetch a memory by its UUID (not memory_key). | viewer | read | yes |  |
| [`memory.health`](operations/memory.md#memoryhealth) | Knowledge-base health for (org, namespace): how much of what is stored is ever recalled, what is silent, what earns its keep. agent + user_id are sentinels — the report aggregates across them. | viewer | read | yes |  |
| [`memory.history`](operations/memory.md#memoryhistory) | Enumerate the version history of one memory_key. | viewer | read | no |  |
| [`memory.import`](operations/memory.md#memoryimport) | Import items another memory system distilled, through every check a write makes. | writer | idempotent | no |  |
| [`memory.import_curated`](operations/memory.md#memoryimport_curated) | Save each section of a curated markdown document as a memory, with a verdict per section; a section a pinned memory contradicts is refused. | writer | write | no | yes |
| [`memory.import_evidence`](operations/memory.md#memoryimport_evidence) | Write exported evidence chunks and digests into a namespace, re-embedded here and linked to their memory keys. | writer | write | yes | yes |
| [`memory.inspect`](operations/memory.md#memoryinspect) | Inspect one user, agent or session of a namespace, read-only. | viewer | read | no |  |
| [`memory.instructions_plan`](operations/memory.md#memoryinstructions_plan) | Plan the rules from Loom for one instruction file of a repository. | viewer | read | no |  |
| [`memory.instructions_sync`](operations/memory.md#memoryinstructions_sync) | Record which memories a repository's instruction files carry at one default-branch commit, and the lines a reviewer declined or kept. | viewer | idempotent, no replay | no | yes |
| [`memory.keys`](operations/memory.md#memorykeys) | The identity and key of every row memory.list serves with `include_superseded` and `include_duplicates`, in one read: a set an exporter can check its paged listing against. | viewer | read | hidden |  |
| [`memory.lineage`](operations/memory.md#memorylineage) | Assemble the provenance chain for a SHARED memory. | viewer | read | no |  |
| [`memory.link`](operations/memory.md#memorylink) | Author an explicit edge between two memories (or two entities). | writer | write | yes | yes |
| [`memory.list`](operations/memory.md#memorylist) | List memory keys under this identity, optionally filtered. | viewer | read | yes |  |
| [`memory.lock`](operations/memory.md#memorylock) | Lock one row, refusing a changed source with retryable 503 `ADMISSION_CONTENDED` without writing a memory version; read the current row before retrying. | writer | write | no | yes |
| [`memory.move`](operations/memory.md#memorymove) | Rename `from_key` to `to_key`, leaving the old key answering. | writer | write | yes | yes |
| [`memory.move_to_team`](operations/memory.md#memorymove_to_team) | Move the caller's own private note about `namespace` into that namespace, where everyone who can read it sees the note with its author and its date. | writer | idempotent | no | yes |
| [`memory.outcome`](operations/memory.md#memoryoutcome) | External outcome signal for a memory row. | writer | write | hidden | yes |
| [`memory.outcome_run`](operations/memory.md#memoryoutcome_run) | Apply one outcome to many recalled memories in a single call — the bulk form of memory.outcome, so callers skip a per-key loop. | writer | write | yes | yes |
| [`memory.outline`](operations/memory.md#memoryoutline) | A namespace's table of contents, read from structure alone: row counts by type, the dated sessions with their digest's first line, the hub entities by degree, the communities when a pass has computed… | viewer | read | no |  |
| [`memory.owner_report`](operations/memory.md#memoryowner_report) | The owner's view of their memory: what they own, who read it, how it was used. | viewer | read | no |  |
| [`memory.pin`](operations/memory.md#memorypin) | WHAT: Save a standing fact and protect it. | writer | idempotent | no |  |
| [`memory.promote`](operations/memory.md#memorypromote) | Promote a single source memory to the namespace's shared layer. | admin | write | no | yes |
| [`memory.proposal_decide`](operations/memory.md#memoryproposal_decide) | Accept, reject or reopen pending proposals by key, only with a decision the user gave in this conversation, never on your own judgement. | writer | idempotent | no | yes |
| [`memory.proposals`](operations/memory.md#memoryproposals) | List facts on trial (memory.set proposed=true) with the graded runs that used each — passes, fails — and `ready`: `accept` = enough passes for a person to review, `reject` = at the fail limit. | viewer | read | no |  |
| [`memory.provenance`](operations/memory.md#memoryprovenance) | Resolve a memory's origin for user-facing provenance. | viewer | read | yes |  |
| [`memory.recall`](operations/memory.md#memoryrecall) | Search the raw conversation turns behind this namespace's memories — the messages `memory.set_from_messages` extracted from — by text and by time. | viewer | read | hidden |  |
| [`memory.record.conflicts`](operations/memory.md#memoryrecordconflicts) | Field-level disagreements recorded when a typed record superseded the active record for its logical key: which field, both values, both record ids and both citing memories. | viewer | read | no |  |
| [`memory.record.history`](operations/memory.md#memoryrecordhistory) | Every version of one typed record, newest first. | viewer | read | yes |  |
| [`memory.record.query`](operations/memory.md#memoryrecordquery) | Typed records of one schema by field filters and predicates, as of a time. | viewer | read | yes |  |
| [`memory.record.write`](operations/memory.md#memoryrecordwrite) | Write one typed record (schema name + fields, optional validity window); a newer record for the same key supersedes the old. | writer | write | yes | yes |
| [`memory.redact`](operations/memory.md#memoryredact) | Scrub the value of a historical memory row, preserving its audit entry. | admin | idempotent | no | yes |
| [`memory.reindex`](operations/memory.md#memoryreindex) | Re-embed a namespace's memories with no vector of the current model (all of them with `force`), then the memories and shared copies whose search text holds JSON escapes, a page a call. | admin | idempotent | no | yes |
| [`memory.reject`](operations/memory.md#memoryreject) | Mark a memory as explicitly rejected (extractor / user review decided the candidate fact is wrong), so it isn't re-extracted. | writer | idempotent | no | yes |
| [`memory.related`](operations/memory.md#memoryrelated) | Find memories sharing entities with the source memory. | viewer | read | no |  |
| [`memory.resolve_orphan_duplicates`](operations/memory.md#memoryresolve_orphan_duplicates) | Scan (org, namespace) for orphaned duplicate rows and re-activate them. | writer | idempotent | yes | yes |
| [`memory.restore`](operations/memory.md#memoryrestore) | Reverse an automatic retirement or a withdrawal when no refusal blocks the value. | writer | idempotent | yes | yes |
| [`memory.search`](operations/memory.md#memorysearch) | Search the namespace's memories. | viewer | read | hidden |  |
| [`memory.search_trace`](operations/memory.md#memorysearch_trace) | Same shape as memory.search, less `coverage`; returns the vector leg's per-candidate scoring breakdown (no fusion, assembly or reranker). | viewer | read | hidden |  |
| [`memory.search_trace_log`](operations/memory.md#memorysearch_trace_log) | Read loom.search_trace_log for a namespace (requires the telemetry flag). | viewer | read | yes |  |
| [`memory.set`](operations/memory.md#memoryset) | Save a durable fact to Loom, which teammates and the user's other tools share. | writer | idempotent | yes |  |
| [`memory.set_aside`](operations/memory.md#memoryset_aside) | Set aside a requirement, hypothesis, experiment or decision the team no longer pursues, with a reason (priority, constraint, scope, premise, other) and a note. | writer | idempotent | no | yes |
| [`memory.set_from_messages`](operations/memory.md#memoryset_from_messages) | Run LLM extraction on `messages` and write the extracted facts. | writer | write | yes |  |
| [`memory.stack`](operations/memory.md#memorystack) | Compose a token-budgeted recall bundle for agent wake-up. | viewer | read | no |  |
| [`memory.statuses`](operations/memory.md#memorystatuses) | The current status of some memories, by id: which automatic retirements still stand (the Review queue's Auto-resolved tab reads it). | viewer | read | no |  |
| [`memory.suggest_change`](operations/memory.md#memorysuggest_change) | Ask a person to change a memory that is pinned or protected, after a write to it was refused. | writer | idempotent | no | yes |
| [`memory.suggestion_decide`](operations/memory.md#memorysuggestion_decide) | Accept or reject link and kind suggestions by id. | writer | idempotent | no | yes |
| [`memory.suggestions`](operations/memory.md#memorysuggestions) | Pending link and kind suggestions in the caller's read scope, newest first. | viewer | read | no |  |
| [`memory.sweep_expired`](operations/memory.md#memorysweep_expired) | Run one expiry-sweep pass now — the same pass the `memory_expiry_sweep` worker runs on its interval, scoped to one namespace. | admin | idempotent | hidden | yes |
| [`memory.timeline`](operations/memory.md#memorytimeline) | Return memories about an entity (or matching a tag filter) in strict temporal order — newest first, with optional since/until windows. | viewer | read | no |  |
| [`memory.touch`](operations/memory.md#memorytouch) | Change only a memory's expiry: set a new TTL (`ttl_seconds`) or clear it (`clear_expiry`), for one key or up to 1,000 (`memory_keys`). | writer | write | hidden |  |
| [`memory.unlock`](operations/memory.md#memoryunlock) | Unlock one row, refusing a changed source with retryable 503 `ADMISSION_CONTENDED` without writing a memory version; read the current row before retrying. | admin | idempotent | hidden | yes |
| [`memory.unpin`](operations/memory.md#memoryunpin) | Remove the write-time pin from one live memory. | admin | idempotent | no | yes |
| [`memory.update`](operations/memory.md#memoryupdate) | Update a fact by key; retryable 503 `ADMISSION_CONTENDED` if the row changes during the call. | writer | write | yes |  |
| [`memory.update_by_id`](operations/memory.md#memoryupdate_by_id) | Update a row by id; retryable 503 `ADMISSION_CONTENDED` if the row changes during the call. | writer | idempotent | yes |  |
| [`memory.user_corrections.accept`](operations/memory.md#memoryuser_correctionsaccept) | Accept one of the caller's offers, on the user's yes: pin the correction as a memory for the caller alone (`me`) or for everyone in the namespace (`team`). | writer | idempotent | no | yes |
| [`memory.user_corrections.decline`](operations/memory.md#memoryuser_correctionsdecline) | Decline one of the caller's offers, on the user's no: it is not offered again until the caller gives the correction in another session. | writer | idempotent | no | yes |
| [`memory.user_corrections.dismiss`](operations/memory.md#memoryuser_correctionsdismiss) | Dismiss user corrections: one event, or the corrections of a served memory that still holds. | writer | idempotent | no | yes |
| [`memory.user_corrections.list`](operations/memory.md#memoryuser_correctionslist) | List the user corrections session captures recorded in a namespace, with the namespace's totals. | viewer | read | no |  |
| [`memory.user_corrections.undecline`](operations/memory.md#memoryuser_correctionsundecline) | Undo the caller's declines of an offer, so it is offered again while it is open. | writer | idempotent | no | yes |
| [`memory.verify`](operations/memory.md#memoryverify) | Attest or revoke, refusing content other than `if_match_sha256` with 409 `PRECONDITION_FAILED` and a source that changes during the call with retryable 503 `ADMISSION_CONTENDED`. | writer | idempotent | yes | yes |

### memory_schema

Fields for every `memory_schema` op: [operations/memory_schema.md](operations/memory_schema.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`memory_schema.approve`](operations/memory_schema.md#memory_schemaapprove) | Approve (make active) or reject a proposed record schema. | admin | write | no | yes |
| [`memory_schema.list`](operations/memory_schema.md#memory_schemalist) | List a namespace's record schemas, active ones only unless `include_proposed`. | viewer | read | no |  |
| [`memory_schema.propose`](operations/memory_schema.md#memory_schemapropose) | Register a record schema as `proposed`, for an admin to approve or reject. | writer | write | no | yes |
| [`memory_schema.register`](operations/memory_schema.md#memory_schemaregister) | Register a typed-record schema (named fields) for a namespace; typed records are then written against it. | admin | write | yes | yes |

### mentor

Fields for every `mentor` op: [operations/mentor.md](operations/mentor.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`mentor.brief`](operations/mentor.md#mentorbrief) | One agent's usage profile and the store's hints. | viewer | read | yes |  |
| [`mentor.guide`](operations/mentor.md#mentorguide) | The agent guide this server ships; the same for every caller. | viewer | read | no |  |

### namespace

Fields for every `namespace` op: [operations/namespace.md](operations/namespace.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`namespace.apply_ontology`](operations/namespace.md#namespaceapply_ontology) | Apply a loom-ontology/1 file or a starter vocabulary as planned now, or as a plan previewed. | admin | idempotent | no | yes |
| [`namespace.audit`](operations/namespace.md#namespaceaudit) | Usage report for one namespace: is it being used as a memory, or as an object store? | viewer | read | yes |  |
| [`namespace.browse`](operations/namespace.md#namespacebrowse) | Discover the namespaces in the org a person can join or ask for: public ones and repositories, each with the caller's standing. | viewer | read | yes |  |
| [`namespace.cancel_request`](operations/namespace.md#namespacecancel_request) | Withdraw the caller's own pending elevation request. | viewer | idempotent | no | yes |
| [`namespace.confirm_ontology`](operations/namespace.md#namespaceconfirm_ontology) | Record that a possibly stale vocabulary entry still matches its code: its changed refs are re-baselined at the commits you read, and the entry stops being flagged. | admin | idempotent | hidden | yes |
| [`namespace.delete`](operations/namespace.md#namespacedelete) | Tombstone a namespace and stop accepting writes against it; the document sources it retires are named in `sources_retired`, also when `deleted` is false. | admin | idempotent | no | yes |
| [`namespace.export_ontology`](operations/namespace.md#namespaceexport_ontology) | Export this namespace's vocabulary as a loom-ontology/1 YAML or JSON file; code refs you cannot read are counted, never named. | viewer | read | no |  |
| [`namespace.findings_history`](operations/namespace.md#namespacefindings_history) | Read a namespace's stored finding counts by day, newest first: how many findings each rule of the usage report, the integrity report and the worklist counted, with the codes that rose against the… | viewer | read | no |  |
| [`namespace.get`](operations/namespace.md#namespaceget) | Fetch one namespace's metadata + settings (owner, visibility, feature flags, retention). | viewer | read | yes |  |
| [`namespace.guide_get`](operations/namespace.md#namespaceguide_get) | The namespace's guide: Markdown its writers keep on what it holds, its key layout and what its tags mean. | viewer | read | no |  |
| [`namespace.guide_history`](operations/namespace.md#namespaceguide_history) | The guide's revisions, newest first, with summary, note, writer and length. | viewer | read | no |  |
| [`namespace.guide_set`](operations/namespace.md#namespaceguide_set) | Save a new revision of the namespace's guide after you change one of its conventions: the whole text, a `note`, and `expected_revision` = the revision you read. | writer | idempotent | no | yes |
| [`namespace.history_coverage`](operations/namespace.md#namespacehistory_coverage) | State what a read of a namespace at another time can answer for, without reading any content: from when memory history is retained, the retention window in force, whether the time is settled, and the… | viewer | read | no |  |
| [`namespace.inventory`](operations/namespace.md#namespaceinventory) | What one namespace holds and who appears in it, with what was not counted. | viewer | read | no |  |
| [`namespace.join`](operations/namespace.md#namespacejoin) | Self-join a namespace or ask its admins for a role, viewer unless role names another. | viewer | idempotent | no | yes |
| [`namespace.leave`](operations/namespace.md#namespaceleave) | Drop the caller's grant on a namespace. | viewer | idempotent | no | yes |
| [`namespace.list`](operations/namespace.md#namespacelist) | List the org's namespaces with their settings, but for the collections and the restricted namespaces the caller cannot read. | org_admin | idempotent, no replay | hidden |  |
| [`namespace.list_accessible`](operations/namespace.md#namespacelist_accessible) | List namespaces the current token can read and its highest role in each. | viewer | read | no |  |
| [`namespace.list_categories`](operations/namespace.md#namespacelist_categories) | Enumerate registered categories with item counts. | viewer | read | no |  |
| [`namespace.list_mine`](operations/namespace.md#namespacelist_mine) | List namespaces the caller is a member of (own + granted). | viewer | read | yes |  |
| [`namespace.list_ontology`](operations/namespace.md#namespacelist_ontology) | List the namespace's vocabulary: its own terms and the seed relations, each at the status every reader reads it with its layer state and warnings, by kind and then name; with `names`, those with one… | viewer | read | no |  |
| [`namespace.list_ontology_starters`](operations/namespace.md#namespacelist_ontology_starters) | List the starter vocabularies plan_ontology and apply_ontology take, with their terms. | viewer | read | no |  |
| [`namespace.mark_seen`](operations/namespace.md#namespacemark_seen) | Record a visit to a namespace, clearing its new mark. | viewer | idempotent | no |  |
| [`namespace.ontology_verbs`](operations/namespace.md#namespaceontology_verbs) | Verbs stored in this namespace's facts that its vocabulary does not hold, with their counts. | viewer | read | no |  |
| [`namespace.plan_ontology`](operations/namespace.md#namespaceplan_ontology) | Preview what a loom-ontology/1 file or a starter vocabulary would change; writes nothing. | viewer | read | no |  |
| [`namespace.register`](operations/namespace.md#namespaceregister) | Create a shared memory workspace within an org; on a new name the caller (a delegated token: its creator) becomes admin. | viewer | idempotent | yes | yes |
| [`namespace.register_category`](operations/namespace.md#namespaceregister_category) | Register a category in a namespace. | writer | write | no | yes |
| [`namespace.register_ontology`](operations/namespace.md#namespaceregister_ontology) | Register an entity type or relation verb for a namespace. | admin | idempotent | yes | yes |
| [`namespace.remove_category`](operations/namespace.md#namespaceremove_category) | Remove a category while no memory is filed under it. | writer | idempotent | no | yes |
| [`namespace.restore`](operations/namespace.md#namespacerestore) | Restore a snapshot payload into a target namespace. | viewer | idempotent | hidden | yes |
| [`namespace.rollback`](operations/namespace.md#namespacerollback) | Return every memory head in a namespace to the version it had at `as_of`. | admin | write | no | yes |
| [`namespace.search_categories`](operations/namespace.md#namespacesearch_categories) | Cosine-rank the category registry against a query. | viewer | read | no |  |
| [`namespace.set_inherited_ontology`](operations/namespace.md#namespaceset_inherited_ontology) | Follow, hide or show a seed term in this namespace, or choose whether memory facts use a seed relation; dry_run previews. | admin | idempotent | no | yes |
| [`namespace.snapshot`](operations/namespace.md#namespacesnapshot) | Freeze a namespace's curated state as a portable JSON payload. | admin | idempotent | hidden | yes |
| [`namespace.summary`](operations/namespace.md#namespacesummary) | Aggregated read-only metadata for one namespace, for a single-shot dashboard tile (category/memory counts, top entities, recent activity). | viewer | read | yes |  |
| [`namespace.taxonomy`](operations/namespace.md#namespacetaxonomy) | The de-facto taxonomy of a namespace — tags + entities across its memories. | viewer | read | yes |  |
| [`namespace.try_ontology`](operations/namespace.md#namespacetry_ontology) | Show which team vocabulary terms a prompt, or a read of a file, would give an agent, with the exact text, as the coding-agent plugins and context.pack deliver them. | viewer | read | no |  |
| [`namespace.tune`](operations/namespace.md#namespacetune) | Draft changes to a namespace's rules, categories, guide, ontology and document settings. | viewer | read | no |  |
| [`namespace.tune_apply`](operations/namespace.md#namespacetune_apply) | Apply the guide and category drafts of `namespace.tune` that a person reviewed, each named by its id. | writer | idempotent | no | yes |
| [`namespace.validate`](operations/namespace.md#namespacevalidate) | Integrity report for one namespace, in one call, shaped for the agent that just wrote to it. | viewer | read | yes |  |
| [`namespace.worklist`](operations/namespace.md#namespaceworklist) | List what waits for a person's decision in one namespace, by kind. | viewer | read | no |  |

### observe

Fields for every `observe` op: [operations/observe.md](operations/observe.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`observe.crystallize`](operations/observe.md#observecrystallize) | Mark a session's pending observations ready for extraction into memories (queues only). | writer | idempotent | yes |  |
| [`observe.record`](operations/observe.md#observerecord) | Record one tool observation (input, output, files, error) into the episodic plane; no LLM call. | writer | idempotent | yes |  |

### ops

Fields for every `ops` op: [operations/ops.md](operations/ops.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`ops.capabilities`](operations/ops.md#opscapabilities) | Identity is optional: a client discovers the surface with whatever token it holds (role check only; no namespace is addressed). | viewer | read | yes |  |
| [`ops.health`](operations/ops.md#opshealth) | Run the deployment's self-checks (schema contracts, embedding stubs, ClickHouse parts, op mix, procedure plane, workers) and report each as ok, warn or fail. | org_admin | idempotent | hidden |  |
| [`ops.incidents`](operations/ops.md#opsincidents) | Whether Loom is degraded now, from its checks, providers, workers and calls. | viewer | read | no |  |
| [`ops.projection_failures.list`](operations/ops.md#opsprojection_failureslist) | List recorded projection failures: derived rows (embeddings, graph edges, summaries) a write could not produce. | org_admin | idempotent | hidden |  |
| [`ops.projection_failures.resolve`](operations/ops.md#opsprojection_failuresresolve) | Mark projection failures resolved by id without retrying them. | org_admin | idempotent | hidden | yes |
| [`ops.projection_failures.retry`](operations/ops.md#opsprojection_failuresretry) | Retry open projection failures for a namespace, optionally one projection kind. | org_admin | idempotent | hidden | yes |

### org

Fields for every `org` op: [operations/org.md](operations/org.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`org.admin.add`](operations/org.md#orgadminadd) | Make an account of the org an org admin: it administers every standard namespace of the org and its org-wide settings from its next sign-in. | org_admin | idempotent | hidden | yes |
| [`org.admin.remove`](operations/org.md#orgadminremove) | Remove an org admin of the org, ending its tokens that carry the role; the org's last org admin is refused (409 `PRECONDITION_FAILED`, `reason: "last_org_admin"`). | org_admin | idempotent | hidden | yes |
| [`org.create`](operations/org.md#orgcreate) | Create an active org with a one-time owner claim, under a router on the open cell with the most room. | platform_admin | idempotent, no replay | hidden | yes |
| [`org.delete`](operations/org.md#orgdelete) | Start the deletion of a suspended org: it moves to `deleting`, and the org_delete job of its cell (with no router, of the deployment) erases its rows and moves it to `deleted`… | platform_admin | idempotent, no replay | hidden | yes |
| [`org.domain.add`](operations/org.md#orgdomainadd) | Answer the DNS TXT record that proves the org holds a mail domain; nothing is stored. | org_admin | idempotent | hidden |  |
| [`org.domain.list`](operations/org.md#orgdomainlist) | List the mail domains the org verified, each with when it was verified. | org_admin | idempotent | hidden |  |
| [`org.domain.remove`](operations/org.md#orgdomainremove) | Release a mail domain the org verified: new sign-ins at it stop joining the org, and no account is removed. | org_admin | idempotent | hidden | yes |
| [`org.domain.verify`](operations/org.md#orgdomainverify) | Record that the org holds a mail domain once DNS serves the TXT record org.domain.add answered; a first sign-in at the domain then joins the org. | org_admin | idempotent | hidden | yes |
| [`org.get`](operations/org.md#orgget) |  | platform_admin | idempotent | hidden |  |
| [`org.identity_source`](operations/org.md#orgidentity_source) | Read the org's identity source and its last complete identity turn. | org_admin | idempotent | hidden |  |
| [`org.issuers.delete`](operations/org.md#orgissuersdelete) | Remove one of the org's own end-user token issuers. | org_admin | idempotent | hidden | yes |
| [`org.issuers.get`](operations/org.md#orgissuersget) | List the org's own end-user token issuers, enabled or not. | org_admin | idempotent | hidden |  |
| [`org.issuers.set`](operations/org.md#orgissuersset) | Register or change one of the org's own end-user token issuers. | org_admin | idempotent | hidden | yes |
| [`org.list`](operations/org.md#orglist) |  | platform_admin | idempotent | hidden |  |
| [`org.model_calls`](operations/org.md#orgmodel_calls) | The org's current setting; enabled and unlocked when it was never set. | org_admin | idempotent | no |  |
| [`org.retention`](operations/org.md#orgretention) | The org's default retention; 0 when it was never set. | org_admin | idempotent | no |  |
| [`org.scim.issue`](operations/org.md#orgscimissue) |  | org_admin | write, no replay | hidden | yes |
| [`org.scim.revoke`](operations/org.md#orgscimrevoke) |  | org_admin | idempotent | hidden | yes |
| [`org.set_identity_source`](operations/org.md#orgset_identity_source) | Designate the org's identity source, or clear the designation with `clear`. | org_admin | idempotent | hidden | yes |
| [`org.set_model_calls`](operations/org.md#orgset_model_calls) | Switch the org's model calls off or on. | org_admin | idempotent | hidden | yes |
| [`org.set_retention`](operations/org.md#orgset_retention) | Set the org's default retention. | org_admin | idempotent | hidden | yes |
| [`org.sso.delete`](operations/org.md#orgssodelete) | Remove one of the org's OIDC sign-in connections; a platform admin, or an org admin on a token of their own, may call it. | org_admin | idempotent | hidden | yes |
| [`org.sso.get`](operations/org.md#orgssoget) | The org's own OIDC sign-in connections, each with whether it signs people in now and never its client secret; for the org's admins. | org_admin | idempotent | hidden |  |
| [`org.sso.set`](operations/org.md#orgssoset) | A field left out keeps its stored value on a change, or takes its default on a create. | org_admin | idempotent, no replay | hidden | yes |
| [`org.update`](operations/org.md#orgupdate) | At its version: rename an org's display name, reissue its owner claim, make an account of the org an org admin, revoke an org admin, ending its org admin tokens in the org, or suspend or reactivate… | platform_admin | idempotent, no replay | hidden | yes |

### person

Fields for every `person` op: [operations/person.md](operations/person.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`person.alias_add`](operations/person.md#personalias_add) | Enter an email alias for a person, pending until the person proves it by signing in with it at the identity provider. | org_admin | idempotent | hidden | yes |
| [`person.alias_confirm`](operations/person.md#personalias_confirm) | Start the proof of one of the caller's own pending aliases: the dashboard posts the answered ticket to the server's alias confirmation page, which asks the identity provider to sign in with the alias. | viewer | idempotent, no replay | hidden |  |
| [`person.alias_remove`](operations/person.md#personalias_remove) | Remove a person's email alias; a list naming the address admits them no longer. | org_admin | idempotent | hidden | yes |

### policy

Fields for every `policy` op: [operations/policy.md](operations/policy.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`policy.check`](operations/policy.md#policycheck) | A hypothetical call: what would the rules decide right now? | viewer | read | yes |  |
| [`policy.decisions`](operations/policy.md#policydecisions) | List the recorded history-policy decisions for a namespace, optionally one verdict. | viewer | read | hidden |  |
| [`policy.delete`](operations/policy.md#policydelete) | Remove a history-policy rule (tombstoned, so its past decisions stay explainable). | admin | idempotent | hidden | yes |
| [`policy.list`](operations/policy.md#policylist) | The namespace's policy rules and the enforcement mode. | viewer | read | yes |  |
| [`policy.set`](operations/policy.md#policyset) | Create or replace a namespace history-policy rule (effect, actions, condition). | admin | idempotent | hidden | yes |

### procedure

Fields for every `procedure` op: [operations/procedure.md](operations/procedure.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`procedure.add`](operations/procedure.md#procedureadd) | Register a procedural memory — a 'how to do X' recipe with structured (name, situation, steps) fields. | writer | write | yes |  |
| [`procedure.evolve`](operations/procedure.md#procedureevolve) | Consolidate a procedure's accumulated run traces into an improved graph: rank the proven path by SUCCESSFUL traversals, flag steps no run ever used as dead ends, flag steps and transitions that sit… | writer | write | no |  |
| [`procedure.fork`](operations/procedure.md#procedurefork) | Copy a procedure from a namespace the caller can read into the request namespace, with its evidence reset. | writer | write | no | yes |
| [`procedure.list`](operations/procedure.md#procedurelist) | Enumerate registered procedures in the namespace (optionally filtered by memory_key prefix or tags). | viewer | read | no |  |
| [`procedure.locate`](operations/procedure.md#procedurelocate) | Where am I in this procedure, and what comes next? | viewer | read | no |  |
| [`procedure.match`](operations/procedure.md#procedurematch) | Find procedures whose `situation` field is semantically closest to the caller's described situation. | viewer | read | yes |  |
| [`procedure.record_run`](operations/procedure.md#procedurerecord_run) | Report one execution of a procedure so loom can learn which path actually works. | writer | write | no |  |
| [`procedure.revise`](operations/procedure.md#procedurerevise) | Propose an edited topology for a procedure — you are the refiner. | writer | write | no | yes |

### profile

Fields for every `profile` op: [operations/profile.md](operations/profile.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`profile.activity`](operations/profile.md#profileactivity) | Recent profile reads per agent — "which AI client read my profile, when?". | viewer | read | yes |  |
| [`profile.append`](operations/profile.md#profileappend) | WHAT: Atomic append to an existing profile section. | writer | write | no |  |
| [`profile.render`](operations/profile.md#profilerender) | Render every section in (org, namespace) into one prompt fragment. | viewer | read | yes |  |
| [`profile.replace`](operations/profile.md#profilereplace) | WHAT: Substring rewrite within a profile section. | writer | idempotent | no |  |
| [`profile.set`](operations/profile.md#profileset) | WHAT: Create or replace a profile section at `label`. | writer | idempotent | no |  |
| [`profile.structured`](operations/profile.md#profilestructured) | The user's structured profile and whether it is current. | viewer | read | no |  |

### profile_schema

Fields for every `profile_schema` op: [operations/profile_schema.md](operations/profile_schema.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`profile_schema.clear`](operations/profile_schema.md#profile_schemaclear) | Clear the schema: no profile is built or rebuilt for the namespace, and reads answer `no_schema`. | admin | idempotent | no | yes |
| [`profile_schema.get`](operations/profile_schema.md#profile_schemaget) | The namespace's profile schema, its hash, and who set it when. | viewer | read | no |  |
| [`profile_schema.set`](operations/profile_schema.md#profile_schemaset) | Set the namespace's profile schema. | admin | idempotent | no | yes |

### question

Fields for every `question` op: [operations/question.md](operations/question.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`question.answer`](operations/question.md#questionanswer) | Answer a question as a writer of the namespace its inbox belongs to; send that namespace as `namespace`. | writer | write | no | yes |
| [`question.ask`](operations/question.md#questionask) | Ask, or with `question_id` read a question asked before and wait for its answer. | writer | idempotent, no replay | no |  |

### requirement

Fields for every `requirement` op: [operations/requirement.md](operations/requirement.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`requirement.record`](operations/requirement.md#requirementrecord) | Record a standing requirement with its reasons, source and exception. | writer | idempotent | no | yes |

### run

Fields for every `run` op: [operations/run.md](operations/run.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`run.active`](operations/run.md#runactive) | WHAT: The active runs (coding sessions and SDK runs) of `namespace` and the `namespaces` you name, plus, in the repositories of repos or my_repos, those of other namespaces that show presence. | viewer | read | no |  |
| [`run.begin`](operations/run.md#runbegin) | Open a RUN — one execution of a task — BEFORE you start working on it. | writer | idempotent | yes | yes |
| [`run.compare_revisions`](operations/run.md#runcompare_revisions) | Two revisions of one memory, document or skill compared by the runs each was served in a window: for each, the runs by grade, the pass share with its 95% Wilson interval and the durations. | viewer | read | no |  |
| [`run.complete`](operations/run.md#runcomplete) | Close the run when the task ends; a later call keeps that close's status and adds the keys it did not name. | writer | write | yes | yes |
| [`run.get`](operations/run.md#runget) | Replay one run: goal, status, final response, the memories it used, the memory_keys it wrote, how many memories it recalled and observed, and what its model turns cost. | viewer | read | yes |  |
| [`run.grade`](operations/run.md#rungrade) | A verdict on a CLOSED run, usually days after it — a maintainer confirmed the finding, CI passed, a reviewer rejected it. | writer | idempotent | no | yes |
| [`run.intent`](operations/run.md#runintent) | Record what a run is changing (files, symbols, a diff) and hear of the other active runs on the same code: the same file, the same symbol, or a caller of a changed symbol. | writer | idempotent | no |  |
| [`run.list`](operations/run.md#runlist) | A page of a namespace's agent runs and their match count (`total`), filtered and sorted. | viewer | read | hidden |  |
| [`run.progress`](operations/run.md#runprogress) | Record what the run reports: its live state, the checks it ran, the commits it made and the pull request it opened. | writer | idempotent | no |  |
| [`run.reliance`](operations/run.md#runreliance) | What run `run_id`, or the one request `request_id`, was served, at which revisions, and what the run's client reported using. | viewer | read | no |  |
| [`run.retract_credit`](operations/run.md#runretract_credit) | Cancel the usage credit of one run, or of the caller's labels over at most 30 days. | writer | idempotent | no | yes |
| [`run.revision_runs`](operations/run.md#runrevision_runs) | The revisions of one memory, document or skill that reads were served in a window, with the reads and readers of each and the runs that read it, by grade and by reliance. | viewer | read | no |  |

### search

Fields for every `search` op: [operations/search.md](operations/search.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`search.query`](operations/search.md#searchquery) | Search every plane of the caller's Loom content in one call. | viewer | read | yes |  |

### session

Fields for every `session` op: [operations/session.md](operations/session.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`session.brief_close`](operations/session.md#sessionbrief_close) | Close a workstream brief (`work/<name>`) or reopen it. | writer | idempotent | hidden | yes |
| [`session.brief_delete`](operations/session.md#sessionbrief_delete) | Delete a session brief by brief_key when the user asks for it to be forgotten. | writer | idempotent | no | yes |
| [`session.brief_get`](operations/session.md#sessionbrief_get) | Load a brief: by `brief_key`, else the newest brief a given session wrote (`from_session`), else the newest for `project`. | viewer | read | no |  |
| [`session.brief_list`](operations/session.md#sessionbrief_list) | List the session briefs in this namespace, newest first: key, revision, age, agent and goal, one line each. | viewer | read | no |  |
| [`session.brief_save`](operations/session.md#sessionbrief_save) | Revise (or start) one brief. | writer | idempotent | no | yes |
| [`session.list`](operations/session.md#sessionlist) | The coding sessions you may see, latest activity first: your own, or with a namespace you administer everyone's there. | viewer | read | hidden |  |
| [`session.receipt`](operations/session.md#sessionreceipt) | What one coding session cost and what memory it was served: every session in a namespace you administer, your own elsewhere. | viewer | read | hidden |  |

### skill

Fields for every `skill` op: [operations/skill.md](operations/skill.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`skill.check`](operations/skill.md#skillcheck) | Report whether a skill folder passes the package rules (not whether its text is safe to follow) and which operations it names. | viewer | read | no |  |
| [`skill.decide`](operations/skill.md#skilldecide) | Publish or reject a revision of a namespace's skill, or archive the skill. | admin | idempotent | hidden |  |
| [`skill.delete`](operations/skill.md#skilldelete) | Delete one revision of a namespace's skill, or the whole skill. | admin | idempotent | hidden |  |
| [`skill.fork`](operations/skill.md#skillfork) | Copy another namespace's published skill into this namespace as its next draft. | writer | idempotent | no | yes |
| [`skill.get`](operations/skill.md#skillget) | Read one skill: its `SKILL.md`, its frontmatter and the files beside it. | viewer | read | no |  |
| [`skill.list`](operations/skill.md#skilllist) | List skills: the ones the caller's namespaces hold, then the ones built into the server image. | viewer | read | no |  |
| [`skill.review`](operations/skill.md#skillreview) | Approve another person's draft or publish your draft after an administrator approved it. | writer | idempotent | hidden |  |
| [`skill.save`](operations/skill.md#skillsave) | Save a skill folder as the next draft revision of the namespace's skill. | writer | idempotent | no | yes |
| [`skill.usage`](operations/skill.md#skillusage) | Report which revisions of a namespace's skills were fetched, and which skills are stale. | viewer | read | no |  |

### stewardship

Fields for every `stewardship` op: [operations/stewardship.md](operations/stewardship.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`stewardship.assign`](operations/stewardship.md#stewardshipassign) | Name who answers for a shared memory or a document and how often it is reviewed, or the namespace's fallback steward. | admin | idempotent | no | yes |
| [`stewardship.get`](operations/stewardship.md#stewardshipget) | One target's assignment, state and newest reviews. | viewer | read | yes |  |
| [`stewardship.list`](operations/stewardship.md#stewardshiplist) | The namespace's items under stewardship: who maintains what, and what needs attention. | viewer | read | no |  |
| [`stewardship.review`](operations/stewardship.md#stewardshipreview) | Record a person's review of the content they read: that it is still right, that it needs a correction, or that it needs evidence. | writer | idempotent | no | yes |

### task

Fields for every `task` op: [operations/task.md](operations/task.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`task.accept`](operations/task.md#taskaccept) | Accept a triaged task into the inbox's backlog (owner side), optionally setting priority and constraints. | writer | write | no |  |
| [`task.block`](operations/task.md#taskblock) | Mark a task blocked, releasing its lease, with the reason and what it is blocked on. | writer | write | no |  |
| [`task.cancel`](operations/task.md#taskcancel) | A transition anyone entitled may make, with a reason; ``fence`` is required only when the caller is the current owner of an in_progress task. | writer | write | no |  |
| [`task.claim`](operations/task.md#taskclaim) | Claim a todo task under a lease; the returned fence guards every later progress, block or finish. | writer | write | no |  |
| [`task.complete`](operations/task.md#taskcomplete) | WHAT: Finish a task you claimed: pass the fence from task.pull and an outcome (links, ids, a short result). | writer | write | no |  |
| [`task.counts`](operations/task.md#taskcounts) | Count tasks by status for one inbox or every inbox of a namespace. | viewer | read | no |  |
| [`task.create`](operations/task.md#taskcreate) | ``namespace`` is the poster's own namespace; ``inbox`` the target. | writer | idempotent | no |  |
| [`task.defer`](operations/task.md#taskdefer) | WHAT: Put a claimed task back with a resume_at; the sweeper returns it to the queue at that time. | writer | write | no |  |
| [`task.fail`](operations/task.md#taskfail) | WHAT: Mark a claimed task failed with a reason; the owner side may reopen it, and the inbox's max_attempts decides when it is blocked on a human instead. | writer | write | no |  |
| [`task.get`](operations/task.md#taskget) | One task by `task_id`: its state, lease, poster, result and history. | viewer | read | no |  |
| [`task.heartbeat`](operations/task.md#taskheartbeat) | WHAT: Renew the lease on a task you claimed (fence from task.pull) and optionally leave a progress note. | writer | idempotent | no |  |
| [`task.history`](operations/task.md#taskhistory) | Return a task's event history (posted, accepted, claimed, progress, finished, ...). | viewer | read | no |  |
| [`task.list`](operations/task.md#tasklist) | Tasks in ``inbox`` (owner side) or, with ``posted_by_me``, the tasks the caller posted anywhere in the org. | viewer | read | no |  |
| [`task.progress`](operations/task.md#taskprogress) | Record a progress note on a claimed task without extending its lease. | writer | write | no |  |
| [`task.pull`](operations/task.md#taskpull) | ``namespace`` is the inbox's owner namespace; the caller must be a writer there. | writer | write | no |  |
| [`task.reassign`](operations/task.md#taskreassign) | Owner side: cancel here, re-post into another inbox as a child task (the destination's trust policy applies to the original poster). | writer | write | no |  |
| [`task.reopen`](operations/task.md#taskreopen) | A transition anyone entitled may make, with a reason; ``fence`` is required only when the caller is the current owner of an in_progress task. | writer | write | no |  |
| [`task.resume`](operations/task.md#taskresume) | A deferred task back to ``todo`` now, ahead of its ``resume_at``. | writer | write | no |  |
| [`task.unblock`](operations/task.md#taskunblock) | Move a blocked task back to todo; the inbox's owner side, or the poster when the task is blocked on the sender, may call it. | writer | write | no |  |
| [`task.update`](operations/task.md#taskupdate) | Edit the brief. | writer | write | no |  |
| [`task.updates`](operations/task.md#taskupdates) | The sender's cursor: events on tasks this caller posted (or, with ``inbox``, every event in an inbox the caller owns) after ``since_seq``. | viewer | read | no |  |
| [`task.wont_do`](operations/task.md#taskwont_do) | A transition anyone entitled may make, with a reason; ``fence`` is required only when the caller is the current owner of an in_progress task. | writer | write | no |  |

### tracker

Fields for every `tracker` op: [operations/tracker.md](operations/tracker.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`tracker.answer`](operations/tracker.md#trackeranswer) | Answer a tracker question in prose — or from an artefact's anchors — by running the catalogue's templates: escalation / incident context, a customer across channels, incidents / escalations… | viewer | read | no |  |
| [`tracker.binding`](operations/tracker.md#trackerbinding) | What this namespace may ask the tracker plane: a QA namespace answers itself; a code namespace answers the tracker namespace bound to it (`LOOM_TRACKER_CODE_NAMESPACE_BINDINGS_JSON`), passed through… | viewer | read | no |  |
| [`tracker.component`](operations/tracker.md#trackercomponent) | One component's risk snapshot and its open issues, most severe first. | viewer | read | no |  |
| [`tracker.contract`](operations/tracker.md#trackercontract) | The record contract as the register page shows it before anyone connects: every table loom reads, required or optional, each column's family, the type a view writes, whether a default is safe, what… | viewer | read | no |  |
| [`tracker.duplicate_check`](operations/tracker.md#trackerduplicate_check) | Does this draft already exist? | viewer | read | no |  |
| [`tracker.flaky`](operations/tracker.md#trackerflaky) | Is this test a known flaky? | viewer | read | no |  |
| [`tracker.item`](operations/tracker.md#trackeritem) | The tracker record of up to ten issue / PR numbers: component, severity, bisect verdict and branches still affected, test presence, CI result, reviewers, backport lineage, and the fixes / backports… | viewer | read | no |  |
| [`tracker.links`](operations/tracker.md#trackerlinks) | Which PR probably fixed this issue — or which issue this PR probably fixed — when nobody wrote the link down. | viewer | read | no |  |
| [`tracker.release`](operations/tracker.md#trackerrelease) | Release readiness for one version (`26.3`): the blocker rows with their status and the latest health snapshot. | viewer | read | no |  |
| [`tracker.similar`](operations/tracker.md#trackersimilar) | The reports that already say it: duplicate and related issues / PRs for a pasted report (`text`), an existing item (`issue_number` — its own title, body, component, versions and error code become the… | viewer | read | no |  |
| [`tracker.source.add`](operations/tracker.md#trackersourceadd) | Register a tracker source: an external database, or a binding over Loom's store. | writer | write | hidden | yes |
| [`tracker.source.check`](operations/tracker.md#trackersourcecheck) | Run the record-contract check on a configured tracker source now: the same read the boot gate runs, its verdict cached. | viewer | read | no |  |
| [`tracker.source.inspect`](operations/tracker.md#trackersourceinspect) | Connect with a read-only credential and say what the database holds — every table the user can read, its columns and types — plus a first mapping of it onto loom's logical model. | viewer | read | hidden |  |
| [`tracker.source.list`](operations/tracker.md#trackersourcelist) | The tracker sources of an org: every configured source with its contract verdict, breaker and freshness, and the tracker namespaces reading it — each with the directory row's effective join rule and… | viewer | read | no |  |
| [`tracker.source.remove`](operations/tracker.md#trackersourceremove) | Retire a registered tracker source and its namespaces. | writer | idempotent | no | yes |
| [`tracker.source.rotate`](operations/tracker.md#trackersourcerotate) | Replace a registered source's credential; on a binding over Loom's store, that of the external database it keeps for switching back. | writer | write | hidden | yes |
| [`tracker.source.set_audience`](operations/tracker.md#trackersourceset_audience) | Declare which restricted rows one restricted namespace of a registered tracker source serves. | writer | idempotent | hidden | yes |
| [`tracker.source.set_mapping`](operations/tracker.md#trackersourceset_mapping) | Change a registered tracker's mapping, or switch the store it reads. | writer | idempotent | no | yes |
| [`tracker.test_signal`](operations/tracker.md#trackertest_signal) | Flaky, regression or infrastructure? | viewer | read | no |  |

### ui

Fields for every `ui` op: [operations/ui.md](operations/ui.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`ui.vitals`](operations/ui.md#uivitals) | Record one dashboard page's web vitals; the per-op ledger row the transport writes carries the fields. | viewer | idempotent | hidden |  |

### usage

Fields for every `usage` op: [operations/usage.md](operations/usage.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`usage.month`](operations/usage.md#usagemonth) | Each org's metered month on this cell and its share of each line of the cell's bill: a platform admin's billing read. | platform_admin | idempotent, no replay | hidden |  |

### webhook

Fields for every `webhook` op: [operations/webhook.md](operations/webhook.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`webhook.deliveries`](operations/webhook.md#webhookdeliveries) | The namespace's webhook events of the last 3 days and their delivery state. | admin | idempotent | no |  |
| [`webhook.list`](operations/webhook.md#webhooklist) | The namespace's memory webhooks. | admin | idempotent | no |  |
| [`webhook.register`](operations/webhook.md#webhookregister) | Register a URL that is told when memory in the namespace changes. | admin | idempotent | no | yes |
| [`webhook.remove`](operations/webhook.md#webhookremove) | Remove one memory webhook; none of its events is sent after the call, save a POST already in flight. | admin | idempotent | no | yes |

### working_memory

Fields for every `working_memory` op: [operations/working_memory.md](operations/working_memory.md).

| Operation | Summary | Role | Kind | Listed under `all` | Audit |
| --- | --- | --- | --- | --- | --- |
| [`working_memory.append`](operations/working_memory.md#working_memoryappend) | Append text to a working-memory block, creating it when missing. | writer | write | yes |  |
| [`working_memory.delete`](operations/working_memory.md#working_memorydelete) | Delete one working-memory block. | writer | idempotent | no |  |
| [`working_memory.get`](operations/working_memory.md#working_memoryget) | Fetch one working-memory block by key. | viewer | read | no |  |
| [`working_memory.render`](operations/working_memory.md#working_memoryrender) | Render working-memory blocks as XML or markdown. context.pack already includes this section; direct render is mainly for SDK or custom orchestration code. | viewer | read | yes |  |
| [`working_memory.replace`](operations/working_memory.md#working_memoryreplace) | Replace exact text inside a working-memory block. | writer | idempotent | no |  |
| [`working_memory.set`](operations/working_memory.md#working_memoryset) | Overwrite one working-memory block. | writer | idempotent | yes |  |

<!-- prettier-ignore-end -->
<!-- END GENERATED: operations -->

## Related

- [HTTP API](./http-api.md): request gates, headers, idempotency, pagination, rate limits.
- [MCP](./mcp.md): the tool list, toolsets, results and errors over MCP.
- [Errors](./errors.md): every error code an op can answer with.
- [Python SDK](./python-sdk.md) and [TypeScript SDK](./typescript-sdk.md).
- [Adding an operation](../development/adding-an-operation.md).
