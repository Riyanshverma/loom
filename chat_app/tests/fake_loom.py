"""A fake Loom chat route with the server's turn-key rules, served on a free port.

A turn key whose answer completed is answered 409 `completed`, one an open stream holds
409 `running`, each as the contract's `duplicate` refusal with that reason; any other key
is held while the contract's `ok` stream replays. The stream waits after its text until
the key's gate or the global gate opens. A disconnect, or a stream that stops before its
end, releases the key, and the stream's end marks it completed. A bot signs in at the
fake's token endpoint, which issues a token to any client assertion and records it. A code
redemption there gets a person's token with a refresh grant, or `redeem_error`.

`/v1/whoami` answers as Loom does for a trusted caller: a viewer bot on the home
namespace whose token ends in 30 days, acting strictly for the person the request names,
who holds a grant of their own and is active, with `who` replacing fields (`ABSENT`
drops one) and `who_error` refusing instead. `/v1/ops.capabilities` answers
`capabilities`, recording each request in `capabilities_asked`, and `/v1/health/ready`
answers `health_status`.

The stream's `loom.citations` event echoes what the answer read, as Loom does: the home
namespace and the namespaces the request's `loom` object named, and the audience it sent,
lower-cased, and `history_used` reporting every history message the request sent as read,
with `echo` replacing fields (`ABSENT` drops one) and `coverage`, when set,
replacing the fixture's coverage; `loom.done` takes the fields of `done` besides its
own. `/v1/identity.members_in` answers whether every person is in `members[group]`, with
`members_answer`, when set, sent as the answer instead and `members_error` refusing
instead. `/v1/stewardship.get` answers `stewards[target_kind]`, or not found, after
`stewardship_delay_s`, with `stewardship_error` refusing instead, recording each body and
its headers in `stewardship_asked`. `/v1/knowledge.catalog` answers `catalogs[person]`, by
the person the request acts for ('' for the app itself), or no source, with the sources of
the namespaces the request names, and `catalog_error` refusing instead, recording each
body and its headers in `catalog_asked`.

`charts` are sent as `loom.chart` events before the citations event, and `completion`
replaces fields of the stream's completion (`ABSENT` drops one).
`/v1/assistant.feedback.submit` records each body and its headers in `feedback_asked`
and keeps the latest label per run and person acted for in `labels`, each submit taking
the next of `feedback_delays_s` first while any is left; it answers the next of
`feedback_errors` instead while any is left, and as a Loom that predates the op, an
uncoded 404, while `feedback_served` is False.

`ops` names every op called, in order, the chat route as `assistant.ask`: `/v1/whoami`,
`/v1/health/ready` and the token endpoint are no ops.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import urllib.parse
from collections import Counter
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

STREAMS = Path(__file__).parent / "fixtures" / "streams"
JOURNEYS = Path(__file__).parent / "fixtures" / "journeys"
APP_SUBJECT = "sa:chat-app"
ABSENT: Any = object()  # a `who` value that drops the field from the answer
_POLL_S = 0.05
_DUPLICATE: dict[str, Any] = json.loads((STREAMS / "duplicate.jsonl").read_text(encoding="utf-8"))
_SENT = ("X-Request-Id", "X-Loom-On-Behalf-Of", "X-Loom-Unmapped-Person")
_MESSAGES = {
    "running": "an answer with this turn key is running",
    "completed": "an answer with this turn key completed",
}


def stream_events(text: str) -> list[Any]:
    """The events of a stream fixture's text, one a line. Lines end at a newline only:
    str.splitlines() also breaks at U+2028, U+2029 and U+0085, which the writer leaves
    unescaped inside strings."""
    return [json.loads(line) for line in text.split("\n") if line]


def refusal(reason: str, run_id: str) -> tuple[int, dict[str, Any]]:
    """The contract's `duplicate` refusal with this reason and run id, as the status and
    detail `FakeLoom.errors` holds."""
    changed = {"message": _MESSAGES[reason], "reason": reason, "run_id": run_id}
    return _DUPLICATE["status"], {**_DUPLICATE["detail"], **changed}


def _is(event: Any, kind: str) -> bool:
    return isinstance(event, dict) and event.get("object") == kind


def _replaced(value: Any, old: str, new: str) -> Any:
    if isinstance(value, str):
        return value.replace(old, new)
    if isinstance(value, list):
        return [_replaced(v, old, new) for v in value]
    if isinstance(value, dict):
        return {k: _replaced(v, old, new) for k, v in value.items()}
    return value


class FakeLoom:
    def __init__(self, stream: str = "ok") -> None:
        self.events = stream_events((STREAMS / f"{stream}.jsonl").read_text(encoding="utf-8"))
        self.answers: dict[str, str] = {}  # question -> the answer text to send instead
        self.errors: dict[str, tuple[int, dict[str, Any]]] = {}  # question -> status, detail
        self.cut: set[str] = set()  # questions whose stream stops before `[DONE]`
        self.requests: list[str] = []  # the turn key of each request, in order
        self.bearers: list[str] = []  # the Authorization header of each request, in order
        self.token_forms: list[dict[str, str]] = []  # each token request's form
        self.redeem_error: tuple[int, dict[str, Any]] | None = None  # status, body
        self.questions: list[str] = []
        self.messages: list[list[dict[str, Any]]] = []  # each request's messages, in order
        # The request id, the person acted for and the unmapped person of each request.
        self.headers: list[dict[str, str]] = []
        self.who: dict[str, Any] = {}  # fields replacing whoami's answer
        self.who_error: tuple[int, dict[str, Any]] | None = None
        self.who_asked: list[dict[str, str]] = []  # the headers and query of each whoami
        self.ceiling: list[dict[str, Any]] = [
            {"namespace": "handbook", "open": True, "granted": True}
        ]
        self.capabilities: dict[str, Any] = {
            "audit_reads_required": "off",
            "ops": [
                {"name": "assistant.ask", "request_fields": ["question", "turn_key", "audience"]}
            ],
        }
        self.options: list[dict[str, Any]] = []  # the body's `loom` object of each request
        self.echo: dict[str, Any] = {}  # fields replacing the citations event's echo
        self.coverage: dict[str, Any] | None = None  # replaces the fixture's coverage
        self.done: dict[str, Any] = {}  # fields added to the loom.done event
        self.members: dict[str, set[str]] = {}  # `group:<id>` -> its members' emails
        self.members_answer: dict[str, Any] | None = None  # sent instead of the computed one
        self.members_error: tuple[int, dict[str, Any]] | None = None
        self.members_asked: list[dict[str, Any]] = []  # each identity.members_in body
        self.capabilities_asked: list[dict[str, Any]] = []  # each request's body
        self.stewards: dict[str, dict[str, Any]] = {}  # target kind -> stewardship.get answer
        self.stewardship_delay_s = 0.0
        self.stewardship_error: tuple[int, dict[str, Any]] | None = None
        # The body and the headers of each stewardship.get.
        self.stewardship_asked: list[tuple[dict[str, Any], dict[str, str]]] = []
        self.catalogs: dict[str, dict[str, Any]] = {}  # person acted for -> the answer
        self.catalog_error: tuple[int, dict[str, Any]] | None = None
        # The body and the headers of each knowledge.catalog.
        self.catalog_asked: list[tuple[dict[str, Any], dict[str, str]]] = []
        self.ops: list[str] = []  # every op called, in order
        self.health_status = 200
        self.charts: list[dict[str, Any]] = []  # each a `loom.chart` event's chart
        self.completion: dict[str, Any] = {}  # fields replacing the completion's
        self.feedback_served = True
        self.feedback_errors: list[tuple[int, dict[str, Any]]] = []  # status, detail
        self.feedback_delays_s: list[float] = []  # how long each next submit takes
        self.feedback_asked: list[tuple[dict[str, Any], dict[str, str]]] = []
        self.labels: dict[tuple[str, str], str] = {}  # (run, person) -> latest label
        # question -> an error event sent once the stream started
        self.stream_errors: dict[str, dict[str, Any]] = {}
        # "loom:first" and "loom:[DONE]" as each stream sends them; a test may add its
        # own calls to the same list to order them against the stream.
        self.trace: list[str] = []
        self.completions: Counter[str] = Counter()
        self.disconnects: Counter[str] = Counter()
        self.refused: Counter[str] = Counter()  # 409s by reason
        self.gate = threading.Event()  # the global gate
        self.gate.set()
        self._gates: dict[str, threading.Event] = {}
        self._open: dict[str, str] = {}  # key -> run id of the stream holding it
        self._completed: dict[str, str] = {}
        self._runs = 0
        self._lock = threading.Lock()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.url = ""

    def key_gate(self, key: str) -> threading.Event:
        with self._lock:
            return self._gates.setdefault(key, threading.Event())

    def complete(self, key: str, run_id: str = "run-earlier") -> None:
        """An answer for `key` completed before this test asks."""
        with self._lock:
            self._completed[key] = run_id

    def open_keys(self) -> set[str]:
        with self._lock:
            return set(self._open)

    def _claim(self, key: str) -> tuple[str, str]:
        """('', run_id) for a key this request now holds, else (reason, run_id)."""
        with self._lock:
            if key in self._completed:
                return "completed", self._completed[key]
            if key in self._open:
                return "running", self._open[key]
            self._runs += 1
            run_id = f"run-{self._runs}"
            self._open[key] = run_id
            return "", run_id

    def _end(self, key: str, *, completed: bool) -> None:
        with self._lock:
            run_id = self._open.pop(key, "")
            if completed:
                self._completed[key] = run_id
                self.completions[key] += 1
            else:
                self.disconnects[key] += 1

    async def _chat(self, request: Request) -> Response:
        body = await request.json()
        options = dict(body.get("loom") or {})
        key = str(options.get("turn_key") or "")
        question = str(body["messages"][-1]["content"])
        request_id = request.headers.get("X-Request-Id", "")
        sent = {name: request.headers.get(name, "") for name in _SENT}
        with self._lock:
            self.ops.append("assistant.ask")
            self.options.append(options)
            self.requests.append(key)
            self.bearers.append(request.headers.get("Authorization", ""))
            self.questions.append(question)
            self.messages.append(list(body["messages"]))
            self.headers.append(sent)
        if question in self.errors:
            status, detail = self.errors[question]
            return JSONResponse({"detail": detail}, status, {"X-Request-Id": request_id})
        reason, run_id = self._claim(key)
        if reason:
            with self._lock:
                self.refused[reason] += 1
            status, detail = refusal(reason, run_id)
            return JSONResponse({"detail": detail}, status, {"X-Request-Id": request_id})
        read = len(body["messages"]) - 1
        events = [
            self._echoed(e, options, read) for e in _replaced(self.events, "<run_id>", run_id)
        ]
        if self.charts:
            at = next(i for i, e in enumerate(events) if _is(e, "loom.citations"))
            charts = [
                {"object": "loom.chart", "id": run_id, "choices": [], "chart": c}
                for c in self.charts
            ]
            events = [*events[:at], *charts, *events[at:]]
        if question in self.stream_errors:
            events = [events[0], {"error": self.stream_errors[question]}]
        answer = self.answers.get(question)
        return StreamingResponse(
            self._stream(request, key, events, answer, request_id, cut=question in self.cut),
            media_type="text/event-stream",
            headers={"X-Request-Id": request_id},
        )

    def _echoed(self, event: Any, options: dict[str, Any], read: int) -> Any:
        if not isinstance(event, dict) or event.get("object") != "loom.citations":
            return event
        echo: dict[str, Any] = {
            "namespaces_read": ["handbook", *(options.get("namespaces") or [])],
            "namespaces_unread_count": 0,
            "history_used": {"read": read, "left_out": 0, "cut": 0},
        }
        if options.get("audience") is not None:
            echo["audience"] = str(options["audience"]).strip().lower()
        echo |= self.echo
        if self.coverage is not None:
            echo["coverage"] = self.coverage
        return {k: v for k, v in (event | echo).items() if v is not ABSENT}

    async def _members_in(self, request: Request) -> Response:
        body = await request.json()
        with self._lock:
            self.ops.append("identity.members_in")
            self.members_asked.append(body)
        if self.members_error is not None:
            status, detail = self.members_error
            return JSONResponse({"detail": detail}, status)
        if self.members_answer is not None:
            return JSONResponse(self.members_answer)
        members = self.members.get(str(body.get("group")), set())
        persons = [str(p) for p in body.get("persons") or []]
        return JSONResponse({"all_members": all(p in members for p in persons), "unresolved": 0})

    async def _stewardship(self, request: Request) -> Response:
        body = await request.json()
        with self._lock:
            self.ops.append("stewardship.get")
            self.stewardship_asked.append((body, {n: request.headers.get(n, "") for n in _SENT}))
        if self.stewardship_delay_s:
            await asyncio.sleep(self.stewardship_delay_s)
        if self.stewardship_error is not None:
            status, detail = self.stewardship_error
            return JSONResponse({"detail": detail}, status)
        found = self.stewards.get(str(body.get("target_kind")))
        return JSONResponse(found if found is not None else {"found": False, "reviews": []})

    async def _catalog(self, request: Request) -> Response:
        body = await request.json()
        sent = {n: request.headers.get(n, "") for n in _SENT}
        with self._lock:
            self.ops.append("knowledge.catalog")
            self.catalog_asked.append((body, sent))
        if self.catalog_error is not None:
            status, detail = self.catalog_error
            return JSONResponse({"detail": detail}, status)
        answer = self.catalogs.get(sent["X-Loom-On-Behalf-Of"], {"sources": []})
        named = {body.get("namespace"), *body.get("namespaces", ())}
        sources = [c for c in answer.get("sources", ()) if c.get("namespace") in named]
        return JSONResponse({**answer, "sources": sources})

    async def _feedback(self, request: Request) -> Response:
        body = await request.json()
        sent = {n: request.headers.get(n, "") for n in _SENT}
        with self._lock:
            self.ops.append("assistant.feedback.submit")
            self.feedback_asked.append((body, sent))
            error = self.feedback_errors.pop(0) if self.feedback_errors else None
            delay_s = self.feedback_delays_s.pop(0) if self.feedback_delays_s else 0.0
        await asyncio.sleep(delay_s)
        if not self.feedback_served:
            return JSONResponse({"detail": "Not Found"}, 404)
        if error is not None:
            status, detail = error
            return JSONResponse({"detail": detail}, status)
        with self._lock:
            self.labels[(str(body["run_id"]), sent["X-Loom-On-Behalf-Of"])] = str(body["label"])
        answer = json.loads((JOURNEYS / "feedback_submit.json").read_text(encoding="utf-8"))
        return JSONResponse(answer["answer"] | {"run_id": body["run_id"], "label": body["label"]})

    async def _whoami(self, request: Request) -> Response:
        asked = {name: request.headers.get(name, "") for name in _SENT}
        ceiling = request.query_params.get("ceiling_access") == "true"
        asked["ceiling_access"] = str(ceiling).lower()
        with self._lock:
            self.who_asked.append(asked)
        if self.who_error is not None:
            status, detail = self.who_error
            return JSONResponse({"detail": detail}, status)
        person = asked["X-Loom-On-Behalf-Of"]
        body: dict[str, Any] = {
            "authenticated": True,
            "subject": APP_SUBJECT,
            "namespaces": ["handbook"],
            "wielded_roles": [],
            "ns_roles": {"handbook": "viewer"},
            "exp": int(time.time()) + 30 * 86_400,
            "effective_subject": person or APP_SUBJECT,
            "impersonated_by": APP_SUBJECT if person else "",
        }
        if person:
            body |= {
                "acting_for_mode": "strict",
                "holds_own_grant": True,
                "acted_for_active": True,
            }
        if ceiling:
            body["ceiling_access"] = self.ceiling
        body |= self.who
        return JSONResponse({k: v for k, v in body.items() if v is not ABSENT})

    async def _capabilities(self, request: Request) -> Response:
        body = await request.json()
        with self._lock:
            self.ops.append("ops.capabilities")
            self.capabilities_asked.append(body)
        return JSONResponse(self.capabilities)

    async def _health(self, request: Request) -> Response:
        return JSONResponse({}, self.health_status)

    async def _stream(
        self,
        request: Request,
        key: str,
        events: list[Any],
        answer: str | None,
        request_id: str,
        *,
        cut: bool,
    ) -> Any:
        completed = False
        gate = self.key_gate(key)
        try:
            self.trace.append("loom:first")
            for event in events:
                if event == "[DONE]":
                    if cut:
                        return
                    self.trace.append("loom:[DONE]")
                    yield "data: [DONE]\n\n"
                    continue
                if event.get("object") == "loom.text_done":
                    while not (self.gate.is_set() or gate.is_set()):
                        if await request.is_disconnected():
                            return
                        await asyncio.sleep(_POLL_S)
                if event.get("object") == "loom.done":
                    done = event["completion"] | {"request_id": request_id} | self.completion
                    event["completion"] = {k: v for k, v in done.items() if v is not ABSENT}
                    event |= self.done
                if answer is not None:
                    for choice in event.get("choices") or []:
                        if (choice.get("delta") or {}).get("content"):
                            choice["delta"]["content"] = answer
                yield f"data: {json.dumps(event)}\n\n"
            # A stream cut before its end left the answer unfinished.
            completed = "[DONE]" in events
        finally:
            self._end(key, completed=completed)

    async def _metadata(self, request: Request) -> Response:
        return JSONResponse({"issuer": self.url, "token_endpoint": f"{self.url}/oauth/token"})

    async def _token(self, request: Request) -> Response:
        form = dict(urllib.parse.parse_qsl((await request.body()).decode()))
        with self._lock:
            self.token_forms.append(form)
            n = len(self.token_forms)
        if form.get("grant_type") != "authorization_code":
            issued = f"bot-token-{n}"
            return JSONResponse(
                {"access_token": issued, "token_type": "Bearer", "expires_in": 3600}
            )
        if self.redeem_error is not None:
            status, body = self.redeem_error
            return JSONResponse(body, status)
        person = {"access_token": f"person-token-{n}", "token_type": "Bearer", "expires_in": 300}
        return JSONResponse({**person, "refresh_token": f"grant-{n}"})

    def start(self) -> FakeLoom:
        app = Starlette(
            routes=[
                Route("/v1/assistant/chat/completions", self._chat, methods=["POST"]),
                Route("/.well-known/oauth-authorization-server", self._metadata),
                Route("/oauth/token", self._token, methods=["POST"]),
                Route("/v1/whoami", self._whoami, methods=["GET"]),
                Route("/v1/ops.capabilities", self._capabilities, methods=["POST"]),
                Route("/v1/identity.members_in", self._members_in, methods=["POST"]),
                Route("/v1/stewardship.get", self._stewardship, methods=["POST"]),
                Route("/v1/knowledge.catalog", self._catalog, methods=["POST"]),
                Route("/v1/assistant.feedback.submit", self._feedback, methods=["POST"]),
                Route("/v1/health/ready", self._health, methods=["GET"]),
            ]
        )
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        config = uvicorn.Config(app, log_level="warning", lifespan="off")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("the fake Loom did not start")
            time.sleep(0.01)
        return self

    def stop(self) -> None:
        if self._server is not None and self._thread is not None:
            self._server.should_exit = True
            self._thread.join(10)
