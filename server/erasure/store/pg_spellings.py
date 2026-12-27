"""A user's spellings as a user erasure's Postgres statements bind them, so that each
matches a person as its ClickHouse-only statement does with lowerUTF8
(`predicates.names_user`), whatever the database's locale.

Postgres's lower() follows the database's locale, and under C it keeps `É` as it is. So a
statement folds a person under "C" (`predicates.pg_names_user`), which lowers ASCII letters
alone in any locale, and binds the user's spellings together with that fold of each value
its rows hold that `str.lower()` lowers to one of them: for `josé@x.io`, a writer
`human:JOSÉ@x.io` adds `josÉ@x.io`. Only a value longer in bytes than in characters can keep
a capital the fold leaves. A step reads those values once (`wide_values`) and widens each of
its statements by them. A fold read from a column a statement does not match still lowers to
one of the spellings, so it matches no other person.
"""

from __future__ import annotations

from collections.abc import Container, Iterable, Mapping, Sequence
from typing import Any

from server.core.ascii_case import ascii_lower
from server.erasure.domain.scopes import MEMORY_ACTS, PERSON_COLUMNS, WRITER
from server.memory.domain.trust import principal_subject

_HEADS, _OWED = "loom.knowledge_heads", "loom.knowledge_deliveries"
_DOCUMENT = ("user_id", *(f"row->>'{k}'" for k in PERSON_COLUMNS))
# A memory head's writer.
HEAD_WRITER = f"row->>'{WRITER}'"

# Per table, the values a user erasure matches a person in: a document's user and the people
# it names; a memory's writer, and with `MEMORY_PEOPLE` the principal of each act; and all
# of them (`PEOPLE`).
DOCUMENT_PEOPLE: Mapping[str, Sequence[str]] = {_HEADS: _DOCUMENT, _OWED: _DOCUMENT}
MEMORY_WRITERS: Mapping[str, Sequence[str]] = {
    "loom.memory_current": (HEAD_WRITER,),
    "loom.memory_journal": (WRITER,),
}
MEMORY_PEOPLE: Mapping[str, Sequence[str]] = {
    "loom.memory_current": (HEAD_WRITER, *(f"row->>'{c}'" for c in MEMORY_ACTS)),
    # The journal's writer column holds its row's writer.
    "loom.memory_journal": (WRITER, *(f"payload->'row'->>'{c}'" for c in MEMORY_ACTS)),
}
PEOPLE: Mapping[str, Sequence[str]] = {**DOCUMENT_PEOPLE, **MEMORY_PEOPLE}


def lowers_to(value: str, wanted: Container[str]) -> bool:
    """Whether `value` lowers to one of `wanted` as lowerUTF8 lowers it."""
    return value.lower() in wanted


def widened(spellings: Iterable[str], values: Iterable[str]) -> list[str]:
    """`spellings` (lower-cased) with the ASCII fold (`ascii_lower`, as Postgres's lower()
    folds under "C") of each of `values`, whole or without its kind, that lowers to one of
    them."""
    wanted = set(spellings)
    out = set(wanted)
    for value in values:
        for name in (value, principal_subject(value)):
            if lowers_to(name, wanted):
                out.add(ascii_lower(name))
    return sorted(out)


async def wide_values(
    conn: Any,
    org: str,
    tables: Mapping[str, Sequence[str]],
    *,
    namespaces: Sequence[str] | None = None,
) -> list[str]:
    """The values of each table of `tables` that the rows of org `org` hold, in `namespaces`
    when given, and that are longer in bytes than in characters, each once, read on `conn`
    in one statement: what `widened` widens a statement's spellings by."""
    where = "org = $1"
    args: list[Any] = [org]
    if namespaces is not None:
        where += " AND namespace = ANY($2::text[])"
        args.append(list(namespaces))
    reads = " UNION ".join(
        f"SELECT v FROM {table}, unnest(ARRAY[{', '.join(columns)}]) AS v "
        f"WHERE {where} AND octet_length(v) > length(v)"
        for table, columns in tables.items()
    )
    return [str(r["v"]) for r in await conn.fetch(reads, *args)]
