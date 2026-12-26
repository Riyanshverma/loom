"""The examples of docs/guides/migrate-agent-framework.md, as the guide shows them.

    LOOM_BASE_URL=https://loom.example LOOM_API_KEY=… LOOM_ORG=acme \\
        python migrate_agent_framework.py

`publish_report` stores a report the framework wrote outside Loom with an empty label and
an idempotency key drawn from its address, so a retried run stores it once. `main`
registers a throwaway namespace (`py-example-*`) unless `LOOM_NAMESPACE` names one,
publishes one report twice there, checks that the second call stored nothing new and that
the report reads back whole, then deletes it. It exits 1 when a check fails.

The other functions need a bot and a deployment set up for them, so `main()` does not run
them:

- `answer_in_conversation` answers a chat conversation under the audience of the people
  who read it: the bot's group once every member is in it, and otherwise the open
  principal, for a public conversation, one with a member outside the group or a failed
  check; with no open principal, the asker alone. The shared post holds the hits alone;
  what the audience left out is told to the asker, or logged in a headless run.
- `stage_one` and `stage_two` are two stages of one workflow, each its own process: the
  second begins its run under the first's (`parent_run`), so what it writes carries what
  the first read. Each refuses a reply whose label was not checked.
- `answer_with_citations` links the answer's key to each item it cites, then stores the
  answer with them as `derived_from`, and links the key a merge stored it under too, so a
  person's erasure finds it through them.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from loom import Agent, LoomError
from loom.audience import choose_audience

TITLE = "Nightly export failures"
BODY = "\n\n".join(f"{n}. The upload of shard {n} failed once and was retried." for n in range(20))


async def publish_report(agent: Agent, source_uri: str, title: str, body: str) -> dict[str, Any]:
    # The report was written outside Loom, so its label is empty.
    return await agent.client.knowledge.upsert(
        {"source_uri": source_uri, "title": title, "content": body, "labels": []},
        idempotency_key=f"report:{source_uri}",
    )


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


class AudienceNotEnforced(RuntimeError):
    """A server that may serve a read for the bot alone answered: hold posting."""


# The servers (base URLs) that reported `audience: enforced`. A deployment never goes back,
# so later answers skip the read.
_ENFORCED: set[str] = set()


async def _require_audience(agent: Agent) -> None:
    server = agent.transport.base_url
    if server in _ENFORCED:
        return
    caps = await agent.client.ops.capabilities({})
    if caps.get("audience") != "enforced":  # a server of an older build ignores the audience
        raise AudienceNotEnforced("hold posting until every server enforces the audience")
    _ENFORCED.add(server)


async def _tell_withheld(agent: Agent, reply: Mapping[str, Any], delivery: Delivery) -> None:
    note = agent.coverage.asker_note(reply)
    if note is None:
        return
    if delivery.tell_asker is not None:
        await delivery.tell_asker(note)
        return
    withheld = reply["coverage"].get("withheld") or {}
    count = withheld.get("audience", 0) + withheld.get("label", 0)
    if count:
        delivery.log(f"withheld for the audience: {count}")
    else:  # a leg skipped or read in part for the audience counts no item
        delivery.log("withheld for the audience: a leg was narrowed")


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


def _ledger_line(found: Mapping[str, Any]) -> str:
    return "Read: " + ("; ".join(map(_title, found.get("results", []))) or "nothing")


def _title(hit: Mapping[str, Any]) -> str:
    # An untitled document is named by its address.
    return str(hit.get("title") or hit["source_uri"])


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


async def run(agent: Agent, source_uri: str) -> list[str]:
    failures: list[str] = []
    first = await publish_report(agent, source_uri, TITLE, BODY)
    if await publish_report(agent, source_uri, TITLE, BODY) != first:
        failures.append("the second publish answered other than the first")
    if first.get("label_checked") is not True or first.get("input_namespaces"):
        failures.append("the report was not stored with an empty label")
    doc = await agent.knowledge.get(source_uri)
    if doc is None or not doc.get("found"):
        return [*failures, "the report does not read back"]
    print(f"{source_uri}: revision {doc['revision']}, {len(doc['content'])} characters")
    if doc["revision"] != 1:
        failures.append(f"the report was stored {doc['revision']} times")
    if not doc.get("complete") or doc["content"] != BODY:
        failures.append("the report does not read back whole")
    return failures


async def main() -> int:
    org = os.environ.get("LOOM_ORG", "dev")
    named = os.environ.get("LOOM_NAMESPACE")
    namespace = named or f"py-example-{secrets.token_hex(3)}"
    source_uri = f"reports/nightly-export-{secrets.token_hex(3)}.md"
    async with Agent(org, namespace, "framework") as agent:
        # Register the example's new namespace. A namespace LOOM_NAMESPACE names
        # exists already: registering it would write "" over its owner. "" registers no
        # owner, which a server that requires a token accepts.
        if not named:
            await agent.call("namespace.register", {"owner_email": "", "kind": "bench"})
        try:
            failures = await run(agent, source_uri)
        finally:
            await agent.knowledge.bulk_delete([source_uri])

    for failure in failures:
        print(f"FAIL: {failure}")
    print("all checks passed" if not failures else f"{len(failures)} check(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
