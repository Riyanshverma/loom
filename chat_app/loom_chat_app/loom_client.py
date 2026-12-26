"""The app's way to Loom: the assistant's chat route, through the Python SDK.

The app asks as a trusted caller: acting for the person who posted the question, as
itself for an automation, or as itself naming a person Loom cannot map
(`X-Loom-Unmapped-Person`). Each question carries its turn id as the turn key, so Loom
runs one answer per turn however many replicas ask, and tells a second asker whether
that answer is still running or completed. It carries the turn's request id, so Loom's
ledger row of the answer is found by the id the turn's notes show. `classify` decides
what a turn does after a failure. `whoami` and `call` are the checks the app makes before
it asks, `members_in` whether a conversation's members all belong to a group, and
`feedback` records a person's label of an answer acting for them. The client keeps when
Loom last refused a request for want of room, and `no_room_within` tells the status
command whether that was lately.
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import loom
from loom.assistant import (
    AssistantAnswer,
    AssistantChart,
    AssistantCitation,
    AssistantCompletion,
    AssistantHistoryUsed,
    AssistantNotChecked,
    AssistantProgress,
    AssistantStep,
    AssistantTextRetry,
    ChartDropped,
)
from loom.errors import LoomError
from loom.machine import MachineLogin

from loom_chat_app import inventory, logs
from loom_chat_app.config import RENEW_AHEAD_S, ChatAppConfig, ConfigError

AGENT_NAME = "chat-app"
# The header naming a person Loom has no account for, which a trusted caller asking as
# itself sends.
UNMAPPED_HEADER = "X-Loom-Unmapped-Person"
# Seconds an OVERLOADED answer waits when Loom names no wait.
OVERLOADED_WAIT_S = 5.0
# The codes of a request Loom refused for want of room.
_NO_ROOM = frozenset({"OVERLOADED", "RATE_LIMITED"})


@dataclass(frozen=True)
class Asker:
    # app and automation: the app asks as itself; person: acting for `subject`;
    # unmapped: as itself, naming `platform_user`.
    kind: Literal["app", "person", "automation", "unmapped"]
    subject: str = ""  # person: the verified email, case-folded
    platform_user: str = ""  # unmapped: the platform user id


@dataclass(frozen=True)
class AskRequest:
    question: str
    history: Sequence[Mapping[str, str]]
    turn_key: str
    request_id: str
    asker: Asker
    options: Mapping[str, Any]


@dataclass(frozen=True)
class AnswerResult:
    text: str
    run_id: str
    outcome: str
    citations: tuple[AssistantCitation, ...]
    # What the answer echoed: the audience it was read for ('' for none) and the
    # namespaces it read (empty when Loom named none).
    audience: str = ""
    namespaces_read: tuple[str, ...] = ()
    # The coverage of its searches: what they left out, by reason; None without one.
    coverage: Mapping[str, Any] | None = None
    # What Loom did with the history to fit its budget; None from a server that does
    # not fit it.
    history_used: AssistantHistoryUsed | None = None
    # How far the answer rests on what Loom holds: supported, unsupported, unchecked or
    # none, for an answer that found nothing.
    support: str = "unchecked"
    # One entry per distinct search the answer ran, as its sources and filters read.
    searched: tuple[str, ...] = ()
    # Whether it stopped early as a budget ran out, and the calls refused after that.
    wrapped_up: bool = False
    not_checked: tuple[AssistantNotChecked, ...] = ()
    # Its time and cost; None when the stream carried no completion.
    completion: AssistantCompletion | None = None
    # The charts it declared over its own query results, in order, and those Loom left
    # out, each with why.
    charts: tuple[AssistantChart, ...] = ()
    charts_dropped: tuple[ChartDropped, ...] = ()
    # Whether its run takes a label: None when the completion does not say, as from a
    # Loom that predates labels, never read as False; and how long a label's note may be.
    feedback_recorded: bool | None = None
    feedback_note_chars: int = 0
    # Why Loom's outbound screen held the answer back from the audience: block or
    # unavailable; '' when it did not.
    screen_withheld: str = ""


@dataclass(frozen=True)
class Step:
    """The steps the answer took so far, at each progress event."""

    steps: tuple[AssistantStep, ...]


@dataclass(frozen=True)
class TextRetry:
    """The text streamed so far is void: the answer writes it again."""


@dataclass(frozen=True)
class Final:
    """The whole answer, after the stream ended: the only input a post is built from."""

    answer: AnswerResult


LoomEvent = Step | TextRetry | Final


class LoomFailure(Exception):
    """Loom refused or failed the question. `reason`, `next_step` and `outcome` are
    Loom's own fields ('' from a server that sends none); `detail` is the error's whole
    detail, `{}` for a failure no answer carried."""

    def __init__(
        self,
        code: str,
        *,
        status: int,
        reason: str = "",
        next_step: str = "",
        outcome: str = "",
        request_id: str = "",
        run_id: str = "",
        retryable: bool = False,
        retry_after_s: float | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.reason = reason
        self.next_step = next_step
        self.outcome = outcome
        self.request_id = request_id
        self.run_id = run_id
        self.retryable = retryable
        self.retry_after_s = retry_after_s  # the wait Loom asked for, when it named one
        self.detail: Mapping[str, Any] = detail or {}

    @classmethod
    def of(cls, e: LoomError, request_id: str) -> LoomFailure:
        detail = e.detail

        def text(key: str) -> str:
            return str(detail.get(key) or "")

        return cls(
            e.code,
            status=e.status,
            reason=text("reason"),
            next_step=text("next_step"),
            outcome=text("outcome"),
            request_id=e.request_id or request_id,
            run_id=text("run_id"),
            # A status-0 `dependency` error: no answer came, or the response broke off
            # before its end. The SDK never resends a streamed answer, but the turn key
            # makes a resend safe; at the attempt limit the turn is dead-lettered. Any
            # other status-0 error refused the app's own credential (`auth`) or a request
            # the SDK will not send (`input`): it keeps the SDK's flag, so the turn
            # settles `failed` at once, as after a 401, and never `dead`.
            retryable=e.retryable or (e.status == 0 and e.category == "dependency"),
            retry_after_s=_wait(e),
            detail=detail,
        )

    @classmethod
    def empty(cls, req: AskRequest) -> LoomFailure:
        """The stream ended with no answer and no error."""
        return cls("NO_ANSWER", status=0, request_id=req.request_id, retryable=True)

    @classmethod
    def no_token(cls, request_id: str) -> LoomFailure:
        """The token file has held no usable token since the app started; nothing was
        sent."""
        return cls("NO_TOKEN", status=0, request_id=request_id, retryable=True)


@dataclass(frozen=True)
class PostNote:
    """Post the note `entry` and settle the turn failed with `outcome` and `reason`."""

    entry: str
    vars: Mapping[str, str]
    outcome: str
    reason: str


@dataclass(frozen=True)
class Retry:
    """Back to `stored` after `after_s`, the attempt counted."""

    after_s: float
    reason: str


@dataclass(frozen=True)
class Requeue:
    """Loom had no room for the answer: back to `admitted` after `after_s`, the attempt
    not counted and the turn's wait for a slot kept, unless that wait would pass
    `limits.queue_wait_s`."""

    after_s: float
    reason: str


Action = PostNote | Retry | Requeue

# The outcomes asking again cannot change: their note says where to get help.
_HELPED = frozenset({"refused", "disabled", "misconfigured"})
_NOT_IDENTIFIER = re.compile(r"[^a-z0-9_:.-]")


def bounded(text: str) -> str:
    """An outcome or reason Loom sent, as the store and the metrics keep one: at most 48
    of a-z, 0-9, `_`, `:`, `.` and `-`."""
    return _NOT_IDENTIFIER.sub("_", text.lower())[:48]


def classify(f: LoomFailure, *, help_pointer: str, lease_ttl_s: int, backoff_s: float) -> Action:
    """What a turn does after Loom refused or failed its question. The asker reads
    Loom's own next step, or a fixed sentence when Loom sent none; a failure that left
    no answer at all is asked again."""
    if f.code == "ANSWER_ALREADY_STARTED" and f.reason == "completed":
        # The answer ended and no post of it was found: the replica that ran it stopped.
        return PostNote("lost_answer", {"request_id": f.request_id}, "duplicate", "completed")
    if f.code == "ANSWER_ALREADY_STARTED" and f.reason == "running":
        # Another replica's request runs it: by the end of its lease it posted or stopped.
        return Retry(lease_ttl_s, "running")
    if (f.status == 0 and f.retryable) or (f.code == "BACKEND_UNAVAILABLE" and not f.next_step):
        # No answer came: a cut stream, a proxy's page, an unreachable server, no token yet.
        return Retry(backoff_s, bounded(f.code) or "unreachable")
    if f.code == "OVERLOADED":
        # Loom ran nothing: asking again within the turn's wait costs nothing.
        wait = max(OVERLOADED_WAIT_S if f.retry_after_s is None else f.retry_after_s, 1.0)
        return Requeue(wait, bounded(f.reason) or "overloaded")
    if f.code == "AUTH_INSUFFICIENT" and f.reason == "subject_refused":
        # Loom refused to act for the person: the app's own sentence, as for a person
        # the platform deactivated.
        vars = {"help": inventory.help_text(help_pointer)}
        return PostNote("revoked", vars, "refused", "subject_refused")
    if f.next_step:
        vars = {
            "next_step": f.next_step,
            "help": inventory.help_text(help_pointer) if f.outcome in _HELPED else "",
            "request_id": f.request_id,
        }
        return PostNote(
            "loom_failure", vars, bounded(f.outcome) or "error", bounded(f.reason or f.code)
        )
    return PostNote("unavailable", {"request_id": f.request_id}, "error", bounded(f.code))


class LoomClient:
    def __init__(
        self, app: ChatAppConfig, *, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self._cfg = cfg = app.loom
        self._monotonic = monotonic
        # When Loom last refused a request of this process for want of room, by
        # `monotonic`, which a step of the wall clock never moves; None before.
        self._no_room_at: float | None = None
        # One login per process, which renews the bot's token before it runs out.
        self._login = (
            MachineLogin(
                str(cfg.url),
                cfg.client_id,
                key_file=str(cfg.key_file),
                renew_before_s=app.readiness.token_min_left_s + RENEW_AHEAD_S,
            )
            if cfg.key_file is not None
            else None
        )
        self._token_seen: tuple[int, int, int] | None = None
        # A token file's agent is built at the first question that finds a token.
        self._agent = self._build_agent(None) if self._login is not None else None
        # Streams open on each agent: an agent replaced by a new token closes after its last.
        self._streams: dict[loom.Agent, int] = {}

    @property
    def bot_agent(self) -> loom.Agent:
        """The agent on the bot's login, whose key a code redemption and a delegation
        exchange prove. The config refuses delegation with a token file."""
        agent = self._agent
        if self._login is None or agent is None:
            detail = "consented delegation needs the bot's key"
            raise ConfigError("delegation_needs_key", "delegation.enabled", detail)
        return agent

    def _build_agent(self, bearer: str | None) -> loom.Agent:
        """An agent on the bot's login, else on `bearer`, which is never blank. Either is
        the one credential: the SDK reads no other, as it would after a blank bearer."""
        cfg = self._cfg
        return loom.Agent(
            cfg.org,
            cfg.namespace,
            AGENT_NAME,
            base_url=str(cfg.url),
            consumer=cfg.consumer,
            api_key=bearer,
            auth=self._login,
        )

    def _token_changed(self) -> str | None:
        """The token file's new bearer, when the file changed since it last held one.
        An empty or missing file, as a rotation leaves it for a moment, or one that is not
        UTF-8, holds none: the agent keeps the token it has, and the file is read again
        at the next question."""
        path = self._cfg.token_file
        if path is None:
            return None
        try:
            stat = path.stat()
            seen = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if seen == self._token_seen:
                return None
            bearer = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if not bearer:
            return None
        self._token_seen = seen
        return bearer

    @contextlib.asynccontextmanager
    async def _agent_now(self, request_id: str) -> AsyncIterator[loom.Agent]:
        """The agent on the current credential, rebuilt when the token file changed. A
        token the SDK refuses to build an agent on, such as one with a line break inside,
        counts as no token: the agent in hand is kept, and the refusal is logged once,
        since the file is read again only when it changes."""
        bearer = self._token_changed()
        if bearer is not None:
            try:
                built = self._build_agent(bearer)
            except LoomError as e:
                logs.warning("token_refused", error=type(e).__name__)
            else:
                retired, self._agent = self._agent, built
                if retired is not None and retired not in self._streams:
                    await retired.close()
        agent = self._agent
        if agent is None:
            raise LoomFailure.no_token(request_id)
        self._streams[agent] = self._streams.get(agent, 0) + 1
        try:
            yield agent
        finally:
            left = self._streams.pop(agent) - 1
            if left:
                self._streams[agent] = left
            elif agent is not self._agent:
                await agent.close()

    async def answer(self, req: AskRequest) -> AsyncIterator[LoomEvent]:
        """The events of the answer to `req`: a `Step` at each progress event, a
        `TextRetry` when the answer writes its text again, then `Final` once the stream
        ended. Text pieces never surface: nothing is posted before the answer is whole
        and its citations are checked, so the answer asks for the correction turn, whose
        voided text is never shown. A cancelled caller closes the stream, and Loom then
        releases the turn key. Every SDK error is raised as a `LoomFailure`; the bot
        login's agent is built, and refused, when the client is."""
        asker = req.asker
        unmapped = {UNMAPPED_HEADER: asker.platform_user} if asker.kind == "unmapped" else {}
        try:
            async with self._agent_now(req.request_id) as agent:
                async for event in agent.assistant.stream(
                    req.question,
                    history=[dict(h) for h in req.history],
                    namespace=self._cfg.namespace,
                    turn_key=req.turn_key,
                    request_id=req.request_id,
                    on_behalf_of=asker.subject if asker.kind == "person" else None,
                    extra_headers=unmapped,
                    progress=True,
                    citation_retry=True,
                    **req.options,
                ):
                    if isinstance(event, AssistantProgress):
                        yield Step(event.steps)
                    elif isinstance(event, AssistantTextRetry):
                        yield TextRetry()
                    elif isinstance(event, AssistantAnswer):
                        yield Final(_result(event))
        except LoomError as e:
            raise self._failure(e, req.request_id) from e

    def _failure(self, e: LoomError, request_id: str) -> LoomFailure:
        """`e` as a `LoomFailure`, its time kept when Loom had no room for the request."""
        if e.code in _NO_ROOM:
            self._no_room_at = self._monotonic()
        return LoomFailure.of(e, request_id)

    def no_room_within(self, seconds: float) -> bool:
        """Whether Loom refused a request of this process for want of room in the last
        `seconds`, measured on the clock that kept the refusal's time."""
        at = self._no_room_at
        return at is not None and self._monotonic() - at <= seconds

    async def whoami(
        self, *, on_behalf_of: str | None, request_id: str, ceiling_access: bool = False
    ) -> dict[str, Any]:
        """`/v1/whoami` for the app's token, acting for `on_behalf_of` when named, with
        `ceiling_access` asked for only when set; `LoomFailure` when Loom refused or
        could not be reached."""
        headers = {"X-Loom-On-Behalf-Of": on_behalf_of} if on_behalf_of else {}
        params = {"ceiling_access": "true"} if ceiling_access else None
        try:
            async with self._agent_now(request_id) as agent:
                return await agent.transport.request_json(
                    "GET", "/v1/whoami", params=params, headers=headers, request_id=request_id
                )
        except LoomError as e:
            raise self._failure(e, request_id) from e

    async def health_ready(self, *, request_id: str) -> int:
        """The status `/v1/health/ready` answers; `LoomFailure` when Loom answered an
        error or could not be reached."""
        try:
            async with self._agent_now(request_id) as agent:
                resp = await agent.transport.request(
                    "GET", "/v1/health/ready", request_id=request_id
                )
        except LoomError as e:
            raise self._failure(e, request_id) from e
        return resp.status_code

    async def call(
        self,
        op: str,
        body: Mapping[str, Any],
        *,
        request_id: str,
        on_behalf_of: str | None = None,
        unmapped_person: str = "",
    ) -> dict[str, Any]:
        """The op's answer to `body`, sent as given, acting for `on_behalf_of` when named,
        else naming `unmapped_person` when given; `LoomFailure` when Loom refused or could
        not be reached."""
        headers = {"X-Loom-On-Behalf-Of": on_behalf_of} if on_behalf_of else {}
        if unmapped_person and not on_behalf_of:
            headers[UNMAPPED_HEADER] = unmapped_person
        try:
            async with self._agent_now(request_id) as agent:
                result = await agent.transport.post_with_meta(
                    f"/v1/{op}", dict(body), request_id=request_id, extra_headers=headers
                )
        except LoomError as e:
            raise self._failure(e, request_id) from e
        return result.data

    async def feedback(
        self, voter: str, run_id: str, label: str, *, note: str | None, request_id: str
    ) -> None:
        """Label the answer's run acting for `voter` (a verified email), so the label is
        stored as theirs; `LoomFailure` when Loom refused or could not be reached."""
        # The SDK's `AssistantClient.feedback` sends no acting-for header or request id.
        body = {"org": self._cfg.org, "run_id": run_id, "label": label}
        await self.call(
            "assistant.feedback.submit",
            body | ({"note": note} if note else {}),
            request_id=request_id,
            on_behalf_of=voter,
        )

    async def members_in(self, group: str, persons: Sequence[str], *, request_id: str) -> bool:
        """Whether every one of `persons` (verified emails) is a member of `group`
        (`group:<id>`, one the app's bot is registered for), as the app itself;
        `LoomFailure` when Loom refused or could not be reached."""
        found = await self.call(
            "identity.members_in", {"group": group, "persons": list(persons)}, request_id=request_id
        )
        return found.get("all_members") is True and not found.get("unresolved")

    async def close(self) -> None:
        if self._agent is not None:
            await self._agent.close()


def _wait(e: LoomError) -> float | None:
    """The seconds Loom asked the caller to wait: its detail's `retry_after_s`, which
    Loom's `Retry-After` header repeats; None when it named none. The SDK's own
    `retry_after_s` is not read, since it holds a one-second default when Loom named no
    wait."""
    named = e.detail.get("retry_after_s")
    if isinstance(named, int | float) and not isinstance(named, bool) and named >= 0:
        return float(named)
    return None


def _result(answer: AssistantAnswer) -> AnswerResult:
    done = answer.completion
    return AnswerResult(
        answer.text,
        answer.run_id,
        done.outcome if done else "",
        answer.citations,
        answer.audience,
        answer.namespaces_read,
        answer.coverage,
        answer.history_used,
        answer.support,
        answer.searched,
        answer.wrapped_up,
        answer.not_checked,
        done,
        answer.charts,
        answer.charts_dropped,
        done.feedback_recorded if done else None,
        done.feedback_note_chars if done else 0,
        answer.screen_withheld,
    )
