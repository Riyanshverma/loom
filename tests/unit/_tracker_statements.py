"""Every statement the tracker readers send for one namespace, captured at the source gate
with no upstream: what each statement binds, and what it never writes into its text.

`configure` sets one source and its namespaces the way a deploy does; `capture` runs one
reader of `READER_CALLS` on a namespace and returns the statements it sent and the error
it ended with, if any. Each statement is answered with one plausible row
(`plausible_rows`), so a reader's later statements, the ones its first rows lead to, are
sent and captured too."""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest

import server.tracker.store.source as src
import server.tracker.store.source.qa_intel as qi
from server.identity.domain.relations import index as relation_index
from server.settings import settings
from server.tracker.domain import sources as tracker_sources
from server.tracker.domain.columns import COLUMNS_READ
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.relation_names import RelationNames
from server.tracker.domain.scope import ReadScope
from server.tracker.store.source import TrackerSource, base
from tests.unit._tracker_config import tracker_credentials_json

ORG = "acme"
SOURCE = "qa"
DATABASE = "loom"
REPO = "acme/zz-repo"
INCIDENTS = "acme/incidents"
ESCALATIONS = "acme/cases"

T0 = datetime(2026, 9, 1)
T1 = datetime(2026, 9, 15)

Respond = Callable[[str, dict[str, Any]], list[dict[str, Any]]]

_ID = "00000000-0000-0000-0000-000000000007"
_TABLE = re.compile(rf"\b{DATABASE}\.(\w+)")
_ALIAS = re.compile(r"\bAS\s+(\w+)", re.IGNORECASE)
# every column name the readers read, at its type in the first table that lists it
_KNOWN = {name: kind for cols in reversed(COLUMNS_READ.values()) for name, kind in cols.items()}
# an item's ref, under either name the readers select it by
_REFS = ("source_id", "sid")


def _value(kind: str, name: str, uuid: str) -> Any:
    if name in _REFS:
        return f"{REPO}#7"
    return {
        "UUID": uuid,
        "String": "",
        "UInt": 1,
        "Float": 1.0,
        "DateTime": T0,
        "Array(String)": [],
        "Array(Float)": [0.5],
    }[kind]


def plausible_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """One row for any statement: each column `COLUMNS_READ` lists for the tables it names,
    and each `AS` alias that is a known column or an id, at a value of its type. An id is
    the first one the statement binds, so a read by ids finds the rows it asked for."""
    bound = params.get("ids") or ([params["id"]] if "id" in params else [])
    uuid = str(bound[0]) if bound else _ID
    kinds: dict[str, str] = {}
    for table in _TABLE.findall(sql):
        kinds.update(COLUMNS_READ.get(table, {}))
    for alias in _ALIAS.findall(sql):
        if alias in _REFS:
            kinds[alias] = "String"
        elif (
            kind := kinds.get(alias)
            or _KNOWN.get(alias)
            or ("UUID" if alias.endswith("_id") else "")
        ):
            kinds[alias] = kind
    return [{name: _value(kind, name, uuid) for name, kind in kinds.items()}]


def no_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """Nothing for any statement: the paths a reader takes when its first read is empty."""
    return []


@dataclass
class Captured:
    sql: str
    params: dict[str, Any]


@dataclass
class RecordingGate:
    """The source gate, answering every statement from `respond` and keeping it."""

    restricted: set[str]
    respond: Respond = plausible_rows
    statements: list[Captured] = field(default_factory=list)

    async def refresh_sources(self) -> None:
        return None

    async def active_binding(self, cfg: Any) -> Any:
        return cfg

    def configured(self, cfg: Any) -> bool:
        return True

    async def read_scope(self, cfg: Any) -> ReadScope:
        return ReadScope(digest=cfg.scope_key)

    async def edges(self, source: Any, refs: Any, rel_types: Any) -> list[dict[str, Any]]:
        return []

    async def ensure_contract(self, cfg: Any) -> None:
        return None

    async def is_restricted(self, org: str, namespace: str) -> bool:
        return namespace in self.restricted

    async def relations(self, org: str, namespace: str) -> RelationNames:
        """The seed's relations: no namespace registers its own here."""
        return RelationNames.of(relation_index(()))

    async def query_rows(
        self,
        sql: str,
        params: dict[str, Any],
        *,
        cfg: Any,
        scope: ReadScope,
        tag: str,
        max_execution_s: float | None,
        query_settings: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        self.statements.append(Captured(sql, dict(params)))
        return self.respond(sql, params)


def configure(monkeypatch: pytest.MonkeyPatch, namespaces: Mapping[str, Mapping[str, Any]]) -> None:
    """One source read by `namespaces` (name → its `namespaces` entry, `org` and `source`
    implied)."""
    import json

    entries = {ns: {"org": ORG, "source": SOURCE, **spec} for ns, spec in namespaces.items()}
    sources = {
        SOURCE: {"host": "db.example.com", "port": 8443, "secure": True, "database": DATABASE}
    }
    monkeypatch.setattr(
        settings, "tracker_sources_json", json.dumps({"sources": sources, "namespaces": entries})
    )
    monkeypatch.setattr(
        settings, "tracker_credentials_json", tracker_credentials_json(source=SOURCE)
    )
    monkeypatch.setattr(settings, "tracker_live_serve", True)
    monkeypatch.setattr(
        settings,
        "tracker_restricted_repos_json",
        json.dumps({"escalation": ESCALATIONS, "incident": INCIDENTS}),
    )
    qi.reset_for_tests()
    src.reset_cache_for_tests()
    tracker_sources.reset_for_tests()


Call = tuple[tuple[Any, ...], dict[str, Any]]


async def capture(
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    reader: str,
    *,
    restricted: set[str],
    respond: Respond | None = None,
    call: Call | None = None,
) -> tuple[list[Captured], Exception | None]:
    """The statements `reader` sends on `namespace` (with `call`'s arguments, else its
    `READER_CALLS` ones), and the tracker error it raised."""
    gate = RecordingGate(restricted, respond or plausible_rows)
    monkeypatch.setattr(base, "_gate", gate)
    args, kwargs = call or READER_CALLS[reader]
    source = TrackerSource(ORG, namespace)
    try:
        await getattr(source, reader)(ORG, namespace, *args, **kwargs)
    except TrackerUnavailable as e:
        return gate.statements, e
    return gate.statements, None


class NoNeighbours:
    """Loom's own embedding store, holding nothing: the readers' statements are upstream."""

    async def nearest(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []


def readers() -> set[str]:
    """Every public reader of `TrackerSource` that takes `(org, namespace)` first.
    `checks_source` (the label of the CI history it binds), `lacking` (what the source
    holds), `read_scope` (what the caller reads of it), `reads_loom` (which store it
    reads), `admitted_on_loom` (the same, once a binding on Loom's store is admitted) and
    `repos` (the repositories it binds) send no statement of their own. `located` takes
    addresses alone and reads Loom's store under the caller's read scope: its statement is
    held by `test_tracker_loom_reads.py`."""
    left_out = (
        "admitted_on_loom",
        "checks_source",
        "lacking",
        "located",
        "read_scope",
        "reads_loom",
        "repos",
    )
    return {
        name
        for name, fn in inspect.getmembers(TrackerSource, inspect.iscoroutinefunction)
        if not name.startswith("_") and name not in left_out
    }


# One call per reader, after `(org, namespace)`: positional and keyword arguments.
READER_CALLS: dict[str, Call] = {
    "backport_prs_of": ((7,), {}),
    "backport_wanted_prs": ((), {"since": T0}),
    "builds_after": ((T0,), {}),
    "builds_naming": (("abc123",), {"pr_number": 7}),
    "cause_statements": (([7],), {"since": "2026-09-01"}),
    "causes_named_by": ((7,), {}),
    "changelog_entries": ((), {"version": "26.1", "term": "crash"}),
    "co_failures_in_hours": (("test_x", [T0]), {}),
    "component_dirs": (("Formats",), {}),
    "component_risk_latest": ((["Formats"],), {}),
    "customer_state": ((), {"org_name": "Example Corp"}),
    "customers_in_area": ((), {"component": "Formats"}),
    "duplicate_gold": ((), {}),
    "duplicate_negatives": ((), {"since": T0, "until": T1}),
    "duplicates_of": ((), {"number": 7}),
    "edges_from": (([f"{REPO}#7"],), {}),
    "embed_items": ((), {"kind": "issue", "since": T0, "closed_days": 30, "body_chars": 600}),
    "embed_items_by_number": ((), {"kind": "issue", "numbers": [7], "body_chars": 600}),
    "embed_window_keys": ((), {"kind": "issue", "closed_days": 30}),
    "error_name_codes": ((), {}),
    "escalation_context": ((), {"number": 7}),
    "escalations_in_area": ((), {"component": "Formats"}),
    "failing_tests_per_hour_median": ((), {"since": T0}),
    "fingerprint_issues": ((), {"error_code": 1, "stid": "s1", "before": T1, "limit": 5}),
    "fix_prs_of_issue": ((7,), {}),
    "fix_prs_of_issues": (([(REPO, 7)],), {}),
    "flaky_issues_matching": (("test_x",), {}),
    "incident_context": ((), {"number": 7}),
    "incidents_in_area": ((), {"component": "Formats"}),
    "issue_text": ((7,), {}),
    "item_counts": ((), {}),
    "items_by_number": (([7],), {}),
    "items_by_ref": (([f"{REPO}#7"],), {}),
    "link_issues": ((), {"since": T0}),
    "link_pr_candidates": (
        (),
        {
            "issue_number": 7,
            "terms": ["crash"],
            "idf": [1.0],
            "avg_title_len": 5.0,
            "avg_body_len": 50.0,
            "since": T0,
            "until": T1,
        },
    ),
    "merged_pr_outcomes": ((), {}),
    "merged_prs_touching": ((["src/a.cpp"], ["26.1"]), {}),
    "open_issue_counts_by_severity": ((), {}),
    "open_issues_by_component": (("Formats",), {}),
    "open_issues_naming": ((["crash"],), {}),
    "person_activity": ((), {"login": "octo"}),
    "pr_change": ((7,), {}),
    "pr_diff_sections": ((7,), {}),
    "pr_files": (([7],), {}),
    "pr_token_stats": ((), {}),
    "prs_facts": (([7],), {}),
    "prs_touching_paths": ((["src/a.cpp"],), {}),
    "prs_touching_prefix": ((), {"path_prefix": "src/"}),
    "release_blockers_with_fixes": ((), {"version": "26.1"}),
    "release_items": (("26.1",), {}),
    "similar_bugs": ((), {"text": "reader crash"}),
    "similar_frames": (
        (),
        {"kind": "issue", "frame_tokens": ["DB::read"], "paths": ["src/a.cpp"], "before": T1},
    ),
    "similar_item": ((7,), {}),
    "similar_lexical": (
        (),
        {
            "kind": "issue",
            "terms": ["crash"],
            "idf": [1.0],
            "avg_title_len": 5.0,
            "avg_body_len": 50.0,
            "before": T1,
        },
    ),
    "similar_mentions": ((), {"numbers": [7], "kinds": ["issue"], "before": T1}),
    "similar_vector": ((), {"number": 7, "before": T1}),
    "similar_vector_local": (
        (),
        {
            "vector": [0.1, 0.2],
            "dim": 2,
            "kinds": ["issue"],
            "before": T1,
            "exclude": None,
            "repo": NoNeighbours(),
        },
    ),
    "slack_threads_matching": ((), {"term": "crash"}),
    "test_day_fold": ((), {"since": T0, "until": T1}),
    "test_day_sequences": ((), {"since": T0, "until": T1}),
    "test_gap_components": ((), {}),
    "test_history": (("test_x",), {"since": T0}),
    "token_stats": ((), {}),
    "upstream_embeddings_populated": ((), {}),
    "version_exposure": ((), {"version": "26.1"}),
    "version_limits": ((), {"version": "26.1"}),
    "window_prs": ((["26.1"],), {}),
}

# A second call for a reader whose arguments choose another table.
MORE_CALLS: list[tuple[str, Call]] = [
    (
        "similar_frames",
        (
            (),
            {
                "kind": "incident",
                "frame_tokens": ["DB::read"],
                "paths": ["src/a.cpp"],
                "before": T1,
            },
        ),
    ),
]
# Every call: each reader's, then the second ones.
CALLS: list[tuple[str, Call]] = [*READER_CALLS.items(), *MORE_CALLS]
