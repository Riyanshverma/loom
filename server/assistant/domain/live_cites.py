"""The citable calls of a `live.query` result. A call that answered (`ok` or `partial`)
is cited by the first 12 hex digits of its own receipt digest, `[live:<12 hex>]`, which
the live plane computes over the operation, its bound parameters (an ad hoc call's
statement digest in their place) and the whole result: a citation names what ran, never
what the model asked for. A page read of a call's stored result carries no receipt, and
its rows are cited by that call's marker. A call of an operation the answer offered also
carries that operation's title. Pure: the receipts belong to the app layer."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

# The op whose results this module reads.
LIVE_OP: Final = "live.query"
# The hex digits of a receipt digest a citation writes: the grammar's minimum.
CITE_LEN: Final = 12
_HEX64: Final = re.compile(r"[0-9a-f]{64}")
# The statuses of a call that answered; every other is a refusal of the call.
_ANSWERED: Final = ("ok", "partial")


def calls(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The per-call answers of one `live.query` result, in request order; [] when it has
    none."""
    found = result.get("calls")
    return [c for c in found if isinstance(c, dict)] if isinstance(found, list) else []


def digest(call: Mapping[str, Any]) -> str:
    """The call's own receipt digest, lower-cased; "" when the call has none or it is not
    64 hex digits."""
    receipt = call.get("receipt")
    value = receipt.get("digest") if isinstance(receipt, Mapping) else None
    if not isinstance(value, str):
        return ""
    value = value.lower()
    return value if _HEX64.fullmatch(value) else ""


def handle_id(call: Mapping[str, Any]) -> str:
    """The id of the handle that stores the rest of the call's result; "" when it has
    none."""
    handle = call.get("handle")
    value = handle.get("id") if isinstance(handle, Mapping) else None
    return value if isinstance(value, str) else ""


def succeeded(call: Mapping[str, Any]) -> bool:
    """Whether a citation may name the call: it answered (`ok` or `partial`, with rows or
    none) and carries a receipt digest, which an estimate, reading no rows, does not."""
    return call.get("status") in _ANSWERED and digest(call) != ""


def annotate(
    result: dict[str, Any], titles: Mapping[str, str] | None = None, *, paged: str = ""
) -> dict[str, Any]:
    """`result` with each successful call given its `cite` marker, and each call whose
    `op` has an entry in `titles` given that `title`. A page read of a stored result
    answers calls with no receipt: with `paged`, the marker of the call whose stored rows
    it read, each of them that answered takes that marker, as that call's digest covers
    every row it read, the stored ones included. Neither key is part of the digest, which
    reads `receipt.digest` alone."""
    found = result.get("calls")
    if not isinstance(found, list):
        return result
    return {**result, "calls": [_marked(c, titles or {}, paged) for c in found]}


def _marked(call: Any, titles: Mapping[str, str], paged: str) -> Any:
    if not isinstance(call, dict):
        return call
    marks: dict[str, str] = {}
    if isinstance(op := call.get("op"), str) and (title := titles.get(op)):
        marks["title"] = title
    if call.get("status") in _ANSWERED and (cite := _cite(call) or paged):
        marks["cite"] = cite
    return {**call, **marks} if marks else call


def _cite(call: Mapping[str, Any]) -> str:
    own = digest(call)
    return f"[live:{own[:CITE_LEN]}]" if own else ""


def matches(
    receipt_calls: Sequence[Mapping[str, Any]], prefix: str
) -> dict[str, Mapping[str, Any]]:
    """The first successful call of each digest that starts with `prefix`, by digest: one
    entry is the call a citation names, none or several are no call. The same operation
    run again with the same parameters and rows has the same digest, so it is one entry."""
    found: dict[str, Mapping[str, Any]] = {}
    for c in receipt_calls:
        if succeeded(c) and (d := digest(c)).startswith(prefix):
            found.setdefault(d, c)
    return found


def cited_calls(
    requests: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]], prefixes: Iterable[str]
) -> list[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """The (request entry, reply entry) of the call each verified citation names, once
    per call. `requests` holds each `live.query` request's arguments and result, in call
    order; `prefixes` the digest each verified citation wrote. A citation names the first
    successful call of its digest (`matches`), and the request entry is the call at the
    same place of the same request, which the reply answers under its `id`: a reply entry
    with no such request entry is left out."""
    pairs = [
        (request, reply)
        for arguments, result in requests
        for request, reply in _placed(arguments, result)
    ]
    chosen: dict[str, tuple[Mapping[str, Any], Mapping[str, Any]]] = {}
    for prefix in prefixes:
        hit = matches([reply for _, reply in pairs], prefix)
        if len(hit) != 1:
            continue
        (named,) = hit.values()
        for request, reply in pairs:
            if reply is named:
                chosen.setdefault(digest(reply), (request, reply))
                break
    return list(chosen.values())


def _placed(
    arguments: Mapping[str, Any], result: Mapping[str, Any]
) -> list[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """Each call of a request with its answer: the answers come in the request's order,
    each under the call's `id`, or `c<place>` for a call that sent none."""
    sent = calls(arguments)
    return [
        (request, reply)
        for at, (request, reply) in enumerate(zip(sent, calls(result), strict=False))
        if reply.get("id") == (request.get("id") or f"c{at}")
    ]


def call_text(call: Mapping[str, Any]) -> str:
    """One call's rows as text, in any format it answered in: a csv text as it is; else a
    line for each row, an object's or a table's cells joined by a space, then one for a
    table's `constants`, the values every row shares. A cell is a text as itself, any
    other value its JSON, as the call's reply writes it: what a quote of the call is
    checked against."""
    rows = call.get("rows")
    if isinstance(rows, str):
        return rows
    lines: list[Iterable[Any]] = [
        row.values() if isinstance(row, Mapping) else row
        for row in (rows if isinstance(rows, list) else ())
        if isinstance(row, Mapping | list)
    ]
    if isinstance(constants := call.get("constants"), Mapping):
        lines.append(constants.values())
    return "\n".join(" ".join(map(_cell, cells)) for cells in lines)


def _cell(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
