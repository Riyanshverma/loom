"""Whether a quoted passage is in a text a read returned, compared in a folded form that
ignores Markdown and HTML markup, runs of whitespace and case. Pure: the caller decides
which text a quote is checked against."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Final

# A citation's quote verifies only at this folded length: long enough to say something,
# short enough to be a passage rather than a copy.
QUOTE_MIN_CHARS: Final = 20
# not a setting: the prompt, the correction message and the docs state it
QUOTE_MAX_CHARS: Final = 600

# An HTML tag, a run of Markdown emphasis, heading, quote or table marks, or a Markdown
# link, whose label (group 1) is kept.
_MARKUP = re.compile(r"<[^>\n]{1,200}>|[*_`~#>|]+|\[([^\]\n]*)\]\([^)\n]*\)")
_SPACE = re.compile(r"\s+")


def fold(text: str) -> str:
    """`text` in the form quotes are compared in: NFKC-normalized, markup removed (a link
    keeps its label), each whitespace run one space, casefolded and stripped."""
    unmarked = _MARKUP.sub(lambda m: m.group(1) or " ", unicodedata.normalize("NFKC", text))
    return _SPACE.sub(" ", unmarked).casefold().strip()


def quote_in(quote: str, text: str) -> bool:
    """Whether `quote`, folded, is non-empty and a substring of `text` folded."""
    folded = fold(quote)
    return bool(folded) and folded in fold(text)


def unescaped(quote: str) -> str:
    r"""The text `quote` encodes when it reads as the body of a JSON string, where a line
    break is `\n` and a backslash `\\`; any other quote, one with a backslash no JSON
    escape starts, as written."""
    try:
        text: str = json.loads(f'"{quote}"', strict=False)
    except ValueError:
        return quote
    return text


def quote_forms(quote: str) -> set[str]:
    """`quote` folded as written and as the text it encodes (`unescaped`), each kept when it
    is QUOTE_MIN_CHARS to QUOTE_MAX_CHARS long; empty when neither is. A model reads most
    tool results as JSON and a search result's text as it is, so it may copy a quote from
    either."""
    forms = {fold(quote), fold(unescaped(quote))}
    return {f for f in forms if QUOTE_MIN_CHARS <= len(f) <= QUOTE_MAX_CHARS}


__all__ = [
    "QUOTE_MAX_CHARS",
    "QUOTE_MIN_CHARS",
    "fold",
    "quote_forms",
    "quote_in",
    "unescaped",
]
