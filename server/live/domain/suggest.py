"""What an ad hoc SQL refusal offers instead: the live source's named operations, the
ones that read the tables the statement names first, the proven queries that ran over
those tables, and an excerpt of the schema of the tables it most likely meant, so an agent
needs no further lookup.

No I/O.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.live.domain.model import Operation
from server.live.domain.schema_text import ObjectSchema, excerpt
from server.live.domain.sqltext import (
    Dialect,
    Token,
    lex_or_empty,
    qualify,
    tables_named,
    unqualified_in,
    words,
)

# not a setting: the operations a refusal lists at most
OPERATIONS_MAX: Final = 3
# not a setting: the tables a refusal's schema excerpt shows at most
EXCERPT_TABLES_MAX: Final = 2
# not a setting: the columns one table's excerpt lists at most
EXCERPT_COLUMNS_MAX: Final = 40
# not a setting: a comment's characters an excerpt keeps at most
EXCERPT_COMMENT_CHARS: Final = 80
# not a setting: the JSON characters of a whole refusal's rewrite, at most
REWRITE_MAX_CHARS: Final = 4_000
# The columns an excerpt is cut to, in turn, while the rewrite is over its bound.
_COLUMN_STEPS: Final = (EXCERPT_COLUMNS_MAX, 20, 10, 5, 0)


@dataclass(frozen=True, slots=True)
class Asked:
    """What a statement names, read once for every suggestion of its refusal."""

    # The tables it reads, as `tables_named` gives them.
    tables: tuple[str, ...]
    # Its words (`words`).
    words: frozenset[str]


def asked(
    sql: str, tokens: Sequence[Token], database: str, dialect: Dialect = "clickhouse"
) -> Asked:
    """What `sql`, lexed in `dialect` as `tokens` (none for text `lex` refuses), names on a
    live source of `database`."""
    return Asked(tables_named(tokens, unqualified_in(database, dialect)), words(sql))


def operation_tables(
    ops: Iterable[Operation], database: str, dialect: Dialect = "clickhouse"
) -> dict[str, frozenset[str]]:
    """The lower-case `db.table` names each of `ops` reads on a live source of `database`,
    lexed in `dialect` and as `tables_named` gives them, a view operation's view included,
    by operation id. An operation's statement may be as long as an ad hoc one, so a caller
    reads them once per approved spec."""
    default_db = unqualified_in(database, dialect)
    out: dict[str, frozenset[str]] = {}
    for op in ops:
        tokens = lex_or_empty(op.body.get("sql", ""), dialect, strict=False)
        tables = set(tables_named(tokens, default_db))
        if (view := op.body.get("view")) is not None:
            tables.add(qualify(view, default_db).lower())
        out[op.id] = frozenset(tables)
    return out


def rank_operations(
    statement: Asked, ops: Sequence[Operation], tables: Mapping[str, frozenset[str]]
) -> list[Operation]:
    """`ops`, those that read more of the tables the statement names first (`tables`: each
    operation's, by id, from `operation_tables`), then those whose id, title, description
    and tags share more words with it, then by id."""
    named = set(statement.tables)

    def key(op: Operation) -> tuple[int, int, str]:
        text = " ".join([op.id, op.title, op.description, *op.tags])
        return (-len(named & tables[op.id]), -len(statement.words & words(text)), op.id)

    return sorted(ops, key=key)


def excerpt_tables(
    statement: Asked, first_tables: Iterable[str], objects: Sequence[str]
) -> list[str]:
    """The allowed tables an excerpt shows, as `objects` names them: those the statement
    names, then `first_tables`, those the first suggested operation reads, then the rest
    of `objects` by name; the first `EXCERPT_TABLES_MAX` distinct ones."""
    by_lower = {o.lower(): o for o in objects}
    named = [*statement.tables, *sorted(first_tables)]
    out = dict.fromkeys(by_lower[t] for t in named if t in by_lower)
    out |= dict.fromkeys(sorted(objects))
    return list(out)[:EXCERPT_TABLES_MAX]


def _chars(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _added(sizes: Sequence[int]) -> int:
    """The characters a JSON list of items of `sizes` (`_chars`) adds to an empty one."""
    return sum(sizes) + len(sizes) - 1 if sizes else 0


def bounded_rewrite(
    base: Mapping[str, Any],
    operations: Sequence[Mapping[str, Any]],
    objects: Sequence[ObjectSchema],
    cards: Mapping[str, str] | None = None,
    proven: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """`base` with the `operations`, the `proven` queries (as `proven_queries`, left out
    when None) and the schema `excerpt` of `objects`, each naming its schema card's address
    from `cards` (by table), within `REWRITE_MAX_CHARS` of JSON: the excerpt lists fewer
    columns first, then leaves out its second table, then its first. Past that a proven
    query is left out, from the last, and the excerpt tried whole again, and only then an
    operation, from the last. A proven query too long to fit with every other list empty is
    never listed. Each part is written once and measured once: a try adds up their
    sizes."""
    addresses = cards or {}

    def listed(items: list[Mapping[str, Any]]) -> dict[str, Any]:
        return {} if proven is None else {"proven_queries": items}

    # The rewrite with every list empty. A proven query too long to fit beside it alone is
    # left out before any try, so it never displaces a shorter one after it.
    empty = _chars({**base, "operations": [], **listed([]), "excerpt": []})
    queries = [q for q in proven or () if empty + _chars(q) <= REWRITE_MAX_CHARS]

    # Each object's excerpt at each column step, and its size.
    cut = [
        [
            excerpt(
                o,
                max_columns=columns,
                comment_chars=EXCERPT_COMMENT_CHARS,
                card=addresses.get(o.object, ""),
            )
            for columns in _COLUMN_STEPS
        ]
        for o in objects
    ]
    cut_chars = [[_chars(e) for e in steps] for steps in cut]
    # The excerpt's tries, in turn: (tables shown, column step).
    tries = [(n, step) for n in range(len(objects), 0, -1) for step in range(len(_COLUMN_STEPS))]
    tries.append((0, 0))
    op_chars, query_chars = [_chars(o) for o in operations], [_chars(q) for q in queries]
    for kept in range(len(operations), -1, -1):
        for offered in range(len(queries), -1, -1):
            room = REWRITE_MAX_CHARS - empty - _added(op_chars[:kept])
            room -= _added(query_chars[:offered])
            for shown, step in tries:
                if _added([cut_chars[i][step] for i in range(shown)]) <= room:
                    return {
                        **base,
                        "operations": list(operations[:kept]),
                        **listed(queries[:offered]),
                        "excerpt": [cut[i][step] for i in range(shown)],
                    }
    return {**base, "operations": [], **listed([]), "excerpt": []}
