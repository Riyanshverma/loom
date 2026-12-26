# TypeScript SDK reference

The TypeScript SDK (`@clickhouse/loom`, source in `sdk/typescript/src/`) is a typed client
over the [HTTP API](./http-api.md). Its op types are generated from the server's operation
registry. It behaves like the [Python SDK](./python-sdk.md): identity binding, an
`Idempotency-Key` for every idempotent op that is not read-only, pacing on the rate-limit
headers, retries, a `consumer` tag, and typed errors that carry the server's `code`.

## Install

Node 22.13.0 or later (it uses the platform `fetch`). No runtime dependencies.

```bash
npm install @clickhouse/loom
```

The SDK's version is the server release's
([supported versions](../operations/supported-versions.md)). A release not yet on npm
installs from its assets
([installing from a GitHub Release](../development/release-process.md#installing-from-a-github-release)).
The source build requires Node 22.22 or later on the 22.x line, Node 24.11 or later
on the 24.x line, or Node 26 or later. For a clone at `<clone>`, build it with
`npm --prefix <clone>/sdk/typescript ci && npm --prefix <clone>/sdk/typescript run build`,
then run `npm install <clone>/sdk/typescript` in your project.

The package ships ESM and CommonJS builds with their own declaration files and
imports no Node built-in when it loads; signing in loads `node:fs` and the
other built-ins it needs on first use. The framework adapters are their own entry
points: `@clickhouse/loom/integrations/ai-sdk`, `@clickhouse/loom/integrations/langchain`,
`@clickhouse/loom/integrations/langgraph`, `@clickhouse/loom/integrations/mastra`,
`@clickhouse/loom/integrations/openai-agents` and `@clickhouse/loom/integrations/strands`.

## Credentials

The client picks its server and credential as the Python SDK does (`readEnv`).
The `profile` option names a `loom login` session and its server. Otherwise
`baseUrl` wins, else `LOOM_BASE_URL`, else `http://localhost:7777`, and the
credential is `tokenProvider` or `apiKey`, then `LOOM_API_KEY`, then a bot's
`LOOM_CLIENT_ID` with its key or workload token (`MachineLogin`), then the
session `login()` / `loom login` stored in `~/.loom/credentials` for that
server (profile `LOOM_PROFILE`, default `default`; it refreshes itself), and
finally the first line of `~/.loom/token`, the file `loom mint-token --save`
writes. The last two are read in Node only, on the first request. A stored
session is used only for the server it signed in to.

`login(server?, { profile })` signs in with the OAuth device flow and stores
the session in the file the Python SDK and the CLI share; `logout(profile?)`
revokes it and `whoami(profile?)` asks the server who the credential a client
sends is, in the same order, at `LOOM_BASE_URL`, else the server `loom login` signed
in to, else `http://localhost:7777`, as the Python `loom.whoami()` picks it; with `profile`
named, who that session is. An answer of `authenticated: false`, from a token the server
cannot verify, such as a revoked one, is returned as it is, where the Python SDK raises
`AuthInvalid`. A session is asked at its own server, however the address writes it.
The answer names a session in `profile`, and any other credential in `credential`
(`LOOM_API_KEY`, `LOOM_CLIENT_ID` or `~/.loom/token`) with no `profile`. A refused
session names the `loom login` to run. A refused key or bot says to replace or unset
it, since a call sends it before any sign-in; a refused `~/.loom/token` says to replace
or delete it, or names the `loom login` that a call then sends instead. While the
default profile holds a session for another server, no message names a `loom login` of
that profile, which would end the session: it names the `loom whoami --profile` that
asks that session and the `loom login` that signs in beside it under another profile,
as the Python SDK does, and `login()` refuses that profile's placeholder `<name>`.
`login()` answers what `whoami()` does, with the `profile` it signed in.
`login()` takes the server's address alone, an `@` in its path written `%40`,
and refuses any other before it sends a request: one that holds a
`user:password@`, a query or a fragment, or one that holds `%40` and that
`URL`, the parser a request is sent with, does not read as an http(s) address,
as it reads none with `%40` in its host part, where it would read as an `@`.
A session stored under an address that holds an `@`, or one that holds `%40`
and that `URL` does not read, is sent nothing: reading its token, renewing it,
`whoami()` and a client given its `profile` raise an `AuthError` that names
the `loom login` to run, and `logout()` forgets it here, asks the server
nothing and returns `false`. A
refresh holds the lock directory `~/.loom/.credentials.lock.d`, which the
Python SDK takes too. A process takes it by renaming a private directory that
holds an owner file (its pid and host) onto that path, and touches it every
10 s by its own clock while it holds it. A waiter breaks a lock untouched for
60 s, or one untouched for 20 s whose holder on this machine is no longer
running; a Python waiter on Windows does not check the pid and waits the 60 s.
Breaking a lock and releasing one both rename it away under the claim
directory `~/.loom/.credentials.lock.d.breaking`, so a break never renames a
lock taken after a release.

A blank or whitespace key counts as no key, so the next source is read and an exported-but-empty
variable does not become `Authorization: Bearer `. The key and the headers of the `headers` option are held in
ECMAScript private fields: `JSON.stringify` shows `apiKey: "…1234"` and no
header, and `util.inspect` shows neither.

An error message, `JSON.stringify` and `util.inspect` of a client, its
transport or a login, a log line, the lines `login()` prints and the `server`
of `whoami()` name a server without any `user:password@`, query or fragment.

## Quick example

```ts
import { Datapack } from "@clickhouse/loom";

const pack = new Datapack("acme", "support", {
  baseUrl: process.env.LOOM_BASE_URL!,
  apiKey: process.env.LOOM_API_KEY,
  consumer: "support-bot",
});
const bot = pack.agent("assistant");

// waits until a search finds the new key
await bot.remember("deploy_window", "Deploys run Tue and Thu only; never Friday.", {
  wait_for_verdict: true,
});
const hits = await bot.recall("when can we deploy?", { top_k: 5 });
const answer = await bot.ask("When is the deploy window?");
if (!answer.abstain) console.log(answer.answer, answer.memory_keys);
```

`ask` synthesizes an answer only with a real LLM provider configured on the
server; on the stock stack's fake providers it abstains or returns a stub.

## Clients

- **`LoomClient(options)`** is the whole surface.
  - `client.call("memory.search", input)` is typed end to end through the
    generated `OpMap`.
  - `client.memory.search(input)` is the same call through a generated group
    accessor; multi-word verbs are camel-cased (`memory.bulk_set` →
    `client.memory.bulkSet`).
  - `callWithResponse(name, input)` returns the body with `requestId`,
    `schemaVersion`, `serverTimingMs`, `rateLimit`, `attempts` and the server's
    `hint` / `hintCode`.
  - `callRaw(name, body)` calls an op the generated table does not know (a newer
    server): untyped, and with no `Idempotency-Key` unless you pass
    `idempotencyKey`.
  - An op name is two or more parts joined by a dot, each an ASCII letter followed
    by ASCII letters, digits and underscores. `call`, `callWithResponse` and
    `callRaw` reject any other name with a `LoomError` of category `input` and send
    nothing; the message repeats the name only when it is 1 to 64 characters of
    printable ASCII. A route under `/v1/` that is no op goes through
    `client.transport.get(path)` or `client.transport.post(path, body)`, where
    `path` is the part after `/v1/`.
  - `capabilities()` pairs `ops.capabilities` with the token's own claims
    (decoded, not verified), cached 60 s; `spec(name)` reads one op's generated
    spec.
- **`Agent(org, namespace, agent, options | client)`** fills the identity
  `(org, namespace, agent)` on every request, with `userId`, `sessionId` and
  `runId` per call. A read whose `agent` defaults to every agent's rows
  (`memory.search`, `memory.ask`, `procedure.list`, …) gets `"*"` unless
  `agentId` names one. Its verbs: `remember`, `recall`, `ask`, `ingest`,
  `outcome`, `contextPack`, `canCall`, `mentor`, `guide`, `session(sessionId)` and
  `tools(scope)`. An agent named `""`, `"-"` or `"*"` becomes
  `sdk-ts:<script>` with a warning. A call given a `runId` (a verb's scope, a
  session's options or the tools' scope) carries it in the body and in the
  `X-Loom-Run-Id` header, so the server records the call under the run also when
  the op's input has no `run_id`. To report the version a run used, send
  `run.complete`'s `used_versions` as the decimal text `memory.ask` answers in
  `memory_key_versions`: a memory's version is above 2^53, so the numeric `version` of
  a hit is rounded once it is parsed
  ([the version a report names](../features/runs.md#the-version-a-report-names)).
  A fifth argument, `{ membershipCacheS }`, is how long `agent.audience.checkMembers`
  keeps an answer (0 to 600 seconds, default 600).
- **Answering for an audience**
  ([choosing an audience](../guides/audience-scoped-retrieval.md#choosing-an-audience)):
  `agent.withAudience(audience, (scoped) => ...)` runs the callback with an Agent whose
  calls (its verbs, `call`, and the sessions, tools and publications it makes) send
  `X-Loom-Audience` over the client's `audience` and require its echo; calls through
  `client` directly are not scoped, and a call's own `audience` option wins.
  `agent.audience.checkMembers(group, persons)` calls `identity.members_in` with the bot's
  own token for 1 to 1,000 persons, kept `membershipCacheS` for the exact set of persons; a
  refusal rejects and is never kept. `chooseAudience({ group, membersOk, openPrincipal, conversationPublic })`
  picks the audience, null to answer the asker alone, and `agent.coverage.askerNote(reply)`
  returns `WITHHELD_FOR_AUDIENCE` when the reply left out something the asker can read
  because of its audience, else null.
- **`Datapack(org, namespace, options | client, agentOptions?).agent(name)`** spawns
  agents that share one client and the Agent options.

### Options

`LoomClientOptions`: `baseUrl`, `apiKey`, `timeoutMs` (each attempt's wait,
60 s by default), `retry`,
`ratelimitMaxWaitS` (15 s by default; 0 disables 429 waiting), `consumer`,
`onBehalfOf` (sent as `X-Loom-On-Behalf-Of`; the server honours it only when
the token's subject is listed in `LOOM_TRUSTED_CALLERS`), `audience` (who will read every
answer, sent as `X-Loom-Audience` on every op call and the assistant's chat, `LOOM_AUDIENCE`
when left out and none when blank; the account and upload routes and the evidence pack, which
answer no content and refuse it, are sent none, nor is MCP, whose tool calls take it as an
argument; a content answer that does not echo it rejects with
`NotAppliedError`, see
[reading for an audience](../guides/audience-scoped-retrieval.md#clients-that-carry-the-audience)),
`headers`, `logger`, `logLevel`, and injectable
`fetch`, `sleep` and `now` for tests. A function given as `fetch` must honour the
`redirect: "manual"` every request asks it for. Per call (`CallOptions`): `timeoutMs`,
`idempotencyKey`, `requestId`, `signal`, `retry`, `audience` (this call's
`X-Loom-Audience`, over the client's) and `runId`, which labels the
call with a run through `X-Loom-Run-Id` and leaves its body as it is (a body
`run_id` on a read filters to the run's own rows). An id that is not a header
value (a character outside printable ASCII) is not sent.

`sessionProtection` binds an application-owned handle that observes every answer and
stops automatic capture once an answer is marked
([the package README](../../sdk/typescript/README.md#application-owned-session-protection));
binding a handle alone sends no declaration. `declareSessionProtection: true` sends
`X-Loom-Session-Protection: v1` with every request, the promise that text of a private
source reaches nothing the client sends later on its own. It needs the handle that keeps
the promise: without `sessionProtection` the constructor throws a `LoomError` of
category `input`. A deployment with mirrored sources on answers a client that sends no
declaration with 409 `SESSION_PROTECTION_REQUIRED` on a session-content operation and
with `status: "denied"` on `knowledge.source.live` and the `knowledge.source.worker_*`
operations.

`requireWriteLabels: true` sends an op that stores content (`memory.set`, `memory.pin`,
`knowledge.upsert`, the working-memory writes and the bulk writes `memory.bulk_set`,
`memory.import` and `knowledge.bulk_add`: the entries of `OPS` with `storesContent`) only
once `ops.capabilities` reads `write_labels: "enforced"`, every replica then storing a
write under the label of what it was derived from. Until then such a call throws
`NotAppliedError` (`fields` `["write_labels"]`, `stored` false) and sends nothing.
`enforced` is kept for the transport's life and `pending` for 30 s. Every other write of
content (`knowledge.add`, `memory.update`, `memory.update_by_id`) computes no label and
is sent and stored unlabelled whatever the option.
`Capabilities.writeLabels` holds the value a `capabilities()` call read.

While `timeoutMs` is unset, an op the server declares a longer client timeout for
(`Operation.client_timeout_s`, the `clientTimeoutMs` of its entry in `OPS`) gets that
per attempt: 300 s for `memory.redact`, `erasure.request`, `collection.delete`,
`knowledge.move`, `knowledge.restore`, `knowledge.source.worker_preview` and
`erasure.export`, the time Node's built-in `fetch` waits for response headers. Under the
Postgres storage authority each of the first five can wait inside the call until no server
process can still be copying what it removes into ClickHouse
([publication](../architecture/storage-authority.md#publication)); the preview runs its
selection proof inline, up to 242 s ([source
registration](../architecture/mcp-source-worker-boundary.md#source-registration)); and an
export runs its seven section reads one after another. A client-wide `timeoutMs` applies
to every op, these included; a per-call `timeoutMs` changes one call alone. On Node, an
attempt longer than 300 s needs a `fetch` whose dispatcher waits as long for headers.

## Typed operations

`src/generated/ops.ts` is produced by `python scripts/codegen/sdk_ts_gen.py`
from `server.operations.registry.ALL_OPERATIONS`: one interface per Pydantic input and
output model, shared definitions hoisted once. `OpMap` binds every op name to
its input and output; `OPS` is the table of specs (group, method, required
role, idempotency, maturity, latency budget, audit, read-only, client timeout,
`everyAgent` for a read whose `agent` defaults to every agent's rows, and the time
and coverage fields of an op that answers for another time);
`GENERATED_OP_COUNT` is its size.
Dates ride the wire as ISO-8601 strings; unconstrained fields are `unknown`. CI
runs the generator with `--check`, so a server change that alters a request or
response shape cannot merge without regenerating the types.

```ts
import { LoomClient } from "@clickhouse/loom";

const loom = new LoomClient({ baseUrl, apiKey });
const out = await loom.call("memory.search", { org, namespace, query: "deploy window", top_k: 10 });
const same = await loom.memory.search({ org, namespace, query: "deploy window" });
```

`memory.get`, `memory.get_by_id`, `memory.bulk_get` and `memory.list` take `known_as_of`
(record time) and `as_of` (world time). The answer then carries `verdict` (on each entry
of a list) and `coverage`
([past-time reads](../features/memory/past-time-reads.md)):

```ts
const then = await loom.memory.get({
  org,
  namespace,
  agent,
  memory_key: "deploy_window",
  known_as_of: "2030-01-01T09:00:00Z",
});
if (then.verdict === "value") console.log(then.value, then.since);
if (!then.coverage?.complete) console.log(then.coverage?.summary);
```

An answer to a request with a time field whose `coverage` has no `clock` throws
`PastTimeNotAnswered` (`fields` names the time fields sent, `code` is
`PAST_TIME_NOT_ANSWERED`): the server that answered did not read the time field and
served today's state, as an older build does during a rolling upgrade. The error is
retryable.

A write that sends `expected_revision` (`knowledge.add`, `knowledge.upsert`,
`knowledge.delete`, `knowledge.update_metadata`, or a `knowledge.bulk_add` entry) stores
only over that live revision and answers `outcome`: `conflict` stored nothing
([concurrent edits](../features/knowledge.md#concurrent-edits)). An answer that shows a
field the call sent was not applied throws `NotAppliedError` (`fields`, `field` the first,
`stored`, code `NOT_APPLIED`), and `OlderReplicaError`, its subclass with code
`GUARD_NOT_APPLIED`, for `expected_revision`: a server a release behind stored the write
without the check, so read the document back. `notApplied(answer, sent)` returns the sent
fields an answer names in `ignored_args`.

### Files

`loom.knowledge` also sends a file for the server's extractor to parse
([ingesting files](../features/knowledge.md#ingesting-files)); the SDK parses nothing.

- `upload(scope, data, filename)` posts the bytes (`Uint8Array`, `ArrayBuffer` or a `Blob`
  such as a browser `File`) to `/v1/knowledge.upload` with their sha256 (none where Web
  Crypto is missing, as on a browser page served over plain http). It is paced on a
  429 as an op is, retried after a connection failure, and on an answer only when it
  proves the server never ran it (a retry after a connection that dropped once the file
  was stored leaves a second upload, which expires unused).
- `waitForIngest(scope, ingestionId)` polls `knowledge.ingest_status` until the job ends: a
  `TimeoutError` after `timeoutMs` (600 s by default), at once for a job not found, and an
  abort through `signal` stops it. It polls on real timers, not a `Transport`'s injected
  `sleep`.
- `ingestFile(...)` does both around `knowledge.ingest`, titling the document by the file
  name less its extension unless `title` says otherwise; a `.transcript.json` file is
  titled by its own `title`, else its name. `waitTimeoutMs` bounds the wait;
  `call` holds the upload's and the ingest's own request options (`timeoutMs` for a large
  file over a slow link), and `call.signal` also stops the wait.

```ts
const status = await loom.knowledge.ingestFile({
  org,
  namespace,
  data: new TextEncoder().encode("# Runbook"),
  filename: "runbook.md",
  source_uri: "repo://runbook.md",
});
// status.state: ready | partial | failed | cancelled
```

### The assistant

`loom.assistant.stream({ namespace, question, history, answerChars, turnKey,
historyBudgetChars, effort, namespaces, audience, live, citationRetry, requireQuotes,
clarify, signal, readTimeoutMs })` asks the
Loom assistant through `POST /v1/assistant/chat/completions` as the client's token and
yields `{ type: "text", text }` for each piece of the answer, then one
`{ type: "answer", answer }` with its `runId`, usage and the citations the server
checked (`{ kind, text, verified, reason, ref, anchor }`, and for a verified one the
display fields of the item it matched: `title`, `link`, `date`, `dateKind`,
`modifiedAt`, `createdAt`, `syncedAt`, `status`, `authority`, `complete`, `origin`,
`namespace`, `source`, `sourceKind`, `tags`, `snippet`, `sqlDigest` and `docSets`; for
a discussion `discussion` (`chat` or `meeting`) and its `topic`, such as a channel, when
its store names one, both empty otherwise; and for a `live` citation the call it
verified against: `operation`, `operationTitle`, `parameterDigest`, `fetchedAt` and
`rowCount` ([citation fields](../architecture/assistant.md#citation-fields); empty from an older
server), the `quote` a doc, memory or live citation ends with
([quotes](../architecture/assistant.md#quotes)), and `decision`, a `CitationDecision`
for a citation of a decision
([decision citations](../architecture/assistant.md#decision-citations); null for any
other citation and from an older server)), and its `support` (`AssistantSupport`:
[support](../architecture/assistant.md#support); a value the SDK does not know, or none
from an older server, reads as `"unchecked"`), and its `steps`: what it did, one
`AssistantStep` (`op`, `ok`, `origin`, `durationMs`, `phase`, `label`, and for a SQL
query the `statement` it ran) per tool call and per step the server took itself, such as
starting the text
([steps](../architecture/assistant.md#steps); a step with no `label`, as an older server
sends, is left out; keep those whose `origin` is not `"host"` for the calls alone), with
`stepsCut` when `steps` lists only the run's first steps, and what its searches covered:
`searched`, one entry per distinct set of filters such as `"all sources"`, and `coverage`,
the union of the coverage blocks its searches and live requests returned, with the
server's keys, or `null` when it holds none
([what an answer searched](../architecture/assistant.md#what-an-answer-searched); `[]` and
`null` from an older server), and `completion`, how it ran (`AssistantCompletion`:
`costUsd`, null when unknown and never 0 for unknown, `costStatus`, `durationMs`,
`queueMs`, `usage`, `steps`, `toolCalls`, `runId`, `model`, `requestId`, `outcome`,
`effortApplied`, whether a model turn was sent with a reasoning effort and false from a
server that does not send it, `turnKeyChecked`, `feedbackRecorded`, whether the run takes
a label, and `feedbackNoteChars`, the characters a label's note may hold then (0 when the
run takes none), both absent from a server that predates
[answer feedback](../architecture/assistant.md#answer-feedback);
[how an answer ran](../architecture/assistant.md#how-an-answer-ran); `null` from an older
server), and `historyUsed`, what the server did with `history` to fit its budget
(`AssistantHistoryUsed`: `read`, `leftOut` and `cut`, counted over the turns that hold
text; [caller history](../architecture/assistant.md#caller-history); `null` from an older
server). Each `history` turn (`AssistantTurn`) may carry a display `name` (at most 64
characters) and a `speaker` (`asker`, `person`, `bot` or `assistant`), labels the model
reads as data, never identity. The server fits `history` into a budget counted in UTF-8
bytes; `historyBudgetChars` lowers it, in bytes. `answerChars` asks for about that many
characters, a hint the model is told, and `effort` for how hard the model reasons
(`"low"`, `"medium"` or `"high"`, where the provider takes an effort; absent takes the
deployment's [reasoning effort](../architecture/assistant.md#reasoning-effort)). All three
are sent in the body's `loom` object, and `ignoredArgs` names the options the server did
not read. `turnKey` names the question (1 to 128 letters, digits, `.`, `_`, `:` or `-`):
a repeat with the same key while that answer runs, or after it completed, throws
`AnswerAlreadyStarted` with `reason` (`running` or `completed`) and the first answer's
`runId` ([turn keys](../architecture/assistant.md#turn-keys)). A server that predates
options sends no completion, so with `completion` null they may not have been read.
`namespaces` names more namespaces to read and `audience` the reader the answer is written
for, and `live: false` runs no live operation while `live: true` also has its searches
read live sources, each sent in the body's `loom` object, the audience in the
`X-Loom-Audience` header too ([answer sets](../architecture/answer-sets.md)); the answer's
`namespacesRead`, `namespacesUnreadCount` and `audience` say what it read, and `live` the
`live` option it applied (empty, or `null`, from an older server), and a server that did
not apply `namespaces`, `audience` or `live` throws `NotAppliedError` once the answer
ends, in place of the answer. The audience travels as a header, so it must be printable
ASCII: for a person whose address is not, send `user:<handle>`. The answer's `charts` are
the charts it declared over the rows of its own queries (`AssistantChart`: `title`,
`mark`, `x`, `y`, `color`, `receipt`, `points`, `lowerBound` and `spec`, a Vega-Lite v5
spec whose inline values are the rows it plots), read from its `loom.chart` events, and
`chartsDropped` those it left out (`ChartDropped`: `title` and `reason`;
[charts](../architecture/assistant.md#charts); `[]` from an older server);
`charts: false`, sent in the `loom` object, offers the answer no chart. With
`clarify: true`, sent in the `loom` object, an answer to a question with two or more
readings may ask which one is meant in place of answering: its `clarification`
(`AssistantClarification`: `question`, `choices`, each a `label` and a `value`, and
`recommended`, the index of one) holds them, its `text` the question with the numbered
choices ([asking which one](../architecture/assistant.md#asking-which-one)); `null` for an
answer, one that is malformed, and from an older server, which answers as usual.
`screenWithheld` says why the
[outbound screen](../features/memory/conflicts-and-refusal.md#outbound-screen) withheld an
answer written for an audience wider than its asker, `block` or `unavailable`, with no
text, citation, chart or clarification; `''` when it did not, and from an older server.
`citationRetry: true` gives a citation or name that fails its check one correction turn
([the correction turn](../architecture/assistant.md#the-correction-turn)), which the
server runs only when asked, and its `loom.text_retry` event yields
`{ type: "textRetry" }`, as one does when a clarification replaces the text: the text
yielded so far is void, and the answer's `text` holds only the text after the last one. `requireQuotes: true` refuses an answer whose doc,
memory or live citation carries no verified quote; an answer from a server that did not
apply it, one with such a citation without a quote, throws `NotAppliedError`. Both are
sent in the body's `loom` object when true. The live `loom.step` events, `loom.text_done`
and any other `loom.*` event, such as one a newer server sends, are skipped, and
`loom.done` is read into `completion`. A refusal throws its typed error before any text;
an `error` event after the answer began throws the same way. An answer that began is
never resent, nor one refused with a 429; a 401 with a token provider, which comes before
the answer starts, is sent once more with a fresh token. `readTimeoutMs` (300,000) bounds
the request and then each read, as an answer is silent while a tool call runs: past it
the stream throws `TimeoutError`. An abort through `signal` closes the answer on the
server too. `loom.assistant.ask` is the op: one whole answer.

`loom.assistant.feedback(runId, label, { note, org })` labels one answer's run through
`assistant.feedback.submit`, in `org` or else the token's org: `label` (`AnswerLabel`) is
`"correct"`, `"partly_correct"`, `"wrong"`, `"unsure"`, or `"retracted"` to withdraw the
caller's label, which takes no note. Send it once the answer's
`completion.feedbackRecorded` is true. The label is stored under the person the token
stands for (or acts for) and replaces their earlier label on the run. A run the caller
cannot read, of another org, past retention or with no record throws the 404
`RESOURCE_NOT_FOUND` of a missing run. A note longer than `completion.feedbackNoteChars`
(the server's `answer_feedback_note_chars`, 2,000 by default) throws the 422 with `reason`
`note_too_long` and the `limit`; it is never cut. It resolves to the server's output
(`AnswerFeedback`: `run_id`, `label`, `labeler_kind`, `person` or `automation`,
`recorded_at`, `drafts_opened`, the review drafts a person's `wrong` filed or found on the
cited items, and `answer_report`, whether the label waits for the namespace's admins). An
older server sends neither of the last two.

### Audience labels

`within(label, audience)` and `postable(results, audience)` keep only the results an
audience may see before a bot posts them
([check each result's audience label](../guides/audience-scoped-retrieval.md#5-check-each-results-audience-label-before-posting)).
`within` answers for one `audience_label`. `postable` takes a `search.query`,
`memory.search` or `knowledge.search` answer, a list of hits or an MCP result's
`_meta.ifc.items`, and returns `{ kept, refused }`, which hold every hit of every section
and list in answer order. An audience other than `public`, `everyone`, `group:<id>` or
`user:<person>` throws a `RangeError`, and an answer asked with `format: "table"` a
`TypeError`.

```ts
import { postable } from "@clickhouse/loom";

const { kept } = postable(answer, "group:support");
```

### Probe before you rely

```ts
import { probe } from "@clickhouse/loom";

const p = await probe(loom, {
  ops: ["memory.ask", "context.pack"],
  fields: { "memory.search": ["exclude_keys"] },
});
if (!p.ok) console.warn(p.missingOps, p.missingFields);
```

`p.unknownToSdk` names ops the server has that this SDK version does not.
`caps.canCall(op, namespace)` is three-valued: `true` or `false` when both the
op's role and the token's role are known, `undefined` when the SDK cannot tell,
in which case make the call and let the server decide.

## Sessions and tools

`bot.session(id, { userId, flushEvery })` binds one (user, session) scope:
`resume({ query })` returns `context.pack` as `system` plus the transcript tail
as `messages`; `append(...turns)` writes `conversation.append` now and runs
`memory.set_from_messages` every `flushEvery` turns; `offload(text, { summary })`
parks a large tool result (`context.offload`) and `fetch(blobKey, { pattern })`
reads it back; `note()` appends to working memory; `close()` flushes. If the
namespace has conversation logging off, the session warns once, sets
`transcriptStored = false` and keeps extracting.

`bot.tools(scope)` gives a model six Loom verbs (`loom_remember`,
`loom_recall`, `loom_ask`, `loom_offload`, `loom_read_parked`, `loom_note`) as
`definitions("openai" | "anthropic" | "generic")`, and
one `execute(name, args)` dispatcher that returns the string the model reads,
validates required arguments, and truncates past `maxResultChars` (`loom_recall` leaves
out its lowest-ranked memories whole to fit, counted in `omitted`). The schemas
match the Python SDK's. `loom_remember` and `loom_note` take `labels` (`[]` for the user's
own words), which a bot's write needs when its run read nothing
([declaring what a write came from](../guides/headless-bots.md#declaring-what-a-write-came-from)).
A memory `loom_recall` returns carries the marks that say how far
it holds, and the caller's private notes are among the memories
([the fields](../features/integrations/frameworks.md#what-loom_recall-returns)).

`bot.tools(scope, { codeNamespace: "code-repo" })` offers the read-only
`loom_code_lookup` first. `only: ["loom_code_lookup"]` selects just that tool; memory
still uses the Agent's namespace. Code results remain valid JSON under `maxResultChars`
with explicit omissions. See [code tools](../guides/code-tools.md) for request bounds,
model guidance and uncertainty.

`bot.tools(scope, { toolset, raiseErrors, replyChars, client })` returns a
`ToolsetTools`: the tools the server's MCP listing carries on `toolset` (`context`, or a
`+` union such as `core+context`), each call run as an MCP `tools/call`. The session, run
and audience rules are in
[a server toolset as the model's tools](../features/integrations/frameworks.md#a-server-toolset-as-the-models-tools).

- Options: `replyChars` (the connection's reply budget, 1 to 1,000,000), `raiseErrors`
  and `client` (sent as `X-Loom-Client`, default `loom-sdk`). `only`, `codeNamespace`
  and `maxResultChars` beside `toolset` throw, as do `raiseErrors`, `replyChars` and
  `client` without it.
- `await tools.load()` opens the session and reads the listing once, and throws
  `NotAppliedError` on a server that does not name the toolset it serves. A `load()`
  that fails ends the session it opened. `close()` ends the session, logging a failure
  rather than throwing it.
- `definitions(format)` gives the listed names, descriptions and input schemas as the
  server sent them. `listingSha256()` resolves to the SHA-256 of `canonicalJson` over
  each tool's name, description and input schema, which equals the server's hash of the
  listing. `instructions` is the text `initialize` answered with, the tools' guide and
  the caller's profile, for the model's system prompt.
- `execute(name, args, { promptId, toolCallId })` returns the text an MCP client of the
  same connection reads, waiting as long as an HTTP call of the tool's op does (130 s
  for `loom_query` while `timeoutMs` is unset). A refusal returns its text, or with
  `raiseErrors` throws its typed error, picked by the refusal's code when it names no
  status. An answer without a field the call sent throws `NotAppliedError` in both
  modes.
- The Agent's name is the connection's MCP client name, which the server takes as its
  agent; a name that is not lower-case letters, digits and hyphens, or that the server
  aliases (`codex-mcp-client`), is logged as a warning. The Agent's namespace (on an op
  the SDK knows, not a search, code or tracker op) and the scope's `userId` and
  `sessionId` go into a call's arguments that leave them out; `agentId` is refused.
- The scope's `runId` goes as `X-Loom-Run-Id`, and into a write that names no run, as
  over HTTP.
- The Agent's audience (`withAudience`), else the client's `audience`, goes into the
  `audience` argument of each call of an op that answers content, since MCP refuses the
  header. With an audience, a call that runs no op the SDK knows, such as
  `loom_activate` or a newer op by its own tool or through `loom_op`, and `instructions`
  throw `LoomError`.

`bot.pointerBlock(prompt, { namespace: "code-repo" })` returns the code pointer block
to put above a coding agent's task prompt, or `""`, built by the coding-agent plugins'
rule: the same query, and the same gate and text for the same answer. `topK` (1 to 5,
default 3) caps the pointers, `checkoutPrefix` is written before each path and `org`
names the namespace's org when it is not the Agent's. It sends one `code.search` with no
reranker and no model-backed leg (`serverDefaults: true` leaves both to the deployment's
settings), and of the prompt at most 2,000 characters of the
request inside it, with credentials replaced; `pointerRequest(prompt)` returns that body.
See [code pointers for a task prompt](../guides/issue-code-pointers.md).

```ts
const session = bot.session("thread-42", { userId: "u1", flushEvery: 8 });
const { system, messages } = await session.resume({ query: "resume the billing migration" });
await session.append({ role: "user", content: userText }, { role: "assistant", content: reply });
const blob = await session.offload(buildLog, { summary: "pytest run 812" });
await session.note(blob.pointer);
await session.close();
```

## Reading as a person

A bot registered to read as people (`delegation` on, a key in `LOOM_CLIENT_KEY_*`, so its
client sends a `MachineLogin`) gets a token that reads as one person from a `Delegation`:
`agent.delegation`, or `new Delegation(agentOrClient, { store, returnUrl })`.

- `tokenFor({ person, audience, clientState, refused })` resolves a `DelegatedToken`
  (`accessToken`, `expiresAt` in epoch milliseconds, `consentExpiresAt`, `renewalLink`
  within the renewal notice, and `audPrincipal`, the audience the token is bound to). It
  hands out the cached token for the person and `audience` while it has 30 s left, and
  exchanges the person's refresh grant with a fresh proof of the bot's key
  (`MachineLogin.clientAssertion()`) otherwise, or when `refused` is the token a call just
  answered 401 for. With no grant, or one whose consent was revoked or ended, and no
  `audience` asked, it exchanges a person assertion (`MachineLogin.personAssertion()`) for
  a `person` that is an address, which an org admin's group consent answers for a member of
  the group. Otherwise, or when no group consent covers the person, it rejects with
  `DelegationRequired` (an `AuthError`) whose `consentLink` the bot shows that person
  alone. The link asks again for the audiences of the person's own consent: after a
  refused grant, with `audience` asked or a `person` that is no address, those the lapsed
  consent bound, if any; after a refused person assertion, those their live consent binds,
  if any. Otherwise it asks for `audience`, if one was asked. When those audiences make the
  link longer than a sign-in carries, the server sends none: after a refused grant the link
  then asks for `audience` alone, or `consentLink` is empty when none was asked; after a
  refused person assertion `consentLink` is empty. `audience` binds the token to one of the
  audiences the consent names, needed when it names several; a group consent binds none.
  One call per person runs at a time, so concurrent turns share one exchange.
- `consentLink({ person, audiences, clientState })` resolves a consent link for `person`;
  `audiences` (`group:<id>`, `everyone`, `public`) binds every token of the consent to one
  of them
  ([a consent bound to audiences](../guides/tokens-and-grants.md#a-consent-bound-to-audiences)).
- `redeem({ code, person, audience })` turns the `code` the approval sent the return URL
  into the person's grant.

A server a release behind signs no audience and binds no token: `consentLink` with
`audiences`, and `tokenFor` or `redeem` whose token is not bound to the `audience` asked,
reject with `NotAppliedError` and cache no token.

`returnUrl` defaults to `LOOM_DELEGATION_RETURN_URL`, one of the bot's registered redirect
URIs. Grants and PKCE verifiers live in a `GrantStore` (`get`, `put` and `drop` by key, each
sync or async), by default a `MemoryGrantStore` in the process, which logs a warning on its
first link: a bot on several replicas, or one that restarts, passes a shared one.
`JSON.stringify` of a `DelegatedToken` shows neither the token nor the link. The
[headless bots guide](../guides/headless-bots.md#reading-as-the-person-who-asks) shows the
loop a bot runs each turn.

## Publications

`bot.publication(publicationId, { namespace, markerUri, retry })` writes a set of
documents, or other writes, that readers see whole or not at all: the parts first, then
one marker document that lists them. It works as the Python SDK's helper does, and the
[Python SDK reference](python-sdk.md#publications) has the rules: the id, the keys, the
manifest, retries and the 24-hour replay window.

```ts
const pub = bot.publication("handbook-v3");
await pub.add("handbook/intro", introText, { title: "Introduction" });
await pub.add("handbook/setup", setupText);
await pub.write("memory.set", { memory_key: "handbook/version", value: "v3" }, { part: "version" });
await pub.complete();

const published = await bot.publication("handbook-v3").read(); // a PublicationSet, or null
const reply = await bot.call("knowledge.search", { query: "install" });
const hits = await bot.publishedOnly(reply.results);
```

- `pub.add(sourceUri, content, { part, title, tags, metadata, ...fields })` and
  `pub.write(op, body, { part })` resolve to a `PartResult` (`part`, `op`, `sha256`,
  `sourceUri`, `docId`, `revision`, `replayed`). Each part is sent with the
  `Idempotency-Key` `pub:<id>:<32 hex>`, so sending it again is stored once. Two parts
  cannot write one address, and no part writes the marker's address.
- `pub.complete()` writes the marker and resolves to a `PublicationSet`. There is no
  block form: call `complete()` once every part resolved. It rejects with a
  `LoomError` of category `input` with no part written or a write in flight, and with
  `PublicationError` (`part`, `outcome`) when a part's last write failed or a
  document part was held as a draft or refused. Only a `failed` part is written
  again: a `draft` or `conflict` answer replays for 24 hours, so that set takes a
  new id.
- `pub.read()` resolves to the set, or `null` unless the marker exists and every
  document part is live at its manifest revision; it fetches each document part's
  whole text to compare revisions. `bot.publishedOnly(hits, { namespace })`
  drops each hit tagged `publication:<id>` whose set has no marker or whose revision is
  not the manifest's.
- `CallResult.replayed` is true when the server answered from its replay of an
  earlier send of the key.

The keys and digests are computed with Web Crypto (`globalThis.crypto.subtle`), and
the two SDKs compute the same keys (`sdk/testdata/publication_vectors.json`).

## Pagination

`paginate(fetchPage)` walks a cursor-paginated op until `next_cursor` stops;
`collect(gen, limit)` gathers the items:

```ts
import { collect, paginate } from "@clickhouse/loom";

const recentAudit = await collect(
  paginate((cursor) => loom.audit.list({ org, namespace, cursor })),
  50,
);
```

`auditReads(client, input)` walks `audit.reads` the same way, following each page's
`next.arguments` until a page answers no `next`; `auditReadsPage` reads one page. It sends no
namespace unless the input names one, so it reads every namespace the caller administers
([read receipts](../features/observability/audit.md#read-receipts)):

```ts
import { auditReads, collect } from "@clickhouse/loom";

const receipts = await collect(auditReads(loom, { org, person: "ana@example.com" }), 200);
```

## AI SDK adapter

`loomTools(agent, scope)` from `@clickhouse/loom/integrations/ai-sdk` returns `AgentTools`
as an AI SDK `ToolSet`, built with `tool()` and `jsonSchema()` from `ai`, an optional peer
dependency (`ai` 7.x). `loomTools(agent, {}, { tools })` serves a loaded `ToolsetTools`
in their place, and throws beside a scope, `only`, `maxResultChars` or `codeNamespace`.
See
[Frameworks](../features/integrations/frameworks.md#ai-sdk).

## LangChain.js adapter

`LoomKnowledgeRetriever` and `LoomMemoryRetriever` from
`@clickhouse/loom/integrations/langchain` extend `BaseRetriever` from
`@langchain/core`, an optional peer dependency: install it next to the SDK. They
search `knowledge.search` and `memory.search` and return one `Document` per chunk
or memory. See [Frameworks](../features/integrations/frameworks.md#langchain).

## LangGraph.js adapter

`LoomStore(agent, { tags?, searchTopKCap?, capture? })` from
`@clickhouse/loom/integrations/langgraph` extends `BaseStore` from
`@langchain/langgraph-checkpoint`, an optional peer dependency (1.2.3 or later in the 1.x
line). Pass it to `compile({ store })`. Namespaces and keys become the same memory keys
and tags as the Python store, so both SDKs read each other's items. A compiled graph's
store wrapper drops `index` and `ttl`, so graph puts are semantic with no TTL; a direct
`batch()` put keeps both. `listNamespaces` works on the store but not from graph nodes.
Writes need a nonempty namespace, and a ranked search asks for at most `searchTopKCap`
(default 50, 1 to 500) candidates. See
[Frameworks](../features/integrations/frameworks.md#langgraph).

## Mastra adapter

`loomTools(agent, scope)` from `@clickhouse/loom/integrations/mastra` returns `AgentTools`
as Mastra tools keyed by name, built with `createTool` from `@mastra/core`, an optional peer
dependency (`@mastra/core` 1.83.x or 1.91.x, whose dependencies need Node 22.22 or later).
`loomTools(agent, {}, { tools })` serves a loaded `ToolsetTools` in their place, and
throws beside a scope or the verbs' options.
`LoomMemoryStorage(agent, { resourceId, storeId? })` from the same entry point implements
the native `MemoryStorage` domain. Bind one canonical end-user resource to each instance;
it becomes the actual Loom `user_id` for threads, messages and resource working memory.
Combine it with `MastraCompositeStore({ id, domains: { memory: storage } })` and
a `Memory` from `@mastra/memory@1.41.2` with semantic recall and observational memory disabled.
`storeId` defaults to `default` and separates applications under one Loom agent and user.
Lists scan all matching scoped rows; partial updates use hash preconditions. First
resource updates require server support for `memory.set.if_match_sha256="absent"`;
older servers safely refuse creation. Deletes use exact observed versions and reject
concurrent rewrites. The adapter provides no transaction, resource reassignment,
cloning, run fencing or atomic working-memory merge. See
[Frameworks](../features/integrations/frameworks.md#mastra).

## OpenAI Agents SDK adapter

`loomTools(agent, scope)` from `@clickhouse/loom/integrations/openai-agents` returns
`AgentTools` as function tools built with `tool()` from `@openai/agents`, an optional peer
dependency. `loomTools(agent, {}, { tools })` serves a loaded `ToolsetTools` in their
place, and throws beside a scope or the verbs' options. See [Frameworks](../features/integrations/frameworks.md#openai-agents-sdk).

## Strands adapter

`LoomMemoryStore` from `@clickhouse/loom/integrations/strands` implements the
Strands Agents memory-store shape structurally (no dependency on the Strands
package). A write is one `memory.set` keyed `strands/<sha256 prefix>` of the
content, so re-adding a fact is idempotent and both SDKs write the same key; a
search returns nothing when Loom abstains, and leaves out memories below the
floor, unless `honourAbstain: false`. See
[Frameworks](../features/integrations/frameworks.md).

## Errors

Every failure is a `LoomError` with `status`, `code` (the server's `detail.code`), `reason`
(its `detail.reason`, `""` when it names none),
`message`, `requestId`, `detail` and `op`, plus `category` (an `ErrorCategory`) and
`retryable` from the server's `detail`
([the error envelope](./errors.md#the-error-envelope-over-http)); an assistant error's
`detail` carries `reason`, `next_step` and `outcome`
([failures and next steps](../architecture/assistant.md#failures-and-next-steps)). For an
error whose body has no `category` or `retryable`, or one the SDK raised itself, the SDK's
own class answers (`detail` stays what the server sent):

- an op request whose connection the server never saw (code `NETWORK`) is `dependency`
  and retryable. The fetch must name a connect error: `ECONNREFUSED`, `ENOTFOUND`, `EAI_AGAIN`,
  `EHOSTUNREACH`, `ENETUNREACH`, `UND_ERR_CONNECT_TIMEOUT`, or `ETIMEDOUT` while
  connecting. The SDK reads the code on the error, its causes and each error of an
  `AggregateError`, which is where Node's fetch and node-fetch put it. Any other op request
  with no response has the same code and is resent as a timeout is (`retryTimeouts`): a
  socket dropped after the request went out, a browser's bare `TypeError`, and fetch
  errors of runtimes that name no such code (Bun, Deno, Workers);
- a call that may have run (no response other than a failed connection, a response that
  was cut off, or a `TimeoutError` for a call that got no answer in time) is `dependency`
  and retryable only on an idempotent op;
- a 2xx whose body is not JSON (`INVALID_RESPONSE`) is `internal`;
- a 2xx answer that did not apply a field the call sent (`NotAppliedError`) is
  `dependency`, retryable only when the call stored nothing: another replica may know the
  field, but a write was already made without it. The fields checked are the op's
  `appliedFields`. For an op whose `appliedFields` names `audience`, an answer that does
  not echo the audience the request sent, in the body or in an `X-Loom-Audience` header of
  the transport's `headers` option, is not applied either;
- a `baseUrl` that is not an http(s) URL, or that holds a `user:password@`, a query, a
  fragment or an `@` in its path (written `%40`), is refused when the transport is built,
  with an `input` `LoomError`, not retryable, whose message holds no part of it;
- an op's answer with a redirect status (301, 302, 303, 307 or 308) is an `input`
  `LoomError`, not retryable, whose `status` is that status and whose `message` is one
  fixed sentence, whatever its `Location` header and its body hold: its `code` is empty
  and its `detail` holds that sentence alone. The client follows no redirect and sends
  the request once: give `baseUrl` the address the server redirects to. A sign-in
  request answered a redirect is not followed either: `login()`, the renewal of a stored
  session and `whoami()` raise that sign-in's `LoomError`, `input` and not retryable, with
  the same sentence about the redirect, and a bot login raises an `AuthError` that says
  the server answered one. A client bound to a session protection store withholds a
  redirect whose body is empty or no JSON object and raises
  `SessionProtectionUnavailable`. In a browser a client with no store bound is handed a
  redirect with no status, and the error's `status` is then 0;
- an `apiKey` (or `LOOM_API_KEY`) that holds a character outside printable ASCII once its
  ends are trimmed, such as a line break inside it, is refused the same way when the
  transport is built. A token that holds one, from a `tokenProvider`, a bot
  (`MachineLogin`), a stored login or the first line of `~/.loom/token`, raises an
  `AuthError`, not retryable, that names the provider, before the request is built; so
  does a value a `tokenProvider` hands that is not a string. `whoami()` raises the same
  `AuthError` for any credential it asks with that holds one, and sends a stored value that is not
  a string as its text; a bot's request to its CI runner raises an `AuthError`, not
  retryable, that names `ACTIONS_ID_TOKEN_REQUEST_TOKEN` when that variable holds one.
  Each is raised before its request is built, and a blank variable counts as not
  set. A token and the runner's request token are sent with their ends trimmed, and a
  provider that hands no value sends no `Authorization` header. No message holds any
  part of the value. A key's or a token's ends lose what `String.prototype.trim`
  removes. The Python client strips with `str.strip`, whose set differs: U+FEFF at an
  end is removed here and kept there, and U+001C to U+001F and U+0085 are kept here and
  removed there, so a key or a token with one of them at an end is sent by one client
  and refused by the other;
- a request one of whose other headers the runtime's `Headers` refuses is not sent and
  raises an `input` `LoomError`, not retryable, that names the option to fix
  (`onBehalfOf`, `idempotencyKey`, `namespace`, else the `headers` option) and holds no
  header name a caller wrote and no header value. A request with a header of the
  `headers` option, the transport's or `Transport.stream`'s, whose name the runtime
  keeps for itself, in any letter case (`Connection`, `Content-Length`, `Expect`,
  `Host`, `Keep-Alive`, `Proxy-Connection`, `TE`, `Transfer-Encoding` or `Upgrade`), is
  refused the same way, before a token provider is asked for its token and before
  `fetch` is called, and nothing is resent;
- a `headers` option that is not an object of header names and values (an array of
  pairs, a `Headers` object, a `Map`, another iterable, or a value that is not an
  object) is refused when the transport is built, with an `input` `LoomError`, not
  retryable, whose message holds no part of the option. `Transport.stream` refuses
  such a `headers` the same way, before it asks for a token and before it sends. A
  `headers` that is left out, `undefined` or `null` is no headers, and an object is
  read by its own properties;
- an error raised before sending is `dependency` and retryable when a service the SDK
  needed first was down (an identity provider, a secret store), `auth` when the caller is
  not signed in, else `input`. A sign-in the server or identity provider could not
  answer is retryable, `capacity` on a 429 and `dependency` otherwise (away, or a refused
  or cut-off connection), and the transport asks for the token again under
  `retryConnectionErrors`;
- a `TimeoutError` from waiting on an ingest (`waitForIngest`) is `capacity` and retryable,
  since waiting again is safe; one for a token that did not arrive is `dependency` and
  retryable, since the call was never sent;
- a call the caller aborted is `input` and not retryable: the caller's choice, after which
  the call may have run;
- a code the SDK never retries is `configuration` (a 503 an operator must fix, as the
  [errors reference](./errors.md) classes it), `internal` (`MODEL_CALL_UNATTRIBUTED`) or
  `dependency` (`PUBLICATION_PENDING`: the write is committed and its rows follow;
  `RETRY_BUDGET_EXHAUSTED`: the server's retries to a model provider are past their share,
  and a resend adds to that load), not retryable;
- a push turn that cannot go on (`PushError`, `PushNotDue` or `PushTurnExpired`, from
  [`PushSession`](../guides/document-worker-as-a-service.md#documents-an-owners-service-pushes))
  has the class the server gave the `put_batch` entry that failed, its `category` and
  `retryable`. With none, from a server that does not send them, as during a rolling
  upgrade, or for an error the session raised itself, an error that carries a wait
  (`retryAfterS` above 0) is `dependency` and retryable: run the session again after it.
  With no wait, `EMPTY_LISTING` (the session named no document) and `PUSH_TURN_EXPIRED`
  (the session has to be split) are `input`, `PUSH_NOT_DUE` (the source waits for a
  person) is `configuration`, and `CLAIM_LOST` and `PUSH_FAILED` are `dependency` and
  retryable: a session run again finds the answered documents stored. An entry the server
  failed with `CLAIM_LOST` reads the same, whatever class it carries. Any other code is
  not retryable, and has the category the item above gives it, or `internal`;
- a 5xx on an op that is not idempotent is not retryable, since the call may have written,
  unless its code proves the handler never ran (`AUTH_UNAVAILABLE`). This is stricter than
  the server, which also keeps a refusal it makes before dispatch retryable
  (`CONFIG_DRIFT`, `MODEL_CHANGE_IN_PROGRESS`, an `OVERLOADED` from the auth gate): a body
  without the fields does not say where it came from;
- any other code is classed by its HTTP status alone, so one the server lists with its own
  class (the [error codes](./errors.md#error-codes) say which) can read differently there.

The subclass follows a `detail.reason` with a class of its own under its code, then the HTTP
status (`errorFromResponse`); a 429 and a 5xx keep their own classes:

| Class                  | When                                                                                                                                                                                                                    |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ValidationError`      | 400, 422                                                                                                                                                                                                                |
| `LabelRefused`         | 422 `VALIDATION_FAILED` with reason `derivation_required`, `derivation_unknown`, `derived_from_mirror` or `label_too_wide`: nothing was stored; `namespaces` names what the write read; a subclass of `ValidationError` |
| `AuthError`            | 401, 403                                                                                                                                                                                                                |
| `DelegationRequired`   | 401 `AUTH_INVALID` with reason `delegation_required`: `consentLink` is the page to show the person the call acts for, alone; no fresh token is asked and the call is not resent; a subclass of `AuthError`              |
| `NotFound`             | 404                                                                                                                                                                                                                     |
| `IdempotentConflict`   | 409 with code `IDEMPOTENT_CONFLICT`; a subclass of `PreconditionFailed`                                                                                                                                                 |
| `WrongCell`            | 409 with code `WRONG_CELL`: the org lives in another cell and nothing was written; `org` and `cell` (or `""`) name them, and the router's `GET /cells/lookup` gives the cell's host; a subclass of `PreconditionFailed` |
| `AnswerAlreadyStarted` | 409 with code `ANSWER_ALREADY_STARTED`: an answer with the request's turn key runs or completed; `reason` (`running` or `completed`) and `runId` name it; a subclass of `PreconditionFailed`                            |
| `PreconditionFailed`   | any other 409 (including `PINNED_CONFLICT`: check `code`) but `OVERRIDE_NOT_STORED` (a `LoomError`), 412                                                                                                                |
| `Locked`               | 423 (code `LOCKED`): nothing was stored; `reason`, `repo` and `repoPath` name a mirrored document's file to edit and commit, `refusedAction` a locked memory's act                                                      |
| `RateLimited`          | 429 past the pacing budget; `retryAfterS` is the server's hint                                                                                                                                                          |
| `IdempotentInProgress` | 503 with code `IDEMPOTENT_IN_PROGRESS` once the retries are spent: the first request with this `Idempotency-Key` still runs; a subclass of `BackendUnavailable` with `retryAfterS`                                      |
| `BackendUnavailable`   | 5xx after the retries, or no complete response: the message reads `<op>: cannot reach <baseUrl>: …` (or `no response from <baseUrl>: …`, or `response from <baseUrl> cut off: …`) and `code` is `NETWORK_ERROR_CODE`    |
| `TimeoutError`         | the per-call timeout elapsed                                                                                                                                                                                            |
| `LoomError`            | any other status; a 2xx body that is not JSON has code `INVALID_RESPONSE_CODE`; a call whose `signal` aborted is a plain `LoomError`                                                                                    |

Because the class follows the status, match on `e.code` to tell codes that
share one (`PRECONDITION_FAILED` from `PINNED_CONFLICT`, `OVERLOADED` from
`SCHEMA_PENDING`, `MODEL_CALL_DEFERRED` from `BACKEND_UNAVAILABLE`). A model call the
inference gateway asked to wait is a `BackendUnavailable` with code
`MODEL_CALL_DEFERRED` and no `retryAfterS`: the wait is in `detail.retry_after_s` and the
`Retry-After` header. What each code means is in the [errors reference](./errors.md).

```ts
import { NotFound, RateLimited } from "@clickhouse/loom";

try {
  await loom.memory.get({ org, namespace, agent, memory_key: "k" });
} catch (e) {
  if (e instanceof RateLimited) schedule(e.retryAfterS);
  else if (!(e instanceof NotFound)) throw e;
}
```

## Retries, pacing and logging

The transport retries connection failures with exponential backoff (3
attempts, 250 ms base), and 5xx for registry-idempotent ops; any other op only
on a 408 or a 503 `AUTH_UNAVAILABLE`, which the server answers before running
it. An answer the server classes `configuration` is never resent, since only
an operator's fix ends it. A 429 is retried after `Retry-After` (seconds or an
HTTP date, honoured up to 60 s) for up to `ratelimitMaxWaitS` per call, and
the `X-RateLimit-*` headers are read so a client at the floor waits for the
refill instead of taking a 429. A per-call timeout is retried only for
idempotent ops that are not read-only (`retryTimeouts: "idempotent"`), since
the server may still be processing it and the SDK sends its own
`Idempotency-Key` only with those. An op of kind `idempotent, no replay` in the
[operations reference](./operations.md#reading-the-table) is resent by the same
rules and runs again, since the server stores no answer of it.

| `retry` field                                | Default        | Meaning                                                                                                                        |
| -------------------------------------------- | -------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `maxAttempts`                                | 3              | total attempts including the first                                                                                             |
| `backoffMs`, `backoffMaxMs`, `backoffJitter` | 250, 5000, 0.5 | exponential backoff between attempts                                                                                           |
| `statuses`                                   | 408 + 5xx      | statuses retried (a 429 is paced, not retried; a redirect status is never retried)                                             |
| `retryConnectionErrors`                      | true           | the connection failed, so the server never saw the request                                                                     |
| `retryTimeouts`                              | `"idempotent"` | retry a timeout, a cut-off response or a socket dropped after sending: never, only for idempotent non-read-only ops, or always |
| `respectRetryAfter`, `maxRetryAfterS`        | true, 60       | honour a `Retry-After` on a retried status (a 503 `OVERLOADED` sends one)                                                      |
| `totalBackoffBudgetMs`                       | ∞              | total time one call may sleep between attempts                                                                                 |

Pass a `logger` (debug, info, warn, error; `console` by default) and a
`logLevel` (`debug`, `info`, `warn`, `error`, `off`; default from
`LOOM_LOG_LEVEL`, else `warn`). One line per completed
call is logged at info, retries at warn, the final failure at error, and the
request with redacted headers at debug: a header whose name ends in
`Authorization`, `Cookie`, `Key`, `Secret` or `Token` in any letter case,
`Idempotency-Key` excepted, is a credential header and shows at most its scheme
word and the last four characters of its value; a header whose name is not an
HTTP token (ASCII letters, digits and ``!#$%&'*+-.^_`|~``), such as a name that
holds a space, a colon or a character outside ASCII, is a credential header too;
a name is read as given, its ends not trimmed. Any other header is logged
as given. Every request carries `X-Request-Id` (a
`requestId` that is not 1 to 64 letters, digits, `.`, `_` or `-` is replaced by a
generated one before sending, with a warning that does not repeat the id),
`X-Loom-SDK` (`loom-ts/<version>`), `X-Loom-Runtime` and
`X-Loom-Retry-Count`, plus `User-Agent` outside a browser (browsers forbid
setting it) and an `Idempotency-Key` for a registry-idempotent op that is not
read-only. A call of any other op carries a key only when `idempotencyKey` is
passed.

## Versioning

The SDK's version is the product release version; the server does not gate on
it. Guard a newer op or field with `probe` or `capabilities()` rather than on a
version number. An op the server removed answers as unknown: `decision.chain` is
removed, so an older SDK's call of it throws `NotFound` against a server without it;
upgrade the SDK to a release that has `memory.chain` and call it instead. See
[Client and server versions](./http-api.md#client-and-server-versions).
Each release's changes are in its [GitHub Release](https://github.com/ClickHouse/loom/releases) notes.

## Examples and the package README

[`sdk/typescript/README.md`](../../sdk/typescript/README.md) is the package's
own guide (every `ts` block in it type-checks against `src/` in
`npm run check`). Runnable examples are in
[`sdk/typescript/examples/`](../../sdk/typescript/examples/): `agent-memory`
(probe, remember, recall, ask with citations, outcome, typed errors) and
`session-resume` (a session resumed in a new process, a parked tool result,
and Loom's tools; with `OPENAI_API_KEY` set a model calls them, without it
the script calls them itself).

## Related

- [Python SDK](./python-sdk.md).
- [HTTP API](./http-api.md) and [Operations reference](./operations.md).
- [Agent integration](../guides/agent-integration.md).
- [Code generation](../development/code-generation.md): the SDK generators.
