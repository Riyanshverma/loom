# Live queries

`live.query` runs the approved operations of a namespace's live sources and answers their
current rows. A namespace admin registers a live source and approves its spec
([register another ClickHouse](../guides/live-clickhouse-registration.md),
[a Postgres database](../guides/live-postgres-registration.md) or a
[Prometheus-compatible API](../guides/live-promql-registration.md), or
[run mapped live operations](../guides/live-mapped-operations.md)); a reader of the
namespace then calls the spec's operations by name, with typed parameters. One request
holds up to 16 calls. They run in parallel, through the [live broker](../architecture/live-broker.md),
and answer in request order, each with its own `status`. Where an admin turned it on, a
call may send one SQL statement instead ([ad hoc SQL](#ad-hoc-sql)). The op is stable,
at [contract 1](../reference/operations.md#stable-contracts).

## Call an operation

Each call names one operation as `<namespace>/<live source>/<operation>`, the `address`
that `live.source.list` shows, with `params` matching its declared parameters:

```bash
loom call live.query --data '{
  "calls": [
    {"op": "analytics/events/errors_by_service",
     "params": {"start": "now-1h", "end": "now", "service": "checkout"}},
    {"op": "analytics/events/errors_by_service",
     "params": {"start": "now-1d", "end": "now"}, "fields": ["n"]}
  ]
}'
```

A call can also send:

- `id`, a label echoed on its answer (`c<position>` when unset);
- `fields`, the columns to return in this order (every declared column when unset);
- `estimate_only`, to answer only the call's [estimate](#estimates-and-ceilings) and
  read no rows;
- `max_rows`, the most rows to return. Loom reads one row more to tell whether more
  exist; a call stopped there answers `truncated`, `rows_total_at_least` and a `cut` with
  `reason: limit`. Unset, every row up to `live_result_max_bytes` is read;
- `format`, how the rows are written: `objects` (the default), `table` or `csv`
  ([formats](#formats)).

With `calls`, the request can send `deadline_ms`, the longest it waits for them,
`max_age_s`, the oldest cached result a call may be answered from (0 reads the source),
and `handle_ttl_s`, how long a result it stores stays readable
([reply budget and handles](#reply-budget-and-handles)).

A call of `<namespace>/composite/<name>` runs a namespace's approved composite read, a
set of reads declared once with parameters, its parts each run as a direct call of its op
and answered in the call's `parts`
([running a composite read](knowledge.md#running-a-composite-read)).

Parameters keep their JSON types: the string `"10"` is not an int, and is refused. A time
is `now`, `now-1h` or `now+2d` (units `s`, `m`, `h`, `d`, `w`), or an ISO 8601 time with
`Z` or an offset. Values are sent to the source as bound query parameters, never in the
statement's text, so a value that looks like SQL matches only itself.

## Find an operation

Each live source has a [catalogue](knowledge.md) card, and each of its approved
operations has an index line of its own, so `search.query` (`loom_search`) finds an
operation by what it does. An operation's hit has `type: "operation"`, its address as
`name`, its `kind`, the first sentence of its description, the source's `state`, and
`probe_state`, what its last golden-parameter probe found (`ok`, `failing` or `unknown`).
Its `next` is a `live.query` call with the spec's golden parameters, and with the
`audience` the search named when it named one, which can be sent unchanged:

```json
{
  "op": "live.query",
  "arguments": {
    "calls": [
      { "op": "analytics/events/errors_by_service", "params": { "start": "now-1h", "end": "now" } }
    ]
  }
}
```

`knowledge.get` of `catalog://<namespace>/registration/<live source>`, the `next` of the
source's own hit, reads the source's card: its operations with their parameters, whose
credential each reads with (`reads as`) and last probe, an example call of each, the
addresses of its tables' schema cards, and whether it runs ad hoc SQL. A reader sees only
the operations whose audience admits them, in hits and on the card. `knowledge.catalog`
lists the card beside the document sources' (kind `live_clickhouse`), narrowed by
`sources` and `kinds` as theirs are. The index lines hold no probe state, so a probe that
changes state embeds nothing again. During an upgrade to the release that adds them, no
live source or operation is a hit until every Loom server runs it; `knowledge.catalog`
lists the cards before then.

## Probes

The `live_registration_check` worker probes each approved operation of a ready live source
with its spec's golden parameters every `source_probe_interval_seconds` (300 s by default,
60 to 86,400). A probe is Loom's own call of the operation, under the source's limits and
its upstream budget, and the operation stores what it found: `probe_state` (`ok` or
`failing`), `probed_at` and `probe_reason`, which `live.source.list`, the source's catalogue
card and the operation's search hit show. A source that calls with each caller's own
identity (`connected` or `obo`) is never probed, since a probe has no caller, and neither
is one past `live_registration_check_max_age_s` since its last passing check, which serves
no call until a check passes again.

| `probe_reason`           | What the golden call met                                                                                                                                                                                               |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `upstream_error:<class>` | the source refused or failed it: `unknown_identifier` (a table, view or column renamed or dropped), `columns_mismatch` (columns or types other than the spec declares), `access_denied`, `limit`, `timeout` or `other` |
| `estimate_over_budget`   | its estimate is over the operation's ceiling                                                                                                                                                                           |
| `param_invalid`          | the golden parameters no longer bind to the operation's parameters                                                                                                                                                     |
| `deadline`               | it ran past 60 seconds, or the source's `max_execution_s` when lower                                                                                                                                                   |

A rate limit, an open breaker, a source that does not serve or a skipped call changes
nothing: the next pass probes the operation again. Each operation counts its failing
probes in a row, and a passing probe resets the count. While one operation of a ready
source counts 3 or more, the source's catalogue card and its operations' search hits read
`failed` as their `state`, whether or not the reader is shown that operation. A failing
operation keeps serving, and so do the source's other operations. When an operation of a
source turns failing in a pass, a `live.source.notice` audit row with `state`
`probe_failing` names every operation that pass stored failing, each with its reason. When
the namespace names a reminder inbox, each pass that stores operations of a source failing
sends a `live.operation.probe_failing` event there naming them. The inbox keeps the first
event of each source and UTC day, so the owners hear again each day the operations stay
failing, and an operation that turns failing later in the day is named in the next day's
event. Each change of state also writes a `live.probe` audit row. Restore what changed on
the source, or set and approve a spec that matches it
([`LoomLiveProbeFailing`](../operations/alerts.md#loomliveprobefailing)).

A pass of the worker, every 60 s, starts at most 200 probes, the longest unprobed first. It
probes at most four sources at once and one operation of a source at a time, and starts no
probe after 45 s. With golden calls of about a second spread over four sources or more, a
pass probes about 180 operations, so at the default interval the worker keeps up with about
900 approved operations; fewer when the calls are slower or fall on fewer sources. The
pass's outcome in `/v1/admin/workers.status` counts `probed`, `probe_failing` and
`probes_left`, the due operations it did not start (at least that many when more than 200
are due), which the next pass takes first.
Choose golden parameters that answer well inside 60 seconds. Turning
`live_registration_check_enabled` off stops the probes with the checks.

## Search operations

A live source's `search` operations also answer `search.query` (`loom_search`) with
`live: true`. Each live source of the namespaces the search reads joins it as one leg,
with one of its search operations: the one whose id the query names, else the one whose
title, description and tags share the most words with the query, else the first by id.
One operation per live source keeps one `live:<live source>` leg per source in
`coverage`, listed after the connected sources' legs. An operation joins a search when
the search's words alone can call it:

- it answers the columns `id`, `title` and `url`, or a mapped operation the columns its
  `item` roles name for them, and may answer `content`;
- it takes the words as a `string` parameter named `query`, whose `max_length` and
  `pattern`, when set, the words must pass;
- every other parameter is optional and not part of a time range;
- its audience admits the caller.

A live source in a namespace the caller does not read, or with no such operation, has no
leg, and a search under `sources` or `kinds` runs no search operation. The legs run at
once through the [live broker](../architecture/live-broker.md), the best ranked first, at
most `knowledge_live_search_max_sources` of them, counted apart from the connected sources'
legs; the others are not run and read `skipped: source_limit`. One window, the search's
`live_deadline_ms` or `knowledge_live_search_timeout_s`, covers reading the live sources
and running their legs. When a source answers a search's words with an error code, such as
for a needle or a pattern its statement cannot take, the error is that search's own and
never opens the source's breaker. The rows come back in the `live` section's
`op_results`, at most `top_k` and `knowledge_live_search_max_hits` across the live
sources, a budget apart from the connected sources' hits, each source reading at most its
share. `fields` and `format: "table"` shape the section's `results` and leave these rows
whole:

```json
{
  "op": "analytics/events/search_events",
  "namespace": "analytics",
  "source": "events",
  "id": "4211",
  "title": "Gateway timeout on checkout",
  "url": "https://errors.example.com/4211",
  "content": "upstream timed out after 30 s",
  "live": true,
  "source_class": "external"
}
```

`content` is the row's `content` column cut to 200 characters; under `bodies: "none"` the
column is not read. A row is served only when its `url` is an `http` or `https` URL with a
host, at most 4,096 characters and with no space or control character, and its `id` is
not empty and at most 1,024 characters; any other row is dropped and counted in
`coverage.withheld.unplaceable`, so no other link reaches a reader. A longer title is cut
to 1,024 characters. The rows are upstream text: as `external` items, their title and
content are fenced wherever a model reads them
([provenance](./provenance.md#copied-text-reaching-a-model)), and they are returned to
the caller and never stored; the leg's `live.leg` audit row holds counts only.

## Schema cards

Each table a live source may read has a schema card: a knowledge document at
`live-card:<live source>:<db>.<table>` in the source's namespace, which `knowledge.get`
reads and `knowledge.search` finds like any document, so a column's name finds its
table's card. A card holds:

- the table's description: the approved spec's card text for it, else the first sentence
  of the table's comment, else "No description.";
- its sort and partition keys, and how many of its columns carry a comment
  (`Columns with a comment: 7 of 9.`);
- for a table an admin attested, the band of its row count, never the count itself;
- every column with its type and comment, a column's card text replacing its comment;
- for an attested table, the values of the columns an admin chose: an Enum column's from
  its type, any other column's from the first rows of the table, so that list is a sample
  and a value missing from it may still exist. A column with more distinct values than
  `live_value_index_max_values`, a value longer than 256 characters, or a read that did not
  finish in 20 s, leaves the column out of the list with the reason.

The cards are written as `worker:live-schema-cards`, with the class `derived`, right after
an add, a rotate and an approval, and after a re-check that found the tables described
differently or that passed for a refused source; a row count that moved within its band is
no change, and a refused source's cards stay as they are until a check passes. No pass
writes them on a schedule of its own: a source that has none, such as one registered on an
earlier build, gets them at its next add, rotate, approval or schema change. A re-add that
sends only the source's `name` keeps every stored field and the credential, and builds
them now. A card changes only through the table's comments or the source's approved spec:
any other writer's `knowledge.upsert`, `knowledge.add`, `knowledge.bulk_add`,
`knowledge.ingest`, `knowledge.update_metadata`, `knowledge.delete`,
`knowledge.bulk_delete`, `knowledge.move`, `knowledge.restore` or
`knowledge.dedup_resolve` at a card's address answers 422 `LIVE_CARD_LOCKED`. A write that
leaves the card exactly as it is and sends no `derived_from`, `replaces` or `change_note`
passes, so `loom rechunk` cuts a card again under new window settings or a new embedder,
and the card stays the cards writer's. No other document replaces a card: a `replaces`
entry naming one answers 422 `replaces_unknown`, and a frontmatter `replaces` or
`supersedes` entry naming one is a `link_warning`.

An applied `live.source.remove` retires every document under the source's card prefix,
`live-card:<name>:`, whoever wrote it, and `cards_retired` counts them. One a legal hold
keeps stays, and `cards_kept` counts it, as it counts one kept while the holds could not
be read, which the `summary` names apart; a dry run counts those it would retire and keep.
Once the hold is released, an applied `live.source.remove` of the name retires the card,
though no source holds the name any more. A card in which the deployment's secret policy
(`knowledge_secret_policy_default`, when set to `refuse`) finds a credential is left out
and tried again at the next change, as is one whose text a required regression suite holds
until an admin records passing results for it, and a new card while the org holds all the
documents its limit allows; the source's other cards are still written. Under the default
policy, `redact`, a card is written with the credential masked.

A call the source refuses for a name it no longer knows answers a `rewrite` with
`class: "unknown_identifier"`; when a table held that name at the last check, the rewrite's
`card` names the table's schema card. The schema excerpt of a refused ad hoc statement
names each table's card too.

## Answers

An answered call reads `status: ok` with:

- `columns`, the (name, type) of each column, and `rows`, in the call's format;
- `row_count`, the rows the reply carries, and `rows_total` when every row was read, or
  `rows_total_at_least` when reading stopped at a bound;
- `truncated` when the reply carries fewer rows than the operation answered, with a
  `cut` that says why and, when the rest is stored, a `handle` and `cut.next`;
- `as_of`, when the source read the rows, and `operation_digest`, the digest of the
  operation and its bound parameters;
- `complete_through` and `provisional`, for an operation that declares an ingestion lag
  ([provisional windows](#provisional-windows));
- `estimate`, what the call would read ([estimates](#estimates-and-ceilings));
- `hint`, a sentence for a call over a time window that read no rows;
- `receipt`, which identifies the full result ([receipts](#receipts));
- `stats`: `elapsed_ms`, `upstream_calls` (the estimate counts as one), and
  `cancel_confirmed` for a call cut at its deadline ([deadlines](#deadlines-and-cancel)).
  `rows_read` and `bytes_read` stay null for a ClickHouse source; its own
  `system.query_log` holds them under the call's query id.

Rows come as JSON values by column type: a `Decimal` as its exact text, a 64-bit or wider
integer as a number within ±(2^53 − 1) and as its decimal text past that, a float as a
number (`null` for one that is not finite), a `DateTime` or `DateTime64` as UTC ISO 8601
with `Z`, and arrays, tuples and maps by their element types.

A call that does not answer `ok` says why in `reason`, a fixed word, and how to fix it in
`rewrite`, whose `text` is one sentence for a person and whose other keys are for an agent.
No answer holds the source's own error text, host or user. The request's `request_id` is
in every answer.

| `status`       | `reason`                  | `rewrite`                                                                                                | What to do                                                                                                                                                                                                                                                                                                                                                                       |
| -------------- | ------------------------- | -------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `not_found`    | `unknown_operation`       | `operations`: up to five close matches the caller can call, each with its parameters and an example call | Use one of the matches, or check the address.                                                                                                                                                                                                                                                                                                                                    |
| `refused`      | `param_invalid`           | `param`, `schema`, `value`                                                                               | Send the parameter as its schema says. `param` is `fields` for a column the operation does not answer. `param` is `reduce.<field>` for a plan the result's columns refuse ([reduce](#reduce-a-result)).                                                                                                                                                                          |
| `refused`      | `sql_disabled`            | `rule` (null), `operations`, `excerpt`                                                                   | Use one of the operations: ad hoc SQL is off for this source.                                                                                                                                                                                                                                                                                                                    |
| `refused`      | `sql_refused`             | `rule`, `operations`, `excerpt`                                                                          | Fix the statement as `text` says, or use one of the operations ([ad hoc SQL](#ad-hoc-sql)).                                                                                                                                                                                                                                                                                      |
| `refused`      | `required_filter_missing` | `text`, `params`: the two ends of the time range                                                         | Send both ends, no further apart than the operation's widest range ([time ranges](#time-ranges)).                                                                                                                                                                                                                                                                                |
| `refused`      | `estimate_over_budget`    | `text`, `params`: the parameters that narrow the call                                                    | Narrow `params` and call again: the estimate is over the operation's ceiling, and the statement did not run ([estimates](#estimates-and-ceilings)).                                                                                                                                                                                                                              |
| `unavailable`  | `upstream_error`          | `class`, `identifier`                                                                                    | `class` is `unknown_identifier`, `access_denied`, `timeout`, `limit`, `columns_mismatch` (the source's columns no longer match the approved spec) or `other`; `identifier` names the column, parameter or table at fault when it is one the source declares.                                                                                                                     |
| `unavailable`  | `breaker_open`            |                                                                                                          | Retry after `retry_after_s`: the source failed repeatedly.                                                                                                                                                                                                                                                                                                                       |
| `unavailable`  | `registration_refused`    |                                                                                                          | A namespace admin fixes the source's checks or approves its spec.                                                                                                                                                                                                                                                                                                                |
| `unavailable`  | `tier_mismatch`           |                                                                                                          | A namespace admin sets the source's environment tier, or records an override reason: its tier does not match this deployment's, so Loom sent nothing ([environment tier](../guides/live-clickhouse-registration.md#environment-tier)).                                                                                                                                           |
| `unavailable`  | `reach_unverified`        |                                                                                                          | Retry: Loom could not check your access.                                                                                                                                                                                                                                                                                                                                         |
| `unavailable`  |                           |                                                                                                          | Retry: the store that counts the source's calls did not answer, so nothing was sent.                                                                                                                                                                                                                                                                                             |
| `rate_limited` |                           |                                                                                                          | Retry after `retry_after_s`.                                                                                                                                                                                                                                                                                                                                                     |
| `cut_off`      | `deadline` or `bytes`     |                                                                                                          | Ask for a longer `deadline_ms`, fewer `fields` or a narrower call. A call cut at `bytes` keeps the rows read, except a mapped operation the source worker cut at its byte bound, which answers none. A reduction cut off answers no groups, with the handle it read.                                                                                                             |
| `cut_off`      | `series`                  |                                                                                                          | A PromQL call returned more series than the source's `max_series`: the first ones by their labels are kept, `truncated` is true and `rows_total` counts them all. Narrow the query's selectors or aggregate it ([PromQL sources](#promql-sources)).                                                                                                                              |
| `skipped`      | `budget`                  |                                                                                                          | Retry, or send fewer calls at once: the call waited until its deadline for a slot among the calls in flight, or the server held as many live rows as it may ([limits](#limits)).                                                                                                                                                                                                 |
| `skipped`      | `audience`                |                                                                                                          | The operation reads a person's account, which no audience reads: call it without the audience ([read for an audience](#read-for-an-audience)).                                                                                                                                                                                                                                   |
| `refused`      | `mapping_changed`         | `text`                                                                                                   | Nothing was sent: the mapped operation's tool or endpoint changed. The operator mounts the new mapping and an admin approves it ([a changed tool](../guides/live-mapped-operations.md#a-changed-tool)).                                                                                                                                                                          |
| `skipped`      | `identity`                |                                                                                                          | Nothing was sent: the call reads as a person, and a `connected` call has no person behind it, an `obo` call has no person or no consent (a bot alone, another token of the person, or acting for a person without a delegation), or the person has no account on the mapped source's account profile ([credential modes](../guides/live-mapped-operations.md#credential-modes)). |
| `skipped`      | `owner`                   |                                                                                                          | Nothing was sent: a `connected` operation reads only for its account's owner, in their own sign-in session or under their personal agent token that carries `live_accounts`, never through another token of theirs, a bot's delegation or acting-for.                                                                                                                            |
| `unavailable`  | `budget`                  |                                                                                                          | Retry after `retry_after_s`: Loom could not store the call's rows to reduce them.                                                                                                                                                                                                                                                                                                |
| `refused`      | `reply_budget_too_small`  | `min_reply_chars`, `bound_by`                                                                            | The call's first row does not fit the reply. Ask for fewer `fields`, or a larger `reply_chars` when `bound_by` is `call`.                                                                                                                                                                                                                                                        |
| `not_found`    | `handle_not_found`        |                                                                                                          | Run the call that made the handle again: the handle is unknown, or another caller's.                                                                                                                                                                                                                                                                                             |

An address in a namespace you cannot read answers exactly as one that names nothing:
`not_found`, with close matches drawn only from the namespaces you read. Close matches are
listed for the first four distinct addresses of a request. Past 512 operations you can
call, they come from the sources whose address is nearest the one sent. A call whose close
matches cannot be read answers its sentence alone.

## Read for an audience

A request sent for an audience (its `audience` field, over HTTP the `X-Loom-Audience`
header, or a token bound to one by its `aud_principal` claim) runs a call only in a
namespace both you and the audience read
([reading for an audience](../architecture/sharing.md#reading-for-an-audience)). A call to
an operation in any other namespace answers `not_found`, as an operation that does not
exist does, and nothing is sent to its source. So does an operation whose spec keeps it
to a role or a subject (`role:writer`, `role:admin`, `subject:<s>`), whatever your own
role: the audience reads as a viewer and is no subject. Close matches, handle pages and
the search operations a search runs follow the same rule. A call to an operation that
reads a person's account (`connected` or `obo`, by its own credential mode or else its
source's) answers `skipped` with reason `audience`: that account reads for its person
alone, and close matches list no such operation. Its leg keeps the answer's `coverage`
incomplete, and the summary does not name it.

Every `next` the answer names (a cut's next page, a reduction's wider plan, an expired
handle's call made again) carries the audience. A handle is paged only for the audience
its call was cut for; for another, or for none, it answers `handle_not_found`. Under an
audience, a search lists the hit of each operation the audience may call, and the
source's card lists those operations alone: none that reads a person's account, whose
calls answer `skipped: audience`, none its spec keeps to a role or a
subject, and none in a namespace the audience does not read, such as a bot's working
namespace in its delegated or strict run, whose calls answer `not_found`. The hit's
`next` and the card's example call of each operation carry the audience, so a call made
from either reads for it too, and the hit's `audience_label` is its namespace's as read
for the audience ([result labels](../architecture/security.md#result-labels)). The
search's live leg runs the search operations the audience may read. A token pinned to
one user (`read_user_id`) is refused `live.query`, with an audience or without one.

## Estimates and ceilings

Before a `query` or `search` operation's statement runs, the source estimates it with
`EXPLAIN ESTIMATE`, under the same parameters and settings. An estimate over the call's
ceiling, the lower of the operation's `estimate_max_rows` and the live source's, refuses
the call as `estimate_over_budget`, and the statement never runs. A `get` or `status`
operation reads by key and is not estimated.

The answer's `estimate` holds `rows`, `marks` and `parts`, the `ceiling`, `estimable` and
`counts_withheld`. The source counts rows before any row policy filters them, so the
counts are null, and `counts_withheld` true, unless every table the estimate lists, and a
view operation's view, is attested to have no row policy (`attested_objects`,
[registration](../guides/live-clickhouse-registration.md)). A ceiling still applies to
withheld counts. A source that keeps no marks (a table outside the MergeTree family)
answers no estimate: `estimable` is false and the statement runs.

A call with `estimate_only` answers its estimate and no rows, and is never answered from
the cache. For a `get` or `status` operation it sends nothing to the source.

## Time ranges

An operation's time range is a pair of `datetime` parameters. A call reads at most the
narrower of the pair's `max_range_s` and the live source's: a call that leaves out the
start, or spans more, is refused as `required_filter_missing` before anything is sent.
An end left out reads up to now.

## Provisional windows

An operation that declares `ingestion_lag_s` answers `complete_through`, the read's
`as_of` less the lag: every row up to it has arrived at the source. A window that ends
after it reads `provisional: true`, and the same call later may answer more rows.

## Deadlines and cancel

A ClickHouse call's statement runs at most the live source's `limits.max_execution_s`,
and stops up to 2 s before the request's deadline, leaving time to cancel it. The source
gets that time, in whole seconds, as the statement's `max_execution_time`. A statement
still running at its deadline is killed by its query id, on the host it ran on and then
on the source's replicas, and the call answers `cut_off: deadline`.
`stats.cancel_confirmed` is true when the source's answer to the kill, or its own time
limit, proved that the statement stopped. From ClickHouse 26.10 a user may kill its own
statements; an earlier server needs the grant on `system.processes` that the
[registration guide](../guides/live-clickhouse-registration.md#prepare-the-user-on-the-target)
names.

A Postgres call runs in a read-only transaction on a connection of the source's own pool.
At the deadline Loom asks the server to cancel the statement, and the call answers
`cut_off: deadline` at once, with `stats.cancel_confirmed` null; the connection is rolled
back and reset before another call takes it, or closed
([each call](../guides/live-postgres-registration.md#each-call)).

## Reply budget and handles

The calls of a request share the reply budget, the `reply_chars` the request sends or
the transport's ceiling. Each call needs what its rows add to the reply, measured as they
were read and, over MCP, as they are sent: a row copied from outside Loom with the fences
around its text, and the reply with the line before the text that says what they mean.
The budget left after the reply's other fields is shared in equal parts. Over MCP those
fields are measured as the reply writes them: each cut's `next` as the connection calls
it (through `loom_op` it is longer than its dump), the coverage sentence on its line
before the JSON and what the reply adds from the request, with room kept for a hint. A
part a call does not need goes back to the others: a call within its share answers whole
beside a large one, which answers the rest. A call larger than its share answers the
whole rows that fit, a preview, never a row cut in two, with:

- `truncated` and `cut`: `reason` is `reply_budget`, or `transport_ceiling` when the
  transport's own ceiling (over MCP, `mcp_reply_max_chars`) is the bound, and
  `remaining` the rows left;
- `handle`: `id`, `expires_at`, the `bytes` stored and the rows it holds;
- `cut.next`, the call that reads the next page. Call it as given.

A call whose first row alone needs more than the budget leaves answers `refused` with
`reason: reply_budget_too_small`, and `rewrite` gives `min_reply_chars`, a `reply_chars`
that holds that row, and `bound_by` (`call`, `connection` or `transport_ceiling`); its
share goes to the other calls. A request over HTTP with no `reply_chars` has no budget,
and every call answers whole.

A page read sends `handle`, `offset` and `limit` (1000 rows by default, at most 10,000),
and may send `format`. It sends no `calls`, and none of `deadline_ms`, `max_age_s` and
`handle_ttl_s`, which apply to calls alone; a request with any of them is refused. It
reads Loom's copy, never the source, so following `next` until a page has none returns
the rows of the first call, in order. A page is fitted to the budget as a call is, and
one cut short names the next offset of the same handle. A page's rows count against the
live rows the server holds at once, as a call's do: at that bound a page answers the rows
that fit with `cut.reason: cap` and a `next`, or `skipped: budget` when none fit. When
`live_result_max_bytes` stopped the call's read, the call and its handle give
`rows_total_at_least`, and the last page stays `truncated` with no `cut`.

A handle stores every row its call read and lives `handle_ttl_s` seconds,
`live_handle_ttl_s` at most, a longer one named in `applied`. Only the caller that ran
the call reads it, while that caller can still read the namespace and call the
operation. An unknown handle and another caller's answer alike, `not_found` with
`reason: handle_not_found`. An expired handle answers 422 with `reason: handle_expired`
and `expired_at`; for the caller that made it, `next` is the call that makes the result
again. An organization holds at most `live_handle_max_bytes_per_org` bytes of unexpired
handles: past it, and while the fleet is still upgrading, a cut call answers its preview
and `cut` with no `next`.

### Handles from a search

A `search.query` or `knowledge.search` reply cut to its budget never parks the live hits
it leaves out with the rest: it stores them as one handle and names, in `cut.next_live`,
the page read that returns them,
`{"org": ..., "handle": ..., "offset": 0, "limit": <every row>}`, with the search's
`reply_chars` when it sent one and the `audience` the search named by its argument, header
or token, whose principal set the handle is stored under. It pages objects whatever the
search's `format`; a later page read may send `"format": "table"`. Each row is one hit:
`rank` (its place in the answer's live list), `id`, `title`, `url`, `provider`, `content`,
`source_class`, `source_namespace` and `source_name`. Its `source_class` is `external`, so
an MCP reply fences each row's title and excerpt as the search reply does
([copied text](provenance.md#copied-text-reaching-a-model)), in rows of objects or in a
table. Such a page is fitted to its budget as it is sent, fences and the line before the
text that says what they mean included, so the call `cut.next_live` names answers within
the search's `reply_chars`. Rows are filed under the namespace of each hit's source, so a
page lists one namespace's rows before the next and `rank` gives the answer's order. The
handle lives `live_handle_ttl_s` seconds, under the caller's identity and principal set,
and a namespace or user erasure deletes its rows as any handle's. Past
`live_handle_max_bytes_per_org`, while the fleet is still upgrading, when the handle's
write fails, or when no hit's source names a namespace the handle can file it under (an
`@me` source of a caller who is not an end user), the cut keeps its counts with no
`cut.next_live`, and its `degraded` says so (`<op>: live_handle_unstored`). On an MCP
connection whose tools reach no `live.query`, the cut keeps its counts with no
`cut.next_live` and stores no handle.

## Reduce a result

A call that sends `reduce` answers its result grouped and aggregated, computed in Loom's
store over every row the call read:

```json
{
  "op": "team/events/daily",
  "params": {},
  "reduce": {
    "group_by": ["status"],
    "aggregates": [{ "fn": "count" }, { "fn": "sum", "column": "amount" }],
    "order": [{ "column": "count", "desc": true }],
    "limit": 100
  }
}
```

- `group_by`: up to 16 columns of the result; none reduces the whole result to one row.
- `aggregates`: up to 16 of `count`, `sum`, `min`, `max`, `avg` and `uniq` (distinct
  values), each named in the answer `count` for a `count` with no column and
  `<fn>_<column>` otherwise. `count` with a column counts its non-null values. `sum` and
  `avg` read 8- to 64-bit integer, float and `Decimal` columns of up to 38 digits; `min`
  and `max` also read text, enums, UUIDs, IP addresses, dates and times; `count` and `uniq`
  read any column, and are the only functions over wider integers, booleans, wider
  decimals, arrays, maps, tuples and JSON. A sum of integers adds in 128 bits, and every
  aggregate leaves `null` values out.
- `order`: up to 4 output columns, ascending unless `desc`. Groups come in that order,
  then by their group values, numbers as numbers.
- `limit`: the groups answered, 1000 by default, at most 10,000.

Loom reads the source once, stores every row as a handle and reduces the handle, so the
answer has `rows` of groups with `columns` named as above, `rows_total` (or
`rows_total_at_least`) counting the rows read, and `handle`, which pages them and reduces
again. A call with `reduce` sends no `max_rows`, `fields` or `estimate_only`. A plan whose
names are not columns of the operation, or that asks a function its column's type does
not serve, answers `param_invalid` before anything is sent, with `param` the field at
fault (such as `reduce.group_by` or `reduce.aggregates[0].fn`) and `schema.columns` the
columns to use: the reduced answer's own for an `order` item.

A reduction of a stored handle sends `handle` and `reduce`, and may send `format`. It
reads Loom's copy, never the source, and answers one call with `id: reduce`, its
operation's address and the handle it read. A handle answers to its caller alone, as a
page read does: an unknown or another caller's handle answers `handle_not_found`, and an
expired one 422 `handle_expired`.

The answer's `receipt` has `op: handle:<id>`, the plan with its defaults as `params`, and
`rows`, the groups; its `digest` is computed over the groups as any receipt is. More
groups than `limit` answer `truncated` with `cut.reason: limit`, and while `limit` is
below 10,000 a `cut.next` that asks for them all, in the same `format`. Groups larger
than the reply answer a preview, and `cut.next` pages a handle of the groups, which a
reduction of a stored handle keeps no longer than that handle. Expired, that handle's
`next` is the call that read the input, sending this plan; it has none when the input is
a stored handle whose own call sent `reduce`, which may hold groups already. When there
are also more groups than `limit`, that handle's pages answer `rows_total_at_least`, and a
reduction of the answer's `handle` with the receipt's `params` and a larger `limit` asks
for more. A call that read no row answers the reduction of nothing, with no handle: no
rows when it groups, or one row whose counts are 0 and whose other aggregates are `null`.
Its receipt names the operation's address as `op`, and its `params` are
`{"params": <the call's parameters as bound>, "reduce": <the plan with its defaults>}`,
whose digest is `params_digest`, so two calls with different parameters that read nothing
have different receipts. A reduction that runs past the request's deadline or past
`live_result_max_bytes` of groups answers `cut_off` with `reason` `deadline` or `bytes`,
and a reduction of a stored handle whose groups the server cannot hold beside its other
live rows answers `skipped: budget`. When Loom cannot store the call's rows, while the
fleet is still upgrading or past the organization's handle bytes, the call answers
`unavailable` with `reason: budget` and `retry_after_s`, and is not reduced. Each
reduction writes a `live.reduce` audit row per namespace: the handle, the operation, the
plan's digest, the receipt's digest and the rows read and answered, never a value. A
handle stored across namespaces leaves only the handle, the operation and the plan's
digest in each.

## Formats

`format` writes the same rows three ways; `columns` names their columns in each:

- `objects`, one object per row, keyed by column;
- `table`, one array per row in the order of `columns`, without the columns whose value
  every row shares. Those are in `constants`, by name; put back at their places in
  `columns`, they rebuild each row. A table of one row has no `constants`;
- `csv`, one text: a header line of the column names, then one line per row. A string
  is written as is, `null` as an empty field, and any other value as its JSON. A field
  holding a comma, a quote or a line break is quoted, its quotes doubled.

A preview, a page and a handle are the same rows in any format, and `table` usually
needs fewer characters than `objects`, so more rows fit a reply.

## Receipts

`receipt` identifies a call's full result, however many of its rows the reply carries:
`op`, the operation address, `params`, the parameters as bound (relative times resolved),
`params_digest`, their digest (an ad hoc call's, which binds none, is its
`statement_digest`), `rows`, the rows read, and `digest`. `digest` is the sha256
hex of the JSON array `[op, params_digest, columns, rows_sha256]`, where `columns` is the
list of `[name, type]` pairs and `rows_sha256` the sha256 hex of each row, as the JSON
array of its values in column order followed by a newline, in order. JSON here is
Python's `json.dumps` with its defaults: the separators `", "` and `": "`, and every
non-ASCII character escaped as `\uXXXX`. Anyone holding every row of an `objects` or
`table` reply and the pages of its handle, a table's constants put back, recomputes it,
so a chart or a citation that names the digest shows rows that were not altered. A
`csv` reply carries the same digest, but its rows cannot recompute it: csv writes `null`
and `""` alike, and a number as its text. To check a digest from a `csv` call, page its
handle as `objects`.

## Ad hoc SQL

Where ad hoc SQL is on, a call may send one statement in place of an operation: `source`
names the live source as `<namespace>/<live source>`, and `sql` holds the statement.

```bash
loom call live.query --data '{
  "calls": [
    {"source": "analytics/events",
     "sql": "SELECT service, count() AS n FROM analytics.events WHERE day = today() GROUP BY service"}
  ]
}'
```

A statement runs only while two switches are on: the deployment's `live_sql_enabled`, off
by default, and the live source's own `ad_hoc_sql`, which a namespace admin turns on
([owner guide](../guides/live-clickhouse-registration.md#ad-hoc-sql)). The source's switch
holds the role of the admin who turned it on. With `live_sql_approval_role` set to
`org_admin`, only an org admin may turn it on, and a switch a namespace admin turned on
stops serving. While either switch is off, a call reads `refused: sql_disabled`. An ad hoc
call takes no `params`, `fields` or `reduce`.

The guard reads the statement's text first. Strings, quoted names, heredocs and comments
are read as ClickHouse reads them, so a `;` or a keyword inside one is not the statement's
own. A quoted name may hold no backslash and no line break, and a `$` outside a string,
quoted name or comment must open a heredoc. Outside them the text is ASCII: a letter or a
space outside ASCII, such as a no-break space, is refused as `syntax`. The text must be
one statement, with no second one after a `;` or a `PARALLEL WITH` (one trailing `;` is
allowed), that starts with one of these forms:

- `SELECT`, or `WITH` followed by a query;
- `DESCRIBE [TABLE] <table>`, `SHOW COLUMNS FROM <table>` or
  `SHOW CREATE [TABLE|VIEW] <table>`, naming one of the source's tables. ClickHouse reads
  `SHOW CREATE user`, `quota`, `roles` and the like as an access entity's definition, so a
  table spelled as one takes `SHOW CREATE TABLE`;
- `SHOW TABLES [FROM <db>]` or `SHOW DATABASES`;
- `EXPLAIN ESTIMATE` of a query.

The text may hold no `SETTINGS` clause, no `FORMAT` clause at its end and no `{name:Type}`
parameter. It may not read a table function, and it may not call a function that reaches a
table, a dictionary, a setting or a file by name, such as `dictGet`, `joinGet`,
`getSetting` or `getSettingOrDefault`, or one that answers the source's login, host or
port, which `live.source.list` shows to admins only: `currentUser`, `authenticatedUser`,
`hostName`, `FQDN`, `displayName`, `tcpPort`, `getServerPort` and their other names.

A subquery may stand only right after the `FROM` or a `JOIN` of a query as a table, as the
whole set of an `IN`, as a set operation's operand, or as a common table expression's body
in the `WITH` list (`WITH name AS (…)`); in brackets of its own there, only as a set
operation's first operand. The source runs any other subquery while it plans the
statement, so one would read a table before Loom has read the plan: a scalar subquery,
including one beside other values in an `IN` set (`IN ((SELECT …), 0)`) or in `WITH FILL`
or `INTERPOLATE`, an `EXISTS`, and a comparison with `ANY` or `ALL`. ClickHouse reads a
keyword as a name after `AS`, in a dotted name and where a value starts, so
`SELECT 1 AS from, (SELECT …)` holds a scalar, `in((SELECT …))` calls a function and
`substring(1 + select FROM (SELECT …))` reads a column named `select`: a subquery after a
comma of a `FROM` list (write `CROSS JOIN (SELECT …)` instead), one filling brackets of
its own (`IN ((SELECT …))`) and one after a `FROM` in a call's brackets are refused too.
An `EXPLAIN` in brackets (`(EXPLAIN …)`) is refused wherever it stands: the source runs it
while it plans, as a table too. A statement that breaks one of these rules sends nothing.

A query then goes to the source as `EXPLAIN QUERY TREE`, its `guard` statement, and Loom
reads the plan as it arrives, stopping at the first line that breaks a rule:

- every table the plan reads must be one of the source's `objects`; a query with no
  `FROM` reads `system.one`, which is allowed;
- a table with a required filter must be filtered on its column in the `WHERE`,
  `PREWHERE` or join condition of the query that reads it. A filter on an outer query over
  a subquery does not count, and one inside a common table expression counts for the
  table it reads;
- `EXPLAIN ESTIMATE` is answered only over tables in `attested_objects`.

A `SELECT` or `WITH` query is then estimated as an operation's statement is
([estimates](#estimates-and-ceilings)), against the live source's `estimate_max_rows`, and
runs only after that, as its `run` statement, killed at its deadline as an operation's
is. A `DESCRIBE` or `SHOW` form has no plan and runs as written. A call with
`estimate_only` answers a query's estimate once its plan passed; a `DESCRIBE`, `SHOW` or
`EXPLAIN ESTIMATE` form has no estimate, so it answers `estimable: false` and sends
nothing.

On a Postgres source the guard reads the text as Postgres reads it, and the statement
must start with `SELECT`, `WITH`, `VALUES` or `TABLE` and name nothing that shows or ends
the sessions of the source's role or runs a query written in a string. It runs as written
in a read-only transaction, with no plan statement and no estimate
([Postgres ad hoc SQL](../guides/live-postgres-registration.md#ad-hoc-sql)).

The guard is defence in depth. The database user stays the boundary: its grants decide
what a statement may read, and its pinned limits what it may cost.

An answered ad hoc call reads as an operation's does, with `generated: true`, `op` holding
the source's address, and `statement_digest`, the digest of the statement with its
whitespace collapsed, in place of `operation_digest`. Its `receipt` names the source's
address as `op`, with no `params` and the statement's digest as `params_digest`, so two
statements that answer the same rows have different receipts. Its handle stores no
statement, so an expired one names no call that makes it again. A column name the result
repeats takes a `_<n>` suffix no other column has, so `SELECT n, n` answers `n` and
`n_2`. Loom never logs or stores the statement's text. Every other answer to an ad hoc
call carries `generated` and `statement_digest` as well, a refusal given before anything
is sent included; only `not_found` and `reach_unverified` read as an operation call's.

A refused statement reads `refused: sql_refused`, and its `rewrite` holds:

- `rule`, the rule it broke, and `text`, a sentence that says how to fix it;
- `operations`, up to three of the source's operations you can call, those that read the
  tables the statement names first, each with an example call that runs as it is sent;
- `proven_queries`, on a ClickHouse source up to three of its
  [proven queries](#proven-queries) over the tables the statement names, and on any
  other source none;
- `excerpt`, the schema of up to two tables, those the statement names first: the first
  sentence of the table's comment and up to 40 columns with their types and comments.

The rewrite holds at most 4,000 characters: the excerpt lists fewer columns first, then
leaves out its second table, then its first. Past that a proven query is left out, from
the last, and the excerpt tried whole again, and only then an operation.

| `rule`                | The statement                                                           |
| --------------------- | ----------------------------------------------------------------------- |
| `multiple_statements` | holds more than one statement.                                          |
| `leading_keyword`     | starts with a form the guard does not run.                              |
| `pg_leading_keyword`  | on a Postgres source, starts with a form other than a query.            |
| `show_target`         | is a `DESCRIBE` or `SHOW` form that does not end with one table name.   |
| `settings_clause`     | holds the word `SETTINGS`; quote a column of that name.                 |
| `format_clause`       | holds a `FORMAT` clause.                                                |
| `parameter`           | holds a `{name:Type}` parameter.                                        |
| `syntax`              | could not be read; `text` names the character.                          |
| `table_function`      | reads a table function, a parameterized view among them.                |
| `by_name_lookup`      | calls a function that reaches a table, dictionary or setting by name.   |
| `connection_detail`   | calls a function that answers the source's login, host or port.         |
| `subquery`            | holds a subquery the source runs while it plans the statement.          |
| `pg_refused_name`     | on a Postgres source, shows or ends sessions, or runs SQL in a string.  |
| `table_not_allowed`   | reads a table that is not one of the source's `objects`.                |
| `table_not_attested`  | asks `EXPLAIN ESTIMATE` over a table that is not in `attested_objects`. |
| `required_filter`     | reads a table without its required filter.                              |
| `unparsed`            | has a plan Loom could not read, or one the source could not plan.       |
| `too_complex`         | has a plan too large to check.                                          |
| `unknown_identifier`  | names a column, table or function the source does not know.             |
| `access_denied`       | reads what the source's database user may not read.                     |

## Proven queries

When an assistant answer cites an ad hoc statement that ran on a ClickHouse source and
answered `ok` or `partial`, by the call's `[live:<12 hex>]` marker, Loom keeps the
statement as a proven query. The record is a shared memory row of the live source's
namespace: `memory_type` `proven_query`, agent, user and session `-`, class `derived`,
written after the answer as its asker. Its value holds:

- `statement`, with each literal replaced by a typed parameter `{pN:Type}` (`String`,
  `Int64`, `UInt64` or `Float64`), and `params`, each parameter's name and type;
- `example`, the value each parameter held when the statement ran;
- `statement_digest` and `shape`, the digests of the statement and of its shape with the
  literals left out;
- `tables`, the source's tables it reads, and `columns`, the result's names and types;
- `registration` and `source_id`, the live source it ran on, `as_of`, when it ran, and
  `run`, 12 hex of the answer's run, which never holds the run's id.

An answer is offered ad hoc SQL only beside the approved operations it may run: its system
block lists those operations, and a call names a live source as their addresses do. A set
whose live sources have no operation the answer may run offers no `live.query`, so an
answer over it keeps no proven query, whatever ad hoc SQL its sources run
([assistant](../architecture/assistant.md#live-operations)).

A literal that shapes the statement stays as written: the count of a `LIMIT`, `OFFSET`,
`TOP` or `SAMPLE`, a tuple index, a positional `ORDER BY` or `GROUP BY` item, a type's
argument and a number written with a leading zero. Only a `SELECT` or `WITH` query is
kept, and not one with more than 256 literals or with a value no parameter type carries.
The key is `proven_query:<live source>:<12 hex of the shape>:<12 hex of the run>`, so an
answer keeps one record per statement shape of each source. The tags `live-source:<name>`
and `live-table:<db.table>` name the source and its tables, 16 tags at most.

Every reader of the namespace recalls a record, so it is kept only for an asker who holds
`writer` on the namespace, and only when the label `memory.set` gives that asker's write
in the same request names nothing: a label that names a person or a namespace not every
reader of the namespace reaches would store the record in the namespace's derived shadow,
a person's under their handle, where no refusal offers it. An answer keeps one only when
it read nothing beyond what the namespace's readers read: one namespace and no mirror, no
audience narrower than the asker's, no result that holds another namespace's text, and no
stored content but its live results, each read as its live source's registration by every
reader of the namespace. An answer that also read memories, documents or code keeps none,
since such a read may serve a row of one user or one audience, whose values a statement's
literals could repeat. So does an answer with a live result read as one person (a source
or operation whose credential mode is `connected` or `obo`), from an operation with an
`audience` of its own, or from a source or operation that is gone by the time the record
is written. The literals can still come from the question and the earlier messages the
caller sent. None is kept until every live process runs the migration that indexes the
records' writers for erasure. The server alone writes the record's `source_trace`,
`live.proven:<12 hex of the run>`.

A statement refused as `sql_refused` on a ClickHouse source then offers, in its rewrite's
`proven_queries`, up to three of the source's proven queries over the tables it names: one
per shape, the most tables in common first, then the most recently written. Each holds
`statement`, `params`, `example`, `tables`, `as_of` and `memory_key`, and the request's
read receipts name each record offered, at its version. A record written for a live source
of the same name that was removed since is not offered, nor is one the reader's labels
hide, or one stored in the namespace's derived shadow
([labels](../architecture/labels.md)). The namespace's readers read the records as any
memory row: `memory.list` with `memory_type: "proven_query"`, `memory.get` and search. A
record classed `high` is never offered. A record leaves by `memory.delete`, by retention,
or by the erasure of the person who wrote it, which removes every record no other writer
wrote a version of ([the saga](memory/retention-and-erasure.md#the-saga)).

## Proposed operations

A statement shape that people keep running on a live source can become a named operation.
Once an hour a pass of the `live_promotion` worker reads the next 500 ready live sources
after the one the last pass stopped at, and starts over after the last source. For each
ClickHouse source among them it counts the proven queries of the last
`live_promotion_window_days`, by shape. A shape kept at least `live_promotion_min_runs`
times by at least `live_promotion_min_principals` distinct people becomes one draft in the
review queue: kind `live_operation`, the source's name, and the operation it proposes,
`proven_<12 hex of the shape>`. The operation holds the record's parameterised statement,
each parameter required, its result columns, the tag `origin:proven-query` and a title
over the tables it reads. The draft holds none of the record's values and no writer's
name, only how many runs and people it counted. No model writes any of it.

A shape gets one draft, whatever its later runs, and none while its operation is in the
source's approved spec. A shape whose statement no spec takes is not proposed: it is
recorded once as a rejected candidate that holds no value, with the reason, counts
`unproposable` in `loom.live.proven` once, and is not counted again. A shape is counted
only while one of its records in the window may be copied into a spec, one not classed
`high` and with no label of its own, since an approval takes its golden parameters from
such a record. Only records still present count: a deleted or erased record stops counting
at once, and so does a record of a removed source of the same name. A worker pass proposes
nothing until every live process runs the migration that indexes the records' writers for
erasure.

Only the namespace's admins see a draft or decide it. They review it in Review queue →
Definitions, under **Proposed operations**, or list it with `loom definitions list`
(`loom learnings list --source-kind live_operation` lists it too). The namespace's
worklist counts the drafts that wait under the kind `live_operation`, for its admins,
each named by its live source and operation. A pending draft is listed with the golden
parameters its approval adds, in `proposed_value.golden_params`: the values of the
shape's newest record the admin can read that a spec may hold, one on the source as
registered now, not classed `high` and with no label of its own, since a spec carries
none. The list's read receipts name that record. Its `content_sha256` is the hash of the
draft with those values. Approving it (`learnings.review` with `decision: "promote"` and
that hash as `approved_sha256`, or
`loom learnings accept <id> --namespace <ns> --sha256 <hash> --apply`) adds the operation
to the source's active spec, unchanged otherwise, with those golden parameters, and
approves the new spec as an approval on the Live tab does: its golden check runs, up to
60 s. The spec's set and approval each write the audit row of `live.source.set_spec`
and `live.source.approve`, and a withdrawal (below) a `live.source.spec_withdrawn` row,
with the admin as the actor. The operation is then called by its address like any other,
by every reader of the namespace. The Python and TypeScript SDKs wait 120 s for
`learnings.review`.

An approval leaves the draft pending when it cannot finish:

- the source is gone, has no approved spec, or holds a pending spec of another digest:
  approve or replace that spec on the Live tab first; a draft whose source is gone is
  listed with no hash and no `golden_params`;
- no record of the shape that the admin can read remains to take golden parameters from;
  the draft is then listed with no hash and no `golden_params`, and the draft's own
  pending spec is withdrawn, keeping none of the values;
- an erasure of the person who wrote the record the golden parameters come from is
  running, a retryable refusal, also when it begins while the approval sets the spec:
  the draft's own pending spec is then withdrawn, keeping none of the values. Once the
  erasure has removed their records, the list shows another record's values and hash;
- `approved_sha256` is missing or is not the listed hash, as when a newer record changed
  the golden parameters since the list: a 409 `PRECONDITION_FAILED`, and listing the
  draft again shows the new values and hash;
- the golden check or the spec's checks refuse it;
- another admin is approving or rejecting the same draft, a retryable refusal.

An approval that stopped after its spec was set approves that same pending spec when
sent again. When a newer record changed its golden parameters, it withdraws that spec,
keeping none of the older values, and sets the spec again. One sent after the operation
is active marks the draft promoted with no new write. To rename the operation's
parameters or change its title or description, approve the draft, then set an edited
spec on the Live tab. Rejecting the draft withdraws the spec an approval of it left
pending, keeping none of the values, and leaves the source's approved spec as it is.

| Setting                         | Default | Meaning                                                                  |
| ------------------------------- | ------- | ------------------------------------------------------------------------ |
| `live_promotion_enabled`        | true    | Runs the worker. Off, no shape is proposed; drafts can still be decided. |
| `live_promotion_min_runs`       | 10      | Runs of one shape before it is proposed, 1 to 1,000,000.                 |
| `live_promotion_min_principals` | 3       | Distinct people among those runs, 1 to 100,000.                          |
| `live_promotion_window_days`    | 14      | Days of proven queries the worker counts, 1 to 365.                      |

## PromQL sources

A live source of engine `promql` is a Prometheus-compatible query API
([guide](../guides/live-promql-registration.md)). Its operations are query templates of
kind `range` or `instant`; a call sends `start`, `end` and `step` to a range operation:

```bash
loom live query team/metrics/request_rate service=api start=now-1h end=now step=60s
```

Before any request Loom adds the source's enforced label matchers to every selector of
the query and checks the step, the points per series (`estimate.points`) and every range
against the source's caps: a call past one reads `refused` with the fix in `text`, and
`estimate_only` answers the points with nothing sent. Each row is one series: a range
query answers `metric` and `values`, an instant one `metric`, `ts` and `value`. A
returned series an enforced matcher contradicts is withheld: it is not returned, and
`rows_total` does not count it. A call cut at `max_series` names in `rows_total` every
series that passed the matchers, while its handle holds only the series kept, so the
handle's `rows_total` and a page's `cut.remaining` count those alone. Where ad hoc text
is on, a call may send `source` and `promql` in place of an operation, with the same
checks.

## Mapped operations

A mapped live source runs operations that the source worker sends to an upstream from a
live profile the operator mounted: each one HTTP request or one tool call, with the source
worker holding every upstream credential
([run mapped live operations](../guides/live-mapped-operations.md)). Each operation names
its own credential mode: `service` and `none` operations read for every caller the
namespace admits, while `connected` and `obo` operations read with the calling person's
own account. A `connected` operation runs only in that person's own sign-in session or
under their personal agent token that carries `live_accounts`, and reads `skipped: owner`
for any other request that carries a person, such as a bot reading for them. An `obo`
operation also runs for a bot holding the person's delegation, and under their personal
agent token with that token as the bot. Either reads `skipped: identity` for a request
with no person behind it or no consent, and for a person with no account. A call draws on
the source's upstream budget before it is sent, so an upstream's 429 reads `rate_limited`
with `retry_after_s` and the calls inside the pause are not sent. An operation whose tool
or endpoint changed reads `refused: mapping_changed` until it is approved again. A mapped
`search` operation joins a search's live legs as any [search operation](#search-operations)
does, its hits read from the columns its `item` roles name. A mapped operation is not
estimated: a call with `estimate_only` answers `estimable` false and sends nothing.

## What the source sees

Every statement Loom sends to a source carries, in the source's `system.query_log`:

- a query id, `loom_<request id>_<nonce>_<call position>_<attempt>_<part>`, where the
  nonce is 8 hex drawn for each attempt, so a retried or repeated request id never reuses
  a query id, and `part` is `estimate`, `run` or `kill`, or `guard` for an ad hoc
  statement's plan. A statement of Loom's own work reads `svc` as its request id, and a
  checklist statement reads `loom_check_<32 hex>_<part>`;
- a `log_comment`, `{"loom_request": "<request id>", "op": "<address>", "principal": "<tag>"}`,
  where an ad hoc statement's address is `<namespace>/<live source>/adhoc`;
- a `quota_key`, the same tag: a keyed hash of the caller's principal set, so a quota on
  the source can count callers apart without learning who they are;
- the parameter values, as the source's log keeps any statement's parameters.

## Limits

| Setting                         | Default | Bounds                                                                           |
| ------------------------------- | ------- | -------------------------------------------------------------------------------- |
| `live_query_max_calls`          | 16      | Calls in one request; more answers 422 with `reason` `limit_exceeded`.           |
| `live_query_deadline_s`         | 30      | The wait of a request that sends no `deadline_ms`.                               |
| `live_query_deadline_max_s`     | 120     | The longest wait; a longer `deadline_ms` is lowered and named in `applied`.      |
| `live_result_max_bytes`         | 64 MiB  | Row JSON one call reads; reading stops there with `cut_off: bytes`.              |
| `live_handle_ttl_s`             | 900     | The life of a handle; a longer `handle_ttl_s` is lowered and named in `applied`. |
| `live_handle_max_bytes_per_org` | 1 GiB   | Unexpired handle bytes of one organization; past it a cut call gets no `next`.   |
| `live_sql_enabled`              | off     | Whether any live source may run ad hoc SQL.                                      |
| `live_sql_approval_role`        | `admin` | Who may turn on a live source's ad hoc SQL: `admin` or `org_admin`.              |
| `live_value_index_max_values`   | 1000    | Distinct values of one chosen column a schema card lists; 0 lists none.          |
| `source_probe_interval_seconds` | 300     | Seconds between two [probes](#probes) of one operation, 60 to 86,400.            |

The Python and TypeScript SDKs wait 130 s for this op; a deadline above 125 s needs a
longer client timeout.

Each server process runs a share of `live_legs_in_flight_per_org` calls of one org at
once, and at most a live source's `limits.max_in_flight` calls on it. A call over either
waits for a slot until its deadline, then reads `skipped: budget`. Each process also holds
at most a 32nd of its memory share of live rows across its requests (at least 8 MiB, at
most 128 MiB), a row still being read included. A call that finds it full before its first
row reads `skipped: budget`, and one that finds it full later reads `cut_off: bytes` with
the rows it kept.

## From the command line

`loom live query` sends one call, named by its address, with its parameters as `name=text`,
or `name:=json` for a value of another JSON type:

```bash
loom live query analytics/events/errors_by_service start=now-1h service=checkout
loom live query analytics/events/errors_by_service start=now-1d limit:=100 --estimate-only
```

It sends one request, whose answer carries the call's estimate beside its rows: the command
prints the estimate when the source estimates or withheld the counts, then the rows under
their column names, one row a line. `--estimate-only` asks for the estimate alone, prints
only it and reads no rows, `--max-rows` sends the call's `max_rows`, and `--max-age-s`
sends `max_age_s`. A call that answers no rows prints its `status`, its `reason` and the
`rewrite` (its `text`, else the whole rewrite as JSON) on standard error, and the command
exits 1. Where the rewrite suggests operations, as for an address that names none, each
one's example call follows as a `try:` line holding the `loom live query` command that
runs it, with the run's `--org`, `--server` and `--profile`: a parameter is written
`name=text`, or `name:=json` for any other value and for a text that starts with `@` or
holds a character a terminal shows escaped, so the command sends what the example holds.
Each proven query a refused statement offers follows the `try:` lines, as
`  proven query (as of <time>):`, its statement a line at a time and its `example`'s
values. The command sends no `reply_chars`, so each call answers whole and stores no
handle. A call whose reading stopped short, at `max_rows` or `live_result_max_bytes`,
prints its rows, then on standard error how many it read, the least there are in all and
why.

`--calls-json <path>` (`-` reads standard input) sends a JSON array of calls as written,
any call field such as `max_rows` or `format` included, in one request, and prints each
call's answer under its `id`: a `table` call's rows with its `constants` put back, a `csv`
call's text as it came. A call sets its own `estimate_only` and `max_rows`, so
`--estimate-only` and `--max-rows` do not go with `--calls-json` and exit 2. It exits 1
when any call answers no rows. `--json` prints the answer.

## Every surface answers alike

`live.query` answers the same on every surface: MCP `loom_query`, `POST /v1/live.query`,
`agent.live.query` and `agent.call("live.query", ...)` in the Python SDK, the `live.query`
calls of the TypeScript, Go, Rust and Ruby SDKs, and `loom live query` and
`loom call live.query`. Every surface returns the same rows, the same receipt digest and,
for a refused call, the same `reason` and `rewrite`. A reader
of another namespace or another org reads no operation on any of them: its call answers
as one whose address names nothing. Against a server that does not serve the op,
`agent.live.query` raises the SDK's `NotFound` (status 404), and `loom live query` says the
server does not support the op and exits 1, with nothing read.

Registering operations never changes the tool listing; agents find operations through
search. Registering a live source or approving its operations changes neither the MCP
`initialize` answer nor the `tools/list` of any toolset on any schema profile: an
operation is a catalogue hit of `loom_search`, whose `next` runs it on `loom_query`,
never a tool of its own.

A fresh read of a stored document answers alike too. `loom_fetch` with `fresh` on a
`context` connection, `knowledge.get` with `fresh` over HTTP and
`agent.knowledge.get(uri, fresh=True)` read the document from its source at the time of
the call and answer the same `fresh` state, `changed` flag, status, revision and title,
before and after the document changes at its source. Over MCP, a copied document's
revision and title are fenced as its other copied text is
([reading a document from its source now](knowledge.md#reading-a-document-from-its-source-now)).

## Where to use it

- `live.query` ([reference](../reference/operations/live.md#livequery)): call approved
  live operations with `loom live query` or `loom call live.query`, with
  `agent.live.query` in the Python SDK, or over MCP as `loom_query` on a `context`
  connection (`?toolset=context`, `core+context` or `coding+context`) and through
  `loom_op` elsewhere. The same call runs an approved composite read:
  `loom live query <namespace>/composite/<name> <param>=<text>`.
- `learnings.review` ([reference](../reference/operations/learnings.md#learningsreview)):
  approve or reject a [proposed operation](#proposed-operations) in Review queue →
  Definitions, with `loom learnings accept` or `reject`, or with
  `loom call learnings.review`; `loom definitions list` lists the drafts.
