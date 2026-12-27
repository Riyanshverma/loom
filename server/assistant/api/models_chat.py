"""Wire models of the chat route, `POST /v1/assistant/chat/completions`: the body it reads,
the whole answer it sends and the `loom.*` events a streamed answer sends, pinned as the
route's contract (`server.operations.route_contracts`).

The route parses its body itself (`routes._body`, `runtime.admitted_messages`): the
request model states what it reads. The whole answer is built through its model, so the
pinned response is what the route sends."""

from __future__ import annotations

import operator
from collections.abc import Mapping
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from server.assistant.api.models import (
    NOT_CHECKED_MAX,
    AskOptions,
    AssistantChart,
    AssistantCitation,
    AssistantCompletion,
    AssistantHistoryUsed,
    AssistantNotChecked,
    ChartDropped,
    Clarification,
    MessageSpeaker,
    ScreenWithheld,
)
from server.assistant.domain.limits import MAX_CHAT_MESSAGES, MAX_MESSAGE_CHARS, MAX_NAME_CHARS
from server.assistant.domain.steps import LABEL_MAX, Phase
from server.core.read_envelope import AudienceInput, Coverage


class ChatAskOptions(AskOptions):
    """The answer's options as the route reads them. A client of the stream skips a
    `loom.*` event it does not know, and the correction turn's `loom.text_retry` voids the
    text streamed before it, so the route runs the turn only for a request that asks."""

    citation_retry: bool = Field(
        default=False,
        description=(
            "Give the answer one turn to fix a citation or name that fails its check, "
            "which a streamed answer announces with `loom.text_retry`; false by default."
        ),
    )


class ChatLoomOptions(ChatAskOptions, AudienceInput):
    """The body's `loom` object: the answer's options, as `assistant.ask` takes them but
    for the default of `citation_retry`, and the audience the answer is read for. Any
    other key is named as `loom.<key>` in the answer's `ignored_args`."""


class ChatContentPart(BaseModel):
    """One part of a message's content. Any other key of a part is allowed and not read."""

    model_config = ConfigDict(extra="allow")

    type: str = Field(
        ..., description="The part's kind: `text` is read, any other (an image, a file) dropped."
    )
    text: str = Field(default="", description="A `text` part's text; '' by default.")


class ChatRequestMessage(BaseModel):
    """One message of the conversation. Only a `user` or `assistant` message with text is
    read: a `system` or `developer` message would override the agent's instructions and a
    `tool` message is the runtime's own, so those and any other role are dropped. Any
    other key of a message is allowed and not read."""

    model_config = ConfigDict(extra="allow")

    role: str = Field(
        ...,
        description=(
            "Who said it: the caller (`user`) or the assistant. Any other role (`system`, "
            "`developer`, `tool`) is accepted and its message dropped."
        ),
    )
    content: str | list[ChatContentPart] | None = Field(
        default=None,
        description=(
            "What was said: text, or parts whose `text` parts are joined by line breaks; a "
            "message with none is dropped. A read message's text is at most "
            f"{MAX_MESSAGE_CHARS:,} characters."
        ),
    )
    name: str = Field(
        default="",
        max_length=MAX_NAME_CHARS,
        description=(
            f"A display name for who said it, at most {MAX_NAME_CHARS} characters: an "
            "untrusted label, never identity or authority; '' for none."
        ),
    )
    speaker: MessageSpeaker = None


class ChatCompletionsRequest(BaseModel):
    """The chat route's body. Any other key of a chat-completions request (`model`,
    tools, files) is allowed and not read by the route. The traffic-class hint any call
    may carry (`traffic_class`, `tags`, `consumer`), read as on every op
    (`server.observability.traffic_class.request_hint`), is outside this contract."""

    model_config = ConfigDict(extra="allow")

    messages: list[ChatRequestMessage] = Field(
        ...,
        max_length=MAX_CHAT_MESSAGES,
        description=(
            f"The conversation, oldest first, at most {MAX_CHAT_MESSAGES} messages: the "
            "earlier turns, then the question as the last `user` message."
        ),
    )
    stream: bool = Field(
        default=False,
        description="Send the answer as server-sent events while it runs; false by default.",
    )
    loom: ChatLoomOptions | None = Field(
        default=None, description="The answer's options and audience; none by default."
    )


class ChatAnswerMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["assistant"]
    content: str


class ChatChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int = Field(ge=0)
    message: ChatAnswerMessage
    finish_reason: Literal["stop"]


class ChatUsage(BaseModel):
    """The tokens of the answer's model turns, summed."""

    model_config = ConfigDict(extra="forbid")

    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)


class AnswerStep(BaseModel):
    """One step of the answer: the op it called ('' for the host's own), whether it
    succeeded, who started it (`host_context`, `model_tool` or `host`), how long it took,
    its phase and its one-line label; `statement` only on a step that ran one."""

    model_config = ConfigDict(extra="forbid")

    op: str
    ok: bool
    origin: str
    duration_ms: int = Field(ge=0)
    phase: Phase
    label: str = Field(max_length=LABEL_MAX)
    statement: str = ""


class AnswerChecks(BaseModel):
    """What the answer's checks found, which `loom.citations` and a whole answer carry:
    its citations, how far it rests on what Loom holds, the names it may have invented,
    what it read and searched, and what it did with the caller's history. `audience` and
    `live` are sent only when the request set them."""

    citations: list[AssistantCitation]
    support: str
    unknown_names: list[str]
    namespaces_read: list[str]
    namespaces_unread_count: int = Field(ge=0)
    # As `AudienceEcho` declares it, in the place the answer sends it.
    audience: str | None = Field(default=None, exclude_if=lambda value: value is None)
    live: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    searched: list[str]
    coverage: Coverage | None
    wrapped_up: bool
    not_checked: list[AssistantNotChecked] = Field(max_length=NOT_CHECKED_MAX)
    history_used: AssistantHistoryUsed


class _ChatHead(BaseModel):
    # Only on an answer private to the caller's protected session.
    mirrored: bool = Field(default=False, exclude_if=operator.not_)
    # The answer's run id.
    id: str
    object: Literal["chat.completion"]
    # The model the answer ran on.
    model: str
    choices: list[ChatChoice]


# Pydantic lists the fields of the last base first: the chat completion's own head, then
# the checks, then the charts, the usage, the completion and the request's options it did
# not read.
class ChatCompletionAnswer(AnswerChecks, _ChatHead):
    """A whole answer (`stream: false`)."""

    model_config = ConfigDict(extra="forbid")

    # The charts the answer declared over its query results, in order.
    charts: list[AssistantChart]
    # The charts it declared and left out, each once, with why.
    charts_dropped: list[ChartDropped]
    # What it asks in place of answering (`AssistantAskOutput.clarification`); null for an
    # answer.
    clarification: Clarification | None
    usage: ChatUsage
    completion: AssistantCompletion
    # Why the outbound screen withheld the answer (`AssistantAskOutput.screen_withheld`);
    # only when it did.
    screen_withheld: ScreenWithheld = Field(default="", exclude_if=operator.not_)
    # The `loom` keys this build does not read, each as `loom.<key>`; only when any.
    ignored_args: list[str] = Field(default_factory=list, exclude_if=operator.not_)


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The answer's run id.
    id: str


class _TextlessEvent(_Event):
    # Always empty: the answer's text arrives in chat-completion chunks.
    choices: list[Any] = Field(max_length=0)


class StepEvent(_TextlessEvent):
    """Every step of the answer so far, sent as a step starts."""

    object: Literal["loom.step"]
    steps: list[AnswerStep]


class TextRetryEvent(_TextlessEvent):
    """The answer's text so far is void: the text after it, the correction turn's, the
    first text again or a clarification's, is the whole answer. Sent only when the request
    set `loom.citation_retry` or `loom.clarify`."""

    object: Literal["loom.text_retry"]


class TextDoneEvent(_TextlessEvent):
    """The end of the answer's text, before its checks."""

    object: Literal["loom.text_done"]


class ChartEvent(_TextlessEvent):
    """One chart the answer declared over its query results, sent after its text and
    before its checks."""

    object: Literal["loom.chart"]
    chart: AssistantChart


class CitationsEvent(AnswerChecks, _TextlessEvent):
    """What the answer's checks found, the charts it declared and left out, what it asks in
    place of answering, and every step it took."""

    object: Literal["loom.citations"]
    charts_dropped: list[ChartDropped]
    clarification: Clarification | None
    steps: list[AnswerStep]


class DoneEvent(_Event):
    """How the answer ran, once its checks passed; no `choices`."""

    object: Literal["loom.done"]
    completion: AssistantCompletion
    # Why the outbound screen withheld the answer (`AssistantAskOutput.screen_withheld`);
    # only when it did.
    screen_withheld: ScreenWithheld = Field(default="", exclude_if=operator.not_)
    # The `loom` keys this build does not read, each as `loom.<key>`; only when any.
    ignored_args: list[str] = Field(default_factory=list, exclude_if=operator.not_)


class MirroredEvent(BaseModel):
    """The first frame of an answer private to the caller's protected session, ahead of
    every other; no `id` or `object`."""

    model_config = ConfigDict(extra="forbid")

    mirrored: Literal[True]


# The events the route's contract pins, by name: an event's `object`, and `mirrored` for
# the head frame. A client skips a `loom.*` event it does not know, so an event added
# later is additive; one that changes what an earlier event meant, as `loom.text_retry`
# does, is sent only to a request that asks for it.
CHAT_EVENTS: Final[Mapping[str, type[BaseModel]]] = {
    "mirrored": MirroredEvent,
    "loom.step": StepEvent,
    "loom.text_retry": TextRetryEvent,
    "loom.text_done": TextDoneEvent,
    "loom.chart": ChartEvent,
    "loom.citations": CitationsEvent,
    "loom.done": DoneEvent,
}


__all__ = [
    "CHAT_EVENTS",
    "AnswerChecks",
    "AnswerStep",
    "ChartEvent",
    "ChatAnswerMessage",
    "ChatAskOptions",
    "ChatChoice",
    "ChatCompletionAnswer",
    "ChatCompletionsRequest",
    "ChatContentPart",
    "ChatLoomOptions",
    "ChatRequestMessage",
    "ChatUsage",
    "CitationsEvent",
    "DoneEvent",
    "MirroredEvent",
    "StepEvent",
    "TextDoneEvent",
    "TextRetryEvent",
]
