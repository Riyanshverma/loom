# Choose retrieval scope from the audience

An agent host that answers in a conversation reads as the person who asked, and a reply
everyone in a shared conversation sees may still not draw on what only that person
reads: their own notes, or a collection shared with them alone. The host names who will
read the reply as the read's `audience`, and Loom serves only what both the person and
that audience may read. This guide gives the tokens that can send an audience, what Loom
does with one, and the checks that stay with the host. An end-user token cannot send
one: a host that signs end-user tokens computes the scope itself
([with an end-user token](#with-an-end-user-token)).

## 1. Resolve who asks and who reads the reply

| Part              | What it is                                                                                        | Who decides it                                                                                    |
| ----------------- | ------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| Requesting person | The subject of the token every Loom call of the request is sent with                              | The host's authenticated session                                                                  |
| Audience          | `user:<the person>` for a private conversation; a group, the whole org or anyone for a shared one | The host's own records of the destination                                                         |
| Permitted sources | What both the person and the audience may read                                                    | Loom, from grants ([reading for an audience](../architecture/sharing.md#reading-for-an-audience)) |

The agent is none of these. It holds no token and names no collection or audience.

The token reads as the person and is pinned to no user: the person's own session, or a
bot's delegation token that reads as them by their consent
([letting a bot read as a person](tokens-and-grants.md#letting-a-bot-read-as-a-person)).
A token pinned to one user's rows (`read_user_id`), an end-user token among them, is
refused 403 `audience_user_rows` under any audience but `user:<the person it reads as>`,
spelled as the request names that person (the token's subject, or
`X-Loom-On-Behalf-Of`), before the audience is looked up. An end-user token's subject is
no person of the org, so every audience narrows it and is refused. A trusted caller
acting for a person (`X-Loom-On-Behalf-Of`) by attribution reads under its own token's
roles, not as that person, so every audience narrows it too, `user:<the person>`
included. One registered `acting_for: strict` reads only what that person may read, so
`user:<the person>` narrows nothing, as for a delegation token. Either also reads the
bot's working namespace at the bot's role up to writer, though neither the person nor the
audience holds a grant there, and serves its rows only when both read each namespace of its
default label ([a bot's runs for people](../architecture/labels.md#a-bots-runs-for-people)).

## 2. Send every read of the request with the audience

The host sends the audience on each content read: in the op's `audience` field, or over
HTTP in the `X-Loom-Audience` header on the op endpoint and `GET /v1/knowledge.download`.
Over MCP it goes in each tool call's `audience` argument: an MCP request that sends the
header is refused (403 `audience_unsupported`), since one connection serves many turns,
and so is the header on any other route that verifies a bearer token, but `/v1/whoami`,
which reports it, and `/v1/health`. A `loom_search` that names no namespace is addressed
to one the audience reads: the person's own namespace when the audience reads it, else,
among the namespaces of the search's fan-out that both read, the one named after the
person, else the first of them, such as a collection the group reads; a namespace that
an admin role alone opens never counts. When the fan-out holds none of them, the search
is refused as having nothing to search. Every content
read of a token bound to an audience by its `aud_principal` claim is served for that
audience, and one that names another is refused (403 `audience_bound`). A field and a header that name different
audiences answer 400 `audience_conflict`.

| Destination                            | Audience                 | A read serves                                                                                                                                                                                |
| -------------------------------------- | ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A private conversation with the person | `user:<the person>`      | Everything the person reads: the audience narrows nothing                                                                                                                                    |
| A reply to one other person of the org | `user:<handle or email>` | What both people read                                                                                                                                                                        |
| A conversation of one group's members  | `group:<id>`             | What the person reads of the collections the group, `everyone` and `public` read, of the org-readable repositories, and of the repositories whose audience grants name the group or `public` |
| A conversation open to the whole org   | `everyone`               | What the person reads of the collections `everyone` and `public` read, of the org-readable repositories, and of the repositories whose audience grants name `public`                         |
| A reply anyone may read                | `public`                 | What the person reads of the collections `public` reads, and of the repositories whose audience grants name `public`                                                                         |

```http
POST /v1/knowledge.search
Authorization: Bearer <the person's token>
Content-Type: application/json

{"org": "acme", "namespace": "col-support", "query": "When is the renewal?", "audience": "group:support"}
```

Under any audience but the person, a read also leaves out the person's own collection,
the rows of any one user, documents mirrored under one person's access and live reads of
a connected account. A collection the person reads and the audience does not is refused
as one that does not exist, and dropped from a read over many, such as the search above
(`namespace_scope` defaults to `all_mine`). Once the audience costs a read a namespace,
each leg it searched answers `partial` with reason `audience`, so the answer does not
read as complete, and its summary names nothing the audience may not read. The documents
leg, and the memory leg of an `all_mine` search, count instead, in
`coverage.withheld.audience`, the candidates of the namespaces the audience cut that their
rankings held ahead of the last result served, and stay `searched` unless the audience
also cost them what no count covers: mirrored documents, or memories of one user. An
answer that lost nothing is complete for the audience. The count is for the host; the
summary never states it ([withheld and trimmed](../reference/read-envelope.md#withheld-and-trimmed)).

A code search over several repositories (`namespaces`, or `repo_group`) searches those
the audience reads and counts the matches of the rest in `coverage.withheld.audience`,
without naming them. Each repository's maintainers choose the audiences it is served to
([audience grants](../features/code-index/repositories.md#audience-grants)).

A live read (`live.query`, `loom_query` over MCP) runs a call only in a namespace both
the person and the audience read: a call to an operation in any other, or to one its spec
keeps to a role or a subject, answers `not_found`, as an operation that does not exist
does, and runs nothing. A call to a source that reads a person's account answers `skipped`
with reason `audience`, and its leg keeps the answer incomplete
([live queries](../features/live-queries.md#read-for-an-audience)).

The answer echoes the audience it was served for (`audience`): the spelling sent,
lower-cased and stripped, so `group:Support` answers `group:support`. Compare it with
what was sent case-insensitively. Once `ops.capabilities.audience` reads `enforced`, the
request ledger records the audience, a person under their login handle (`user:alice`),
never the address sent.

## 3. Bind the agent's tools to the request

The host exposes two tools, bound to one conversation. Their arguments are the whole
surface a prompt can reach:

| Tool            | Argument | Does                                                                                       |
| --------------- | -------- | ------------------------------------------------------------------------------------------ |
| `search`        | `query`  | `knowledge.search` with the conversation's audience; each passage comes back with a handle |
| `open_citation` | `handle` | `knowledge.get`, with the same audience, of a passage this conversation retrieved          |

A call with any other tool name or argument is refused before a request is made. So a
model cannot drop or change the audience, or ask for `namespaces: ["@me"]`, a `user_id`,
a `source_uri` in another collection, or a citation of another conversation. The wording
of a query changes nothing: the audience is set before the query is read.

Any other op the host exposes (`knowledge.list`, `search.query`, `memory.search`) needs
the same treatment: the host sets the token and the audience, and takes only the query
from the model.

## 4. Keep each conversation's state apart and check delivery

Reusing one agent for both conversations is safe only if nothing retrieved for one
reaches the other. The host keeps one state per person and destination: the passages
it retrieved and the handles it issued. Summaries and cached answers built from that
context belong in the same state, never in a store keyed by the person alone.

Before a reply leaves, the host checks four things and refuses the reply when one
fails:

1. Its target is the destination the audience was chosen for. A reply moved to another
   destination is a new request with a new audience.
2. The destination's readers are still the audience: it gained no reader outside it,
   and the host maps it to the same audience.
3. Every answer the reply drew on echoed that audience. An answer without the echo was
   served for the person alone ([the rollout](#refusals-and-the-rollout)).
4. Loom still answers a read of every passage's collection under the audience: the host
   reads one held document from each with the audience, and a refusal refuses the reply.

So a reply drafted before a member joined, or before a grant was revoked, does not
reach the conversation afterwards. When one of the last three checks fails, the host
also drops the passages the reply was drafted from, and the next request starts over
with the readers and the sources the destination has then.

Dropping the passages removes what the checks compare a draft with, so the state also
counts how many times its context was dropped. A draft carries the count it was
written under, and delivery refuses one whose count is no longer current: the same
draft sent again is refused again. A revoke that lands after the read of the fourth
check, or that the answering server process has not yet taken, is not seen by this
delivery: see [Limits](#limits).

## 5. Check each result's audience label before posting

Every search hit names who may read it in `audience_label`: each hit of every
`search.query` section, of `memory.search` and of `knowledge.search`, each memory a
`memory.ask` answer lists, and every `knowledge.get` answer
([result labels](../architecture/security.md#result-labels)). A document hit also says
in `machine_authored` whether a bot or an agent wrote its text. Over MCP the tool
result's `_meta.ifc.items` lists the label of each item the reply serves
([result `_meta`](../reference/mcp.md#result-_meta)).

Read under an audience, a label the namespace's grants decide (`members`, `labelled`,
`restricted:<namespace>`) reads as that audience: `group:support` as the request spelled
it, `internal` for `everyone`, `public` for `public`. Loom served the hit because the
audience may read it. A hit of another org, such as an issue of a tracker the checkout's
repository names, never reads as the audience, and one that all of that org's members
read reads `members`, not `internal`. A row of one user, the caller's private note, a
past-session turn only its writers may read and a live hit read `personal`. Before a
reply leaves, the host checks the items it drew on against the audience it posts to:

- `public` may be posted anywhere, and `internal` to any audience inside the org;
- `group:<id>` and `user:<person>` only to that audience, compared case-insensitively;
- `members`, `restricted:<namespace>`, `personal`, `item_access`, `labelled` and
  `unknown` only to the person who asked;
- an item with no label, from a server that does not label, as `unknown`.

The SDKs apply these rules: `within(label, audience)` answers for one label, and
`postable(results, audience)` splits a `search.query`, `memory.search` or
`knowledge.search` answer, a list of hits (the Python SDK's `memory.search` and
`knowledge.search` results among them) or `_meta.ifc.items` into the items to keep and
those to refuse. It reads every hit of every section, the caller's private notes and a
duplicate check's closest and nearest issues among them. A hit without its own label
reads its section's `audience_label`, and a row of a live source's operation, which
carries none, is refused. Both refuse the labels of the third line for every audience,
`user:<the person>` included: a reply to the person who asked alone needs no check. An
answer asked with `format: "table"` holds rows, not hits: `postable` raises for it, so
check an answer in its object form.

```python
from loom import postable

# `reader` reads as the person who asked (section 1).
async with reader.with_audience("group:support"):
    answer = await reader.call("search.query", {"query": question})
kept = postable(answer, "group:support").kept
```

A reply that draws on an item the destination may not see is dropped, or drafted again
without it. `machine_authored: true` marks text a program wrote: a host that quotes it says
so. Reads outside search, such as `memory.get_by_id` and the list ops, carry no label per
item, so a bot posts from search results.

Then, before posting a reply the host drafted itself, it checks the text with
`content.screen`, naming the destination. The screen finds email addresses, phone numbers,
payment card numbers and the terms the org's admins keep out of shared conversations
([outbound screen](../features/memory/conflicts-and-refusal.md#outbound-screen)). It
answers `pass` (post the text), `redact` (post `redacted`, where each span reads
`[removed: <kind>]`) or `block` (post nothing). A 503 `screen_unavailable` means the
screen could not run: post nothing, and retry after `retry_after_s`.

```python
check = await reader.call("content.screen", {"text": reply, "destination": "group:support"})
if check["verdict"] != "block":
    await post(check["redacted"])
```

## A bot before and after the person consents

A bot registered to read as people with their consent reads for a person who has not
consented yet with its own token and `user:<the person>` as the audience: it serves what
both the bot's roles and the person reach, as for any bot. The reply's coverage then says
`delegation: "absent"`: the read was served with the bot's own token, under no consent of
the person's. It says how the read was served, not whether a consent exists, so a host
that holds no consent for the person can show them the consent link, and one that holds a
consent reads with the person's delegation token instead, whose replies carry no such key.

A consent can be bound to the audiences the bot's replies reach
([a consent bound to audiences](tokens-and-grants.md#a-consent-bound-to-audiences)): each
delegation token then carries one of them as its `aud_principal`, every read with it is
served for that audience, and a read naming another is refused 403 `audience_bound`. A
person holds one consent per bot, and approving a new link replaces its audiences, so a
bot that answers the same person in a team channel and in a private conversation asks for
one consent bound to the channel's group and reads with that token for both replies. Its
own-token reads for the person are still marked `absent`; offering the link again for them
would replace the bound consent with one that names no audience. The SDKs keep one token
per person and audience (`token_for(person, audience="group:support")`).

## What Loom enforces and what the host does

| Check                                                                                               | Enforced by                                                  |
| --------------------------------------------------------------------------------------------------- | ------------------------------------------------------------ |
| The token names one person; no header or body field names another                                   | Loom ([identity](../architecture/sharing.md#identity))       |
| A read under an audience serves what both the person and the audience may read, and no more         | Loom                                                         |
| It leaves out the person's own collection, a user's rows, mirrored documents and connected accounts | Loom                                                         |
| A revoked grant or a removed group member stops reading within the grant poll                       | Loom ([consistency](../architecture/sharing.md#consistency)) |
| Each answer echoes the audience it was served for                                                   | Loom                                                         |
| Each search hit and document fetch names its audience label                                         | Loom                                                         |
| Which audience a destination's readers are                                                          | Host                                                         |
| Every read of a request carries that audience                                                       | Host                                                         |
| The agent's tool arguments cannot name a collection, a user, an audience or a search scope          | Host                                                         |
| Retrieved text stays in the conversation it was retrieved for                                       | Host                                                         |
| A reply goes to the destination its audience was chosen for                                         | Host                                                         |
| A reply draws only on items whose audience label fits its destination                               | Host                                                         |
| A reply is dropped when its destination gained a reader or an answer lacks the echo                 | Host                                                         |

Loom knows the audience a read names, never who is in a conversation. The second half of
the table is a convention of the host, not a disclosure guarantee of the server: see
[Limits](#limits).

## The assistant under an audience

`assistant.ask` and the chat route answer under an audience, sent as on any other read:
the op's `audience` field, the chat route's `loom.audience`, the `X-Loom-Audience`
header or the token's claim. The answer reads only the namespaces of its set that the
audience reads too. A namespace the request names outside the audience is left out,
counted in `namespaces_unread_count` with every other name left out, and never named.
Under an audience that narrows the read, the answer reads no mirrored document, no
personal collection and no one user's rows, and offers its model no tool the audience's
gate refuses. Each answer echoes `audience`, `namespaces_read` and
`namespaces_unread_count` ([answer sets](../architecture/answer-sets.md#audiences)).

With `outbound_screen_enabled`, an answer whose audience reaches past its asker is
screened before its first byte leaves, and withheld, with `screen_withheld` set, when the
screen blocks it or cannot run
([outbound screen](../features/memory/conflicts-and-refusal.md#outbound-screen)). Such an
answer needs no `content.screen` call of its own.

`ops.capabilities.assistant_audience` reads `enforced` on a replica that answers under
an audience. During an upgrade, a replica of the previous release reads `unsupported`
and refuses an audience, 403 `assistant_audience_unsupported`, and until every live
replica reads an audience-bound token this release refuses one 503 `rollout_incomplete`
(below). Both refuse before the answer starts and write no text: ask again once the
rollout ends.

## Refusals and the rollout

| Answer                          | When                                                                                                                                                                                                                                             | What the host does                                                                        |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------- |
| 422 `audience_unresolved`       | The audience names no group of the org with a member or no person of the org, or Loom could not read its members, in the same words                                                                                                              | Post nothing to that audience; check the spelling                                         |
| 403 `audience_user_rows`        | The read names a user's rows (`user_id`, `read_scope` `own_session`), or its token is pinned to one user and the audience is not `user:<the person it reads as>`                                                                                 | Send it without them; for an end-user token, [compute the scope](#with-an-end-user-token) |
| 403 `audience_unsupported`      | An op such as `memory.record.query` under an audience that narrows, a route that verifies a bearer token, other than the op endpoint and the download, called with a bound token or the header, or any MCP request that sends the header         | Send it without the audience, or through an op or MCP tool call that takes one            |
| 503 `rollout_incomplete`        | `assistant.ask` or the chat route under an audience, while a live replica does not read an audience-bound token                                                                                                                                  | Ask again after `retry_after_s`, or without the audience                                  |
| 400 `audience_required`         | A bot registered with `require_audience` sent a call that answers content (a write such as `memory.set`, and `assistant.ask`, included) and names no audience; a grants-only bot's call that answers content is refused first, whatever it names | Send the audience on every call that answers content                                      |
| 503 `audience_directory_unread` | Loom could not read the namespace directory, or the repositories' audience grants, that decide which repositories the audience reads, and served nothing                                                                                         | Resend the read after `retry_after_s`; the answer is `retryable`                          |

`ops.capabilities.audience` reads `pending` until every live server process narrows a
read by its audience, then `enforced`. While it reads `pending`, a replica of the
previous build may serve a read for the person alone: it names the field in
`ignored_args`, does not read the header and echoes nothing. Check the echo on every
answer.

## Clients that carry the audience

The Python and TypeScript SDKs and the CLI send the audience as the `X-Loom-Audience`
header on every op call and check the echo for you: a content answer that names
`audience` in `ignored_args`, or that does not echo it, raises `NotAppliedError`
(`loom call` exits 1), so an answer served for the person alone never reads as one kept
to the audience. The Ruby, Rust and Go SDKs take no audience option: they check the echo
the same way for an `audience` field the call sends. A download echoes the audience in
its `X-Loom-Audience` response header, and the Python SDK and `loom call` check that
header the same way. An op that answers no content ignores the header, and the routes
outside the op endpoint that answer no content (accounts, admin routes, the evidence
pack, uploads) refuse it, while `/v1/health` answers a request that carries it as an
anonymous one, so the clients send it to none of them. MCP refuses the header too, so
the SDKs' toolset helpers send the audience as the `audience` argument of each call of an
op that answers content and check the echo the same way.

| Client         | Names the audience                                                                                                                                                |
| -------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Python SDK     | `Agent(..., audience="group:support")`, else `LOOM_AUDIENCE`; for a block of calls, `with agent.with_audience(...)`                                               |
| TypeScript SDK | `new LoomClient({ audience: "group:support" })`, else `LOOM_AUDIENCE`; for a block of calls, `agent.withAudience(audience, fn)`, and for one call `opts.audience` |
| CLI            | `loom call` and `loom docs` with `--audience group:support`, else `LOOM_AUDIENCE`                                                                                 |
| SDK toolsets   | `agent.tools(toolset=...)` sends the Agent's audience as the argument of each call of an op that answers content                                                  |
| MCP            | The `audience` argument of a content tool; MCP refuses the header                                                                                                 |
| Raw HTTP       | The `X-Loom-Audience` header, or the op's `audience` field, and the echo checked here                                                                             |

The listed MCP tool schemas leave `audience` out, so a model does not choose one; the
host that drives the tools passes it by name, and `loom_op`'s help rows list it.

A raw HTTP client does the SDKs' checks itself: it treats an answer without the echo (for
a download, the response header), or with `audience` in `ignored_args`, as not served for
the audience, and reads
`ops.capabilities.audience` before it relies on a replica narrowing the read.

A bot whose every answer reaches other people is registered with `require_audience`
(`loom bot create --require-audience`). Its every call that answers content and names no
audience, a write such as `memory.set` included since its answer carries excerpts of
related memories, is refused 400 `audience_required` before anything is read, and the
watch stream, which takes no audience, refuses its token 403 `audience_unsupported`; a
bot that is grants-only too is refused as grants-only first on both. `assistant.ask`
and the chat route answer 400 `audience_required` without an audience, and with one
answer for it ([the assistant under an audience](#the-assistant-under-an-audience)). MCP's startup instructions, `loom` prompt, primer resource and
`loom_activate` serve the bot without its profile. `bots.create` sets the flag once
every replica refuses such calls; until then it answers 422 naming the migration it
waits for.

## Choosing an audience

A bot that answers in a chat platform picks the audience for each conversation. A public
conversation is answered for an open principal, such as `everyone` inside the org. A
private one is answered under a group only when everyone in it is a member: the bot asks
Loom with `identity.members_in`, which takes the group and the conversation's members and
answers `all_members` (true only when every person is a Loom identity in the group) and
`unresolved` (how many named no single Loom identity). It names no person and no group.

The bot is registered for the groups it may check, with
`loom bot create ... --audience-groups group:support` (repeatable) or `audience_groups`
on `/v1/admin/bots.create`, and checks with its own token, acting for no one. Any other
caller, a group the bot is not registered for, and a group that does not exist all get
the same 403 `AUTH_INSUFFICIENT` (`group_not_registered`), so a check never tells whether
a group exists. Each caller's checks, refused ones included, are a burst of
`LOOM_IDENTITY_MEMBERS_IN_PER_MINUTE` (default 60), then that many a minute; past it 429.
Every server copy holds its share of both, never under one check, so a bot whose checks
all reach one copy is refused once that copy's share is spent
([rate limits](../reference/http-api.md#rate-limits)). A membership, the bot's row or the
limiter that cannot be read answers 503, never an answer. A person matches under any
verified spelling of their account: the handle, or any verified email of it. An address
that two accounts verified may be either person, so it counts as unresolved, even when
one of the accounts is in the group. A person's
[verified alias](../features/knowledge.md#a-persons-email-aliases) names the person, who
then matches under those same spellings: a group that lists only the alias's address does
not hold the person, as the namespace grant check ties a person's accounts alone. A check
takes 1 to 1,000 persons and reads the directory in at most three statements for the
whole list, so a long list costs about what a short one does. A larger conversation
splits its members into several checks and is answered under the group only when every
check answers `all_members`; else it is answered under the open principal.

The SDKs do the rest:

```python
from loom import LoomError, choose_audience

# `bot` holds the bot's own token; `reader` reads as the person who asked (section 1).
try:
    members_ok = await bot.audience.check_members("group:support", conversation_members)
except LoomError:
    members_ok = None  # a failed check admits nothing
audience = choose_audience(
    group="group:support",
    members_ok=members_ok,
    open_principal="everyone",
    conversation_public=False,
)
if audience is None:
    ...  # no open principal: answer the asker alone, in private
else:
    async with reader.with_audience(audience):
        reply = await reader.call("context.pack", query=question)
    if note := reader.coverage.asker_note(reply):
        ...  # tell the asker, in private, that sources were left out
```

- `check_members` keeps an answer for `membership_cache_s` (an Agent option, 0 to 600
  seconds, default 600) for the exact set of members asked: a newcomer changes the set,
  so the next reply is checked again. A refused or failed check is never kept.
- `choose_audience` answers `open_principal` for a public conversation, the group when
  `members_ok` is true, and `open_principal` otherwise, a failed check (None) included.
  None means answer the asker alone. The SDK names no open principal itself.
- `with_audience` sends the audience wherever the Agent's own `audience` goes (its op
  calls, downloads and the assistant's chat) inside the block, a `with` or `async with`
  block, and requires its echo. Concurrent tasks keep their own blocks, and the innermost
  block wins.
- `coverage.asker_note` returns `loom.WITHHELD_FOR_AUDIENCE` when the reply left out
  something the asker can read because of the audience (`coverage.withheld` counts
  `audience` or `label` items, or a leg answered `skipped` or `partial` with reason
  `audience`), else None.

The TypeScript SDK has the same names in camelCase: `agent.audience.checkMembers`,
`chooseAudience({ group, membersOk, openPrincipal, conversationPublic })`,
`agent.withAudience(audience, (scoped) => ...)`, which runs the callback with an Agent
whose calls carry the audience, and `agent.coverage.askerNote(reply)`.

## With an end-user token

An end-user token (`LOOM_JWT_END_USER_ISSUERS_JSON`) names one person as `user:<id>` and
is pinned to that user's rows, so Loom refuses it under an audience. A host that signs
one for each request picks the collections a reply may draw on itself, and sends them as
the search's scope.

The pattern is runnable:
[`sdk/python/examples/audience_scoped_retrieval.py`](../../sdk/python/examples/audience_scoped_retrieval.py)
asks one question in a private conversation and in a shared one, and checks the context
each reply gets without calling a model.

A reply may draw on a collection when both hold:

1. The destination's readers may all see it. The host keeps, for each destination, its
   members and the collections they share. A private conversation has one member, so
   everything that person reads is in scope, their personal collection included.
2. The requesting person may read it. The host asks Loom with `collection.list`, called
   as the person.

The host passes the result to `knowledge.search` as `namespace` and `namespaces`, which
search those collections and no others. It never sends `namespace_scope: "all_mine"`
for a shared destination: that widens the search to everything the person reads.
One call takes `namespace` and at most 100 `namespaces`, so the example searches a
wider scope in batches of 101: each batch returns its top passages in Loom's ranking,
and the example keeps the nearest of those.

```python
async def scope(self, person: str, destination: str) -> list[str]:
    where = self.destinations.get(destination)
    if where is None or person not in where.members:
        return []
    ...  # `readable`: collection.list as the person
    where = self.destinations.get(destination)  # again: it may have changed meanwhile
    if where is None or person not in where.members:
        return []
    if where.private:
        return sorted(readable)
    return [ns for ns in where.sources if ns in readable and not readable[ns]]
```

A destination the host cannot resolve, or one it does not know the person to be in,
gets an empty scope and no search. The tools of section 3 and the checks of section 4
apply with this scope in place of the audience: the tools search the scope, a search
that finds a held passage's collection out of it drops the context, and the third check
becomes that every passage's collection is still in the scope, computed again at
delivery. `collection.list` can still name a collection for a moment after its grant is
revoked, so the listing alone never passes a reply: the read of the fourth check comes
after it.

### What the example checks

1. The private request gets the person's note and both shared collections.
2. The shared request gets the destination's collection, not the note and not the other
   team's collection.
3. Six tool calls that try to widen the scope are refused, a query that asks for
   private notes changes nothing, and a private reply is not delivered to the shared
   conversation.
4. An unknown destination, and one the person is not known to be in, get no passage.
5. After `grants.revoke`, the shared request gets no passage, its earlier citation no
   longer opens, and a reply drafted before the revoke is not delivered.

`tests/unit/test_sdk_example_audience_scoped_retrieval.py` runs them against a scripted
server, and `tests/integration/test_sdk_example_audience_scoped_retrieval.py` against a
live one.

## Limits

- **An end-user token cannot be held to a destination.** It carries no namespace or
  audience claim ([what it may name](../architecture/sharing.md#identity)) and is refused
  under an audience, so a token signed for a shared request reads everything its person
  reads, `@me` included. The narrowing is the host's choice of `namespaces` on each
  call. Keep the token and the signing key in the host: a tool environment that holds
  either one is not bound by this pattern. Token verification reads no
  [claim that caps an end-user token at named collections](https://github.com/ClickHouse/loom/issues/6684),
  which would move the narrowing into Loom.
- **An audience narrows the read that names it.** The person's token sent without one
  reads everything the person reads; only a token bound by `aud_principal` carries its
  audience into every read. Keep the person's token in the host.
- **A scoped Loom token is held to its collections, for a different identity.** A token
  minted with `loom mint-token --namespace-role <collection>=viewer` reads a collection
  only when its claim names it and its subject holds a grant there: a call that names
  another collection the subject holds a grant on is 403. A host that must hand a
  credential to the agent can mint one per destination for a service account granted
  that destination's collections. Loom then enforces the destination's sources, and the
  check that the requesting person may read them moves to the host.
- **A new collection, a grant or a revoke is not instant everywhere.** The server
  process that takes it applies it at once; another process within
  `LOOM_ACL_WATERMARK_POLL_SECONDS`.
- **Membership is the host's.** Loom reads a group's members, never a conversation's: the
  host says who is in it, and `identity.members_in` only says whether they are all
  members of the group the bot names. When the host cannot confirm who reads a
  destination, the request gets no context.

## Where to use it

- `identity.members_in`
  ([reference](../reference/operations/identity.md#identitymembers_in)): a bot registered
  with `--audience-groups` checks a private conversation's members before it posts under a
  group audience, with `agent.audience.check_members` or
  `loom call identity.members_in group=group:<id> persons:='["ada@example.com"]'`, or over
  MCP through `loom_op`; no dashboard page calls it.

## Related

- [Sharing knowledge](../architecture/sharing.md#reading-for-an-audience): the audience
  rules, collections, grants, end-user tokens.
- [Letting a bot read as a person](tokens-and-grants.md#letting-a-bot-read-as-a-person)
  and [acting for a service's end users](tokens-and-grants.md#act-for-a-services-end-users).
- [Knowledge](../features/knowledge.md#searching): `knowledge.search` and its scope fields.
- [Errors](../reference/errors.md): each refusal's reason and next step.
