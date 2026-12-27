"""The `loom_clarify` tool: under the request's `clarify` option, an answer to a question
with two or more readings that would answer differently may ask the person which one
they mean, in place of answering. It is a host declaration, no registry op, so no MCP
listing shows it. A valid one ends the answer with its clarification; an invalid one is
refused with its reason, which the model can correct
(docs/architecture/assistant.md#asking-which-one)."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any, Final

from pydantic import ValidationError

from server.assistant.api.models import Clarification

CLARIFY_TOOL: Final = "loom_clarify"
DESCRIPTION: Final = (
    "Ask the person which reading they mean, instead of answering, when the question has "
    "two or more readings that would give different answers and what you read does not "
    "settle which. Give one short question, two or three choices (a label and the full "
    "question each choice asks) and the index of the one you recommend. Call it alone; "
    "nothing is read after it."
)
# The code of a refused declaration's result: a schema error, as an op's is.
REFUSED_CODE: Final = "VALIDATION_FAILED"


def _sorted(value: Any) -> Any:
    """`value` with every mapping's keys in order, so the tool's bytes never depend on the
    order a schema generator writes them in."""
    if isinstance(value, dict):
        return {k: _sorted(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [_sorted(v) for v in value]
    return value


# One constant, so the tool is sent byte for byte the same on every turn of every answer
# that offers it; it holds no setting, so none moves the provider's cached prefix.
_DESCRIPTOR: Final[dict[str, Any]] = _sorted(
    {
        "type": "function",
        "function": {
            "name": CLARIFY_TOOL,
            "description": DESCRIPTION,
            "parameters": Clarification.model_json_schema(),
        },
    }
)


def descriptor() -> dict[str, Any]:
    """The `loom_clarify` tool as an answer offers it, a copy of the one constant."""
    return copy.deepcopy(_DESCRIPTOR)


def declare(raw: Mapping[str, Any]) -> Clarification | dict[str, Any]:
    """The clarification one `loom_clarify` call's arguments declare, or the refusal the
    model is shown in its place: the first schema error's field path and rule, never a
    value the call sent."""
    try:
        return Clarification.model_validate(raw)
    except ValidationError as e:
        first = e.errors(include_url=False, include_input=False, include_context=False)[0]
        where = ".".join(str(part) for part in first["loc"])
        message = f"{where}: {first['msg']}" if where else first["msg"]
        return {"error": {"code": REFUSED_CODE, "message": message}}


def first_valid(arguments: list[str]) -> Clarification | None:
    """The clarification of the first of a turn's `loom_clarify` calls, by their raw
    arguments, that declares a valid one; None when none does."""
    for text in arguments:
        try:
            raw = json.loads(text)
        except ValueError:
            continue
        if isinstance(raw, dict) and isinstance(got := declare(raw), Clarification):
            return got
    return None


def text_of(clarification: Clarification) -> str:
    """The answer's text for `clarification`: the question, then each choice's label on a
    numbered line, the recommended one marked, so a client that reads text alone still
    shows the choices."""
    lines = [
        f"{n}. {c.label}{' (recommended)' if n - 1 == clarification.recommended else ''}"
        for n, c in enumerate(clarification.choices, start=1)
    ]
    return "\n\n".join([clarification.question, "\n".join(lines)])


__all__ = [
    "CLARIFY_TOOL",
    "DESCRIPTION",
    "REFUSED_CODE",
    "declare",
    "descriptor",
    "first_valid",
    "text_of",
]
