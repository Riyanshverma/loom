"""A composite read declaration over the linked corpus (`tests/fixtures/linked_corpus.py`):
blocker issues matching a topic, the changes that fix them, the backport changes of those,
and change counts per target branch. Generic and synthetic.

Its waves are `[[blockers, branches], [fixes], [lines]]`. A variant's extra part binds
nothing, so it joins wave 0.
"""

from __future__ import annotations

import copy
from typing import Any

# A live part's operation: the live fixture registration's (`tests/fixtures/live/
# registrations.py`, `registration()` and `operation()`) in `eng`.
LIVE_OP = "eng/docs/recent"

BLOCKER_FIXES: dict[str, Any] = {
    "namespace": "eng",
    "name": "blocker_fixes",
    "description": (
        "Blocker issues matching a topic, the changes that fix them, and the backport "
        "changes of those fixes, with change counts per target branch."
    ),
    "params": [
        {
            "name": "topic",
            "type": "string",
            "required": True,
            "description": "Words the blocker issues contain.",
        }
    ],
    "parts": [
        {
            "id": "blockers",
            "kind": "search",
            "request": {"facets": {"status": "blocker"}, "top_k": 20},
            "bindings": [{"path": "query", "param": "topic"}],
        },
        {
            "id": "branches",
            "kind": "query",
            "request": {
                "datasets": [{"kind": "facets", "fields": ["target_branch"]}],
                "group_by": [{"column": {"column": "target_branch"}}],
                "aggregates": [{"fn": "count", "name": "changes"}],
            },
        },
        {
            "id": "fixes",
            "kind": "fetch",
            "request": {"links": {"relations": ["fixed_by"], "direction": "out", "depth": 1}},
            "bindings": [{"path": "items[].source_uri", "part": "blockers", "select": "addresses"}],
        },
        {
            "id": "lines",
            "kind": "fetch",
            "request": {"links": {"relations": ["backport"], "direction": "both", "depth": 1}},
            "bindings": [{"path": "items[].source_uri", "part": "fixes", "select": "addresses"}],
        },
    ],
}
WAVES = [["blockers", "branches"], ["fixes"], ["lines"]]


def composite_decl(*, cross_namespace: bool = False, live: bool = False) -> dict[str, Any]:
    """BLOCKER_FIXES, a copy; `cross_namespace` adds the part `ops_target` (a fetch of the
    corpus's document in `ops`), `live` the part `status` (one call of `LIVE_OP`)."""
    decl = copy.deepcopy(BLOCKER_FIXES)
    if cross_namespace:
        from tests.fixtures.linked_corpus import OPS, OPS_TARGET

        decl["parts"].append(
            {
                "id": "ops_target",
                "kind": "fetch",
                "request": {"namespace": OPS, "source_uri": OPS_TARGET},
            }
        )
    if live:
        decl["parts"].append({"id": "status", "kind": "live", "request": {"op": LIVE_OP}})
    return decl
