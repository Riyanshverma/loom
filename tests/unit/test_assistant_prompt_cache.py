"""The answer loop sends a byte-stable prefix, the same tools in the same order and then a
system block of instructions alone, and marks it cacheable on the routes that take
explicit markers: `cache_control` on the anthropic route, cache points on the bedrock
route. The first answer on a prefix writes the provider's cache while the others wait for
its response to begin, and the answer's ledger row carries its cache reads and writes."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import struct
import zlib
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

import httpx
import pytest

from server.assistant.app import agent, ledger_facts, prompt_cache, routes, runtime, tools
from server.assistant.domain import context, corpus_context, instructions
from server.core import request_work, ttl_cache
from server.llm import agent as model
from server.llm import agent_bedrock, agent_http, traits
from server.llm.billing import Usage
from server.llm.customer import Customer
from server.observability import cost_accumulator
from server.observability.event_args import request_work_columns
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit._assistant_script import ScriptedModel, Turn, passing_check, run_answer, unlabelled
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.test_assistant_authorization import HEADERS, ROUTE
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture

ABSTAIN = "Nothing stored in Loom answers this."
QUESTION = "What is our deployment policy?"
# A reply body of the anthropic route: SSE frames.
Reply = Callable[[dict[str, Any]], bytes]


@pytest.fixture(autouse=True)
def answering(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answers on the anthropic, bedrock or openai route, offline: every tool call answers
    no results, and each test has learned traits of its own. The gate's prefixes are a
    process cache, which every test starts empty."""
    for name, value in {
        "assistant_enabled": True,
        "assistant_provider": "anthropic",
        "assistant_model": "claude-haiku-4-5",
        "assistant_price_model": "claude-haiku-4-5",
        "assistant_max_context_bytes": 200_000,
        "assistant_max_tokens": 1_000_000,
        "assistant_answer_ceiling_usd": 5.0,
        "anthropic_base_url": "https://provider.invalid",
        "openai_base_url": "https://provider.invalid/v1",
        "bedrock_region": "us-east-1",
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)
    monkeypatch.setattr(traits, "_TRAITS", {})

    async def affordable(*_: Any) -> None:
        return None

    async def no_results(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"results": []}

    async def customer() -> Customer:
        return Customer()

    async def bearer(key: str, url: str) -> str:
        return "fixture-key"

    async def signed(payload: dict[str, Any], headers: dict[str, str]) -> tuple[str, bytes, dict]:
        body = json.dumps({k: v for k, v in payload.items() if k != "modelId"}).encode()
        return "https://bedrock.invalid/model/m/converse-stream", body, {}

    monkeypatch.setattr(runtime, "_afford", affordable)
    monkeypatch.setattr(tools.Tools, "_request", unlabelled(no_results))
    monkeypatch.setattr(agent_http.customer, "require", customer)
    monkeypatch.setattr(agent_http.gateway, "bearer", bearer)
    monkeypatch.setattr(agent_http, "provider_key", lambda _: "fixture-key")
    monkeypatch.setattr(agent_bedrock, "_signed_request", signed)
    monkeypatch.setattr(agent_bedrock, "refuse_off_gateway", lambda _url: None)


# ---- provider wires


def _sse(frames: Sequence[dict[str, Any]]) -> bytes:
    return "".join(f"data: {json.dumps(f)}\n\n" for f in frames).encode()


def _anthropic(*, call: str = "", key: str = "", read: int = 0, write: int = 0) -> bytes:
    """One anthropic turn: a tool call of `call` for `key`, else the abstention."""
    usage = {
        "input_tokens": 100,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": write,
    }
    if call:
        block = {"type": "tool_use", "id": f"toolu-{key}", "name": call, "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps({"memory_key": key})}
        stop = "tool_use"
    else:
        block, delta, stop = (
            {"type": "text", "text": ""},
            {"type": "text_delta", "text": ABSTAIN},
            "end_turn",
        )
    return _sse(
        [
            {"type": "message_start", "message": {"usage": usage}},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop},
                "usage": {"output_tokens": 10},
            },
            {"type": "message_stop"},
        ]
    )


def _event(kind: str, data: dict[str, Any]) -> bytes:
    """One frame of a Converse event stream."""

    def header(name: str, value: str) -> bytes:
        return (
            bytes([len(name)])
            + name.encode()
            + b"\x07"
            + struct.pack(">H", len(value))
            + value.encode()
        )

    headers = header(":message-type", "event") + header(":event-type", kind)
    payload = json.dumps(data).encode()
    prelude = struct.pack(">II", len(headers) + len(payload) + 16, len(headers))
    body = prelude + struct.pack(">I", zlib.crc32(prelude)) + headers + payload
    return body + struct.pack(">I", zlib.crc32(body))


def _bedrock(*, call: str = "", key: str = "") -> bytes:
    """One bedrock turn: a tool call of `call` for `key`, else the abstention."""
    if call:
        start = {"toolUse": {"toolUseId": f"tooluse-{key}", "name": call}}
        frames = [
            ("contentBlockStart", {"contentBlockIndex": 0, "start": start}),
            (
                "contentBlockDelta",
                {
                    "contentBlockIndex": 0,
                    "delta": {"toolUse": {"input": json.dumps({"memory_key": key})}},
                },
            ),
            ("contentBlockStop", {"contentBlockIndex": 0}),
            ("messageStop", {"stopReason": "tool_use"}),
        ]
    else:
        frames = [
            ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": ABSTAIN}}),
            ("contentBlockStop", {"contentBlockIndex": 0}),
            ("messageStop", {"stopReason": "end_turn"}),
        ]
    usage = {"usage": {"inputTokens": 100, "outputTokens": 10}}
    events = [("messageStart", {"role": "assistant"}), *frames, ("metadata", usage)]
    return b"".join(_event(kind, data) for kind, data in events)


def _openai() -> bytes:
    """One openai turn: the abstention."""
    usage = {"input_tokens": 100, "output_tokens": 10}
    return _sse(
        [
            {"type": "response.output_text.delta", "output_index": 0, "delta": ABSTAIN},
            {"type": "response.completed", "response": {"status": "completed", "usage": usage}},
        ]
    )


def _three_turns(provider: str) -> list[bytes]:
    """Two tool turns, then the answer: three model requests after the host's reads."""
    turn = _anthropic if provider == "anthropic" else _bedrock
    return [
        turn(call="loom_memory_get", key="deploy/window"),
        turn(call="loom_memory_get", key="deploy/freeze"),
        turn(),
    ]


class Provider:
    """The model endpoint: records each request body and answers it with `reply`, its
    headers after `delay` seconds and its body `body_s` seconds later; a reply that is an
    exception fails the request before its headers."""

    def __init__(
        self,
        reply: Reply | Sequence[bytes | BaseException],
        delay: float = 0.0,
        body_s: float = 0.0,
    ) -> None:
        self.reply = reply
        self.delay, self.body_s = delay, body_s
        self.bodies: list[dict[str, Any]] = []
        self.sent_at: list[float] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        self.sent_at.append(asyncio.get_running_loop().time())
        if callable(self.reply):
            got: bytes | BaseException = self.reply(body)
        else:
            got = self.reply[len(self.bodies) - 1]
        await asyncio.sleep(self.delay)
        if isinstance(got, BaseException):
            raise got
        return httpx.Response(200, content=self._later(got))

    async def _later(self, body: bytes) -> AsyncIterator[bytes]:
        await asyncio.sleep(self.body_s)
        yield body


async def _answer(question: str = QUESTION, *, asker: str = "viewer") -> agent.State:
    state = agent.State()
    async for _ in agent.run(
        "acme",
        "acme-handbook",
        "answer-token",
        asker,
        [{"role": "user", "content": question}],
        state,
        reader_digest="reader",
        check=passing_check,
    ):
        pass
    return state


def _answers(
    monkeypatch: pytest.MonkeyPatch,
    provider: Provider,
    *questions: str,
    asker: str = "viewer",
    together: bool = False,
    clock: ManualClock | None = None,
) -> list[agent.State | BaseException]:
    """Ask each question on the configured route through `provider`, one after another,
    or all at once when `together`, on `clock` when given."""

    async def scenario() -> list[agent.State | BaseException]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            monkeypatch.setattr(agent_http, "get_model_client", lambda: http)
            monkeypatch.setattr(agent_bedrock, "get_model_client", lambda: http)
            loop = asyncio.get_running_loop()
            with idle_time(loop, clock) if clock else contextlib.nullcontext():
                if together:
                    return list(
                        await asyncio.gather(
                            *(_answer(q, asker=asker) for q in questions), return_exceptions=True
                        )
                    )
                return [await _answer(q, asker=asker) for q in questions]

    return asyncio.run(scenario())


# ---- markers


@pytest.mark.parametrize(
    ("ttl", "refused", "marker"),
    [
        ("5m", False, {"type": "ephemeral"}),
        ("1h", False, {"type": "ephemeral", "ttl": "1h"}),
        # A model that refused the lifetime is sent the provider's default.
        ("1h", True, {"type": "ephemeral"}),
    ],
)
def test_the_anthropic_route_marks_the_system_block_and_the_last_message(
    monkeypatch: pytest.MonkeyPatch, ttl: str, refused: bool, marker: dict[str, str]
) -> None:
    monkeypatch.setattr(settings, "assistant_prompt_cache_ttl", ttl)
    if refused:
        traits.traits(settings.assistant_model).refused.add(traits.CACHE_TTL_FIELD)
    provider = Provider(_three_turns("anthropic"))
    _answers(monkeypatch, provider, QUESTION)
    for body in provider.bodies:
        (system,) = body["system"]
        assert system["cache_control"] == marker
        assert body["messages"][-1]["role"] == "user"
        assert body["messages"][-1]["content"][-1]["cache_control"] == marker
        # Two breakpoints: the tools are cached with the system block, never marked.
        assert "cache_control" not in json.dumps(body["tools"])
        assert json.dumps(body).count('"cache_control"') == 2


def test_the_bedrock_route_ends_the_system_block_and_the_last_message_with_a_cache_point(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    point = agent_bedrock.cache_point({"type": "ephemeral"})
    assert point == {"cachePoint": {"type": "default"}}
    messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "q"}]
    body = agent_bedrock.converse_body(messages, [], 100, point)
    assert body["system"] == [{"text": "rules"}, point]
    assert body["messages"][-1]["content"] == [{"text": "q"}, point]
    assert agent_bedrock.cache_point({"type": "ephemeral", "ttl": "1h"}) == {
        "cachePoint": {"type": "default", "ttl": "1h"}
    }
    assert agent_bedrock.cache_point(None) is None
    assert agent_bedrock.converse_body(messages, [], 100)["system"] == [{"text": "rules"}]

    monkeypatch.setattr(settings, "assistant_provider", "bedrock")
    monkeypatch.setattr(settings, "assistant_model", "bedrock:explicit.profile")
    provider = Provider(_three_turns("bedrock"))
    _answers(monkeypatch, provider, QUESTION)
    assert len(provider.bodies) == 3
    for sent in provider.bodies:
        assert sent["system"][-1] == point and sent["messages"][-1]["content"][-1] == point


@pytest.mark.parametrize("route", ["anthropic", "bedrock"])
def test_caching_off_sends_no_marker(monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    # No answer waits either: test_answers_on_one_prefix_wait_for_the_first_ones_response.
    monkeypatch.setattr(settings, "assistant_prompt_cache", False)
    if route == "bedrock":
        monkeypatch.setattr(settings, "assistant_provider", "bedrock")
        monkeypatch.setattr(settings, "assistant_model", "bedrock:explicit.profile")
    provider = Provider(_three_turns(route))
    _answers(monkeypatch, provider, QUESTION)
    assert len(provider.bodies) == 3
    for body in provider.bodies:
        assert "cache_control" not in json.dumps(body) and "cachePoint" not in json.dumps(body)


# ---- a stable prefix


def test_the_tools_are_byte_identical_on_every_turn_and_for_every_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = Provider(_three_turns("anthropic"))
    _answers(monkeypatch, provider, QUESTION)
    assert len({json.dumps(body["tools"]) for body in provider.bodies}) == 1
    # Two questions the host plans different reads for offer the same tools and system.
    other = Provider([_anthropic(), _anthropic()])
    _answers(monkeypatch, other, "How many memories wait?", "Who wrote the refund policy?")
    first, second = other.bodies
    assert (
        json.dumps(first["tools"])
        == json.dumps(second["tools"])
        == json.dumps(provider.bodies[0]["tools"])
    )
    assert first["system"] == second["system"]


def test_descriptors_are_never_mutated(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []
    describe = tools.Tools.descriptors

    def descriptors(self: tools.Tools, names: Any) -> list[dict[str, Any]]:
        out = describe(self, names)
        built.append((out, copy.deepcopy(out)))
        return out

    monkeypatch.setattr(tools.Tools, "descriptors", descriptors)
    provider = Provider(_three_turns("anthropic"))
    _answers(monkeypatch, provider, QUESTION)
    # Built once per answer, from the one roster, and unchanged after every turn sent it.
    ((sent, before),) = built
    assert sent == before and len(provider.bodies) == 3
    assert {OPERATIONS_BY_NAME[op].mcp_tool_name for op in context.ROSTER} >= {
        t["function"]["name"] for t in sent
    }


def test_the_asker_line_opens_the_question_and_leaves_the_system_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    viewer, admin = Provider([_anthropic()]), Provider([_anthropic()])
    _answers(monkeypatch, viewer, QUESTION, asker="Loom: a token whose role is viewer.")
    _answers(monkeypatch, admin, QUESTION, asker="Loom: a token whose role is admin.")
    ((v,), (a,)) = (viewer.bodies, admin.bodies)
    assert v["system"] == a["system"]
    # No catalogue is served here, so the block says it could not be read.
    offered = {t["name"] for t in v["tools"]}
    named = {op: OPERATIONS_BY_NAME[op].mcp_tool_name for op in context.ROSTER}
    instructed = instructions.for_tools({op: n for op, n in named.items() if n in offered})
    assert v["system"][0]["text"] == f"{instructed}\n\n{corpus_context.CATALOGUE_UNREAD}"
    question, now = v["messages"][0]["content"][0]["text"].rsplit("\n\n", 1)
    assert question == f"Caller context: Loom: a token whose role is viewer.\n\n{QUESTION}"
    assert now.startswith("Current time: ")


# ---- the provider's cache, read again


def _provider_cache() -> Reply:
    """An anthropic endpoint that caches each marked prefix of a request (tools, then the
    system block, then each message block, up to each marker), and answers a request's
    cache read as the longest cached prefix it begins with, at four bytes a token."""
    cached: list[str] = []

    def reply(body: dict[str, Any]) -> bytes:
        read_order = [json.dumps(body["tools"])]
        marked: list[str] = []
        blocks = [*body["system"], *(b for m in body["messages"] for b in m["content"])]
        for block in blocks:
            read_order.append(json.dumps({k: v for k, v in block.items() if k != "cache_control"}))
            if "cache_control" in block:
                marked.append("".join(read_order))
        request = "".join(read_order)
        read = max((len(p) for p in cached if request.startswith(p)), default=0) // 4
        write = max(0, max((len(p) for p in marked), default=0) // 4 - read)
        cached.extend(marked)
        return _anthropic(read=read, write=write)

    return reply


def test_a_second_answer_reads_the_prefix_the_first_wrote(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = Provider(_provider_cache())
    first, second = _answers(
        monkeypatch, provider, "How many memories wait?", "Who wrote the refund policy?"
    )
    assert isinstance(first, agent.State) and isinstance(second, agent.State)
    body = provider.bodies[0]
    (system,) = body["system"]
    prefix = json.dumps(body["tools"]) + json.dumps({"type": "text", "text": system["text"]})
    facts = ledger_facts.facts(second, searched=[], coverage=None)
    assert int(facts["cache_read_tokens"]) >= 0.8 * len(prefix) / 4
    assert ledger_facts.facts(first, searched=[], coverage=None)["cache_read_tokens"] == "0"
    assert int(ledger_facts.facts(first, searched=[], coverage=None)["cache_write_tokens"]) > 0


# ---- one answer writes, the others wait


@pytest.mark.parametrize("cached", [True, False])
def test_answers_on_one_prefix_wait_for_the_first_ones_response(
    monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    monkeypatch.setattr(settings, "assistant_prompt_cache", cached)
    provider = Provider(lambda _body: _anthropic(), delay=0.2, body_s=1.0)
    clock = ManualClock(t=1_000.0)
    done = _answers(monkeypatch, provider, *[QUESTION] * 5, together=True, clock=clock)
    assert all(isinstance(state, agent.State) for state in done)
    first, *rest = sorted(provider.sent_at)
    assert len(rest) == 4
    if cached:
        # One request goes at once; the others go once its headers arrived, before its
        # body ends.
        assert min(rest) - first == pytest.approx(0.2)
    else:
        assert rest == [first] * 4


def test_a_first_answer_that_fails_before_its_response_releases_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed = httpx.ConnectError("refused")
    provider = Provider([failed, *[_anthropic()] * 4], delay=0.2)
    clock = ManualClock(t=1_000.0)
    done = _answers(monkeypatch, provider, *[QUESTION] * 5, together=True, clock=clock)
    assert [type(d) for d in done].count(httpx.ConnectError) == 1
    first, *rest = sorted(provider.sent_at)
    assert len(rest) == 4 and min(rest) - first == pytest.approx(0.2)
    # Forgotten: the next answer on the prefix writes it, and one beside it waits for it.
    after = Provider([_anthropic()] * 2, delay=0.2)
    _answers(monkeypatch, after, QUESTION, QUESTION, together=True, clock=clock)
    writer, reader = sorted(after.sent_at)
    assert reader - writer == pytest.approx(0.2)


async def _role(digest: str, kept_s: float = 300.0) -> str:
    """`write` when an answer on `digest` writes the prefix now, so an answer beside it waits
    for its response, which begins a second later; else `read`. Run on a manual loop clock."""
    loop = asyncio.get_running_loop()

    async def beside() -> float:
        began = loop.time()
        async with prompt_cache.turn(digest, kept_s):
            return loop.time() - began

    async with prompt_cache.turn(digest, kept_s) as started:
        waited = asyncio.create_task(beside())
        await asyncio.sleep(1.0)
        if started is not None:
            started()
    return "write" if await waited else "read"


def test_a_follower_sends_after_the_bound_when_the_first_never_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "assistant_prompt_cache_wait_s", 3.0)
    sent: dict[str, float] = {}

    async def scenario() -> str:
        loop = asyncio.get_running_loop()
        inside = asyncio.Event()

        async def first() -> None:
            async with prompt_cache.turn("d", 300.0):
                sent["first"] = loop.time()
                inside.set()
                await asyncio.sleep(60.0)  # no response begins

        async def follower() -> None:
            await inside.wait()
            async with prompt_cache.turn("d", 300.0):
                sent["follower"] = loop.time()

        with idle_time(loop, ManualClock(t=1_000.0)):
            await asyncio.gather(first(), follower())
            return await _role("d")

    # The first never wrote the prefix, so the next answer writes it.
    assert asyncio.run(scenario()) == "write"
    assert sent["follower"] - sent["first"] == pytest.approx(3.0)


def test_a_prefix_is_read_until_it_goes_unused_for_its_lifetime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept = ManualClock(t=1_000.0)
    monkeypatch.setattr(ttl_cache, "time", kept)
    roles: list[str] = []

    async def scenario() -> None:
        with idle_time(asyncio.get_running_loop(), ManualClock(t=1_000.0)):
            roles.append(await _role("a"))
            kept.advance(299)
            # A read restarts the five minutes, as the provider's does.
            roles.append(await _role("a"))
            kept.advance(299)
            roles.append(await _role("a"))
            kept.advance(301)  # five minutes unused
            roles.append(await _role("a"))
            roles.append(await _role("b", 3_600.0))
            kept.advance(3_599)
            roles.append(await _role("b", 3_600.0))

    asyncio.run(scenario())
    assert roles == ["write", "read", "read", "write", "write", "read"]


def test_the_least_recently_used_prefix_is_forgotten_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(prompt_cache._PREFIXES, "_maxsize", 2)

    async def scenario() -> str:
        with idle_time(asyncio.get_running_loop(), ManualClock(t=1_000.0)):
            # "x" is read after "y" was written, so "z" forgets "y", and "y" then forgets "z".
            return " ".join([await _role(d) for d in ("x", "y", "x", "z", "x", "y", "x", "z")])

    assert asyncio.run(scenario()) == "write write read write read write read write"


@pytest.mark.parametrize(
    ("route", "ttl", "kept_s"),
    [
        ("anthropic", "5m", 300),
        ("anthropic", "1h", 3_600),
        ("bedrock", "1h", 3_600),
        # A route that sends no marker leaves the lifetime to its provider: the default.
        ("openai", "1h", 300),
    ],
)
def test_the_gate_keeps_a_prefix_as_long_as_its_route_asks_the_provider_to(
    monkeypatch: pytest.MonkeyPatch, route: str, ttl: str, kept_s: int
) -> None:
    model, reply = {
        "anthropic": ("claude-haiku-4-5", _anthropic),
        "bedrock": ("bedrock:explicit.profile", _bedrock),
        "openai": ("gpt-4.1-mini", _openai),
    }[route]
    for name, value in {
        "assistant_provider": route,
        "assistant_model": model,
        "assistant_price_model": "gpt-4.1-mini" if route == "openai" else "claude-haiku-4-5",
        "assistant_prompt_cache_ttl": ttl,
    }.items():
        monkeypatch.setattr(settings, name, value)
    kept = ManualClock(t=1_000.0)
    monkeypatch.setattr(ttl_cache, "time", kept)
    provider = Provider(lambda _body: reply(), delay=0.2)
    clock = ManualClock(t=1_000.0)

    def one_waits() -> bool:
        """Whether, of two answers that start together, one waits for the other's response."""
        before = len(provider.sent_at)
        _answers(monkeypatch, provider, QUESTION, QUESTION, together=True, clock=clock)
        first, second = sorted(provider.sent_at[before:])
        return second - first == pytest.approx(0.2)

    assert one_waits()  # the first writes
    kept.advance(kept_s - 1)
    assert not one_waits()  # both read, which restarts the lifetime
    kept.advance(kept_s + 1)
    assert one_waits()


# ---- the ledger


def test_the_facts_sum_cache_reads_and_both_write_lifetimes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns = [
        Turn(calls=[("loom_memory_get", {"memory_key": "a"})], usage=Usage(100, 10, 40, 7)),
        Turn(calls=[("loom_memory_get", {"memory_key": "b"})], usage=Usage(100, 10, 50, 0, 3)),
        Turn(text=ABSTAIN, usage=Usage(100, 10, 60)),
    ]
    answer, _ = run_answer(monkeypatch, QUESTION, turns=turns)
    assert answer.state is not None
    facts = ledger_facts.facts(answer.state, searched=[], coverage=None)
    assert (facts["cache_read_tokens"], facts["cache_write_tokens"]) == ("150", "10")


@pytest.mark.parametrize("stream", [True, False])
def test_the_chat_routes_row_carries_the_cache_counts(
    client: Any, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    monkeypatch.setattr(settings, "assistant_provider", "fake")
    monkeypatch.setattr(settings, "assistant_model", "")
    monkeypatch.setattr(settings, "assistant_price_model", "")
    scripted = ScriptedModel([Turn(text=ABSTAIN, usage=Usage(100, 10, 64, 16, 8))])
    monkeypatch.setattr(model, "model_for", lambda *_: scripted)
    rows: list[tuple[dict[str, str], list[cost_accumulator.ModelCost]]] = []

    def emit(**_: Any) -> None:
        spend = cost_accumulator.current()
        assert spend is not None
        rows.append((request_work_columns(request_work.current()), spend.breakdown()))

    monkeypatch.setattr(routes, "emit_agent_event", emit)
    http, _ = client
    question = [{"role": "user", "content": QUESTION}]
    r = http.post(ROUTE, headers=HEADERS, json={"messages": question, "stream": stream})
    assert r.status_code == 200
    ((columns, by_model),) = rows
    assert (columns["out_cache_read_tokens"], columns["out_cache_write_tokens"]) == ("64", "24")
    # The row's per-model costs book the same counts, model by model.
    assert [(m.cache_read, m.cache_write) for m in by_model] == [(64, 24)]


# ---- the digest


def test_the_digest_follows_the_model_the_tools_and_the_system_text() -> None:
    tool = {
        "type": "function",
        "function": {"name": "loom_memory_get", "parameters": {"a": 1, "b": 2}},
    }
    reordered = {
        "function": {"parameters": {"b": 2, "a": 1}, "name": "loom_memory_get"},
        "type": "function",
    }
    digest = prompt_cache.prefix_digest("anthropic:m", [tool], "rules")
    assert digest == prompt_cache.prefix_digest("anthropic:m", [reordered], "rules")
    assert len(digest) == 32
    assert (
        len(
            {
                digest,
                prompt_cache.prefix_digest("anthropic:n", [tool], "rules"),
                prompt_cache.prefix_digest("anthropic:m", [], "rules"),
                prompt_cache.prefix_digest("anthropic:m", [tool], "other rules"),
            }
        )
        == 4
    )
