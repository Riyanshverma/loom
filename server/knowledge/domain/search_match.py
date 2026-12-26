"""The two exact matches of `knowledge.search`: every word of the query
(`match: "all"`) and a literal string (`contains`). Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Sequence

from server.core import bm25
from server.core.errors import TooManyTokensError

# The words a query with `match: "all"` may hold: each adds one term to every leg's
# statement.
MATCH_ALL_MAX_TOKENS = 32  # not a setting: bounds the terms one statement carries


def check_every_token(tokens: list[str]) -> None:
    """Refuse a `match: "all"` whose query holds more words than a statement takes a
    term for; `tokens` are the query's words as the lexical leg matches them."""
    if len(tokens) > MATCH_ALL_MAX_TOKENS:
        raise TooManyTokensError(
            "Shorten the query, or use contains for an exact string. match all takes at "
            f"most {MATCH_ALL_MAX_TOKENS} words and the query holds {len(tokens)}."
        )


def joined_tokens(query: str, tokens: Sequence[str]) -> tuple[str, ...]:
    """Of `tokens`, the words `query` writes in a run that holds a character of a script
    written without spaces, a Latin word written against one included
    (`bm25.joined_words`). The text indexes hold that run whole, so none of them is an
    index token."""
    if not tokens:
        return ()
    joined = set(bm25.joined_words(query, min_len=1))
    return tuple(t for t in tokens if t in joined)


def inner_tokens(needle: str) -> list[str]:
    """The whole tokens inside `needle`, lower-cased, each once: a run of ASCII letters
    and digits with a separator before it and after it in the needle. A text that
    holds the needle holds each as a token of its own, so the text index can leave out
    the parts that lack one. The needle's first and last run are never whole: the text
    may continue them (`rror-4` is in `error-42`). A run that holds any other
    character is left out too, since only ASCII lower-cases the same way here and in
    ClickHouse."""
    whole: list[str] = []
    start: int | None = None
    for at, ch in enumerate(needle):
        if not bm25.is_separator(ch):
            if start is None:
                start = at
            continue
        # A run that began at the needle's first character has no separator before it.
        if start:
            run = needle[start:at]
            if run.isascii() and run.isalnum():
                whole.append(run.lower())
        start = None
    return list(dict.fromkeys(whole))
