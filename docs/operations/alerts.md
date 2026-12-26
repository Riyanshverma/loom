# Alerts

The Helm chart ships alert rules for the Prometheus Operator, one `PrometheusRule` named
`<release>-alerts`, when `alerts.prometheusRule.enabled` is set, for a deployment that
exports Loom's metrics over OTLP into Prometheus ([kubernetes](kubernetes.md#alert-rules)).
Each section below is one rule's runbook: what it means, the first step, and where to look
next. The [telemetry](../features/observability/telemetry.md) page lists the metrics they
read. [What to alert on](monitoring.md#what-to-alert-on) gives each rule's signal, and its
[Watch](monitoring.md#watch) table the signals no rule reads, each with the reason.

A step that reads a worker's last error or outcome from `/v1/admin/workers.status` or
from `loom workers status` reads the error's text and the outcome's strings as a caller
that every org admits, and with auth off. Any other caller reads the error's class and
the outcome's numbers there: the error's text is in the server log, and the outcome's
strings and the namespace are in `loom.worker_status` for an operator with database
access ([worker status](monitoring.md#worker-status)).

## How the rules read Loom's metrics

- **Series names.** The rules use the names Prometheus's OTLP receiver gives by default
  (`UnderscoreEscapingWithSuffixes`): dots become underscores, a unit adds its suffix (`s`
  gives `_seconds`, `ms` `_milliseconds`, `By` `_bytes`, a braced unit such as `{entry}`
  nothing), a gauge of unit `1` ends in `_ratio`, a counter in `_total`, and a histogram
  gives `_bucket`, `_count` and `_sum`. So `loom.process.open_fds` is
  `loom_process_open_fds_ratio` and `loom.pg.oldest_pending_age_s` is
  `loom_pg_oldest_pending_age_s_seconds`. A receiver set to another translation stores
  other names, and the rules then match nothing.
- **One release, one job.** The receiver sets `job` to `loom/<service.name>`. The chart
  sets each pod's `LOOM_OTEL_SERVICE_NAME` to `otelServiceName`, by default
  `<fullname>.<namespace>`, and every selector and every alert carries that job, so
  releases that share a Prometheus never mix their series or their alerts. A deployment
  outside the chart exports `service.name` `loom` unless `LOOM_OTEL_SERVICE_NAME` says
  otherwise; rules copied from the chart then select the job `loom/<that name>`.
- **No tenant label.** No rule groups or matches by an org, a namespace or any other
  caller's value: one shared cause pages once, not once per tenant. The per-tenant
  drill-down each section names is where a tenant's share shows.
- **Readings every process exports alike** (fleet counts, backlogs, sweep and database
  readings) are read with `max`, never `sum`; per-process readings (pools, descriptors)
  are read by `instance`, the process's `service.instance.id` (`host:pid`).
- **A booting release stays quiet.** A process exports `loom.process.open_fds` within one
  export period of starting, before its startup probe passes, so LoomTelemetryAbsent holds
  15 minutes for a new release's pods to be scheduled, pull their image and export once. A
  rule that fires on a missing reading fires only while the release exports
  `loom.process.open_fds` and also exported it a startup probe's budget ago
  (`failureThreshold` times the longer of `probes.startup.periodSeconds` and
  `timeoutSeconds`, 15 minutes by default), so a
  release that exports nothing pages once, as LoomTelemetryAbsent.
- **Groups.** `requests`, `objectives`, `clickhouse`, `process`, `workers`, `code-tiers`,
  `vector-index`, `search`, `auth`, `retention`, `meter`, `erasure`, `labels`, `live`,
  `sources`, `access`, `governance`, `backup`, `credentials`, `links` and `answers` always
  render; `postgres` and `delivery` render with `postgres.host`, under the Postgres memory
  authority. The thresholds are starting values: the ones the chart takes from
  `alerts.prometheusRule` state their formula in `values.yaml`.
- The usage meter's rules (the `meter` group) cover server and worker processes. A `loom`
  command exports no metrics: its lost meter increments are in its own ERROR line
  ([billing](billing.md#what-can-be-lost)).
- The HyperDX and ClickStack alerts in `deploy/dashboards` are separate from these: each
  names the rule it mirrors or is a [Watch](monitoring.md#watch) row.

## LoomInstanceBackendUnavailable

One pod answers more than 20% of its requests with 503 `BACKEND_UNAVAILABLE`, at least 5
in 10 minutes, and four times the share of the other pods: its own path to ClickHouse is
broken (its node, its DNS), not ClickHouse. The rule takes the pod from the host part of
`instance` (`host:pid`) and adds up its web workers, which share that path and fail
together. A ClickHouse outage raises every pod's share together, so this rule stays quiet
and LoomServerFaultFastBurn fires instead; with one replica it never fires.

First step: the alert's `pod`, its log for the ClickHouse error, and `GET /v1/health` on
that pod. Restarting it moves it off the broken path; if the next one fails the same way,
look at the node.

## LoomNamespacesDegraded

At least one namespace has crossed the threshold on each reading for ten minutes.
The affected namespaces can change between readings. Every five minutes the storage
probe groups the last 15 minutes of `loom.agent_events` by org and namespace. It counts
requests with an SLO class, excluding unassigned scopes, marked or reserved rows,
benchmarks and background work. Each reason has its own floor.

- `server` counts namespaces with at least 20 requests and more than 10% server faults.
- `latency` counts namespaces with at least 20 successful requests and more than 10% of
  them slower than their individual budgets.

A single namespace can cross both thresholds. Lower traffic stays in the ledger.
Only the counts and check time leave ClickHouse. The rule reads the latest check
across replicas and ignores a reading after 15 minutes.

For a platform operator with access to the full ledger, the
[namespace health dashboard](../../deploy/dashboards/namespace_health.json)
lists up to 100 affected scopes. Bind `checked_at` to the Unix seconds from
`max(loom_sli_namespace_check_time_seconds{job="<job>"})` at the alert time.
Bind both `org` and `namespace` from one row on the detail panels. Check the slow
operations and their p95 and p99, then open the latest failing request by its id in
[the logs and traces](monitoring.md#logs-traces-and-query-attribution).
Keep tenant names and request ids out of alert labels and shared dashboards.
A repeated query can see late inserts or erasures.

## LoomOrganizationsDegraded

An organization exceeds the [same thresholds](#loomnamespacesdegraded) across its
combined requests. The query adds the requests before applying the floor. Two
namespaces with ten requests each and three server faults between them cross the
organization threshold even though neither namespace has enough calls alone.
The alert fires after ten minutes. The organization can change between checks.
Keep this fleet warning and the [full ledger dashboard](../../deploy/dashboards/namespace_health.json)
on the platform operations channel. The first panel lists affected organizations.

### Alerts for the signed-in organization

The dashboard header shows a warning to a signed-in organization administrator
when the organization total or a namespace crosses a threshold. It reads the
last 15 minutes on opening the dashboard and every five minutes while visible.
These are current readings, so the administrator can see them during the fleet
alert's ten-minute wait. Open the warning to see up to 20 affected scopes,
with the organization total first when it crosses a threshold.

`POST /v1/admin/requests.alerts` checks the requested org against the signed-in
administrator's own org. The server applies the administrator's namespace
permissions before counting. The total covers only those namespaces. Opening
another organization as a platform administrator shows no alerts there.
The dashboard clears the reading on an account change or a failed read.
A missing warning alone cannot confirm that the service is healthy.

## LoomNamespaceCheckStale

Process metrics are arriving but the namespace check time is missing or at least
15 minutes old. A cached reading can outlive a failed storage probe. Check the
workers lease, then `system.query_log` for `log_comment = 'otel.probe.namespace_health'`.
The probe needs SELECT on the ledger and runs with two threads, a five-second
execution limit and 128 MiB of memory. A timeout or exception leaves the affected
count unknown. A successful check of an empty window reports zeros.

## LoomLedgerDropped

The number of lost ledger rows rose in 15 minutes. Group the increase in
`loom_ledger_dropped_total` by instance and reason. For `queue_full` compare arrival
rate with insert latency. For `flush_failed` find the failed insert in the process
log. For `batch_repeat` check repeated server refusals in one MCP batch.
Until the loss stops, use request metrics and traces beside the incomplete ledger.

## LoomSliRollupStalled

For ten minutes the worker with the latest namespace check has reported no SLI
mark or a mark over ten minutes behind. Check `system.view_refreshes` for
`sli_minute_refresh`, its last success and exception. If the refresh succeeds,
check that the probe can read `loom_telemetry.sli_minute`. Use the request ledger
for the missing interval while the refresh catches up.

## LoomSliRollupMissedRows

`loom.sli.rollup_missed_rows` reads above its low of the last 30 minutes: more request rows
reached the ledger after the SLI rollup's mark had passed them. Their insert committed more
than 70 seconds after ClickHouse took the rows, so `loom_telemetry.sli_minute` never counts
them, and `ops.incidents` and the SLO dashboards undercount those minutes; the objective
rules read Prometheus's request counters, not the rollup. The storage probe counts the rows
of the last day every five minutes on the workers-lease holder, so a count holds for a day
after its rows and falls as they leave the day. Against the 30-minute low, new missed rows
fire while older ones leave, and rows leaving alone do not.

First step: the slow ledger inserts in `system.query_log` around those minutes, the
`INSERT`s into `loom.agent_events` that ran over 70 seconds, and the ClickHouse server that
ran them. A small count can be left alone. A refold of the rollup counts the rows, but it
truncates `sli_minute`, which keeps 400 days, and reads back only the last 31 days of the
ledger: back up `loom_telemetry` first or lose the older minutes, and expect the newest
minutes to read empty for the 12 hours it runs
([the SLI rollup's database](../architecture/clickhouse.md)).

## LoomReadAuditBehind

A process's read batch lost read receipt rows in the last 10 minutes
(`loom.read_batch.dropped_rows` rose for `loom.read_receipts` or
`loom.read_receipts_private`), or a receipt row has waited over a minute in a batch that
sends every half second (`loom.read_batch.queue_age_s`). The reads were answered; the
record of which revision of which item each one served has a gap. A batch drops rows past
10,000 queued rows, and an insert that fails is not sent again, so a store that is slow or
refusing inserts loses rows instead of slowing reads
([read receipts](../architecture/read-receipts.md#cost)).

First step: the server log's `read_receipts` lines (`rows dropped past the queue bound`,
`insert failed`) on the alert's processes, then the receipt tables' `INSERT`s in
`system.query_log` for their errors and durations. A refusing insert names its cause (a
column a migration has not added, a full disk); a slow one points at the ClickHouse server
that ran it. Rows already lost do not come back.

## LoomReadReceiptsRefused

Reads were refused in the last 10 minutes because their read receipts could not be
committed before the reply (`loom.read_receipts.commit_refused` rose).
`audit_reads_required` covers these reads (`bots`: a bot's reads, and the reads a bot makes
for a person; `all`: every read with a caller's token), and a covered read never drops its
receipts: it answers 503 `BACKEND_UNAVAILABLE` with reason `read_receipts_unavailable` and
serves nothing. A commit waits for a majority of the receipt table's replicas, so on a
two-replica self-hosted ClickHouse one replica down refuses every covered read
([required receipts](../architecture/read-receipts.md#required-receipts)).

First step: `/v1/health` and `system.replicas` (`active_replicas` below `total_replicas` for
`read_receipts` or `read_receipts_private`), then the server log, which has a line for
each cause but one, at most once a minute:

- `read receipts not committed to <table>`: no quorum or the store did not confirm the
  insert, with the ClickHouse error;
- `read receipts not written: … (the read was refused)`: a live replica is older than
  the receipts' migration, or the list of live replicas was not read;
- `read receipts of <op> not recorded (the read was refused`: the rows could not be built.

A read refused because too many of the process's receipts already waited on their commit
logs no line: `loom.read_receipts.commit_wait` shows the commits that hold them, running
near their 5-second quorum wait.

Bring the stopped replica back. To keep serving through one replica's loss, add a third
replica in a third zone or move to shared storage; until then, `audit_reads_required` set
to `off` serves the reads with their receipts queued after the answer (`loom settings set
audit_reads_required off`).

## LoomRateLimiterAdmittedOnError

Calls were admitted in the last 15 minutes while the rate limiter raised
(`loom.ratelimit.admitted_on_error` rose). `ratelimit_on_error` is `admit`, or
`admit_interactive` and a person's own interactive read met the error, so those calls ran
with no bucket drawn: no namespace, org, caller or bot limit held them. Under the default,
`refuse`, a limiter error answers 503 `BACKEND_UNAVAILABLE` with reason
`rate_limiter_unavailable` instead, which `loom.ratelimit.refused_on_error` counts and the
server-fault rules read
([rate limits](../architecture/failure-and-recovery.md#rate-limits)).

First step: `ops.incidents` lists an `admission` entry per limiter gate with the error's
kind, and the server log holds one `rate limiter failed at the <gate> gate` line per gate
every 15 minutes with the counts. A shared bucket table that cannot be opened or written
(the host's `ratelimit_shared_path`, its disk) is the usual cause; fix it, or set
`ratelimit_on_error` back to `refuse` (`/v1/admin/settings.set`, applied on the next error)
to stop admitting unmetered calls while it is fixed.

## LoomAfterWriteStepBehind

A process has a task of the alert's `step` that `after_write.schedule` queued more than five
minutes ago and that has not ended, for 10 minutes (`loom.after_write.oldest_step_seconds`).
A request queues most such steps to run after its answer, and a background pass queues some
of the same beside its own work (a publication lane's `loom-bm25-late-rows`, the expiry
sweep's `loom-graph-settle-held`). A step's caller does not wait for it; what it writes is
late. For a write, that is its vectors, its search document, its conflict verdict or its
entity graph rows, and a search may not find or rank the write until it lands; for a read,
its trace or its bookkeeping (`memory.search.trace_log`, `memory.served`, `memory.ask.*`). A
detached task, which drains a queue such as the read batch's, is not counted, nor is a step
queued under [private work](../architecture/live-broker.md#private-work) or later in a
[marked request](../architecture/live-broker.md#marked-requests). The steps run in the
process that queued them, beside its requests or its passes, and wait on what their
statements and model calls wait on: the process's ClickHouse pool, the service's inserts, a
provider and, under the Postgres memory authority, the process's Postgres pool, whose
connection a step waits for up to `LOOM_PG_STATEMENT_TIMEOUT_MS`, as background work does
([connection budget](postgres.md#connection-budget)).

First step: `memory.ask.deferred_consistency` waits on the consistency judge's model call,
each attempt bounded by `LOOM_LLM_REQUEST_TIMEOUT_S`: look at the model provider.
`loom-conversation-embed` waits on the embedding provider, one call for each 10 turns its
thread queued, and on the thread's lock: look at the embedding provider. A turn it has not
stored after five minutes is stored by [the conversation embedding
repair](#loomconversationembedrepairbehind). For any step, read the statements it still runs
on every replica (`clusterAllReplicas` over `LOOM_CH_CLUSTER`) and those it ran in
`system.query_log` the same way: each carries its caller's `log_comment`, a request's or a
pass's, with the step's name after it.

```sql
SELECT elapsed, Settings['log_comment'] AS tag, query
FROM clusterAllReplicas('<cluster>', system.processes)
WHERE has(splitByChar(' ', Settings['log_comment']), {step:String})
ORDER BY elapsed DESC
```

A write request's step also has one row in `loom.write_trace` once it ends (a pass's has
none), so a stuck one has none yet, but the steps that ended around it show where the time
went: a `provider_ms` near `latency_ms` points at the model provider, and `span_ms` names
the span that grew ([where a write's time
went](../guides/debugging.md#where-a-writes-time-went)). Then the process's ClickHouse pool
([LoomClickHousePoolSaturated](#loomclickhousepoolsaturated)) and, under the Postgres memory
authority, its Postgres pool ([LoomPostgresPoolSaturated](#loompostgrespoolsaturated)).

```sql
SELECT toStartOfFiveMinutes(ts) AS t, count() AS steps,
       quantile(0.99)(lag_ms) AS lag_p99_ms, quantile(0.99)(latency_ms) AS run_p99_ms,
       quantile(0.99)(provider_ms) AS provider_p99_ms
FROM loom.write_trace
WHERE step = {step:String} AND ts > now() - INTERVAL 1 HOUR
GROUP BY t ORDER BY t
```

## LoomLatencyBudgetFastBurn

Over the last hour and the last 5 minutes, more than 14.4% of one SLO class's `ok` requests
ran past their op's latency budget, with at least 20 `ok` requests in the hour: the class
spends 2% of the [latency objective](monitoring.md#request-objectives)'s 30-day error
budget an hour, against the 1% of requests over budget the objective allows. It is a
warning: no production deployment has confirmed the op budgets.

First step: the class's ops by their over-budget rate, with the alert's job and class:

```promql
sum by (loom_operation) (rate(loom_requests_total{job="loom/<name>",
  loom_slo_class="<class>", loom_status_class="ok", loom_over_budget="true"}[1h]))
```

Then the slow op's request rows in `loom.agent_events` with `latency_ms > budget_ms`: the
work keys in their `args` (`out_ch_elapsed_ms`, `out_ch_share_wait_ms`, `out_pg_wait_ms`)
say where the time went, and `log_comment` in `system.query_log` names the op's slowest
statements ([query attribution](monitoring.md#logs-traces-and-query-attribution)).
`POST /v1/admin/budget.violations` gives the same requests per namespace, sampled, without
the restricted namespaces the caller may not read. A Loom
far from its ClickHouse misses every budget by the round trip:
`LOOM_LATENCY_BUDGET_MULTIPLIER` scales them.

## LoomLatencyBudgetSlowBurn

Over the last 6 hours and the last 30 minutes, more than 6% of one SLO class's `ok`
requests ran past their op's latency budget, with at least 20 `ok` requests in the 6 hours:
the class spends 5% of the latency objective's 30-day error budget in 6 hours. A steady
regression rather than an incident.

First step: as for LoomLatencyBudgetFastBurn, over `[6h]`.

## LoomServerFaultFastBurn

Over the last hour and the last 5 minutes, more than 1.44% of requests failed on the
server, with at least 5 failures in the hour: 2% of the 99.9% objective's 30-day error
budget an hour. The share is the [server-fault ratio](monitoring.md#server-fault-slo),
which counts server-class requests, bearers refused because the revocation list is not
loaded, and requests a process refused before any route ran. A pod whose ClickHouse fails
stays in rotation and answers 503 `BACKEND_UNAVAILABLE`, so a ClickHouse outage shows here.

First step: `GET /v1/health` on a pod names the failing dependency. Then the server-class
codes, with the alert's job:

```promql
sum by (loom_error_code) (
  rate(loom_request_errors_total{job="loom/<name>", loom_status_class="server"}[1h]))
```

and `loom_process_refusals_total` by `loom_error_code` for a process that refuses everything
(`CONFIG_DRIFT`, `AUTH_UNAVAILABLE`). A planned model change refuses with
`MODEL_CHANGE_IN_PROGRESS` and fires both server-fault burns: silence
`alertname=~"LoomServerFault(Fast|Slow)Burn"` from its start until 30 minutes after it ends,
when the slow burn's short window no longer holds its refusals.

## LoomServerFaultSlowBurn

Over the last 6 hours and the last 30 minutes, more than 0.6% of requests failed on the
server, with at least 5 failures in the 6 hours: 5% of the 99.9% objective's 30-day error
budget in 6 hours.

First step: the server-class codes, as for LoomServerFaultFastBurn, over `[6h]`; a code
that stands out is a dependency failing now and then. A planned model change fires this
alert too, up to 30 minutes after it ends: silence it with the fast burn.

## LoomClickHousePoolSaturated

A process has had statements waiting for a ClickHouse pool slot for 10 minutes and refused
some with 503 `OVERLOADED`: it runs out of connections.

First step: the process's `loom_ch_pool_in_use_ratio` against its pool size, and
`system.processes` on ClickHouse for slow statements tagged with its workers or ops
([query attribution](monitoring.md#logs-traces-and-query-attribution)). Slow statements
hold the slots; otherwise the traffic is past the pool, and more web replicas spread it.

## LoomSearchScanPoolHeld

Under the Postgres authority, at least 80% of the cell's pool of search scan slots
(`LOOM_MEMORY_SEARCH_CELL_POOL_SLOTS`) has been held for 5 minutes. An org claims the pool
only once its own slots (`LOOM_MEMORY_SEARCH_ORG_VECTOR_SLOTS`) are all held, so one or a
few orgs search well past their own share; once the pool is full their searches wait for a
slot or answer 429 `RATE_LIMITED`, while orgs within their own slots are not refused
([search cost per tenant](../architecture/failure-and-recovery.md#search-cost-per-tenant)).

First step: the orgs holding the pool, from the cell's Postgres:

```sql
SELECT holder_org, count(*) AS held
FROM loom.org_scan_slots
WHERE org = '' AND held_until > clock_timestamp()
GROUP BY holder_org ORDER BY held DESC;
```

An org that holds most of the pool for long searches past what the cell was sized for: hold
it to its own request cap ([set one org's request
cap](cell-administration.md#set-one-orgs-request-cap)), or place it on a cell with room. A
pool held by many orgs at once means the cell as a whole is past its peak ([scan
slots](cell-administration.md#size-a-cells-search-scan-slots)).

## LoomRerankSkipping

Over 15 minutes, more of one rerank endpoint's calls timed out or failed than
`LOOM_KNOWLEDGE_SEARCH_RERANK_SKIP_INCIDENT_SHARE` (0.2) allows, with at least 20 calls.
Each of those searches served its fused order instead and named the skip in its coverage
(`coverage.legs[].rerank`). The `endpoint` label is the endpoint's configured name, or the
builtin's kind (`builtin:local`, `builtin:cohere`, `builtin:openai`).

First step: compare the endpoint's call time with its timeout. Its median call, with the
alert's job:

```promql
histogram_quantile(0.5, sum by (le) (rate(
  loom_rerank_duration_milliseconds_bucket{job="loom/<name>", endpoint="<endpoint>"}[15m])))
```

A median close to the endpoint's `timeout_s` (`LOOM_RERANK_ENDPOINT_OPTIONS_JSON`, else
`LOOM_KNOWLEDGE_SEARCH_RERANK_TIMEOUT_S`) means the endpoint is too slow for its head:
raise the timeout with `loom settings set rerank_endpoint_options_json`, lower
`LOOM_KNOWLEDGE_SEARCH_RERANK_TOP`, or give the endpoint more capacity. Skips by `reason`
`error` mean the endpoint refused or failed the calls: read its own log, and the
`rerank.call to <endpoint> failed` lines of the server log, which name the error's kind
and an answer's status, never the endpoint's URL or token. The searches a namespace ran
against the endpoint, from the ledger, where a builtin is named with its model or alias
(`builtin:local:<alias>`), so the `endpoint` label matches it as a prefix:

```sql
SELECT namespace,
       countIf(args['out_rerank_state'] = 'skipped'
               AND args['out_rerank_reason'] IN ('timeout', 'error'))
         / countIf(args['out_rerank_state'] != '') AS skip_share,
       count() AS searches
FROM loom.agent_events
WHERE org = {org:String} AND ts >= now() - INTERVAL 15 MINUTE
  AND operation IN ('search.query', 'knowledge.search')
  AND (args['out_rerank_endpoint'] = {endpoint:String}
       OR startsWith(args['out_rerank_endpoint'], concat({endpoint:String}, ':')))
GROUP BY namespace ORDER BY skip_share DESC LIMIT 20
```

A ledger `timeout` also counts a `search.query` rerank whose section had 50 ms or less
left, before the call or while it ran, which the alert leaves out.

## LoomReplicaDown

For 2 minutes, a ClickHouse replica of the deployment's tables has not been active: Keeper
holds no session for it. The workers-lease holder reads `system.replicas` for the read
receipts' table and exports `loom.clickhouse.replicas_inactive`; one server and shared
storage always read 0. While one replica is down, restrictive changes and removals are in
force on the live one: a removal's mutations wait for every active replica, and a quorum
insert on two replicas waits for both, so reads that must commit their receipts are refused
until it returns ([required receipts](../architecture/read-receipts.md#required-receipts)).

1. Note when the replica stopped: the alert's start less its 2 minutes, less the replica's
   last `absolute_delay` in `system.replicas`. An earlier time only makes more again in step
   3.4.
2. Bring the stopped replica back as usual. It catches up from the live one, and nothing
   else is needed.
3. If the live replica is lost before the stopped one returns, keep every Loom server and
   worker stopped, then:
   1. Start the returning replica.
   2. On it, for each Loom database, `LOOM_CH_DATABASE` and `LOOM_CH_TELEMETRY_DATABASE`,
      drop the lost replica from every replicated table, then from the `Replicated` database
      itself ([replicated MergeTree tables](deployment.md#replicated-mergetree-tables)):

      ```sql
      SYSTEM DROP REPLICA '<lost replica>' FROM DATABASE <database>;
      SYSTEM DROP DATABASE REPLICA '<lost replica>' FROM SHARD '<shard>' FROM DATABASE <database>;
      ```

      Until the second runs, every DDL on that database, a migration's included, waits for
      the lost replica until `distributed_ddl_task_timeout` and then fails, and the cluster
      the database names still lists it. Each statement refuses the replica's own name, so
      a mistyped name fails rather than dropping the live replica's metadata.

   3. Remove the lost host from the cluster `LOOM_CH_CLUSTER` names, in the returning
      replica's configuration, and wait until `system.clusters` no longer lists it: Loom
      reads every replica of that cluster and skips none, so while it lists the lost host
      every Loom command fails as it ends. Wait until `system.replication_queue` holds no
      fetch of a part only the lost replica had.
   4. Run `loom reconcile --restored clickhouse --point <time from step 1> --report r.json`,
      read the report, then run it again with `--apply` and another `--report`
      ([replaying the governance journal](backup-and-recovery.md#replaying-the-governance-journal)).
      It exits 3 when the report lists a change to make again (`re-issue`): under the
      ClickHouse authority, a token revocation or a memory deletion is one.
   5. In the report, `journal.last_record_committed_at` marks where the journal ends. A
      change committed after it and before the loss was not drained and is lost. Under the
      Postgres authority its outbox row is in Postgres and was replayed.
   6. Start one Loom process against the returning replica with
      `LOOM_BACKGROUND_WORKERS=off`, on an address no client uses, and make again through it
      each change the report lists to make again and each lost one from step 5 (the
      report's checklist). Then start the workers and serve.
   7. Add a new replica in place of the lost one: an empty ClickHouse, under the lost
      replica's name or another, on which you create both Loom databases as on the first
      install. Each takes its tables from the live replica, and each table its parts. Add it
      back to the `LOOM_CH_CLUSTER` cluster once `system.replicas` counts it active.

The alert clears once every replica is active again.

## LoomTelemetryAbsent

No process of this release has exported `loom.process.open_fds` for 10 minutes, and the
rule holds 15 minutes. Every process exports it each period whatever its traffic, so the
release is down, its OTLP export fails, or its pods export under another `service.name` than
the rules select. A new release, or one whose job changed with `otelServiceName`, exports
nothing until its pods are scheduled, pull their image and export once.

First step: the pods' state, then a pod's log for the OTLP exporter's errors and its
`LOOM_OTEL_EXPORTER_OTLP_ENDPOINT`, and the job the receiver shows for its series.

## LoomFileDescriptorsHigh

A process holds more than half its soft file-descriptor limit for 10 minutes. A count that
keeps rising is a leak; at the limit every new connection and file open fails with
`EMFILE`.

First step: the process's `loom_process_open_fds_ratio` over a day. A steady rise points
at a leak: `ls -l /proc/<pid>/fd` in the pod shows what is open. A level count near the
limit needs a higher limit for the container.

## LoomWorkerFailing

A supervised worker failed three passes in a row; the supervisor logs
`<worker>: DEGRADED`. A streak counts passes, so an hourly worker fires on its third failed
pass. A process that loses the workers lease exports a streak of 0 from then on, so the
new holder's passes decide, and a worker held for an LLM under `LOOM_LLM_PROVIDER=none`
exports 0 from the moment `none` takes effect, whatever wait it is in: it starts no pass,
and a pass already running exports 0 if it ends while `none` still holds.

First step: `/v1/admin/workers.status` (a platform admin's token) names the worker's last
pass, the process that ran it and its error
([worker status](monitoring.md#worker-status),
[troubleshooting](troubleshooting.md#a-worker-fails-every-pass)). For `erasure_reclaim`,
the steps are those under [LoomErasureCompactionBehind](#loomerasurecompactionbehind),
including the grants to check when a remote replica answers code 497.

## LoomWorkerFailingOften

A worker failed at least 5 passes in 30 minutes, over half of its passes, while its
failure streak reads under 3: a frequent worker failing on and off, whose streak keeps
resetting.

A worker held for an LLM under `LOOM_LLM_PROVIDER=none` runs no further pass, but its
failures stay in the 30-minute window, including that of a pass running when `none` took
effect. The alert fires while they meet its condition and clears at most 30 minutes after
the last of them. A held worker's streak reads 0, so when failures that meet the condition
end in 3 or more in a row, this alert fires in place of `LoomWorkerFailing`.

First step: the worker's passes in `/v1/admin/workers.status` and its log lines, which
name the errors; an intermittent failure is often a timeout against ClickHouse or
Postgres at a busy hour.

## LoomWorkerSuccessOld

A supervised worker has not finished a pass that ended ok or idle within its objective,
in the process that runs it. The objective is the bound past which
`/v1/admin/workers.status` reads the worker `stalled`: three of its waits, or one wait and
one whole pass when that is longer, a wait being the longer of its interval and its idle
interval. A pass with a failed leg is no success, so a worker that keeps finishing with a
failed leg fires here even while its passes end. The age starts at the worker's last
successful pass in the deployment when the process starts it, or at the process start when
none is recorded, and a process that stops running the worker (a lost lease) stops
exporting it, so the new holder's passes decide. A worker held for an LLM under
`LOOM_LLM_PROVIDER=none` exports no age from the moment `none` takes effect, since it runs
no pass and `workers.status` reads it off; its age starts again at its first look once an
LLM is in force.

First step: `/v1/admin/workers.status` (a platform admin's token) names the worker's last
pass, its status and its error ([worker status](monitoring.md#worker-status)). A worker
that fails also raises [LoomWorkerFailing](#loomworkerfailing); one whose passes stopped,
or never end, raises only this alert: look for a pass held at its deadline or a process
that stopped running it.

## LoomTraceOrphans

A process exported trace roots in the last hour that no request, worker pass or registered
origin opened, for 15 minutes. Each entry point opens one root span and names its origin in
`loom.root` (an HTTP op, an MCP tool call, a chat answer, a worker pass, a live leg, a CLI
command or one unit of background work); any other root is an orphan, whose spans show
apart from the work that caused them. The count is per process: each process counts the
roots it exported and the rule fires per `instance`. A server process shows the same count
as `trace_orphans` on its `/v1/health`. Workers in a child process
(`LOOM_WORKERS_PROCESS=child`, the default) answer no `/v1/health`: their count shows only
as that process's `loom.health.problems` and `loom.trace.orphan_roots` series. Work that
can touch private sources runs untraced and is never counted.

First step: in the backend the configured trace exporter sends to, filter the last hour's
spans on `loom.trace.orphan = true` and group them by span name and instrumentation scope.
With the ClickHouse traces table, for example:

```sql
SELECT SpanName, ScopeName, count()
FROM default.otel_traces
WHERE SpanAttributes['loom.trace.orphan'] = 'true' AND Timestamp > now() - INTERVAL 1 HOUR
GROUP BY 1, 2
ORDER BY 3 DESC
```

The fix is in code: the span name and scope name what opened the orphan, which needs a root
of its own or to run untraced. File an issue naming the span. Raise
`alerts.prometheusRule.traceOrphansThreshold` to silence a known orphan while its fix
waits; the alert clears an hour after the last one.

## LoomStuckWork

The oldest work of one kind in a process has run `stuckWorkBudgetFactor` (2) times its
budget, for `stuckWorkFor` (10 minutes). The alert's `kind` label names which:

- a `request` is an HTTP op or an MCP tool call, aged by its Loom time (its wall time less
  its waits on model providers, live upstreams and gates) against the largest budget its op
  holds a call of its consumer to, its base budget or a shape's;
- an `answer` is an assistant answer, from admission until its slot is given back, against
  `LOOM_ASSISTANT_ANSWER_TTL_S`;
- a `live_leg` is one leg of a live read, against the deadline of the read that runs it.

Each process exports the `loom.inflight.*` gauges for its own work, so this query, with the
alert's `kind`, names the process and the transport whose ratio fired:

```promql
max by (instance, loom_transport) (loom_inflight_oldest_budget_ratio{kind="request"})
```

The work is still running, so no ledger row names it yet. The first metrics export that
reads an entry at twice its budget logs one warning, `work in flight at N times its budget`,
with `kind`, `op` (`-` for an answer or a leg), `request` (the request id), `age_s` and
`budget_s` (in seconds), and no tenant, argument or content; a process that exports no
metrics logs none. At the chart's defaults the alert fires about ten minutes after that
line.

First step, by kind:

- `answer`: the answer runs past the time-to-live that ends its model run, so its response
  or its close has not ended. It holds one of its namespace's answer slots in that process,
  and askers there read `OVERLOADED` once every slot is held
  ([failures](../architecture/assistant.md#failures-and-next-steps)). The warning's request
  id is the answer's, and its `assistant.ask` ledger row appears once the slot is given
  back.
- `request`: the warning names the op and the request id while the call runs, and the
  ledger row of that request id appears when it ends. A request that never ends is a hang:
  report it in an issue with the warning and a stack dump of the process taken before it
  restarts. A restart ends it.
- `live_leg`: the read that ran the leg returned it as `cut_off: deadline` and cancelled
  it, but the leg has not ended: its engine's runner does not stop when cancelled. The
  `live.leg` audit rows of the warning's request id name the registration and its engine;
  report it in an issue with the warning. An upstream that answers with errors is
  [`LoomLiveLegFailing`](#loomlivelegfailing).

## LoomAuditVerifyBehind

Audit rows older than four hours are not verified yet, for 30 minutes. The runbook is in
[monitoring](monitoring.md#audit-verifier-behind).

## LoomConversationEmbedRepairBehind

The conversation embedding repair walk has trailed the end of its window by more than an
hour, for 30 minutes (gauge `loom.conversation.embed_repair_lag_seconds`).
`conversation.append` answers once the turn is stored and builds its vector after the
answer; a turn whose vector did not land then is found by its words at once and by meaning
only once the `conversation_embed_repair` worker embeds it. The walk takes turns five
minutes old that still owe a vector, at most 100 tries a pass, and never reaches a turn
older than `conversation_embed_repair_window_seconds` (a day by default). A turn whose text
failed its embed on the walk (too long for the model, or refused or not answered while the
provider embedded a probe) is not tried again. A turn of a thread whose lock stays busy, of
an identity whose calls are held, or of an org whose key a metering gateway refuses is left
for a later pass: the walk goes on with the other turns, but its cursor stays before the
first such turn, which sets the lag this alert reads, and a later pass embeds them once the
hold ends. A pass that walks every page it may read steps past them.

First step: the worker's `last_outcome` in `loom workers status`. `tried` counts the walk's
tries; each ends `embedded`, `failed` (the turn's text was too long for the model, or the
provider refused it or answered no call of it while it embedded a probe, or the store
failed), `busy` (its thread's lock stayed held; the thread's later turns in the pass are
counted `busy` without a try), `held`, or none of them, for a turn whose embed failed as
every turn's would, where the walk stops. `held`: the call was held for the turn's identity
(its org and whatever of its namespace, writer and user the gateway's identity headers name)
or, behind a metering gateway that refuses the org's key, for its org; until the hold ends,
the passes leave that identity's or org's turns without a try and count them `held`. An org
whose model calls were switched off during the pass is counted once, and its turns are
passed over. A turn the walk finds deleted, expired, high or embedded meanwhile is counted
in none and costs no try.

- `failed` near `tried`: the turns' texts are too long for the model, or the provider
  refuses them or answers no call of them while it embeds a probe, or the store fails; the
  errors are in the server log. The appends' own embeds failed too, which is why the walk
  has this many turns.
- `tried` at 100 on every pass with `embedded` near it: more turns lack a vector than a pass
  embeds, so the appends' own stores are failing. Look in the server log for
  `its vector was not stored` and for embedder errors.
- `busy` high: some threads' locks stay held past the walk's 30 s wait, by their own stores
  after a burst of turns; their turns hold the cursor, and a later pass embeds them once the
  lock is free.
- The cursor stays on one turn pass after pass, the pass's error naming
  `ProviderUnavailableError`, `RetryBudgetExhaustedError`, `ProviderRefusedError`,
  `CredentialsRefused`, `EgressRefused`, `GatewayRequiredError` or `SwitchUnread`: every
  turn would fail alike, so the walk waits on that turn until the cause ends. The embedder
  fails the turn and then a probe sent after it, sheds calls (past this server's retry
  share, or rate limited) or fails in a way no text explains; the provider refuses the
  deployment's key or model; the deployment's outbound or gateway settings refuse its host;
  or this process cannot read the model-call switch. With no such error, a turn left for a
  later pass holds it, and `busy` or `held` is counted on every pass.
- `held` on every pass: the gateway refuses or defers an identity's calls or an org's key,
  or what names an identity cannot be read. A later pass embeds the held turns once the hold
  ends, except those of an org whose model calls are off, which stay without a vector, found
  by their words.

## LoomIntegrityInvariantBroken

One of the `loom.integrity.*` gauges that read 0 on sound data is above 0: the integrity
census, which walks every org on the workers-lease holder, found stored data that breaks an
invariant. The defect already happened and will not drain; the gauge holds until a repair
clears it, and drops within two walks of the repair. `graph_facts_unlinked`,
`divergent_entities`, `tombstone_status_drift`, `active_past_valid_to` and
`orphan_graph_namespaces` are left out: they read above 0 on ordinary data ([integrity
invariants](monitoring.md#integrity-invariants)).

First step: the gauge that reads above 0, then its repair in the
[integrity table](monitoring.md#integrity-invariants).

## LoomSlackFollowBehind

An active Slack source has not followed Slack's deletions and edits for more than 26
hours, for an hour (gauge `loom.knowledge.slack_follow_lag_seconds`, by `check`: `walk`
reads `slack_changes_reflected_at`, the oldest finished daily walk of the source's
channels; `recent_replies` reads `slack_reply_edits_reflected_at`, the recent reply
round's served time). Messages of today and the two UTC days before still leave at the
next sync; older deletions and edits wait for the walk. It also fires when a channel a
Slack source follows by name has waited for its notice longer than
`knowledge_source_pending_notice_incident_days`, for an hour (check `notice_overdue`: the
seconds past that bound); nothing of such a channel is read yet.

First step: `loom knowledge source list` (`knowledge.source.list`) prints a line per Slack
source with its follow times, and names the one past 26 hours. Its `status` and `error`
say whether its turns fail or are rate limited.

Causes and remedies:

- **A turn larger than its share.** A Slack turn spends at most 25% of the pass's start
  window; a source with many busy channels needs more turns for one walk. Raise
  `knowledge_source_sync_max_pass_seconds`, or lower
  `knowledge_source_sync_full_interval_seconds` so each walk starts sooner (every source
  then lists in full more often). A spent `knowledge_source_sync_documents_per_turn`
  holds a turn's writes back too.
- **More sources than the passes turn.** Each workers pod runs up to
  `knowledge_source_sync_concurrency` sync turns at once (4 by default), Slack and every
  other kind alike: about 20 typical Slack sources a pass on each pod at the defaults.
  Past that, each pass starts the sources it has time for and the next pass resumes at
  the first that did not start, so `last_synced_at` of the Slack sources falls further
  behind than one pass plus the sync interval. Raise `knowledge_source_sync_concurrency`,
  add a workers pod, or raise `knowledge_source_sync_max_pass_seconds`: each 600 s more
  holds about 5 more Slack turns one after another, about 20 more sources a pass on each
  pod at the default concurrency. When one token's turns end `rate_limited`, split its
  sources over more Slack apps, each with its own Slack limits.
- **A walk that grows with the source's age.** The walk lists every message since each
  channel was added, so an old, busy source's walk needs more turns each month
  ([sizing](../guides/slack-channels.md#sizing)).
- **Channels waiting for their notice** (`notice_overdue`). `ops.incidents` names the
  sources in `notice_waiting_sample`, and
  `loom worklist --namespace <ns> --kind channel_pending_notice` lists the channels to a
  namespace admin, who posts the notice in each and confirms it from the source's
  details on the dashboard or with `loom knowledge source update --confirm-channel`. A
  channel not to be read is settled by removing the app from it (it leaves the list
  after two syncs, nothing read) or by an `exclude` pattern
  ([follow channels by name](../guides/slack-channels.md#follow-channels-by-name)). A
  confirmation made while a sync of the source runs leaves the work list at once, but
  `notice_overdue` and `ops.incidents` can keep counting the source until a later sync
  lists its channels: the running sync writes back the oldest waiting channel it found
  from the confirmations it read when it started.

## LoomCatalogueHeld

An entity catalogue partition has been held by the removal guard for an hour (gauge
`loom.knowledge.entity_catalog_held_partitions`, one series for the deployment). A refresh
returned fewer rows for the partition than `knowledge_entity_catalog_partition_keep_ratio`
of its last accepted count, or no row at all. Loom does not apply such a refresh to the
partition: its previous records stay current, so an operation that answers short (an
upstream outage, a narrowed view, a lost grant) does not retire records that still exist
upstream. The other partitions of the catalogue apply as usual.

First step: `ops.incidents` lists the held partitions in `sources.catalogues_held_sample`,
each with its namespace, live source, operation, last accepted count and proposed count.
`loom live source list --namespace <namespace>` prints each held partition by name under
its live source, with the dry-run command that reviews the confirmation.

Causes and remedies:

- **The upstream system lost rows it still holds.** A failing view, a credential that
  reads less than it did, or an operation edited to filter more. Fix the upstream system
  or the operation; the next refresh that returns the whole partition is accepted and the
  hold clears with no confirmation.
- **The partition really shrank.** A namespace admin confirms it on the dashboard
  (Library → Sources → Live → Confirm) or with `loom live catalogue confirm`, which shows
  the accepted and proposed counts first. The next refresh applies the partition; its
  missing records retire and keep resolving for `knowledge_entity_catalog_history_days`.
- **Shrinks that should apply on their own.** Set
  `knowledge_entity_catalog_auto_confirm_runs` so that that many later refreshes agreeing
  with the proposed count confirm it, or lower the keep ratio (0 never holds).

## LoomUnshareBoundMissed

A `notion` source that holds its own token is past its unshare bound
(`kind_options.unshare_bound_s`), for 15 minutes: its last id pass started more than the
bound ago, or pages a pass left to a later one have waited past it, those whose lookup
failed among them (gauge `loom.knowledge.unshare_pass_overdue_seconds`, the seconds past it
of the furthest source, a paused one included), or a pass retired pages more than the
bound after that time (counter `loom.knowledge.unshare_bound_missed`, any increase within
an hour). A page unshared from the integration in that time may have been served past the
bound ([a page store's unshare bound](../features/knowledge.md#a-page-stores-unshare-bound)).

First step: the workers' WARNING line names the source, as `unshare pass of
<org>/<namespace>/<source>`; it never names a page. Only a turn of the source logs it:
when no line names one, the source's turns are not running (cause 5).

Causes and remedies:

1. `loom knowledge source inspect --namespace <ns> --name <source>` prints its `unshare`
   line: the bound, the last id pass's age, the smallest bound the source holds for the
   pages it stores and the page ids its search lists and what sets it (`sync turns` or
   `rate budget`), and the pages left to a later pass; `--json` also answers the `listed`
   count.
2. A source that grew past what its budget meets for the bound, an integration shared
   with more pages, or a sync interval or sync pass raised past it: set the bound to at
   least that smallest one, or, when the rate budget sets it, raise the source's rate
   budget. Set the bound with
   `loom knowledge source update --kind-option unshare_bound_s=<seconds>`.
3. Pages left to a later pass: the search missed more of the source's pages than one pass
   looks up (4% of its pages), unshared at once or left out of the search. The passes look
   them up in rounds, each starting after the page the last one reached, and the bound
   counts from the start of the first pass of the last round to end: the more pages wait,
   the longer a round and the further the source falls behind. It is back inside its bound
   once a pass leaves none or the rounds are short again; pages the search keeps leaving
   out show as `kept` on the workers' INFO line of the pass's lookups.
4. A rate limit or a refused token stops the pass until the next turn. A refused token
   ends the turn `credential_invalid`; a turn that ends `rate_limited` before the pass
   runs none; a rate limit in the pass stops the pass alone, and the turn's `error` names
   it (`unshare id pass: ...`). The source's `status` and `error` in `inspect` say which.
   A turn cut short resumes the pass at the next one, and its `cut_reason` in `inspect`
   says what cut it. `documents`: the turn's writes spent its document budget, which the
   pass's lookups share, so a source that keeps writing leaves them waiting; raise
   `knowledge_source_sync_documents_per_turn`. `time`: the turn's own reading ran out of
   time and left the pass none. A pass that runs out of time itself stops alone, with no
   `cut_reason`, and resumes at the next turn, so a large listing spans turns and the
   last pass's age grows. For either, raise `knowledge_source_sync_max_pass_seconds`,
   which also raises the smallest bound the sync turns hold.
5. The source's turns are not running: a sync pass held by an embedder or store outage,
   an upstream hold, an upstream turned off, or a pause by its admin. Nothing measures
   the source then, so no line names it, and the gauge goes on from the time its last
   turn stored. Health → Sources, or `loom knowledge source list` within one namespace,
   shows its `status`, `last_synced_at`, any `dependency_hold` and `paused`; the remedies
   are those of [LoomSourceSyncBehind](#loomsourcesyncbehind). A paused source still
   serves its copies, so it stays counted, unlike in that alert: resume it, or expect the
   alert while it is paused, since a page unshared then is served past the bound.
6. More sources than the sync passes turn: each workers pod runs up to
   `knowledge_source_sync_concurrency` turns at once, a pass stops starting sources at
   three quarters of `knowledge_source_sync_max_pass_seconds`, and the next pass resumes
   at the first source that did not start. A source's next turn can then end later than
   the sync interval plus twice the longest pass, the gap its smallest bound allows for,
   so it falls past its bound while its `status`, smallest bound and `deferred` pages look
   healthy; its `last_synced_at` falls further behind than one pass plus the sync
   interval. Raise `knowledge_source_sync_concurrency`, add a workers pod, or raise
   `knowledge_source_sync_max_pass_seconds`, which also raises the smallest bound the sync
   turns hold.
7. A lookup that fails on every turn: a pass asks a failed lookup again each turn, after
   the pages not yet asked, until the next pass is due, then leaves the page to a later
   pass; it counts in the `deferred` pages of `inspect`. The bound counts for that page
   from what it counted from when its lookup first failed, so the source falls past its
   bound while the store keeps failing it; the other pages are still looked up and
   retired within the bound. The workers' INFO line of the pass's lookups
   (`id pass lookups: failed=<n>`, with the source's id) counts the failures each turn.
   The source is back inside its bound once the store answers that page: not found, in
   the trash or archived retires it (counted past the bound), and found or refused keeps
   it.

## LoomRecordingDiscoveryStalled

An active recording source that reads the meetings of named people has listed no window
to its end for more than two full-listing intervals, for 30 minutes (gauge
`loom.knowledge.recording_window_stall_ratio`: the longest time since a source's
`window_advanced_at`, in `knowledge_source_sync_full_interval_seconds`). Such a source
lists its people's meetings month by month, newest first, and records where it stopped,
so a stalled source keeps the copies it has and finds no new meeting. The gauge reads under
ClickHouse alone; under the Postgres authority this rule stays silent.

First step: `loom knowledge source list` (`knowledge.source.list`) prints the source's
sync block: `window_phase`, `days_listed` of `days_total`, `users_walked` of
`users_total`, `window_advanced_at`, and its `status` and `error`.

Causes and remedies:

- **Rate limited** (`rate_limited`). Every recording source on the same store account and
  app draws on one upstream budget, so a large backfill on one source slows the others.
  The source continues at `paused_until`; spread the sources over more apps, or shorten
  `backfill_days`.
- **No budget** (`upstream_budget_unavailable`). The upstream budget could not be read;
  [LoomUpstreamThrottled](#loomupstreamthrottled) lists the budgets of the deployment.
- **Expired page tokens** (`page_token_expired`). The store answered a page token as
  expired three times in one window; `page_token_expired` counts the restarts. The next
  turn starts the window again.
- **A refused credential** (`credential_invalid`). Rotate it with
  `loom knowledge source rotate`.
- **A pass too short for its people.** A turn lists people one after another inside a
  window; with many people and long windows, raise
  `knowledge_source_sync_max_pass_seconds`.

## LoomTranscriberQueueOld

The oldest job of an audio or video format waiting for its transcript was queued more than
an hour ago, and no route the format can go to declares it, for 10 minutes (gauge
`loom.knowledge.stt.queue_age_seconds`, `route="down"`; the alert's `format` label names
the format). The `knowledge_transcribe` pass reads both for each format at most once a
minute, at its next turn (`knowledge_transcribe_idle_interval_seconds` apart while it is
idle), behind the rollout gate too, and also when no audio or video route is set, so jobs
queued before their route was removed page. A reading is reported until two of the pass's
longest gaps between readings have passed, ten minutes at least, so the series stays up
between readings. Jobs in a mirror are left out. A job that waits is
never dropped: it runs once a transcriber answers. A job of a namespace past its daily
audio quota or its spend share waits on purpose, and keeps that wait while the route is
down. So does a source's media job whose source is paused or held by its environment tier
(`source_busy`); one whose source's credential checkout did not answer waits `source_busy`
until its next run. A job of an org the passes refuse (suspended, being deleted or
deleted) waits for the org. None of them is in the age while it waits, so a short route
restart beside them pages no one.

First steps:

- The route: the format's key (`audio` or `video`) of `document_extractors_json`, or the
  keys of its media types (`audio/mpeg`), name the transcriber, and it must declare the
  format in `/v1/capabilities`.
- The transcriber's readiness: its pod or process, its `/healthz`, and the server's token
  for it.
- `knowledge.formats` reads the format's own key alone: it answers the format with
  `available` null while that route cannot be read, and false while it does not declare
  the format or no such key is set. A route set by media type alone is read at its own
  `/v1/capabilities`.
- `knowledge.ingest_status` of a waiting job answers `extractor_unavailable` and the next
  try in `next_attempt_at`.

## LoomCatalogCardProbeFailing

One or more active sources have a card whose examples last failed, for 30 minutes (gauge
`loom.catalog.cards_probe_failing`, counted by each `knowledge_source_governance` pass).
A card's examples are the questions an admin says the source answers. They run as a plain
reader of the namespace when they change, daily, and again after a complete listing of a
source whose card they flag. An example fails when its read finds nothing, when the
answer misses the example's expected property, or when the read it names is refused. A
card also fails when an example relies on a field the source's last complete listing did
not provide ([card examples](../features/knowledge.md#card-examples-and-field-checks)). An
example the probe could not run, such as during an embedder outage, flags nothing.

First step: `ops.incidents` names each source as a `source_contract` incident with the
reason `card_probe_failing`, such as "1 of 3 examples failed". `knowledge.catalog` with
`fields: ["probe"]` shows the card's examples, each one's outcome and reason and
`missing_fields`.

Causes and remedies:

- **The source has not finished its first listing.** An example run before the source's
  copies exist finds nothing. The flag clears after the first complete listing, or at the
  next daily run.
- **The data moved.** The upstream renamed a field or stopped sending it, or the source's
  items no longer hold what the example asks for. Fix the source, or change the example
  with `knowledge.source.update` (`examples`), which runs it at once.
- **The expected call no longer fits.** A reason `call_refused:<CODE>` says the read an
  example names was refused, such as a search whose `sources` names a source the
  namespace's readers can no longer read (`VALIDATION_FAILED`). A `knowledge.get` of an
  address that is gone is not refused: it finds no document and reads `min_hits`. Change
  the example's `expected_call`
  ([example questions](../features/knowledge.md#example-questions)).
- **A mirrored source's items are private.** The probe reads as a viewer in no group, so
  it finds nothing a mirror's access lists keep to their readers. Choose examples any
  reader of the namespace can find, or remove them.

## LoomSourceRequalifyFailed

One or more active worker sources lost a capability word: their last qualification run
no longer proves a word an earlier run under the same spec proved (gauge
`loom.source.requalify_sources`, read by the census holder from each source's newest
catalogue `contract` row). The source's mode drops with the word at once, so its reads
take the safer path; the alert says a person must look
([requalify](../architecture/source-contract.md#requalify)).

First step: `ops.incidents` names each source as a `source_contract` incident with the
reason `requalify_failed` and the words it lost. `knowledge.source.inspect`, as a
namespace admin, shows the stored report's reason for each word.

Causes and remedies:

- **The upstream changed.** A live check now fails, such as a removal the upstream no
  longer reports. Fix the upstream or the reader's profile; a changed profile is another
  spec and starts its own proof.
- **The reader was refused.** A word reads `reader:<code>`, or `live:reader:<code>`:
  `server_off` or `tool_not_allowed` says the reader's tool is turned off or no longer
  allowed for the source, and `denied` says the upstream refused a read the credential
  made. Turn the tool back on, allow it, or grant the read.
- **The leak probe failed.** `document_permissions` reads `leak_probe:<case>`. Every copy
  stays read through its own access list whatever the case:
  - `non_member` or `unmapped`: the read path served the access probe to a reader its
    list does not admit, as a reader of the member's domain or one named like its group;
    `stale_served`: it served the probe past the source's bound on a list's age. Report
    it as a defect with the case.
  - `member`: the read path refused the one reader the list admits. The probe reads the
    list at the turn's last commit, so a worker whose clock is behind by more than the
    source's bound, less the time from the probe's put to that commit, puts a list the
    server reads as too old, and one whose clock is ahead by more than that time puts a
    list the server reads as from the future: check the worker host's clock, then
    report it as a defect if it holds.
  - `not_stored`: the worker said its put was stored, but at the last commit the
    source's mirror held no probe copy, or the source names no mirror. Check that the
    source is still assigned with mirrored access to the same mirror, and whether a
    removal or an erasure of the mirror ran during the turn.
  - `namespace_wide`: the source keeps its copies in the namespace, not in a mirror, so
    no per-document list holds; assign it with mirrored access to prove the word.
- **The worker did not store the access probe.** `document_permissions` reads
  `leak_probe:not_put`: find why its put was refused; the worker logs
  `source access probe not stored` with the server's code or status for each refused
  put.

A run that could not judge a word stores it unproven and owes nothing, so it raises no
incident of its own: the upstream's rate limit, timeout or outage
(`reader:rate_limited`, `reader:timeout`, `reader:upstream_unavailable`, each also under
`live:`), a credential the upstream no longer takes (`reader:reconnect_required`,
`reader:access_revoked`, each also under `live:`), which the source's sync status
already asks a person to fix, the run's deadline (`deadline`, `live:deadline`), a
harness or fixtures that could not run (`harness_error`, `fixtures_<rule>`), a probe
that read nothing (`leak_probe:unread`: its copy, registry or plan read failed, or the
plan bound no source or held no bound for it), and a run with no probe
(`leak_probe_pending`: the source reads namespace-wide, its worker puts no probe, or a
replica of the release before answered the claim). Any other reader error, such as
`live:reader:protocol` or `live:reader:mapping_changed`, is the upstream's answer or a
refusal a person must lift: like a live check's rule, it owes a word an earlier run
proved. A source whose access is widened to the namespace owes `document_permissions` no
longer, so the next report it stores clears an incident that word alone held. Each probe
failure logs `source leak probe failed` with its case.

Once fixed, run the qualification again with `knowledge.source.sync_now` and
`qualify: true`. A run that proves every lost word clears the incident at the
catalogue's next pass, and the alert within five minutes more. A removed source stops
counting at once, and under the Postgres authority once its last contract row is two
days old.

## LoomExtractorBelowPrecisionFloor

One or more source extractor versions have an audited precision whose Wilson lower bound
is under `knowledge_extractor_precision_floor`, for 30 minutes (gauge
`loom.extractors.below_floor`, counted by each `knowledge_source_governance` pass). Their
links serve as leads: a `strong` read leaves them out, and `authority: "all"` shows them
as `lead` ([extractor audits](../architecture/links.md#extractor-audits)).

First step: `loom worklist --kind extractor_audit_due` lists each extractor that needs
labels or is below the floor, with its source, id and version, for a namespace admin.
`knowledge.source.list` shows each extractor's `serving`, `labels` and `lower_bound`.

Causes and remedies:

- **The pattern matches more than it should.** Open the samples on Review queue → Link
  audits and read the incorrect ones. Narrow the rule's pattern or add a validator and
  raise its `version`, then apply the profile; an apply that keeps the version is refused
  (`extractor_version_reused`). A shipped rule is narrowed by holding it inline, under its
  id, at a version above the shipped one. The new version starts with no labels and, as
  an inline rule, serves leads until its audit passes.
- **Too few labels for the bound.** An extractor with few labels and some incorrect ones
  has a wide interval. Label more samples; each correct label raises the bound.

## LoomCodeTiersFailing

Many entries of one code-index tier fail for a cause the operator owns or may own, across
several orgs: a host, the egress path, a git proxy credential, an indexer image or the
dependents drain's pace. The ratio and floors are the chart's `codeTier*` values
([when a tier fails](code-index-operations.md#when-a-tier-fails)).

First step: the code plane dashboard's failing-tiers tile splits the entries by kind and
owner. Per tenant, `/v1/health` (`code_tier_failing`) and `code.repos` `tier_health` give
each entry's fix.

## LoomCodeTiersFailingRose

More entries of a tier fail for an operator-side or shared cause than an hour ago, by at
least the chart's rise ratio of the tier's entries, across several orgs: a new correlated
failure.

First step: as for LoomCodeTiersFailing; the kind that rose names the cause.

## LoomCodeTiersFailingFarBehind

Many entries of a tier fail and are also at least `LOOM_CODE_TIER_FAILING_ERROR_LAG_COMMITS`
behind their fetched tip, so what the tier answers is far from the branch.

First step: as for LoomCodeTiersFailing.

## LoomCodeTiersBehind

Many measured entries of a tier trail their branch by more than
`LOOM_CODE_STALE_AFTER_COMMITS`, with no failure recorded: the tier's worker stopped or
falls behind its entries.

First step: the tier's worker in `/v1/admin/workers.status`; `code.status` gives one
entry's lag.

## LoomCodeTierLagsUnmeasured

Many entries of a tier have no known lag: the ingest pass has not fetched them within two
of its passes. It falls behind its entries, their fetches fail, or nothing runs it.

First step: the `code_ingest` worker in `/v1/admin/workers.status`.

## LoomCodeTierSweepHigh

One sweep of a compiler tier on one process, over the entries that ran in the last 7 days,
takes more than 3.5 hours for 8 hours: each of those entries waits that long between runs
of the tier.

First step: in Postgres mode, raise `workers.replicaCount`; each workers pod runs the
entries it owns ([entry shards](code-index-operations.md#entry-shards)). ClickHouse-only,
one process runs every entry: lower the tier's work with its `LOOM_CODE_SCIP_*` settings.

## LoomCodePathsApplyBehind

The oldest index another Loom instance shipped that is ready to apply has waited more than
15 minutes since its last part arrived, for 15 minutes: the apply does not keep up with
what is shipped. A first index of a large repository spans several apply passes and holds
the gauge up until it is applied. The batches of an org that takes no work on the cell
(suspended or being deleted) or whose model calls are switched off are not counted: they
wait for the org, and more workers would not apply them.

First step: `loom.code.paths_apply_pending` says how many batches wait. Under the Postgres
authority raise `workers.replicaCount`: every workers pod claims the batches of its shard
group's namespaces. ClickHouse-only, the leader applies them. Check the embedder's rate
limit, which paces each batch's new chunks, and `LOOM_CODE_PATHS_ORG_WAITING_MAX_BYTES`,
which bounds what one org stages
([the apply](code-index-operations.md#the-apply-of-a-shipped-index)).

## LoomCodeMirrorClaimFilling

The bytes used on a workers pod's mirror disk plus the most that one other workers pod would
hand it, were that pod lost, pass 80% of the disk, for 30 minutes. A peer's share counts the
checkouts and build output that move with its mirrors.

First step: grow the pod's claim ([the workers claims](kubernetes.md#the-workers-claims))
or add workers pods, which take entries from every pod.

## LoomMemoryCodeLinksBehindRose

More repositories' memory links trail their indexed head than an hour ago: the memory link
pass fails, is cut or is skipped, so memories keep the link states of older commits.

First step: `/v1/health` (`memory_links_behind`) names the cause, and the
`memory_code_links` worker's partial failures name the repositories.

## LoomCodeContentDrift

More entries than the chart's floor and share of the ingest tier's entries have more
stale paths than one reconcile pass heals (`LOOM_CODE_RECONCILE_HEAL_PER_PASS`), for 3
hours: content drifts faster than the hourly reconcile repairs it, or the heal fails, so
positional answers (`code.symbol` lines, `code.enclosing`) are wrong for those files.
Every tier lag can read 0 meanwhile, since a watermark counts commits walked, not rows
refreshed.

First step: the `code_ingest` worker's log for a failing heal.
`loom code reconcile --namespace NS` lists an entry's stale paths and `--heal`
re-ingests them ([repairs](code-index-operations.md#repairs)). Heals that succeed and
still fall behind need a larger `LOOM_CODE_RECONCILE_HEAL_PER_PASS`.

## LoomVectorIndexBudget

For 15 minutes a vector index build has been `held`, or the loaded bytes of the graphs
already counted (`loom.vector_index.budget_used_bytes`) have passed the vector index
memory budget (`loom.vector_index.budget_bytes`). A build is held once it has filled
its staging table and its graphs would pass `vector_index_memory_budget_bytes` (unset:
80% of each replica's `vector_similarity_index_cache_size`) or, for its org,
`vector_index_memory_org_share_max` of it: a graph the cache cannot keep is loaded again
by every read. The held namespace's searches rank by the exact scan meanwhile, correct
and slower, except that a rebuild of a worn index keeps its previous graph serving for
up to an hour from the build's start. Writers keep copying into its index, and each
pass checks it again, so the build goes on once there is room and a build slot is free.
An index that has been ready keeps serving past the budget, and only new builds are
held.

First step: the held builds' rows in the index's state table name the setting under
`limit`, and every row its graph's `graph_bytes` and whether they were `observed` or
modelled (`loaded_by`): `loom.memory_vector_state` in ClickHouse, and
`loom.chunk_vector_state` in Postgres under the Postgres authority or in ClickHouse
otherwise. `loom knowledge vector-search status --namespace NS` prints the same for a
document namespace. Raise the setting the row names, or the cache on every replica
([document vector index](deployment.md#document-vector-index)), or set a namespace
back to `brute_force` to give its graph's room to the others.

## LoomVectorBuildsQueued

For 6 hours at least one vector index build has been `queued` for a build slot at every
evaluation: one build that waited all that time, or a queue that moves but never
empties. At most `vector_index_builds_in_flight` builds of an index that has never been
ready run at once, and at most `vector_index_builds_in_flight_per_org` of one org, and
the oldest queued build takes the next free slot. The queued namespaces' searches rank
by the exact scan meanwhile. A queue that does not move is builds in flight that do not
finish; one that moves without emptying is bounds too low for the namespaces that ask
for an index.

First step: the `building` rows of the state tables (an `ivf` build's are `clustering`
and `verifying`), by org, and their `phase`: a build that stays in one phase, or whose
`knowledge_vector_index` or `memory_vector_index` worker fails its passes, holds its
slot. An `ivf` build whose detail holds `unapplied_deletes` waits for ClickHouse to
apply the deletes of the rows it moved (`system.mutations`), and fails after an hour.
Raise the bound the queued rows name under `limit` once the builds in flight move.

## LoomVectorBuildFailed

In the last hour a vector index build wrote `failed`, for the `reason` the alert names,
under the table the build writes: `index` is the graph's table (`chunk_vectors` or
`memory_vectors`) for an `hnsw` build and the coded copy (`chunk_ivf`) for an `ivf` build.
`recall_check_failed`: on 30 of its namespace's own vectors the build's read found fewer
of the exact neighbours than its floor. An `ivf` namespace's build raised the codes
multiplier and then the probes up to the scan threshold first. `materialize_failed`: the
mutation that builds an `hnsw` build's graphs in its staging table
(`chunk_vectors_staging` or `memory_vectors_staging`) was killed, or an attempt of it
still failed an hour after the mutation was created. `deletes_unapplied`: an `ivf` build
waited an hour for ClickHouse to apply the deletes of the rows its rewrite moved.

A failed `hnsw` build moves nothing into the index table and drops its staging rows. A
rebuild of a worn index whose stamp was fresh keeps that index's graph serving until an
hour after the build began; after that, and at once for any other build, the
namespace's searches scan. A failed `ivf` build leaves the namespace's serving clusters
as they were: its searches read the generation it served before, or the whole coded
copy as one cluster when it served none.

First step: `loom knowledge vector-search status` for the namespaces of the index the
alert names: the failed scope reports its phase, its reason and its checked recall. Data
whose vectors crowd together (many near-identical chunks) checks low. For
`materialize_failed`, read the staging table's rows of `system.mutations` whose
`command` names `MATERIALIZE INDEX embedding_hnsw`, newest first: `latest_fail_reason`
says why an attempt failed, and the server logged it once at warning. A MergeTree table
drops a killed mutation from `system.mutations`, and the log line then reads
`the mutation was killed`. Setting an `hnsw` namespace's method to `hnsw` again is a
reset, which builds it again. An `ivf` namespace's build begins again a day after it
failed, on a new sample, or at its next reset, such as an erasure in it or an embedding
model change; a higher `vector_method_threshold_documents` lets its check raise the
probes further before it fails. For `deletes_unapplied`, the `loom.chunk_ivf` rows of
`system.mutations` not yet done, and their `latest_fail_reason`, say what keeps them
unapplied; the build begins again a day later.

## LoomDocumentIndexCacheMisses

On one ClickHouse replica, the document searches of the last 10 minutes (the statements
that read `loom.chunk_vectors`, outside the workers) missed the vector index cache more
often than `documentIndexCacheMissesPerRead` (0.5) per search, with at least 20 searches,
for 30 minutes: the document graphs do not stay in that replica's
`vector_similarity_index_cache_size`, so a search loads its graphs from disk again and
takes seconds instead of milliseconds. The census probe reads every replica's
`system.query_log` through `clusterAllReplicas` over `LOOM_CH_CLUSTER`, once a minute on
the workers-lease holder.

First step: the cache size and the graphs' bytes on that replica. The other replicas'
figures tell a replica whose cache was restarted or set smaller from one that is too
small for every graph ([document vector index](deployment.md#document-vector-index)).

## LoomVectorIndexCold

For 15 minutes a ClickHouse replica has not held the graphs of one or more vector
indexes a search may read (`loom.vector_index.cold_scopes`, by replica). A search reads
an index's graphs only while every replica of `LOOM_CH_CLUSTER` has loaded them since it
started and none of its searches missed them in its vector index cache since, so the
searches of those namespaces scan their coded copies meanwhile: correct, and slower. The
index worker loads each ready index's graphs on every replica in each pass, the cold
indexes first, until the pass's budget is spent, so a restart or an eviction is cold for
a pass or two; one that stays cold is a replica that does not finish loading the graphs
within the warm-up read's 60 seconds, a cache too small to keep them, more cold indexes
than a pass's budget warms, or a warm-up read that fails on the index itself, not at
its time limit or on a ClickHouse that is busy or not reached, which marks the index
cold on every replica. The replica `unread` counts every index of a pass that could not read the
replica list, or whose warm-up a server outside that list answered: every graph is cold
then.

First step: `loom knowledge vector-search status --namespace NS` lists each replica and
whether it holds the index loaded. The index worker's log names a warm-up that failed
(`vector index warm-up <org>/<namespace> failed`) with ClickHouse's error. For `unread`,
read the index worker's log for `vector index replicas unread`, a replica that does not
answer, or for the warning that the connected server does not know `LOOM_CH_CLUSTER`: a
ClickHouse of more than one replica needs it set to its cluster. Compare that replica's
`vector_similarity_index_cache_size` and its document searches' cache misses
(`loom.vector_index.document_cache_misses`) with the others': a cache that cannot keep
every graph needs to be larger, or fewer indexes held within the vector index memory
budget ([LoomVectorIndexBudget](#loomvectorindexbudget),
[document vector index](deployment.md#document-vector-index)).

## LoomSearchLegCpuHigh

For 15 minutes, one search leg's searches of the last 10 minutes spent more ClickHouse CPU
per search at the 95th percentile than the leg's target, with at least 20 searches: a
document leg (`knowledge_vector`, `knowledge_lexical`, `knowledge_literal`) above
`searchLegCpuDocumentsSeconds` (1.0), a memory leg (`memory_vector`, `memory_lexical`)
above `searchLegCpuScopedSeconds` (0.5). Each statement of a leg ends its `log_comment`
with `leg:<leg>:<search>`, and the census probe sums one search's statements of the leg
from every replica's `system.query_log` through `clusterAllReplicas` over
`LOOM_CH_CLUSTER`, once a minute on the workers-lease holder
(`loom.search.leg_cpu_seconds`, `loom.search.leg_searches`). Searches stay correct and
take longer, and other reads wait behind them for ClickHouse's cores.

First step: the leg's most expensive statements, with the database's own figures:

```sql
SELECT extract(log_comment, 'leg:([a-z_]+):') AS leg,
       splitByChar(' ', log_comment)[1] AS op,
       round(quantileExact(0.95)(ProfileEvents['UserTimeMicroseconds']
           + ProfileEvents['SystemTimeMicroseconds']) / 1e6, 3) AS cpu_s_p95,
       formatReadableSize(avg(read_bytes)) AS read_avg,
       count() AS statements
FROM clusterAllReplicas('<cluster>', system.query_log)
WHERE event_date >= toDate(now() - INTERVAL 1 HOUR)
  AND event_time > now() - INTERVAL 1 HOUR
  AND type IN ('QueryFinish', 'ExceptionWhileProcessing')
  AND position(log_comment, 'leg:') > 0
GROUP BY leg, op ORDER BY cpu_s_p95 DESC
```

Then the settings that bound each leg:

- `knowledge_vector`: the namespace's method decides what a search reads: the one
  `knowledge.vector_search_set` stored, else `LOOM_VECTOR_METHOD_DEFAULT_DOCUMENTS`
  ([document vector search method](../features/document-vector-search.md)). A brute-force
  read scores every vector the namespace holds, in `loom.chunks` or in its complete coded
  copy; a codes-first read's shortlist is `LOOM_VECTOR_CODES_FIRST_MULTIPLIER_DOCUMENTS`
  times the page. `hnsw`, which a namespace may set once it holds
  `LOOM_KNOWLEDGE_VECTOR_INDEX_MIN_CHUNKS` live chunks, reads a graph. An `ivf` copy is
  clustered past `LOOM_VECTOR_METHOD_THRESHOLD_DOCUMENTS` live chunks, and a search then
  reads the nearest clusters and the rows written since.
- `knowledge_lexical`: a namespace of at least `LOOM_KNOWLEDGE_BM25_PRUNE_MIN_CHUNKS` live
  chunks prunes its postings, and `LOOM_KNOWLEDGE_BM25_CAPPED_BLOCKS_MAX` caps the blocks of
  one word it reads.
- `knowledge_literal`: a `contains` or every-word filter, or the literal leg, reads the
  chunks that hold the literal; a literal that most chunks hold reads most of them.
- `memory_vector`: the fact leg scans a scope's vectors, codes first with a shortlist of
  `LOOM_VECTOR_CODES_FIRST_MULTIPLIER_MEMORY` times the page, or at full precision when
  `LOOM_VECTOR_METHOD_DEFAULT_MEMORY` is `exact` or its table holds patch parts, and
  `LOOM_MEMORY_SEARCH_SCAN_MAX_THREADS` pins its threads.
- `memory_lexical`: the lexical pool reads the scope's rows that hold a query word.

## LoomAgentTrustSurging

`loom.auth.trusts_surging` reads above 0: a workload trust made
`LOOM_OTEL_TRUST_SURGE_AGENTS` (50) agents or more in the last
`LOOM_OTEL_TRUST_SURGE_WINDOW_S` (600 s), faster than a fleet grows: a leaked issuer key or
a runaway control plane.

First step: name the trust with the [drill-down query](monitoring.md#agent-trusts-surging)
and compare its `auth.agent_provisioned` audit rows (`audit.list` in its org) with the
agents its control plane started. If they differ, `loom bot disable --name <trust>` and
rotate the issuer's key.

## LoomSignupFlood

Self-service sign-ups created more orgs in the last hour than `signupOrgsPerHour` (500),
faster than any real onboarding: a scripted sign-up across many mailboxes and domains. The
limits per address, mailbox and mail domain hold each sender, and nothing limits the
deployment as a whole.

First step: set `LOOM_SELF_SIGNUP_NEW_ORG=false` (a runtime override), which stops new
sign-ups at once and leaves every existing org serving, then list the new orgs with
`org.list(origin="self_service")`.

## LoomJitOrgFlood

Platform sign-ins created more personal orgs in the last hour than `jitOrgsPerHour` (500),
faster than any real onboarding: scripted sign-ins with many addresses the identity
provider verified. The limit per address holds each sender, and nothing limits the
deployment as a whole.

First step: set `LOOM_OIDC_JIT_ORG_MODE=fixed` and restart the first cell, which stops new
personal orgs and leaves every existing org serving, then list the new orgs with
`org.list(origin="jit")`.

## LoomDelegationRefusals

Delegation refusals were more than a fifth of the delegation tokens issued plus those
refusals for 15 minutes, at more than 3 a minute (`loom.auth.delegation`, outcomes
`refused`, `inactive`, `unavailable` and `opted_out` against those and `issued` and
`member_issued`). A per-request check that passes is not counted, so one bot that keeps
calling with a token whose person left can fire it while its exchanges succeed. Bots that
read as people get no token, or their calls answer 401 or 503. A person assertion for
someone no group consent covers (`person_unknown`, `not_member`) counts in neither: the
SDKs send one at a bot's first contact with any person, before that person approves a
consent link.

First step: the outcome that rose.

- `unavailable`: a consent, bot or account read failed, ran past its deadline or was shed,
  or a replica's revocation list is stale, so nothing could be judged and each answer was
  a 503. Check ClickHouse (and Postgres under the Postgres memory authority) as for
  [LoomInstanceBackendUnavailable](#loominstancebackendunavailable).
- `inactive`: `auth_delegation_enabled` was turned off, a bot was disabled, or a person
  was deactivated (SCIM, or no live grant left). A request answers 401 with the reason
  `delegation_inactive` while the setting is off, for a disabled bot until the revocation
  list holds its cutoff, and for a person whose account is not active. At the token
  endpoint, `inactive` is a redemption or exchange answered `invalid_grant` for a revoked
  bot or person, an inactive account or an unprovisioned person, and a person-assertion
  exchange for a member whose group-consent tokens are revoked while no live consent of
  their own binds them: within about 21 minutes of approving a consent bound to audiences
  that has since been revoked or approved again without them, or whose approval failed
  after the revocation, or before an opt-out's row lands. Each such refusal stops within
  those 21 minutes, or once the opt-out row lands, when it counts as `opted_out`; a bot
  that needs the person sooner shows them a consent link (the refusal's `consent_link`, or
  `delegation.consent_link`). A disabled bot's redemption and exchange answer
  `invalid_client` at its key proof, and with the setting off the token endpoint answers
  `unauthorized_client` before any key is proved: neither is counted. Once the revocation
  list holds a disabled bot or a SCIM deactivation, the request answers `revoked` instead
  (or `invalid` where SCIM refuses first), which this metric does not count. Turn the
  setting back on if that was not meant, or tell the bot's owner which people left.
- `refused`: consents were revoked or expired, or a bot presents codes or refresh grants
  that do not hold. The people need to approve the bot again through a new consent link.
- `opted_out`: a bot under an org admin's group consent keeps asking for members who
  opted out of it. Each such member must approve the bot themselves through the consent
  link it shows them; tell the bot's owner to stop asking for the others.

## LoomSecurityCanaryFailed

The security canary's newest round holds a check that failed or did not run
(`loom.security_canary.failing_checks` above 0). A failed check is a refusal the
deployment must make that did not hold; a check that did not run says nothing of its
refusal, and the round fails with it. The canary and its checks are described in
[security](../architecture/security.md#security-canary).

First step: `loom doctor --security --last` with a platform admin token prints each check
of the newest round, with the answer's status and refusal code or why it did not run.

- `canary_reach`: the canary principal lists namespaces other than its first one at
  viewer. Read its roles (`loom bot list`) and the grants any admin gave `sa:loom-canary`;
  remove what was added.
- `forged_token`, `expired_token`, `revoked_token`: a token signed with another key, one
  past its expiry, or one revoked was accepted by `namespace.list_mine`, or another 4xx
  than 401 refused it. Check the signing keys (`loom signing-key list`), the clock of each
  replica, and the revocation list's age on Health. `revoked_token` does not run when
  `security_canary_round_timeout_s` leaves no time for the revocation list's refresh.
- `cross_namespace_id`: reading another namespace's memory by id answered differently
  from an id nobody holds, so the answer tells the row exists.
- `reader_cannot_write`: a viewer's write was accepted.
- `mirror_name`: a search in a mirror name, with a token that is viewer there, was not
  refused: the gate's mirror rule did not hold.
- `audience_unresolved`: a read for an audience group nobody has was not refused with
  `audience_unresolved`.
- `delegation_without_consent`: a bot's own token approved a consent, which only the
  person's own session may.
- `private_addresses`, `egress_unlisted`: a webhook was accepted for an instance metadata,
  private or unique local address, or, with `outbound_hosts_mode=enforce`, for a host the
  outbound host allowlist does not list. A host `memory_webhook_private_hosts` lists is
  admitted by design and fails this check. `egress_unlisted` also fails when the
  registration is refused without `egress_refused`: the allowlist let the host through,
  and its lookup refused it.
- `secret_document`: a document holding a secret was stored and served with the secret.
  Each round writes the document again, so the check reads the screen as it is now.
- `outbound_screen`: the outbound screen let a synthetic address through to `everyone`:
  its email detector did not find it, or `content.screen` was refused another way.
- A check that did not run names why: `unreachable` (`public_base_url` sends nowhere from
  the server), `auth_off`, `public_base_url_unset`, `namespace_taken:<name>` (a canary
  namespace name holds another principal's data or namespace; set
  `security_canary_namespaces`), `principal_in_other_org`, `principal_taken`, `no_roles`,
  `token_roles_unread` (`namespace.list_mine` could not read the probe token's roles, so
  `canary_reach` had none to judge), `rollout_pending` (a live replica does not serve
  `content.screen` yet), `request_cap`, `timeout`, `seed_pending` (the memory
  or document the round wrote could not be read yet; the next round writes it again),
  `error` (the round stopped on a failure of its own, such as a store read; the server log
  names it), a 5xx status, a 408 or 429 status (the request timed out or was rate limited
  before it reached the refusal it probes), another 4xx status with its code
  (`secret_document`'s write was refused for another reason than the secret, such as
  `VALIDATION_FAILED`), or a 3xx status (`public_base_url` redirects, as an http
  address behind a proxy that sends to https does; set it to the address the redirect
  names).
- `principal_in_other_org`: a bot named `loom-canary` in another org has a key or a CI
  trust, so a member made it. Bot names are the deployment's and a bot is never deleted,
  and the canary never takes a bot someone made, so no round runs while it holds the name
  (`loom bot list` shows it). Once its org no longer uses it, disable it, which revokes
  its tokens and the consents people gave it, move it into `security_canary_org` with a
  key you discard, viewer on the first of `security_canary_namespaces`, and disable it
  there:

  ```bash
  loom bot disable --name loom-canary
  loom bot create --name loom-canary --org <canary org> \
    --namespace-role loom-canary-a=viewer --generate-key ./loom-canary.pem --clear-flags
  loom bot disable --name loom-canary
  rm ./loom-canary.pem
  ```

  The next round makes the disabled bot the canary's principal. The principal a round
  made in an earlier `security_canary_org` has no key and no trust, and moves to the
  current org by itself.

- `principal_taken`: an active bot named `loom-canary` in `security_canary_org` has a key
  or a CI trust, so a member made it; no round uses its roles, and `--remove` leaves it
  alone. Once nothing uses it, disable it (`loom bot disable --name loom-canary`): the next
  round makes the disabled bot the canary's principal, and when it read as people, first
  disables it again, which revokes any consent its disable left.

## LoomRetentionRestampBehind

A table's oldest retention change is not on the rows written before it after the later of
two days and two of the table's restamp intervals: by default a day each, or a week each
where a restamp rewrites the table's parts, as it does on ClickHouse 26.12 and later. The
runbook is in [monitoring](monitoring.md#retention-restamp-behind).

## LoomRetentionHoldUnapplied

A lengthened namespace or org default has been missing from a table's installed TTL for
10 minutes, so its rows can expire by the shorter value they carry. The runbook is in
[monitoring](monitoring.md#retention-restamp-behind).

## LoomRetentionTtlUnapplied

The reconcile pass has not installed a table's planned TTL for 30 minutes. The runbook is
in [monitoring](monitoring.md#retention-restamp-behind).

## LoomDocumentPurgeBehind

The oldest document removed for privacy has waited more than 6 hours for its purge, for
30 minutes (gauge `loom.knowledge.purge.lag_s`). The `knowledge_document_purge` worker
deletes every version and copy of a removed document within 24 hours, and runs again
`knowledge_document_purge_behind_interval_seconds` (30 s) after a pass that left work.

Three causes: an unfinished mutation of a purged table (another writer's, or the purge's
own postings delete), which ends each pass early; purge batches slower than 60 s, so a
pass handles fewer than 12 of them; a record whose residue never reads clean, which the
worker counts as `left` and retries every pass.

First steps: `system.mutations` for unfinished mutations on the `loom` tables, and the
worker's `last_outcome` in `loom workers status`: `stopped` names `mutations` or
`deadline`, and `left` counts the records that did not read clean.

## LoomDocumentPurgeStalled

A privacy removal has waited more than 12 hours for its purge, for 30 minutes: half of
the 24-hour bound is gone and the vector copies still have to leave. The causes and
first steps are those of LoomDocumentPurgeBehind.

## LoomRollingCopiesOverdue

The governance pass's last rolling leg counted a rolling source with a copy past its
re-derive age by more than two hours (or halfway to its expire age, where the two are less
than four hours apart), and the count has held for two hours (gauge
`loom.knowledge.rolling_overdue_sources`). A rolling source's sync turns derive each copy
again before its window ends; a copy they do not reach is privacy-removed at its window
less 24 hours, cause `rolling_expired`, so its document leaves search until a sync writes
it again ([rolling sources](../architecture/source-governance.md#rolling-sources)). A strict
source (`rolling_rederive` off) derives no copy again and is never counted.

Causes: the sync worker cannot fetch the files, through a refused credential, an upstream
rate limit or outage, or files past `knowledge_source_sync_max_file_bytes`; or the sync
worker is off or behind.

First steps: the alert carries no tenant label, so find the namespaces and sources in the
WARNING lines `rolling copies of <namespace>/<source> overdue: oldest derived <n> s`, logged
by the process that holds the workers' lease (the workers pod under the chart's
`workers.enabled`), where the governance pass runs. For each namespace named,
`loom knowledge source list --namespace <ns>` shows each source's `sync.status` and, for a
shared Drive source in its namespace, its oldest copy (`sync.max_derived_age_s`); a
connected, crawl or mirrored source shows no age, so the WARNING line is where its age is
read. `loom workers status` shows the passes of `knowledge_source_sync` and
`knowledge_source_governance`. Rotate a refused credential or wait out the rate limit;
lower `rolling_days` only with the content owner's agreement.

## LoomRevocationPurgeOverdue

One or more rolling sources whose credential was revoked still hold copies past their
purge bound, for 10 minutes (gauge `loom.knowledge.revocation_purge_overdue`, counted by
each `knowledge_source_governance` pass). When a connected account stops or a worker
reports its access withdrawn, Loom queues the source; the pass removes and purges every
copy within `LOOM_ROLLING_REVOCATION_PURGE_S` of that moment
([revocation of a rolling source](../architecture/source-governance.md#revocation-of-a-rolling-source)).

First steps: the gauge names no source, so find the overdue entries, each with its org,
namespace and source:

```sql
SELECT org, namespace, JSONExtractString(detail, 'name') AS source,
       JSONExtractString(detail, 'due_by') AS due_by
FROM loom.code_index_state FINAL
WHERE startsWith(state_key, 'knowledge_source_revocation:') AND state_value = 'pending'
ORDER BY due_by
```

`knowledge.source.list` of that namespace, read by one of its admins, answers each
entry's state and due time: in the source's `sync.revocation` while it is listed, else in
`revoked_sources` (a connected source whose account was disconnected). The worker's
`last_outcome` in `loom workers status` counts `revocations_pending`, and of those
`mode_unread`, `holds_unread` and `failed`.

Causes:

- **The legal holds or the source's settings cannot be read.** The entry stays pending
  and nothing is purged. Look for `revocation purge` lines in the server log.
- **A purged copy's residue never reads clean**, or an unfinished mutation of a purged
  table stops the leg before its purge: the causes of LoomDocumentPurgeBehind.

## LoomErasureCompactionBehind

No compaction pass without a failed mask has run for more than two hours past
`LOOM_ERASURE_COMPACTION_INTERVAL_HOURS`, so rows a lightweight delete masked, erased ones
among them, may still be in a table's parts and in every backup taken of them, and the
receipts of the erasures whose saga deletes from that table wait for `storage_clear_at`. The
gauge reads the interval each time the worker looks, so a changed interval needs no change
to the alert. Until a pass has gone through its tables, such as on a fresh install whose
listing fails, it counts from the worker's first look.

The `erasure_reclaim` worker runs the compaction pass on the process that holds the workers'
lease, which alone reports the gauge ([the compaction
pass](../features/memory/retention-and-erasure.md#the-compaction-pass)). Read its passes in
`workers.status`:

- Partial passes: a table's mask failed, and the pass's first failed leg names the table
  (`mask of <table>`). A ClickHouse error there is the mask's own, or a server of the
  cluster that still did not answer 90 minutes into the pass (a replica of the Replicated
  database, or of `LOOM_CH_CLUSTER` elsewhere), and "the mask stopped before it finished"
  means it was killed. "A mask sent before the last pass still runs on this table" means a
  mask, or a mutation it waits behind, has not finished in an interval: find it in
  `system.mutations` (`is_done = 0` and its `latest_fail_reason`) and fix its cause, or
  kill it.
- Passes that fail or time out before the end of their tables: the error is on the pass's
  row and in the worker's log. On a Replicated database, code 497 ("Not enough
  privileges") from a remote replica means the user of the database's cluster lacks the
  grants of step 4 in [replicated MergeTree
  tables](deployment.md#replicated-mergetree-tables).

A mask still running when the pass stops waiting, 90 minutes in, is not a failed leg, and
neither is a younger mask still running when a table's turn comes: the mask goes on after
the pass, and the worker stamps the receipts it clears once it has finished.

## LoomErasureBehind

An erasure of the last 89 days has been recorded `failed` at every reading for 15
minutes, or one has been in progress for more than a day: the requester has no completed
receipt, and what the saga has not removed is still stored. The `erasure_recovery` worker
reads the erasures at each pass on the process that holds the workers' lease, which alone
reports the gauges (`loom.erasure.sagas`, `loom.erasure.saga_oldest_in_flight_seconds`).
`erasure.list` with `status: failed` or `in_progress` names them; `erasure.status` of each
gives its `failure_reason`, its `current_step` and its residue.

The recovery pass resumes a failed erasure once its checkpoint is five minutes old. A run
that waited on other work (another erasure's claim, a busy Postgres pool, a fence left to
expire, unreadable legal holds, a worker-credential cleanup that deleted rows and left
more) records `failed` until then without spending an attempt, and the resume clears it:
the 15 minutes leave those out. One that stays failed across resumes, such as a long
cleanup, is still behind and fires.

- The failure reason says erased originals stay as earlier versions in the document
  bucket: the bucket is versioned and no lifecycle rule expires its noncurrent versions.
  Add a `NoncurrentVersionExpiration` rule (NoncurrentDays 1) covering the document
  prefix, and check that `loom doctor` passes its `document_bucket_lifecycle` line. The
  next recovery pass completes the erasure, or, once recovery has stopped retrying it,
  `loom erasure-re-verify --id <id> --resume` does.
- Any other failure: fix the cause the reason names (see
  [troubleshooting](troubleshooting.md)), then run
  `loom erasure-re-verify --id <id> --resume`, which runs the saga again from its
  checkpoint.
- In progress past a day: `erasure.status` gives the step it is on. The recovery worker
  resumes a saga stranded in progress; when its passes fail, their errors are in
  `workers.status`.

The alert stops once every such erasure has completed, or its ledger row is older than 89
days.

## LoomPostgresPoolSaturated

A process uses 90% or more of its pooled Postgres connections for 10 minutes. Requests
that find no free connection wait, then answer 503 `OVERLOADED`.

First step: `GET /v1/health?include=postgres` on the pod, and `pg_stat_activity` for long
transactions from its host. Slow statements hold the connections; otherwise the pool is
too small for the traffic ([connection budget](postgres.md#connection-budget)).

## LoomPostgresOverloaded

Waits for a pooled Postgres connection or a dedicated session of one `kind` ran out for 5
minutes running, and the requests answered 503 `OVERLOADED`.

First step: as for LoomPostgresPoolSaturated, for the pool or session class `kind` names.

## LoomSweepBehind

A retention sweep's backlog has been older than `sweepBehindSeconds` (900 s) for 15
minutes: caught up it reads about one pass and its interval. The runbook is in
[monitoring](monitoring.md#retention-sweeps).

## LoomContentKeyRetireBehind

Content key retirement work has been past due for longer than
`contentKeyRetireBehindSeconds` (86,400 s) for 30 minutes: an org owed a retirement and not
claimed, a retirement not finished, or a key table's rewrite not done. Until it is done, the
keys an erasure deleted stay readable in Postgres's files, and the erasures' `keys_retired`
stays false. The runbook is in [monitoring](monitoring.md#content-key-retirement).

## LoomSweepRescanStale

A retention sweep has not completed a walk from the head of its index in twice
`LOOM_PG_SWEEP_RESCAN_SECONDS`: rows below its cursor go uncollected, usually because the
rescans fail under a held vacuum horizon.

First step: `rescans_failed` and the noted failures on the worker's passes in
`/v1/admin/workers.status`, then LoomXminHorizonHeld.

## LoomSweepReadingsStopped

No process has read a table's sweep backlog in twice `LOOM_PG_SWEEP_RESCAN_SECONDS`, or
none exports the reading while the release exports its telemetry: the backlog reads
fail, or no retention pass runs.

First step: the `backlog of ... not read` warning in the `pg_retention_sweep` and
`knowledge_pg_retention_sweep` workers' logs, then their status.

## LoomPostgresStatsReadingsStopped

No process has read the vacuum statistics for 5 minutes, or none exports the reading
while the release exports its telemetry: the read fails, or no retention pass starts.

First step: the `vacuum statistics not read` warning in the retention workers' logs, then
their status.

## LoomTableBloat

A swept table has had more than 10,000 dead rows, over a fifth of its rows, for 30
minutes: vacuum is not keeping up with it.

First step: `pg_stat_progress_vacuum`, LoomXminHorizonHeld, then the autovacuum cost
parameters ([Postgres operations](postgres.md#vacuum-and-wraparound)).

## LoomTransactionIdWraparound

The database's, or a swept table's, oldest unfrozen transaction or multixact id is a
billion old: freezing is falling behind toward the 2^31 limit at which Postgres stops
taking writes.

First step: [Postgres operations](postgres.md#vacuum-and-wraparound).

## LoomXminHorizonHeld

A `holder` has kept the database's vacuum horizon more than 10 million transactions back
for 5 minutes; while it does, vacuum removes no dead row in any table.

First step, by `holder`: `pg_stat_activity` (`backend_xmin`, `xact_start`, `state`) for
`backend`, `pg_replication_slots` (`xmin`, `active`) for `replication_slot`, or
`pg_prepared_xacts` for `prepared_xact`.

## LoomSnapshotHeld

A `holder` has held the oldest snapshot on the Postgres primary for more than 60 seconds, by
the holders of LoomXminHorizonHeld: a session's open transaction or a standby's feedback
(`backend`), a replication slot's xmin (`replication_slot`), or a prepared transaction
(`prepared_xact`). A session is timed from its `xact_start`, which Postgres shows for
another role's session only to a role with `pg_read_all_stats` (the boot warns when Loom's
role lacks it); a prepared transaction from its prepare; a standby's or a slot's xmin from
the first retention pass that found it behind every running transaction, so it starts again
at 0 when the workers move. While it does, vacuum leaves the dead rows of the delivery
queues, and the publication lanes' claims read past them and slow down.

First step, by `holder`: for `backend`, the session in `pg_stat_activity` with the oldest
`xact_start` among those with a `backend_xmin` (`usename`, `application_name`, `state`,
`query`), then end it with `pg_terminate_backend(pid)` unless it is Loom's own and about to
finish, or a standby's walsender in `pg_stat_replication` (`backend_xmin`): a standby
running with `hot_standby_feedback` on; for `replication_slot`, `pg_replication_slots`
(`xmin`, `active`): a slot whose consumer stopped; for `prepared_xact`, `pg_prepared_xacts`,
committed or rolled back by its owner. The standing guard is the role setting in [Postgres
operations](postgres.md#long-transactions).

## LoomSyncStandbysDropped

A process's lane check read an empty `synchronous_standby_names` under
`LOOM_PG_DURABILITY=synchronous`: the HA manager dropped the synchronous requirement, and
the primary alone acknowledges commits. A failover now can lose writes Loom already answered
and published.

First step: the HA manager's or the service's state of the standbys, then restore the
requirement. Until it is back, any failover follows the [failover
runbook](backup-and-recovery.md#after-a-postgres-failover).

## LoomJournalPartitionRefused

No memory journal partition has been added for at least 6 hours: the partitions run less
than 42 of their 48 hours ahead, or no process has read them in the last 6 hours. A
caught-up journal holds the current hour and the 48 after it, so it runs between 48 and 49
hours ahead, and with no partition added that falls a second each second: it reads under 42
hours 6 to 7 hours after the last add. The worker's DDL is refused pass after pass by its
100 ms lock timeout, its reads fail, or it does not run. It retries every 10 seconds, so
commits still have hours of partitions.

First step: the `pg_journal_partitions` worker's status in `/v1/admin/workers.status`. With
no reading, whether a process holds the workers lease and runs the worker, and the errors of
its passes. Otherwise its `journal partition ... a lock was not taken` warning, which names
the partition, then what holds it, and end that transaction: a lock on `loom.memory_journal`
or the partition (`pg_locks` joined to `pg_stat_activity` on `relation`: a DDL, a manual
`VACUUM` or `ANALYZE`, an index build, a `LOCK TABLE`), or, when the partition's detach is
pending (`pg_inherits.inhdetachpending`), the oldest snapshot, which its `DETACH PARTITION
... FINALIZE` waits for, held by any long transaction on any table: LoomSnapshotHeld names
its holder, the session with the oldest `xact_start` in `pg_stat_activity`.

## LoomJournalPartitionsShort

The memory journal's partitions have run less than 24 hours ahead of the Postgres clock for
5 minutes: the partition worker is not adding them. A commit whose hour has no partition
fails.

First step: the `pg_journal_partitions` worker's status and passes in
`/v1/admin/workers.status`, then LoomJournalPartitionRefused.

## LoomJournalPastHorizon

The oldest memory journal partition's hour has ended more than 2 hours past the journal's
horizon (`LOOM_PG_PAYLOAD_RESTORE_HORIZON_MINUTES`, by default twice
`LOOM_CH_BACKUP_INTERVAL_MINUTES` plus 60 minutes, and at least 24 hours) for 5 minutes: the
partition worker has not dropped it. The journal keeps growing and every statement that does
not name `committed_at` plans one more partition.

First step: the `pg_journal_partitions` worker's status, then its `a delivery or a marker
still needs it; kept` warning: a delivery still pointing into the partition's hour once its
rows were carried forward, or an unconfirmed marker whose revision only the partition holds,
keeps it ([the journal](../architecture/storage-authority.md#the-journal-and-the-vector-stage)).
One that nothing keeps waits on its detach, which waits for every snapshot older than it:
the oldest snapshot's holder (LoomSnapshotHeld, the oldest `xact_start` in
`pg_stat_activity`), or a lock on the journal as for LoomJournalPartitionRefused.

## LoomPublishedPartitionRefused

No published document copies partition (`loom.knowledge_published`) has been added for at
least 6 hours: the partitions run less than 42 of their 48 hours ahead, or no process has
read them in the last 6 hours. The `knowledge_pg_retention_sweep` worker adds them at each
pass, as the journal's worker does for the journal (LoomJournalPartitionRefused), so a
caught-up table runs between 48 and 49 hours ahead.

First step: the `knowledge_pg_retention_sweep` worker's status in
`/v1/admin/workers.status`, then its `published copies partition ... lock refused` or
`partitions not kept` warning, and what holds the lock as for LoomJournalPartitionRefused,
on `loom.knowledge_published`.

## LoomPublishedPartitionsShort

The published document copies' partitions have run less than 24 hours ahead of the Postgres
clock for 5 minutes. A document publication whose hour has no partition fails and leaves its
delivery owed, so documents stop reaching ClickHouse.

First step: the `knowledge_pg_retention_sweep` worker's status and passes in
`/v1/admin/workers.status`, then LoomPublishedPartitionRefused.

## LoomTaskEventLateCommit

Under the Postgres authority a task write's COMMIT returned more than `LAG_SECONDS` (3 s)
after the stamp of an event it wrote, so a cursor reading 3 s behind the clock may have
passed the event's seq before the event became visible, and skipped it. The write checks
its oldest stamp before its COMMIT, so the time went to the COMMIT itself, most often a
synchronous standby's acknowledgement.

First step: the process's `a task event became visible` warning, which names the org,
inbox, task and seq of each such event, then the standby's replication lag
(`pg_stat_replication`).

## LoomQuotaNear

At least one org has held 80% or more of its `memories` or `documents` limit for 15
minutes (gauge `loom.quota.orgs_near`, by `unit`). The limits hold under the Postgres
memory authority only, and the `org_usage_recount` worker counts the orgs near one every
5 minutes; the gauge counts orgs and never names one. At its limit an org's new memories or
documents answer 409 `QUOTA_EXCEEDED`, and at its documents limit its connected sources hold
new files back, while revisions, deletes and erasures still go through
([org quotas](../architecture/org-quotas.md)).

First steps:

1. Find the orgs: the Orgs page shows each org's limits beside its usage, with "near
   limit" or "at limit" after the figure, or run
   `loom call /v1/admin/tenant_quota.list orgs:='["<org>"]'`. A member of the org sees a
   `quota` entry in `ops.incidents`, with the share it holds.
2. Raise the org's limit (Set limit… on Orgs, or
   `loom call /v1/admin/tenant_quota.set org=<org> unit=documents limit:=<n>`), or ask the
   org to delete what it no longer needs.
3. The alert resolves once no org is near a limit at the next count. A process whose
   worker moved stops reporting its count an hour after its last pass.

## LoomSearchWaitDeadline

Reads that found earlier writes not yet in ClickHouse waited past
`LOOM_PG_PROJECTION_WAIT_MS` and answered 503 `PROJECTION_BEHIND`, for 5 minutes running
([pipeline SLOs](monitoring.md#pipeline-slos)).

First step: ClickHouse reachability, then `loom.pg.backlog` and the publication lanes:
LoomPublishLaneUnheld, the lane slot rows in `loom.leases` and the `slots not checked`
warning. The ops that waited, with the alert's job:

```promql
sum by (loom_operation) (increase(
  loom_pg_search_wait_ms_milliseconds_count{job="loom/<name>", outcome="deadline"}[5m]))
```

## LoomDeliveryBehind

The oldest pending memory delivery has been older than `deliveryOldestPendingSeconds` (2 s)
for a minute: writes are not reaching ClickHouse. A publication lane sends a write within
about one `LOOM_PG_PUBLISH_INTERVAL_MS` and its insert, and takes what a stopped writer held
once its lease ends, so a backlog this old for a minute means ClickHouse refuses, hangs or
does not answer the inserts, or no lane runs. Searches, and revisions (`memory.update`,
`memory.update_by_id`) of searchable rows, in namespaces that owe rows answer 503
`PROJECTION_BEHIND` after `LOOM_PG_PROJECTION_WAIT_MS`, and so do `memory.set` and
`memory.bulk_set` to a namespace that owes more than `LOOM_PG_ADMISSION_GAP_ROWS`
revisions, or past `LOOM_PG_ADMISSION_DEADLINE_MS` when another writer's unpublished
revision is within a write's reach; other writes keep committing.

First step: ClickHouse's health and its errors for `loom.memory` inserts, then `GET
/v1/health?include=postgres` (`postgres.backlog`) and LoomPublishLaneUnheld. Once ClickHouse
takes inserts again the lanes publish the backlog with no other step.

## LoomTaskEventsBehind

The oldest task event not yet in ClickHouse has been older than
`taskEventsOldestPendingSeconds` for 5 minutes, or no process has read the task outbox for
`backlogNotReadSeconds` while the release exports its telemetry. Under the Postgres
authority a task event cursor (a webhook, `task.updates`, `task.watch`) stops before its
inbox's or poster's oldest event not sent, so those cursors stop until it lands: ClickHouse
does not answer the `task_event_send` worker's inserts, or the worker does not run or cannot
read the outbox. Only that worker reads it, so the alert has a `source` label when no
reading came.

First step: the `task_event_send` worker's status and log (its `backlog not read` warning),
then ClickHouse reachability. In `GET /v1/health?include=postgres`,
`postgres.backlog.task_outbox` counts the events waiting.

## LoomDeliveryParked

A delivery or a task event is parked for 5 minutes: ClickHouse kept refusing it, a restore
reconcile holds a knowledge delivery, a publication withheld a knowledge delivery at an
address with a purged privacy removal, or a delivery has nothing to send.

First step: the delivery's `last_error`, which says which
([storage authority](../architecture/storage-authority.md#delivery)), and
`parked_deliveries`, `parked_audits` and `parked_knowledge_deliveries` in
`GET /v1/health?include=postgres`. A knowledge delivery held with `held by loom reconcile`
stays parked until a reconcile run completes: with none running, run it again whole
([restoring one store](backup-and-recovery.md#restoring-one-store)). A delivery parked with
`payload cleared, nothing to send` stays parked, and keeps this alert firing, until its row
is deleted ([parked deliveries](postgres.md#what-the-boot-checks)).
A knowledge delivery parked with `not published: a purged privacy removal at its address`
was not sent and is not retried: it is parked again whenever it is made due, and keeps
this alert firing until its row is removed.
[Parked deliveries](postgres.md#what-the-boot-checks) says what removes it.
With
`source="task_outbox"` it is a task event, logged by the `task_event_send` worker with its
org, inbox, task and seq; its row in `loom.task_outbox` carries the `last_error`, and a
cursor of its scope may have passed it
([parked task events](postgres.md#parked-task-events)).

## LoomDeliveriesIsolated

More than 100 owed memory deliveries have been sent alone (isolated) for 5 minutes: each
went unanswered in a send of its own while other inserts landed, which points to a
row-specific or partial ClickHouse failure rather than an outage
([delivery](../architecture/storage-authority.md#delivery)).

First step: the oldest isolated deliveries' `last_error`, then ClickHouse's errors for the
tables they owe:

```sql
SELECT org, namespace, seq, attempts, last_error FROM loom.memory_deliveries
WHERE isolate AND NOT settled ORDER BY lease_until LIMIT 20;
```

## LoomPublishLaneUnheld

A publication lane slot (`publish_lane/<i>` in `loom.leases`) has had no live row for more
than 20 seconds, twice its TTL, on some process's check: fewer than `LOOM_PG_PUBLISH_LANES`
lanes publish what writers left. Each process that runs background work keeps a presence row
(`publisher/<holder>`) and takes free slots up to its share of the lanes, counted over the
live presence rows; a slot stays free when a process whose presence row renews does not take
its share, because its checks fail.

First step: the logs of the processes that run background work for `pg_lanes: slots not
checked`, which names the Postgres error, and their rows in `loom.leases` (`SELECT name,
holder, renewed_at FROM loom.leases WHERE name LIKE 'publisher/%' OR name LIKE
'publish_lane/%'`): restart the holder with a presence row and fewer slots than its share.

## LoomMirrorBehind

A security mirror's row has been owed to ClickHouse for more than 30 seconds, or one is
parked: its table's sender is not landing what the Postgres head committed, and every read
of the mirror covering that row's org answers 503 `MIRROR_BEHIND` ([storage
layout](../architecture/storage-layout.md#deliveries)). A row parks after
`LOOM_PG_DELIVERY_MAX_ATTEMPTS` refusals of its own, and stays owed.

First step: the owed rows and their errors, then the sender's holder (`SELECT name, holder,
renewed_at FROM loom.leases WHERE name LIKE 'mirror_sender/%'`) and its logs for
`pg_mirrors:`:

```sql
SELECT tbl, org, row_key, attempts, last_error, lease_until
FROM loom.mirror_deliveries ORDER BY committed_at LIMIT 20;
```

Once what refused a parked row is fixed, `loom deliveries release --apply` makes it due
again.

## LoomUnconfirmedMarkersOld

The oldest unconfirmed marker the lanes' last sweeps read is older than 60 seconds: a
replica of the replicated ClickHouse has not shown a published row for a minute ([confirmed
publication](../architecture/storage-authority.md#confirmed-publication)). Searches in that
namespace score its marked writes from Postgres until they outnumber
`LOOM_PG_SEARCH_OVERLAY_ROWS`, then wait for the markers and answer 503 `PROJECTION_BEHIND`,
or read sequentially on SharedMergeTree.

First step: the oldest markers' tables and namespaces, then the replicas that
`LOOM_CH_CLUSTER` lists: `system.replication_queue` and `system.replicas` (`is_readonly`,
`absolute_delay`) on each.

```sql
SELECT tbl, org, namespace, marked_at FROM loom.memory_unconfirmed
ORDER BY marked_at LIMIT 20;
```

## LoomBacklogNotRead

No process has exported a delivery backlog reading for `backlogNotReadSeconds`, three
export periods, while the release exports its telemetry: the backlog read fails, no
delivery pass starts, or two passes start further apart than two export periods.

First step: the `backlog not read` warning in the `pg_delivery`, `knowledge_pg_delivery`
and `task_event_send` workers' logs.

## LoomMeterUnlanded

`loom.meter.unlanded_s` of one process has stayed above 600 s for 5 minutes: none of its
usage-meter flushes to `loom.usage_meter` has landed for ten intervals at the default 60 s
interval. Billing reads that process's totals late; it keeps them in memory, and loses them
if it stops before a flush lands.

First step: the process's log for `usage_meter: flush of … keys failed`, which names the
ClickHouse error. Then the insert path to ClickHouse from that process: its pool
(`loom.ch.pool.*`), the service's health, and `system.query_log` for inserts tagged
`usage_meter.flush`.

## LoomMeterLost

`loom.meter.lost_total` rose: usage-meter increments that never reached the table, so an
invoice built from it is short. `reason` says how:

- `final_flush`: the process's last flush, at shutdown or exit, failed or ran out of
  time. Its log has one `usage_meter: final flush failed` line per org with the process
  and the running total of each (day, meter) holding increments it had not landed. A flush
  that seemed to fail may have landed anyway: ClickHouse keeps an insert it received after
  the process stopped waiting.
- `dropped_day`: the process's clock went back across midnight, to a day whose totals it had
  already landed and dropped; the increment was refused rather than restarting that day's
  total from zero.

First step: for `final_flush`, the process's log just before the ERROR line. A
`usage_meter: final flush timed out after 5 s` WARNING means ClickHouse did not answer in
time; `usage_meter: flush of … keys failed` or `usage_meter: final flush could not run`
names the error; no line before it means the shutdown's own budget cancelled the flush.
Then the same ClickHouse checks as LoomMeterUnlanded, at the time the process stopped. For
`dropped_day`, the host's clock sync. Billing adjusts by the ERROR line
([billing](billing.md#what-can-be-lost)).

## LoomMeterNoOrgSpend

`loom.meter.unattributed_cost_nano_usd{reason="no_org"}` rose: a model call was made for no
org and was not the deployment's own, so its spend is billed to nobody.

First step: the ledger's cost rows with no org (`loom.agent_events` with `org` `-` or empty
and `upstream_cost_usd` above 0) name the operation or worker that made the call. A
background job must name the org of the rows it works on (`server.llm.customer.for_org`),
and a call for the deployment itself must run as `customer.system()`.

## LoomMeterUnadmittedRequests

`loom.meter.unmetered_requests{reason="no_admission"}` rose: a route answered requests `ok`
without going through the op gate's admission, so the usage meter bills none of them.

First step: the `ok` request rows of the alert's window in `loom.agent_events`, grouped by
`operation` and `transport`: the route that wrote them is one that authorizes outside
`gates.authorize` and must record its admission (`request_work`'s `admitted`) as the op gate
does.

## LoomLiveLegFailing

More than a quarter of one kind's live legs over 15 minutes, with at least 20 legs, end
`unavailable: upstream_error`: the upstream of that kind answers with errors, or cannot be
reached. A leg's `kind` is its registration's engine, or for a fresh read's `verify` leg
its source's kind ([fresh reads](../architecture/live-broker.md#fresh-reads)). The live
metrics count only callers' legs run outside private work; a connected source's search runs
under it and leaves only audit rows that name the source, with no outcome
([live broker](../architecture/live-broker.md#private-work)), and a scheduled probe is
Loom's own leg, which [`LoomLiveProbeFailing`](#loomliveprobefailing) reports instead.

First step: list the failing legs with `audit.list` for `event_type` `live.leg`; each row
names the registration (`source_id`, `source_name`), its state and reason, and the request.
The `live.breaker` rows of the same registrations show which breakers opened. A
registration whose credential was revoked, or whose upstream moved, fails every leg until
its owner fixes it; an upstream that is down recovers on its own, and the breakers keep
each process to one probe per cooldown (`live_breaker_cooldown_s`) meanwhile.

## LoomLiveCeilingHits

More than a fifth of all live legs run outside private work over an hour end `cut_off`
for one reason, with at least 20 of them. The alert's `reason` names the bound:

- `deadline`: the legs ran out of time before their upstream answered: a slow upstream,
  or a deadline set too short for it. A leg's deadline is the earlier of its
  registration's `max_execution_s` and the request's live time: `search.query`'s
  `live_deadline_ms`, else `knowledge_live_search_timeout_s`, and never more than
  `knowledge_live_search_timeout_max_s`.
- `bytes`, `hits` or `series`: the engine stopped the leg at its own bound on one
  leg's answer and served what it read up to there. No setting moves that bound: narrower
  calls stay under it.

A search's hit budget (the smaller of the request's `top_k` and
`knowledge_live_search_max_hits`) is shared out once the legs have ended, so the hits it
leaves out raise no `cut_off` here.

First step: list the `live.leg` audit rows with that reason. For `deadline`, compare their
`elapsed_ms` with the deadline in force; for an engine's bound, their registrations and
requests name the callers asking too broadly. Raise a limit only after every replica runs
a build that accepts the new value.

## LoomLiveBreakerOpen

Live breakers of one kind opened at least 3 times in 15 minutes, counted outside private
work only and under the kind the leg metrics name, a fresh read's source kind included.
Each process keeps its own breaker per registration: it opens after
`live_breaker_failures` failures in a row, refuses that registration's legs
(`unavailable: breaker_open`) for `live_breaker_cooldown_s`, then lets one probe through.
A registration that stays down opens again after each cooldown, in each process.

First step: list the `live.breaker` audit rows (`audit.list` with `event_type`
`live.breaker`); each names the registration and its `from` and `to` states. Then read
that registration's `live.leg` rows, as for
[LoomLiveLegFailing](#loomlivelegfailing).

## LoomRemoteRegistrationUnsafe

At least one live source has not served for 10 minutes: its last checklist run refused it,
or no run passed within `live_registration_check_max_age_s`. Its calls read
`unavailable: registration_refused`. The `live_registration_check` worker sets the gauge
on the workers-lease holder each pass, and a process that loses the lease sets it to 0.

First step: run `live.source.list` in each namespace that registers live sources; a
source reads `serving` `refused` or `stale`, and a namespace admin sees its `checks`, each
failing item with its fix. The `live.source.notice` audit rows name the sources the
worker's runs turned refused. Fix the item on the target, then run `live.source.check` for
the source, which answers the new verdict. A source that stays `stale` while its runs
never finish within 40 seconds has a slow target or too many objects; the
`loom.live.check_failures` counter reads `reason="timeout"` for it. A source held for
its environment tier (`tier_check.state` `mismatch`) is not counted here but in
`loom.live.registrations_tier_held`: the hold is a namespace admin's to lift, by setting
its tier or recording an override reason with `live.source.add`, or an operator's, when
`LOOM_ENVIRONMENT_TIER` changed by mistake
([environment tiers](../architecture/security.md#environment-tiers)).
Remove a source that should not serve any more with `live.source.remove`.

## LoomLiveProbeFailing

For 30 minutes, at least one approved operation of a ready live source failed its
golden-parameter probe. The `live_registration_check` worker probes each operation with
the golden parameters of its approved spec every `source_probe_interval_seconds` (300 s
by default), and sets the gauge on the workers-lease holder each pass. The other
operations of the source keep serving.

First step: run `live.source.list` in each namespace that registers live sources; a
failing operation reads `probe_state` `failing` with its `probed_at` and `probe_reason`.
The `live.probe` audit rows (`audit.list` with `event_type` `live.probe`) name each
operation whose probe changed state. A `live.source.notice` row with `state`
`probe_failing` is written on a pass in which an operation of the source turned failing,
and names every operation that pass stored failing. The owners' inbox keeps the first
notice of each source and UTC day, so an operation that turns failing later in the day is
named in the next day's notice. The reason says what to fix:

- `upstream_error:unknown_identifier`: a table, view or column the operation reads was
  renamed or dropped on the target;
- `upstream_error:columns_mismatch`: the operation answers other columns or types than its
  spec declares;
- `upstream_error:access_denied`: the source's user lost a grant;
- `upstream_error:limit` or `estimate_over_budget`: the golden call now reads more than a
  limit allows;
- `param_invalid`: the golden parameters no longer bind to the operation's parameters;
- `deadline`: the golden call ran past the probe's 60-second bound, or the source's
  `max_execution_s`;
- `upstream_error:timeout` or `upstream_error:other`: the target timed out or failed.

Restore the column, view or grant on the target, or set a spec that matches the target
and approve it; the next probe reads `ok`. Golden parameters should answer well inside 60
seconds.

## LoomCredentialRotationDue

At least one stored credential is older than `credential_max_age_days`. The
`credential_upkeep` worker counts them each hour on the workers-lease holder, by kind, and
the gauge `loom.credentials.overdue` reports the count for two hours after a pass. A
credential's age counts from the owning scope's last rotation: a source's, repository's or
registration's from when its value was sealed, a connected account's from when it was
connected, and a delegation's from its consent. A reseal (`loom secrets reseal`) keeps the
age, so it does not clear the alert.

First step: open Users → Credentials with Overdue only, or run `loom call credentials.list
overdue_only:=true` as an org admin (`scope=deployment` as a platform admin for every org).
Each overdue row names its kind, owner and holder, and how its value goes. Replace each
value through its holder (for example `knowledge.source.rotate` or `live.source.rotate`),
have its owner reconnect a connected account, or rotate a signing key or save the model
configuration again, which retires the old value. The mark clears at the next hourly count.
Set `credential_max_age_days` to 0 to turn the mark and the alert off.

## LoomPermissionRecheckFailing

For 15 minutes, more than a fifth of one source kind's live permission rechecks over the
last 15 minutes could not be checked, with at least 20 rechecks of that kind in the
window. An agent that sends `recheck_permissions` on `search.query` or `knowledge.search`
asks the source whether the caller may still read each of its top per-item hits; a
recheck that gets no answer serves the hit as last synced and names its ref in
`coverage.recheck_unavailable`. Likely causes: the upstream rate-limits the source, the
source's credential expired or was revoked, the source's [upstream
budget](../architecture/upstream-budgets.md) is spent, or the items' access lists or the
evidence that checks them cannot be read. Rechecks run as private work and record no
metric; the gauge is read on the supervisor lease holder, every five minutes, from the
rechecks' `live.leg` audit rows, which are filed under each copy's mirror. A recheck
counts as failed when its leg ends other than `searched`; one whose source answered
that the item is gone or moved, and a kind or caller no recheck can ask about, are not
counted, though their hits are named as unrechecked too.

First step: name the source. No token reads a mirror's rows, so an operator with
ClickHouse access runs:

```sql
SELECT JSONExtractString(subject, 'source_id') AS source_id,
       JSONExtractString(subject, 'source_name') AS source_name,
       JSONExtractString(subject, 'state') AS state,
       JSONExtractString(subject, 'reason') AS reason,
       count() AS legs
FROM loom.audit_log
WHERE ts > now() - INTERVAL 1 HOUR
  AND event_type = 'live.leg'
  AND match(namespace, '^acl-[0-9a-f]{24}$')
  AND JSONExtractString(subject, 'engine') = 'native'
GROUP BY source_id, source_name, state, reason
ORDER BY legs DESC
LIMIT 50;
```

`rate_limited` rows point at the upstream's limit or the source's budget: lower the
source's sync pace or the agents' `recheck_permissions`, or lower
`knowledge_search_recheck_max_items`, which bounds `n`: a page asks its sources about at
most twice that many items. `unavailable` with `upstream_error` rows point at the
credential or the upstream, the source's credential refused for the items included:
check the source with `knowledge.source.inspect` and reconnect its credential.
`unavailable` with `reach_unverified` rows mean the source returned no access list for
the items, or the callers' verified identities or the source's group evidence could
not be read: check that the source's credential may read the items' sharing, and the
source's group reads ([`LoomAccessListStale`](#loomaccessliststale)). `cut_off` rows
point at an upstream slower than the search's deadline. Setting
`knowledge_search_recheck_max_items` to 0 turns rechecks off while the source is fixed.

## LoomGovernanceJournalFailing

A governance outbox row has waited more than 60 seconds for the governance journal
([governance journal](../architecture/governance-journal.md)). Every change is still served:
its row waits in the outbox, and the `governance_journal_drainer` worker appends it once the
store takes it, exactly once. Until then a restore to a point after the change would not
replay it. The drainer reports `loom.governance.outbox_oldest_undrained_seconds` from the
process that holds the journal lease: the age of the oldest row past the journal's
watermark, or, while that process has not read the watermark yet, of the oldest row
committed since it took the lease. With no journal store, while the genesis waits for every
replica to run the outbox migration, from every process that does not hold the lease or
whose workers stopped, and after a pass whose read of the outbox failed, it reports nothing
and the rule stays quiet.

First step: read the reason `/v1/health/ready` lists for the not-required check
`governance_journal`, or run `loom doctor`, whose `governance_journal` line names the
store, the failure and its repair:

- `governance_journal_unavailable: bucket unreachable (…)` or `postgres unreachable (…)`:
  check the store's credentials and network from a workers pod, and for a bucket that
  object lock is on with no default retention
  ([store setup](backup-and-recovery.md#governance-journal-store));
- `no drainer pass in the last 60 s`: check that a workers process runs
  (`LOOM_BACKGROUND_WORKERS`) and holds the workers lease, under which it runs the drainer,
  that the drainer's pass takes the `governance_journal_drain` lease, and the
  `governance_journal_drainer` row on Health → Workers;
- `the drainer's last pass could not append to the journal store`: the store answers the
  check's reads and failed the drainer's append, or the audit key does not open on the
  workers process. The drainer's last error is on its row in `/v1/admin/workers.status`.
  On a bucket, the `loom doctor` line `object lock is not enabled on the bucket` means the
  store refuses every locked write: give the document bucket object lock
  ([upgrade step](upgrades.md#the-governance-journal-on-the-document-bucket)); the check
  fails, and the alert fires once a row has waited 60 seconds, until it has;
- `an outbox row has waited <n> s`: the drainer's passes fail before they append that
  row, or fall behind; its last error is on its row in `/v1/admin/workers.status`;
- `the drainer's last pass could not read the outbox`: the pass's read of the outbox
  failed, whether the pass did or not. Check ClickHouse, or Postgres under the Postgres
  memory authority, from a workers pod; the drainer's last error is on its row in
  `/v1/admin/workers.status`;
- `the audit key the journal signs under has no private part`: the key was blanked after
  its retirement before the journal appended the record of its rotation, which that key
  co-signs. Restore the key's private part from a backup of `loom.audit_keys` taken before
  it was blanked; the next pass appends the rotation. The hourly upkeep keeps that key's
  private part, so this follows only a key blanked by hand, or by a server of the previous
  release during a rolling upgrade.

A store that answers can show its chain written over, removed or out of order. The drainer
then appends nothing until the store is repaired, and the outbox keeps each row. The check
names the fault when its own read shows it. Otherwise it reads
`the journal store shows a record written over, removed or out of its chain`, and the
drainer's last error, on its row in `/v1/admin/workers.status`, names the fault.
`loom governance-journal export --out DIR` exits 4 and names the first record that does
not verify. The faults:

- `loom.governance_journal_head does not name the journal's last record (<n>)`, in
  Postgres: the head row, which the server's role may update, names a record other than
  the journal's last row, record `<n>`, or is gone. An append would chain from the head
  row, so none runs. The export names `record <m> (loom.governance_journal_head)` with
  `gap`. As the server's role, which owns the head table, write the head row again from the
  last row, then find out what moved it:

  ```sql
  INSERT INTO loom.governance_journal_head (id, seq, record_hash)
  VALUES (
      1,
      coalesce((SELECT max(seq) FROM loom.governance_journal), 0),
      coalesce(
          (SELECT record_hash FROM loom.governance_journal ORDER BY seq DESC LIMIT 1),
          decode(repeat('00', 32), 'hex')
      )
  )
  ON CONFLICT (id) DO UPDATE SET seq = excluded.seq, record_hash = excluded.record_hash;
  ```

  With an empty journal, it writes `seq` 0 and 32 zero bytes, as the migration does.

- `journal object <n> does not follow the one before (…)` or
  `journal object <n> names no first record`, on a bucket: object `<n>`, written after the
  chain, has a header that claims records another object holds or names no first seq. A
  header is only its writer's word, so the drainer chains after no such object. When the
  export names no earlier object as `overwritten`, object `<n>` came from a writer the
  bucket policy should have refused. Delete each version of
  `<LOOM_DOCUMENT_S3_PREFIX>-governance-journal/seq/<n>` (`<n>` as 20 digits) and of every
  object after it, by version id (`aws s3api list-object-versions`, then
  `aws s3api delete-object --version-id`), and narrow the policy
  ([store setup](backup-and-recovery.md#governance-journal-store)). A version under its
  compliance retention cannot be deleted before the retention ends, and the journal stays
  stopped until then.

- `the journal holds its genesis, and no record of it reads`, on a bucket: a delete marker
  over the first object hides every record, while the genesis marker shows the journal
  holds one, so the drainer appends no second genesis. The export names `record 1` with
  `overwritten`. Delete the delete marker by its version id
  (`aws s3api list-object-versions --prefix <LOOM_DOCUMENT_S3_PREFIX>-governance-journal/seq/`,
  then `aws s3api delete-object --version-id`), which makes the locked object current
  again. Run the export again: it names a delete marker over a later object the same way.

The alert clears once the backlog drains; `loom.governance.outbox_undrained` falls to 0
and `loom.governance.journal_lag_seconds` shows how long the last records waited. No
outbox day is dropped before the journal holds each of its rows, however long the
outage.

## LoomBackupOld

A table group's newest restorable native backup is older than its recovery point: one hour
for `governance` and `memory`, a day for `content`
([native backups](backup-and-recovery.md#native-backups)). A restore now would lose more
than that. The workers-lease holder reads `loom.backup_points`: a group's age runs from its
newest completed backup at the newest migration head every group has one at, so after a
migration the governance and memory ages keep rising until the content backup at the new
head completes. A deployment that never ran `loom backup run` has no series.

First step: run `loom doctor` and read its `backups` line, which names the restorable head,
each group's age and any group whose backup at a newer head is missing.

- `head <n> waits for a backup of content` after a deploy: run
  `loom backup run --group content`.
- A group with a failed run: read the error of its newest failed row,
  `SELECT point, detail FROM loom.backup_points WHERE table_group = '<group>' ORDER BY point DESC LIMIT 5`,
  fix it (the destination, a grant, a probe that kept differing), then run
  `loom backup run --group <group>`.
- Governance and memory runs that fail while the content backup runs, with the error
  `another backup or restore is running, and this server takes one backup or restore at a time (allow_concurrent_backups off)`:
  turn `allow_concurrent_backups` on in the server configuration.
- No run at all since a restore: run a backup of every group.
- Every run of a group refuses with `a backup of <group> started at <t> is running` while
  none runs: a run killed mid-backup, such as an evicted CronJob pod, left its `running`
  row with no end. Such a row holds back each run of the group for 12 hours and pauses the
  retention restamp of the group's tables. Check that no `loom backup run` of the group is
  alive and that no replica still runs its backup,
  `SELECT id, status FROM system.backups WHERE id LIKE 'loom-<group>-%' AND status = 'CREATING_BACKUP'`
  on each server, then end the row with the detail it carries, whose migration head the
  restorable set files it under:
  `INSERT INTO loom.backup_points (table_group, point, started_at, finished_at, status, detail) SELECT table_group, point, point, now64(3), 'failed', jsonMergePatch(argMax(detail, finished_at), '{"error":"ended by hand"}') FROM loom.backup_points WHERE table_group = '<group>' GROUP BY table_group, point HAVING argMax(status, finished_at) = 'running'`,
  and run `loom backup run --group <group>`.

The alert clears once a backup of the group completes at the restorable head.

## LoomPatchFoldBehind

A table's oldest lightweight-update patch part that no fold covers was written more than 30
minutes ago, one backup interval. `BACKUP` copies no patch part, so a backup taken now
restores the rows that patch changed with their values from before it
([patch parts](backup-and-recovery.md#patch-parts)). The `patch_fold` worker reports
`loom.patch.oldest_unfolded_age_seconds` per table from the workers-lease holder.

First step: look for the fold's mutation of that table. The alert's `table` label reads
`loom.<name>`, while `system.mutations` names the table `<name>` in the database
`LOOM_CH_DATABASE` names (`loom` by default):
`SELECT mutation_id, command, latest_fail_reason FROM system.mutations WHERE database = '<database>' AND table = '<name>' AND NOT is_done`.
A fold that keeps failing names its error there, and the worker kills it and submits
another at its next pass; check the `patch_fold` row on Health → Workers. A fold runs on a
part only after every older mutation of it, so one behind a long mutation of the same
partition, such as an erasure's, runs once that ends; until then a `loom backup run` of the
table's group fails at once and names the mutation, and the restamp writes no patch part
into that partition. Otherwise `loom backup run` folds the group's tables itself before it
backs them up, so the backups stay whole while the worker is behind.

## LoomRestoreDrillFailed

The newest restore drill that `loom restore-drill record` wrote to `loom.backup_points`
failed ([the restore drill](backup-and-recovery.md#the-restore-drill)): a restore of the
deployment's backups at its capacity class would not be back in service within the recovery
time, or would serve something it should not. A deployment that never recorded a drill has
no series.

First step: run `loom doctor` and read its `restore_drill` line, which names each reason
from the drill's report; the report file and its `.reconcile.json` hold the step times.

- `total … is past the … recovery time`: the restore, the reconcile, the index rebuild or
  the warm-up took too long. The report's `timings` names the step: a slow restore wants
  a faster path to the backup destination. A rebuild too slow at production's
  `vector_index_memory_budget_bytes` and `vector_index_builds_in_flight` means production's
  own recovery is that slow: raise `vector_index_builds_in_flight`, or the budget, on
  production, set the drill deployment's to match, and run the drill again.
- `the reconcile exited …`: read the `.reconcile.json` report's reasons, then fix and run
  the drill again.
- `the erasure residue census found … rows in scope`: an erasure run again left rows; a
  real restore would serve them. File it as a bug with the report.
- `… reset scopes not rebuilt` or `… failed their build`: the report's `scopes_not_ready`
  names each such index (`<class>:<org>/<namespace>`) with `failed` or `not rebuilt`, and
  its `errors` name a build pass that failed. Indexes not rebuilt within the recovery time
  on a drill deployment smaller than production want its `vector_index_memory_budget_bytes`
  and `vector_index_builds_in_flight` at production's. An index named
  `failed before the drill` or `held before the drill` was so before the restore, and one
  named `switched off` or `org takes no work` is one no worker would build; none of them
  fails a drill.
- `every index is switched off on the drill deployment, and production builds … of the indexes left to build`:
  the drill ran with `vector_index_memory_budget_bytes` at 0 while the restored builds
  show production builds indexes, so it timed no rebuild. Set the drill deployment's
  budget to production's and run the drill again.
- A step's error: `the restore exited …`, `the connection failed: …`,
  `the reconcile failed: …`, `the index rebuild failed: …`,
  `the <class> build pass failed: …` or `… noted failures: …`, `the warm-up failed: …`, or
  `the centroid check failed: …`. The step raised or noted a failure, and the reason names
  its error type and code, never a value; the drill's error output holds the message. After
  `the restore exited 1`, it names what stopped the restore: a group's `RESTORE` error,
  which means backups that do not restore, or the migrate or the view that failed. Each
  would stop a real restore too, unless the drill deployment caused it, such as its
  ClickHouse or Keeper going away during the restore: then fix the drill deployment, run
  the drill again on a new one and record that run. For another step's error, once the
  store it names is reachable, run the drill again on a new drill deployment.
- `the warm-up stopped at the recovery time with ready indexes not loaded: …`: the steps
  before the warm-up spent the recovery time; the `total` reason names the slow step.
- `a ready vector index did not load its graphs or reads past the rescoring bound`: the
  drill's error output names the index whose load failed; otherwise a graph index's files
  did not restore with its parts. Check that the backup destination keeps every file of a
  part.
- `a ready ivf index lacks the centroids of the generation it serves`: the drill's error
  output names each such index and the generation its `generation` state row serves, which
  `loom.vector_centroids` does not hold, so a real restore would read it as one cluster, a
  scan of its whole copy. Under the Postgres authority, which holds that row, the reconcile
  resets every `ivf` index and the drill checks only those it built again, so a build that
  served no centroids caused it: file it as a bug with the report. With no Postgres
  authority the row and the centroids restore from the content group's backups: check that
  those hold `loom.vector_centroids`.

The alert clears once a passing drill is recorded.

## LoomUpstreamThrottled

For 30 minutes, one upstream's method class kept stopping callers: a draw on its
[upstream budget](../architecture/upstream-budgets.md) was refused in each 15 minutes, or
the upstream answered at least 3 rate limits in each 15 minutes. A refused draw sends
nothing: a sync turn ends `rate_limited` and resumes when the budget's pause ends, and a
live search names the source `rate_limited`. The rate limits counted include those a
source worker reports for its turns
([remote holders](../architecture/upstream-budgets.md#remote-holders)). The metrics count
draws outside private work only, so a connected source's draws raise nothing here.

First step: for an org admin, Health → Sources with its State filter set to Paused lists
the paused sources of the namespaces the admin administers. A paused source's Rate column
reads "Paused until" with the time its budget lets the next request out, the same time its
sync status names; a throttled one reads how many rate limits it met in 24 hours. A
namespace admin finds the same Rate column on the Library's Sources page.
`loom knowledge source list` answers each entry's `rate` in its JSON, and
`loom knowledge source inspect` prints a `rate:` line.

Across the deployment: the alert's labels name only the upstream (`kind`) and the method
class. List every budget of them that is paused or met a rate limit in the last 24 hours,
by org and credential, from the store the deployment runs. `hour` in `throttled` is the
epoch hour, `floor(epoch seconds / 3600)`.

Under the Postgres memory authority:

```sql
SELECT org, credential_id, upstream, method_class, paused_until,
       (SELECT coalesce(sum((h->>1)::int), 0) FROM jsonb_array_elements(throttled) h
         WHERE (h->>0)::bigint > floor(extract(epoch FROM now()) / 3600) - 24) AS throttled_24h
FROM loom.upstream_budgets
WHERE upstream = '<kind>' AND method_class = '<method_class>'
  AND (paused_until > now() OR throttled <> '[]'::jsonb)
ORDER BY paused_until DESC NULLS LAST, throttled_24h DESC;
```

On ClickHouse alone, where a time in `state` is epoch seconds and null for none:

```sql
SELECT org, credential_id, upstream, method_class,
       JSONExtractFloat(state, 'paused_until') AS paused_epoch,
       if(paused_epoch > toUnixTimestamp(now()), toDateTime(paused_epoch), NULL) AS paused_until,
       arraySum(t -> t.2, arrayFilter(t -> t.1 > intDiv(toUnixTimestamp(now()), 3600) - 24,
                JSONExtract(state, 'throttled', 'Array(Tuple(Int64, Int64))'))) AS throttled_24h
FROM loom.upstream_budgets_km
WHERE upstream = '<kind>' AND method_class = '<method_class>'
  AND (paused_until IS NOT NULL OR throttled_24h > 0)
ORDER BY paused_until DESC, throttled_24h DESC;
```

`credential_id` names the credential as the budget does: `source:<source_id>` for a
source's own credential, `connection:<connection_id>` for an account connection, or a
sealed credential's id.

Causes and remedies:

- A declared rate above the upstream's real limit: lower it (`--declared-rps` on
  `loom knowledge source update`, or the source's Rate dialog).
- A credential shared with callers outside the deployment, or with replicas of the
  previous build during a rollout: wait out the rollout, or give the deployment its own
  credential.
- Too many sources on one credential: split them over credentials, or raise
  `upstream_budget_sync_weight` to favour sync turns over live reads.
- A long `Retry-After`: nothing to do, the pause ends by itself.

## LoomSourceSyncBehind

A source's last successful turn is older than its freshness bound: the sync interval
(`LOOM_KNOWLEDGE_SOURCE_SYNC_INTERVAL_SECONDS`) times
`LOOM_KNOWLEDGE_SOURCE_AGE_OBJECTIVE_FACTOR`, or for a source assigned to a worker subject
the time its copies may go unverified. A source that never succeeded counts from when it
was added. Every turn stamps `last_synced_at`, a failed or held one too, so the time a
source last succeeded is kept apart (`last_ok_at` in its sync state). The sync pass
publishes the count per kind from the states it reads; sources an admin paused are left
out. The alert's label names the kind alone, never a source or an org.

First step: Health → Sources, as an org admin, lists every source with its state, the last
turn's status and error, and for a status that names its remedy what to do; as a namespace
admin, `loom knowledge source list` shows the same within one namespace, and prints a line
on stderr for each source whose upstream API is turned off.

Causes and remedies:

- A failing status (`failed`, `credential_invalid`, `needs_reconnect`, `blocked`): the
  status and error name it; rotate the credential, reconnect, or fix what the error says.
- `upstream_disabled`: the upstream's admin turned its API off. No turn runs until a
  namespace admin updates the source or asks for a sync, or a check of the source that
  reads the upstream API passes (`loom knowledge source check`). Ask an admin of the
  upstream account to turn the API back on, then sync the source now.
- A held dependency (`dependency_hold`): the embedder, an extractor, a store or the
  upstream did not answer, and the turns charge no item while the hold lasts
  ([a dependency that is down](../architecture/failure-and-recovery.md#document-ingest-and-source-sync-while-a-dependency-is-down)).
- A budget pause: the upstream's rate limit keeps the source's turns waiting
  ([LoomUpstreamThrottled](#loomupstreamthrottled)); lower the declared rate or spread the
  sources over credentials.
- More work than the passes reach: each workers pod (the leader alone without Postgres)
  runs up to `LOOM_KNOWLEDGE_SOURCE_SYNC_CONCURRENCY` turns at once, and a pass starts no
  turn once its time bound is spent, so the late sources are the ones no pass started in
  time. A turn that its own document bound
  (`LOOM_KNOWLEDGE_SOURCE_SYNC_DOCUMENTS_PER_TURN`) cuts short still ends ok, with
  `cut_reason` `documents`, and dates its source, so raising that bound does not clear
  this alert. Raise `LOOM_KNOWLEDGE_SOURCE_SYNC_CONCURRENCY`, add a workers pod, raise
  `LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`, or split a source that takes most of the
  pass.

## LoomAccessListStale

For 15 minutes, a mirrored source assigned to a worker subject held copies whose access
list is older than the source's `permission_lag_bound_s`, or uploads to one were sent with
such a list. A copy is shown only while its list is younger than the bound
([per-document freshness](../architecture/access-lists.md#per-document-freshness)), so
those copies are shown to no reader. Two counters say so, and neither names an org, a
source or an address:

- `loom.knowledge.access.stale_sources`: the copy age scan of the `knowledge_source_retire`
  pass found, within the hour, a mirrored source (not paused) holding a copy whose list is
  past the bound. Stored lists age when no turn reads them again: the worker is stopped,
  blocked or failing, a refresh fails, or the source is too large to read again within the
  bound.
- `loom.knowledge.access.withheld`, `reason: acl_stale`, counted by each web process: the
  worker sends lists already past the bound, so it reads them less often than the bound
  allows.

First step: as a namespace admin, the Library's Sources page shows each assigned source's
stale count ("N copies withheld because their access list is older than its bound"), and
`loom knowledge source list` answers `access_stale` in each entry's JSON and prints the
same line on stderr. Run it in the namespaces that hold mirrored sources.

Then, for the source it names:

- Check its worker's last turn: `loom knowledge source inspect` shows its sync block, and
  `withheld_n1` counts the documents the worker kept back because the server stored no
  lists or took no files, which a server upgrade ends.
- Upgrade the worker: a worker that reads each list again on every turn sends a list
  younger than the bound.
- For a `table` source whose profile sets `access: per_document`, the worker sends only
  the lists the table holds, and counts `acl_stale` for each row it reads with a list
  past the bound. A row whose copy holds its revision is not read again, as that copy
  has the newest list the table holds. The job that fills the table must read each row's
  list again and move its `acl_checked_at` well within the bound
  ([table contract 1](../guides/document-worker-as-a-service.md#table-contract-1)).
- Raise the source's `permission_lag_bound_s` only if the upstream lets a reader keep a
  document that long after their access was removed: re-send its assignment with the
  longer bound. The bound is how late a revoked reader may still be shown a copy. A
  per-document table source serves no bound longer than its profile's
  `permission_lag_s`, and ends each turn `blocked` with `tool_not_allowed` until the
  profile allows it: raise `permission_lag_s` first, print the new digest with
  `loom-source-sync --check`, and assign the source again with the new
  `--profile-digest` and the longer bound.

## LoomChatAppDeadLetters

The chat app's store holds turns in `dead`: each failed `store.max_attempts` times (5 by
default) and is not asked again until someone replays it. The rule is the
[chat app chart's](../../chat_app/chart/README.md), with no wait: the app reads its store
every few seconds into `loom.chat_app.dead_turns` and exports it each
`telemetry.export_interval_s`.

First step: list the dead turns, newest first, with each one's attempts and the reason of
its last failure:

```bash
chat-app --config /etc/loom-chat-app/config.yaml replay --list
```

The same rows are in the store, for a store you can query (Postgres, or the embedded
file with `sqlite3`):

```sql
SELECT turn_id, attempts, reason, updated_at FROM chat_turns
WHERE state = 'dead' ORDER BY updated_at DESC LIMIT 50;
```

A reason such as `backend_unavailable` or `loom_5xx` says Loom failed for longer than the
attempts last; fix that first ([chat app failures](../architecture/chat-app.md#failures)).
Then `chat-app replay <turn_id>` sends one turn back to be answered with its attempts
reset, and the alert clears once no dead turn is left. A turn left dead is deleted with
the others after `store.retention_days`.

## LoomChatAppNotReady

For 5 minutes, a chat app replica failed a readiness check, named by the alert's `check`
label, or no replica of the release exported its readiness for 10 minutes (`check`
`no_telemetry`). A replica that is not ready still stores and acknowledges its events,
but every question it picks gets the unavailable sentence and none reaches Loom.

First step: the [readiness table](chat-app.md#readiness) gives each check's cause and its
fix. The replica's `readiness_changed` log line names every failing check with what it
points at, such as `namespace_unreachable:policies`, its status file
(`/run/chat-app/ready.json` under the chart) holds the check names, and each question
refused meanwhile logs a `not_ready_refusal` error line with its request id.

- `no_telemetry`: no replica runs, or none reaches the collector. Check the Deployment's
  Pods, `telemetry.otlpEndpoint` and the NetworkPolicy's egress to the collector.
- `contract_too_old` during a Loom upgrade: replicas of the old build answer without a
  field the app reads, and the check clears once every Loom replica serves the new one.
- `embedded_store_taken`: a second Pod opened the embedded store's file, which serves one
  replica; the chart's `Recreate` strategy keeps an upgrade from doing so.

## LoomRunLabelUnavailable

For 10 minutes, Loom refused content calls or `run.begin` calls with 503
`BACKEND_UNAVAILABLE`, reason `run_label_unavailable`: the run's record of the namespaces
a call served could not be stored, so nothing the call found was sent
([run reads](../features/runs.md#run-reads-and-parent-runs)).

- A bot that can write is refused before its call runs, or once a read answered, an
  audited read (`knowledge.synthesize`) or one above the viewer role (`erasure.export`)
  included. A call that writes is refused only before it writes; one whose record fails
  after it wrote is served, its run marked incomplete, or, when no marker lands either,
  left unmarked: `loom.run.reads_incomplete` counts those with `outcome` `unmarked`.
- A person's call is served, its run marked incomplete. It is refused when the run the
  request names cannot be read, and a read is refused when no marker lands either; a
  write whose marker fails too is served unmarked. Under `fleet_unread` nothing is
  written for persons, since an older release may be serving.

`loom.run.label_refusals` counts the refusals of bots and persons alike, by `reason`:

- `store_unavailable`: the record's waited insert failed, or the run a request names could
  not be read, or the record's quorum inserts queued past their wait. Its insert waits for
  a majority of the table's replicas, so on two ClickHouse replicas one replica down is
  enough; `run.begin` is refused then too, a person's included, and counted here.
- `label_state`: the namespaces' label state could not be read.
- `served_unknown`: the namespaces an answer served from could not be read.
- `answer_too_large`: a bot's answer held more items than Loom reads to name their
  namespaces. The call is refused with 422 `SCOPE_TOO_LARGE`, which a narrower call
  clears, so the alert leaves this reason out.
- `fleet_unread`: the record had begun in the deployment, or the process could not read
  whether it had, and the process could not read which releases its replicas run.
- `store`: a person's read whose incomplete marker failed too: the store took no write.
- `items`: a read of mirrored documents whose item reads could be neither recorded nor
  marked lost; refused for a person too, since a later write could carry what it read.

First step: run `loom doctor`. Its `run_reads_durability` line names how the record is
stored, and `clickhouse_reachable` whether ClickHouse answers.

Then:

- On two ClickHouse replicas, bring the stopped replica back; the refusals end once both
  take writes. To serve through the next outage, configure the Postgres authority
  (`LOOM_PG_DSN`) or add a third replica in a third zone, so a majority survives one
  replica.
- With `label_state`, read the `label_state_unavailable` refusals of the same window: the
  label state's read fails for every op, not only this one.
- With `served_unknown`, the server log names the answer whose items could not be read.
- With `fleet_unread`, read the heartbeat errors in the server log: the process reads the
  live replicas, and whether the record has begun, from the same store.

## LoomOrgIdentityStale

For 15 minutes, a source designated its org's identity source had no complete identity
turn that started within its `permission_lag_bound_s`; a source that has ended none since
it was designated counts from its designation. Group entries on the org's documents
resolve through the org's flattened directory, and a membership older than the bound
admits nobody
([org identity evidence](../architecture/document-sources.md#org-identity-evidence)), so
readers who reach a document only through such a group are shown nothing. After a
replace, the previous source's memberships still admit until their own bound passes, and
the new source counts as stale only once its bound has passed since its designation. The
counter `loom.knowledge.identity.org_stale` says so: each `knowledge_source_retire` pass
adds the designated sources it found stale, with no org, source or address.

First step: as an org admin, `org.identity_source` (`loom call org.identity_source`)
names the designated source and its `last_complete_turn_at`; none means no turn ended
complete since it was designated.

Then, for that source:

- Check its worker's identity turns: `loom knowledge source inspect` shows the identity
  block, whose `status` says how the last turn ended and `users_status` whether its pages
  were recorded. `records_pending` means the erasure keep-out lists, or the user
  records, could not be read or written during the turn, which a later turn retries.
- A turn that never ends complete (`partial`, or a group past the bound on one source's
  groups) leaves the clock where it was: give the worker the time or the rate it needs to
  read the whole directory in one turn.
- Designate another source with `org.set_identity_source` only if this one no longer
  reads the directory; the new source's first complete turn replaces the evidence.

## LoomAnswerQualityShift

Within a day of a build or live-settings change, the share of assistant answers that are
`unsupported` or have a citation or name that failed its check rose above
`answerTrailShiftRatio` (1.5) times its share over the 7 days before, over at least
`answerTrailMinAnswers` (50) answers in the last 24 hours (`loom.answer.support`). The
change is the later of this build's first start among the live processes and the newest
live-settings override (`loom.config.changed_at_seconds`), which only a process with a
live read of the heartbeat rows reports. A week before with no such answer sets the bar at
0, so after a change any such answer counts once the minimum is met. A restart reads as a
build change too whenever it removes the build's oldest live process while every other
process of the build started within the day: a node drain, the eviction or out-of-memory
kill of the oldest replica while the others are new from a scale-up or a crash, or any
restart of a single replica. The ratio and the minimum still need a real rise, but that
rise then has no build or setting behind it.

The 24 hours hold the hours before the change too. At a steady answer rate, a rise to r
times the week's share passes a ratio R after 24 × (R − 1) / (r − 1) hours and fires half
an hour later: at 1.5, a doubling fires about 12.5 hours after the change, a rise to 1.6
times about 20.5 hours after it, and a rise to about 1.5 times or less never does. The
group runs every 10 minutes, as each comparison reads a week of samples of every series.

First step: tell a restart from a change. Read the time of the change,
`max(loom_config_changed_at_seconds)`, against the deploys and `loom settings history`
(every setting's changes, newest first): a time that matches neither is a restart, which
the pods' restart counts and ages confirm. The rise is then real but no change caused it,
so revert nothing and read what rose as below.

Then find what rose and since when, with
`sum by (grade, check_failed) (increase(loom_answer_support_total[24h]))` against the
same with `offset 24h`, and compare the `assistant.ask` rows of `loom.agent_events` on
each side of the change: `args['out_support']` and `args['out_check_failed']` by
`build_commit` tell a build from a setting, and `loom settings history <name>` names how
a setting changed ([quality trail](../architecture/assistant.md#quality-trail)). Revert
the build or the setting that changed.

## LoomLabelledReviewBacklog

A labelled output has waited for review for more than 7 days, as the `label_upkeep` pass
last read it (`loom.governance.labelled_awaiting_review_oldest_s`;
`loom.governance.labelled_awaiting_review` counts the items). An item is one run's rows
labelled with a namespace, or one run's Declared complete writes, in a target whose
settings ask for review (`declassify_review`)
([labels](../architecture/labels.md#declassify)). A memory row or a block waits from its
latest version's write, so one written again since, by a declassify of another of its
label namespaces among others, waits from that write. The gauges are reported for an
hour after the pass last counted every org; while a count takes longer, or while an org's
count keeps failing (the `label_upkeep` worker's failures name the labelled backlog), the
alert has no data. An org that is suspended, being deleted or deleted is not counted.

Find it on the dashboard under Review queue → Labelled outputs, where a holder of the
label namespace's declassify role, or the target's admin, sees Waiting for review.

What clears an item depends on its kind:

- a run's labelled rows: declassify them (Declassify, or `loom compliance declassify`), or
  delete them;
- a run's Declared complete writes: mark the run reviewed (Mark reviewed, or
  `loom compliance declassify` with `--run <run> --reviewed`). The item counts the
  writes, not the rows they stored, so declassifying or deleting those rows leaves it
  waiting until its writes are more than 90 days old;
- either kind: turn `declassify_review` off on the target in Namespace settings →
  Governance.

## LoomDecisionQualityBelowGate

For 15 minutes, the latest report of an open deployment decision stratum task had a figure
below the decision quality gate for the origin the alert names. The gauge
`loom.decision.stratum.below_gate` counts, per origin, the namespaces with such a report;
the process that holds the workers' lease reads it from the store every five minutes, and
it names no namespace. A report is computed only when a namespace admin asks for one
(`knowledge.suites.decision_sample` with `action=report`), so the alert follows the
measurement, not each mining pass.

Nothing changed because of it. A report writes no setting, source or default: whether a
namespace keeps mining decisions of that origin is its admin's call
([deployment decision strata](../features/memory/decision-strata.md#the-report)).

First step: list the namespaces and tasks below the gate, with database access:

```sql
SELECT org, namespace, task_id, JSONExtract(body, 'below', 'Array(String)') AS below
FROM loom.decision_strata FINAL
WHERE row_kind = 'report'
  AND (org, namespace, task_id) IN (
      SELECT org, namespace, task_id FROM loom.decision_strata FINAL
      WHERE row_kind = 'task' AND state = 'open' AND expires_at > now())
  AND has(below, '<origin>')
SETTINGS do_not_merge_across_partitions_select_final = 1;
```

Then read each one's stored report as an admin of its namespace ([Calling an
operation](../reference/cli.md#calling-an-operation)):

```bash
loom call knowledge.suites.decision_sample action=get --namespace <namespace>
```

`action=report` computes a fresh one. The SDK's CLI computes one too and prints each
origin's figures as a table, then the origins below the gate
([deployment decision strata from a terminal](../features/memory/decision-strata.md#from-a-terminal)):

```bash
loom suites decisions report --namespace <namespace>
```

In the answer:

- `figures` gives each figure of each drawn origin with its counts (`hits` of `n`), its
  value, its Wilson 95% interval (`ci_low`, `ci_high`) and its state. `fail` is below the
  gate. Decision precision fails when its interval's low bound is under 0.85; every other
  figure fails when its value is under its own threshold. A figure over fewer than 30
  items reads `too_few` and never fails, so a fresh task raises nothing. A people figure
  that no review can correct reads `not_measured` and never fails either.
- The precision figures come from the people's reviews of the sampled decisions; recall
  from the documents two labellers labelled and agreed on, or a third adjudicated;
  lineage from the linked sets whose every document has settled gold, from two agreeing
  labels or an adjudication. `origins` says how far each got.
- `by_source` gives decision precision and recall per source. A source that fails where
  the origin's other sources pass points at that source's items or its connector, not at
  the origin.
- `public_default_origins` names the origins Loom's own public stratum passed, for
  comparison.

Then the admin decides: turn mining of that origin off on the sources that fail
(`mine_decisions`), keep it on and draw again after the miner changes, or keep it on as
it is. Closing the task (`action=close`) takes its namespace out of the count, and so does
the task's expiry 180 days after its draw; the alert clears once no open task's report has
the origin below the gate.

## Related

- [Billing](billing.md)
- [Monitoring](monitoring.md)
- [Kubernetes](kubernetes.md#alert-rules)
- [Telemetry](../features/observability/telemetry.md)
