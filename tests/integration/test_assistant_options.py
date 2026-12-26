"""The assistant's per-answer options against a live server: the chat route reads them
from the body's `loom` object and `assistant.ask` from its own fields, a refused value
is the caller's 422 on both surfaces, a `loom` key the server does not read is named in
`ignored_args`, `assistant.ask` applies its citation options and still names a field it
does not have, and an answer ends with its completion, which says whether a reasoning
effort was sent and whose prompt-cache figures the answer's own row of `cost.summary` by
run holds. `clarify` is read, and an answer that asks nothing carries no clarification.

The refusals come before any model call, so they run against any server. The answer
runs only where `LOOM_TEST_ASSISTANT_OFFLINE=1` states that the server's assistant
answers with its offline provider (`LOOM_ASSISTANT_PROVIDER=fake`), as
`test_assistant_history.py` runs.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._cost_calls import window
from tests.integration._eventually import acl_change_adopted_async, eventually
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

ROUTE = "/v1/assistant/chat/completions"
OFFLINE_SWITCH = "LOOM_TEST_ASSISTANT_OFFLINE"
# The model the offline provider answers as (server/assistant/app/service.py).
OFFLINE_MODEL = "fake-echo-1"
# Longer than the longest an answer may run: the assistant refuses a token that would
# expire before its answer could.
TOKEN_TTL_S = 2 * 3600


@pytest.mark.parametrize(("option", "value"), [("answer_chars", 0), ("effort", "extreme")])
async def test_a_refused_option_is_the_callers_422_on_both_surfaces(
    control_plane_url: str, mint_test_token: Callable[..., str], option: str, value: Any
) -> None:
    org, ns = unique_org("asst-options"), f"notes-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader")
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        route = await past_rate_limit(
            lambda: client.post(
                ROUTE,
                json={"messages": [{"role": "user", "content": "q"}], "loom": {option: value}},
                headers={**headers, "X-Loom-Namespace": ns},
            )
        )
        op = await past_rate_limit(
            lambda: client.post(
                "/v1/assistant.ask",
                json={"org": org, "namespace": ns, "question": "q", option: value},
                headers=headers,
            )
        )
    for refused in (route, op):
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "option_invalid")
        assert option in refused.text
    assert route.json()["detail"]["next_step"] == op.json()["detail"]["next_step"]


def _offline_only() -> None:
    if os.environ.get(OFFLINE_SWITCH) != "1":
        pytest.skip(
            f"asks the assistant a question: set {OFFLINE_SWITCH}=1 for a server whose "
            "assistant answers with its offline provider (LOOM_ASSISTANT_PROVIDER=fake)"
        )


class _Asker:
    """A viewer of a fresh namespace who asks the assistant, and an admin of its org."""

    def __init__(self, client: httpx.AsyncClient, mint_test_token: Callable[..., str]) -> None:
        self.client = client
        self.org, self.ns = unique_org("asst-options"), f"notes-{uuid.uuid4().hex[:6]}"
        self.viewer = mint_test_token(
            org=self.org,
            namespaces=[self.ns],
            roles=["viewer"],
            subject="viewer",
            ttl_seconds=TOKEN_TTL_S,
        )
        self.admin = mint_test_token(
            org=self.org, namespaces=["*"], roles=["org_admin", "admin"], subject="ops"
        )

    async def granted(self) -> None:
        """An answer reads under a token delegated from its asker's, which is capped by the
        asker's grant on the namespace."""
        body = {"org": self.org, "namespace": self.ns, "subject": "viewer", "role": "viewer"}
        granted = await past_rate_limit(
            lambda: self.client.post(
                "/v1/grants.create", json=body, headers={"Authorization": f"Bearer {self.admin}"}
            )
        )
        assert granted.status_code == 200, granted.text
        await acl_change_adopted_async()

    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        streamed: bool,
        request_id: str,
        loom: dict[str, Any] | None = None,
    ) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {self.viewer}",
            "X-Loom-Namespace": self.ns,
            "X-Request-Id": request_id,
        }
        body = {"messages": messages, "stream": streamed, **({"loom": loom} if loom else {})}
        return await past_rate_limit(lambda: self.client.post(ROUTE, json=body, headers=headers))

    async def ask(self, fields: dict[str, Any]) -> httpx.Response:
        """`assistant.ask` in the viewer's namespace with `fields`."""
        body = {"org": self.org, "namespace": self.ns, **fields}
        headers = {"Authorization": f"Bearer {self.viewer}"}
        return await past_rate_limit(
            lambda: self.client.post("/v1/assistant.ask", json=body, headers=headers)
        )


async def test_an_answer_takes_its_options_and_ends_with_its_completion(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    _offline_only()
    question = [{"role": "user", "content": "What changed this week?"}]
    # The offline route takes no reasoning effort: the option is read, and not sent. It
    # calls no tool, so the answer asks nothing in place of answering.
    options = {"answer_chars": 400, "effort": "high", "clarify": True, "colour": "red"}

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:
        asker = _Asker(client, mint_test_token)
        await asker.granted()

        async def chat(streamed: bool, request_id: str) -> httpx.Response:
            return await asker.chat(
                question, streamed=streamed, request_id=request_id, loom=options
            )

        whole = await chat(False, "opts-whole")
        assert whole.status_code == 200, whole.text
        answered = whole.json()
        assert answered["ignored_args"] == ["loom.colour"]
        assert answered["clarification"] is None
        got = answered["completion"]
        assert (got["model"], got["request_id"]) == (OFFLINE_MODEL, "opts-whole")
        assert got["effort_applied"] is False
        # The offline route has a verified price: a tool send without usage may make the
        # cost an estimate, never an unknown.
        assert got["cost_status"] in ("reported", "estimated") and got["steps"] >= 1

        streamed = await chat(True, "opts-stream")
        assert streamed.status_code == 200, streamed.text
        frames = [
            line[5:].strip() for line in streamed.text.splitlines() if line.startswith("data:")
        ]
        assert frames[-1] == "[DONE]", f"the stream did not end: {frames[-3:]}"
        sent: list[dict[str, Any]] = [json.loads(f) for f in frames[:-1]]
        assert [f.get("object") for f in sent[-2:]] == ["loom.citations", "loom.done"], sent[-2:]
        assert sent[-2]["clarification"] is None
        done = sent[-1]
        assert done["ignored_args"] == ["loom.colour"]
        assert done["completion"]["run_id"] == done["id"]
        assert done["completion"]["request_id"] == "opts-stream"
        assert done["completion"]["effort_applied"] is False


async def test_assistant_ask_applies_its_citation_options_and_names_an_unknown_field(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    _offline_only()
    options = {"citation_retry": False, "require_quotes": True}

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:
        asker = _Asker(client, mint_test_token)
        await asker.granted()
        asked = {"question": "Which tickets are open?", **options, "quote_mode": "strict"}
        r = await asker.ask(asked)
    assert r.status_code == 200, r.text
    answer = r.json()
    assert answer["model"] == OFFLINE_MODEL, "the server's assistant is not its offline one"
    ignored = set(answer.get("ignored_args", []))
    assert "quote_mode" in ignored, answer
    assert not ignored & options.keys(), answer


async def test_an_answers_own_usage_row_holds_its_completions_cache_figures(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """The second of two answers in one conversation: `cost.summary` by run, of the
    answer's own op, holds the prompt-cache figures its completion reports. The offline
    provider reports no prompt-cache use, so both read 0: the case covers the path from
    the answer's ledger row to the summary."""
    _offline_only()
    question = [{"role": "user", "content": "What changed this week?"}]

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:
        asker = _Asker(client, mint_test_token)
        await asker.granted()
        first = await asker.chat(question, streamed=False, request_id="usage-first")
        assert first.status_code == 200, first.text
        said = first.json()["choices"][0]["message"]["content"]
        follow_up = [
            *question,
            {"role": "assistant", "content": said},
            {"role": "user", "content": "And the week before?"},
        ]
        second = await asker.chat(follow_up, streamed=False, request_id="usage-second")
        assert second.status_code == 200, second.text
        answered = second.json()
        usage, run_id = answered["completion"]["usage"], answered["id"]
        start, end = window()
        body = {
            "org": asker.org,
            "namespace": asker.ns,
            "from_date": start.isoformat(),
            "to_date": end.isoformat(),
            "group_by": ["run_id"],
            # The answer's own row: the run's tool calls carry its run id too.
            "operation": "assistant.ask",
        }

        async def row() -> dict[str, Any] | None:
            r = await past_rate_limit(
                lambda: client.post(
                    "/v1/cost.summary",
                    json=body,
                    headers={"Authorization": f"Bearer {asker.admin}"},
                )
            )
            assert r.status_code == 200, r.text
            return next((x for x in r.json()["rows"] if x["run_id"] == run_id), None)

        got = await eventually(row, max_wait=30.0, description=f"the usage row of run {run_id}")
    assert (got["ops"], got["cache_read_tokens"], got["cache_write_tokens"]) == (
        1,
        usage["cache_read"],
        usage["cache_write"],
    )
