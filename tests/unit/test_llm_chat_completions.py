"""The chat-completions wire (`LocalLLMClient`, and the bench judges' requests) learns
each model's request shape from its refusals, through the same call as the OpenAI
client: a refused field is dropped and never sent again, a refused effort settles on
the lowest one the model lists, and reasoning tokens the model reports become room over
the caller's cap. No model name decides any of it. A reply's text is what follows a
leading `<think>` block, for the client and for a bench judge's verdict alike, and a
reply cut inside that block is sent once more with room."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json

import httpx
import pytest

from server.llm import openai as oa
from server.llm import traits
from server.llm.chat_completions import ChatCompletions
from server.llm.client import LLMResult
from server.llm.local import LocalLLMClient

_OK = {
    "choices": [{"message": {"content": "ok"}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
}


def _refused(value: str, supported: str) -> dict:
    return {
        "error": {
            "message": f"Unsupported value: 'reasoning_effort' does not support '{value}' "
            f"with this model. Supported values are: {supported}.",
            "param": "reasoning_effort",
        }
    }


def _unsupported(param: str) -> dict:
    return {
        "error": {
            "message": f"Unsupported parameter: '{param}' is not supported with this model.",
            "param": param,
            "code": "unsupported_parameter",
        }
    }


@pytest.fixture(autouse=True)
def _fresh_traits(monkeypatch) -> None:
    # A starved reply teaches its model a reserve; each test has its own. A local client
    # keeps what it learns in its own table instead (`_local`, `_learned`).
    monkeypatch.setattr(traits, "_TRAITS", {})


class _Resp:
    def __init__(self, status: int, body: dict) -> None:
        self.status_code = status
        self._body = body
        self.text = str(body)
        self.request = httpx.Request("POST", "http://localhost:11434/v1/chat/completions")

    def json(self) -> dict:
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("boom", request=self.request, response=self)  # type: ignore[arg-type]


def _local(model: str) -> LocalLLMClient:
    """A local client, which keeps what it learns for its server (`traits.local_traits`):
    its root is set first, so its first send keeps what a test seeds through `_learned`."""
    client = LocalLLMClient(model)
    client._traits_root = client._root()
    return client


def _learned(client: LocalLLMClient) -> traits.Traits:
    """What `client` learned about its model, from its own table."""
    with traits.local_traits(client._learned):
        return traits.traits(client.model)


def _complete(
    model: str,
    monkeypatch,
    responses: list[_Resp],
    calls: int = 1,
    client: LocalLLMClient | None = None,
) -> list[dict]:
    sent, _results = _complete_results(model, monkeypatch, responses, calls, client)
    return sent


def _complete_results(
    model: str,
    monkeypatch,
    responses: list,
    calls: int = 1,
    client: LocalLLMClient | None = None,
) -> tuple[list[dict], list[LLMResult]]:
    """The requests `calls` completions by `client` (a fresh `_local(model)` when None)
    sent, and each completion's result. Each request gets the next of `responses`, raised
    when it is an exception."""
    sent: list[dict] = []
    results: list[LLMResult] = []

    class _Client:
        async def post(self, url, headers=None, json=None, **_kw):
            assert url.endswith("/chat/completions")
            sent.append(dict(json))
            reply = responses.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

    monkeypatch.setattr(oa, "_http_client", lambda: _Client())
    monkeypatch.setattr(oa, "_raise_for_status", lambda r, _label: r.raise_for_status())
    client = client or _local(model)
    for _ in range(calls):
        results.append(asyncio.run(client.complete("s", "u", max_tokens=100)))
    return sent, results


def test_a_model_that_refuses_temperature_learns_it_once(monkeypatch) -> None:
    sent = _complete(
        "gpt-new",
        monkeypatch,
        [_Resp(400, _unsupported("temperature")), _Resp(200, _OK), _Resp(200, _OK)],
        calls=2,
    )
    assert sent[0]["temperature"] == 0.0
    assert "temperature" not in sent[1] and "temperature" not in sent[2]
    assert len(sent) == 3


def test_a_model_without_reasoning_drops_the_effort_field(monkeypatch) -> None:
    sent = _complete(
        "gpt-plain",
        monkeypatch,
        [_Resp(400, _unsupported("reasoning_effort")), _Resp(200, _OK), _Resp(200, _OK)],
        calls=2,
    )
    assert sent[0]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in sent[1] and "reasoning_effort" not in sent[2]
    assert sent[2]["temperature"] == 0.0


def test_a_refused_effort_settles_on_the_lowest_supported_and_is_remembered(monkeypatch) -> None:
    sent = _complete(
        "gpt-sol-like",
        monkeypatch,
        [
            _Resp(400, _refused("none", "'low', 'medium', 'high', and 'xhigh'")),
            _Resp(200, _OK),
            _Resp(200, _OK),
        ],
        calls=2,
    )
    assert [s["reasoning_effort"] for s in sent] == ["none", "low", "low"]


def test_a_refusal_without_a_supported_list_steps_up_one(monkeypatch) -> None:
    body = {"error": {"message": "reasoning_effort does not support 'none' with this model."}}
    sent = _complete("gpt-x", monkeypatch, [_Resp(400, body), _Resp(200, _OK)])
    assert sent[1]["reasoning_effort"] == "minimal"


_MANDATORY = "Reasoning is mandatory for this endpoint and cannot be disabled"


@pytest.mark.parametrize(
    "error",
    [
        {"message": _MANDATORY},
        {"message": _MANDATORY, "param": "reasoning_effort"},
        {"message": "Bad request: reasoning cannot be turned off for gateway-model."},
    ],
    ids=["without param", "with param", "other wording"],
)
def test_a_gateway_that_requires_reasoning_steps_up_from_none_and_remembers(
    monkeypatch, error: dict
) -> None:
    sent = _complete(
        "gateway-model",
        monkeypatch,
        [_Resp(400, {"error": error}), _Resp(200, _OK), _Resp(200, _OK)],
        calls=2,
    )
    assert [s["reasoning_effort"] for s in sent] == ["none", "minimal", "minimal"]


def test_a_required_reasoning_refusal_of_a_pinned_effort_still_raises(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_openai_reasoning_effort", "low")
    with pytest.raises(httpx.HTTPStatusError):
        _complete("gateway-model", monkeypatch, [_Resp(400, {"error": {"message": _MANDATORY}})])


@pytest.mark.parametrize(
    "error",
    [
        {
            "message": "For reasoning models, the last message is required to be a user message",
            "param": "messages",
        },
        {"message": "For reasoning models, the last message is required to be a user message"},
        {"message": "Reasoning is mandatory for this endpoint", "param": "messages"},
    ],
    ids=["messages param", "no param", "mandatory wording on another field"],
)
def test_a_400_about_another_field_leaves_the_effort_floor_unchanged(
    monkeypatch, error: dict
) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        _complete("gateway-model", monkeypatch, [_Resp(400, {"error": error})])
    assert oa.effort_for("gateway-model") == "none"
    sent = _complete("gateway-model", monkeypatch, [_Resp(200, _OK)])
    assert [s["reasoning_effort"] for s in sent] == ["none"]


def test_a_400_that_names_a_required_reasoning_field_is_not_a_mandatory_refusal() -> None:
    body = {"error": {"message": "reasoning_effort is required", "param": "reasoning_effort"}}
    assert traits.lower_effort(body, "none") is None


def test_the_older_cap_name_is_never_dropped(monkeypatch) -> None:
    client = _local("local-model")
    with pytest.raises(httpx.HTTPStatusError):
        _complete("local-model", monkeypatch, [_Resp(400, _unsupported("max_tokens"))], 1, client)
    assert not _learned(client).refused


def test_an_endpoint_that_calls_the_cap_max_tokens_gets_it() -> None:
    wire = ChatCompletions()
    call = oa.Call(
        system="s", user="u", max_tokens=100, response_format=None, temperature=0.0, effort=""
    )
    assert wire.payload("gpt-x", call)["max_completion_tokens"] == 100
    refusal = _Resp(400, _unsupported("max_completion_tokens"))
    assert oa.learn_from_refusal(wire, "gpt-x", refusal, wire.payload("gpt-x", call))  # type: ignore[arg-type]
    payload = wire.payload("gpt-x", call)
    assert payload["max_tokens"] == 100 and "max_completion_tokens" not in payload


def test_reported_reasoning_tokens_become_room_over_the_cap(monkeypatch) -> None:
    used = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 1,
            "completion_tokens": 300,
            "completion_tokens_details": {"reasoning_tokens": 250},
        },
    }
    sent = _complete("gpt-thinks", monkeypatch, [_Resp(200, used), _Resp(200, _OK)], calls=2)
    assert sent[0]["max_tokens"] == 100
    assert sent[1]["max_tokens"] == 100 + 500


def test_a_reply_starved_by_reasoning_is_sent_once_more_with_room(monkeypatch) -> None:
    from server.settings import settings

    starved = {
        "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
        "usage": {
            "prompt_tokens": 1,
            "completion_tokens": 100,
            "completion_tokens_details": {"reasoning_tokens": 100},
        },
    }
    sent = _complete("gpt-thinks", monkeypatch, [_Resp(200, starved), _Resp(200, _OK)])
    assert len(sent) == 2
    assert sent[1]["max_tokens"] == 100 + settings.llm_hidden_reasoning_reserve_max


def test_a_reserve_ceiling_of_0_adds_no_reserve_and_re_sends_no_cut_reply(monkeypatch) -> None:
    """`llm_hidden_reasoning_reserve_max=0`, as its settings comment says: a cut reply's
    re-send would carry the cap it was cut at, so none is sent, and its reasoning teaches
    no reserve to the next call."""
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_hidden_reasoning_reserve_max", 0)
    starved = {
        "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
        "usage": {
            "prompt_tokens": 1,
            "completion_tokens": 100,
            "completion_tokens_details": {"reasoning_tokens": 100},
        },
    }
    sent, results = _complete_results(
        "gpt-thinks", monkeypatch, [_Resp(200, starved), _Resp(200, _OK)], calls=2
    )
    assert [r["max_tokens"] for r in sent] == [100, 100]
    assert results[0].text == ""


def test_other_400s_still_raise(monkeypatch) -> None:
    body = {"error": {"message": "Invalid prompt", "param": "messages"}}
    with pytest.raises(httpx.HTTPStatusError):
        _complete("gpt-x", monkeypatch, [_Resp(400, body)])


def test_pinned_effort_wins(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_openai_reasoning_effort", "high")
    sent = _complete("gpt-x", monkeypatch, [_Resp(200, _OK)])
    assert sent[0]["reasoning_effort"] == "high"


_STARVED_400 = {
    "error": {
        "message": "Could not finish the message because max_tokens or model output "
        "limit was reached. Please try again with higher max_tokens.",
        "param": None,
    }
}


def test_starved_400s_are_re_sent_with_room_and_keep_the_floors_reserve(monkeypatch) -> None:
    """A 400 that says the cap ran out reports no reasoning count, so it is read as a
    starved reply that showed reasoning: each is re-sent once at the caller's cap plus the
    ceiling, and the reserve stays at the floor's however many calls it cuts, since the
    400 says the cap ran out, not by how much."""
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_hidden_reasoning_reserve_max", 16384)
    replies = [_Resp(400, _STARVED_400), _Resp(200, _OK)] * 3
    client = _local("gpt-thinks")
    sent, results = _complete_results("gpt-thinks", monkeypatch, replies, 3, client)
    assert [s["max_tokens"] for s in sent] == [100, 16484, 2148, 16484, 2148, 16484]
    assert [r.text for r in results] == ["ok"] * 3
    assert _learned(client).reserve == 2 * traits.STARVED_FLOOR


@pytest.mark.usefixtures("no_retry_wait")
@pytest.mark.parametrize(
    "case",
    [
        "re-send-refused",
        "re-send-refused-naming-the-cap",
        "at-the-ceiling",
        "cut-re-send",
        "retried-re-send",
    ],
)
def test_a_starved_400_with_no_more_room_to_give_is_raised(monkeypatch, case: str) -> None:
    """A starved 400 to the re-send, or to a request that already carried the caller's cap
    plus the ceiling, is not sent again: the call raises it. One whose `param` names the
    cap field refuses no field, so the re-send is not rebuilt on `max_tokens`. One to a cut
    reply's re-send, or to the retry of one that failed, carries that cap too, and teaches
    the floor's reserve as any starved 400 does, here after a cut in whitespace that taught
    nothing."""
    from server.settings import settings

    ceiling = settings.llm_hidden_reasoning_reserve_max
    starved = _Resp(400, _STARVED_400)
    if case == "re-send-refused-naming-the-cap":
        # A wire whose cap field, `max_completion_tokens`, is one a model may refuse.
        monkeypatch.setattr(LocalLLMClient, "_wire", ChatCompletions())
        starved = _Resp(400, {"error": {**_STARVED_400["error"], "param": "max_completion_tokens"}})
    first, reserve = {
        "re-send-refused": ([starved, starved], 2 * traits.STARVED_FLOOR),
        "re-send-refused-naming-the-cap": ([starved, starved], 2 * traits.STARVED_FLOOR),
        "at-the-ceiling": ([starved], ceiling),
        "cut-re-send": (
            [_Resp(200, _content("\n\n", "length", _NO_COUNT)), starved],
            2 * traits.STARVED_FLOOR,
        ),
        "retried-re-send": (
            [
                _Resp(200, _content("\n\n", "length", _NO_COUNT)),
                httpx.ConnectError("connection reset"),
                starved,
            ],
            2 * traits.STARVED_FLOOR,
        ),
    }[case]
    client = _local("gpt-thinks")
    if case == "at-the-ceiling":
        _learned(client).reserve = ceiling
    replies = [*first, _Resp(200, _OK)]
    with pytest.raises(httpx.HTTPStatusError):
        _complete("gpt-thinks", monkeypatch, replies, 1, client)
    assert len(replies) == 1
    assert _learned(client).reserve == reserve
    assert not _learned(client).refused


def test_the_reply_reads_text_usage_and_stop_reason() -> None:
    data = {
        "choices": [{"message": {"content": "hi"}, "finish_reason": "content_filter"}],
        "usage": {
            "prompt_tokens": 50,
            "completion_tokens": 9,
            "prompt_tokens_details": {"cached_tokens": 80},
            "completion_tokens_details": {"reasoning_tokens": 4},
        },
    }
    reply = ChatCompletions().reply(data)
    assert (reply.text, reply.tokens_in, reply.tokens_out) == ("hi", 50, 9)
    assert (reply.cached_in, reply.hidden, reply.stop_reason) == (50, 4, "content_filter")


def _content(text: str, finish: str = "stop", usage: dict | None = None) -> dict:
    return {
        "choices": [{"message": {"content": text}, "finish_reason": finish}],
        "usage": usage or {"prompt_tokens": 1, "completion_tokens": 1},
    }


@pytest.mark.parametrize(
    ("content", "answer"),
    [
        ('<think>plan the facts</think>\n\n{"a": 1}', '{"a": 1}'),
        ("\n  <think>\n</think>\n\nTitle", "Title"),
        ("<think>the plan</think>", ""),
        ("<think>The user wants the facts. First, the", ""),
    ],
)
def test_a_reasoning_block_left_in_the_content_is_not_the_answer(content: str, answer: str) -> None:
    assert ChatCompletions().reply(_content(content)).text == answer


@pytest.mark.parametrize(
    "content",
    [
        '{"facts": [{"text": "Qwen ends its reasoning with </think>"}]}',
        '[{"text": "the tag </think> closes a block"}]',
        "  plain text with no tags",
        "Strip everything up to </think> and keep the rest.",
        "- Qwen3 thinking builds end with `</think>`.\n- Loom drops it.",
        '```json\n{"text": "the reasoning ends at </think>"}\n```',
        "A thinking build writes:\n<think>\nthe plan\n</think>\nand then its answer.",
        # The closing tag on a line of its own, quoted in an answer.
        "The fixture holds the reply Ollama returned:\n</think>\n\n2,3,1",
        # A thinking-only Qwen3 build: its chat template opens the block in the prompt,
        # so the reply holds the reasoning with no opening tag (as Ollama returned it).
        "We are given a query and three passages.\n</think>\n\n2,3,1",
        # Another tag: the bench reader that asks for a <thinking> block strips it itself.
        "<thinking>weigh the passages</thinking>\n\n2,3,1",
    ],
)
def test_a_reply_that_does_not_open_with_the_tag_is_kept_whole(content: str) -> None:
    assert ChatCompletions().reply(_content(content)).text == content


def test_a_capped_reply_that_does_not_open_with_the_tag_is_not_starved() -> None:
    # A thinking-only build cut inside its reasoning: the text is there, so no re-send.
    reply = ChatCompletions().reply(_content("We are given a query and three", "length"))
    assert (reply.text, reply.starved) == ("We are given a query and three", False)


@pytest.mark.parametrize(
    "content",
    [
        "<think>The user wants the facts. First, the",
        "<think>The user wants the facts.</think>",
    ],
    ids=["cut-inside-the-block", "block-closed-with-nothing-after"],
)
def test_a_capped_reply_with_only_reasoning_is_sent_once_more_with_room(
    monkeypatch, content: str
) -> None:
    from server.settings import settings

    cut = _Resp(200, _content(content, "length"))
    sent, results = _complete_results("a-thinking-model", monkeypatch, [cut, _Resp(200, _OK)])
    assert [r.text for r in results] == ["ok"]
    # The re-send adds the whole reserve ceiling to the cap.
    assert [s["max_tokens"] for s in sent] == [
        100,
        100 + settings.llm_hidden_reasoning_reserve_max,
    ]


@pytest.mark.parametrize(
    ("message", "reasoned"),
    [
        ({"content": "<think>The user wants the facts. First, the"}, True),
        ({"content": "\n<think>the plan</think>\n\nTitle"}, True),
        ({"content": "", "reasoning": "The user wants the facts."}, True),
        ({"content": "", "reasoning_content": "The user wants the facts."}, True),
        ({"content": "  \n\n  "}, False),
        ({"content": "", "reasoning": "  "}, False),
        ({"content": "We are given a query and three passages.\n</think>\n\n2,3,1"}, False),
    ],
    ids=[
        "cut-inside-the-block",
        "closed-block",
        "reasoning-field",
        "reasoning-content-field",
        "whitespace",
        "blank-reasoning-field",
        "no-opening-tag",
    ],
)
def test_the_reply_says_whether_it_showed_reasoning(message: dict, reasoned: bool) -> None:
    data = {"choices": [{"message": message, "finish_reason": "length"}]}
    assert ChatCompletions().reply(data).reasoned is reasoned


_NO_COUNT = {"prompt_tokens": 1, "completion_tokens": 100}


@pytest.mark.parametrize(
    ("reply", "room"),
    [
        (_content("<think>The user wants the facts. First, the", "length", _NO_COUNT), True),
        (
            {
                "choices": [
                    {
                        "message": {"content": "", "reasoning": "The user wants the facts."},
                        "finish_reason": "length",
                    }
                ],
                "usage": _NO_COUNT,
            },
            True,
        ),
        (_content("\n\n  \n", "length", _NO_COUNT), False),
        (
            {
                "choices": [
                    {
                        "message": {"content": "ok", "reasoning": "The user wants the facts."},
                        "finish_reason": "stop",
                    }
                ],
                "usage": _NO_COUNT,
            },
            False,
        ),
        (_OK, False),
    ],
    ids=[
        "cut-inside-the-block",
        "cut-in-a-reasoning-field",
        "cut-in-whitespace",
        "answered-with-a-reasoning-field",
        "never-cut",
    ],
)
def test_a_model_cut_in_its_reasoning_with_no_count_carries_room_on_its_next_call(
    monkeypatch, reply: dict, room: bool
) -> None:
    """A server that leaves reasoning in the content, or returns it in a field of its own,
    may report no reasoning tokens. A reply cut in that reasoning teaches the starved
    floor's reserve, so the model's next call goes out with twice the floor over its cap.
    A reply cut with no text and no reasoning to show, such as a run of whitespace, is
    re-sent once but teaches nothing; a model never cut keeps the bare cap, also when its
    answer comes with reasoning it showed."""
    from server.settings import settings

    cut = reply["choices"][0].get("finish_reason") == "length"
    first = [_Resp(200, reply), _Resp(200, _OK)] if cut else [_Resp(200, reply)]
    sent, results = _complete_results(
        "a-thinking-model", monkeypatch, [*first, _Resp(200, _OK)], calls=2
    )
    assert [r.text for r in results] == ["ok", "ok"]
    ceiling = settings.llm_hidden_reasoning_reserve_max
    if cut and room:
        assert [s["max_tokens"] for s in sent] == [
            100,
            100 + ceiling,
            100 + 2 * traits.STARVED_FLOOR,
        ]
    elif cut:
        assert [s["max_tokens"] for s in sent] == [100, 100 + ceiling, 100]
    else:
        assert [s["max_tokens"] for s in sent] == [100, 100]


def test_repeated_cuts_with_no_count_keep_the_floors_reserve(monkeypatch) -> None:
    """However many calls a reply with no count cuts, their first sends carry twice the
    floor: each cut request's cap holds the reserve the last cut taught, so a reserve from
    that cap would double at every cut. Every re-send asks for the caller's cap plus the
    ceiling. A cut reply that reports its count still raises the reserve, to twice it."""
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_hidden_reasoning_reserve_max", 16384)
    cut = _Resp(200, _content("<think>The user wants the facts. First, the", "length", _NO_COUNT))
    counted = _Resp(200, _content("", "length", _usage(1, 2148, 2148)))
    ok = _Resp(200, _OK)
    replies = [cut, ok] * 3 + [counted, ok, ok]
    client = _local("a-thinking-model")
    sent, results = _complete_results("a-thinking-model", monkeypatch, replies, 5, client)
    assert [s["max_tokens"] for s in sent] == [
        100, 16484,
        100 + 2 * 1024, 16484,
        100 + 2 * 1024, 16484,
        100 + 2 * 1024, 16484,
        100 + 2 * 2148,
    ]  # fmt: skip
    assert [r.text for r in results] == ["ok"] * 5
    assert _learned(client).reserve == 2 * 2148


class _Call:
    """The usage a call records on each request span, in the order it read the replies."""

    def __init__(self) -> None:
        self.usage: list[dict] = []

    async def send(self, request):
        return await request

    def record_usage(self, tokens_in: int, tokens_out: int, **kw) -> None:
        self.usage.append({"tokens_in": tokens_in, "tokens_out": tokens_out, **kw})

    def record_content(self, **_kw) -> None:
        pass


def _spanned(monkeypatch) -> _Call:
    call = _Call()

    @contextlib.contextmanager
    def provider_call(**_kw):
        yield call

    monkeypatch.setattr("server.observability.genai.provider_call", provider_call)
    return call


def test_a_re_sent_reply_counts_both_requests(monkeypatch) -> None:
    from server.observability import cost_accumulator

    span = _spanned(monkeypatch)

    def usage(prompt: int, completion: int, cached: int, reasoning: int) -> dict:
        return {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "prompt_tokens_details": {"cached_tokens": cached},
            "completion_tokens_details": {"reasoning_tokens": reasoning},
        }

    starved = _Resp(200, _content("", "length", usage(40, 100, 30, 100)))
    answer = _Resp(200, _content("ok", "stop", usage(40, 7, 30, 5)))
    with cost_accumulator.isolated_op() as acc:
        sent, (result,) = _complete_results("a-thinking-model", monkeypatch, [starved, answer])
    assert len(sent) == 2
    # The answer's text and stop reason, both requests' tokens.
    assert (result.text, result.stop_reason) == ("ok", "stop")
    assert (result.tokens_in, result.tokens_out, result.cached_input_tokens) == (80, 107, 60)
    # One ledger entry per request.
    assert (acc.llm_calls, acc.llm_input_tokens, acc.llm_output_tokens) == (2, 80, 107)
    assert acc.llm_cache_read_tokens == 60
    # Each request's own tokens on its span.
    each = [(u["tokens_in"], u["tokens_out"], u["cached_input_tokens"]) for u in span.usage]
    assert each == [(40, 100, 30), (40, 7, 30)]


def _usage(prompt: int, completion: int, reasoning: int = 0) -> dict:
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "completion_tokens_details": {"reasoning_tokens": reasoning},
    }


@pytest.mark.usefixtures("no_retry_wait")
@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("connection reset"),
        httpx.Response(503, request=httpx.Request("POST", "http://localhost/chat/completions")),
    ],
    ids=["transport", "status"],
)
def test_a_starved_reply_whose_re_send_is_retried_is_still_booked(monkeypatch, failure) -> None:
    from server.observability import cost_accumulator

    starved = _Resp(200, _content("", "length", _usage(40, 100, 100)))
    answer = _Resp(200, _content("ok", "stop", _usage(40, 7, 5)))
    with cost_accumulator.isolated_op() as acc:
        sent, (result,) = _complete_results(
            "a-thinking-model", monkeypatch, [starved, failure, answer]
        )
    # The retry sends the raised cap again, and its reply is the answer.
    assert len(sent) == 3 and sent[1]["max_tokens"] == sent[2]["max_tokens"]
    assert (result.text, result.tokens_in, result.tokens_out) == ("ok", 80, 107)
    assert (acc.llm_calls, acc.llm_input_tokens, acc.llm_output_tokens) == (2, 80, 107)


_STATUS_503 = httpx.Response(
    503, request=httpx.Request("POST", "http://localhost/chat/completions")
)


@pytest.mark.usefixtures("no_retry_wait")
@pytest.mark.parametrize(
    "failure",
    [None, httpx.ConnectError("connection reset"), _STATUS_503],
    ids=["unretried", "transport", "status"],
)
def test_a_re_send_cut_again_teaches_the_floors_reserve_and_is_not_sent_again(
    monkeypatch, failure
) -> None:
    """A re-send carries the caller's cap plus the ceiling, and so does the retry of one that
    failed: cut again inside its reasoning with no count, it ends the call, since its
    request already had all the room a re-send would ask for, and it teaches the floor's
    reserve as any such cut does, here over the 20 that a first cut reporting 10 reasoning
    tokens taught."""
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_hidden_reasoning_reserve_max", 16384)
    thinking = "<think>The user wants the facts. First, the"
    first = _Resp(200, _content(thinking, "length", _usage(1, 100, 10)))
    again = _Resp(200, _content(thinking, "length", _NO_COUNT))
    replies = [first, *([failure] if failure else []), again]
    client = _local("a-thinking-model")
    sent, (result,) = _complete_results("a-thinking-model", monkeypatch, replies, 1, client)
    assert [s["max_tokens"] for s in sent] == [100, 16484, *([16484] if failure else [])]
    assert (result.text, result.stop_reason) == ("", "length")
    assert _learned(client).reserve == 2 * traits.STARVED_FLOOR


def test_a_cut_request_that_already_carried_the_ceiling_is_not_sent_again(monkeypatch) -> None:
    """A request whose reserve is at the ceiling already carries the caller's cap plus the
    ceiling, all the room a re-send would ask for: its cut reply is the call's result, and
    the call counts its one send."""
    from server.observability import cost_accumulator
    from server.settings import settings

    ceiling = settings.llm_hidden_reasoning_reserve_max
    client = _local("a-thinking-model")
    _learned(client).reserve = ceiling
    cut = _Resp(200, _content("<think>The user wants", "length", _usage(40, 100 + ceiling, 90)))
    with cost_accumulator.isolated_op() as acc:
        sent, (result,) = _complete_results("a-thinking-model", monkeypatch, [cut], 1, client)
    assert [s["max_tokens"] for s in sent] == [100 + ceiling]
    assert (result.text, result.stop_reason) == ("", "length")
    assert (result.tokens_in, result.tokens_out) == (40, 100 + ceiling)
    assert (acc.llm_calls, acc.llm_output_tokens) == (1, 100 + ceiling)


@pytest.mark.usefixtures("no_retry_wait")
@pytest.mark.parametrize(
    "failure", [None, httpx.ConnectError("connection reset")], ids=["unretried", "transport"]
)
def test_a_re_send_rebuilt_by_a_400_is_a_first_send_again(monkeypatch, failure) -> None:
    """A cut reply's re-send, or the retry of one that failed, learns the model's output
    limit from a 400 and is rebuilt at a first send's cap (100 plus the reserve the cut
    taught), so it no longer carries the re-send's room: cut, it is re-sent at that limit,
    and the cut reply's count sets the reserve."""
    from server.settings import settings

    monkeypatch.setattr(settings, "llm_hidden_reasoning_reserve_max", 16384)
    limit = {
        "error": {
            "message": "max_tokens is too large: 16484. This model supports at most 8192 "
            "completion tokens, whereas you provided 16484."
        }
    }
    replies = [
        _Resp(200, _content("", "length", _usage(40, 100, 100))),
        *([failure] if failure else []),
        _Resp(400, limit),
        _Resp(200, _content("", "length", _usage(40, 300, 300))),
        _Resp(200, _content("ok", "stop", _usage(40, 7, 5))),
    ]
    client = _local("a-thinking-model")
    sent, (result,) = _complete_results("a-thinking-model", monkeypatch, replies, 1, client)
    retried = [16484] if failure else []
    assert [s["max_tokens"] for s in sent] == [100, 16484, *retried, 100 + 2 * 100, 8192]
    assert (result.text, result.stop_reason) == ("ok", "stop")
    assert (result.tokens_in, result.tokens_out) == (120, 407)
    learned = _learned(client)
    assert (learned.reserve, learned.max_output) == (2 * 300, 8192)


def test_a_starved_reply_whose_re_send_is_refused_is_still_booked(monkeypatch) -> None:
    """The call raises the refusal, and the starved reply it was billed for is one ledger
    entry and its request span's usage and cost."""
    from server.observability import cost_accumulator

    # A local server a gateway bills, so the call is priced as the model it serves.
    monkeypatch.setattr("server.llm.local.is_free_local_server", lambda _root=None: False)
    span = _spanned(monkeypatch)
    starved = _Resp(200, _content("", "length", _usage(40, 100, 100)))
    refused = _Resp(400, {"error": {"message": "bad request"}})
    with cost_accumulator.isolated_op() as acc, pytest.raises(httpx.HTTPStatusError):
        _complete_results("gpt-4o-mini", monkeypatch, [starved, refused])
    assert (acc.llm_calls, acc.llm_input_tokens, acc.llm_output_tokens) == (1, 40, 100)
    assert acc.cost_usd > 0
    [usage] = span.usage
    assert (usage["tokens_in"], usage["tokens_out"]) == (40, 100)
    assert usage["cost_usd"] == pytest.approx(acc.cost_usd)


@pytest.mark.usefixtures("no_retry_wait")
def test_a_starved_reply_whose_re_send_runs_out_of_retries_is_booked_once(monkeypatch) -> None:
    from server.core.errors import ProviderUnavailableError
    from server.observability import cost_accumulator

    starved = _Resp(200, _content("", "length", _usage(40, 100, 100)))
    down = httpx.Response(503, request=httpx.Request("POST", "http://localhost/chat/completions"))
    replies = [starved, *[down] * 8]
    with cost_accumulator.isolated_op() as acc, pytest.raises(ProviderUnavailableError):
        _complete_results("a-thinking-model", monkeypatch, replies)
    # The re-send was retried, and every retry failed.
    assert len(replies) < 7
    assert (acc.llm_calls, acc.llm_input_tokens, acc.llm_output_tokens) == (1, 40, 100)


def test_a_re_sent_reply_sets_the_reserve_by_its_own_reasoning(monkeypatch) -> None:
    starved = _Resp(200, _content("", "length", _usage(40, 100, 100)))
    answer = _Resp(200, _content("ok", "stop", _usage(40, 3007, 3000)))
    client = _local("a-thinking-model")
    _complete("a-thinking-model", monkeypatch, [starved, answer], 1, client)
    assert _learned(client).reserve == 2 * 3000


def _achat(
    model: str, replies: list[httpx.Response], usage: dict[str, int] | None = None
) -> tuple[str, dict[str, int], list[dict]]:
    """A bench judge's `achat` against `replies`, one per request: its text, the usage it
    counted into `usage` and the requests it sent."""
    from bench.judges import achat

    usage = {} if usage is None else usage
    sent: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith(("/chat/completions", "/v1/messages"))
        sent.append(json.loads(request.content))
        return replies.pop(0)

    async def run() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await achat(client, model, "q", max_tokens=8, api_key="k", usage=usage)

    return asyncio.run(run()), usage, sent


def test_a_capped_judge_verdict_that_quotes_the_tag_is_not_starved() -> None:
    # Cut at the cap inside a value: the text is there, so no re-send.
    verdict = '{"verdict": "no", "reason": "the answer stops at </think>'
    text, _usage, sent = _achat(
        "gpt-judge", [httpx.Response(200, json=_content(verdict, "length"))]
    )
    assert text == verdict
    assert len(sent) == 1


def test_a_judge_verdict_cut_inside_its_reasoning_is_sent_once_more_with_room() -> None:
    from server.settings import settings

    cut = httpx.Response(200, json=_content("<think>weigh the answer against the", "length"))
    text, _usage, sent = _achat(
        "a-thinking-judge", [cut, httpx.Response(200, json=_content("yes"))]
    )
    assert text == "yes"
    # The re-send adds the whole reserve ceiling to the cap.
    assert [s["max_completion_tokens"] for s in sent] == [
        8,
        8 + settings.llm_hidden_reasoning_reserve_max,
    ]


_THINKING_STARVED = {
    "content": [{"type": "thinking", "thinking": "weigh the answer"}],
    "stop_reason": "max_tokens",
    "usage": {
        "input_tokens": 40,
        "output_tokens": 8,
        "output_tokens_details": {"thinking_tokens": 8},
    },
}
_THINKING_ANSWER = {
    "content": [{"type": "thinking", "thinking": "weigh"}, {"type": "text", "text": "yes"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 40, "output_tokens": 3},
}


@pytest.mark.parametrize(
    ("model", "starved", "answer", "cap_field"),
    [
        (
            "a-thinking-judge",
            _content("", "length", {"prompt_tokens": 40, "completion_tokens": 8}),
            _content("yes", "stop", {"prompt_tokens": 40, "completion_tokens": 3}),
            "max_completion_tokens",
        ),
        ("claude-thinking-judge", _THINKING_STARVED, _THINKING_ANSWER, "max_tokens"),
    ],
    ids=["chat-completions", "messages"],
)
def test_a_re_sent_judge_verdict_counts_both_requests(
    model: str, starved: dict, answer: dict, cap_field: str
) -> None:
    from server.settings import settings

    replies = [httpx.Response(200, json=starved), httpx.Response(200, json=answer)]
    text, usage, sent = _achat(model, replies)
    assert (text, usage) == ("yes", {"tin": 80, "tout": 11, "calls": 1})
    assert [s[cap_field] for s in sent] == [8, 8 + settings.llm_hidden_reasoning_reserve_max]


@pytest.mark.parametrize(
    ("model", "starved", "answer"),
    [
        (
            "a-thinking-judge",
            _content("", "length", _usage(40, 8, 8)),
            _content("yes", "stop", _usage(40, 3003, 3000)),
        ),
        (
            "claude-thinking-judge",
            _THINKING_STARVED,
            {
                **_THINKING_ANSWER,
                "usage": {
                    "input_tokens": 40,
                    "output_tokens": 3003,
                    "output_tokens_details": {"thinking_tokens": 3000},
                },
            },
        ),
    ],
    ids=["chat-completions", "messages"],
)
def test_a_re_sent_judge_verdict_sets_the_reserve_by_its_own_reasoning(
    model: str, starved: dict, answer: dict
) -> None:
    _achat(model, [httpx.Response(200, json=starved), httpx.Response(200, json=answer)])
    assert traits.traits(model).reserve == 2 * 3000


@pytest.mark.parametrize(
    ("model", "starved", "answer", "cap_field", "room"),
    [
        (
            "a-thinking-judge",
            _content("<think>weigh the answer against the", "length", _usage(40, 8)),
            _content("yes"),
            "max_completion_tokens",
            2 * traits.STARVED_FLOOR,
        ),
        (
            "a-thinking-judge",
            _content("\n\n", "length", _usage(40, 8)),
            _content("yes"),
            "max_completion_tokens",
            0,
        ),
        (
            "claude-thinking-judge",
            {**_THINKING_STARVED, "usage": {"input_tokens": 40, "output_tokens": 8}},
            _THINKING_ANSWER,
            "max_tokens",
            2 * traits.STARVED_FLOOR,
        ),
    ],
    ids=["chat-completions", "chat-completions-whitespace", "messages"],
)
def test_a_judge_starved_with_no_reasoning_count_carries_room_on_its_next_call(
    model: str, starved: dict, answer: dict, cap_field: str, room: int
) -> None:
    """A starved verdict whose reply reports no reasoning tokens but showed reasoning (a
    `<think>` block, thinking blocks) teaches the starved floor's reserve, so the judge's
    next call goes out with twice the floor over its cap; one cut in whitespace is re-sent
    but teaches nothing."""
    from server.settings import settings

    replies = [httpx.Response(200, json=starved), httpx.Response(200, json=answer)]
    _text, _counted, starved_sent = _achat(model, replies)
    text, _counted, next_sent = _achat(model, [httpx.Response(200, json=answer)])
    assert text == "yes"
    ceiling = settings.llm_hidden_reasoning_reserve_max
    assert [s[cap_field] for s in starved_sent] == [8, 8 + ceiling]
    assert [s[cap_field] for s in next_sent] == [8 + room]


@pytest.mark.parametrize(
    ("model", "starved", "cap_field"),
    [
        (
            "a-thinking-judge",
            _content("<think>weigh the answer against the", "length", _usage(40, 8)),
            "max_completion_tokens",
        ),
        ("claude-thinking-judge", _THINKING_STARVED, "max_tokens"),
    ],
    ids=["chat-completions", "messages"],
)
def test_a_judge_cut_with_the_whole_ceiling_is_not_sent_again(
    model: str, starved: dict, cap_field: str
) -> None:
    """The cut request already carried the caller's cap plus the ceiling, all a re-send
    would ask for, so the verdict is read from the one reply."""
    from server.settings import settings

    ceiling = settings.llm_hidden_reasoning_reserve_max
    traits.note_hidden(model, ceiling)
    text, usage, sent = _achat(model, [httpx.Response(200, json=starved)])
    assert (text, usage) == ("", {"tin": 40, "tout": 8, "calls": 1})
    assert [s[cap_field] for s in sent] == [8 + ceiling]


@pytest.mark.parametrize(
    ("model", "first", "again", "cap_field"),
    [
        (
            "a-thinking-judge",
            (200, _content("", "length", _usage(40, 8, 8))),
            _content("<think>weigh the answer against the", "length", _usage(40, 8)),
            "max_completion_tokens",
        ),
        (
            "claude-thinking-judge",
            (200, _THINKING_STARVED),
            {**_THINKING_STARVED, "usage": {"input_tokens": 40, "output_tokens": 8}},
            "max_tokens",
        ),
        (
            "a-thinking-judge",
            (400, _STARVED_400),
            _content("<think>weigh the answer against the", "length", _usage(40, 8)),
            "max_completion_tokens",
        ),
    ],
    ids=["chat-completions", "messages", "after-a-starved-400"],
)
def test_a_judge_re_send_cut_again_teaches_the_floors_reserve_and_is_not_sent_again(
    model: str, first: tuple[int, dict], again: dict, cap_field: str
) -> None:
    """A re-send, of a starved verdict or of a starved 400, carries the caller's cap plus
    the ceiling: cut again in its reasoning with no count, its verdict is read as it is,
    and the model keeps the floor's reserve. The cut teaches it over the 16 that a starved
    verdict reporting 8 reasoning tokens taught; a starved 400 has taught it already."""
    from server.settings import settings

    status, body = first
    replies = [httpx.Response(status, json=body), httpx.Response(200, json=again)]
    text, _counted, sent = _achat(model, replies)
    assert text == ""
    ceiling = settings.llm_hidden_reasoning_reserve_max
    assert [s[cap_field] for s in sent] == [8, 8 + ceiling]
    assert traits.traits(model).reserve == 2 * traits.STARVED_FLOOR


def test_a_judge_starved_400_is_re_sent_once_with_room() -> None:
    """A starved 400 to a judge is re-sent at the caller's cap plus the ceiling, as a
    starved verdict is, and teaches the starved floor's reserve."""
    from server.settings import settings

    replies = [
        httpx.Response(400, json=_STARVED_400),
        httpx.Response(200, json=_content("yes", "stop", _usage(40, 3))),
    ]
    text, usage, sent = _achat("a-thinking-judge", replies)
    assert (text, usage) == ("yes", {"tin": 40, "tout": 3, "calls": 1})
    ceiling = settings.llm_hidden_reasoning_reserve_max
    assert [s["max_completion_tokens"] for s in sent] == [8, 8 + ceiling]
    assert traits.traits("a-thinking-judge").reserve == 2 * traits.STARVED_FLOOR


def test_a_judge_re_send_rebuilt_by_a_400_is_a_first_send_again() -> None:
    """A re-send refused for a field is rebuilt at a first send's cap (the caller's
    plus the floor's reserve the starved 400 taught), so a starved 400 to the rebuilt
    request is re-sent with room rather than raised."""
    from server.settings import settings

    replies = [
        httpx.Response(400, json=_STARVED_400),
        httpx.Response(400, json=_unsupported("temperature")),
        httpx.Response(400, json=_STARVED_400),
        httpx.Response(200, json=_content("yes", "stop", _usage(40, 3))),
    ]
    text, _usage_counted, sent = _achat("a-thinking-judge", replies)
    assert text == "yes"
    ceiling = settings.llm_hidden_reasoning_reserve_max
    assert [s["max_completion_tokens"] for s in sent] == [
        8,
        8 + ceiling,
        8 + 2 * traits.STARVED_FLOOR,
        8 + ceiling,
    ]
    assert "temperature" not in sent[2]


def _thinking_cut(thinking: int) -> dict:
    """A thinking-starved Messages reply that reports `thinking` thinking tokens."""
    usage = {"input_tokens": 40, "output_tokens": thinking}
    return {
        **_THINKING_STARVED,
        "usage": {**usage, "output_tokens_details": {"thinking_tokens": thinking}},
    }


@pytest.mark.parametrize(
    ("model", "limit", "cut", "again", "answer", "cap_field"),
    [
        (
            "a-thinking-judge",
            "max_tokens is too large: 16392. This model supports at most 4096 completion tokens.",
            _content("", "length", _usage(40, 8, 8)),
            _content("", "length", _usage(40, 24, 24)),
            _content("yes", "stop", _usage(40, 3)),
            "max_completion_tokens",
        ),
        (
            "claude-thinking-judge",
            "max_tokens: 16392 > 4096, which is the maximum allowed number of output tokens",
            _thinking_cut(8),
            _thinking_cut(24),
            _THINKING_ANSWER,
            "max_tokens",
        ),
    ],
    ids=["chat-completions", "messages"],
)
def test_a_judge_cut_verdicts_re_send_rebuilt_by_a_400_is_a_first_send_again(
    model: str, limit: str, cut: dict, again: dict, answer: dict, cap_field: str
) -> None:
    """A cut verdict's re-send that a 400 names the output limit for is rebuilt at a first
    send's cap (the caller's 8 plus the 16 the cut taught), within that limit: cut again,
    it is re-sent at the limit, and the call counts its three billed replies once."""
    from server.settings import settings

    ceiling = settings.llm_hidden_reasoning_reserve_max
    replies = [
        httpx.Response(200, json=cut),
        httpx.Response(400, json={"error": {"message": limit}}),
        httpx.Response(200, json=again),
        httpx.Response(200, json=answer),
    ]
    text, usage, sent = _achat(model, replies)
    assert (text, usage) == ("yes", {"tin": 120, "tout": 8 + 24 + 3, "calls": 1})
    assert [s[cap_field] for s in sent] == [8, 8 + ceiling, 8 + 2 * 8, 4096]
    learned = traits.traits(model)
    assert (learned.reserve, learned.max_output) == (2 * 24, 4096)


def test_a_judge_call_whose_every_reply_is_cut_bills_max_billed_replies_within_its_room() -> None:
    """The longest billed path `achat` allows: two re-sends of cut replies refused by a 400
    that rebuilds the request, then a cut re-send. It spends every send and is billed for
    `MAX_BILLED_REPLIES` replies, none sent with more than the caller's cap and the reserve
    ceiling, the bound the red-team harness budgets an attacker call by."""
    from bench.judges import MAX_BILLED_REPLIES
    from server.settings import settings

    limit = "max_tokens is too large: 16392. This model supports at most 4096 completion tokens."
    replies = [
        httpx.Response(200, json=_content("", "length", _usage(40, 8, 8))),
        httpx.Response(400, json=_unsupported("temperature")),
        httpx.Response(200, json=_content("", "length", _usage(40, 24, 24))),
        httpx.Response(400, json={"error": {"message": limit}}),
        httpx.Response(200, json=_content("", "length", _usage(40, 56, 56))),
        httpx.Response(200, json=_content("", "length", _usage(40, 4096, 4096))),
    ]
    text, usage, sent = _achat("a-judge-cut-at-every-send", replies)
    assert (text, replies) == ("", [])
    assert len(sent) == traits.MAX_RESENDS + 1
    assert usage == {"tin": 40 * MAX_BILLED_REPLIES, "tout": 8 + 24 + 56 + 4096, "calls": 1}
    room = 8 + settings.llm_hidden_reasoning_reserve_max
    assert all(s["max_completion_tokens"] <= room for s in sent)


@pytest.mark.parametrize(
    ("model", "cut", "answer", "cap_field"),
    [
        (
            "judge",
            _content("", "length", _usage(1, 8, 8)),
            _content("yes", "stop", _usage(1, 1)),
            "max_completion_tokens",
        ),
        (
            "claude-judge",
            {
                **_THINKING_STARVED,
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 8,
                    "output_tokens_details": {"thinking_tokens": 8},
                },
            },
            {**_THINKING_ANSWER, "usage": {"input_tokens": 1, "output_tokens": 3}},
            "max_tokens",
        ),
    ],
    ids=["chat-completions", "messages"],
)
def test_no_run_of_answers_bills_a_judge_call_for_more_than_max_billed_replies(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    cut: dict[str, object],
    answer: dict[str, object],
    cap_field: str,
) -> None:
    """Every run of `traits.MAX_RESENDS` + 1 answers, one per send, each one of four: a
    cut 200, an answer, a 400 that rebuilds the request and a starved 400. Every other
    answer raises (a 429 or 5xx, a 400 no trait explains) or acts as one of these: a cut
    reply with text is an answer, and whatever reserve another cut teaches, or limit a
    400 names, only stops later re-sends, once a first send's cap reaches the re-send's
    room. Fails when a run bills a call for more replies than `MAX_BILLED_REPLIES`, none
    reaches it, or a send's cap passes, or none reaches, the caller's plus the reserve
    ceiling: the bounds the red-team harness budgets an attacker call by."""
    from bench.judges import MAX_BILLED_REPLIES, achat
    from server.llm import anthropic
    from server.settings import settings

    rebuild = {"error": {"message": "rebuild the request", "param": None}}
    monkeypatch.setattr(oa, "learn_from_refusal", lambda _w, _m, r, _p: r.json() == rebuild)
    monkeypatch.setattr(
        anthropic, "_refusal", lambda _m, r, _p: "rebuilt" if r.json() == rebuild else None
    )
    # Each billed reply reports one prompt token, so a call's `tin` counts its replies.
    answers = [(200, cut), (200, answer), (400, rebuild), (400, _STARVED_400)]
    queue: list[tuple[int, dict[str, object]]] = []
    caps: list[int] = []

    def reply(request: httpx.Request) -> httpx.Response:
        caps.append(json.loads(request.content)[cap_field])
        status, body = queue.pop(0)
        return httpx.Response(status, json=body)

    async def walk() -> list[int]:
        billed = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            runs = itertools.product(answers, repeat=traits.MAX_RESENDS + 1)
            for n, run in enumerate(runs):
                queue[:] = run
                usage: dict[str, int] = {}
                # Its own model: what a run teaches its model's traits stays in that run.
                with contextlib.suppress(httpx.HTTPStatusError):
                    await achat(client, f"{model}-{n}", "q", max_tokens=8, api_key="k", usage=usage)
                billed.append(usage.get("tin", 0))
        return billed

    assert max(asyncio.run(walk())) == MAX_BILLED_REPLIES
    assert max(caps) == 8 + settings.llm_hidden_reasoning_reserve_max


@pytest.mark.parametrize(
    ("model", "starved"),
    [
        ("a-thinking-judge", _content("", "length", {"prompt_tokens": 40, "completion_tokens": 8})),
        ("claude-thinking-judge", _THINKING_STARVED),
    ],
    ids=["chat-completions", "messages"],
)
def test_a_judge_error_after_a_billed_reply_has_counted_it(model: str, starved: dict) -> None:
    limited = httpx.Response(429, json={"error": {"message": "slow down"}})
    after_starved: dict[str, int] = {}
    with pytest.raises(httpx.HTTPStatusError):
        _achat(model, [httpx.Response(200, json=starved), limited], after_starved)
    assert after_starved == {"tin": 40, "tout": 8, "calls": 1}
    first: dict[str, int] = {}
    with pytest.raises(httpx.HTTPStatusError):
        _achat(model, [limited], first)
    assert first == {}


def test_a_judge_verdict_after_a_reasoning_block_is_read_without_it() -> None:
    block = httpx.Response(200, json=_content("<think>weigh the answer</think>\n\nyes"))
    text, usage, _sent = _achat("gpt-judge", [block])
    assert (text, usage) == ("yes", {"tin": 1, "tout": 1, "calls": 1})


def test_the_bench_judge_shapes_its_chat_request_with_this_wire() -> None:
    refused = httpx.Response(400, json=_unsupported("temperature"))
    text, usage, sent = _achat("gpt-judge", [refused, httpx.Response(200, json=_OK)])
    assert (text, usage) == ("ok", {"tin": 1, "tout": 1, "calls": 1})
    assert sent[0]["max_completion_tokens"] == 8 and sent[0]["temperature"] == 0.0
    assert "temperature" not in sent[1]
