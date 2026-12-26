"""A recording ClickHouse stub and a runner for whole erasure sagas: every count
answers one live row, so every step reaches every mutation it can issue."""

from __future__ import annotations

import contextvars
import json
import re
from datetime import datetime
from typing import Any

import pytest

from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import saga
from server.erasure.store import census as erasure_census
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import steps_memory
from server.knowledge.domain import item_links, link_checks, marks

_STEP: contextvars.ContextVar[str] = contextvars.ContextVar("step", default="")
_ALTER = re.compile(r"ALTER TABLE\s+(\S+)\s+(UPDATE|DELETE|DROP PARTITION)\b")
_LIGHT = re.compile(r"DELETE FROM\s+(\S+)")
_UPDATED = re.compile(r"WHERE \((.*)\)\s+AND \(\{erasure_mutation_tag", re.S)
# A whole-key read of a table derived from an item answers one key of the table's shape.
_KEY_READ = re.compile(r" AS k FROM (\S+) ")
_KEYS = {
    item_links.LINK_TABLE: item_links.LINK_KEY,
    item_links.ENDS_TABLE: item_links.LINK_KEY,
    link_checks.TABLE: item_links.LINK_KEY,
    item_links.ALIAS_TABLE: item_links.ALIAS_KEY,
    item_links.ALIAS_OWNERS_TABLE: item_links.ALIAS_KEY,
    item_links.FACET_TABLE: item_links.FACET_KEY,
    item_links.FACET_ITEMS_TABLE: item_links.FACET_KEY,
    item_links.DERIVATION_TABLE: item_links.DERIVATION_KEY,
    item_links.AUDIT_TABLE: item_links.AUDIT_KEY,
}


class _AnyRow(dict[str, Any]):
    """A read row with a value in every column."""

    def __missing__(self, key: str) -> str | int:
        # h is a cityHash64; version an int the summary read parses; n a count;
        # target_key the hash of a link target's address; revision a turn map's key;
        # units a refusal's literal length
        ints = ("h", "version", "n", "target_key", "top", "revision", "units")
        return 1 if key in ints else "x"


def _decision_parts(needle: str) -> str:
    """The parts of a decision mark resting on a decision of the namespace whose needle
    (`decision_marks.namespace_needles`: the opening of a quoted address) the read
    matched: one open part, as `marks.encode_parts` stores it."""
    change = marks.PartChange(
        key=json.loads(needle + '"') + "3f9a0c2e7b1d4a55",
        kind="decision",
        channel="frontmatter",
        declared="",
        state="revised",
        change_kind="revised",
        commit="",
        author="",
        place=None,
        was=None,
    )
    return marks.encode_parts([marks._new_part(change, datetime(2026, 12, 1))])


class _TraceCH:
    """One live row per count, one row for each scope read a step mutates by; every
    mutation is done at the first poll."""

    def __init__(self, trace: dict[str, list[tuple[str, str]]]) -> None:
        self.trace = trace
        # (step, table, where): a step's INSERT ... SELECT rewrite makes the rows its
        # WHERE reads stop matching; a count by another WHERE still finds the rest.
        self.rewritten: set[tuple[str, str, str]] = set()
        self.executed: list[str] = []  # every statement sent to execute, in order
        self.inserted: list[str] = []  # the table of each row insert, in order
        self.versions: list[dict[str, Any]] = []  # the loom.memory rows inserted, in order

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> Any:
        if "system.tables" in sql:
            return {"engine": "KeeperMap"}
        if "loom._migrations" in sql:  # the receipt stream's start, which the markers need
            return {"applied_at": datetime(2026, 1, 1)}
        if " AS unmarked " in sql:  # every receipt the step deletes is marked
            return {"unmarked": 0}
        if "groupArray((token, started_at, finished))" in sql:  # no graph projection in flight
            return {"now": datetime(2026, 12, 1), "keys": []}
        if " AS keys" in sql:
            return {"keys": ["k"]}
        if "location != ''" in sql:  # originals in an object store: none here
            return {"stored": 0, "elsewhere": 0}
        if " AS v" in sql and "count()" not in sql:  # a step's cut, the server's clock
            return {"v": 1}
        if "count()" not in sql:
            return None
        # The count after the postings step's delete of term rows: the delete is done at
        # the first poll, so none is left and the step goes on to the chunk rows.
        if "count() AS term_rows" in sql:
            return {"term_rows": 0}
        # A rewrite adds newer versions: the older ones still match a count bound by version.
        done = "version <" not in sql and any(
            step == _STEP.get() and f"FROM {t} " in sql and where in sql
            for step, t, where in self.rewritten
        )
        return {"n": 0 if done else 1}

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if "system.mutations" in sql:
            if "is_done = 0" in sql:
                return []
            return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]
        if "FROM loom.legal_holds" in sql:
            # One released hold to scrub; an active one to mark is left to the step's own
            # tests (test_legal_hold_erasure), as its row is a whole hold.
            if "state = 'active'" in sql:
                return []
            return [
                {
                    "namespace": "a",
                    "hold_no": 1,
                    "placed_at": "2026-01-01 00:00:00.000",
                    "released_at": "2026-01-02 00:00:00.000",
                    "erased_at": None,
                    "version": 1,
                }
            ]
        # The namespaces' attribution opt-out lists: none here, as an entry is a whole
        # list; the step's own tests (test_erasure_optout_adder) blank its adder.
        if "attribution_opt_out" in sql:
            return []
        if sql.startswith("SELECT group_id FROM loom.principal_groups"):
            return [{"group_id": "g"}]
        # A lineage scrub's round: one key until its stamp is written.
        if "AS top FROM loom.decision_sources" in sql:
            stamped = any(
                (step, t) == (_STEP.get(), "loom.decision_sources") for step, t, _ in self.rewritten
            )
            return [] if stamped else [_AnyRow()]
        # A resting page's decision mark row: its parts hold the read's needle.
        if "AS mark_id, parts FROM" in sql:
            return [_AnyRow(parts=_decision_parts(params["needles"][0]))]
        # A user saga's name rewrite reads the addresses with a version that names the
        # user: one, until the step's rewrite of the names ran, so the step rewrites once.
        if sql.startswith("SELECT DISTINCT namespace, source_uri FROM loom.documents"):
            rewrote = any(" UPDATE published_by = if(" in done for done in self.executed)
            return [] if rewrote else [_AnyRow()]
        # The history of the memories naming the user: one another writer holds, of which
        # the user wrote a version and settled a conflict, so the principal step rewrites
        # its writer and its marker.
        if "AS mid, min(version) AS first" in sql:
            return [
                {
                    "ns": "a",
                    "mid": "00000000-0000-0000-0000-0000000000a1",
                    "first": 1,
                    "by_first": False,
                    "by_head": False,
                    "wrote": True,
                    "wrote_at": datetime(2026, 1, 1),
                    "resolved": True,
                    "resolved_at": datetime(2026, 1, 1),
                }
            ]
        # The erased user wrote no shared proven-query record: the step's own tests
        # (test_erasure_proven_queries) purge them.
        if "memory_type = 'proven_query'" in sql:
            return []
        # The erased user holds no entity record, so a person erasure's plan is empty and
        # its step deletes by the user id alone (test_erasure_entity_steps plans more).
        if "FROM loom.entity_records" in sql:
            return []
        if (m := _KEY_READ.search(sql)) and m.group(1) in _KEYS:
            key = _KEYS[m.group(1)]
            return [{"k": [1 if t.startswith("UInt") else "x" for t in key.types]}]
        if "toStartOfHour(ts) AS h" in sql:  # one hour holds the receipts to mark
            return [{"h": datetime(2026, 12, 1), "n": 1}]
        if sql.startswith(("SELECT DISTINCT", "SELECT namespace,", "SELECT cityHash64")):
            return [_AnyRow()]
        if sql.startswith("SELECT _partition_id"):  # one partition holds the scope's rows
            return [{"partition_id": "0a1b", "n": 1}]
        if "blob_path" in sql and "loom.documents" in sql:
            return [{"source_uri": "doc://a", "blob_path": "o/a/blob"}]
        return []

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        """A row insert rewrites no row a count matches: recorded, not traced. One into
        loom.memory writes new versions of memory rows, so it is traced as `INSERT`."""
        self.inserted.append(table)
        if table == "loom.memory":
            self.versions += rows
            self.trace.setdefault(_STEP.get(), []).append(("INSERT", table))

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> int:
        """The rows written: one for a rewrite, as one row lives per count."""
        if m := _ALTER.search(sql):
            entry = (m.group(2), m.group(1))
            # An update in place (`run_mutation`'s form) is done at the first poll: the rows
            # its WHERE reads stop matching a later count of the step.
            if m.group(2) == "UPDATE" and (where := _UPDATED.search(sql)):
                self.rewritten.add((_STEP.get(), m.group(1), where.group(1)))
        elif m := _LIGHT.search(sql):
            entry = ("LIGHTWEIGHT", m.group(1))
        else:
            entry = ("OTHER", sql.split()[0])
            # A rewrite: the rows its WHERE reads (`rewrite_live_rows`' form) stop matching.
            # A lease or the lineage stamp has no such WHERE: '' stands for every row of
            # its table. The copy of a user's cancels writes rows with no identity,
            # outside the scope, and rewrites none of it.
            if sql.startswith("INSERT INTO ") and sql != steps_memory._KEEP_OTHERS_CANCELS:
                where = sql.partition(" FINAL WHERE ")[2].removesuffix(")")
                self.rewritten.add((_STEP.get(), sql.split()[2], where))
        self.trace.setdefault(_STEP.get(), []).append(entry)
        self.executed.append(sql)
        return int(sql.startswith("INSERT INTO ") and " SELECT " in sql)


def saga_runner(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`run(scope_type, scope_value)`: the saga's trace of (step, statements).
    `run.ch.executed` holds every statement, `run.last["out"]` the saga's result."""
    trace: dict[str, list[tuple[str, str]]] = {}
    order: list[str] = []
    last: dict[str, Any] = {}
    ch = _TraceCH(trace)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def _noop(*a: Any, **kw: Any) -> None:
        return None

    async def _clean(*a: Any, **kw: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(erasure_ledger, "insert_request_checkpoint", _noop)
    monkeypatch.setattr("server.observability.audit.emit", _noop)
    monkeypatch.setattr("server.core.namespace_write_marks.bump", _noop)
    monkeypatch.setattr(erasure_census, "residue_census", _clean)

    real_do_step = saga._do_step

    async def _traced(*, step_name: str, **kw: Any) -> Any:
        order.append(step_name)
        token = _STEP.set(step_name)
        try:
            return await real_do_step(step_name=step_name, **kw)
        finally:
            _STEP.reset(token)

    monkeypatch.setattr(saga, "_do_step", _traced)

    async def _run(scope_type: str, scope_value: str) -> list[tuple[str, tuple[Any, ...]]]:
        order.clear()
        trace.clear()
        ch.executed.clear()
        ch.versions.clear()
        inp = ErasureRequestInput(
            org="o", scope_type=scope_type, scope_value=scope_value, requester="ops"
        )
        inp, row, erasure_id, now = await saga.begin_erasure(inp)
        out = await saga.run_saga(
            input=inp,
            row=row,
            erasure_id=erasure_id,
            requested_at=now,
            previously_completed=set(),
        )
        assert out.status == "completed", out.failure_reason
        assert [s.step for s in out.steps] == order
        last["out"] = out
        return [(name, tuple(trace.get(name, ()))) for name in order]

    _run.last = last  # type: ignore[attr-defined]
    _run.ch = ch  # type: ignore[attr-defined]
    return _run


def ns_list(external: bool) -> str:
    """A namespace_list scope value."""
    return json.dumps({"namespaces": ["a", "b"], "external": external})
