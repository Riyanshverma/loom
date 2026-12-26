# Migrate an agent framework to Loom

An agent framework that reads each system through a tool of its own, searches an index of
its own and keeps its own memory and reports can move those onto Loom one integration at
a time. This guide takes the steps in order: inventory the read tools, replace them with
the `context` toolset, map raw SQL and live reads, move the memory stores and the
reports, read the evidence, give each surface a bot principal, measure, cut over, post
under an audience and write under labels. Each step ends with the surface it uses. A
worked example runs at the end, and a table names every op, setting, SDK name and command
the guide uses, and the fields its steps rest on.

## 1. Inventory the read tools

List every read tool the framework's agents call, and each data set a tool reads: a
channel, a repository, a table, a store of metrics. Then classify each data set with the
first row that matches it:

| Rule | The data set                                                                | Read it                                                               |
| ---- | --------------------------------------------------------------------------- | --------------------------------------------------------------------- |
| 0    | is a write or an action: a post, a new ticket, a started job                | stays with the framework                                              |
| 1    | is worth its current state, or is too large to copy: logs, metrics, traces  | live, through a named operation (step 4)                              |
| 2    | may not be stored, by the upstream's terms                                  | live                                                                  |
| 3    | is one person's own content: direct messages, a mailbox                     | live, or a copy that person's own account holds; never a shared index |
| 4    | already lands in a table the team fills                                     | an index, through a `table` source                                    |
| 5    | is read by a mapped source whose checks prove it lists, changes and removes | an index                                                              |
| 6    | is pushed by the service that owns it                                       | an index, through a source the service's account syncs                |
| 7    | is read by a source kind Loom ships                                         | an index                                                              |
| 8    | anything else                                                               | live                                                                  |

An index path for each kind of source is in
[choose the path for each source](bring-a-document-corpus.md#choose-the-path-for-each-source),
and live reads are in [live queries](../features/live-queries.md).

**Surface:** the dashboard's Library → Sources page, and `knowledge.source.list` for the
sources a namespace already has.

## 2. Replace the read tools with the `context` toolset

An MCP client mounts Loom on `?toolset=context`: the typed read tools `loom_search`,
`loom_fetch` and `loom_query`, then `loom_op`, which runs any other read op by name
([the `context` toolset](../reference/mcp.md#the-context-toolset)). An agent that keeps
memory mounts `?toolset=core+context` instead, which adds the memory tools and routes
writes by role.

A framework that defines its own tools builds them from the server's listing with
`agent.tools(toolset="context")`, or `toolset="core+context"` for an agent that keeps
memory. It does not add the memory verbs that `agent.tools()` builds with no toolset
beside the `context` tools: `core+context` holds the memory tools. The tools keep the
listing's names, descriptions and schemas, so the framework writes no docstrings of its
own, and `execute()` sends each call as an MCP `tools/call`, so the model reads what an
MCP client would.

A framework that caps tool results sets `reply_chars` on the helper, or `?reply_chars=` on
the connection, at or below its own cap. A call's arguments cannot raise it, and the
server's ceiling is `mcp_reply_max_chars`. A long reply then ends with a `cut` whose
`cut.next` reads on, before the framework would slice it.

`context` routes no write: a write goes through `core+context`, or over HTTP. At cutover,
delete each migrated read tool. Keep the framework's writes and the lookups it makes
before a write.

**Surface:** `search.query` (`loom_search`), `knowledge.get` (`loom_fetch`), `live.query`
(`loom_query`), `loom_op`, `agent.tools`, `mcp_reply_max_chars`, `mcp_toolset` for the
deployment's default listing, and Settings → Tokens for the token the connection sends.

## 3. Map raw SQL to typed calls

An agent that wrote SQL over a search index sends a typed call instead. The common shapes:

| The SQL did                                       | Send                                                                |
| ------------------------------------------------- | ------------------------------------------------------------------- |
| vector distance, top k                            | `loom_search` with `query` and `top_k`                              |
| the same over some sources                        | `sources` or `kinds`; a label or category in `tags`                 |
| whole-word match, newest first                    | `order: "recent"`                                                   |
| all of several words, or any of them              | `match: "all"` or `match: "any"`                                    |
| substring of a source's text                      | `contains` with `sources`                                           |
| an identifier with separators, never a longer one | `contains` with `contains_whole: true`                              |
| browse by source and date, no text                | an empty `query` with `sources`, `since`, `until`, `bodies: "none"` |
| a date range on the creation time                 | `since` and `until` with `date: "created"`                          |
| one hit per document                              | `collapse_documents: true`                                          |
| column projections                                | `fields`, and `format: "table"`                                     |
| a whole document, its chunks in order             | `loom_fetch` with `source_uri`; `chars` or `lines` for a part       |
| counts and aggregates over metadata               | `insights.query` over the documents, with `doc_sets`                |
| aggregates over a dataset a source ingested       | `knowledge.query` with a typed plan                                 |

A count over a text predicate is a document set of `insights.query`, never caller SQL
over text.

**Surface:** `search.query` through `loom_search`, and `insights.query` and
`knowledge.query` through `loom_op`, on a `context` connection, or over HTTP.

## 4. Move live reads to named operations

A read that wants the current state runs a named operation: a namespace admin registers a
live source with `live.source.add`, sets its spec of operations with `live.source.set_spec`
and approves it with `live.source.approve`. The agent then calls an operation by its
address, with typed parameters, through `loom_query`, and `live.source.list` names the
addresses ([live queries](../features/live-queries.md#call-an-operation)).

**Surface:** `live.query` (`loom_query`) for the agent, and `live.source.add`,
`live.source.set_spec`, `live.source.approve` and `live.source.list` for the admin.

## 5. Move memory stores

Export each memory store as JSON lines, one memory a line, with `value` and, as each row
has them, `tags`, `valid_at`, `valid_to`, `source_trace`, `category` and `sensitivity`. A
bot that imports gives each row `labels: []`, content from outside Loom. Then:

1. `loom memory import --dry-run` makes every check of `memory.import` and writes
   nothing. It prints the rows, the duplicates and the rows held for a credential, which
   are never sent.
2. Then `loom memory import` sends the rows in batches of at most 200, each with an
   idempotency key, and records each answered batch in a checkpoint. A stopped import
   goes on with `loom memory import --resume`, and no row is stored twice
   ([importing a file](../features/memory/writing.md#importing-a-file-with-the-cli)).
3. `loom memory consolidate --min-age-seconds 0 --out <file>` previews the merges of
   near-duplicates through `memory.consolidate` as a dry run, and writes nothing. An age of
   0 takes in the imported rows, which are new.
4. `loom memory consolidate --apply <file> --only <hash>` merges the clusters chosen by
   their hash through `memory.consolidate_apply`.

`memory.import` computes each row's label as `memory.set` computes a write's (step 12):
a row sent with `labels: []` is stored unlabelled and served to every reader of the
namespace, so import a store into a namespace whose readers may read everything its
memories were drawn from. Do not store every report the framework
writes as memory: a report is a document (step 6).

**Surface:** `loom memory import` and `loom memory consolidate` (`memory.import`,
`memory.consolidate`, `memory.consolidate_apply`).

## 6. Publish generated reports

A report the framework generates is a document: send it with `knowledge.upsert` under
one address, with an idempotency key, so a retried run stores it once. A team that
already writes its reports to a table reads them with a `table` source instead
([choose the path for each source](bring-a-document-corpus.md#choose-the-path-for-each-source)).
Step 12 says what a report declares about where it came from.

**Surface:** `knowledge.upsert`, through `agent.client.knowledge.upsert` in Python.

## 7. Read evidence as evidence

- A search hit is discovery: it says where to read, not that the item says it. Fetch the
  item before quoting it.
- A fetch is complete when `complete` is true and its `range` reaches `body_total`. A cut
  fetch answers a `cut.next` that reads on.
- A parser of the old tool's output reads the hit's structured fields instead of its
  text: its address, source, dates and the range it matched.
- An empty result with a coverage block is not absence. `coverage.legs` says what each
  leg read, and `coverage.withheld` counts, by reason, the copies the caller could read
  that the reply left out, such as a stale copy or one outside the audience or label.

**Surface:** `knowledge.get` (`body_total`, `range`, `complete`, `cut.next`) and
`search.query` (`coverage.withheld`, `coverage.legs`).

## 8. Give each surface one bot principal

Register one bot for each surface the framework runs, a chat bot, a scheduled job, a
review agent, with `loom bot create`: its namespace roles are its ceiling. A bot that
answers people reads as each person who approved it
(`loom bot create --delegation consented`), and a bot whose answers reach other people
names an audience on every read (`loom bot create --require-audience`). A read-only bot
whose reads another bot writes up names that writer
(`loom bot create --read-only --companion-writer <writer>`), and the writer cites the
reading bot's runs with `derived_from_run` (step 12). The writer rule each credential
follows is in
[which writer rule a credential follows](headless-bots.md#which-writer-rule-a-credential-follows).
A person's own scripts use a token of their own (`loom token create`).

**Surface:** `loom bot create`, `loom token create`, and Settings → Tokens.

## 9. Measure first

Before a cutover, measure what each read costs on the framework's own traffic:
[measure what an agent's reads cost](measure-agent-read-cost.md) splits exported
OpenTelemetry spans into tokens, time and money per component. A framework with no traces
adds two spans first: one per tool call, with the tool's name, the size of its arguments
and result and its duration, and one per model call, with its input and output tokens.
Then `loom parity run` replays the old system's recorded queries against Loom and reports
coverage, recall and identifier parity
([parity replay](../benchmarks/running.md#parity-replay)).

**Surface:** `loom parity run`, and the read cost guide.

## 10. Cut over per integration

Cut over one integration at a time: the flag off, then a shadow run that reads both and
answers from the old tool, then the flag on, then the old tool deleted. Turn the flag on
only when the shadow's fallback rate is zero
([fallback rate after a cutover](measure-agent-read-cost.md#fallback-rate-after-a-cutover)),
and replay with `loom parity run` again before the old tool is deleted.

**Surface:** `loom parity run`.

## 11. Post under an audience

A bot that posts into a shared conversation reads under the audience of the people who
will read the post ([choosing an audience](audience-scoped-retrieval.md#choosing-an-audience)):

- A public conversation, one any member of the workspace can read without joining, is
  read under its open principal: its member list does not bound its readers.
- In a shared private conversation, check its members first:
  `agent.audience.check_members` calls `identity.members_in` for a group the bot is
  registered for (`loom bot create --audience-groups`), and keeps an answer at most
  `membership_cache_s` seconds. Each bot's checks are limited by
  `identity_members_in_per_minute`. When a member is outside the group or the check
  fails, read under the open principal, or answer the asker alone.
- Set the destination's audience once per run with `agent.with_audience`, so every read
  of the run narrows to it.
- Post nothing from a reply that does not echo its `audience`, and hold posting under an
  audience until `ops.capabilities` reports `audience` as `enforced`: until then a server
  of an older build may serve the read for the bot alone.
- Never paste a withheld count, a source name or the coverage `summary` into the shared
  conversation. Send the note `agent.coverage.asker_note` returns to the asker alone, in
  a private message. A headless run logs the count only.
- Before the asker consents, read under the destination's audience, never the asker's
  own reach.

The example answers one question in one conversation:

```python
# What the answer says when it found nothing: still no count.
NOTHING_FOUND = "Nothing found."


@dataclass(frozen=True, slots=True)
class Conversation:
    asker: str  # the person who asked, as an audience: user:<email>
    members: tuple[str, ...]  # the human members the chat host lists, by verified email
    public: bool  # any member of the workspace may read it without joining
    group: str  # a group the bot is registered for (loom bot create --audience-groups)
    # The audience of readers the member list does not bound; None answers the asker alone.
    open_principal: str | None


@dataclass(frozen=True, slots=True)
class Delivery:
    post: Callable[[str], Awaitable[None]]  # into the shared conversation
    tell_asker: Callable[[str], Awaitable[None]] | None  # a private message; None when headless
    log: Callable[[str], None]  # the run's log


def _line(hit: Mapping[str, Any]) -> str:
    # A hit's title and address; an untitled document's address alone.
    uri = hit["source_uri"]
    return f"{hit['title']} ({uri})" if hit.get("title") else str(uri)


async def answer_in_conversation(
    agent: Agent, question: str, conv: Conversation, delivery: Delivery, *, top_k: int = 5
) -> str:
    await _require_audience(agent)
    members_ok: bool | None = None
    if not conv.public:
        try:
            members_ok = await agent.audience.check_members(conv.group, conv.members)
        except LoomError:
            pass  # a failed check is not a yes
    chosen = choose_audience(
        group=conv.group,
        members_ok=members_ok,
        open_principal=conv.open_principal,
        conversation_public=conv.public,
    )
    audience = chosen or conv.asker
    shared = audience != conv.asker
    send = delivery.post if shared else delivery.tell_asker
    if send is None:  # headless: refuse before a read nobody could receive
        raise ValueError("no asker channel in a headless run")
    with agent.with_audience(audience):  # each reply must echo it
        reply = await agent.client.search.query(
            {"query": question, "top_k": top_k, "namespace_scope": "all_mine"}
        )
    # The hits alone: never a count, a namespace or the coverage summary.
    hits = (reply.get("knowledge") or {}).get("results", [])
    text = "\n".join(map(_line, hits)) or NOTHING_FOUND
    await send(text)
    if shared:
        await _tell_withheld(agent, reply, delivery)
    return audience
```

`_require_audience` reads `ops.capabilities` on each answer until a server reports
`enforced`, then not again for that server in the process, and raises
`AudienceNotEnforced` until then, so posting waits until every server enforces the
audience. `_tell_withheld` sends the note `agent.coverage.asker_note` returns to the
asker. A headless run logs the count instead, or that a leg was narrowed when the coverage
counts no item. A headless run whose answer would go to the asker alone raises
`ValueError` before it reads. The whole file,
[`migrate_agent_framework.py`](../../sdk/python/examples/migrate_agent_framework.py), holds
these helpers and the imports.

**Surface:** `search.query`, `identity.members_in`, `ops.capabilities`,
`agent.with_audience`, `agent.audience.check_members`, `agent.coverage.asker_note` and
`identity_members_in_per_minute`.

## 12. Write under labels

Six writes compute a label: `memory.set`, `memory.pin`, `knowledge.upsert` and the
working-memory writes `working_memory.set`, `working_memory.append` and
`working_memory.replace`; `memory.bulk_set`, `memory.import` and `knowledge.bulk_add`
compute one for each entry. A bot's write through one of them carries the namespaces of
what its run read, so the row is served only to readers of all of them
([labelling a write from its run](../features/runs.md#labelling-a-write-from-its-run)).
Every other write of content, such as `knowledge.add`, is stored unlabelled and served to
every reader of the target
([declaring what a write came from](headless-bots.md#declaring-what-a-write-came-from)),
so a bot writes what it derived from Loom reads through the writes that compute a label.

- Begin one run per workflow run with `run.begin`, never one per token, and pass
  `parent_run` to the `run.begin` of each stage started as a new process.
- Write with the run that read: the SDK's `run_id=`, or the `X-Loom-Run-Id` header.
- Send `derived_from` for the items the output's citations name: the cases, threads,
  issues, incidents or changes it rests on. Each one the writer reads joins the row's
  label, beside its run's reads.
- Send `derived_from_run` when a companion writer publishes what another bot's run read.
- Send `labels: []` only for content from outside Loom, such as a webhook or alert
  payload never read through Loom. A write that sends `derived_from_complete` is refused
  422 `declares_derivation_required`, so a write's label always holds its run's reads.
- Check `label_checked` and `input_namespaces` on each reply. A client that must never
  store a derived write unlabelled is built with `require_write_labels`: until
  `ops.capabilities` reports `write_labels` as `enforced`, it refuses each write that
  computes a label and sends nothing.
- The Python `Agent` sends a burst of sets of one identity as one `memory.bulk_set`, sets
  that carry their run included. A Python client that writes derived content builds its
  `Agent` with `require_write_labels`, or with `coalesce_sets` off, so that each set goes
  out as `memory.set`.
- A write under a person's audience is served to that person alone: never store what a
  direct message said in a shared namespace.
- Never route output derived from Loom reads back in through an ingest source.

| The content came from                                            | Send                                                                                                                                   |
| ---------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| a read through Loom in this run                                  | nothing more on `memory.set`, `memory.pin` or `knowledge.upsert`: the run carries its reads (`X-Loom-Run-Id`, or `run_id=` in the SDK) |
| a read in an earlier stage of the same workflow                  | `parent_run` on this stage's `run.begin`                                                                                               |
| another bot's run                                                | `derived_from_run` (that bot names this one its companion writer)                                                                      |
| only the items it cites                                          | `derived_from` naming them                                                                                                             |
| outside Loom: a webhook or alert payload never read through Loom | `labels: []`                                                                                                                           |

Whatever the row, an output that cites items also sends them as `derived_from`.

A refused write stores nothing:

- 422 with reason `derivation_required`, `derivation_unknown`, `label_too_wide`,
  `label_shadow`, `label_person` or `label_alias` is a bug in what the write declares:
  alert, and never send it again as it is.
- 422 with reason `derived_from_mirror` means the content may not be stored: its label
  would name a mirrored source's items.
- 503 with reason `run_label_unavailable` or `derivation_pending`, and
  `rollout_incomplete` while an upgrade reaches every server, is sent again after
  `Retry-After`. The Python `Agent` sends such a write again itself, under the same
  `Idempotency-Key`.

`run_label_unavailable` means the record of the run's reads could not be read or stored.
It refuses a write before the write stores anything, a `run.begin` before its run opens,
and a read by a bot that can write with nothing the read found reaching the bot; a
refused `run.begin` or read is sent again after `Retry-After` too.

A bot's write that declares nothing after reading nothing is refused 422
`derivation_required` by `memory.set`, `memory.pin`, `knowledge.upsert` and the
working-memory writes, stable or not, and such an entry of a bulk write on its own result;
nothing is stored. `labels: []` after the run read another namespace is refused the same
way.

A workflow of two stages, each its own process, labels what both write with what the
first read:

```python
async def stage_one(
    agent: Agent, *, read_from: str, query: str, ledger_key: str
) -> tuple[str, Mapping[str, Any]]:
    run_id = (await agent.client.run.begin({"goal": "stage one"}))["run_id"]
    found = await agent.client.knowledge.search(
        {"namespace": read_from, "query": query, "top_k": 3}, run_id=run_id
    )
    reply = await agent.client.memory.set(
        {"memory_key": ledger_key, "value": _ledger_line(found)}, run_id=run_id
    )
    _require_checked(reply)
    return run_id, reply


async def stage_two(
    agent: Agent, *, parent_run: str, source_uri: str, body: str
) -> Mapping[str, Any]:
    # A new process: it begins its own run under the workflow's first run.
    begun = await agent.client.run.begin({"goal": "stage two", "parent_run": parent_run})
    reply = await agent.client.knowledge.upsert(
        {"source_uri": source_uri, "content": body}, run_id=begun["run_id"]
    )
    _require_checked(reply)
    return reply


def _require_checked(reply: Mapping[str, Any]) -> None:
    if reply.get("label_checked") is not True:
        raise RuntimeError("unlabelled write: its label was not checked")
```

The client is built with `require_write_labels`, so neither stage stores a write
unlabelled while a server of an older build answers. `_require_checked` treats a stored
write whose `label_checked` is not true as the refusal it stands for. `_ledger_line`, which
names what stage one found, is in the
[same file](../../sdk/python/examples/migrate_agent_framework.py).

Record what an answer rests on:

```python
async def answer_with_citations(
    agent: Agent, *, memory_key: str, answer: str, cited: Sequence[tuple[str, str]], run_id: str
) -> Mapping[str, Any]:
    # `cited` holds the (namespace, source_uri) of each item the answer cites. They join
    # the label beside the run's reads, and the links are what a person's erasure follows,
    # so they go first: a link from a key with no row is harmless, a row with none is not.
    await _link_cited(agent, memory_key, cited, run_id)
    reply = await agent.client.memory.set(
        {
            "memory_key": memory_key,
            "value": answer,
            "derived_from": [f"knowledge:{namespace}/{uri}" for namespace, uri in cited],
        },
        run_id=run_id,
    )
    held = reply.get("merged_into_key")
    if held:  # the store holds this text under another key, which needs the links too
        await _link_cited(agent, held, cited, run_id)
    _require_checked(reply)
    return reply


async def _link_cited(
    agent: Agent, key: str, cited: Sequence[tuple[str, str]], run_id: str
) -> None:
    # One link per cited item, sent side by side: an answer cites up to 50.
    await asyncio.gather(
        *(
            agent.client.memory.link(
                {"from_key": key, "to_key": uri, "relation": "derived_from"}, run_id=run_id
            )
            for _, uri in cited
        )
    )
```

An answer, report or summary that cites cases, threads, issues, incidents or changes
sends them as `derived_from`, even when its run already carries the label, and a
memory links to each with a `memory.link` edge of relation `derived_from`. The edges go
before the write, so a run that stops between them leaves no stored answer out of reach,
and a write the store merges into another key (`merged_into_key`) links that key too. A
person's erasure finds a derived memory only through those edges, and lists it where it
quotes or names the person
([a person's words and items across sources](../features/memory/retention-and-erasure.md#a-persons-words-and-items-across-sources)).
An answer stored with only its run, or with `derived_from_run`, is not found.

**Surface:** `run.begin` (`parent_run`), `knowledge.search`, `memory.set`, `memory.pin`
and `knowledge.upsert` (`labels`, `derived_from`, `derived_from_run`,
`derived_from_complete`, `label_checked`, `input_namespaces`), the working-memory writes
(the same fields but `derived_from`), `merged_into_key` in the `memory.set` answer,
`memory.link`, and `require_write_labels` and `coalesce_sets`.

## What stays with the framework

- Writes and actions: posting a message, opening a ticket, starting a job.
- The lookups a write makes before it writes, such as reading a ticket's current fields
  before changing them.
- SQL that no typed call in step 3 expresses: it stays where it ran, or becomes a named
  operation (step 4).

## Worked example

Save these three lines as `notes.jsonl`:

```jsonl
{"value": "the nightly export job retries a failed upload three times, five minutes apart, and pages the data team after the third failure on weekdays", "tags": ["export", "retries"], "valid_at": "2026-03-02T08:00:00Z", "source_trace": "notes:1"}
{"value": "the nightly export job retries a failed upload three times, five minutes apart, and pages the data team after the third failure on weekends", "tags": ["export", "retries"], "valid_at": "2026-03-07T08:00:00Z", "source_trace": "notes:2"}
{"value": "the nightly export job retries a failed upload three times, five minutes apart, and pages the data team after the third failure on holidays", "tags": ["export", "retries"], "valid_at": "2026-04-03T08:00:00Z", "source_trace": "notes:3"}
```

Preview the import, import, preview the merges and merge:

```bash
loom memory import --file notes.jsonl --namespace <namespace> --agent <agent> --dry-run
loom memory import --file notes.jsonl --namespace <namespace> --agent <agent>
loom memory consolidate --namespace <namespace> --agent <agent> --min-age-seconds 0 --out clusters.json
loom memory consolidate --namespace <namespace> --agent <agent> --apply clusters.json --only <hash>
```

`<hash>` is the hash the preview printed for the cluster.

Publish the framework's report:

```python
async def publish_report(agent: Agent, source_uri: str, title: str, body: str) -> dict[str, Any]:
    # The report was written outside Loom, so its label is empty.
    return await agent.client.knowledge.upsert(
        {"source_uri": source_uri, "title": title, "content": body, "labels": []},
        idempotency_key=f"report:{source_uri}",
    )
```

A report written from what the run read through Loom sends no `labels`: it is written
with the run that read, and carries that run's reads.

Search for it and read it on a connection opened with
`?toolset=context&reply_chars=4000`. The `loom_search` arguments:

```json
{ "query": "<report title>", "namespace": "<namespace>", "top_k": 5 }
```

The `loom_fetch` arguments:

```json
{ "namespace": "<namespace>", "source_uri": "<source_uri>" }
```

Follow each reply's `cut.next` until `complete` is true and the `range` ends at
`body_total`.

## Ops and settings this guide names

| Name                             | Kind    | Where                 | Steps       |
| -------------------------------- | ------- | --------------------- | ----------- |
| `knowledge.source.list`          | op      | `loom_op`             | 1           |
| `search.query`                   | op      | `loom_search`         | 2, 3, 7, 11 |
| `knowledge.get`                  | op      | `loom_fetch`          | 2, 7        |
| `live.query`                     | op      | `loom_query`          | 2, 4        |
| `insights.query`                 | op      | `loom_op`             | 3           |
| `knowledge.query`                | op      | `loom_op`             | 3           |
| `live.source.add`                | op      | —                     | 4           |
| `live.source.set_spec`           | op      | `loom_op`             | 4           |
| `live.source.approve`            | op      | —                     | 4           |
| `live.source.list`               | op      | `loom_op`             | 4           |
| `memory.import`                  | op      | `loom_op`             | 5, 12       |
| `memory.consolidate`             | op      | `loom_op`             | 5           |
| `memory.consolidate_apply`       | op      | `loom_op`             | 5           |
| `knowledge.upsert`               | op      | `loom_op`             | 6, 12       |
| `identity.members_in`            | op      | `loom_op`             | 11          |
| `ops.capabilities`               | op      | `loom_op`             | 11, 12      |
| `run.begin`                      | op      | `loom_op`             | 12          |
| `knowledge.search`               | op      | `loom_op`             | 12          |
| `memory.set`                     | op      | `loom_memory_set`     | 12          |
| `memory.pin`                     | op      | `loom_op`             | 12          |
| `memory.bulk_set`                | op      | —                     | 12          |
| `knowledge.bulk_add`             | op      | `loom_op`             | 12          |
| `memory.link`                    | op      | `loom_op`             | 12          |
| `knowledge.add`                  | op      | `loom_op`             | 12          |
| `working_memory.set`             | op      | `loom_op`             | 12          |
| `working_memory.append`          | op      | `loom_op`             | 12          |
| `working_memory.replace`         | op      | `loom_op`             | 12          |
| `mcp_reply_max_chars`            | setting | —                     | 2           |
| `mcp_toolset`                    | setting | —                     | 2           |
| `identity_members_in_per_minute` | setting | —                     | 11          |
| `agent.tools`                    | SDK     | Python and TypeScript | 2           |
| `agent.client.knowledge.upsert`  | SDK     | Python                | 6           |
| `agent.with_audience`            | SDK     | Python and TypeScript | 11          |
| `agent.audience.check_members`   | SDK     | Python and TypeScript | 11          |
| `agent.coverage.asker_note`      | SDK     | Python and TypeScript | 11          |
| `membership_cache_s`             | SDK     | Python and TypeScript | 11          |
| `require_write_labels`           | SDK     | Python and TypeScript | 12          |
| `coalesce_sets`                  | SDK     | Python                | 12          |
| `loom memory import`             | command | SDK CLI               | 5           |
| `loom memory consolidate`        | command | SDK CLI               | 5           |
| `loom bot create`                | command | server CLI            | 8, 11       |
| `loom token create`              | command | SDK CLI               | 8           |
| `loom parity run`                | command | SDK CLI               | 9, 10       |
| `cut.next`                       | field   | `knowledge.get`       | 2, 7        |
| `query`                          | field   | `search.query`        | 3           |
| `top_k`                          | field   | `search.query`        | 3           |
| `sources`                        | field   | `search.query`        | 3           |
| `kinds`                          | field   | `search.query`        | 3           |
| `tags`                           | field   | `search.query`        | 3           |
| `order`                          | field   | `search.query`        | 3           |
| `match`                          | field   | `search.query`        | 3           |
| `contains`                       | field   | `search.query`        | 3           |
| `contains_whole`                 | field   | `search.query`        | 3           |
| `since`                          | field   | `search.query`        | 3           |
| `until`                          | field   | `search.query`        | 3           |
| `date`                           | field   | `search.query`        | 3           |
| `bodies`                         | field   | `search.query`        | 3           |
| `collapse_documents`             | field   | `search.query`        | 3           |
| `fields`                         | field   | `search.query`        | 3           |
| `format`                         | field   | `search.query`        | 3           |
| `source_uri`                     | field   | `knowledge.get`       | 3           |
| `chars`                          | field   | `knowledge.get`       | 3           |
| `lines`                          | field   | `knowledge.get`       | 3           |
| `doc_sets`                       | field   | `insights.query`      | 3           |
| `body_total`                     | field   | `knowledge.get`       | 7           |
| `range`                          | field   | `knowledge.get`       | 7           |
| `complete`                       | field   | `knowledge.get`       | 7           |
| `coverage.withheld`              | field   | `search.query`        | 7           |
| `coverage.legs`                  | field   | `search.query`        | 7           |
| `audience`                       | field   | `ops.capabilities`    | 11          |
| `write_labels`                   | field   | `ops.capabilities`    | 12          |
| `parent_run`                     | field   | `run.begin`           | 12          |
| `labels`                         | field   | `memory.set`          | 12          |
| `derived_from`                   | field   | `memory.set`          | 12          |
| `derived_from_run`               | field   | `memory.set`          | 8, 12       |
| `derived_from_complete`          | field   | `memory.set`          | 12          |
| `label_checked`                  | field   | `memory.set`          | 12          |
| `input_namespaces`               | field   | `memory.set`          | 12          |
| `merged_into_key`                | field   | `memory.set`          | 12          |

`Where` is the MCP tool an op is listed as on `?toolset=core+context` (`loom_op` when the
listing leaves it to `loom_op`, `—` when MCP does not serve it), the op whose input or
answer carries a field, the SDKs that have an SDK name (a member of the `Agent`, or an
option of its constructor), the command line a command belongs to, and `—` for a setting.

## Related

- [Headless bots](headless-bots.md)
- [Investigation agent memory](investigation-agent-memory.md)
- [Choose retrieval scope from the audience](audience-scoped-retrieval.md)
- [Bring a document corpus from another search system](bring-a-document-corpus.md)
- [Measure what an agent's reads cost](measure-agent-read-cost.md)
- [Runs](../features/runs.md)
- [MCP reference](../reference/mcp.md)
