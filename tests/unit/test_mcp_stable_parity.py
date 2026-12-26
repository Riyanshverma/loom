"""Every MCP listing that carries an op with a contract lists its input fields minus the
hidden list `mcp_parity.hidden_fields` computes from declarations.

The hidden list reads the identity rule, field marks, the dashboard-only fields, the
assistant argument tables and the declared synthetic, tier and `context` lists; the
listing reads the built descriptors, the hand-written `loom_search` schema among them. A
field added to a pinned op that no listing shows and no list declares fails here, naming
the toolset and the field, and so does a listed property or a declared name the op does
not take.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any

import pytest

from scripts.codegen.docs_reference import listing_defaults
from server.memory.api.models_loom_search import SearchInput
from server.operations.arguments import wire_fields
from server.operations.base import Operation
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.toolsets import SYNTHETIC_TOOL_OPS, is_assistant
from server.settings import settings
from server.transport import mcp_tools
from server.transport.mcp_parity import (
    PARITY_TOOLSETS,
    SYNTHETIC_HIDDEN,
    hidden_fields,
    listed_tool,
)
from tests.unit._docs_tables import ROOT, cells, code_spans, section
from tests.unit.mcp_listing import listed_tools

PINNED = sorted((op for op in ALL_OPERATIONS if op.contract), key=lambda op: op.name)
CASES = [(toolset, code) for toolset in PARITY_TOOLSETS for code in (False, True)]


def drift(op: Operation, toolset: str, listed: set[str]) -> str:
    """Why `listed`, a tool's properties on `toolset`, is not the op's fields minus its
    hidden list; empty when it is."""
    expected = wire_fields(op.input_model).keys() - hidden_fields(op, toolset)
    unplaced, extra = sorted(expected - listed), sorted(listed - expected)
    lines = []
    if unplaced:
        # A hand-written schema reads no field mark: only its declared list hides a field.
        if op.name in SYNTHETIC_TOOL_OPS and not is_assistant(toolset):
            fix = (
                "the hand-written schema, or add it to SYNTHETIC_HIDDEN in "
                "server/transport/mcp_parity.py"
            )
        else:
            fix = "the schema, or mark the field MCP_HIDDEN"
        lines.append(
            f"{op.name} on {toolset}: not listed and on no hidden list: {unplaced}. "
            f"List it in {fix}"
        )
    if extra:
        lines.append(f"{op.name} on {toolset}: listed but not expected: {extra}")
    return "\n".join(lines)


def _listing(
    monkeypatch: pytest.MonkeyPatch, toolset: str, code: bool, profile: str | None = None
) -> dict[str, dict[str, Any]]:
    monkeypatch.setattr(settings, "mcp_code_tools", code)
    return listed_tools(toolset, profile, code=code)


def test_some_pinned_op_is_listed() -> None:
    """A pinned set no listing carries would check nothing. A pinned op hidden from MCP,
    reached another way, has no listing to hold and is skipped below."""
    assert any(listed_tool(op, toolset) for op in PINNED for toolset in PARITY_TOOLSETS)


@pytest.mark.parametrize(("toolset", "code"), CASES)
def test_listing_equals_fields_minus_hidden(
    monkeypatch: pytest.MonkeyPatch, toolset: str, code: bool
) -> None:
    tools = _listing(monkeypatch, toolset, code)
    for op in PINNED:
        tool = listed_tool(op, toolset)
        assert (tool in tools) == (tool is not None), (op.name, toolset)
        if tool is not None:
            message = drift(op, toolset, set(tools[tool]["inputSchema"]["properties"]))
            assert not message, message


def test_declared_hidden_names_are_fields() -> None:
    """Each name the synthetic and tier lists declare is a field of its op, so a call that
    sends it is read as that field, under its own rules, never as an unknown key.
    `hidden_fields` keeps only the op's fields, so a stale or misspelled name would drop out
    of it unseen."""
    synthetic = {OPERATIONS_BY_NAME[name].mcp_tool_name: name for name in SYNTHETIC_TOOL_OPS}
    declared = [
        *SYNTHETIC_HIDDEN.items(),
        *(e for tier in mcp_tools._UNLISTED_FIELDS.values() for e in tier.items()),
    ]
    for name, names in declared:
        op = OPERATIONS_BY_NAME[synthetic.get(name, name)]
        stale = names - wire_fields(op.input_model).keys()
        assert not stale, (name, sorted(stale))


@pytest.mark.parametrize(("toolset", "code"), CASES)
def test_full_profile_lists_a_superset(
    monkeypatch: pytest.MonkeyPatch, toolset: str, code: bool
) -> None:
    standard = _listing(monkeypatch, toolset, code)
    full = _listing(monkeypatch, toolset, code, "full")
    for op in PINNED:
        tool = op.mcp_tool_name
        if tool in standard:
            listed = set(standard[tool]["inputSchema"]["properties"])
            assert listed <= set(full[tool]["inputSchema"]["properties"]), (op.name, toolset)


def _reference_rows(op: Operation) -> list[tuple[list[str], str, set[str]]]:
    """The rows of the op's listing table on its group page: the toolsets, the tool and
    the options not listed; none for an op no listing carries, whose page has no table."""
    page = ROOT / "docs" / "reference" / "operations" / f"{op.name.split('.')[0]}.md"
    lines = section(page, f"## `{op.name}`").splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("| MCP toolset |")), None)
    rows: list[tuple[list[str], str, set[str]]] = []
    if start is None:
        return rows
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        toolsets, tool, hidden = cells(line)
        rows.append((code_spans(toolsets), code_spans(tool)[0], set(code_spans(hidden))))
    return rows


@pytest.mark.parametrize("op", PINNED, ids=lambda op: op.name)
def test_reference_prints_each_toolset(op: Operation) -> None:
    """The group page holds one row per set of toolsets that list the op alike, with the
    names `hidden_fields` gives, and each toolset that lists the op once, as the listings
    are under the settings' defaults (`listing_defaults`), which the page is rendered with."""
    rows = _reference_rows(op)
    printed = [toolset for toolsets, _, _ in rows for toolset in toolsets]
    with listing_defaults():
        assert sorted(printed) == sorted(t for t in PARITY_TOOLSETS if listed_tool(op, t))
        for toolsets, tool, hidden in rows:
            for toolset in toolsets:
                expected = (listed_tool(op, toolset), set(hidden_fields(op, toolset)))
                assert (tool, hidden) == expected


def test_a_seeded_drift_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A field added to `search.query`'s input that the hand-written schema does not list
    and no list declares is named, with the toolset."""

    class Drifted(SearchInput):
        seeded_option: int | None = None

    op = dataclasses.replace(OPERATIONS_BY_NAME["search.query"], input_model=Drifted)
    tools = _listing(monkeypatch, "core", False)
    message = drift(op, "core", set(tools["loom_search"]["inputSchema"]["properties"]))
    assert re.search(r"search\.query on core: not listed .*'seeded_option'", message), message
    assert "add it to SYNTHETIC_HIDDEN" in message, message


def test_a_declared_name_the_schema_lists_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name on `loom_search`'s declared list that the hand-written schema lists stays in
    the listing and is named, so the declaration never hides a listed option."""
    written = mcp_tools._synthetic_tool_descriptors_core

    def with_order() -> list[dict[str, Any]]:
        out = written()
        for d in out:
            if d["name"] == "loom_search":
                d["inputSchema"]["properties"]["order"] = {"type": "string"}
        return out

    monkeypatch.setattr(mcp_tools, "_synthetic_tool_descriptors_core", with_order)
    op = OPERATIONS_BY_NAME["search.query"]
    for toolset in ("core", "atomic", "coding", "tasks"):
        tools = _listing(monkeypatch, toolset, False)
        message = drift(op, toolset, set(tools["loom_search"]["inputSchema"]["properties"]))
        assert f"search.query on {toolset}: listed but not expected: ['order']" in message
