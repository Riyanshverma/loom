"""MCP transport — the input fields each listing leaves out of a tool's schema, as data.

A listing's tool schema holds the op's input fields minus a hidden list. Every name on the
list comes from a declaration: the identity the server fills, a field's `MCP_HIDDEN` mark,
the dashboard-only fields, the assistant toolset's argument tables, the `context` fixed
sets, the cuts of the tiers that list fewer options (`mcp_tools._UNLISTED_FIELDS`), and
the list below of what the hand-written `loom_search` schema leaves out.
`tests/unit/test_mcp_stable_parity.py` holds every listing that carries an op with a
contract to its fields minus `hidden_fields`, so a field added to the op and missing from
both the schema and these lists fails there, by toolset and name. A call that sends a
hidden field is served under that field's own rules: `loom_search` drops a `namespace` and
names it in `ignored_args`, and an `org` the token cannot act in is refused. No I/O;
`listed_tool` reads the listing the current settings build.
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic.fields import FieldInfo

from server.operations.arguments import wire_fields
from server.operations.base import MCP_HIDDEN, Operation
from server.operations.toolsets import (
    _MCP_CONTEXT_OPS,
    ASSISTANT_DROPPED_ARGS,
    ASSISTANT_FORCED_ARGS,
    CONTEXT_TOOLSET,
    MCP_TOOLSETS,
    SYNTHETIC_TOOL_OPS,
    is_assistant,
    namespace_from_connection,
    toolset_parts,
)
from server.transport.mcp_config import _LOOM_SEARCH_TOOL_NAME
from server.transport.mcp_context import CONTEXT_FIXED_SETS
from server.transport.mcp_schemas import _HIDDEN_IDENTITY_PROPS, _HIDDEN_OP_PROPS
from server.transport.mcp_tools import _unlisted, listed_tool_names

# Per hand-written tool, the input fields its schema leaves out on every listing. A
# declaration, never applied to the schema: a name the schema lists and this list holds
# stays listed and fails the parity test. `loom_search` leaves out those the model's
# search sets alone (`namespace`, which the server selects, the ranking and pipeline
# knobs), and options the listing has no room for.
SYNTHETIC_HIDDEN: Mapping[str, frozenset[str]] = {
    _LOOM_SEARCH_TOOL_NAME: frozenset(
        {
            "block_types",
            "body_budget_tokens",
            "brute_force",
            "collapse_documents",
            "collapse_sections",
            "contains_whole",
            "date",
            "dedupe",
            "exclude",
            "facet_values",
            "formats",
            "include_per_item",
            "include_turns",
            "kinds",
            "kinds_first",
            "lexical_weight",
            "lifecycle",
            "linked_to",
            "literal",
            "match",
            "min_similarity",
            "namespace",
            "namespace_scope",
            "namespaces",
            "narrow_spans",
            "not_linked",
            "order",
            "prefer",
            "recheck_permissions",
            "reply_chars",
            "rerank",
            "rewrite",
            "search_mode",
            "session_ids",
            "source_classes",
            "sources",
            "uri_prefix",
        }
    ),
}

# The listings the parity covers and the reference tables: every toolset, and the unions
# of `context` with core and with coding.
PARITY_TOOLSETS: tuple[str, ...] = (*MCP_TOOLSETS, "core+context", "coding+context")


def listed_tool(op: Operation, toolset: str) -> str | None:
    """The tool name that carries `op` on `toolset`'s listing under the current settings,
    or None."""
    return op.mcp_tool_name if op.mcp_tool_name in listed_tool_names(toolset) else None


def _marked(info: FieldInfo) -> bool:
    """Whether an input field carries the `MCP_HIDDEN` mark."""
    extra = info.json_schema_extra
    return isinstance(extra, dict) and MCP_HIDDEN.items() <= extra.items()


def hidden_fields(op: Operation, toolset: str) -> frozenset[str]:
    """The op's input fields the tool on `toolset` does not list, computed from
    declarations: the identity rule, field marks, the dashboard-only fields, the assistant
    argument tables, and the declared synthetic, tier and context lists."""
    wire = wire_fields(op.input_model)
    fields = frozenset(wire)
    hidden = set(_HIDDEN_IDENTITY_PROPS)
    parts = toolset_parts(toolset)
    context = CONTEXT_TOOLSET in parts
    tool = op.mcp_tool_name
    if op.name in SYNTHETIC_TOOL_OPS and not is_assistant(toolset):
        # The hand-written schema; on a `context` union, the fixed set plus the other
        # parts' schema.
        parent = any(part != CONTEXT_TOOLSET for part in parts)
        left_out = (SYNTHETIC_HIDDEN[tool] | _unlisted(tool, toolset)) if parent else fields
        hidden |= (left_out - set(CONTEXT_FIXED_SETS[tool])) if context else left_out
        return fields & hidden
    if context and op.name in _MCP_CONTEXT_OPS:
        hidden |= fields - set(CONTEXT_FIXED_SETS[tool])
    else:
        hidden.update(name for name, info in wire.items() if _marked(info))
        hidden.update(_HIDDEN_OP_PROPS.get(op.name, ()))
    hidden |= _unlisted(op.name, toolset)
    if is_assistant(toolset):
        hidden.update(ASSISTANT_FORCED_ARGS.get(op.name, {}))
        hidden |= ASSISTANT_DROPPED_ARGS
        if namespace_from_connection(op.name):
            hidden.add("namespace")
    return fields & hidden
