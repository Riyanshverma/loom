"""Why a citation failed its check, in one table of fixed reasons, and the message an
answer's one correction turn sends the model: each failed citation or unknown name with
its reason. Host text with a fixed shape: the answer's own failed citations, each fenced
as data on its line since it may copy words a read returned, and its unknown names, each
with a fixed reason. Pure."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final, Literal

from server.core.quotes import QUOTE_MAX_CHARS, QUOTE_MIN_CHARS
from server.memory.domain.prompt_fence import fenced_line

Failure = Literal[
    "not_read",
    "section_not_returned",
    "quote_not_found",
    "quote_length",
    "quote_required",
    "span_not_found",
    "sql_ambiguous",
    "params_ambiguous",
    "live_not_run",
    "live_ambiguous",
]
REASON_TEXT: Final[Mapping[Failure, str]] = {
    "not_read": "this answer did not read this source",
    "section_not_returned": "the source was read, but no result returned this section",
    "quote_not_found": "the quote is not in the text this answer read",
    "quote_length": f"a quote must be {QUOTE_MIN_CHARS} to {QUOTE_MAX_CHARS} characters",
    "quote_required": "this answer requires a quote on every doc, memory and live citation",
    # A provider citation span whose quoted text is not in the blocks it names.
    "span_not_found": "the cited text is not in what this answer read",
    "sql_ambiguous": (
        "this SQL ran more than once with different document sets; cite the statement the "
        "result returned, comment lines included"
    ),
    "params_ambiguous": (
        "this statement ran more than once with different parameters, which its text does "
        "not show; count them in one call"
    ),
    "live_not_run": "this answer ran no such live operation",
    "live_ambiguous": "the live citation is ambiguous",
}
UNKNOWN_NAME_TEXT: Final = "not an operation or setting this build serves or documents"
# The most items one correction message lists, each on one line, and the most characters
# a failed citation takes on its line, its fence included.
MAX_ITEMS: Final = 20  # not a setting: the docs state it
CITED_CHARS: Final = 300
_LEAD: Final = "Some citations or names in your answer could not be checked."
_READ_AGAIN: Final = (
    "Write the whole answer again: fix or remove each item below. You may first read what "
    "you have not read yet; a repeated read is refused."
)
# For a correction turn with no turn or tool call left to read in.
_NO_READ: Final = (
    "Write the whole answer again from what you have read, calling no tool: fix or remove "
    "each item below."
)


def message(
    failures: Sequence[tuple[str, Failure]], unknown_names: Sequence[str], *, reads: bool
) -> str:
    """The correction turn's message: the lead, which invites the model to read what it
    has not read yet when it `reads`, then one line per failed citation and per unknown
    name with its reason, at most MAX_ITEMS, then how many more were left out. A failed
    citation is the model's own text, which may copy what a read returned (a quote, a
    section, a key) and may span lines (a statement): it is put on one line, cut and
    fenced as data within CITED_CHARS (`prompt_fence.fenced_line`). An unknown name has
    the shape of an operation or setting name."""
    items = [
        f"- {fenced_line('citation', text, CITED_CHARS)}: {REASON_TEXT[failure]}"
        for text, failure in failures[:MAX_ITEMS]
    ]
    items += [f"- `{name}`: {UNKNOWN_NAME_TEXT}" for name in unknown_names]
    lines = [f"{_LEAD} {_READ_AGAIN if reads else _NO_READ}", *items[:MAX_ITEMS]]
    if (left_out := len(failures) + len(unknown_names) - MAX_ITEMS) > 0:
        lines.append(f"- and {left_out} more")
    return "\n".join(lines)


__all__ = ["CITED_CHARS", "MAX_ITEMS", "REASON_TEXT", "UNKNOWN_NAME_TEXT", "Failure", "message"]
