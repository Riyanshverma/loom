# Live broker

A live leg is one read of a registered upstream at request time, such as a connected
source's native search ([live-source search](live-source-search.md)). Every leg runs
through one broker, `server/live/app/broker.py`, which gives it a deadline, a breaker, a
share of its org's and its registration's legs in flight, its credential's upstream
budget, a span and one audit row; it answers repeated calls from a cache, shares one
upstream call among identical legs and runs a leg once more after a transient failure. A
leg's failure is its own result: the broker raises nothing to its caller but the caller's
own cancellation.

## A run

`broker.run(legs, deadline, reach)` takes the legs of one request, the request's
monotonic deadline and the caller's reach:

1. **Classify.** Every leg is checked before any starts, all checks at once: the caller
   reads the registration's namespace, and the operation's audience when it names one
   (`not_found` otherwise); the reach could be read (`unavailable: reach_unverified`
   otherwise); a leg that reads a person's account runs only for whom its credential
   mode allows (`skipped: owner` or `skipped: identity` otherwise,
   [below](#whom-a-leg-runs-as)); the registration's environment tier matches the
   deployment's or an override covers the pair (`unavailable: tier_mismatch` otherwise,
   [environment tiers](security.md#environment-tiers)), asked before its check's age,
   which a held registration's checks stop renewing; the registration serves
   (`unavailable: registration_refused` otherwise, [below](#checks-and-their-age)). A
   registration of another org reads `not_found`.
2. **Start together.** The admitted legs are started in one event-loop turn.
3. **Read the cache.** A leg whose operation has a cache time answers from this
   process's cache when the same call, by the same principal set, was read within the
   leg's serve bound ([cache](#cache)). Identical legs that miss share one upstream call
   ([shared calls](#shared-calls)).
4. **Take a slot.** Each leg takes a slot of its org's share and of its registration's
   `max_in_flight` in this process ([in-flight shares](#in-flight-shares)). A leg over
   either waits in arrival order and reads `skipped: budget` once less than
   `live_leg_min_ms` (200 ms) would be left. The wait is a wait on the org's other
   upstream calls, so the request's latency budget leaves it out, as it does the calls
   themselves. Up to `ORG_FLOOR` (4) legs of one request never wait for each other; past
   the process's share, its further legs wait for its own slots.
5. **Ask the breaker.** The registration's breaker in this process refuses a leg while
   open: `unavailable: breaker_open`, with the cooldown left as `retry_after_s`.
6. **Run.** A leg with less than `live_leg_min_ms` left is not started
   (`cut_off: deadline`). Otherwise its runner runs inside a span, under its deadline and
   inside its credential's [upstream budget](#upstream-budget), and runs once more after
   a transient failure ([retry](#retry)).
7. **Judge.** One rule (`outcomes.breaker_verdict`) judges every final outcome, returned
   or raised, for the breaker.
8. **Record.** The results, in the order of the legs, join the request's record of live
   legs (`broker.request_legs()`), each leaves one audit row, and each counts once in the
   metrics unless it ran under [private work](#private-work) or is Loom's own.

`broker.run_service_legs(legs, deadline)` runs Loom's own legs, under no caller: every
namespace is admitted, the context's principal is `service`, the rows are
`live.service_run`, and the results stay out of the request's record and out of
`loom.live.legs` and `loom.live.leg_duration`, so a probe's failure never weighs in the
callers' shares the leg alerts read.
`broker.run_service(org, namespace, source, operation, params, deadline)` runs one approved
operation by name through it, always from the source; parameters its declaration refuses
read `refused` and send nothing.

## Deadlines

The run keeps 50 ms after its last leg for the audit insert and the caller's assembly:
every leg is cut at `cut = deadline − 50 ms`. A leg's runner gets two instants in its
`LegContext`:

- `deadline`: where it stops its upstream call, the earlier of the cut and
  `now + max_execution_s` of the registration;
- `request_deadline`: the broker's own cut of the runner.

They are equal except for a ClickHouse leg, whose runner stops its statement
`CANCEL_WAIT_S` (2 s) before the cut, or half the time left when less, so the statement's
cancel is sent and confirmed before the broker cuts the runner. A runner that ignores its
`deadline` is cut at `request_deadline`, never earlier, and reads `cut_off: deadline`.
At the cut a leg still running gets 100 ms to end by its own deadline, which records its
failure in the breaker; one that does not is cancelled without a wait. A caller's own
cancellation cancels every leg, writes each leg's row, and is re-raised, but a call later
legs share runs on to its own deadline ([shared calls](#shared-calls)).

A ClickHouse statement still running at its `deadline` is killed
(`KILL QUERY WHERE query_id = … SYNC`) while its response is still open, and the response
is closed only after: closed first, a statement that stopped on the close would leave
nothing to kill, and the kill's answer would prove nothing. The kill goes to the leg's
pinned host, then, unless that answer lists the statement, to every replica host at once,
since the connection may have reached any of them; each is bounded by `request_deadline`,
and a host whose pin is refused gets none.
A kill draws nothing from the budget. `cancel_confirmed` in the leg's stats is true when a
kill's answer listed the statement or the target ended it at its own time limit. A runner
the broker cuts at `request_deadline` closes its response at once and leaves the kill
running, whose answer then reaches only `loom.live.cancel_total`. A leg whose estimate or
budget draw reaches its `deadline` reads `cut_off: deadline` without sending its
statement, so nothing is killed.

## In-flight shares

`live_legs_in_flight_per_org` (32) caps one org's live legs across the deployment. Each
process takes its share, the cap divided by the processes the rate limits count
(replicas × web workers), never below the lower of the cap and `ORG_FLOOR` (4), so a
request can still run 4 legs at once when the processes outnumber the cap. A request's legs
past its process's share wait for its own first ones: at the default cap of 32, a search
of `knowledge_live_search_max_sources` (16) connected sources and as many live sources'
search operations, 32 legs, runs at most 32 ÷ processes of them at once, and 4 from 8
processes on. The deployment then runs at most the larger of the cap and
`min(cap, 4) × processes` legs of one org at once; raise the cap with the process count for
a full fan-out on every process.

A registration's `max_in_flight` (4 unless it declares another) caps its legs in each
process, and is never divided among processes: a deployment of N processes runs up to N ×
`max_in_flight` legs of one registration at once, and the registration's upstream budget,
which every process shares, bounds the calls they send. A leg waits while either its org
or its registration is full; a waiter of a full org or registration never holds back one
of another.

The shares are counted per process, with no coordination between processes: a slot is
taken and freed on one event loop.

## Upstream budget

Every upstream call a leg's runner sends draws on its credential's
[upstream budget](upstream-budgets.md) first. The broker opens the budget's scope around
the leg's attempts (`budget_scope`): the `live` class, the caller's principal set as the
principal (`service` for Loom's own legs), the leg's deadline as the scope's, and 5
seconds at most of waiting out one refusal. A source's native search draws on the budget
its sync turns draw on, its account connection's or its own (`source_draw.key_parts`), at
the rate its admin declared (`Leg.declared`, from `source_draw.declared_of`); any other
leg draws on its registration's id as the credential and its engine as the upstream
(`budget_prefix`). The renewal of a search's hits opens the same scope.

- A budget that refuses past the wait reads `rate_limited`, and nothing is sent. So does
  an upstream's own rate limit, which its client reports to the budget, pausing it for
  every process. `retry_after_s` holds the whole seconds until the budget lets its next
  call out.
- A budget store that does not answer reads `unavailable`, and nothing is sent: a call
  nobody accounts for fails closed.
- The breaker records neither: they say nothing of the upstream's health.

A ClickHouse leg of a `query` or `search` operation draws twice, once for its estimate
and once for its statement; a refused second draw answers `rate_limited` with the
estimate already taken, and counts one upstream call.

## Cache

Each process keeps the results of operation legs (`op`, `sql`, `promql`) whose operation
sets a cache time (`cache_ttl_s`), in the bounded cache `live.results`. A result is kept
under the call and its reader: the org, the registration's id, credential generation and
active spec, the operation, the digest of its parameters, the columns and row bound asked
for, and the caller's principal set. A rotation or a new spec misses, a narrower result
never answers a wider call, and a result read for one principal set never answers
another. Search legs, which their hits' renewal keeps current, Loom's own legs and a call
for its estimate alone (`estimate_only`), which reads no rows, are not cached.

A kept result answers a leg while its age, counted from before the call it came from, is
under the leg's serve bound, the lowest of:

- the operation's `cache_ttl_s`;
- the registration's `permission_lag_s` (60 s unless it declares another), so a cached
  answer outlives an access the upstream withdrew by no more than the registration
  allows; 0 caches nothing, and each identical read calls the source itself;
- `live_cache_ttl_max_s` (300 s; 0 caches nothing, and each identical read calls the
  source itself).

The cache holds at most `live_cache_max_entries` (10,000) results and a weight bound of an
eighth of the process's memory share, at least 32 MiB and at most 256 MiB, each result
weighed at 8 bytes per byte of row JSON. The share is the container's memory limit over its
web processes, or half of it on chDB, whose engine shares the process; with no limit to
read, the bound is 256 MiB. The least recently used result leaves first. Only a `searched`
result is kept, only when four of it fit that bound (8 MiB of row JSON at 256 MiB, 1 MiB at
32 MiB), so one result never empties the cache, and only for what is left of its serve
bound when it lands: a call slower than the bound keeps nothing. A leg answered from the
cache takes no slot, asks no breaker, draws nothing, reads `from_cache: true` in its audit
row and counts no upstream call.

A cached answer, and one [shared](#shared-calls) with an identical leg, leaves the same
`live_op` and `live_item` [read receipts](read-receipts.md#live-legs) as the leg whose call
read the upstream, though what they stand for may be up to the leg's serve bound old: the
receipts name the call an answer served, not when the upstream answered it.

## Result bytes

Each process holds at most a 32nd of its memory share of live rows across its requests
(`result_bytes_per_process`), at least 8 MiB and at most 128 MiB of row JSON (about eight
times that in Python objects); with no limit to read, 128 MiB. A run holds its rows' bytes
under a lease, reserved 1 MiB at a time as an engine reads them, and gives them all back
when it returns: `run`, `run_service_legs` and `run_service` open one when none is open,
and a `live.query` request opens one around all its calls, so its rows count until its
handler returns; the reply the transport then serializes from them is not counted. A
[shared call](#shared-calls) reserves under a lease of its own, given back when
it ends, and each leg that answers with its rows then counts their bytes under its own
lease, past the bound, since the rows exist. A call that finds the bound held reads
`skipped: budget` when it kept no row, and `cut_off: bytes` with the rows it kept
otherwise. A page read of a [handle](#reply-shares-and-handles) lists the window's
pages without their rows, reserves each page's bytes under its request's lease, and then
reads the rows of only the pages granted: a window the bound cuts short answers the rows
granted with `cut.reason: cap` and the next offset, and one it grants no page of answers
`skipped: budget`.

## Reply shares and handles

`live.query` fits its calls to the reply budget once every call has answered
(`server/live/app/query.py`). The builder measures each row as it decodes it, so a
call's need is a prefix sum over its rows in its format. The reply with no rows is
measured once, with each call that can store its rows answered as a cut whose handle and
`next` are at least as long as any it is given, so the cuts never take the budget past
its end; a call that answers whole leaves that room unused. `fairshare.allocate` shares
what the measure leaves by water-filling: from the smallest need up, each call takes the
lower of its need and an equal part of what is left. A call over its share keeps the
whole rows its share covers, found by bisection on the prefix sums. The filled reply is
then measured with `units.reply_chars`, which equals MCP's measure and bounds HTTP's,
with the clamp entry and `degraded` notes the transport adds; what it is over is taken
from the largest previews, a whole row at a time, at most three times before every
preview is emptied. A routed call arrives fitted to its own share and is never cut.

A cut call's rows go to `loom.live_handles` (`server/live/app/handles.py`), all of them,
the preview's too, so a handle pages the whole result in order. The rows are split into
pages of at most 1 MiB, one ClickHouse row per page, numbered across the handle, with
the call that made it on page 0 only. Every row carries the identity tuple, the writer's
`actor`, `source_class` and the caller's principal; a read answers only for the same
principal, and re-checks on every read that the caller still reads the namespace and,
for an operation with an audience, still holds it, so a caller who lost a grant stops
paging before the handle expires. An unknown id and another caller's answer alike. A
reach check that cannot be made answers `OVERLOADED` with a 5 s wait.

The id is `lh_<expiry in base 36>_<32 random hex>`, so an expired id is recognised
without a read and answers alike whether or not its rows exist; only the caller that made
it, still admitted, gets the call that makes the result again, from page 0, read up to
900 s past the expiry, the margin the table's TTL keeps. Every page read filters
`expires_at > now64(3)`, lists page 0 for its header beside the window's pages, and reads
rows only of the window's pages, with sequential consistency: a `next` often reaches
another replica than the one that took the insert of its pages. TTL drops a part whole
once every row in it is 900 s past its expiry; a partition holds one hour of expiries and
takes such a drop at most every 900 s (the table's `merge_with_ttl_timeout`, 4 hours by
default), so a row is gone within 75 minutes of that.

A read the byte bound stopped stores a handle with `rows_total_at_least`, and the last
page of it answers `truncated` with no `cut`. The rows of each organization's unexpired
handles are bounded by `live_handle_max_bytes_per_org`. The cut calls of a request are
stored in one insert, after one read of the org's bytes that then counts each call stored
before the next, and a call that a later trim cuts is stored in one more; a call past
the bound, and every call before every replica runs the table's migration, is not
stored and answers no `next`. A failed store drops the `next` and records a
degradation, never the reply.

A reduction runs in Loom's store, never upstream (`server/live/domain/reduce.py`,
`handles.reduce`). Its plan is checked against the result's columns before anything
runs; a call that sends one is stored whole as a handle, cut or not, and the handle is
reduced. Every name resolves to a column's 1-based position in the stored row, bound as
a parameter, so no name reaches the statement's text. The statement reads the handle's
pages across the namespaces they were stored in, one copy of each page however many an
insert retry wrote (`LIMIT 1 BY page`), groups by each key's raw JSON text, which one
encoder writes one way per type, times at one width so that their text sorts as they do,
and reads each aggregated value as its column's kind: integers widened to 128 bits for a
sum, `Decimal` at its scale. It sorts by the plan's order, then by each key's typed
value, and reads one group past the plan's limit to know it cut. It runs with sequential
consistency, at most the request's whole seconds left (at least 1) within the source's
`max_execution_s`, and at most `live_result_max_bytes` of result, its bounds answering
`cut_off`. A reduction of a stored handle first reads its pages' namespaces and
audiences without their rows, and answers as a page read does for a handle the caller
cannot read. The statement also counts the rows it read across every group; fewer than
the pages hold, a page expired or erased since they were listed, answers as a page read
of that handle does. The groups of a stored handle count against the process's bound on
live rows once read, and a refusal drops them as `skipped: budget`; a call's groups
stand for the rows its read holds already, which may have filled that bound, so they
count past it. A call to a reserved source name, which a router answers, refuses
`reduce` as `param_invalid`. Groups cut to the reply are stored as their own handle,
under the input's namespace, its total a lower bound when more groups exist past the
plan's limit; an input stored across namespaces names no `next`. That handle lives as
long as a call's input, and expires no later than a stored handle it reduced. Its first
page keeps the call that read the input, with the plan in place of the call's own, so its
expiry names the call that makes the groups again. A stored handle whose call sends
`reduce` holds either that call's rows or its groups, so the groups of a reduction of it
keep no call.

## Composite calls

A call of `<namespace>/composite/<name>` names the reserved source name `composite`, whose
router (`server/knowledge/app/composite_run.py`) the knowledge plane registers when it is
imported. `live.query` admits the caller as a reader of the namespace and refuses
`reduce` before it routes, then runs the router beside the request's other calls, under
the request's one deadline and the call's share of the reply budget. The router reads
the name's approved digest within the deadline (`cut_off`/`deadline`, naming nothing,
when the read outlives it); a name with none, removed, or whose stored declaration does
not parse answers the unknown-operation entry, so a caller learns nothing of a composite
it cannot run. A refusal of the call's own fields comes only after that read.

The parts run in their binding waves, the parts of a wave at once, each in a task that
answers its own errors so one part never cancels another. The parts of one request take
at most 8 slots at a time across its calls, so a request of many composite calls holds a
few of the store's connections, as a direct call holds one. A part runs its op's
registered handler in process, never through a transport, so the checks a transport
makes before a direct call run first, in the router:

- reach on the part's namespace with the op's `required_role`. A verdict that could not
  be read counts as out of reach, and a part out of reach is built from the part alone,
  so it equals a part in a namespace that does not exist;
- the `namespace.restricted_access` audit row a direct call of the op leaves for a
  restricted namespace, under the part's op with transport `composite`;
- the read-scope gate as the transport judges it (`read_scope.nested_call_served`): under
  an audience that narrows the read, an op that keeps its answer to the audience, for a
  token that reads the whole namespace; under a scope below the namespace, an op that
  keeps its answer inside it (`not_permitted` otherwise);
- the op's input model over the bound request, with the caller's read scope pinned
  (`pin_read_filters`);
- the history policy gate, asked as for any call a handler makes on its caller's behalf
  (`policy_gate.admits_nested`): under the agent, user and session the `live.query`
  ledger row is filed under (`policy` when a rule denies).

Every step of a part, its wait for a slot and its checks with its handler, runs under a
timer to the request's deadline (`cut_off`/`deadline` when it ends). A part's handler
runs as a step of the request in the query log, tagged with its op after the request's
tag. A `live` part's own `live.query` call is sent what is left less 100 ms, so its legs
answer `cut_off` first; they are live legs of their own, with their breakers, in-flight
shares and receipts. A live part names no composite, so a composite never runs another.
Each part runs under an equal share of the call's reply budget, at least 2,000
characters, so its op fits its own answer; the router then measures the entry as
`live.query` measures its reply and leaves out the last part's result first, measuring
each result once and the entry again only when what it left out should cover what the
entry is over. An entry still over its share with every result left out is refused
`reply_budget_too_small`, with the `reply_chars` that serves it sent alone: the reply
around the entry under the id its answer carries and with the request's `applied`, and
the entry with every time it names at its widest. A part's handler writes the read
receipts of its own answer, and only a part whose result the entry keeps passes them on
([read receipts](read-receipts.md#what-gets-a-receipt)). Besides those receipts and the
audit rows, the call writes nothing, and it stores no handle: a live part runs without
handles (`query.without_handles`), its rows past its share answered with no `next`, since
the entry may leave its result out after it ran. The `live.query` row keeps no argument
and no name its answer holds, so it measures the parts without naming them: each part's
status and milliseconds in call order (`out_composite_parts`, at most 32) and the count of
each status (`out_composite_part_states`) (`ledger._composite_measures`). A request that
read a mirror files a row that keeps neither.

During a rolling upgrade a replica of the previous release has no router for the name,
so it answers the call as an unknown operation, which is what a composite that does not
run answers on the new release too.

## Shared calls

Legs of the same cache key that miss share one upstream call in this process. The first
makes it, under its own deadline, and stores its result; a later one waits for it until
its own cut at most, never cancels it, and answers with its result and no upstream call
of its own. A leg joins only a call asked less than its serve bound ago, the bound a kept
result answers it under, so a shared answer is never older than a cached one could be: a
leg whose bound the running call is past makes its own call, which the legs after it join
instead. The call runs on to its own deadline when the first leg's run is cancelled. Each
leg's request counts its wait for the call as a wait on the upstream, which its latency
budget leaves out.

When the first leg's own time, not the registration's `max_execution_s`, ended the call,
a later leg with more time runs the call once more: after a `cut_off: deadline`, when its
cut is at least `live_leg_min_ms` past the first leg's, and after a `skipped: budget`,
when its cut is at least `live_leg_min_ms` past the first leg's last instant of waiting
for a slot. The other later legs share that second call as they did the first.

## Retry

A runner's failure it marks transient (`LegFailure(transient=True)`), or a dropped
connection, runs the leg once more while `live_leg_min_ms` is left, with
`LegContext.attempt` 1 and a new nonce, in the same slot, breaker probe and budget scope;
the retry draws on the budget again. A dropped connection is a `ConnectionError` (a reset,
refused or aborted connection, a broken pipe) or an HTTP client's network or protocol
error, found along the error's cause chain, so a client's own error raised from one
counts. A runner whose driver wraps a dropped connection in an error of its own, such as
the ClickHouse driver's `Network Error`, which a read timeout raises too, marks a dropped
connection transient itself. A second failure, a failure the runner does not mark
transient, a timeout, any other `OSError`, a rate limit, even one marked transient, and a
cut at the deadline are not retried. The breaker judges the final outcome only.

## Breakers

Each process keeps a breaker per registration (`SourceCircuit`, in the bounded cache
`live.breakers`; an evicted breaker restarts closed). It opens after
`live_breaker_failures` (3) failures in a row, refuses for `live_breaker_cooldown_s`
(60 s), then lets one probe through; a leg beside the probe reads `breaker_open` with
`retry_after_s` 1. Both settings are read at each decision.

What counts:

| Outcome                                                                                                                                                                                                                                                | Breaker                     |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------- |
| `searched`, `partial`; `cut_off` at the engine's own bound (`bytes`, `hits`, `series`)                                                                                                                                                                 | success                     |
| `cut_off: deadline`; `unavailable: upstream_error` of no class, `timeout` or `other`                                                                                                                                                                   | failure                     |
| an `upstream_error` the upstream gave this one request (`unknown_identifier`, `access_denied`, `limit`, `columns_mismatch`), a refusal, a skip, `not_found`, `rate_limited`, a cancellation, an answer that sent nothing upstream (`upstream_calls` 0) | no verdict: frees the probe |

What the target answered for an ad hoc statement is the statement's own and frees the
probe: an error with a code, an end at the target's own time limit, and a run statement's
kill at the deadline that the target confirmed. What the target answered for a reader's
statement thus never opens the breaker that the source's named operations share. A plan or
estimate statement cut at the deadline, a kill the target did not confirm, a dropped
connection and a client timeout still count: they are how a hung target answers. So does
a Postgres server's own failure, whatever the statement was: a session that a shutdown, a
crash or an operator ended, a system error and corrupted data. A `search.query` leg of a
live source's search operation frees the probe on an error the target answered with a
code, or on Postgres with another SQLSTATE, which the search's words can cause (a needle
or a pattern the statement refuses); its end at the target's time limit and its cut at
the deadline still count.

Outside [private work](#private-work), each transition is written as a `live.breaker`
audit row with its `from` and `to` states, under the registration's name and namespace as
its latest leg gave them, logged, and counted in `loom.live.breaker_transitions`.

## Spans and audit rows

A leg runs inside a span named after it, `live <operation>`, `live search <source>` or
`live adhoc <source>` for an ad hoc statement, with `loom.live.engine`,
`loom.live.registration` and `loom.live.outcome`. That span is the child of a `live.leg`
root (`loom.root=live_leg`, `loom.live.kind`), which starts a trace of its own and links
to the caller's span; neither span is forwarded to Langfuse. When the span is recorded,
the runner gets its W3C `traceparent` to send upstream; under private work there is no
span and no `traceparent`.

Each leg leaves one `live.leg` audit row (`live.service_run` for Loom's own legs). Its
actor is the caller's writer actor, and `system:live` for Loom's own legs and for a run
without a token; a breaker's `live.breaker` rows are always `system:live`. Its subject
holds ids, counts and digests, never a value, a parameter or a query: `source_id`,
`source_name`, `engine`, `credential_mode`, `operation_id`, `digest` (of the operation
and its parameters, or of the statement), `params_digest`, `state`, `reason`, `rows`,
`bytes`, `rows_read`, `bytes_read`, `remote_query_id`, `elapsed_ms`, `from_cache` and
`estimate`: the `rows`, `marks` and `parts` of the leg's estimate, null where the caller
was shown none, or null for a leg with no estimate. The
rows of one run go in one fail-open insert per namespace, answered once ClickHouse queued
them, and awaited through a shield so a late cancel never drops one.

A [fresh read](#fresh-reads)'s `verify` leg also names the one item it read, as
`locators`: the copy's address, whether or not the upstream answered; so does the leg of
an entity's fresh read, with the entity's address (`Leg.locator`). A search leg's hits
are named by its receipts instead.

A leg run under [private work](#private-work) leaves the same row with only the fields
that name its registration and operation (`source_id`, `source_name`, `engine`,
`credential_mode`, `operation_id`, `digest`) and `private: true`.

A leg that names an audit namespace (`Leg.audit_namespace`) files its row there instead of
under its registration's namespace, naming no item. A search's permission recheck
(`recheck_permissions`) files each `verify` leg's row under the copy's mirror, which no
token reads, so a reader of the collection cannot set its request's rechecks against the
hits it was served. Such a row keeps its `state` and `reason` under private work too: only
an operator's own query and the `LoomPermissionRecheckFailing` gauge read it.

Each reduction leaves one `live.reduce` row per namespace its input was stored in, with
the caller's writer actor, in fail-open inserts awaited through a shield, so a late
cancel never drops one: `handle_id`, `op_address`, `plan_digest`, `receipt_digest`,
`rows_in`, `groups` and `truncated`. Under private work it keeps the first three and
`private: true`; an input stored across namespaces keeps the first three alone, since its
counts mix rows a reader of one namespace may not read.

A leg's row goes to the caller's org; Loom's own legs and a run without a token write to
the registration's. The row of a leg on another org's registration, which read
`not_found`, goes to the caller's org under no namespace, with the fields that name the
registration or an operation of its spec empty (`source_id`, `source_name`, `engine`,
`credential_mode`, `operation_id`, `digest`): that org never learns of the call, the
caller's log holds none of its names, and `leg_states` leaves the row out.

`broker.leg_states(org, namespaces)` reads each registration's state across the
deployment from these rows: its outcomes over the last day, and its breaker, open when
any live process's last transition opened it (a process that stopped beating is left
out). A private leg's row holds no outcome and is left out, and a row filed under a
mirror is not read. Legs in flight are per process and not served. `live.source.list`
keeps a namespace's states for 15 seconds in each process, half the dashboard's 30-second
poll, so tabs open on one namespace share a read; a read that fails is not kept and is
noted `leg_states_unread`.

## Reach

`LiveReach` is whom a live read answers. Its `principal` is
`server.auth.context.principal_of(auth)`, the one principal-set digest, so no live code
assembles a digest of its own. `admits(namespace, role)` reads the caller's role through
`authz.row_reach`, once per namespace and role for the request, at serve time: legs
classified at once share the read in flight. A grant is never folded into the principal.
An operation's `audience` admits every reader when empty, else a caller holding
`role:writer` or `role:admin` on the namespace, or the caller named by `subject:<s>`.
Under an audience that narrows the request, only an operation whose `audience` is empty
admits (`audience_admits`): the request's audience reads as a viewer and is no subject,
whatever the caller holds.
A reach that cannot be read refuses: a missing or unreadable token, or a role check that
raises, makes every leg read `unavailable: reach_unverified`, and no upstream is called.

### Whom a leg runs as

A leg's credential mode says whose account it reads: its operation's own, else its
registration's (`model.effective_mode`), and only a mapped operation names its own. The
mode decides the skips below and is the one the leg's audit row names.
`leg_identity.identity_for(mode, reach, owner=...)` (`server/live/domain/leg_identity.py`)
is the one rule, asked before any credential is used. It reads the request's bound reach
([reading for an audience](sharing.md#reading-for-an-audience)), with the person by login
handle (`aliases.canonical_subject`), the spelling a connected account's owner is stored
under, so an email spelling of the owner is the owner. A person's own sign-in session is
the one token `reader_identity.signed_in_subject` names. With their personal agent token
that carries `live_accounts` (below), and that token's assistant answer token, which
keeps the claim, it is the only reader `connected_accounts.reading_subject` admits to a
connected account: any other token with no sign-in session, one reading as its creator
without the claim (such as a sign-in session's assistant answer token), a bot's and one
reading as another user are not. The session is wider than
`sessions.is_primary_session`, which an act only the person may take requires, such as
connecting an account: it admits a third-party client's sign-in session and a token made
from a session (`parents`), as connected search does, so such a client runs `connected`
legs as the owner and `obo` legs with no bot.

A person's own agent reads their accounts too. The personal agent token they mint for it
("My coding agent", `POST /v1/me/personal_tokens.create`) carries the signed
`live_accounts` claim unless they turned it off at mint, and
`reader_identity.live_accounts_subject` names its creator: a token that reads as its
creator (`reads_as_creator`), made from another token, of one org, with an issue time, and
no delegation token. `ReachView.live_creator` holds that creator's login handle, and the
rule runs the token's `connected` legs as the owner and its `obo` legs as the person with
the token as the bot (the bot `agents.bot_of` names it by, the hop grant's `bot`).
Missing means false: a personal token minted with the option off or by a server that
does not sign the claim, a Standard token, a token a personal token delegated and a token
that carries the claim without `reads_as_creator` name nobody, so the rule skips them. The
claim reads the same accounts the session does, through
`connected_accounts.reading_subject`, which checks the creator's standing and the token's
own lineage as `own_subject` checks a session's; connecting an account, adding a
connected source, changing its items, probing or retiring one stay with `own_subject`.

| Mode              | Runs for                                                                                                                                                                       | Skipped otherwise                                                                                                                                                                                                                               |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `service`, `none` | every caller the reach admits                                                                                                                                                  |                                                                                                                                                                                                                                                 |
| `connected`       | the account owner's own sign-in session, and the owner's personal agent token that carries `live_accounts`, with no bot either way                                             | `owner` for any other request that carries a person: another person, another person's personal agent token, or the owner through another token, a delegation token or a trusted caller acting for them; `identity` for a request with no person |
| `obo`             | a person's own sign-in session, with no bot; a person's personal agent token that carries `live_accounts`, with that token as the bot; and a bot holding a person's delegation | `identity`: a bot alone, another token of the person, or a trusted caller acting for a person, who gave no consent                                                                                                                              |

A delegation lets a bot read what a person reads in Loom; it never drives the person's
connected account, which only an `obo` leg reads for a bot, under a grant the upstream can
check. A request under a narrowed audience skips both modes with `audience` before the
rule runs, and a request with no reach bound skips both with `identity`. A personal agent
token reads as no person of its own (`reach.person_of`), so every audience narrows it,
one naming its creator included. A revoked token is refused at the gate; a creator who is
disabled, deprovisioned or revoked, and a connected account that was disconnected or
replaced, refuse the leg as they refuse the session's. `owner` and `identity` narrow: the
leg is listed, not selected, and the answer stays complete. The bound request reads each
login handle once (`reach.login_handle`), so its connected-account check and the broker
share one directory read. A person whose login
handle cannot be read makes the leg `unavailable: reach_unverified`. The runner reads whom
it runs as from `LegContext.identity`, never the caller's token, reach or request headers.

A mapped operation reads each caller's own account on the registration's account profile
([mapped live operations](../guides/live-mapped-operations.md)), so the rule runs a
`connected` or `obo` leg of one with the caller as the account's owner: the person, or the
creator of their personal agent token. The engine adapter says so
(`EngineAdapter.reads_callers_account`); every other engine's owner is the registration's.
The runner reads that person's active account and names them, and the bot of an `obo`
leg, in the grant it sends the source worker.

### Per-hop grants

An `obo` leg's runner sends its upstream a grant as its only bearer
(`server/live/domain/hop_grant.py`): an EdDSA JWT signed with the registration's own
Ed25519 key, made for each request the runner sends (`LegContext.hop_grant()`), and never
stored, cached or logged. It never carries a Loom token, and none is made past the leg's
deadline: the call raises `TimeoutError`, which ends the leg `cut_off: deadline`. Nor is
one made past 4,096 bytes: a claim's bound counts characters, and the grant's JSON writes
each one beyond ASCII as an escape, so a long login handle beyond ASCII can pass it. The
leg then reads `unavailable`, sends nothing and leaves the source's breaker alone, since
the cause is the person's claims, not the upstream. Its claims:

| Claim        | Value                                                               |
| ------------ | ------------------------------------------------------------------- |
| `iss`        | `urn:loom:<jwt_issuer>`                                             |
| `aud`        | `urn:loom:live:<source_id>`                                         |
| `iat`, `exp` | a lifetime of 1 to 30 s that ends with the leg's deadline           |
| `jti`        | 32 hex characters, new for every request                            |
| `org`        | the registration's org                                              |
| `person`     | the person's login handle                                           |
| `bot`        | the bot reading for the person, by name; empty in their own session |
| `audience`   | whom the answer reaches; empty for the person alone                 |
| `operation`  | `<source>@<spec digest>/<operation>`                                |
| `request_id` | the Loom request's id                                               |

An add of an `obo` registration makes its key pair: the private key is sealed as the
registration's credential, and a re-add to the same upstream (`checklist.upstream`: host,
port, login and replicas) keeps it, so the key the upstream pinned stays valid; a TLS
change alone keeps it too, since the same upstream verifies the grants. The key is the
server's, never a caller's secret: an add that sends a credential for an `obo`
registration is refused, `live.source.rotate` refuses one, and no checklist login, golden
check, cards run's value read or runner is handed the key: engine code reads an `obo` row
without it (`registrations.engine_row`), and only the broker opens it, to sign the grants.
A new key comes from a remove and an add, which also gives the registration a new
`source_id`, so the upstream pins the new public key and the new audience. A re-add that
moves an `obo` registration to another upstream makes a new key too, with the same
`source_id`: a grant sent to the new host never verifies at the old one, and the new host
pins the new public key before its legs are accepted. A re-add that moves a registration
into `obo` makes a new key, and one that moves it out asks for the new mode's credential.
A key that no longer opens (its root secret rotated away) fails the registration's check
at its login item, and a re-add to the same upstream is refused and stores nothing: a
replica that lacks the key's sealing root must not replace a key the others still open,
so the new key comes from a remove and an add.
`live.source.list` shows a namespace admin the public key (`hop_grant_public_key`, PEM)
and the issuer (`hop_grant_issuer`); other readers see neither. The upstream accepts a
grant that is signed by that key with `alg` `EdDSA`, carries that issuer and its own
audience, holds exactly these claims, lives at most 30 s (`exp - iat <= 30`), has an `iat`
at most 2 s ahead of its clock and an `exp` not yet past, and carries a `jti` it has not
accepted before, each `jti` held until its grant's `exp` has passed. A key that cannot be
opened makes the leg `unavailable: credential`, whose `rewrite` asks a namespace admin to
remove the registration and add it again. A registration row the store does not answer
for, and a key whose sealing root the key manager has not unwrapped yet, make the leg
`unavailable` with no reason: the key is intact, so nothing asks for a new one. None of
the three sends anything. The ClickHouse and Postgres engines
take `service` only; an engine adapter that lists `obo` among its modes gets the grant
with no code of its own. The mapped engine lists `obo` and holds no key
(`EngineAdapter.signs_hop_grants`): its source worker reaches the upstream and reads as
the person, under the grant each call sends the worker, so a mapped registration shows no
public key and its legs send no per-hop grant.

## Assistant answers

An assistant answer calls `live.query` as any caller does, under its answer token: viewer
on each namespace of its set, so each leg's reach is the asker's within that set. It
offers the operations its catalogue's registration cards list for that token, of each
source that serves now, so it offers none whose every call this broker would refuse. The
answer checks each request before it sends it (named operations and ad hoc SQL of the set
only, calls or a page read of a stored result and never both, each call one tool call of
its budget, at most `live_query_max_calls` calls a request) and sends `deadline_ms` so a
request never waits past the answer's wrap-up threshold (`assistant_wrap_up_share` of
`assistant_answer_ttl_s`). It cites a call by the start of the call's `receipt.digest`,
and each call's leg joins the answer's coverage
([assistant design](assistant.md#live-operations)).

## Private work

Work that reads a mirrored or connected source, or a person's own account, runs as
private work, which keeps what it read out of logs, spans and metrics ([the
mirror](document-sources.md#the-mirror)). This is all of it
(`server.core.diagnostics.private_work`, and `private_sync.scope`, which runs a mirrored
source's sync turn and backfill, the retirement pass, `loom rechunk` over a mirror and a
source worker's upload into a mirror):

- source access's own reads of a namespace's mirrored registrations and access evidence
  (`source_access.prepare` and its checks), and of the mirrors and their publication
  checks, for every read that prepares a plan on a namespace that holds an active
  mirrored source; for some, such as `knowledge.corrections.open`,
  `knowledge.reports.request_removal` and `knowledge.inspect`'s `finding` form, they are
  the only private part;
- a read whose plan source access marks, because a namespace it reads holds an active
  mirrored source or its registrations cannot be read, from the plan on:
  `knowledge.synthesize`, `knowledge.inspect`'s namespace report,
  `knowledge.source.inspect`, the whole `memory.ask` answer, `memory.stack`,
  `context.pack` and the repository docs; the `search.query` sections;
  `knowledge.search`'s search and the page it renders, while the read of its sources'
  states beside it, its coverage and its metrics run outside it; and `knowledge.list`
  from its row reads on, its copy-freshness stamps and its `stale` and `mine` selection
  read first, outside it;
- the response of a marked `search.query`, built from its sections: one whose plan is
  marked, or a session-protected `live: true` search, which its live leg marks;
- a read that reaches a mirror's copy or counts runs that part alone: `knowledge.get`,
  `outline` and `download` look up and admit a mirror's copy when the namespace holds no
  document at the address (a download then serves the copy's bytes there too), and the
  report reads (`knowledge.reports.submit`, `get`, `list`, a resolve through `update`, and
  `run.revision_runs` naming a report) look up or admit a report's target or filed copy
  the same way when it is a mirror's copy; the rest of each read runs outside it, for
  `knowledge.get` the namespace's own document and the marks, discussion, drafts and holds
  it serves included; in `knowledge.catalog` that part is the read of a mirror's item
  counts, before which it marks the request itself when its plan was not marked and the
  caller administers the source's items;
- a mirrored source's private sync pass and its turn backfill, and `loom rechunk` over a
  mirror's documents;
- the write of a source worker's upload whose copy lands in the namespace's mirror
  (`knowledge.source.worker.put`);
- the source retirement pass (`knowledge_source_retire`), an assigned source's copy-age
  scan and retirement included;
- a connected source: adding, checking and updating it, every native search of it, and a
  fresh re-read of a mirrored copy or of a connected account;
- connecting an account: the OAuth callback and the source worker's finish step;
- the [MCP source worker](mcp-source-worker.md)'s enrollment, setup, credential,
  authorization, approval and read operations;
- adding, checking, rotating and updating a crawl source;
- the owner and access checks `knowledge.source.list` and `knowledge.source.inspect`
  make, and the owner check `knowledge.source.update` makes before it sets a connected
  source's rate;
- `knowledge.access.explain`'s reading of an item's copies, their access lists and the
  person's grants;
- the native assistant's answer on a namespace that holds an active mirrored source,
  with its cost check and the slot, token and caller line it takes before it streams;
- the commit of a marked request's own event row.

A leg run under private work records no metric, opens no span, sends no `traceparent`, and
its failure and breaker log lines are dropped. Its `live.leg` audit row is its only
record, and it names the registration and the operation alone. The leg's state, reason,
counts and time say what a person's own account answered: [the mirror
rule](document-sources.md#access-follows-the-source) keeps a marked request's work figures
and outcome from every reader of the namespace, an administrator included, so the row
holds none of them, and the breaker's transitions, which say the same, leave no row. What
the row keeps is what readers already see: the actor and time a marked request's own event
row shows, and the source, which `knowledge.source.list` lists to every reader of its
namespace.

A model call made under private work skips the embedding, query-entity and verb-synonym
caches, and a `memory.ask` whose plan is marked also bypasses the LLM response cache
(`llm.cache.bypass`) and writes no precedent. Otherwise a call is judged as one outside
it: [the switch, the customer and the endpoint
check](llm-architecture.md#the-customer-of-a-model-call) read the org the request was
admitted for or, in a worker pass or `loom rechunk`, the org `customer.for_org` names.
Provider health, the `providers` block of `/v1/health`, counts its outcome as any other
call's, except for work under `private_sync.scope` (above), which records none; of the
work a request does, only a source worker's upload into a mirror runs there. A record
keeps each provider's label, when it last answered and last failed, and a failure's error
kind and HTTP status, never the text the call carried or the org it was for.

### Marked requests

A request that touches a mirror or a person's own account is marked
(`request_work.mark_mirrored`), as [the mirror](document-sources.md#the-mirror) requires,
whether or not anything was admitted. These mark it:

- a read whose plan source access marks (above), and `knowledge.catalog`'s read of a
  mirror's item counts;
- a `search.query` live leg, a native search of a connected source, and a fresh re-read
  of a mirrored copy or of a connected account;
- connecting an account, and the MCP source worker's resource setup and protected reads;
- a source worker's upload whose copy lands in the namespace's mirror;
- an operation on a connected, crawl or worker source that checks its owner or operator,
  such as adding, checking, updating, rotating, pausing, removing or syncing it;
- `knowledge.source.list` and `knowledge.source.inspect` when a source they show is
  connected or a crawl source, whatever the caller's role, or when they show a worker
  registration to its owner or an administrator, and `knowledge.source.inspect` of a
  shared source whose readers are checked against its permissions, whatever the caller's
  role, on a deployment that requires sign-in;
- the native assistant's admission of an answer on a namespace that holds an active
  mirrored source, or whose sources cannot be checked.

Some of these are not private work themselves. From the mark on, the rest of that HTTP
request, a later entry of an MCP batch included, fails the check private work fails
(`public_diagnostics`): its log lines are dropped, as are the metrics, egress rows and
host labels that check gates, and a span that ends after the mark, the request's own
included, is not exported, nor is a Langfuse score posted. A log line or metric written
before the mark is kept.

## Fresh reads

A fresh read re-reads one cited copy upstream, through its source's own credential, and
answers the item's current state (`server/live/app/fresh.py`). `fresh.item_of` names the
copy a document row is (`server.core.fresh.FreshItem`): the row must be one a source's
sync wrote, under the source's tag, or for a mirrored copy under its registration's
`source-id:` tag and address. `fresh.verify` reads it in one `verify` leg and answers
`Fresh`, or `FreshUnavailable` with the reason none was read. `changed` compares the
item's revision with the copy's; for a copy written without one, the text is asked for
and its hash compared with the copy's, and no text is answered. `knowledge.get` with `fresh`
runs one for each document it serves, once the copy is authorized
(`server/knowledge/app/fresh_reads.py`,
[reading a document from its source now](../features/knowledge.md#reading-a-document-from-its-source-now)).

Each kind registers one reader (`server/knowledge/app/read_item.py`):

| Kind     | Re-reads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        | `gone` on                                                                                                                                                    |
| -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `slack`  | a thread's parent in one request: its newest reply's time, as the sync stamps the revision; it reads changed on the sync's own refetch test against the copy's reply count, message count and read time (`thread_behind`): a parent edited since the copy was read, a deleted parent the copy still holds, or a reply count that changed; a channel-day has no reader                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | not found, and missing from the channel's history while Slack returns an older message of the channel, or shown deleted there                                |
| `linear` | an issue at its `linear://` address: its state, last change and link in one request, its revision the one its turn would stamp: the copy's own until the issue's own change is later, or a comment's change is later than the newest one the copy recorded (`source_commented_at`), so a comment posted since reads changed and a copy without that key compares the issue's own change alone; in a team whose issues the source does not read for its readers, a private team it withholds included, it is `moved`, and an archived issue on a source that keeps them is `present` with status `archived`. A project document at its link: its state, its project's teams, last update and link in one request; its text as for `notion`, while the source reads its project's documents as its turn does (`kinds.linear.reads_project`): a project item's own, or on a team or workspace source those of a project one of whose teams the source reads documents through, a private team only on a source that reads private teams outside the mirror; out of that reach it is `moved`, and `unknown` when its project has more teams than that request reads and none of those read is such a team; an archived document in reach on a team or workspace source, whose turn keeps it marked archived, is `present` with status `archived`. A project, a project update and a customer request have no reader | an issue trashed, not found, or archived on a source that retires archived issues; a document trashed or not found, or archived on a source of project items |
| `notion` | a page's last edit, title and link; its blocks only when the text is asked for and the revision differs from the copy's                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | in the trash or not found                                                                                                                                    |
| `gdrive` | a file's last change, name and link, a native document's text as above, and for a mirrored source the file's current permissions                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | trashed or not found                                                                                                                                         |

A not-found the kind's evidence does not confirm reads `unknown`, which answers
`unavailable`, never `gone`: the evidence is the one the kind's sync removes a copy on,
so a slack thread that may be below the oldest history Slack returns, whose copy the
sync keeps, reads `unknown` too. A reader maps only its client's typed errors and logs
nothing. The text is read after the state, in a call of its own: an error its client
answers there, a text past the size bound included, keeps the state read and drops only
the text. A connected account whose standing fails during the text call, or whose
checkout expires, is no client error and still fails the read: `read_item.read_once`
answers `credential` or `deadline`, which the fresh read answers as `unavailable` or
`deadline`. The live plane imports the readers inside its functions.

- **Who may read.** The caller's role on the source's namespace is read before the
  registry is read, so a namespace the caller may not read says nothing of its sources
  (`not_permitted`); a [reach](#reach) that cannot be read answers `unavailable`, whatever
  its org. A `shared` source reads under its own credential, as a `service` leg. A
  `connected` source reads only for its owner, under the owner's own account. Before the
  leg starts, `fresh._refusal` answers `not_permitted` to a read other than in the owner's
  own sign-in session or under their personal agent token with `live_accounts`
  (`connected_accounts.reading_subject`): anyone else's, one with no person, and the
  owner's through any other token with no live session of its own (a minted, service,
  password sign-in or acting-for token, or an expired one). An owner whose
  standing the directory, account, SCIM or revocation evidence no longer holds reads
  `not_permitted` there too. Around the call, `connected_accounts.resolve` and the
  checkout it hands the reader check the session, the owner's standing and the caller's
  role again, before and after the upstream call. `read_item.read_once` answers a refusal
  there `credential`, which the fresh read answers `unavailable`: a token that expires, or
  an owner who loses standing, between `fresh._refusal` and the last recheck reads
  `unavailable`. Any other credential mode, a kind with no reader, an address its reader
  does not bind, a mirrored copy of an earlier source of the same name, and a `shared`
  source's mirrored copy of a kind whose reader reads no access list (every kind but
  `gdrive`) read `no_binding`, the last with no upstream call, since no list read could
  admit the caller. Past those, a mirrored copy and a `connected` source's copy read as
  one person, so a read for an audience other than the caller or the person it reads as
  (`LiveReach.narrowed`) reads `not_permitted`.
- **Exclusion rules.** Before the leg runs, the source's active exclusion rules are read
  and each is judged on the copy as stored (`read_item.excluded`, through
  `source_rules.copies_matched`, in the mirror for a mirrored source): a field rule on
  the copy's channel, its starter from its turn map or its text's length. A copy a rule
  removes whole reads `excluded` and its upstream is not read. A fresh read is an
  upstream read, so it applies the rules as the sync gate does, every active rule from
  its save, a rule whose change is still pending included; governance's sweep waits for
  that change to apply before it removes the copy, so while it is pending a fresh read
  refuses a copy that search still serves. Rules that cannot be read answer
  `unavailable`, as they block a sync turn. What the read returns is not judged again:
  an item that changed upstream into a rule's match reads changed, so its source's sync
  is asked to run, and that sync's gate keeps the item from being stored and notes the
  copy for governance to remove.
- **A paused source.** A source its admin
  [paused](document-sources.md#a-paused-source) answers `unavailable` with no leg, so
  its upstream is not read and no `live.leg` row is filed. The pause is judged after
  every refusal of the read and after the exclusion rules, none of which reads the
  upstream (`fresh._reread`): a caller refused for an unpaused source is refused alike
  for a paused one and learns nothing of the pause, and a copy a rule removes reads
  `excluded`, paused or not.
- **A mirrored copy.** A present item is shown only when its current access list, read
  now, admits the caller (`source_access.current_access_admits`): by the caller's
  verified identity, the list's owner and the source's group evidence within the
  source's bound (`source_access.membership_bound_s`: an assigned source's
  `permission_lag_bound_s` while its identity stream is on, and none while it is off;
  another source's `knowledge_source_acl_stale_seconds`), as a mirror read admits a
  copy: a group admits no caller the source's over-cap row names, and nobody while that
  row is `*` ([identity stream](access-lists.md#identity-stream)). A bot reading on its
  own token passes as the principals the source's `reads_as` mapping names for its
  labels, as a mirror read admits it
  ([who may read](document-sources.md#who-may-read)). Any other caller with no verified
  identity passes only a list open to anyone. A connected source's list also
  admits its owner, whose own account read it, even when the store withholds the share
  list. A list that leaves the caller out answers `no_access` with every other field
  empty, as does a connected source's item its owner's account is refused. Any other
  withheld list and evidence that cannot be read end the leg
  `unavailable: reach_unverified`, and a shared source's item the upstream refuses the
  source's own credential ends it `unavailable: upstream_error` (class
  `access_denied`): none shows that the caller lost access, so each answers
  `unavailable`, and the access step runs inside the leg, so its audit row records it.
  Its evidence reads therefore hold the source's upstream slot and count as the
  request's provider wait, which the op's latency budget and `request_time_left_s`
  leave out: keyed reads of the directory and the group evidence, the cost of a row that
  says why the item gave no answer. A mirrored or connected item is read as
  [private work](#private-work), in a request that carries the privacy flag.
- **Budget and failures.** The leg draws on the budget its source's sync turns draw on
  (`source_draw.key_parts`), so the budget's pause after a rate limit holds the read
  too. On the state call, an upstream 429 or a budget that refuses reads `rate_limited`
  with `retry_after_s`, and an upstream failure runs once more and then counts against
  the breaker. A credential that does not open, or that the upstream refuses on the
  state call, reads `unavailable` and frees the breaker, since it is the source's alone.
  A client error of the text call drops the text, with no second run and nothing counted
  against the breaker. A read is never answered from the cache.
- **The copy.** A fresh read never writes the copy: the leg's audit row and the sync
  request below are its only writes. An item that is gone, moved or changed asks its
  source's sync to run after the reply, under the namespace's sources lease and while the
  source is active under the same id, at most once a source every `FRESH_SYNC_SPACING_S`
  (60 s) in a process. The request stamps no delivery time, and retiring the copy stays
  with the sync's own evidence.

`knowledge.get` with `fresh` on an entity address reads no copy: it runs the live call
the entity's kind binds (`server/knowledge/app/entity_fresh.py`,
[fresh reads of an entity](entity-identity.md#fresh-reads-of-an-entity)). The leg is the
`op` leg `broker.operation_leg` builds for the binding's registration and operation, with
the entity's key as its parameter, `max_age_s` 0 so the cache never answers it, and the
entity's address as its locator. It runs through `run` under the request's reach, as a
`live.query` call does, cut at the same fresh deadline, and leaves one `live.leg` row. Its
outcome maps onto the same reasons (`fresh.unavailable_of`), a `refused` leg, such as one
over the operation's cost ceiling, reading `unavailable`; an operation whose parameters
refuse the key starts no leg and reads `no_binding`.

## Registrations

A registered upstream is one row per version in `loom.live_sources`, keyed by
`(org, namespace, source_name)`, the newest serving; `loom.live_specs` holds its
operations by spec digest. `server/live/app/registrations.py` is the one way in: `row` and
`head` read the newest version from a per-process cache of 5 s, which a write in the
process clears and another process's write reaches within that time. Every write holds
the namespace's registration claim (`live.sources/<org>/<namespace>`), reads its head
again there with `fresh=True` and goes through `registrations.write`, under the org's
writer fence (`live_sources.writer/<org>`), which the namespace erasure takes too. The
write is refused with `ERASURE_RUNNING` while an erasure of the namespace runs or has run
since the request began, and with `rollout_incomplete` until every live replica runs the
migration that adds both tables, so no build that cannot erase them meets a row. A live
registration counts in the in-use check of a namespace name
(`server/identity/store/namespace_census.py`), so a new owner of a deleted name never
inherits its host and credential.

A registration's `ad_hoc_sql` holds the role of the act that turned its ad hoc SQL on: 0
off, 30 a namespace admin, 40 an org admin. A statement runs only while `live_sql_enabled`
is on and the stored role reaches `live_sql_approval_role`, so raising the setting turns
off every switch a lower role turned on, with no write; only an act of the higher role
turns one on again. A re-add that leaves the field out keeps the stored value and who set
it. A re-add or a rotate that moves the target (another host, port, TLS, login or replica
hosts) keeps the switch only for a caller who holds `live_sql_approval_role`, and
otherwise stores 0, as the move sends the spec back to approval. The audit row of an add
or a rotate records the stored role the change left (`ad_hoc_sql`), whether the call sent
the switch or not: the answer shows only whether it serves, so the handler keeps the role
on the request, off the wire, for the row.

The call reads the statement's text once, off the event loop, and the leg carries what the
text rules passed (`Leg.lexed`). An ad hoc leg (`kind` `sql`) runs `run_sql_leg`: the
target's `EXPLAIN QUERY TREE` of a query as its `guard` statement, judged by
`server/live/domain/guard.py`, then a `SELECT` or `WITH` query's estimate against the live
source's `estimate_max_rows`, then the statement, killed at the leg's deadline as an
operation's is. With `estimate_only`, a query answers its estimate once its plan passed,
and a `DESCRIBE`, `SHOW` or `EXPLAIN ESTIMATE` form, which has none, answers before
anything is sent. A refusal ranks the spec's operations by the tables they read, which are
read from their statements once per spec digest, off the event loop
(`query._operation_tables`).

The text rules read a bare word in ASCII only, as ClickHouse does, and refuse any other
character outside a string, quoted name, heredoc or comment: ClickHouse skips a Unicode
space between tokens, which the rules would otherwise read as punctuation and so miss the
`(SELECT` or `name (` it splits. A number that a word character follows is one name
(`1where`), a `.` after a name, a number or a closing bracket is a dot (`t .5where` is the
name `t.5where`), and after a dot only digits make a number: the rules read each as
ClickHouse does, so a keyword spelled inside a name never ends a `FROM` list. The plan
prints a quoted name raw, so the text rules refuse a name that holds a line break or an
escape, and the plan reader refuses (`unparsed`) a line that is neither a node nor a
section header ClickHouse prints, and a second line at the root's indent.

ClickHouse runs a scalar subquery, an `EXISTS`, an `ANY` or `ALL` comparison and an
`EXPLAIN` in brackets while it plans `EXPLAIN QUERY TREE`. The text rules therefore refuse
every `EXPLAIN` in brackets, and every subquery but one right after the `FROM` or a `JOIN`
of a query, the whole set of an `IN`, a set operation's operand or a common table
expression's body in the `WITH` list that opens a query: a subquery there reads no table
before the plan is judged. ClickHouse reads each of those keywords as a name after `AS`,
in a dotted name and where a value starts (`SELECT from, (SELECT …)`, `in((SELECT …))`,
`substring(1 + select FROM (SELECT …))`), and parses no call `name (SELECT …`, so the
rules take a subquery only right after the keyword, and a `FROM` or `JOIN` only at the
statement's top or in a query's brackets: never after a comma, whose `FROM` list may open
at such a name, and never filling brackets of its own unless it is a set operation's first
operand. The table function rule errs the other way: a word after `AS` may start a `FROM`
list and ends none, and each `FROM` of a query starts one, so a name spelled `FROM` never
hides the query's own (`SELECT DISTINCT as FROM numbers(1)` reads a column named `as`). A
`PARALLEL WITH` joins a second statement and is refused as one.

A function that answers the source's login, host or port (`currentUser`, `hostName`,
`FQDN`, `tcpPort` and their other names, `guard.CONNECTION_FUNCTIONS`), which
`live.source.list` shows to admins only, is refused by the text rules and in the plan. A
named operation's statement is read by the same lexer with `strict=False`: the operation
is the admin's, the target runs it when the spec is checked and no plan of it is judged,
so it meets only the refusals of text the target cannot read, never the ASCII, `$` and
quoted-name rules above.

`guard.PlanReader` judges the plan line by line as it arrives and keeps only the open path
from the root, with each open query's reads that need a filter and the filters on their
columns, so a table read is held to its filter when its query ends; the first refusal
stops the read. The plan's text counts against the process's live results
(`broker.reserve_result_bytes`) as rows do, more than the reader holds. A failed leg
counts the statements it sent before the one that failed (`LegFailure.sent_before`), an
estimate's included. The broker caches no ad hoc leg.

A Prometheus-compatible API registers as engine `promql` through its own adapter
(`server/live/app/engines/promql.py`, [guide](../guides/live-promql-registration.md)):
its checklist reads the API's build information and one query through the pinned
address, its runner sends one request per leg after `server/live/domain/promql.py` has
added the source's enforced matchers to every selector and checked the range, step and
points, and its `golden` check sends one request of each operation's kind outside any
leg. The adapter derives the mode from the options' `auth`, refuses every table field,
and draws each request on `promql.range` or `promql.instant`. An answer's body counts
against the result lease as it is read (`broker.reserve_result_bytes`), so a body the
process has no room for reads `skipped: budget`, and the rows built from it take that
reservation over, with only the bytes past it held on top.

A namespace admin adds a ClickHouse target with `live.source.add`
([guide](../guides/live-clickhouse-registration.md)). The add runs its engine's checklist
on what it would store before it takes the claim, so a slow target never holds the claim,
and stores nothing when a check fails:

1. **Host.** `registrations.vet(org, host)` is the one vetting of a registration host,
   for each replica host too and for every later connection (`registrations.pin`). A host
   must resolve to public addresses, or, when the operator lists it in
   `live_private_hosts`, to private or loopback ones; a link-local, multicast,
   unspecified or instance-metadata address is refused for every host. The refusal names
   the host, never the address. It asks the outbound host check with the source's org,
   which lists the hosts of the org's sources whose spec is approved too
   ([approved live hosts](security.md#approved-live-hosts)).
2. **TLS.** Plain HTTP only to loopback addresses. The checklist and the golden check
   judge every address of the host and of each replica host, and `registrations.pin`
   judges every address of a host again at each later connection, since the host may
   resolve elsewhere than it did when the checklist ran. A call pins the registration's
   own host: while it resolves off loopback, the call reads
   `unavailable: registration_refused` and nothing is sent. A replica host that resolves
   off loopback gets no kill. Either fails item 2 at the golden check and at the next
   re-check.
3. **Login.** One statement on a client pinned to the vetted address, sending no
   `readonly` setting, since a user held at `readonly = 1` refuses a statement that sets
   it. The client follows no redirect: one fails the statement, and nothing is sent to
   the address it names. The driver's exception type and ClickHouse's code pick one of
   three fixed sentences; the driver's text, which can name the login and the address,
   is never logged or answered.
4. **Read only** (items 4 to 10, `server/live/app/checklist.py`), on the login's
   connection: `readonly` and `allow_ddl`, the pinned limits, the grants, the
   quota, the settings every statement sends, and a read of each object. A setting is
   judged by the server, never by the client library: each trial carries a value Loom
   computes in its text (`SELECT 1 SETTINGS readonly = 0`, a limit raised tenfold,
   `'break'`), and counts as refused only for the codes 164 (`READONLY`) and 452
   (`SETTING_CONSTRAINT_VIOLATION`); the settings item reads `system.settings.readonly`
   and runs one statement sending them all. `system.processes` must be unreadable or
   filtered by a row policy, which the plan of a count over it shows: a count of other
   users' rows is 0 whenever nobody else runs a statement. The objects are read at most
   `limits.max_in_flight` at once, and their description is stored in `objects_json`,
   bounded at 2 MiB, with a row count only for an attested object.
5. **Live profile** (item 11), when `ch_profile_live` names an operator's settings
   profile: `enabledProfiles()` of the login, which counts inherited profiles, holds it.
   The profile carries the operator's workload, priority or thread settings for live
   reads, which run on the registration's own host, never on Loom's serving compute.

Every statement on a target is read raw (`server/live/store/remote_clickhouse.py`) and
parsed on the event loop: the driver's own query path parses in the loop's default
executor, whose threads Loom's own ClickHouse reads need.

The password is sealed (`live_sources.credential`) and opened only to connect. A re-add
merges first: each field the caller left out keeps its stored value. One without the
credential may change what the source reads, never where, as whom or in which credential
mode it connects (`checklist.target`), so a stored credential never reaches a host it was
not sent for. An `obo` registration holds no caller's credential: a re-add may move it,
and it gets a new key on another upstream ([per-hop grants](#per-hop-grants)). A rotate
checks the new credential on the stored target first, so a failed rotate keeps the working
one. A re-add or rotate that moves the target drops the stored golden check, which never
ran there, and the registration reads `pending` until its spec is approved on the new
target. `live.source.add`, `.rotate` and `.remove` are kept off MCP: the first two carry a
credential, and a person removes a source.

### Postgres

`server/live/app/engines/postgres.py` registers the Postgres engine
([guide](../guides/live-postgres-registration.md)): a service login, port 5432 by
default, `database`, `login` and `objects` required, and ClickHouse's own fields
(`cluster_reads`, `required_filters`, `value_columns`, `attested_objects`,
`replica_hosts`) refused. Its adapter names its SQL dialect, which the guard, the spec
parser and the ad hoc path lex with (`sqltext.lex(text, dialect)`).

- **Checklist.** Items 1 to 3 are the host, TLS and login items above; TLS verifies the
  certificate against the registered host on a connection to the pinned address. Items 4
  to 13 read the catalog on the login's connection in one read-only transaction, each
  statement under its own savepoint and `SET LOCAL statement_timeout = '10s'`, and
  `server/live/domain/pgcheck.py` judges them: read-only by default, no attribute that
  bypasses privileges, no listed predefined role and no other role it can switch to with
  `SET ROLE`, no write privilege on a table or sequence, no `SELECT` outside the objects,
  no `CREATE` on a schema or the database, no foreign server or `dblink` function it may
  use, a statement timeout of the role's own at most `max_execution_s`, a connection
  limit of 1 to 32, and each object readable with `USAGE` on its schema, a column grant
  included, its readable columns alone described. The read-only default and the
  statement timeout are read from `pg_db_role_setting`, the most specific of the
  settings stored for the role in the database, for the role and for the database,
  which every new login applies; a session keeps the values of its own login, so the
  session's are never judged. A failing item names up to 10 of what it found and the
  statements that fix them, every name quoted. A catalog read that fails fails its item
  as unread. A login the role's connection limit refuses runs the check on an idle
  connection of the process's pool for the same login and password, at an address the
  host still resolves to, as a call's pool is kept at, which is reset on its return:
  Loom's own pools are what fill that limit. That connection judges
  items 4 to 13 but not the login, which the checklist answers as not judged, since no
  new login ran: a failing item refuses as on a new login, a re-check keeps the stored
  passing login result and does not renew `check_ok_at`, or writes nothing when none is
  stored, and an add or a rotate it passes stores nothing and answers 503
  `connections_in_use`. With none idle, the check does not run: add, rotate, check and
  approve answer 503 `connections_in_use` and store nothing, and the worker tries again
  on its next pass. A limit of 0 refuses every new login but leaves open the sessions
  that logged in before it: a check that finds one of them idle fails item 12 on it, and
  without one the 503's message says to raise the limit. A re-add that changes
  `database` moves the source, as another host does: the database decides which tables a
  connection sees.
- **Calls.** A pool per (org, source id, generation, host) and process, at most 64, up
  to `limits.max_in_flight` connections each, opened as calls need them and closed after
  60 s idle. A pool connects to the address pinned when it was built, and is kept while
  the host still resolves to it, so a resolver that rotates its answer moves no pool. A
  newer generation, or an address the host no longer resolves to, retires the pool, as
  does the least recently used past the bound; a retired pool closes once the calls on
  it end. The pools and the ClickHouse clients share this cache
  (`server/live/app/pinned_clients.py`), though a ClickHouse client is keyed by its
  pinned address too, so another answer builds another client. A call draws on the
  upstream budget before it takes a pool, then runs `BEGIN READ ONLY`, prepares its one
  statement through the extended protocol, which refuses a second command, checks an
  operation's header against its declared columns, reads 256 rows at a time and rolls
  back. The released connection runs `DISCARD ALL`, or is terminated when that fails.
  Every connection starts with `standard_conforming_strings` on, so the server reads a
  string as the guard did. A Postgres leg has no cancel window: the broker cuts it at its
  deadline, and the leg answers at once while the driver cancels the statement behind it
  (`cancel_confirmed` null). The role's connection limit reads `skipped: budget` and
  counts no breaker failure; a failure is classed by its SQLSTATE alone, and no server
  message is logged or answered. The server's own failure, whatever the statement was,
  runs once more and counts, as a dropped connection does: a session that a shutdown, a
  crash or an operator ended (class 57 but the statement timeout), a system or I/O error
  (class 58) and corrupted data or index (`XX001`, `XX002`). `XX000` is not one: the
  server raises it for any error without a code of its own, which a statement's input
  can reach. An ad hoc statement's other error that carries a SQLSTATE, its end at the
  role's statement timeout included, frees the breaker's probe, as an error with a code
  does on ClickHouse; its cut at the deadline, which no cancel confirms, counts, as a
  client timeout does. Every ad hoc reader shares the source's
  role, which may read and end its own sessions without a grant, so the guard refuses a
  statement that names the session view or functions, or a function that runs a query
  written in a string (`pg_refused_name`).
- **Golden check.** Each operation, bound to its golden parameters, is prepared in one
  read-only transaction on one connection; the attributes the server describes must
  equal the declared columns, one row is fetched, and the transaction rolls back. The
  connection follows a call's rule: a plain one of a host that resolves off loopback fails
  the TLS item, and a deadline met after the login fails the golden item as `timeout`.

### Specs and approval

A registration's named operations are its spec (`server/live/domain/spec.py`).
`live.source.set_spec` parses it with its engine adapter's `parse_spec`: the shape, then
what no shape states (one body, one `SELECT` or `WITH` statement with no `SETTINGS` or
`FORMAT` clause, each placeholder a declared parameter of a type it binds and `Nullable`
for an optional one, bounds within the registration's limits, golden parameters that
bind), each refusal a field path, the operation's id and a fixed rule, never a value. The
card text goes through the catalog card lint. The canonical form, card texts by table and
operations by id, is what the digest (`digests.spec_digest`), the stored rows and the diff
an admin reads all take. A pending spec is one header row (`operation = ''`, the card
texts and the operation ids) and one row per operation, each holding its canonical
definition; `registrations.write_next` stamps them with the version of the registration
row written beside them, so a spec row always replaces the one its key held. A header of
another format reads as no spec and no card texts. The approved spec sent again keeps its
rows active and withdraws another pending spec; it is the pending one itself only where
its golden item does not stand, after a move to another target.

A spec may also declare `catalogues`, the [entity
catalogues](../features/knowledge.md#entity-catalogues) refreshed from its operations.
`spec.with_catalogues` reads them around every engine's parser, which never sees them, so no
engine's shape refuses or drops them; the header row stores them in canonical form, sorted
by operation, and the digest covers them, while a spec without them keeps the canonical form
and digest it had. A stored declaration this build cannot read, such as one with a later
build's field, is left out of the spec read back: its operations still serve, and its
recomputed digest is another spec's, so approving it answers `spec_incomplete`.
`live.source.set_spec` checks each one against the spec's operations, the credential mode
its operation runs under (its own, else the registration's: `model.op_mode`) and the
namespace's entity kinds before anything is stored, and the diff lists the catalogues
approving adds, changes and removes. It and `live.source.approve` also refuse a spec that
gives an operation an entity kind binds to an `audience` (`bound_operation_audience`). Both
checks read the namespace's entity kinds past the process's ontology cache, so a kind or a
binding another replica registered a moment ago is seen. The approval checks before its
golden check, which then sends nothing upstream, and again under the namespace's
registration claim just before its write; `namespace.register_ontology` holds the same
claim, inside its ontology lease, from the check of a binding it sets or changes through the
kind's write. Each holds the claim with `settle_writes`, so a write the server has not
answered keeps it until that write can no longer land, and neither lands on a check that
read the state from before the other's write. No live source write takes the ontology lease,
so the two claims are always taken in one order. The catalogue worker reads the approved
declarations of the deployment in one statement (`specs.approved_catalogues`, each header's
format and catalogues alone), reads the registration again under a run's lease and runs a
catalogue only while the spec that declares it is still the approved one, through
`broker.run_service` with a row bound of 50,000, the entity records write path's, and the
declared columns as its `fields`, so no other column counts against the size bound of the
answer the server holds: a run with more rows is cut and fails. Neither widens a bound the
upstream side applies first: a mapped operation's source worker answers at most the
operation's own `max_rows` rows within its `max_result_bytes`, over every column it maps,
and a run that bound cut short fails as `operation_cap`.

`live.source.approve` takes the digest, never the text. It reads the pending rows back,
refuses them unless they still give the digest, parses them again against the
registration's limits as they are now, and runs the golden check (item 12,
`checklist.check_spec`) before it takes the namespace's claim. The check first runs items
1 and 2 again on the host and every replica host (`checklist.reach`; a refusal fails its
item); then each operation's
statement, bound to its golden parameters, runs as `SELECT * FROM (<statement>) LIMIT 0` on
one connection to the pinned host, `limits.max_in_flight` at once, each statement bounded at
10 s and the check at 60 s (`APPROVE_CHECK_S`, below the op's 90 s client timeout), with
the `log_comment` `{"loom_check": 12, "op": "<id>"}`. The header it answers must equal the
declared columns. A failure names the operation and a fixed class, `columns_mismatch` with
the first column that differs or the class of the target's error code
(`outcomes.upstream_class`), never the target's text. A connection the check cannot make
fails the item of its cause instead: the host (1), TLS (2) for a plain connection of a
host that resolves off loopback, and the login (3) for a stored credential that cannot be
opened or a failed login. A pass activates the spec's
rows, retires the prior active spec's, clears `pending_spec`, raises `generation`,
merges the golden item into the stored items and lists the source's hosts for the org's
live calls, so while `outbound_hosts_implicit` is true the outbound host check admits
them without `outbound_hosts_allowlist`
([approved live hosts](security.md#approved-live-hosts)); `live.source.set_spec` answers
those it would add in `hosts_added`. It keeps `checked_at` and `check_ok_at`: approval
stores no item but the golden one, so it never extends serving past the check age.
`live.source.approve` is kept off MCP, since a person approves a spec. `live.source.list`
reads the listed registrations' active operations in one statement, each row counted only
under the digest its key asked for, and shows a caller the operations whose `audience`
admits it; the answer to an add, rotate, check or approval, which only a namespace admin
reads, lists every one.

### Checks and their age

The `live_registration_check` worker passes every 60 s and runs the checklist again, every
item before the golden one, on the registrations whose `checked_at` is
`live_registration_recheck_s` old, the longest unchecked first (`sources.recheck`;
`live.source.check` runs it for one registration at once). The golden item keeps what
approval found. A run is bounded at 40 s as a whole, starts only while the pass has 60 s
left before its 240 s deadline, and holds a per-registration claim
(`live.check/<org>/<namespace>/<name>`) sized from that bound, so a slow target ends its
own run, never the pass. The write reads the head again under the namespace's claim and
drops the verdict when the credential, the target or the objects changed meanwhile. A
failing run writes `refused` and keeps `check_ok_at` and `objects_json` from the last
passing one; a run cut at its bound writes only `checked_at`, which moves the registration
behind the others due. A Postgres run whose login the role's connection limit refused,
with no idle pooled connection to run on, writes nothing, so the next pass tries it
again; one that ran on an idle pooled connection keeps the stored passing login result
and `check_ok_at`, or writes nothing when none is stored. A worker run that turns a
registration refused writes a `live.source.notice` audit row, and each worker run that
reads it refused, when its namespace names a reminder inbox, sends a
`live.source.refused` inbox event, stored once per registration and UTC day, so a notice
a failed read or delivery lost goes out on a later run. Under `enforce`, a process that
has not read the approved live hosts yet runs no re-check: item 1 would refuse a host
only they list, and the refused state would stand until the next run, so the pass checks
nothing and `live.source.check` answers `BACKEND_UNAVAILABLE` with a 30 s wait
([approved live hosts](security.md#approved-live-hosts)). A registration held for its
environment tier is not run: the check reaches the target the hold keeps Loom from, so
it writes nothing and `live.source.check` refuses it with 422 `tier_mismatch`. The
worker's re-check and probe reads and its unsafe and probe gauges leave it out
(`sources.TIER_SERVES`), so held registrations never take a pass's places from the
others; `loom.live.registrations_tier_held` counts them. Its passing check then ages, so
a registration held past `live_registration_check_max_age_s` lists `stale`, and serves
again after the first check that passes once the tiers agree.

Two rules decide whether a registration serves, and the broker's classify step and
`live.source.list` read both. The first is its environment tier
(`registration_tiers.held`): a registration whose `tier_check.state` is `mismatch`
answers no call, whatever `serving` says. The second is `registrations.serving_state`
(`serving`, `check_expires_at`): a pending or refused registration reads its check state;
a ready one serves until `check_ok_at` plus `live_registration_check_max_age_s`, and reads
`stale` past it or with no passing check. Native sources have no checklist and are not
aged.

### Probes

Each pass of the `live_registration_check` worker probes first, before its re-checks, so
slow re-checks never keep a pass from its probes (`server/live/workers/checks.py`). It
reads the approved operations of serving registrations (ready, their last passing check
within `live_registration_check_max_age_s`) that call with a credential of their own
(never `connected` or `obo`, which `run_service` would skip) whose `probed_at` is at
least the spacing old, 0.9 × `source_probe_interval_seconds` rounded up to whole seconds,
which the write checks too, the oldest first, the setting read on each pass, of
the orgs the pass may take work of: the read leaves out the refused orgs and each
registration's probes check `org_registry.takes_work`. A registration the broker would
refuse is never called, so its operations cannot lead every pass. A pass starts at most
200, at most four registrations at once through `bounded_gather` and one operation of a
registration at a time, starts none after 45 s, and bounds each by 60 s or the
registration's `max_execution_s` when lower; the due operations it did not start, at
least that many when more than 200 are due, are its outcome's `probes_left`. Each probe is
`broker.run_service` with the operation's golden parameters: Loom's own call, under no
caller's reach, audited as `live.service_run`, holding its rows under its own result
lease, and kept out of `loom.live.legs`. `server/live/domain/probes.py` reads the call's
outcome: an answer is `ok`; an upstream error, a deadline, an estimate over its ceiling or
parameters that no longer bind are `failing` with a fixed reason; anything else (a rate
limit, an open breaker, a registration that does not serve, an operation an approval
dropped since the read) writes nothing, so the next pass probes again and the failure
count neither grows nor resets. A failed read of the due operations or of the failing
count notes a pass failure and leaves the re-checks to run.

`cards.write_probe` stores the outcome through the one write path: under the namespace's
registration claim, which it waits for up to 5 s since registrations of a namespace share
it, it reads the head and the operation's row again, and writes nothing when the
registration was removed, rotated or re-added (another `generation`) or serves another
spec, the row is no longer active, or another write probed it within the spacing. The row
is carried forward one version past its own, with `probe_state`, `probed_at`,
`probe_reason` and `consecutive_failures`, which counts the failing probes in a row up to
65,535. A change of state or reason writes a `live.probe` audit row. The operations of a
registration whose probe the pass stored failing are named in one
`notices.notify_owner(kind="probe_failing")` call: its `live.source.notice` audit row and
metric count a pass in which one turned failing, and its inbox event, sent on every such
pass, keeps one a day per registration, so an event a stop or a failed read lost goes out
with a later pass. The pass ends by counting the failing operations of serving
registrations into the gauge `loom.live.probe_failing_operations`, reported for ten
minutes by the workers-lease holder, which `LoomLiveProbeFailing` reads. A stop of the pass
reaches the supervisor as `PassStopped` itself, never inside an exception group.

### Cards

`server/live/app/cards.py` builds a registration's
[schema cards](../features/live-queries.md#schema-cards) and serves its catalogue card. A
schema card is a knowledge document at `live-card:<source>:<db.table>`, built by
`server/live/domain/cards.py` from the stored `objects_json`, the approved spec's card
texts and the value index, and written through `knowledge.upsert`'s handler as
`worker:live-schema-cards`, class `derived`, with the review route
`internal:live-schema-cards`. The knowledge plane refuses every other writer
at that prefix (`require_live_card_writer`, 422 `LIVE_CARD_LOCKED`) on each route that
writes, moves, restores or removes a document, so a card's text changes only through the
target's comments or an approved spec. A text write that leaves the card exactly as it is
and sends no `derived_from`, `replaces` or `change_note` passes (`writes._plan`):
`loom rechunk` sends a card's own fields again to cut it under new window settings or a
new embedder, and its rows keep the cards writer as their author. A change note is
refused, since its revision would store and serve it as the cards writer's. No document
replaces a card (`link_targets.usable_target`): another document's `replaces` naming one
answers 422 `replaces_unknown`, and its frontmatter entry is a link warning, so no
writer's text takes the card's place in what a read serves.
`loom instance import` leaves a card out, since its bundle carries no live source. The
document metadata `source_revision` holds the SHA-256 of the card's text, so a card that
did not change is told apart without reading it: a step compares the stored writer,
title, description, tags and metadata with the card it builds (`documents.fields_under`),
the title and description as the write's screen stores them (`screening.masked`). An
earlier build lets any writer change a card's fields but its text, and the card then keeps
the cards writer as its author, so this comparison, not the writer alone, finds that edit.

A cards run starts right after an add, a rotate and an approval, and after a re-check
whose run stored an `objects_json` that differs in more than a row count within its band
(`server.live.domain.cards.schema_changed`): a row count alone moves at every insert,
and no card shows it. A re-check that turns a refused registration pending or ready
starts one too, since a run leaves a refused registration's cards as they are: one
refused at its add stored the description its cards show, and has none. It starts once
the namespace's claim is released, in a task with an empty context (`detached_task`), so
it carries no caller's token and no worker pass: the check worker's pass only schedules
it, and a pass that stops never cuts it. After an add
or an approval it first refreshes the namespace's catalogue index, whose lines come from the
registration's name and id and the approved spec, never from the schema cards, so a run
that fails leaves no approved operation out of it; a rotate and a re-check change none of
them. A refresh that finds another one holding the index lease waits up to 60 s for it,
then reads the lines again, so of two changes in a row the second still reaches the
index. A process runs one such refresh per namespace: the changes that come while it
waits or runs cost one more refresh, when it ends.

A run takes steps, each in one of the process's two step slots, so a burst of schema
changes queues its value reads, and then under the registration's own claim
(`live.cards/<org>/<namespace>/<name>`, 60 s of work): a step reads the head again, leaves
a removed or refused registration as it is, and writes or retires at most 8 cards that
differ from the stored ones. A run retires only the documents the cards writer wrote under
the prefix. A card the knowledge plane refuses, such as one in which the deployment's
secret policy (`knowledge_secret_policy_default`, when set to `refuse`) finds a credential
(422 `SECRET_REFUSED`), one whose text a required regression suite holds until an admin
records passing results for it (409 `CHECKS_REQUIRED`), or a new card while the org
holds all the documents its limit allows under the Postgres authority (409
`QUOTA_EXCEEDED`, which leaves revisions open), is logged by its error's class and not
tried again in the run, so the cards after it are still written; the next run tries it
again. A step that finds an applied remove
waiting for the claim (the remove's mark, `live.cards.removing/<org>/<namespace>/<name>`)
writes nothing and lets go of the claim. The run is then tried again, as when another
process holds the claim: it reads the remove's tombstone, or goes on if the remove was
refused. The values are read once per run, before the first step's writes, and a stored
card's title and description are screened once per run. A step that finds a card write or
retirement still waiting on its publication to ClickHouse under the Postgres authority
(`address_copies.owed`), which its read of the stored cards would miss and write again,
writes nothing: the run lets go of its slot and the claim and steps again 10 s later, up
to three times in a row, so a lagging publication holds no slot another run could use. A
run takes at most 33 steps that write and ends at a step that only met cards a legal hold
keeps, or when a publication outlasts those waits; the next change resumes it. Another
process holding the claim is tried three times, 10 s apart. The value reads go to the
registration's pinned host as its user, at most `limits.max_in_flight` at once and 20 s
for all of them, each a `SELECT DISTINCT` over the first 100,000 rows that cuts each value
to 257 characters on the target, with a 10 s `max_execution_time`, the `log_comment`
`{"loom_check": 10, "part": "values"}` (item 10 described the tables) and the `query_id`
`loom_check_<hex>_values`; an Enum column's values come from its type.

An applied `live.source.remove` marks itself, then takes the registration's cards claim
(waiting 20 s for the running step, then 503 `OVERLOADED`; a cards run takes no further
step while the mark is held), answers the same 503 before it retires anything while a card
write or retirement still waits on its publication to ClickHouse, which its read of the
cards would miss, and retires every document under the name's prefix, four at a time,
whoever wrote it: the prefix is the source's, which the lock keeps every other writer from
changing, and the admin's remove is the request that deletes what is there, such as a
document an earlier build let another writer put there. Each delete runs as the cards
writer, which the lock requires, so the tombstone revision names it, and its
`knowledge.delete` audit row names the admin who sent the remove, on a single-user server
its one user (`acting_actor`); a run's retirement names the cards writer in both. For a
live source it then writes the tombstone under the namespace's claim, waiting up to 5 s
for it, which a retirement never holds. The answer's `cards_retired` counts the cards
retired. A card a legal hold keeps stays and is counted in `cards_kept`, as is one kept
while the holds could not be read, which the `summary` names apart. A failed retirement,
or a tombstone refused after it (the namespace's claim still held, an erasure of the
namespace), fails the remove, which may be sent again, and schedules a cards run, which
writes the cards of the source that still serves again. A remove of a name no source holds
retires what is left under it: a card a released hold kept, or one an earlier build's
remove left. A dry run counts the documents under the prefix and those a legal hold would
keep (all of them while the holds cannot be read, as the delete then refuses), so its
`summary`, `cards_retired` and `cards_kept` say what the applied remove would. The op's
client timeout is 180 s, and its latency budget 170 s.

`LiveCards` is the catalogue's provider of live sources (`catalog.register_provider`): a
card of type `registration` per live registration, read in three statements whatever
their number (the registrations, then their specs' operations and headers together, kept
5 s), with the operations each reader's role and subject admit (under an audience that
narrows the read, only the operations whose `audience` is empty, and none of a `connected`
or `obo` source, whose legs that audience skips, or in a namespace `LiveReach.admits`
refuses or cannot verify, such as a bot's working namespace the audience does not read,
where the gate admits the bot but every leg is `not_found`, or one whose reach cannot be
read, where every leg is `unavailable: reach_unverified`), and an index line of each
registration and operation once every replica runs migration 341. Each operation's example
call names the audience the request named (`reach.sent_argument`), so a call made from the
card reads for that audience too. An operation's line names it, its title, the first
sentence of its description, its parameters and its tags, and holds no probe state, so a
probe never embeds a line again; its search hit takes the probe state from the card, its
`next` is the card's example call, and its `audience_label` is `item_access`, or under an
audience that narrows the read its namespace's. `knowledge.catalog` narrows these cards by
`sources` and `kinds` (`live_clickhouse`) as it does a source's, and `fields` without
`mode` leaves out their mode. A registration's card is read at
`catalog://<namespace>/registration/<source>`, so a document source and a live source of
one name each keep an address of their own.

## Metrics

`loom.live.legs` {`kind`, `state`, `reason`}, `loom.live.leg_duration` (s) {`kind`,
`state`}, `loom.live.breaker_transitions` {`kind`, `state`} and `loom.live.cache`
{`outcome`: `hit`, `miss`, `shared`, `left`, `stored`}; `reason` is a coverage or
refusal reason, empty for none and `other` for anything else, so every attribute is a
closed set ([telemetry](../features/observability/telemetry.md#live-legs)). The alerts
`LoomLiveLegFailing`, `LoomLiveCeilingHits` and `LoomLiveBreakerOpen` read them
([alerts](../operations/alerts.md#loomlivelegfailing)). `loom.live.cancel_total`
{`confirmed`} counts the ClickHouse statements stopped at their deadline, by whether the
target proved each stopped. `kind` is the registration's
engine, but a `verify` leg's is its source's kind, in the leg metrics and its breaker's
transitions alike. `loom.live.verifies` {`kind`, `outcome`} counts
[fresh reads](#fresh-reads): `outcome` is the item's state or the reason none was read.
They count only the legs and reads outside [private work](#private-work), so a connected
source's search is in none of them, and its `live.leg` rows hold no outcome. The leg
metrics count callers' legs alone: a probe, Loom's own leg, is in neither
`loom.live.legs` nor `loom.live.leg_duration`. The check
pass counts `loom.live.check_failures` {`reason`} and `loom.live.owner_notices` {`kind`},
and sets the gauges `loom.live.registrations_unsafe`, which
`LoomRemoteRegistrationUnsafe` reads
([alerts](../operations/alerts.md#loomremoteregistrationunsafe)), and
`loom.live.registrations_tier_held` on the workers-lease holder; a process that loses the
lease sets both to 0, since a gauge keeps exporting its last value. Its probes set
`loom.live.probe_failing_operations`, which `LoomLiveProbeFailing` reads
([alerts](../operations/alerts.md#loomliveprobefailing)).
`loom.live.handle_refusals` {`reason`: `org_bytes`, `fleet`} counts the results not
stored as a handle: a cut call's rows, and a reduce call's, which then answer
`unavailable`.

## Rolling upgrades

The broker adds no table: its rows are audit rows of new event types, which a build
before it never reads. The registration tables are written only once every live replica
runs their migration (`registrations.require_fleet`), so a build before them, whose
namespace erasure does not know them, never meets a row; `live.source.list` serves before
that, reading an empty table. `live.source.set_spec` and `.approve` write
`loom.live_specs` under the same gate; a build before them serves neither op and lists no
operations. After a rollback, a namespace erasure the earlier build runs
leaves the namespace's registrations: request it again once this build serves alone
([rolling upgrades](rolling-upgrades.md#the-rules)). The `knowledge_live_search_*` limits
lost their old upper bounds; raise one past an old bound only after every replica runs
this build, since an older replica refuses the value. A `search.query` request's
`live_deadline_ms` is named in `ignored_args` by a build that does not know it
([rolling upgrades](rolling-upgrades.md)).
The cache, the shared calls and the per-registration limit live in each process and
start empty, so builds side by side share none of them; the upstream budget is the
deployment's, and every build that draws on it shares it. A leg's `retry_after_s` is
optional; a build that does not know it leaves it out. The check pass and the age rule run
on this build only, and an earlier build serves no ClickHouse leg; a `live.source.refused`
inbox event is written only once every live replica can erase task events, and an earlier
reader shows it by its type. A fresh read adds no table or column: a kind a build registers
no reader for reads `no_binding` there, its audit row's `locators` is one more subject
field, and its sync request is the one a delivery writes, less the delivery time.
A call that sends `estimate_only` is refused with 422 by an earlier build, whose calls take
no unknown key, so an estimate alone is never answered as a full read. An earlier build
runs a ClickHouse statement with no estimate, no kill at its deadline and no refusal of a
range that leaves out its start, and answers a too-wide range's `rewrite` with `param`,
`schema` and `value` where this build sends `text` and `params`. A leg's `estimate` is one
more audit subject field. Whom a leg runs as adds no stored shape: a build before it runs a
connected leg for any caller with a person behind it, signs no grant and serves no engine
that takes `obo`. A personal agent token's `live_accounts` claim adds none either: a build
that does not read it runs neither mode for the token, and a token minted there carries
none ([rolling upgrades](rolling-upgrades.md), rule 781).
Ad hoc SQL adds no column: an earlier build refuses a call with `source` and `sql` with
422, names `live.source.add`'s `ad_hoc_sql` in `ignored_args` and keeps the stored switch
on its re-add, so turn a source's switch on once every replica runs this build. A
`live.source.list` whose `fields` names a column an earlier build does not serve, such as
a namespace admin's `breaker`, `rate` or `pending`, is refused there with 422 naming it
in `unknown_fields`; the dashboard's Health → Sources then reads the list again with
every column, which that build answers without the column.
A Postgres registration adds no column: an earlier build refuses `engine: postgres` at
add with 422, its check pass leaves the row alone, and a call to the source reads
`unavailable: registration_refused`, as for any engine a build does not serve, so add a
Postgres source once every replica runs this build.

A live source's cards add no table: the schema cards are knowledge documents and the
catalogue lines are rows of the catalogue index. An earlier build has no live provider,
and an index refresh it runs turns each line it did not produce into a tombstone, so the
provider adds no line until every replica runs migration 341
(`server.live.domain.cards.CATALOG_LINES_MIGRATION`), and a refresh that cannot read the
replicas keeps the lines it has. An earlier build's remove leaves the source's cards,
which a remove this build serves retires, and it answers a registration card's address as
no card
([rolling upgrades](rolling-upgrades.md#the-rules), rule 640).

`loom.live_handles` is written only once every replica runs its migration
(`instances.fleet_at_cached`), so until then a cut call answers its preview and `cut`
with no `next`, and an earlier build's namespace or user erasure, which does not know
the table, meets no row during a roll forward. A build before the request fields serves a
request's `handle_ttl_s` as an unknown field, named in `ignored_args`, and refuses a page
read for the `calls` it does not send; a call's `max_rows` or `format` it refuses as an
unknown key. After a rollback the pages this build stored stay until their TTL drops
them, within 75 minutes of `live_handle_ttl_s` and the 900 s margin passing, and an
erasure the earlier build completes meanwhile leaves them: request it again once this
build serves alone ([rolling upgrades](rolling-upgrades.md#the-rules), rule 591, and the
[rollback note](../operations/upgrades.md#rollback)).

A reduction adds no table or column: its rows are the handles', and its audit rows are of
an event type an earlier build does not write. A build before it refuses a call's
`reduce` as an unknown key, and serves `reduce` beside `handle` as an unknown field, named
in `ignored_args`, answering a page of the handle's rows (rule 597).
