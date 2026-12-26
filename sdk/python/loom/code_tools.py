"""Read-only model code lookup: fixed request shapes and whole-evidence budgeting."""

from __future__ import annotations

import json
import re
from typing import Any

from loom.errors import LoomError
from loom.file_selection import preview_request, tool_files

CODE_TOOL_SPEC: dict[str, Any] = {
    "name": "loom_code_lookup",
    "description": (
        "Investigate indexed code first for definitions, behavior, callers and change impact, "
        "including bug reports quoting identifiers or errors. Use symbol for named definitions "
        "(prefer qualified names or path:line), search for concepts, callers for incoming calls, "
        "impact for prospective effects. Use local tools for explicit literal-search requests, "
        "uncommitted/unindexed files, or insufficient/abstaining results; reuse sufficient "
        "supplied evidence. Honor ambiguity, elision, client_truncation and tier/lower-bound "
        "warnings. "
        "Client omissions mean incomplete evidence even if server epistemic is exact. "
        "An empty graph does not prove no callers. Skip unrelated lookups."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "kind": {
                "type": "string",
                "enum": ["symbol", "search", "callers", "impact"],
                "description": (
                    "symbol: definition; search: conceptual behavior; callers: incoming calls; "
                    "impact: prospective effects"
                ),
            },
            "target": {
                "type": "string",
                "description": (
                    "Qualified symbol or path:line for symbol/callers/impact; "
                    "a natural-language question for search"
                ),
            },
            "depth": {
                "type": "integer",
                "minimum": 1,
                "maximum": 3,
                "description": (
                    "Caller hops: callers 1..3 (default 1), impact 1..2 (default 2); "
                    "omit for symbol/search"
                ),
            },
        },
        "required": ["kind", "target"],
        "additionalProperties": False,
    },
}

# Compact Python/C++ names (including templates/operators) and repo-relative path:line.
# Prose belongs to search; a server miss/ambiguity remains a server result.
_REFERENCE = re.compile(r"[\w$~][\w$~.:/<>,()\[\]*&+=!%|^-]*\Z", re.ASCII)


# A longer subject can include a second request that needs full bodies.
_FILE_QUESTION = re.compile(
    r"(?:which|what) (?:source )?files? (?:define|implement)s? "
    r"(?P<quote>`?)(?P<topic>\w+(?:(?:[.-]|::)\w+)*|\w+ \w+)(?P=quote)\??",
    re.IGNORECASE,
)
_OTHER_INTENT = re.compile(r"\b(and|or|why|how|in|with|tests?|docs?|examples?)\b", re.IGNORECASE)


def _file_topic(target: str) -> str:
    if len(target) > 256:
        return ""
    match = _FILE_QUESTION.fullmatch(target)
    if not match or _OTHER_INTENT.search(match["topic"]):
        return ""
    return match["topic"]


def code_request(args: dict[str, Any], *, namespace: str | None) -> tuple[str, dict[str, Any]]:
    unexpected = args.keys() - {"kind", "target", "depth"}
    if unexpected:
        raise LoomError(f"unexpected code tool arguments: {', '.join(sorted(unexpected))}")
    kind, target = args.get("kind"), args.get("target")
    if kind not in ("symbol", "search", "callers", "impact"):
        raise LoomError("kind must be symbol, search, callers or impact")
    if not isinstance(target, str) or not target.strip():
        raise LoomError("target must be a non-empty string")
    target = target.strip()
    depth = args.get("depth", 2 if kind == "impact" else 1)
    if "depth" in args and kind in ("symbol", "search"):
        raise LoomError("depth applies only to callers and impact")
    if isinstance(depth, bool) or not isinstance(depth, int) or not 1 <= depth <= 3:
        raise LoomError("depth must be an integer within 1..3")
    if kind == "impact" and depth > 2:
        raise LoomError("impact depth must be within 1..2")
    if kind != "search" and not _REFERENCE.fullmatch(target):
        raise LoomError("target must be a symbol reference or path:line; use search for prose")
    body: dict[str, Any] = {"include_lessons": False}
    if kind == "search":
        if namespace and namespace != "-" and (topic := _file_topic(target)):
            # A phrase needs the implementation intent. A bare name can use exact lookup.
            return "code.search", preview_request(target if " " in topic else topic)
        body.update(query=target, top_k=3)
    else:
        body["name"] = target
        if kind == "symbol":
            body.update(
                include_body=True,
                include_history=False,
                include_examples=False,
                uses=False,
                uses_brief=False,
            )
        elif kind == "callers":
            body.update(depth=depth, max_nodes=20)
        else:
            body.update(depth=depth, per_hop_limit=20)
    return f"code.{kind}", body


_ROW_KEYS = (
    "reverts",
    "owners",
    "co_change_files",
    "impacted_tests",
    "documented_in",
    "dispatch_seeds",
    "candidates",
    "impacted_symbols",
    "edges",
    "results",
    "definitions",
)


def _file_display(query: str, result: dict[str, Any]) -> tuple[dict[str, Any], list[int]]:
    data = result["data"]
    first, paths = tool_files(_file_topic(query) or query, result["scope"]["namespace"], data)
    if first:
        rows = sorted(data["results"], key=lambda row: row["path"] != first)
        data = {**data, "results": rows}
        result = {**result, "data": data}
    if not paths:
        return result, []
    return result, [i for i, row in enumerate(data["results"]) if row["path"] in paths]


def fit_code_result(result: dict[str, Any], limit: int, *, preview_query: str = "") -> str:
    """Keep metadata and whole evidence; disclose every client omission separately."""
    out = result

    def dump() -> str:
        return json.dumps(out, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    def fits(text: str) -> bool:
        # Match the TypeScript cap without escaping non-ASCII source into extra tokens.
        return len(text.encode("utf-16-le", errors="surrogatepass")) <= limit * 2

    text = dump()
    if fits(text):
        # A hint must never displace a row or point into a truncated reply.
        if not preview_query:
            return text
        out, indexes = _file_display(preview_query, result)
        if out is not result:
            text = dump()
        if indexes:
            out = {**out, "candidate_result_indexes": indexes}
            suggested = dump()
            if fits(suggested):
                return suggested
        return text
    cut: dict[str, Any] = {
        "reason": "max_result_chars",
        "insufficient": True,
        "omitted_bodies": 0,
        "omitted_rows": {},
    }
    # Only the evidence lists and individual elided rows change. All nested
    # diagnostics and complete bodies can stay shared with the transport.
    data = dict(result["data"])
    out = {**result, "client_truncation": cut, "data": data}
    for key in _ROW_KEYS:
        if isinstance(data.get(key), list):
            data[key] = data[key].copy()
    for key in ("results", "definitions"):
        rows = data.get(key, [])
        for i in reversed(range(len(rows))):
            row = rows[i]
            if row.get("body"):
                rows[i] = {**row, "body": "", "elided": True}
                cut["omitted_bodies"] += 1
                text = dump()
                if fits(text):
                    return text
    for key in _ROW_KEYS:
        rows = data.get(key)
        if not isinstance(rows, list):
            continue
        while rows:
            rows.pop()
            cut["omitted_rows"][key] = cut["omitted_rows"].get(key, 0) + 1
            text = dump()
            if fits(text):
                return text
    # If uncertainty metadata itself does not fit, no partial evidence can stand in for it.
    out = {k: v for k, v in result.items() if k != "data"}
    out["client_truncation"] = {
        "reason": "max_result_chars",
        "insufficient": True,
        "metadata_omitted": True,
    }
    text = dump()
    if fits(text):
        return text
    out = {"client_truncation": out["client_truncation"]}
    return dump()
