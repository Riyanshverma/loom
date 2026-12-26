# Python SDK reference

The Python SDK (`clickhouse-loom`, source in `sdk/python/loom/`) is an async client over the
[HTTP API](./http-api.md). It binds an identity once and calls any operation by its dotted
name. It sends an `Idempotency-Key` with every op call, except a call of a read-only op
(the server ignores the key where it keeps no replay of the call), paces on the rate-limit
headers, retries transient failures and stamps a `consumer` tag. Errors are typed and carry
the server's `code`, the HTTP `status` and the `request_id`. The op table is generated from
the server's registry, so every served op has a name and a typed shape.

## Install

Python 3.11 or later. The only runtime dependency is `httpx[http2]`.

```bash
pip install clickhouse-loom
```

The SDK's version is the server release's
([supported versions](../operations/supported-versions.md)). A release not yet on PyPI
installs from its assets
([installing from a GitHub Release](../development/release-process.md#installing-from-a-github-release)).
From the root of a clone, `pip install ./sdk/python`.

The package ships `py.typed` and passes `mypy --strict`.

## Credentials

A login the constructor gets as `auth` (`MachineLogin` or `StoredLogin`) is the only
credential, for `base_url`, else `LOOM_BASE_URL`, else localhost. Otherwise its
`profile` names a `loom login` session and its server; without either, its `base_url`
and `api_key` win, and the SDK reads `LOOM_BASE_URL`
(default `http://localhost:7777`), then `LOOM_API_KEY`, then a bot's
`LOOM_CLIENT_ID` with its key or workload token (`loom.machine`, tokens of an
hour, or the bot's shorter maximum, that it renews itself 300 seconds before they end,
or `MachineLogin(..., renew_before_s=)` seconds, at most half the token's life; with
`LOOM_DPOP=1` bound to a key the process holds, `loom.dpop`, where the server binds bot
tokens), then the session
`loom.login()` / `loom login` stored in `~/.loom/credentials` for that server
(profile `LOOM_PROFILE`, default `default`; it refreshes itself), and finally
the first line of `~/.loom/token`, the file `loom mint-token --save` writes. A
stored session is used only for the server it signed in to. A call that sent no
credential and is refused for it (401) says, in place of the server's line, where one
comes from. The `loom` commands
also read the file `LOOM_API_KEY_FILE` names and `~/.loom/config.json`
([the order](../guides/without-the-dashboard.md#sign-in)). `loom.whoami()` asks
who that credential is, in the same order, at `server=`, else `LOOM_BASE_URL`,
else the server `loom login` signed in to, else localhost, as `loom call` picks it,
which also reads `url` in `~/.loom/config.json` after a session, as `loom whoami`
does; with `profile` named, who that session is. A session is asked at its own server,
however an address the transport takes writes it. The answer names a session in `profile`, and any other
credential in `credential` (`LOOM_API_KEY`, `LOOM_CLIENT_ID` or `~/.loom/token`) with
no `profile`. A credential the server refuses, or answers that it verifies no one with
(`authenticated: false`, as for a revoked token), raises `AuthInvalid`. A refused session
names the `loom login` to run. A refused key or bot
says to replace or unset it, since a call sends it before any sign-in; a refused
`~/.loom/token` says to replace or delete it, or names the `loom login` that a call
then sends instead. Its keyword-only `on_behalf_of=` and `audience=` go as
`X-Loom-On-Behalf-Of` and `X-Loom-Audience`, as a call sends them: a value no header can
carry raises the transport's `input` error before anything is sent, and the server's
refusal of either header raises its typed error (`AuthInsufficient`, `ValidationError`),
not `AuthInvalid`. While the default profile holds a session for another server, no
message of the SDK or of its `loom` commands names a `loom login` of that profile, which
would end the session: it names the `loom whoami --profile` that asks that session and
the `loom login` that signs in beside it under another profile. `loom.login()` refuses
that profile's placeholder `<name>`.
`loom.login(org=…)` signs in at that org's [cell](../architecture/cells.md), as the router's lookup names it,
waiting out its 429s for at most `wait_s` seconds; the session is then the cell
host's, so point `base_url` (or `LOOM_BASE_URL`) at the host it prints.
Routes outside the operation registry are on `agent.account` (service
accounts, MCP client setup, the default namespace, the sharing summary) and
`agent.deployment` (health, workers, model settings, claim release); see
[use Loom without the dashboard](../guides/without-the-dashboard.md). An `api_key` or a `LOOM_API_KEY` that is empty or only whitespace counts as not given, and the next source is read. The key never appears in a
`repr` or a log line: a credential header is one whose name ends in
`Authorization`, `Cookie`, `Key`, `Secret` or `Token` in any letter case
(`X-Api-Key`, `Proxy-Authorization`, `X-Auth-Token`), `Idempotency-Key`
excepted; a header whose name is not an HTTP token (ASCII letters, digits and
``!#$%&'*+-.^_`|~``), such as a name that holds a space, a colon or a character
outside ASCII, is a credential header too; a name is read as given, its ends not
trimmed. A credential header is logged as `…` followed by the last four characters of the last
word of its value, and by none when that word is eight characters or fewer; a
name that ends in `Authorization` keeps its scheme word when it is `Bearer`,
`Basic` or `Token` in any letter case (`Bearer …1234`), and a `Basic`
credential shows no character under any credential header; a header whose name is not text, and a
credential header's value that is not text, are logged as `…` alone; any other
header is logged as given, so a credential under another name belongs at a
level above debug. A server address in the
`repr` of a client or of its transport,
an error message, the lines `loom.login()` prints and the `server` of
`loom.whoami()` is written without any `user:password@`, query or fragment.
`loom.login()` takes the server's address alone, an `@` in its path written
`%40`, and refuses any other before it sends a request: the refusal names the
address to give where it can tell one, and otherwise says how to write the
address. A bot login (`loom.machine.MachineLogin`) is refused when it is built
for a server address the transport refuses, with the transport's `input`
`LoomError` under the subject `MachineLogin: server`;
`loom.credentials.org_server()` builds no sign-in client for such an address and
raises the same error under the subject `server`, and so does `loom.login()` for
an address that passes its own refusal and is no http(s) URL with a host. A
session stored under an address the transport refuses
is sent nothing: reading its token, renewing it, `loom.whoami()`, a call
through it, `Agent(profile=...)` and a `loom` command that takes it raise an
`AuthInvalid` that names the `loom login` to run, and `loom.logout()` forgets it
here, asks the server nothing and returns `False`.

## Quick example

```python
import asyncio

from loom import Agent


async def main() -> None:
    async with Agent("acme", "support", "assistant", consumer="support-bot") as bot:
        await bot.memory.set(  # waits until a search finds the new key
            "deploy_window",
            "Deploys run Tue and Thu only; never Friday.",
            wait_for_verdict=True,
        )
        hits = await bot.memory.search("when can we deploy?", top_k=5)
        for hit in hits:
            print(hit.memory_key, hit.similarity, hit.content_excerpt)
        if hits.abstain:
            print("nothing strong enough to answer from")
        answer = await bot.memory.ask("When is the deploy window?")


asyncio.run(main())
```

`memory.search` returns a `MemorySearchResult`: a list of `MemorySearchHit`
plus the response envelope (`abstain`, `abstain_code`, `abstain_reason`,
`retrieval_risk`, `reinforcement`, `pending_extraction`, `degraded`, `next`,
`namespaces_searched`, `namespaces_skipped`, `next_page`). `namespaces_skipped` names the
caller's namespaces the search did not read (address one by name to search it), and
`next_page` holds the handle a search sent with `paging=True` asked for: send it back as
`page=` for the next slice. Under
`namespace_scope="taken_up"` the hits of the taken-up namespaces are in the result's
`taken_up_results`, apart from the list, each with its `namespace` and `author`. The
caller's own [private notes](../architecture/security.md#private-notes) about the namespace
are in `private_results` in the same way. With the
stock stack's fake providers this runs end to end; `memory.ask` synthesizes an answer only
with a real LLM provider configured.

Where an `agent.memory` method returns the op's answer as a dict, the dict is typed with
the op's output `TypedDict` from `loom.ops`: `memory.get` returns `MemoryGetOutput`, or
None for a missing key; `memory.list` returns `MemoryListOutput`; and `memory.set`
returns `MemorySetResult`, which is `MemorySetOutput` plus `coalesced`. A type checker
then refuses a key the op never sends, and reading `got["value"]` works as before.

## Construction

```python
Agent(org="", namespace="", agent=None, *, base_url=None, api_key=None, timeout_s=None,
      pacing=True, coalesce_sets=True, ratelimit_max_wait_s=None, auto_run=None,
      retry=None, consumer="", mentor_brief=None, profile=None, session_protection=None,
      declare_session_protection=False, auth=None, audience=None, membership_cache_s=600,
      require_write_labels=False)
```

| Argument                    | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| --------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `org`, `namespace`, `agent` | The identity stamped on every call; see [Identity defaults](#identity-defaults) for what may be left empty. `user_id`, `session_id` and `run_id` are per call (the wire's `"-"` when omitted).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `timeout_s`                 | Per-attempt timeout. Unset, it is 60 s, and an op the server declares a longer client timeout for (`OpSpec.client_timeout_s` in `loom.ops`) waits that long for its answer: 300 s for `memory.redact`, `erasure.request`, `collection.delete`, `knowledge.move`, `knowledge.restore`, `knowledge.source.worker_preview` and `erasure.export`. A set `timeout_s` applies to every op, these included, except in a method that sets its own (`agent.tasks.pull`, `agent.tasks.stream`, `agent.tasks.updates`, `agent.mentor`, `agent.guide`); a per-call `timeout_s` changes one call alone.                                                                                                                                                                                                    |
| `profile`                   | The `loom login` session to use, on the server it signed in to; not combined with `api_key` or another `base_url` ([Credentials](#credentials)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `auth`                      | A login object, `MachineLogin` (`loom.machine`) or `StoredLogin` (`loom.credentials`), that is the credential: it sends and renews its own token, and no `api_key`, `LOOM_API_KEY`, bot, session or token file is read. Its server must be the `base_url` (else `LOOM_BASE_URL`, else localhost); a login for another server, or `auth` with `api_key` or `profile`, raises `ValueError` before any request.                                                                                                                                                                                                                                                                                                                                                                                  |
| `consumer`                  | The product this process speaks for; stamped on every body that does not name its own and stored on the ledgers. `""` stamps nothing.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `audience`                  | Who will read every answer: `group:<id>`, `everyone`, `public` or `user:<person>`, sent as `X-Loom-Audience` on every op call, the download and the assistant's chat (`LOOM_AUDIENCE` when `None`; `""` sends none). A content read then serves only what both the caller and the audience may read, and an answer that does not echo the audience raises `NotAppliedError`: it was served for the caller alone ([reading for an audience](../guides/audience-scoped-retrieval.md#clients-that-carry-the-audience)). An op that answers no content ignores it, and the routes outside the op registry that answer no content (accounts, admin routes, the evidence pack, uploads) refuse it, while `/v1/health` answers a request that carries it as an anonymous one, so none is sent there. |
| `membership_cache_s`        | How long `agent.audience.check_members` keeps an answer for the same group and set of members, 0 to 600 seconds; a refused or failed check is never kept ([choosing an audience](../guides/audience-scoped-retrieval.md#choosing-an-audience)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `pacing`                    | Read `X-RateLimit-*`, sleep a refill tick when the budget is at the floor, and wait out a 429 after `Retry-After` (each sleep capped at 5 s) for up to `ratelimit_max_wait_s` (15 s by default) per call. `False` raises `RateLimited` at once.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `retry`                     | A `RetryPolicy` (or a dict of its fields); see [Retries](#retries-and-logging).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `coalesce_sets`             | From the third `memory.set` inside one 200 ms window, gather sets with the same identity into one `memory.bulk_set`. A coalesced result carries `coalesced: true` and no `memory_id` / `content_sha256`; a set with `if_match_sha256` or an expiry policy is never coalesced, nor a set of a client built with `require_write_labels`. `memory.flush_sets()` sends a batch now; `close()` flushes.                                                                                                                                                                                                                                                                                                                                                                                            |
| `auto_run`                  | Bind an ambient run to the Agent's lifetime (or `LOOM_AUTO_RUN=1`): writes carry its `run_id`, and every call made once the run is open is labelled with `X-Loom-Run-Id`. Off by default, because a write under a run is scoped to it: a restatement of another scope's row is stored as a duplicate, not merged.                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `mentor_brief`              | Fetch `mentor.brief` in the background on the first call (or `LOOM_MENTOR_BRIEF=on`); `await bot.mentor()` does it explicitly.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `require_write_labels`      | Send `memory.set`, `memory.pin`, `knowledge.upsert`, the working-memory writes and the bulk writes `memory.bulk_set`, `memory.import` and `knowledge.bulk_add` (`loom.ops.STORES_CONTENT`) only once `ops.capabilities` reads `write_labels: enforced`, every replica then storing a write under the label of what it was derived from. Until then such a call raises `NotAppliedError` (`fields` `("write_labels",)`, `stored` False) and sends nothing. `enforced` is kept for the client's life and `pending` for 30 s. Every other write of content (`knowledge.add`, `memory.update`, `memory.update_by_id`) computes no label and is sent and stored unlabelled whatever the option. `Transport`, `Agent`, `Datapack` and `SyncAgent` take the option.                                  |

### Session protection

`session_protection` accepts an application-owned `SessionProtection` from
`loom.session_protection`. Share the same capsule across clients, servers and tokens
that serve one logical conversation. Create it explicitly for an independent family
before receiving content; reopen its saved pointer on restore. Missing, damaged or
inaccessible state suppresses automatic capture. The capsule stores control state,
not conversation text, and requires private POSIX files. Native Windows refuses until
a durable ACL-backed adapter is available.

JSON responses are observed before typed conversion, error handling or retry. Bound
SSE responses retain every opening producer and observe each complete frame before
releasing its original bytes, including through raw buffered requests. Pending frames
are limited to 4 MiB; malformed or interrupted observations protect the family and
withhold unconfirmed bytes. A body or frame that is not UTF-8, a body that starts with
a byte order mark and one whose arrays and objects nest more than 512 deep are
malformed. The depth is counted in the decoded answer, where a key written twice holds
its last value. An escape for half of a surrogate pair is read as that half, and a
number of any length is read: an integer past the interpreter's digit limit is returned
as a float infinity. Bound assistant streams request identity encoding and refuse
compressed responses before output. Unbound streams keep their existing behavior.

A marked response durably protects every known family before returning. A failed durable mark
withholds the response. `with family.automatic():` classifies an application's callback;
the final request hook checks protection after authentication and on every replay.
Explicit actions outside automatic callbacks remain available after protection and still
observe responses. The serving build, other consumers, launchers and framework callbacks
require their separate qualification before mirrored reads are enabled.

`declare_session_protection=True` sends `X-Loom-Session-Protection: v1` with every
request of the client: operation calls, raw requests, uploads and streams. The
declaration is the promise that text of a private source reaches nothing the client
sends later on its own, and the capsule is what keeps it: the option without
`session_protection` raises a `LoomError` of category `input` when the client is built
(`Transport: declare_session_protection needs a session_protection capsule`). A capsule
without the option sends no declaration. A declared client observes, marks and
suppresses as any client with a capsule does. `Transport`, `Agent`, `Datapack` and
`SyncAgent` take the option.

A deployment with mirrored sources on answers a client that sends no declaration with
409 `SESSION_PROTECTION_REQUIRED` (`PreconditionFailed`) on a session-content operation
such as `memory.set`, and with `status: "denied"` on `knowledge.source.live` and the
`knowledge.source.worker_*` operations.

The SDK's `loom` commands that call the server (`loom call`, `loom token`,
`loom skill` and the rest) declare when standard output is a terminal and the command
does not run as a workload agent (`LOOM_CLIENT_ID` with a workload token). The command
holds its capsule in a private temporary directory and removes it when it ends. A host
that sets `LOOM_SESSION_PROTECTION` decides instead: `v1` declares, with output piped
too, and any other non-empty value does not. A machine that cannot keep a capsule sends
no declaration. `loom call --list` sends no declaration, because it reads the public
operation list. A command that did not declare and is refused for it says so on standard
error. A command that declares withholds an answer it cannot check (a body that is not a
JSON object, such as a proxy's error page): it ends with
`Session protection state could not be confirmed` and exit code 1, and does not retry.
`loom call <op> --help` prints the installed SDK's fields for the op instead, with that
reason on standard error, and exits 0.

`Session.resume()` and `history()` are automatic reads. The first marked recall can
return after durable observation; a marked pack skips the optional history request.
Subsequent automatic reads and writes stop. `append()` and `flush()` retain their
producer families across buffering and carry-over, discard protected text rather than
retrying it, and stop a multi-turn append after a response marks the family. Explicit
`offload()`, `fetch()` and `note()` remain available and observe replies for the retained
families. Deferred coalesced writes keep their producer's automatic status and run context,
including when another caller flushes them.

### Identity defaults

`org` may be left empty: a `code.*` or `tracker.*` op then runs in its plane's org, and
any other op in the token's org, or, on a single-user server with no token, the install's.
The server fills an empty `namespace` in only for a single-user server and a call with no
token, on the everyday memory and search ops ([which ops](http-api.md#request)); a
`code.*` or `tracker.*` op whose namespace is optional takes its plane's. An empty
`namespace` is left out of the body: any other server, or any other op, that requires one
answers `VALIDATION_FAILED` naming it rather than reading `""` as a namespace, and an op
where it is optional runs without it. The SDK sends any credential it finds
([Credentials](#credentials)): `api_key=`, `LOOM_API_KEY`, a bot's `LOOM_CLIENT_ID`, a
`loom login` session for that server, or `~/.loom/token`; a call with one gets no
namespace filled in. An op not on [that list](http-api.md#request) that requires a
namespace needs it named, and so does any SDK feature that calls one: `auto_run`,
`run_scope()`, `session()` and `mentor()`, the context and working-memory tools in
`bot.tools()`, and the LangGraph store's `search()` (its `memory.bulk_get`), among others
(an ambient run that cannot begin is skipped). The SDK refuses `knowledge.upload` and
`knowledge.download` without both org and namespace. An `agent` not given is
`sdk-python:<script>`.

An `agent` of `""`, `"-"` or `"*"` is replaced with `sdk-python:<script>` and a
warning: an anonymous agent is indistinguishable from every other anonymous
caller to the ledger, the mentor and the cost views.

`Datapack(org, namespace, **options)` takes every `Agent` option as a default,
and `.agent(name, **overrides)` spawns an `Agent`; each spawned agent has its
own connection pool. `SyncAgent` takes the same arguments plus
`call_timeout_s` and exposes every method as a blocking call. It runs one event
loop on a background thread, is thread-safe, and should be constructed once per
process.

## Calling operations

- **Group clients.** The `Agent` exposes one client module per op group:
  `memory`, `working_memory`, `knowledge`, `conversations`, `profile`,
  `context`, `facts`, `learnings`, `conflicts`, `blacklist`, `grants`,
  `erasure`, `cost`, `audit`, `namespaces`, `procedure`, `run`, `tasks`,
  `policy`, `decision`, `calibration`, `briefs`, `code`, `tracker`, `instance`, `live`.
  Methods map to ops with Python argument names. `memory.search` and `knowledge.search`
  also accept `**extra`, so a field newer than the SDK still rides the body.
  `knowledge.search` returns the hits; `knowledge.search_page` returns a `SearchPage`
  with `next_cursor`, `live`, `coverage`, `vector_methods`, `lexical_methods`, `degraded`
  and `raw`, the answer as the server sent it. A group client takes the fields its
  signature names, and `agent.client.<group>.<method>(body)` takes every field of its op.
  `context.pack(query, reviewed_only=True)` builds the pack from the memory rows a person
  other than their writer verified; the last line of its `rendered` and its `section_meta`
  name the sections left out
  ([a pack of reviewed rows only](../features/unified-search.md#a-pack-of-reviewed-rows-only)).
  It raises `LoomError` when the server did not apply the filter.
  `context.pack`, `memory.list`, `memory.bulk_get` and `briefs.get` take
  `include_per_item`, which asks for the per-item content these reads leave out unless
  asked ([which reads serve per-item
  content](../architecture/access-lists.md#which-reads-serve-per-item-content)).
- **Any op by name.** `await bot.call("memory.move", {"from_key": "a", "to_key": "b"})`
  fills the identity (`user_id=`, `session_id=`, `run_id=` override it per
  call; a read whose `agent` defaults to every agent's rows, such as
  `memory.search`, gets `"*"` unless `agent_id=` names one), sends the
  `idempotency_key=` you pass, else a fresh `Idempotency-Key` unless the op is read-only
  (the server ignores a key where it keeps no replay of the call), and returns the response
  dict. This is the path for an op or a field the group clients do not cover. An op name
  is two or more parts joined by a dot, each an ASCII
  letter followed by ASCII letters, digits and underscores. Any other value raises
  `ValueError` and nothing is sent; the message repeats the value only when it is 1 to 64
  characters of printable ASCII. A route of the server that is no op goes through
  `bot.transport.request(method, path)`, where `path` is the whole path, such as
  `/v1/example/route`, and the body goes as given in `json=`. `headers=` adds request
  headers, such as `X-Loom-On-Behalf-Of`, none of which replaces a header the SDK sets,
  and `request_id=` is the id sent as `X-Request-Id`. A path that does not start
  with one `/` raises `ValueError` and nothing is sent, from the transport's `request`,
  `stream`, `post` and `post_with_meta` alike.
- **Response metadata.** `call_with_meta(...)` returns a `CallResult` with
  `data`, `status`, `request_id` (finds the call in the server's ledger),
  `schema_version`, `server_timing_ms`, `rate_limit`, `attempts`, `hint`
  (the server's `X-Loom-Hint`) and `hint_code` (`X-Loom-Hint-Code`).
- **What the deployment serves.**
  `await bot.probe(ops=[...], fields={op: [field, ...]})` compares your needs
  with `ops.capabilities` and returns `ok`, `missing_ops`, `missing_fields` and
  `unknown_to_sdk` (ops the server serves that this SDK version does not know).
  `await bot.capabilities()` pairs the catalogue with the token's own claims
  (decoded, not verified) and is cached 60 s: `caps.can_call(op)` is `True`,
  `False`, or `None` when the SDK cannot tell; `caps.callable()` lists every
  served op the token may call; `await bot.can_call(op)` answers for the
  Agent's namespace.
- **Another time.** `memory.get`, `memory.get_by_id`, `memory.bulk_get` and
  `memory.list` take `known_as_of=` (record time), `as_of=` (world time) and
  `stated_dates_only=`; `memory.get` also takes `version=`, and `memory.list` pages by
  `cursor=`. With a time field `get` and `get_by_id`
  return the whole answer, never `None`: read `verdict` and `coverage`
  ([past-time reads](../features/memory/past-time-reads.md)):

  ```python
  from datetime import datetime, timedelta, timezone

  moment = datetime.now(timezone.utc) - timedelta(days=1)
  answer = await bot.memory.get("deploy_window", known_as_of=moment)
  print(answer["verdict"], answer["coverage"]["summary"])
  ```

  An answer to such a
  request whose `coverage` has no `clock` raises `PastTimeNotAnswered` (`.fields` names
  the time fields sent): the server that answered did not read the time field and
  served today's state, as an older build does during a rolling upgrade. The error
  is retryable; `Agent.call` and `Transport.post` raise it too. `knowledge.get` takes
  `known_as_of=` or `revision=` and then returns the whole answer, never `None`
  ([reading a document at a past time](../features/knowledge.md#reading-a-document-at-a-past-time)).
  `knowledge.get`, `knowledge.get_many` and `knowledge.get_pages` take `fresh=True`, sent
  only when set (by `get_pages` with its first page alone): each document served also
  answers `fresh` (its state at its source now, never stored) or `fresh_unavailable`, and
  an answer from a server that did not apply it raises `NotAppliedError`
  ([reading a document from its source now](../features/knowledge.md#reading-a-document-from-its-source-now)).

- **Live operations.** `agent.live.query(calls=[...])` runs the approved operations of the
  live sources the Agent's token reads, in parallel, each call an operation's address with
  its `params`; `handle=` with `offset=`, `limit=` or `reduce=` reads a stored result
  instead. `format=` writes the rows of each call that sets none, and `deadline_ms=`,
  `handle_ttl_s=`, `max_age_s=` and `reply_chars=` are sent only when given. Exactly one
  of `calls` and `handle` is sent, else `ValueError` and nothing is sent. The request
  carries the Agent's identity as `agent.call` sends it, so the request ledger files the
  call under the Agent. The answer is the server's as it came: a refused call answers its `status`, `reason` and `rewrite`,
  and the rows and receipt digest are the ones `loom_query`, `POST /v1/live.query` and
  `loom live query` answer
  ([live queries](../features/live-queries.md#every-surface-answers-alike)).

  ```python
  answer = await bot.live.query(
      calls=[{"op": "team/events/count_by_service", "params": {"service": "api", "since": "now-1d"}}],
  )
  [call] = answer["calls"]
  print(call["status"], call.get("rows"))
  ```

- **Writing over the revision you read.** `knowledge.add`, `knowledge.upsert` and
  `knowledge.delete` take `expected_revision=`, sent only when given; a
  `knowledge.bulk_add` entry carries it as a key. A write stores only over that live
  revision and answers `outcome`: `conflict` stored nothing
  ([concurrent edits](../features/knowledge.md#concurrent-edits)). An answer that shows a
  field the call sent was not applied raises `NotAppliedError`, and `OlderReplicaError`
  for `expected_revision`: an older build stored the write without the check. `Agent.call`
  and `Transport.post` raise them too. `knowledge.ingest` and `knowledge.ingest_file` take
  `source_link=`, `source_modified_at=` and `source_class=`; `knowledge.list` takes
  `tags_none=`; `audit.list` takes `fields=`; `deployment.health(include=[...])` adds the
  blocks named.
- **Read receipts.** `audit.reads(...)` is an async iterator over `audit.reads`: it yields
  each receipt and follows each page's `next.arguments` until a page answers no `next`;
  `audit.reads_page(..., cursor=None)` returns one page. Unlike `audit.list`, it sends no
  namespace unless one is given, so it reads every namespace the caller administers, and with
  no `since` the server reads the last 24 hours
  ([read receipts](../features/observability/audit.md#read-receipts)).
- **Pages built from other documents.** `knowledge.add` and `knowledge.upsert` take
  `derived_from=`, sent only when given (`[]` ends every link); a `knowledge.bulk_add`
  entry carries it as a key, and an answer without `sources_linked` raises
  `NotAppliedError`. A `SearchHit` carries the page's changed sources in
  `derived_from_changes` ([built from](../features/living-documents.md#built-from)).
- **Proposals and review.** `memory.set` and `memory.pin` take `proposed=True` and
  `citations=[...]`: a citation's `ref` takes a knowledge hit's `source_uri` as `key` and
  its revision as `version`, read from `hit.revision` or from `knowledge.get`
  ([citing a document on a proposal](../features/memory/writing.md#citing-a-document-on-a-proposal)).
  `conflicts.resolve` takes `"confirm"` and, for it and for an allow of two definitions,
  `peer_id=`, `reason=`, `approved_sha256=` and `peer_approved_sha256=`.
  `namespaces.register` takes `review_policy=`, `curator_mode=`, `reminder_inbox=`,
  `proposal_policy=`, `user_corrections=`, `link_suggestions=` and `coverage_sweep=`.
- **Undecided and one-off memories.** `memory.set` and `memory.pin` take `stage=` (a pin
  refuses `"undecided"`) and `only_for=` (`"session"` or `"branch"`), each sent only when
  given; an answer that shows one was not applied raises `NotAppliedError`
  ([undecided, or only for this session or branch](../features/memory/writing.md#undecided-or-only-for-this-session-or-branch)).
- **Agent drafts.** `namespaces.register` takes `document_review=` (`"agent_drafts"` or
  `"off"`), and `knowledge.get` takes `draft="mine"` and `draft_id=`, each sent only when
  given: the answer's `draft` holds the draft with its text, and a deleted document's
  draft comes in an answer with `found: False`
  ([reading drafts](../features/living-documents.md#reading-drafts)). An answer that
  shows one of the three was not applied raises `NotAppliedError`.
- **Links.** `knowledge.get` takes `links={...}` (`relations`, `direction`, `authority`,
  `depth`, `limit`, `as_of`, `cursor`): the answer's `graph` holds the items a walk of
  `depth` hops reaches from the document and the links between them, as they stood at
  `as_of` when given. A node with more links than the walk goes through is listed with
  `hub: True` and a `cut` whose `next` walks on from it, and a graph cut at the node cap
  or the reply budget names the `next` that serves the rest.
  `knowledge.get_many(items, links={...})` walks one graph from every item
  ([reading an item's links](../features/knowledge.md#reading-an-items-links)). An answer
  that names `links` in `ignored_args` raises `NotAppliedError`.
  `knowledge.search_page(..., expand={"links": {...}})` sends `expand` through
  `**extra`, and its `raw` holds each hit's `linked` and `linked_cut`;
  `agent.client.search.query(body)` returns them in its dict
  ([expanding hits with links](../features/knowledge.md#expanding-hits-with-links)).
  The hits `knowledge.search` returns carry neither.

### Answering for an audience

A bot that answers a conversation names who will read each reply
([choosing an audience](../guides/audience-scoped-retrieval.md#choosing-an-audience)):

| Name                                                 | Does                                                                                                                                                                                                                                                                       |
| ---------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `agent.with_audience(audience)`                      | A `with` or `async with` block whose op calls, downloads and assistant chats of this Agent carry `X-Loom-Audience`, over the `audience` option, unless a call names the header itself; an answer must echo it. Concurrent tasks keep their own blocks; the innermost wins. |
| `await agent.audience.check_members(group, persons)` | `identity.members_in` with the bot's own token for 1 to 1,000 persons: True when every person is in the group. Kept `membership_cache_s` for the exact set; raises the server's refusal (`AuthInsufficient` for a group the bot is not registered for).                    |
| `loom.choose_audience(...)`                          | The audience from `group`, `members_ok` (True, False, or None for a failed check), `open_principal` and `conversation_public`; None to answer the asker alone.                                                                                                             |
| `agent.coverage.asker_note(reply)`                   | `loom.WITHHELD_FOR_AUDIENCE` when the reply left out something the asker can read because of its audience, else None (also `loom.asker_note`).                                                                                                                             |

`SyncAgent` has the same names; its `check_members` blocks.

### Typed shapes

`loom.ops` is generated from the server's registry: `OPS` (per op: idempotency,
role, maturity, latency budget, audit, read-only, client timeout, whether
its `agent` reads every agent's rows by default), `OpName` (a
`Literal` of every op) and a `TypedDict` per input, body and output model
(`MemorySearchInput`, `MemorySearchBody`, `MemorySearchOutput`, …) with
`Required[...]` on the fields the server requires. A `…Body` type is the input
with the identity keys optional, which is what you write when `call` stamps the
identity. The SDK stays dict-in, dict-out; the types are for editors and type
checkers, and `agent.memory` methods return the output types:

```python
from loom.ops import OPS, MemorySearchBody

body: MemorySearchBody = {"query": "deploy window", "top_k": 5}
out = await bot.call("memory.search", body, user_id="u-42")
print(OPS["memory.search"].idempotent, OPS["memory.search"].role)
```

### The assistant

`agent.assistant.stream(question, history=..., namespace=..., answer_chars=..., turn_key=..., history_budget_chars=..., effort=..., citation_retry=..., require_quotes=..., request_id=..., on_behalf_of=..., extra_headers=..., progress=...)`
asks the
Loom assistant through `POST /v1/assistant/chat/completions` as the Agent's token, about
the Agent's namespace unless `namespace` names another. It yields an `AssistantText` for
each piece of the answer, then one `AssistantAnswer` (`text`, `run_id`, `model`, token
usage, and the `citations` the server checked, each an `AssistantCitation` with
`verified`, `reason` and `ref`, and for a verified one the display fields of the item it
matched, such as `title`, `link`, `date` and `snippet`
([citation fields](../architecture/assistant.md#citation-fields); empty from an older
server), the `quote` a doc, memory or live citation ends with
([quotes](../architecture/assistant.md#quotes)), and for a citation of a decision
`decision`, the server's dict
([decision citations](../architecture/assistant.md#decision-citations); None for any
other citation and from an older server); `.verified` holds the verified ones), and its
`support`
([support](../architecture/assistant.md#support): `supported`, `unsupported`, `unchecked`
or `none`; a value the SDK does not know, or none from an older server, reads as
`unchecked`), and `steps`: what it did, one `AssistantStep` (`op`, `ok`, `origin`,
`duration_ms`, `phase`, `label`, and for a SQL query the `statement` it ran) per tool call
and per step the server took itself, such as starting the text
([steps](../architecture/assistant.md#steps); a step with no `label`, as an older server
sends, is left out; keep those whose `origin` is not `host` for the calls alone), with
`steps_cut` when `steps` lists only the run's first steps, and what its searches covered:
`searched`, one entry per distinct set of filters such as
`"all sources"`, and `coverage`, the union of the coverage blocks its searches and live
requests returned, as a mapping, or None when it holds none
([what an answer searched](../architecture/assistant.md#what-an-answer-searched);
`()` and None from an older server), and `completion`, how it ran: an
`AssistantCompletion` with `cost_usd` (None when unknown, never 0 for unknown),
`cost_status`, `duration_ms`, `queue_ms`, `usage` (an `AssistantUsage`), `steps`,
`tool_calls`, `run_id`, `model`, `request_id`, `outcome`, `effort_applied` (whether a
model turn was sent with a reasoning effort, False from a server that does not send it),
`turn_key_checked` ([how an answer ran](../architecture/assistant.md#how-an-answer-ran);
None from an older server), `feedback_recorded`, whether the run takes a label (None from
a server that predates [answer feedback](../architecture/assistant.md#answer-feedback)),
and `feedback_note_chars`, the characters a label's note may hold then (0 when the run
takes none), and `history_used`, what the server did with `history` to
fit its budget: an `AssistantHistoryUsed` with `read`, `left_out` and `cut`, counted over
the messages that hold text ([caller history](../architecture/assistant.md#caller-history);
None from an older server). Each `history` item is a mapping with `role` and `content`,
and may carry a display `name` (at most 64 characters) and a `speaker` (`asker`,
`person`, `bot` or `assistant`), labels the model reads as data, never identity. The
server fits `history` into a budget counted in UTF-8 bytes; `history_budget_chars`
lowers it, in bytes. `answer_chars` asks for about that many characters, a hint the
model is told, and `effort` for how hard the model reasons (`"low"`, `"medium"` or
`"high"`, where the provider takes an effort; `""`, the default, takes the deployment's
[reasoning effort](../architecture/assistant.md#reasoning-effort)). All three are sent in
the body's `loom` object, and `ignored_args` names the options the server did not read.
`turn_key` names the question (1 to 128 letters, digits, `.`, `_`, `:` or `-`): a
repeat with the same key while that answer runs, or after it completed, raises
`AnswerAlreadyStarted` with `.reason` (`running` or `completed`) and the first answer's
`.run_id`, so a client that may send a question twice uses the first answer
([turn keys](../architecture/assistant.md#turn-keys)). A server that predates options
sends no completion, so with `completion` None they may not have been read.
`namespaces=[...]` names more namespaces to read and `audience=` the reader the answer is
written for, and `live=False` runs no live operation while `live=True` also has its
searches read live sources, each sent in the body's `loom` object, the audience in the
`X-Loom-Audience` header too ([answer sets](../architecture/answer-sets.md)); the answer's
`namespaces_read`, `namespaces_unread_count` and `audience` say what it read, and `live`
the `live` option it applied (empty, or None, from an older server). The audience travels
as a header, so it must be printable ASCII: for a person whose address is not, send
`user:<handle>`. The answer's `charts` are the charts it declared over the rows of its own
queries, each an `AssistantChart` (`title`, `mark`, `x`, `y`, `color`, `receipt`,
`points`, `lower_bound` and `spec`, a Vega-Lite v5 spec whose inline values are the rows
it plots), and `charts_dropped` those it left out, each a `ChartDropped` with `title` and
`reason` ([charts](../architecture/assistant.md#charts); `()` from an older server);
`charts=False`, sent in the `loom` object, offers the answer no chart. With
`clarify=True`, sent in the `loom` object, an answer to a question with two or more
readings may ask which one is meant in place of answering: its `clarification` is an
`AssistantClarification` (`question`, `choices`, each an `AssistantChoice` with `label` and
`value`, and `recommended`, the index of one), its `text` the question with the numbered
choices and its outcome `needs_choice`
([asking which one](../architecture/assistant.md#asking-which-one)); None for an answer,
one that is malformed, and from an older server, which answers as usual. `screen_withheld`
says why the [outbound screen](../features/memory/conflicts-and-refusal.md#outbound-screen)
withheld an answer written for an audience wider than its asker, `block` or `unavailable`,
with no text, citation, chart or clarification; `""` when it did not, and from an older
server. A
verified `live` citation names the call it verified against: `operation` (also its
`ref`), `operation_title`, `parameter_digest`, `fetched_at`, `row_count`, the live
`source` and `complete` ([live operations](../architecture/assistant.md#live-operations)).
A citation of a discussion says so in `discussion` (`chat` or `meeting`) and names its
`topic`, such as a channel, when its store names one; both are empty otherwise.
A server that did not apply `namespaces`, `audience` or `live` raises `NotAppliedError`
once the answer ends, in place of the `AssistantAnswer`. `request_id`
is sent as `X-Request-Id`, so the answer's ledger row is found by the caller's own id;
one the server would not keep is replaced by a generated id, with a warning.
`on_behalf_of` sends `X-Loom-On-Behalf-Of`, which a trusted caller's token uses to ask
acting for that person, and `extra_headers` adds headers of the caller's own: one named
like a header the SDK sets, the transport's defaults and `X-Loom-Session-Protection`
among them, in any letter case, is left out, so none replaces or doubles one, and a
header value a request cannot carry, or an `Authorization`, raises the `input`
`LoomError` before anything is sent. `citation_retry=True` gives a citation or name
that fails its check one correction turn
([the correction turn](../architecture/assistant.md#the-correction-turn)), which the
server runs only when asked, and its `loom.text_retry` event voids the text streamed so
far, as it does when a clarification replaces it: the pieces already yielded stay
yielded, and `AssistantAnswer.text` holds only the text written after it. `require_quotes=True` refuses an answer whose doc, memory or
live citation carries no verified quote, and an answer from a server that did not apply
it, one with such a citation without a quote, raises `NotAppliedError`. Both are sent in
the body's `loom` object when true. With `progress=True` the stream also yields an
`AssistantProgress` (`steps`) at each `loom.step` and an `AssistantTextRetry` at each
`loom.text_retry`, in stream order. Otherwise those events, `loom.text_done` and any
other `loom.*` event, such as one a newer server sends, are skipped, and `loom.done` is
read into `completion`. `ask` takes the same `request_id`, `on_behalf_of` and
`extra_headers` and returns the `AssistantAnswer` whole. The generated
`client.assistant_ask` op method returns the server's output as it is. A refusal raises
its typed error before any text, and an `error` event after the answer began raises the
same way. A stream that ends before the answer began, or before its end, raises a
`LoomError` whose `.category` is `dependency`, not retryable, as a response that was cut
off does: the answer may have run. An answer that began is never resent, nor one refused
with a 429; a stored login's 401, which comes before the answer starts, is sent once
more with a fresh token. `read_timeout_s` (300 s) bounds each read, as an answer is
silent while a tool call runs. `SyncAgent` iterates `stream` blocking.

`agent.assistant.feedback(run_id, label, note=...)` labels one answer's run through
`assistant.feedback.submit`, in the Agent's org: `label` is `correct`, `partly_correct`,
`wrong`, `unsure`, or `retracted` to withdraw the caller's label, which takes no note. Send
it once the answer's `completion.feedback_recorded` is True. The label is stored under the
person the token stands for (or acts for) and replaces their earlier label on the run. A
run the caller cannot read, of another org, past retention or with no record raises the
404 `RESOURCE_NOT_FOUND` of a missing run. A note longer than
`completion.feedback_note_chars` (the server's `answer_feedback_note_chars`, 2,000 by
default) raises the 422 with `reason` `note_too_long` and the `limit`; it is never cut. It
returns the server's output: `run_id`, `label`, `labeler_kind` (`person` or `automation`),
`recorded_at`, `drafts_opened` (the review drafts a person's `wrong` filed or found on
the cited items) and `answer_report` (whether the label waits for the namespace's admins).
An older server sends neither of the last two.

### Audience labels

`within(label, audience)` and `postable(results, audience)` keep only the results an
audience may see before a bot posts them
([check each result's audience label](../guides/audience-scoped-retrieval.md#5-check-each-results-audience-label-before-posting)).
`within` answers for one `audience_label`. `postable` takes a `search.query`,
`memory.search` or `knowledge.search` answer, a list of hits, an MCP result's
`_meta.ifc.items`, or this SDK's `memory.search` or `knowledge.search` result, and returns
a `Postable` whose `kept` and `refused` hold every hit of every section and list in
answer order. Both live in `loom.audience`, beside `choose_audience`. An audience other
than `public`, `everyone`, `group:<id>` or `user:<person>`, and an answer asked with
`format: "table"`, raise `ValueError`.

```python
from loom import postable

kept = postable(answer, "group:support").kept
```

## Sessions and tools

What an agent framework holds between turns:

- `bot.session(session_id, user_id=..., flush_every=8)` binds one (user,
  session) scope: `resume()` returns the context pack as `system` plus the
  transcript tail as `messages`; `append(*turns)` writes the transcript now and
  runs `memory.set_from_messages` every `flush_every` turns; `offload()` /
  `fetch()` park a large tool result behind a pointer and read it back;
  `note()` appends to working memory; `flush()` and `close()` flush. It is an
  async context manager.
- `bot.tools(user_id=..., session_id=...)` hands a model six Loom verbs as tool
  definitions, `.definitions("openai" | "anthropic" | "generic")`, with one
  `await execute(name, arguments)` that returns the string the model reads:
  `loom_remember`, `loom_recall`, `loom_ask`, `loom_offload`, `loom_read_parked`,
  `loom_note`. The schemas match the TypeScript SDK's. A memory `loom_recall` returns
  carries the marks that say how far it holds, and the caller's private notes are among
  the memories ([the fields](../features/integrations/frameworks.md#what-loom_recall-returns)).
  An explicit `code_namespace` offers `loom_code_lookup` first; `only=["loom_code_lookup"]`
  selects just that read-only tool. The application fixes the code scope separately
  from memory. See [code tools](../guides/code-tools.md) for arguments, evidence limits
  and valid JSON result budgeting.
  `loom_remember` also accepts `files`, `tags` and `source_resource_id`. These
  preserve a finding's supporting references; inspect the server receipt before
  claiming a code link was resolved. `loom_remember` and `loom_note` take `labels`
  (`[]` for the user's own words), which a bot's write needs when its run read nothing
  ([declaring what a write came from](../guides/headless-bots.md#declaring-what-a-write-came-from));
  a refused write raises `ValidationError` with reason `derivation_required`.
  `only=["loom_recall", "loom_update"]` opts into correction of an existing key. This optional tool requires an explicit
  named `user_id`; `None`, an empty name and `"-"` refuse before a request because
  they mean all users to the key-update operation. Names with surrounding whitespace
  also refuse rather than resolve under a different identity. A correction keeps
  the configured namespace and user scope, resolves the key across writing agents
  and sessions, and preserves ambiguity and hash-precondition refusals. The default six tools
  do not include `loom_update`.
- `bot.tools(toolset="context")` returns a `ToolsetTools`: the tools the server's MCP
  listing carries on `toolset` (`context`, or a `+` union such as `core+context`), each
  call run as an MCP `tools/call`. The session, run and audience rules are in
  [a server toolset as the model's tools](../features/integrations/frameworks.md#a-server-toolset-as-the-models-tools).
  - Options: `user_id`, `session_id`, `run_id`, `raise_errors` (default `False`),
    `reply_chars` (the connection's reply budget, 1 to 1,000,000) and `client` (sent as
    `X-Loom-Client`, default `"loom-sdk"`). `only`, `code_namespace` and
    `max_result_chars` beside `toolset` raise, as do `raise_errors`, `reply_chars` and
    `client` without it.
  - `await tools.load()` (or `async with`) opens the session and reads the listing once,
    and raises `NotAppliedError` on a server that does not name the toolset it serves.
    A `load()` that fails ends the session it opened. `close()` ends the session,
    logging a failure rather than raising it.
  - `definitions(fmt)` gives the listed names, descriptions and input schemas as the
    server sent them. `listing_sha256()` is the SHA-256 of `canonical_json` over each
    tool's name, description and input schema, equal to the server's hash of the listing.
    `instructions` is the text `initialize` answered with, the tools' guide and the
    caller's profile, for the model's system prompt.
  - `await execute(name, arguments, prompt_id=..., tool_call_id=...)` returns the text an
    MCP client of the same connection reads, waiting as long as an HTTP call of the
    tool's op does (130 s for `loom_query` while `timeout_s` is unset). A refusal returns
    its text, or with `raise_errors=True` raises its typed error. An answer without a
    field the call sent raises `NotAppliedError` in both modes.
  - The Agent's name is the connection's MCP client name, which the server takes as its
    agent; a name that is not lower-case letters, digits and hyphens, or that the server
    aliases (`codex-mcp-client`), is logged as a warning. The Agent's namespace (on an op
    the SDK knows, not a search, code or tracker op) and the scope's `user_id` and
    `session_id` go into a call's arguments that leave them out.
  - `run_id`, or else the enclosing `run_scope`'s or the Agent's automatic run, goes as
    `X-Loom-Run-Id`, and into a write that names no run, as over HTTP.
  - The audience of the innermost `with_audience` block around a call, else the Agent's
    `audience`, goes into the `audience` argument of each call of an op that answers
    content, since MCP refuses the header. With an audience, a call that runs no op the
    SDK knows, such as `loom_activate` or a newer op by its own tool or through `loom_op`,
    and `instructions` raise `LoomError`.
  - The `tools=` argument of `loom_tools` (OpenAI Agents SDK, AG2) and `loom_toolset`
    (Pydantic AI) takes a loaded helper in place of the verbs, and raises beside
    `user_id`, `session_id`, `run_id`, `only` or `max_result_chars`.
- `await bot.code.pointer_block(prompt, namespace="code-repo")` returns the code
  pointer block to put above a coding agent's task prompt, or `""`, built by the
  coding-agent plugins' rule: the same query, and the same gate and text for the same
  answer. `top_k` (1 to 5, default 3) caps the pointers, `checkout_prefix` is written
  before each path and `org` names the namespace's org when it is not the Agent's. It
  sends one `code.search` with no reranker and no model-backed leg
  (`server_defaults=True` leaves both to the deployment's settings), and of the prompt at most
  2,000 characters of the request inside it, with credentials replaced;
  `loom.pointers.search_request(prompt)` returns that body. `python -m loom pointers`
  prints the block for a prompt on standard input. See
  [code pointers for a task prompt](../guides/issue-code-pointers.md).
- `await bot.code.why(path, start_line, end_line, repo=..., at_commit=...)` asks
  [`code.why`](operations/code.md#codewhy) why those lines exist: the merged pull requests
  that last changed them, the runs linked to each that you read or whose presence you see,
  and the decisions linked to the file. `end_line` defaults to `start_line` and
  `limit_prs` to 3; `repo`, `at_commit` and `namespace` are sent only when given, so the
  server reads the deployment's code namespace by default. Read `verdict` and `causes`
  ([why a line exists](../features/code-index/history-and-prs.md#why-a-line-exists)).
- `await bot.code.catch_up(prefix=..., since="last", remember=False)` asks
  [`code.catch_up`](operations/code.md#codecatch_up) what merged in an area since your
  last catch-up there: the merged pull requests that changed the folder (`prefix`, `/`
  for the whole repository), the file (`path`) or the files that define a `symbol`, by
  module, each with the runs linked to it that you read or whose presence you see. Name
  exactly one scope (`ValueError` otherwise). `since` is `last`, a date, a date and time,
  an answer's `next_since` or a commit; `remember=True` keeps the newest pull request
  listed as your position, so pass it only when the person asks to mark the area as
  read. `repo`, `until` and `namespace` are sent only when given
  ([catch up on an area](../features/code-index/history-and-prs.md#catch-up-on-an-area)).
- `bot.run_scope(goal=...)` is an `async with` block that begins a run, stamps
  its `run_id` on the writes inside and labels every call inside with it (the
  `X-Loom-Run-Id` header, not a filter, so a call to an op whose input has no `run_id`
  is recorded under the run too), and on exit credits the keys a
  non-abstained `memory.ask` cited as the run's `memories_used`. The scope keeps the
  version of each key where it knows one: the one the answer named for a cited key
  (`memory_key_versions`), or the `version` of a hit passed to `used()`, which takes a
  key or a hit (a mapping with `memory_key` and `version`, or the hit `memory.search`
  returns); a hit on a passage names the memory the passage is of, with no version, and
  nothing when it is of none. A hit of any other kind is named by its `memory_key`,
  whatever namespace it came from: the server reads a report as keys of the run's
  namespace and of the caller's private notes and keeps the keys that are live memories
  there, so leave out a hit of another namespace that a search over several returned.
  `None`, an empty key and a mapping with no `memory_key` name nothing; any other item,
  and a key of a hit that is no text, raise `TypeError` at the call. The first version
  recorded for a key stays, and an absent, zero or non-numeric version is unknown. On exit it
  sends `used_versions` as decimal text beside the keys it sends, `"0"` for a key with
  no version, and leaves the field out when no key has one. `misled()` takes the same items
  for the memories that sent the run the wrong way, sent as `memories_misled` in the same
  call; a key named both ways counts as misled only. A server that predates the field
  refuses such a call, so the scope sends the close again without it, and `run.completed`
  has no `misled_applied`. On entry the scope also
  sends a `run.progress` that opens the run's turn, beside the block, so the run reads
  `working` until it goes idle; the scope's `progress(...)` reports more and, while
  that entry report is in flight, waits for it. The scope's
  `check(name, result, command=..., summary=..., requirement=..., duration_ms=...)`
  reports one check the run ran, which counts as the run's activity; `loom.run.check(...)`
  builds the same dict for the `checks` of `bot.run.progress(...)` and
  `bot.run.complete(...)`, with a new `check_id` unless given, so a resent dict is stored
  once ([checks](../features/runs.md#checks)). The scope's
  `intent(paths=..., symbols=..., diff=...)` records what the run is changing and answers
  the other active runs on the same code (`RunClient.intent`, with `source="declared"` by
  default, where you pass a one-sentence `summary`, or `source="edited"`); unlike
  `progress`, a failure raises
  ([intents and overlaps](../features/runs.md#intents-and-overlaps)). In a `SyncAgent`
  scope, the scope's `progress`, `check`, `intent`, `note`, `append_note` and `trace`
  block.
  `bot.run.complete(run_id, memories_used=[...], used_versions=[...])` sends the same
  list for a run closed by hand: one entry for each key, 0 for unknown
  ([the version a report names](../features/runs.md#the-version-a-report-names)).
  `memories_misled=[...]` names the keys that sent the agent the wrong way, and
  `memories_likely_used=[...]` those your client judges were used
  ([served is not used](../features/runs.md#served-is-not-used)).
  A run id that is not a header value (a character outside printable ASCII) is not sent as
  the header, and a call whose body carries no `run_id` goes out unlabelled. Once the scope's
  `delivered(*items)` names the keys the client put in front of the model (each a key or
  a hit, as for `used()`), only the used
  keys among them and the cited ones earn credit. `await bot.run.retract_credit(run_id)`
  (or `since=`, `until=` for the caller's own labels in a window, `dry_run=True` to only
  count) cancels credit already posted. See [Runs](../features/runs.md) and
  [taking back a run's credit](../features/runs.md#taking-back-a-runs-credit).
- `await bot.briefs.save(brief_key, sections=..., events=...)` revises a
  [session brief](../features/conversations-and-sessions.md#session-briefs) and
  `await bot.briefs.get(brief_key)` reads it, with `rendered` the text to load. `save`
  sends the `run_id` you pass, else the run of the `run_scope` it is called in; outside
  a scope it sends none. The done items and dead ends the save adds join that run's
  change summary, unless `run.complete` sent one
  ([a summary from a session brief](../features/runs.md#change-summary-and-requirements)).
  `await bot.briefs.list(key_prefixes=["work/"], state="open")` lists the open
  workstreams, most recently saved first; `project`, `from_session`, `repo`, `branch` and
  `saved_within_days` narrow it as they narrow
  [`session.brief_list`](operations/session.md#sessionbrief_list) and are sent only when
  set, and `mine_only=True` keeps the calling agent's briefs.
- `await bot.run.active(states=["waiting_on_person", "stuck"])` lists the active runs
  of the agent's namespace and of the `namespaces` named, each with its `state`,
  `reason` and checks, the caller's own first; `mine`, `repos`, `actors`, `clients`,
  `task_id` and `closed_within_seconds` narrow it, and each is sent only when set
  ([active runs](../features/runs.md#active-runs)). `my_repos=True` adds the presence of
  other namespaces' runs in the repositories of the caller's own runs, which `repos`
  adds for the ones it names ([who sees a run](../features/runs.md#who-sees-a-run)), and
  `with_intents=True` each run's files and overlaps.
- `q = await scope.ask(question, options, recommended=...)` asks a person on the scope's
  run (`question.ask`) and returns a `Question`; `await q.wait(timeout_s=None)` polls,
  each poll sending the question's `inbox`, until the question is answered, settled by a
  precedent, dismissed or past its deadline, and `q.label` reads the chosen option's
  label. `q.refresh()` reads it again and `q.dismiss()` cancels it. Outside a scope,
  `bot.questions.ask(..., run_id=...)` asks the same way,
  `bot.questions.wait(question_id, inbox=...)` and `bot.questions.get(...)` read one,
  and `bot.questions.answer(question_id, choice, text=..., note=...)` answers one as a
  writer of its namespace.
  `bot.questions.list(namespaces=[...])` lists the open questions for you or for anyone
  (`all=True`: every one) as rows of `view_of`, after
  `bot.questions.open_inboxes(namespaces)` names the inboxes that hold one (one
  `task.counts` call per 20 namespaces); for other `statuses` it reads `inboxes` when
  given, else each namespace's default inbox. Its answer names the `inboxes_read`, the
  `unreadable` ones, and `for_me_applied`, false when a server a release behind listed
  other people's questions too ([questions](../features/tasks-and-decisions.md#questions)).
  In a `SyncAgent` scope, `ask` blocks and the caller waits with
  `sa.questions.wait(q.question_id, inbox=q.inbox)`.

```python
async with bot.session("thread-42", user_id="u1") as s:
    resumed = await s.resume(query="resume the billing migration")
    system_prompt, history = resumed.system, resumed.messages
    await s.append({"role": "user", "content": text}, {"role": "assistant", "content": reply})
    blob = await s.offload(build_log, summary="pytest run 812")
    await s.note(blob["pointer"])
```

`await bot.mentor()` asks the store what the agent's calls are missing (planes
it never uses, with the counts behind each hint) and logs up to three hints.
`await bot.guide()` returns how to use Loom as Markdown (`mentor.guide`), for the
system prompt of an agent with no plugin; `part="reference"` lists every plane.

## Reading as a person

A bot registered to read as people (`delegation` on, a key in `LOOM_CLIENT_KEY_*`) gets a
token that reads as one person from `agent.delegation`, a `DelegationClient`:

- `await agent.delegation.token_for(person, *, audience=None, client_state="", refused="")`
  answers a `DelegatedToken` (`access_token`, `expires_at` in Unix seconds,
  `consent_expires_at`, `renewal_link` within the renewal notice, and `aud_principal`, the
  audience the token is bound to). It hands out the cached token for the person and
  `audience` while it has 30 s left, and exchanges the person's refresh grant with a fresh
  proof of the bot's key otherwise, or when `refused` is the token a call just answered 401
  for. With no grant, or one whose consent was revoked or ended, and no `audience` asked,
  it exchanges a person assertion for a `person` that is an address, which an org admin's
  group consent answers for a member of the group. Otherwise, or when no group consent
  covers the person, it raises `DelegationRequired` (an `AuthInvalid`) whose
  `consent_link` the bot shows that person alone. The link asks again for the audiences of
  the person's own consent: after a refused grant, with `audience` asked or a `person`
  that is no address, those the lapsed consent bound, if any; after a refused person
  assertion, those their live consent binds, if any. Otherwise it asks for `audience`, if
  one was asked. When those audiences make the link longer than a sign-in carries, the
  server sends none: after a refused grant the link then asks for `audience` alone, or
  `consent_link` is empty when none was asked; after a refused person assertion
  `consent_link` is empty. `audience` binds the token to one of the audiences the consent
  names, needed when it names several; a group consent binds none. `client_state` rides
  through the approval to the return URL.
- `await agent.delegation.consent_link(person, *, audiences=(), client_state="")` answers a
  consent link for `person`; `audiences` (`group:<id>`, `everyone`, `public`) binds every
  token of the consent to one of them
  ([a consent bound to audiences](../guides/tokens-and-grants.md#a-consent-bound-to-audiences)).
- `await agent.delegation.redeem(code, person=person, audience=None)` turns the `code` the
  approval sent the return URL into the person's grant.

A server a release behind signs no audience and binds no token: `consent_link` with
`audiences`, and `token_for` or `redeem` whose token is not bound to the `audience` asked,
raise `NotAppliedError` and cache no token.

The return URL is `LOOM_DELEGATION_RETURN_URL`, one of the bot's registered redirect URIs;
`token_for` raises `ValueError` without one, and `AuthInvalid` for an agent with no bot key.
Grants and PKCE verifiers live in a `GrantStore` (`get`, `put` and `drop` by key), by
default a `MemoryGrantStore` in the process, which logs a warning on its first link. A bot
on several replicas, or one that restarts, passes its own once:
`agent.delegation = DelegationClient(agent, store=..., return_url=...)`. The `repr` of a
`DelegatedToken` shows neither the token nor the link. The
[headless bots guide](../guides/headless-bots.md#reading-as-the-person-who-asks) shows the
loop a bot runs each turn.

## Publications

`bot.publication(publication_id)` writes a set of documents, or other writes, that
readers see whole or not at all. The parts go first. Once every part has landed, one
marker document lists them, and a reader treats a set without its marker as absent
([publishing a set of documents](../features/knowledge.md#publishing-a-set-of-documents)).

```python
async with bot.publication("handbook-v3") as pub:
    await pub.add("handbook/intro", intro_text, title="Introduction")
    await pub.add("handbook/setup", setup_text)
    await pub.write("memory.set", {"memory_key": "handbook/version", "value": "v3"}, part="version")

published = await bot.publication("handbook-v3").read()  # a PublicationSet, or None
hits = await bot.published_only(await bot.knowledge.search("install"))
```

- A publication id is 1 to 100 lower-case letters, digits, `.`, `_` or `-`, starting
  with a letter or digit. `namespace` defaults to the Agent's, `marker_uri` to
  `publication/<id>` and `retry` to the Agent's policy.
- `pub.add(source_uri, content, part=..., title=..., tags=..., metadata=..., **fields)`
  writes a document part with `knowledge.add`, tagged `publication:<id>`. The part's
  name defaults to its address. `pub.write(op, body, part=...)` writes a part through
  any idempotent op that is not read-only, and a `knowledge.add` or `knowledge.upsert`
  body gets the tag too. Each returns a `PartResult`: the part's name, op and digest,
  for a document its address, `doc_id` and `revision`, and `replayed`. Two parts
  cannot write one address, and no part writes the marker's address: such a write
  raises `ValueError` and sends nothing.
- Each part is sent with the `Idempotency-Key` `pub:<id>:` followed by 32 hex
  characters of a hash of the namespace and the part's name, so a part sent again
  after a timeout, a crash or a re-run is stored once and answers what it answered
  the first time ([idempotency](http-api.md#idempotency)). Writing the same part again
  is how you retry it. The same part with another body raises `IdempotentConflict`.
- `await pub.complete()` writes the marker at `marker_uri`: a document tagged
  `publication:<id>` whose metadata holds the manifest, each part's name, op and
  SHA-256 and, for a document, its address, `doc_id` and revision. It returns a
  `PublicationSet`. A clean exit from the `async with` block completes the set; an
  exception leaves it without a marker. `complete()` raises `ValueError` with no part
  written or a write in flight, and `PublicationError` (`.part`, `.outcome`) when a
  part's last write raised (`failed`) or a document part was held as a `draft` or
  refused as a `conflict`. Write a `failed` part again, then complete. The server
  replays a `draft` or `conflict` answer to the part's key for 24 hours, so that set
  takes a new publication id.
- `await pub.read()` returns the set, or None unless the marker exists and every
  document part is live at the revision the manifest names. It reads each document
  part with `knowledge.get`, which answers the part's whole text. A refused or failed
  read raises: None always means the set is absent.
- `await bot.published_only(hits, namespace=...)` returns the hits less each one
  tagged `publication:<id>` whose set has no marker at `publication/<id>`, or whose
  revision is not the manifest's. Untagged hits pass, and a hit may be a `SearchHit`
  or a mapping. It reads one marker per namespace and id; a set with its own
  `marker_uri` is read with `bot.publication(id, marker_uri=...).read()`.
- `CallResult.replayed` is True when the server answered from its replay of an
  earlier send of the key, and `SearchHit.revision` is the document revision a hit's
  chunk was written as.

The bodies must be the same on every retry. The server compares the whole request,
the Agent's identity included, so re-run a publication from the session that started
it, and build no part from a clock or a random value. Inside a run (`bot.run.scope(...)`
or `auto_run`), the Agent writes the run's id into a memory-plane write such as
`memory.set`, and a re-run under another run would send another body: `pub.write()`
raises `ValueError` for such a part unless its body names a `run_id` the re-run sends
too. A document part carries no run. A replay lasts 24 hours: a part
sent after that runs again. A changed set takes a new publication id. An op of kind
`idempotent, no replay` in the [operations reference](operations.md#reading-the-table)
does not replay its answer and is not a part. Parts written without a marker stay in
the namespace: plain search returns them, and only `read()` and `published_only()`
hide them. A digest of a body with non-integer numbers can differ from the TypeScript
SDK's, which writes such numbers differently. The blocking twin is
`SyncAgent.publication(...)`, whose `with` block completes the set on a clean exit.

## Framework adapters

- `loom.integrations.langchain.LoomKnowledgeRetriever(agent=...)` and
  `LoomMemoryRetriever(agent=...)` are LangChain `BaseRetriever`s over
  `knowledge.search` and `memory.search`; install the `[langchain]` extra.
  `invoke` needs a `SyncAgent`, `ainvoke` takes either agent.
- `loom.integrations.llamaindex.LoomRetriever(agent)` is a LlamaIndex
  `BaseRetriever` over `knowledge.search`, and `LoomMemoryBlock(agent=...)` a
  `Memory` block that extracts flushed messages with
  `memory.set_from_messages` and reads them back with `memory.search`; install
  the `[llamaindex]` extra. `retrieve` needs a `SyncAgent`, and so does the
  block when `Memory` is used through `get` / `put` or with `flush`;
  `aflush(memory)` hands what is left in the window to the `Memory`'s blocks
  and archives it.
- `loom.integrations.haystack.LoomDocumentStore(org, namespace, ...)` stores native
  Haystack documents in Loom knowledge; `LoomRetriever(store)` is a retrieval
  component. Install with `pip install "clickhouse-loom[haystack]"`. Needs a running
  Loom server with indexing and search providers configured; those providers may
  cost money. The range, and the fact that `count_documents` and `filter_documents`
  read the whole store while retrieval is capped at 100 chunk candidates, are in
  [Haystack](../features/integrations/frameworks.md#haystack).
- `loom.integrations.dspy.LoomKnowledgeRetriever(agent)` and
  `LoomMemoryRetriever(agent, user_id=...)` are DSPy retrievers over
  `knowledge.search` and `memory.search`: calling one returns a `dspy.Prediction`
  with `passages`, `sources`, `scores` and `metadata`, and `as_tool()` hands the
  search to `dspy.ReAct`; install the `[dspy]` extra. A call needs a `SyncAgent`,
  `acall` takes either agent.
- `loom.integrations.openai_agents.loom_tools(agent, user_id=...)` returns
  `AgentTools` as OpenAI Agents SDK `FunctionTool`s, and
  `LoomSession(agent, session_id, user_id=...)` is its `Session`, the history kept as
  episodic memories; install the `[openai-agents]` extra.
- `loom.integrations.crewai.LoomCrewMemory(agent=...)` is a CrewAI `Memory`
  over a `SyncAgent`: `recall` is `memory.search`, a task's output goes to
  `memory.set_from_messages`; install the `[crewai]` extra.
- `loom.integrations.autogen.LoomMemory(agent, user_id=...)` implements
  AutoGen's `Memory` protocol over `memory.set` and `memory.search`; install
  the `[autogen]` extra.
- `loom.integrations.ag2.LoomRecallPolicy(agent, user_id=...)` is an AG2
  assembly policy that adds the memories `memory.search` finds for the latest
  user message to the prompt, and `loom_tools(agent, user_id=...)` returns
  `AgentTools` as AG2 tools; install the `[ag2]` extra.
- `loom.integrations.agent_framework.LoomContextProvider(agent, user_id=...)` is a
  Microsoft Agent Framework `ContextProvider`: before each run it adds the
  `memory.search` matches of the user's input to the instructions, and after the run
  it sends the turn to `memory.set_from_messages`; install the `[agent-framework]`
  extra.
- `loom.integrations.claude_memory.AsyncLoomMemoryTool(agent, store=...)` and
  `LoomMemoryTool(sync_agent, store=...)` run the Claude API memory tool's commands
  against Loom documents (`knowledge.get`, `knowledge.upsert`, `knowledge.list`,
  `knowledge.bulk_delete`); install the `[claude-memory]` extra.
- `loom.integrations.google_adk.LoomMemoryService(agent, app_name=...)` is a
  Google ADK `BaseMemoryService` for one ADK app: a saved session or turn goes
  to `memory.set_from_messages`, `add_memory` is `memory.set`, `search_memory`
  uses `memory.search` scoped to the ADK user, then fills remaining slots with
  up to 100 shared namespace documents from `knowledge.search`; `delete_memory`
  calls `memory.delete_version` for the exact writer and version carried in the
  search entry id. Install the
  `[google-adk]` extra.
- `loom.integrations.agno.LoomMemoryDb(sync_agent, user_id=...)` implements Agno
  `BaseDb` user-memory methods over episodic Loom rows; install the `[agno]` extra.
- `loom.integrations.pydantic_ai.loom_toolset(agent, user_id=...)` returns
  `AgentTools` as a Pydantic AI `FunctionToolset`; install the `[pydantic-ai]`
  extra.
- `loom.integrations.langgraph.LoomStore(agent, tags=...)` is a LangGraph
  `BaseStore`: `put` is `memory.set`, `search(query=...)` ranks with
  `memory.search` and reads values with `memory.bulk_get`, and namespace tuples
  become key prefixes and tags. Async graphs use `aput` / `aget` / `asearch` /
  `abatch`; the sync methods run on a loop the store owns, which `store.close()`
  shuts down with the agent.
- `loom.integrations.strands.LoomMemoryStore(agent, tags=...)` implements the
  Strands Agents memory-store protocol (`add` / `search`); `search` returns
  nothing when Loom abstains, and leaves out memories below the floor, unless
  `honour_abstain=False`.
- `loom.integrations.pipecat.LoomMemoryService(agent, user_id=...)` is a Pipecat
  memory service: its recall processor adds the `memory.search` matches of the
  turn's user text to the shared `LLMContext`, and its capture processor sends
  the completed turn to `memory.set_from_messages`; install the `[pipecat]`
  extra.

The LangGraph and Strands adapters import without their framework installed. See
[Frameworks](../features/integrations/frameworks.md).

## Errors

Every error subclasses `loom.errors.LoomError` and carries `.code` (the
server's `detail.code`), `.status`, `.request_id` and `.detail` (the server's
whole `detail` object: a 422's `errors`, a `SCHEMA_PENDING`'s `table` and
`migration`, an assistant error's `reason`, `next_step` and `outcome`
([failures and next steps](../architecture/assistant.md#failures-and-next-steps))), and
`.reason`, the server's `detail.reason` ('' when it names none). The class follows a
`detail.reason` with a class of its own under its code, then `detail.code`, else the HTTP
status when the body has no code (`loom.errors.from_response`); a 429 is always
`RateLimited` and a 5xx always a `BackendUnavailable`. The reasons with a class of their
own ([refusal reasons](./errors.md#refusal-reasons)):

- `DelegationRequired` (an `AuthInvalid`) for `delegation_required`: `.consent_link` is
  the page to show the person the call acts for, and only that person. The message never
  holds it, and a stored or bot login neither renews its token nor resends the call for it.
- `LabelRefused` (a `ValidationError`) for `derivation_required`, `derivation_unknown`,
  `derived_from_mirror` and `label_too_wide`: nothing was stored, and `.namespaces` names
  the namespaces the write read.

`.category` (an `ErrorCategory`, one of six names) and `.retryable` read the server's
`detail` ([the error envelope](./errors.md#the-error-envelope-over-http)). For an error
whose body has neither, or one the SDK raised itself:

- a connection the server never saw (code `NETWORK`) is `dependency` and retryable;
- a call that may have run (a response that was cut off, a write that broke off, or one
  that did not arrive in time) is `dependency` and retryable only on an idempotent op;
- a request that could not be sent (code `NETWORK`) is not retryable on any op: `input`
  for one httpx will not send, `dependency` for a proxy refusal;
- a 2xx whose body is not a JSON object (`INVALID_RESPONSE`) is `internal`;
- a 2xx answer that did not apply a field the call sent (`NotAppliedError`) is
  `dependency`, retryable only when the call stored nothing: another replica may know the
  field, but a write was already made without it. The fields checked are the op's row of
  `loom.ops.APPLIED_FIELDS`. For an op whose row names `audience`, an answer that does not
  echo the audience the request sent, in the body or in an `X-Loom-Audience` header the
  request carried (from `extra_headers` or the `before_post` hook), is not applied either;
- a `base_url` that is not an http(s) URL with a host is refused when the transport is
  built, with an `input` `LoomError`, not retryable. So is one that holds an `@`, or
  `%40` in its host part, where it would read as an `@`, with the message
  `Transport: base_url must be an http(s) URL without user:password@`, followed by
  `; an @ in its path is written %40` when what stands before the `@` cannot be told
  from a path, and for a `%40` in the host part: the client sends nothing to an address
  that holds a `user:password@`. Such a `base_url` given with a `profile` that holds a
  session is refused the same way, and one given without a profile is refused before a
  bot login is built, a stored session is looked up or `~/.loom/token` is read. The
  client sends no credential to a proxy in front of
  the server, so such a proxy has to let the Loom token through; a forward proxy is named
  by the `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY` and `NO_PROXY` variables, which the
  client reads;
- an answer with a redirect status (301, 302, 303, 307 or 308) is an `input`
  `LoomError`, not retryable, whose `.status` is that status, whatever its `Location`
  header holds. The client follows no redirect: give `base_url` the address the server
  redirects to;
- an `api_key` (the argument, `LOOM_API_KEY`, or the first line of `~/.loom/token`) that
  holds a character outside printable ASCII once it is stripped, such as a line break
  inside the argument or a tab inside that first line, is refused the same way when the
  transport is built, and the message holds no part of it. A token of a stored login or
  of a bot that holds one once it is stripped raises an `AuthInvalid`, not retryable,
  that names it (`login:<profile>`, `bot:<client id>`) before the request is built, from
  a call and from `whoami()`. A CI runner's request token
  (`ACTIONS_ID_TOKEN_REQUEST_TOKEN`) that holds one raises an `AuthInvalid`, not
  retryable, that names the variable before the runner is asked; a blank one counts as
  not set. A token is sent with its ends stripped, and no message holds any part of the
  value. A key's or a token's ends lose what `str.strip` removes, and `~/.loom/token` is
  read without a byte order mark at its start. The TypeScript client trims with
  `String.prototype.trim`, whose set differs: U+001C to U+001F and U+0085 at an end are
  removed here and kept there, and U+FEFF is kept here and removed there, so a key or a
  token with one of them at an end is sent by one client and refused by the other;
- a header of a call or of a stream (`idempotency_key=`; the `namespace` of
  `assistant.stream` and `assistant.ask`, sent as `X-Loom-Namespace`; the transport's
  `extra_headers=` and `headers=`; what a `before_post` hook returns) whose name is not
  an HTTP token, or whose value is not printable ASCII text with no space at either end,
  is refused before anything is sent; a tab is refused anywhere in a value. So is a
  header of `extra_headers=`, of `headers=` or of a `before_post` hook whose name the
  HTTP library keeps for itself, in any letter case: `Connection`, `Content-Length`,
  `Expect`, `Host`, `Keep-Alive`, `Proxy-Connection`, `TE`, `Transfer-Encoding` or
  `Upgrade`. So is a header of a stream's `headers=` named `Authorization`, in any letter
  case, since the transport sends the credential, and one named like a header the
  transport sets (`User-Agent`, `X-Loom-SDK`, `X-Loom-Runtime`, `Accept`, `X-Request-Id`,
  the client's defaults and `X-Loom-Session-Protection`), in any letter case, is left out,
  so none replaces or doubles one. The refusal is a `LoomError`, not retryable, whose
  `.category` is `input`: that is the field to read, and its `.code` is the base class's.
  It names the argument to fix, or the `before_post` hook, and holds no header name a
  caller wrote and no header value. A name or a value given as `bytes` is read by the same
  rule. The `thread_id` of `conversations.create` and the `msg_id` of
  `conversations.append` are any text UTF-8 can encode and are sent in the body as given.
  The id is also the call's idempotency key when a header can carry it; any other id is
  sent under the key `sha256-` followed by the hex SHA-256 of its UTF-8 bytes, so a repeat
  of the call sends the same key. An id that is not `str`, or that UTF-8 cannot encode (a
  lone surrogate), is refused the same way, naming `thread_id` or `msg_id`;
- an error raised before sending is `dependency` and retryable when a service the SDK
  needed first was down (an identity provider, a secret store; a sign-in answered 429 is
  `capacity`), `auth` when the caller is not signed in, else `input`;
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
  (`.retry_after_s` above 0) is `dependency` and retryable: run the session again after
  it. With no wait, `EMPTY_LISTING` (the session named no document) and
  `PUSH_TURN_EXPIRED` (the session has to be split) are `input`, `PUSH_NOT_DUE` (the
  source waits for a person) is `configuration`, and `CLAIM_LOST` and `PUSH_FAILED` are
  `dependency` and retryable: a session run again finds the answered documents stored. An
  entry the server failed with `CLAIM_LOST` reads the same, whatever class it carries. Any
  other code is not retryable, and has the category the item above gives it, or
  `internal`;
- a 5xx on an op that is not idempotent is not retryable, since the call may have written,
  unless its code proves the handler never ran (`AUTH_UNAVAILABLE`, or `BACKEND_UNAVAILABLE`
  with `reason: "idempotency_unavailable"`, the refusal of a keyed call whose idempotency
  store did not answer). This is stricter than the server, which also keeps a refusal it
  makes before dispatch retryable (`CONFIG_DRIFT`, `MODEL_CHANGE_IN_PROGRESS`, an
  `OVERLOADED` from the auth gate): a body without the fields does not say where it came
  from;
- any other code is classed by its HTTP status alone, so one the server lists with its own
  class (the [error codes](./errors.md#error-codes) say which) can read differently there.

`knowledge.wait_for_ingest` running out raises the built-in `TimeoutError`, not a
`LoomError`, so it has neither field.

| Class                  | Code(s)                                                                                                                | Notes                                                                                                                                        |
| ---------------------- | ---------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `ValidationError`      | `VALIDATION_FAILED`; status 400, 422                                                                                   |                                                                                                                                              |
| `LabelRefused`         | `VALIDATION_FAILED` with reason `derivation_required`, `derivation_unknown`, `derived_from_mirror` or `label_too_wide` | subclass of `ValidationError`; nothing stored; `.namespaces` names what the write read                                                       |
| `AuthInvalid`          | `AUTH_INVALID`; status 401                                                                                             |                                                                                                                                              |
| `DelegationRequired`   | `AUTH_INVALID` with reason `delegation_required`                                                                       | subclass of `AuthInvalid`; `.consent_link`, to show the person the call acts for alone; no token is renewed and the call is not resent       |
| `AuthInsufficient`     | `AUTH_INSUFFICIENT`; status 403                                                                                        |                                                                                                                                              |
| `NotFound`             | `RESOURCE_NOT_FOUND`; status 404                                                                                       |                                                                                                                                              |
| `PreconditionFailed`   | `PRECONDITION_FAILED`; status 409, 412 without a known code                                                            | `.current_sha256`: a write retries with it; empty for a `high` row, read by key; `memory.verify` and a definition approval read again first  |
| `IdempotentConflict`   | `IDEMPOTENT_CONFLICT`                                                                                                  |                                                                                                                                              |
| `WrongCell`            | `WRONG_CELL`                                                                                                           | subclass of `PreconditionFailed`; `.org` and `.cell` (the org's cell, or ''): look its host up with the router's `GET /cells/lookup`         |
| `AnswerAlreadyStarted` | `ANSWER_ALREADY_STARTED`                                                                                               | subclass of `PreconditionFailed`; `.reason` (`running` or `completed`) and `.run_id` of the answer the turn key already started              |
| `Locked`               | `LOCKED`; status 423                                                                                                   | nothing stored; `.reason`, `.repo`, `.repo_path` name a mirrored document's file to edit and commit, `.refused_action` a locked memory's act |
| `BackendUnavailable`   | `BACKEND_UNAVAILABLE`, any 5xx, and `NETWORK` (no response)                                                            | `cannot reach <base_url>: …`, `no response from <base_url>: …` (a write that broke off, a timeout), or `response from <base_url> cut off: …` |
| `RateLimited`          | `RATE_LIMITED`; status 429                                                                                             | subclass of `BackendUnavailable`; `.retry_after_s`                                                                                           |
| `Overloaded`           | `OVERLOADED`                                                                                                           | subclass of `BackendUnavailable`; `.retry_after_s`                                                                                           |
| `BackendTimeout`       | `BACKEND_TIMEOUT`                                                                                                      | subclass of `BackendUnavailable`                                                                                                             |
| `SchemaPending`        | `SCHEMA_PENDING`                                                                                                       | subclass of `BackendUnavailable`                                                                                                             |
| `IdempotentInProgress` | `IDEMPOTENT_IN_PROGRESS`                                                                                               | subclass of `BackendUnavailable`; `.retry_after_s`; retried by the transport                                                                 |
| `LoomError`            | any other code on any other status, and `OVERRIDE_NOT_STORED`                                                          | match on `.code`; a 409 `PINNED_CONFLICT` is a `PreconditionFailed`                                                                          |
| `LoomError`            | `INVALID_RESPONSE`                                                                                                     | a 2xx body that is not a JSON object                                                                                                         |
| `NotAppliedError`      | `NOT_APPLIED`                                                                                                          | a 2xx answer that shows a field the call sent was not applied; `.fields` (`.field` the first), `.stored`; retryable only when nothing stored |
| `OlderReplicaError`    | `GUARD_NOT_APPLIED`                                                                                                    | subclass of `NotAppliedError`; a write sent `expected_revision` and was stored without the check: read the document back                     |
| `PrivateNotKept`       | `PRIVATE_NOT_KEPT`                                                                                                     | subclass of `NotAppliedError`; an older server stored a `private=True` save for every reader of the namespace; the message says where        |

A model call the inference gateway refused for its identity raises `AuthInsufficient`
with code `MODEL_CALL_REFUSED` (403, never retried). One it asked to wait raises
`BackendUnavailable` with code `MODEL_CALL_DEFERRED`, which has no `.retry_after_s`: the
wait is in `.detail["retry_after_s"]` and the `Retry-After` header, which the transport's
retries of an idempotent op honour.

Only `PRECONDITION_FAILED` carries `.current_sha256`. The other 409s that land in
`PreconditionFailed` (`PINNED_CONFLICT`, `GRANT_WOULD_DOWNGRADE`, `READS_LLM_FREE`,
`LLM_DISABLED`) are not fixed by resending; match on `.code`.

A write that a pinned key (`PreconditionFailed`, code `PINNED_CONFLICT`) or a protected
memory (`Locked`, `.reason == "memory_protected"`) refuses has `.next`, the
`memory.suggest_change` call (`op` and `arguments`) that
[asks a person for the change](../features/memory/conflicts-and-refusal.md#asking-for-a-change),
or `.rejected_on`, the day a person rejected it. `.next` is `None` and `.rejected_on` is
`''` when the refusal carries neither.

`loom` re-exports `LoomError`, `ValidationError`, `AuthInvalid`, `AuthInsufficient`,
`NotFound`, `PreconditionFailed`, `IdempotentConflict`, `WrongCell`,
`AnswerAlreadyStarted`, `Locked`, `BackendUnavailable`, `RateLimited`,
`PastTimeNotAnswered`, `NotAppliedError`, `OlderReplicaError`, `PrivateNotKept`,
`DelegationRequired`, `SecretRefused`, `PublicationError`, `PushError`, `PushNotDue` and
`PushTurnExpired`, with the two codes `NETWORK_ERROR_CODE` and `INVALID_RESPONSE_CODE`;
`Overloaded`, `BackendTimeout`, `SchemaPending` and `IdempotentInProgress` import from
`loom.errors`. What each server code means and what to do about it is in the
[errors reference](./errors.md).

```python
from loom import PreconditionFailed, RateLimited

try:
    await bot.memory.set("deploy_window", new_value, if_match_sha256=seen_sha)
except PreconditionFailed as e:
    print("changed under us; live hash", e.current_sha256)
except RateLimited as e:
    print("retry in", e.retry_after_s)
```

## Retries and logging

The retry policy is one frozen dataclass, `RetryPolicy`, set on the Agent and
overridable per call with a `RetryPolicy` or a dict of its fields; every field
is validated and named when wrong. Defaults: 3 attempts; 0.1 s backoff doubling
to 5 s with jitter; 408 and 5xx retried for registry-idempotent ops (any other
op only on a 408, a 503 `AUTH_UNAVAILABLE` or a 503 `BACKEND_UNAVAILABLE` with
reason `idempotency_unavailable`, which the server answers before running it; the
resend carries the same `Idempotency-Key`), except an answer the server classes
`configuration`, which only an operator's fix ends; connection errors retried; a
call that may have run (timed out, cut off or broken off) retried only for
idempotent ops that are not read-only (`retry_timeouts="idempotent"`), since the
server deduplicates their `Idempotency-Key` (a timed-out `memory.ask` is not run
twice); a `Retry-After` on a retried status honoured up to 60 s. A 429 is paced,
not retried. An op of kind `idempotent, no replay` in the
[operations reference](./operations.md#reading-the-table) is resent by the same
rules and runs again, since the server stores no answer of it.

```python
from loom import Agent, RetryPolicy

bot = Agent("acme", "support", "bot", retry=RetryPolicy(max_attempts=5, total_backoff_budget_s=30))
await bot.call("memory.get", memory_key="k", retry={"max_attempts": 1})  # this call: no retries
```

The SDK logs through the stdlib logger `loom` (a `NullHandler` by default): one
line per completed call at INFO, retries and rate-limit waits at WARNING, the
final failure at ERROR, request headers at DEBUG. `LOOM_LOG_LEVEL` (a stdlib
level name, or `off`) sets the logger's level when your application has not.
Every request carries `X-Request-Id` (the server echoes it; a `request_id` that is not
1 to 64 letters, digits, `.`, `_` or `-` is replaced by a generated one before sending,
with a WARNING that does not repeat the id; every error of a request that was sent
carries it as `.request_id`), `User-Agent` and `X-Loom-SDK`
(`loom-py/<version>`), `X-Loom-Runtime` and `X-Loom-Retry-Count`. An op call also
carries an `Idempotency-Key`: the `idempotency_key=` it was passed, else a fresh one
unless the op is read-only.

## The generated op table

`sdk/python/loom/ops.py` is generated from `server.operations.registry.ALL_OPERATIONS` by
`python scripts/codegen/sdk_py_gen.py`; CI runs it with `--check`, so a server
change that alters an op cannot merge without regenerating it. A new op is then
callable by name and as `agent.client.<group>.<method>(body)` (generated by
`python scripts/codegen/sdk_py_client_gen.py` into `sdk/python/loom/client.py`,
the same ops at the same names as the TypeScript `LoomClient`) with no other
SDK change; a method on the hand-written group clients is added only when an
idiomatic signature earns it. The package README,
[`sdk/python/README.md`](../../sdk/python/README.md), is what ships to the
package index. See [Code generation](../development/code-generation.md).

## Versioning

The SDK's version is the product release version; the server does not gate on
it. An older SDK keeps working against a newer server, except for an op the server
removed, and a newer SDK works for every op and field the older server serves:
guard newer ones with `probe` or `capabilities()` rather than on version numbers.
`decision.chain` is removed: an older SDK's `agent.decision.chain` and
`agent.client.decision.chain` raise `NotFound` against a server without it; upgrade
the SDK to a release that has `agent.client.memory.chain` and call it instead. See
[Client and server versions](./http-api.md#client-and-server-versions). Each release's changes are in
its [GitHub Release](https://github.com/ClickHouse/loom/releases) notes.

## Examples

- [`sdk/python/examples/agent_memory.py`](../../sdk/python/examples/agent_memory.py):
  probe → remember → recall → ask with citations → outcome → typed errors.
- [`sdk/python/examples/document_search.py`](../../sdk/python/examples/document_search.py):
  add two documents → search with citations → abstain on an off-topic question → delete.
- [`sdk/python/examples/support_agent_memory.py`](../../sdk/python/examples/support_agent_memory.py):
  two customers kept apart → revise a fact → erase one customer and check it is gone.
- [`sdk/python/examples/audience_scoped_retrieval.py`](../../sdk/python/examples/audience_scoped_retrieval.py):
  one person asks in private and in a shared conversation → the shared reply reads only
  what its readers may see → scope expansion refused → nothing after a revoke.
- [`examples/`](../../examples/): `claude_agent_loop.py` (needs an Anthropic
  key), `ledger_run.py`, `log_conversation.py`, `onboarding_walkthrough.py`.

## Related

- [TypeScript SDK](./typescript-sdk.md): the same surface in TypeScript.
- [HTTP API](./http-api.md) and [Operations reference](./operations.md).
- [Agent integration](../guides/agent-integration.md): wiring an agent loop end to end.
- [Headless bots](../guides/headless-bots.md).
