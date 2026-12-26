"""The categories a namespace sorts its mined decisions into: a list it stores in its
registry row (`decision_categories`), set by `namespace.register` and
`collection.settings_set`, and neutral defaults while it stores none. Mining a meeting, a
chat, an email or an issue asks the model for one of them; a reply naming another reads
OTHER. An edit applies to decisions mined from then on. Pure: no I/O."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

# The migration that adds the registry column. A write that sets the list waits for every
# live replica to run it, since an older build's registry write resets the column; the
# build that carries it no longer stores the decision extractor as a mined decision's maker.
DECISION_CATEGORIES_MIGRATION: Final = 452
# What a namespace that stores no list sorts its decisions into.
DEFAULT_CATEGORIES: Final = (
    "product",
    "engineering",
    "operations",
    "commercial",
    "people",
    "policy",
)
# The category of a decision that fits none of the listed ones.
OTHER: Final = "other"
# not a setting: the wire bounds of the list and of one category
CATEGORIES_MAX: Final = 24
CATEGORY_CHARS: Final = 40
# Lower-case letters, digits, spaces, `_` and `-`, with a letter or a digit.
CATEGORY_PATTERN: Final = r"^[a-z0-9 _-]*[a-z0-9][a-z0-9 _-]*$"
_CATEGORY: Final = re.compile(CATEGORY_PATTERN)


def is_category(text: str) -> bool:
    """Whether `text` is a category as stored: up to CATEGORY_CHARS characters of
    CATEGORY_PATTERN."""
    return len(text) <= CATEGORY_CHARS and _CATEGORY.match(text) is not None


def categories_of(stored: Iterable[str] | None) -> tuple[str, ...]:
    """The categories a namespace's decisions are mined into: its stored list, each once
    and in order, or DEFAULT_CATEGORIES when it stores none."""
    listed = tuple(dict.fromkeys(c for c in stored or () if is_category(c)))
    return listed or DEFAULT_CATEGORIES


def category_in(reply: str, categories: Iterable[str]) -> str:
    """The listed category a model's reply names, as listed, letter case and runs of
    space aside; OTHER when it names none of them."""

    def folded(text: str) -> str:
        return " ".join(text.split()).casefold()

    wanted = folded(reply)
    return next((c for c in categories if folded(c) == wanted), OTHER)
