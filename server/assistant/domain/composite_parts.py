"""The parts of a composite read that a `live.query` result holds, as an answer's evidence.

A call of `<namespace>/composite/<name>` answers each part as its own op's answer
(`PART_OPS`) under the part's own receipt digest. A part that answered (`ok` or
`partial`) and kept its result is evidence: a search or fetch part as the read it ran, a
fetch part's linked items by their addresses, a query or live part's rows under the cite
marker its receipt digest gives. A part that answered nothing (not found, skipped,
refused, unavailable, cut off), or whose result the reply budget left out, is none, so
nothing of a part outside the asker's reach can verify a citation. Pure: the receipts
belong to the app layer.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.knowledge.domain.composites import ANSWERED, PART_OPS, ROW_KINDS, linked_nodes

# The part kinds read as the direct read they ran.
READ_KINDS: Final = frozenset({"search", "fetch"})
_HEX64: Final = re.compile(r"[0-9a-f]{64}")


def composite_calls(result: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The calls of one `live.query` result that ran a composite read: those carrying
    `composite` and a list of `parts`."""
    found = result.get("calls")
    return [
        c
        for c in (found if isinstance(found, list) else ())
        if isinstance(c, Mapping)
        and isinstance(c.get("composite"), Mapping)
        and isinstance(c.get("parts"), list)
    ]


def usable_parts(call: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The parts of a composite call that are evidence: of a known kind, answered `ok` or
    `partial` (`ANSWERED`), with a result."""
    parts = call.get("parts")
    return [
        p
        for p in (parts if isinstance(parts, list) else ())
        if isinstance(p, Mapping)
        and p.get("kind") in PART_OPS
        and p.get("status") in ANSWERED
        and isinstance(p.get("result"), dict)
    ]


def part_op(part: Mapping[str, Any]) -> str:
    """The op a usable part ran."""
    return PART_OPS[part["kind"]]


def receipt_digest(value: object) -> str:
    """A receipt digest as a live citation names it, lower-cased; "" for none and for one
    that is not 64 hex digits."""
    if not isinstance(value, str):
        return ""
    value = value.lower()
    return value if _HEX64.fullmatch(value) else ""


def part_digest(part: Mapping[str, Any]) -> str:
    """The part's own receipt digest (`receipt_digest`)."""
    return receipt_digest(part.get("receipt"))


def read_bodies(part: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What a usable search or fetch part read, each as its op answers one direct read: a
    search part's result whole; a fetch part's result, or each document of a fetch of
    several (`items`), that holds text of its document (`_holds_text`). A fetch that
    named `fields` without the text, such as one that read the graph alone, read no
    document, as a direct one that names `fields` does not. [] for a part of another
    kind."""
    kind, result = part.get("kind"), part["result"]
    if kind == "search":
        return [result]
    if kind != "fetch":
        return []
    items = result.get("items")
    bodies = items if isinstance(items, list) else [result]
    return [body for body in bodies if isinstance(body, dict) and _holds_text(body)]


def _holds_text(body: Mapping[str, Any]) -> bool:
    """Whether a `knowledge.get` answer holds text of its document: its `content`, or a
    past revision's `passages`."""
    return isinstance(body.get("content"), str) or bool(body.get("passages"))


def doc_nodes(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The nodes of a usable fetch part's graph that a document citation may name: the
    items a later part reads of it (`composites.linked_nodes`), those its links reached
    that still answer. A node carries an address and a title, never text, a section or a
    revision, so an item the fetch read is evidence only as the read: one that holds no
    text of it is none."""
    return linked_nodes(result)


def row_calls(call: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each usable query or live part of a composite call that carries a receipt digest,
    shaped as a live call a citation names (`live_cites`): the composite's address as
    `op`, the part's id as `part`, its status, its digest as `receipt.digest` and the
    `cite` marker it was given, its rows, their columns and constants, the handle that
    stores the rest of them, and what a citation of it shows: when the rows were read
    (`as_of`), the live source, whether they were cut, and the composite's approved
    digest as `operation_digest`. A part's digest covers its op, its id, its request and
    its result, so two parts never share one."""
    composite = call.get("composite")
    approved = composite.get("digest") if isinstance(composite, Mapping) else None
    out: list[dict[str, Any]] = []
    for part in usable_parts(call):
        if part["kind"] not in ROW_KINDS or not (digest := part_digest(part)):
            continue
        result = part["result"]
        rows = result.get("rows")
        count = result.get("row_count")
        if not isinstance(count, int):
            count = len(rows) if isinstance(rows, list) else 0
        out.append(
            {
                "id": call.get("id"),
                "op": call.get("op"),
                "part": part.get("id"),
                "status": part["status"],
                "receipt": {"digest": digest},
                "cite": part.get("cite"),
                "columns": result.get("columns"),
                "rows": rows,
                "constants": result.get("constants"),
                "row_count": count,
                "truncated": result.get("truncated") is True or bool(result.get("cut")),
                "handle": result.get("handle"),
                "as_of": result.get("as_of"),
                "source": result.get("source"),
                "operation_digest": approved if isinstance(approved, str) else None,
            }
        )
    return out


def offered(cards: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The approved composite reads among catalogue `cards`, as served: each card of type
    `composite` whose view names the `live.query` call that runs it. The catalogue holds
    a card only for an approved version, in a namespace its reader reads."""
    return [
        card
        for card in cards
        if card.get("type") == "composite"
        and isinstance(view := card.get("composite"), Mapping)
        and isinstance(example := view.get("example"), Mapping)
        and isinstance(example.get("op"), str)
    ]


__all__ = [
    "READ_KINDS",
    "ROW_KINDS",
    "composite_calls",
    "doc_nodes",
    "offered",
    "part_digest",
    "part_op",
    "read_bodies",
    "receipt_digest",
    "row_calls",
    "usable_parts",
]
