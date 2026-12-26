"""Decisions as first-class records: key derivation, field shaping, the record, precedents
and outcome handlers and the seed decision memory.chain serves, over stubbed planes. The
clickhouse-local tests of the record's retirement and the outcome's write are in
test_decision_retirement.py."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from server.memory.app import decisions as svc
from server.memory.app import kind_records
from server.memory.domain import decision_statement as stmt
from server.memory.domain.decision_schema import SCHEMA_FIELDS
from server.memory.domain.edge_relations import canonical_link_relation
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.domain.files import detect_value_files
from server.memory.domain.sensitivity import detect_sensitivity
from tests.unit.clickhouse_local import ddl
from tests.unit.decision_inputs import record_input
from tests.unit.memory_store import heads_from


def test_decision_key_is_the_record_plane_identity_key() -> None:
    k1 = svc.decision_key("deploy", "Roll back or hotfix the 26.5 image?")
    k2 = svc.decision_key("Deploy", "roll back or hotfix the 26.5 image")
    assert k1.startswith("decision:") and k1 == k2  # canonicalised identity
    assert svc.decision_key("deploy", "another scenario") != k1


def test_record_fields_mark_absent_optionals_and_join_alternatives() -> None:
    f = svc.record_fields(
        {
            "category": "deploy",
            "scenario": "s",
            "reasoning": "r",
            "outcome": "rollback",
            "alternatives": ["hotfix", "wait"],
            "confidence": 0.8,
        }
    )
    assert f["alternatives"] == {"value": "hotfix\nwait", "state": "value"}
    assert f["realized_outcome"] == {"state": "absent"} and f["success"] == {"state": "absent"}
    assert f["confidence"]["value"] == 0.8
    assert set(f) == {s["name"] for s in SCHEMA_FIELDS}


def test_clean_alternatives_dedupes_and_caps() -> None:
    assert svc.clean_alternatives([" Hotfix ", "hotfix", "", "wait"]) == ["Hotfix", "wait"]
    assert len(svc.clean_alternatives([f"a{i}" for i in range(20)])) == svc.MAX_ALTERNATIVES
    # A long alternative is cut at a space and marked; one first word longer than the
    # limit leaves the mark alone.
    words = "w " * 200
    (cut,) = svc.clean_alternatives([words])
    assert cut == "w " * 149 + "w…" and len(cut) <= svc.ALTERNATIVE_CHARS
    assert svc.clean_alternatives(["wait", "z" * 400]) == ["wait", "…"]
    # A path straddling the cut is never kept in half (`LruCache.c` of `LruCache.cpp`), so
    # neither the record's files nor the statement's name a file the decision never names.
    long = "y" * 279 + " src/cache/LruCache.cpp is slow"
    assert long[: svc.ALTERNATIVE_CHARS].endswith(" src/cache/LruCache.c")
    (cut,) = svc.clean_alternatives([long])
    assert cut == "y" * 279 + "…"
    assert svc.decision_files({"alternatives": [cut]}) is None
    assert detect_value_files(stmt.memory_value({"outcome": "o", "alternatives": [cut]})) == []
    # Unspaced CJK is cut between two wide characters, so two options that differ after
    # the limit's first 299 characters are one, and two that differ before are two.
    cjk = "使用哈希集合存储去重结果" * 30
    (cut,) = svc.clean_alternatives([cjk])
    assert cut == cjk[: svc.ALTERNATIVE_CHARS - 1] + "…"
    assert len(svc.clean_alternatives([cjk + "甲", cjk + "乙"])) == 1
    assert len(svc.clean_alternatives(["甲" + cjk, "乙" + cjk])) == 2
    # Unspaced Thai has no wide characters and no space: one token past the limit, it
    # leaves the mark alone, as a long path does; so does unspaced Korean, which is cut at
    # a space only.
    assert svc.clean_alternatives(["ใช้ตารางแฮช" * 40]) == ["…"]
    assert svc.clean_alternatives(["데이터베이스를사용합니다" * 30]) == ["…"]
    # The mark follows the last word, not the punctuation or dash the cut left.
    (cut,) = svc.clean_alternatives(["y" * 290 + " slow, " + "z" * 40])
    assert cut == "y" * 290 + " slow…"
    (cut,) = svc.clean_alternatives(["y" * 285 + " option — " + "z" * 40])
    assert cut == "y" * 285 + " option…"
    (cut,) = svc.clean_alternatives(["甲" * 298 + "，" + "乙" * 10])
    assert cut == "甲" * 298 + "…"
    # An alternative that fits is kept as written.
    fits = "y" * 270 + " src/cache/LruCache.cpp"
    assert svc.clean_alternatives([fits]) == [fits]
    assert svc.decision_files({"alternatives": [fits]}) == ["src/cache/LruCache.cpp"]


def test_the_record_holds_long_alternatives_cut_at_their_cap(env) -> None:
    _, calls, h = env
    words = "w " * 200
    asyncio.run(h.handle_decision_record(record_input(alternatives=[words, "z" * 400])))
    stored = calls["record"][-1].fields["alternatives"].value.split("\n")
    assert stored == ["w " * 149 + "w…", "…"]


def test_influenced_is_a_canonical_verb_and_influenced_by_flips() -> None:
    assert canonical_link_relation("influences") == ("influenced", False)
    assert canonical_link_relation("influenced_by") == ("influenced", True)


class _CH:
    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.blocked: list[str] = []  # blacklisted phrases
        self.identities: dict[str, tuple[str, str, str]] = {}
        self.run_used: list[str] = []
        self.queries: list[str] = []
        # keys whose writer's live row is tagged decision:proposed
        self.proposed: set[str] = set()
        # keys whose writer's row a conflict resolution superseded behind another row
        self.superseded: set[str] = set()
        # keys whose writer's live row was deleted after the record
        self.deleted: set[str] = set()
        # keys whose writer's live row was deleted before the record write, which retires it
        self.retired: set[str] = set()
        # when each key's decision took effect, as its record's valid_at; absent = unset
        self.valid_at: dict[str, datetime] = {}
        # what resting_documents answers for any keys
        from server.knowledge.app.resting_documents import NONE_RESTING

        self.resting = NONE_RESTING

    async def query_all(self, sql, params=None):
        self.queries.append(sql)
        if "FROM loom.memory_records" in sql:
            return [
                {
                    "memory_key": k,
                    "rid": f"rec-{k}",
                    "record_json": json.dumps(v),
                    "valid_at": self.valid_at.get(k),
                    "created_at": datetime(2026, 1, 1),
                    "identity_agent": self.identities.get(k, ("-", "-", "-"))[0],
                    "user_id": self.identities.get(k, ("-", "-", "-"))[1],
                    "session_id": self.identities.get(k, ("-", "-", "-"))[2],
                    "proposed": k in self.proposed,
                }
                for k, v in self.records.items()
                if k in (params or {}).get("keys", [])
            ]
        return []

    async def query_one(self, sql, params=None):
        self.queries.append(sql)
        if "FROM loom.agent_runs" in sql:
            return {"memories_used": list(self.run_used)}
        if "AS rid" in sql:  # the key's newest active record
            key = (params or {}).get("key")
            if key not in self.records:
                return None
            return {
                "rid": "rec-1",
                "mid": None,
                "record_json": json.dumps(self.records[key]),
                "created_at": datetime(2026, 1, 1),
            }
        live_rows = "FROM loom.memory FINAL" in sql and "memory_type = {schema:String}" in sql
        if live_rows and (params or {}).get("schema") == "decision":
            (key,) = (params or {})["keys"]
            rec = self.records.get(key)
            if rec is None:
                return None
            agent, user_id, session_id = self.identities[key]
            return {
                "identity_agent": agent,
                "user_id": user_id,
                "session_id": session_id,
                "record_json": json.dumps(rec),
                "created_at": datetime(2026, 1, 1),
            }
        return None


@pytest.fixture
def env(monkeypatch):
    from server.memory.app import decision as h

    ch = _CH()
    calls: dict[str, list[Any]] = {
        "record": [],
        "set": [],
        "link": [],
        "search": [],
        "outcome_run": [],
        "schema": [],
        "resting": [],
    }

    async def fake_schema_by_name(org, ns, name):
        return {"status": "active", "schema_id": "sid"} if calls["schema"] else None

    async def fake_schema_fields(org, ns, schema):
        return [{"field_name": f.name} for f in calls["schema"][-1].fields]

    async def fake_register(inp):
        calls["schema"].append(inp)
        return SimpleNamespace(schema_id="sid")

    async def fake_record_write(inp, *, retire_unless_live=False, raise_pending=True):
        calls["record"].append(inp)
        calls.setdefault("flags", []).append((retire_unless_live, raise_pending))
        ch.identities[inp.memory_key] = (inp.agent, inp.user_id, inp.session_id)
        if inp.valid_at is None:
            ch.valid_at.pop(inp.memory_key, None)
        else:
            ch.valid_at[inp.memory_key] = inp.valid_at
        ch.records[inp.memory_key] = {
            k: (v.value if hasattr(v, "value") else v.get("value")) for k, v in inp.fields.items()
        }
        # Under Postgres the write retires the record when the writer's row is gone.
        return SimpleNamespace(record_id="rec-1", _retired=inp.memory_key in ch.retired)

    async def fake_set(inp):
        calls["set"].append(inp)
        if "decision:proposed" in inp.tags:
            ch.proposed.add(inp.memory_key)
        else:
            ch.proposed.discard(inp.memory_key)
        mid = f"mem-{inp.memory_key}"
        row = {"memory_id": mid, "source_class": inp.source_class or "asserted"}
        return SimpleNamespace(version=1, memory_id=mid, _row=row)

    async def fake_link(inp):
        calls["link"].append(inp)
        return SimpleNamespace(linked=True)

    async def fake_search(inp):
        calls["search"].append(inp)
        hits = [
            SimpleNamespace(memory_key=k, similarity=0.9 - 0.1 * i)
            for i, k in enumerate(ch.records)
        ]
        return SimpleNamespace(results=hits, embedding_model="fake")

    async def fake_tombstone(*_a, **_k):
        calls.setdefault("tombstone", []).append(_a)

    async def fake_get_by_key(identity, memory_key, **kw):
        # The writer's live row: the last memory.set under the key.
        sets = [c for c in calls["set"] if c.memory_key == memory_key]
        if not sets:
            return None
        last = sets[-1]
        # The outcome must read the row under the identity the decision was recorded with.
        assert (identity.agent, identity.user_id, identity.session_id) == (
            last.agent,
            last.user_id,
            last.session_id,
        )
        return SimpleNamespace(
            org=identity.org,
            namespace=identity.namespace,
            memory_key=memory_key,
            value=last.value,
            status="superseded" if memory_key in ch.superseded else "active",
            pinned=False,
            files=list(last.files or []),
            source_class=last.source_class or "asserted",
            source_resource_id=last.source_resource_id,
            tags=list(last.tags),
            valid_at=last.valid_at,
            entities=list(last.entities),
        )

    async def fake_rows_by_identity(idents):
        # The writers' live rows: the last memory.set under each identity and key.
        out = {}
        for ident in idents:
            _org, ns, agent, user_id, session_id, key = ident
            sets = [
                c
                for c in calls["set"]
                if c.memory_key == key and (c.agent, c.user_id, c.session_id) == ident[2:5]
            ]
            if sets and key not in ch.deleted:
                out[ident] = SimpleNamespace(
                    memory_id=f"id-{key}",
                    version=len(sets),
                    memory_type="decision",
                    namespace=ns,
                    agent=agent,
                    user_id=user_id,
                    session_id=session_id,
                    memory_key=key,
                    value=sets[-1].value,
                    source_resource_id=sets[-1].source_resource_id,
                    source_class=sets[-1].source_class or "",
                    valid_at=sets[-1].valid_at,
                )
        return out

    async def fake_outcome_run(inp):
        calls["outcome_run"].append(inp)
        return SimpleNamespace(applied=len(inp.memory_keys))

    import server.memory.app.ops as mops
    import server.memory.app.records as hrec
    import server.memory.app.search as msearch
    from server.memory.app import write as write_mod

    monkeypatch.setattr(hrec, "_schema_by_name", fake_schema_by_name)
    monkeypatch.setattr(hrec, "_schema_fields", fake_schema_fields)
    monkeypatch.setattr(hrec, "handle_memory_schema_register", fake_register)
    monkeypatch.setattr(hrec, "write_record", fake_record_write)
    monkeypatch.setattr(write_mod, "handle_memory_set", fake_set)
    monkeypatch.setattr("server.memory.app.write.handle_memory_set", write_mod.handle_memory_set)
    monkeypatch.setattr(mops, "handle_memory_link", fake_link)
    monkeypatch.setattr(mops, "handle_memory_outcome_run", fake_outcome_run)
    monkeypatch.setattr(msearch, "handle_memory_search", fake_search)
    import server.memory.app.blacklist_guard as blacklist

    async def fake_find_match(*, org, namespace, value, policy=None):
        hit = any(re.search(p, value) for p in ch.blocked)
        return SimpleNamespace(pattern_id="bl-1", scope="namespace", reason="r") if hit else None

    async def fake_note_hit(pattern_id):
        return None

    monkeypatch.setattr(blacklist, "find_match", fake_find_match)
    monkeypatch.setattr(blacklist, "note_hit", fake_note_hit)

    async def fake_resting(org, ns, keys, *, cap=20):
        # The documents resting on the keys a call changed: none unless a test sets them.
        calls["resting"].append(list(keys))
        return ch.resting

    monkeypatch.setattr(h, "tombstone_kind_records", fake_tombstone)
    monkeypatch.setattr(h, "resting_documents", fake_resting)
    monkeypatch.setattr(h, "get_by_key", fake_get_by_key)
    monkeypatch.setattr(kind_records, "memory_rows_by_identity_keys", fake_rows_by_identity)
    from server.memory.store import operator_edges

    # The watched edges out of the decision read before a record: none here.
    monkeypatch.setattr(operator_edges, "_default_client", lambda: ch)
    with patch.object(h, "get_client", return_value=ch):
        yield ch, calls, h


def test_record_writes_schema_once_record_memory_and_edges(env) -> None:
    ch, calls, h = env
    out = asyncio.run(h.handle_decision_record(record_input()))
    key = svc.decision_key("Deploy", "Roll back or hotfix the 26.5 image?")
    assert out.memory_key == key and out.record_id == "rec-1" and out.superseded_prior is False
    assert len(calls["schema"]) == 1 and calls["schema"][0].name == "decision"
    assert [f.name for f in calls["schema"][0].fields] == [s["name"] for s in SCHEMA_FIELDS]
    rec = calls["record"][0]
    assert rec.schema_name == "decision" and rec.memory_key == key
    assert rec.fields["alternatives"].value == "hotfix forward\nwait"
    mem = calls["set"][0]
    assert mem.memory_type == "decision" and mem.memory_key == key and mem.run_id == "r1"
    assert mem.value.startswith(
        "Roll back or hotfix the 26.5 image? Decided rollback because Rollback is"
    )
    assert "Rejected: hotfix forward; wait." in mem.value
    assert "decision:category:deploy" in mem.tags and mem.source_trace == "run:r1"
    assert out.edges_written == 2
    assert [(ln.from_key, ln.relation) for ln in calls["link"]] == [
        ("ci:flaky-runner", "caused"),
        ("policy:no-friday-deploys", "influenced"),
    ]
    assert all(ln.to_key == key and ln.run_id == "r1" for ln in calls["link"])
    assert "decision.outcome" in out.next
    # second write for the same scenario: schema not re-registered, prior reported
    again = asyncio.run(h.handle_decision_record(record_input(outcome="hotfix forward")))
    assert again.superseded_prior is True and len(calls["schema"]) == 1


@pytest.mark.parametrize("postgres", [False, True])
def test_the_record_retires_where_the_writers_row_is_gone(env, monkeypatch, postgres) -> None:
    """The record write retires the record when the writer's row was deleted before it:
    under Postgres in its own transaction (`retire_unless_live`), with no ClickHouse
    tombstone after it; in ClickHouse by the tombstone statement after the write."""
    from types import SimpleNamespace

    ch, calls, h = env
    monkeypatch.setattr(h, "pg", SimpleNamespace(enabled=lambda: postgres))
    asyncio.run(h.handle_decision_record(record_input()))
    assert calls["flags"] == [(True, False)]
    assert len(calls.get("tombstone", [])) == (0 if postgres else 1)


def _publication_pending(monkeypatch, h, heads: dict[str, Any]) -> list[Any]:
    """Under Postgres: memory.set stores the row, then answers its publication pending, as
    for a 'high' row the lanes have not published by its lease's end, and the head of a
    writer's key reads `heads` (by key, its row as dumped). Returns the keys the head read
    asked."""
    from server.core import pg_lease
    from server.memory.app import write as write_mod

    stored = write_mod.handle_memory_set

    async def pending_set(inp):
        await stored(inp)
        raise pg_lease.PublicationPending()

    asked: list[Any] = []

    async def rows_by_identity(idents):
        asked.extend(idents)
        return {
            ident: SimpleNamespace(model_dump=lambda key=ident[5]: dict(heads[key]))
            for ident in idents
            if ident[5] in heads
        }

    monkeypatch.setattr(h, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(write_mod, "handle_memory_set", pending_set)
    monkeypatch.setattr(h, "memory_rows_by_identity_keys", rows_by_identity)
    return asked


def test_under_postgres_a_pending_row_is_recorded_linked_and_supersedes(env, monkeypatch) -> None:
    """Fails when memory.set's PublicationPending skips the record, the edges or the
    supersede, or the call answers anything but the pending naming its key and record once
    they are written: the row is committed, and the supersede retires behind it as Postgres
    holds it."""
    from server.core import pg_lease
    from server.memory.app.decision_supersede import SupersedeResult

    ch, calls, h = env
    key = svc.decision_key("Deploy", "Roll back or hotfix the 26.5 image?")
    old = svc.decision_key("Deploy", "Ship on Fridays?")
    held = {"memory_id": "held-row", "status": "active"}
    asked = _publication_pending(monkeypatch, h, {key: held})
    behind: list[Any] = []

    async def supersede_keys(supersession, *, new_key, new_row, follows):
        behind.append((list(supersession.supersedes), new_key, dict(new_row)))
        return SupersedeResult([old], [])

    monkeypatch.setattr(h, "supersede_keys", supersede_keys)
    monkeypatch.setattr(h, "follow_beside_response", lambda **kw: None)
    with pytest.raises(pg_lease.PublicationPending) as pending:
        asyncio.run(h.handle_decision_record(record_input(supersedes=[old])))
    assert pending.value.code == "PUBLICATION_PENDING" and pending.value.extra["committed"]
    assert (pending.value.extra["memory_key"], pending.value.extra["record_id"]) == (key, "rec-1")
    assert [r.memory_key for r in calls["record"]] == [key]
    assert calls["flags"] == [(True, False)] and "tombstone" not in calls
    assert [ln.relation for ln in calls["link"]] == ["caused", "influenced"]
    assert asked == [("o", "n", "claude", "-", "-", key)]
    assert behind == [([old], key, held)]
    assert calls["resting"] == []  # read only for an answer


def test_under_postgres_a_pending_row_deleted_since_refuses_once_recorded(env, monkeypatch) -> None:
    """Fails when a pending row deleted before its head is read skips its record (which the
    record write retires), links and supersedes behind no row, or answers anything but a
    409: a pending would tell its caller that the decision stands."""
    from fastapi import HTTPException

    ch, calls, h = env
    _publication_pending(monkeypatch, h, {})
    with pytest.raises(HTTPException) as refused:
        asyncio.run(h.handle_decision_record(record_input(supersedes=["decision:" + "a" * 32])))
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "PRECONDITION_FAILED"
    assert refused.value.detail["message"].endswith("send the call again")
    assert len(calls["record"]) == 1 and calls["flags"] == [(True, False)]
    assert calls["link"] == []


@pytest.mark.parametrize("pending", [False, True])
def test_under_postgres_a_row_deleted_before_its_record_refuses_pending_or_not(
    env, monkeypatch, pending
) -> None:
    """Fails when a decision whose row was deleted before its record write, which retires
    the record it wrote, links, supersedes or answers anything but the 409 of a pending row
    found gone: a 200 would let question.answer close its question on a deleted decision.
    The pending row's head, were it read, is the key's row written again since; the
    retirement refuses before that read."""
    from fastapi import HTTPException

    from server.memory.app.decision_supersede import SupersedeResult

    ch, calls, h = env
    key = svc.decision_key("Deploy", "Roll back or hotfix the 26.5 image?")
    asked: list[Any] = []
    if pending:
        again = {"memory_id": "written-again", "status": "active"}
        asked = _publication_pending(monkeypatch, h, {key: again})
    else:
        monkeypatch.setattr(h, "pg", SimpleNamespace(enabled=lambda: True))
    ch.retired.add(key)
    superseded: list[Any] = []

    async def supersede_keys(supersession, **kw):
        superseded.append(supersession)
        return SupersedeResult([], [])

    monkeypatch.setattr(h, "supersede_keys", supersede_keys)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(h.handle_decision_record(record_input(supersedes=["decision:" + "a" * 32])))
    assert refused.value.status_code == 409
    assert refused.value.detail == {
        "code": "PRECONDITION_FAILED",
        "message": f"decision {key!r} was deleted while this call recorded it, and its record "
        "was retired; send the call again",
    }
    assert len(calls["record"]) == 1 and calls["flags"] == [(True, False)]
    assert calls["link"] == [] and superseded == [] and "tombstone" not in calls
    assert asked == []


def test_under_postgres_an_outcome_whose_row_is_pending_is_recorded_and_credited(
    env, monkeypatch
) -> None:
    """Fails when memory.set's PublicationPending skips the outcome's record or the run's
    credit, or the call answers anything else once they are written."""
    from server.core import pg_lease
    from server.memory.api.models_decision import DecisionOutcomeInput

    ch, calls, h = env
    d = asyncio.run(h.handle_decision_record(record_input()))
    _publication_pending(monkeypatch, h, {d.memory_key: {"memory_id": "held-row"}})
    ch.run_used = ["ci:flaky-runner"]
    outcome = DecisionOutcomeInput(
        org="o",
        namespace="n",
        memory_key=d.memory_key,
        realized_outcome="rollback took 90s; no user impact",
        success=True,
    )
    with pytest.raises(pg_lease.PublicationPending) as pending:
        asyncio.run(h.handle_decision_outcome(outcome))
    assert pending.value.extra["memory_key"] == d.memory_key
    rec = calls["record"][-1]
    assert len(calls["record"]) == 2 and rec.fields["success"].value is True
    assert [c.memory_keys for c in calls["outcome_run"]] == [["ci:flaky-runner"]]


def test_under_postgres_an_outcome_whose_pending_row_was_deleted_answers_404(
    env, monkeypatch
) -> None:
    """Fails when an outcome whose pending row was deleted before its head was read answers
    anything but the 404 of a decision gone, as for a delete memory.set's fence sees, or
    credits the run: its record, written, was retired."""
    from server.core.errors import NotFoundError
    from server.memory.api.models_decision import DecisionOutcomeInput

    ch, calls, h = env
    d = asyncio.run(h.handle_decision_record(record_input()))
    _publication_pending(monkeypatch, h, {})
    read = h.get_by_key

    async def deleted_by_the_write(identity, memory_key, **kw):
        # The row reads live until the outcome's write, which the delete overtakes.
        return None if len(calls["set"]) > 1 else await read(identity, memory_key, **kw)

    monkeypatch.setattr(h, "get_by_key", deleted_by_the_write)
    ch.run_used = ["ci:flaky-runner"]
    outcome = DecisionOutcomeInput(
        org="o", namespace="n", memory_key=d.memory_key, realized_outcome="x", success=True
    )
    with pytest.raises(NotFoundError) as gone:
        asyncio.run(h.handle_decision_outcome(outcome))
    assert str(gone.value).startswith(f"no active decision {d.memory_key!r}")
    assert len(calls["record"]) == 2 and calls["outcome_run"] == []


def test_a_scenario_without_latin_letters_records_under_its_own_key(env) -> None:
    ch, calls, h = env
    out = asyncio.run(
        h.handle_decision_record(
            record_input(category="хранение", scenario="Срок хранения журналов")
        )
    )
    assert out.memory_key == svc.decision_key("хранение", "срок хранения журналов")
    assert out.memory_key != svc.decision_key("хранение", "Срок хранения отчётов")
    assert calls["record"][0].memory_key == out.memory_key == calls["set"][0].memory_key


def test_a_scenario_of_punctuation_alone_is_refused_before_any_write(env) -> None:
    from fastapi import HTTPException

    ch, calls, h = env
    with pytest.raises(HTTPException) as ei:
        asyncio.run(h.handle_decision_record(record_input(scenario="?! …")))
    assert ei.value.status_code == 400 and ei.value.detail["code"] == "MISSING_IDENTITY_FIELD"
    assert ei.value.detail["fields"] == ["scenario"]
    assert not calls["schema"] and not calls["record"] and not calls["set"]


def test_precedents_search_decisions_and_join_records(env) -> None:
    from server.memory.api.models_decision import DecisionPrecedentsInput

    ch, calls, h = env
    asyncio.run(h.handle_decision_record(record_input()))
    asyncio.run(
        h.handle_decision_record(
            record_input(scenario="Pin or float the runner image?", outcome="pin")
        )
    )
    out = asyncio.run(
        h.handle_decision_precedents(
            DecisionPrecedentsInput(
                org="o", namespace="n", query="bad image in production", category="deploy", top_k=5
            )
        )
    )
    assert calls["search"][0].memory_type == "decision"
    assert calls["search"][0].tags == ["decision:category:deploy"]
    assert [p.outcome for p in out.precedents] == ["rollback", "pin"]
    assert out.precedents[0].alternatives == ["hotfix forward", "wait"]
    assert out.precedents[0].similarity == pytest.approx(0.9)
    none = asyncio.run(
        h.handle_decision_precedents(
            DecisionPrecedentsInput(org="o", namespace="n", query="x", with_outcome_only=True)
        )
    )
    assert none.precedents == []  # no realized outcomes yet


def test_a_decision_served_in_two_sessions_is_one_precedent(env, monkeypatch) -> None:
    import server.memory.app.search as msearch
    from server.memory.api.models_decision import DecisionPrecedentsInput

    ch, calls, h = env
    asyncio.run(h.handle_decision_record(record_input()))
    (key,) = ch.records

    asked: list[int] = []

    async def two_rows(inp):
        asked.append(inp.top_k)
        hits = [SimpleNamespace(memory_key=key, similarity=s) for s in (0.9, 0.8)]
        return SimpleNamespace(results=hits, embedding_model="fake")

    monkeypatch.setattr(msearch, "handle_memory_search", two_rows)
    out = asyncio.run(
        h.handle_decision_precedents(DecisionPrecedentsInput(org="o", namespace="n", query="q"))
    )
    assert [p.similarity for p in out.precedents] == [pytest.approx(0.9)]
    assert asked == [30]  # ten precedents at three rows each


def test_outcome_revises_the_record_and_credits_the_run(env) -> None:
    from server.memory.api.models_decision import DecisionOutcomeInput

    ch, calls, h = env
    d = asyncio.run(h.handle_decision_record(record_input()))
    ch.run_used = ["ci:flaky-runner", "runbook:rollback"]
    out = asyncio.run(
        h.handle_decision_outcome(
            DecisionOutcomeInput(
                org="o",
                namespace="n",
                memory_key=d.memory_key,
                realized_outcome="rollback took 90s; no user impact",
                success=True,
            )
        )
    )
    assert out.updated and out.memories_credited == 2
    rec = calls["record"][-1]
    assert rec.fields["realized_outcome"].value.startswith("rollback took")
    assert rec.fields["success"].value is True and rec.fields["outcome"].value == "rollback"
    mem = calls["set"][-1]
    assert mem.value.endswith("Realized: rollback took 90s; no user impact (succeeded).")
    assert "decision:success" in mem.tags and "decision:outcome-known" in mem.tags
    assert mem.source_class is None  # the live row is asserted: nothing to carry
    run_call = calls["outcome_run"][0]
    assert run_call.outcome == "positive" and run_call.memory_keys == [
        "ci:flaky-runner",
        "runbook:rollback",
    ]
    assert run_call.run_id == "r1"


def _resting_one() -> Any:
    from server.knowledge.app.resting_documents import RestingDocuments
    from server.memory.api.models_decision import RestingDocumentOut

    doc = RestingDocumentOut(namespace="docs", source_uri="runbook.md", title="Rollback runbook")
    return RestingDocuments([doc], 1)


def test_record_answers_resting_documents_for_superseded_and_revised_keys(env, monkeypatch) -> None:
    from server.memory.app.decision_supersede import SupersedeResult

    ch, calls, h = env
    old = svc.decision_key("Deploy", "Hotfix forward on a bad image?")
    named: list[list[str]] = []

    async def supersede(input, *, new_key, new_row, follows):
        named.append(list(input.supersedes))
        assert new_row == {"memory_id": f"mem-{new_key}", "source_class": "asserted"}
        return SupersedeResult([old], [])

    monkeypatch.setattr(h, "supersede_keys", supersede)
    first = asyncio.run(h.handle_decision_record(record_input()))
    assert calls["resting"] == [] and first.resting_documents == []
    ch.resting = _resting_one()
    out = asyncio.run(
        h.handle_decision_record(record_input(reasoning="The fix failed review.", supersedes=[old]))
    )
    # The key it superseded, then its own key, whose claims the second call revised.
    assert named == [[old]] and calls["resting"] == [[old, first.memory_key]]
    assert out.superseded_keys == [old] and out.resting_documents_total == 1
    assert [d.title for d in out.resting_documents] == ["Rollback runbook"]
    assert out.next.endswith(
        f"1 document rests on {old} and {first.memory_key}, which this call changed: "
        "Rollback runbook. Tell the user; update the ones you wrote with knowledge.upsert."
    )
    # The same text again, superseding nothing: no key changed, so no document is named.
    again = asyncio.run(h.handle_decision_record(record_input(reasoning="The fix failed review.")))
    assert calls["resting"] == [[old, first.memory_key]]
    assert again.resting_documents == [] and "rests on" not in again.next


@pytest.mark.parametrize("step", ["depends_on", "supersedes"])
def test_a_failure_after_a_revision_names_the_documents_resting_on_it(
    env, monkeypatch, step: str
) -> None:
    # The same call sent again finds the revised claims stored and names no document
    # resting on them, so the failure names them.
    from server.core.errors import LoomServerError
    from server.memory.app.decision_supersede import SupersedeResult

    ch, calls, h = env
    old = svc.decision_key("Deploy", "Hotfix forward on a bad image?")
    first = asyncio.run(h.handle_decision_record(record_input()))
    ch.resting = _resting_one()
    linked = h.link_structural

    async def unlinked(*_a: Any, **_k: Any) -> dict[str, BaseException]:
        return {"assumption/ledger": TimeoutError("ClickHouse did not answer")}

    async def unsuperseded(input, *, new_key, new_row, follows):
        raise TimeoutError("ClickHouse did not answer")

    if step == "depends_on":
        monkeypatch.setattr(h, "link_structural", unlinked)
    else:
        monkeypatch.setattr(h, "supersede_keys", unsuperseded)

    def failure(inp: Any) -> LoomServerError:
        with pytest.raises(LoomServerError) as failed:
            asyncio.run(h.handle_decision_record(inp))
        assert failed.value.status_code == 503
        return failed.value

    # The same claims: nothing is revised, so nothing is read or named.
    same = failure(record_input(supersedes=[old]))
    assert calls["resting"] == [] and "rests on" not in same.message
    assert same.extra.items() >= {"resting_documents": [], "resting_documents_total": 0}.items()
    revised = record_input(reasoning="The fix failed review.", supersedes=[old])
    failed = failure(revised)
    assert calls["resting"] == [[first.memory_key]]
    # The failure names each document as the answer does, its copied class included.
    assert failed.extra["resting_documents"] == [
        {
            "namespace": "docs",
            "source_uri": "runbook.md",
            "title": "Rollback runbook",
            "source_class": "",
        }
    ]
    assert failed.extra["resting_documents_total"] == 1
    assert failed.message.endswith(
        f". 1 document rests on {first.memory_key}, which this call changed: Rollback "
        "runbook. Tell the user; update the ones you wrote with knowledge.upsert."
    )

    # Sent again, the call names only what it changes now: the key it supersedes.
    async def superseded(input, *, new_key, new_row, follows):
        return SupersedeResult([old], [])

    monkeypatch.setattr(h, "link_structural", linked)
    monkeypatch.setattr(h, "supersede_keys", superseded)
    again = asyncio.run(h.handle_decision_record(revised))
    assert again.superseded_keys == [old] and calls["resting"][-1] == [old]


def test_outcome_answers_resting_documents_when_the_outcome_digest_moves(env) -> None:
    from server.memory.api.models_decision import DecisionOutcomeInput

    ch, calls, h = env
    d = asyncio.run(h.handle_decision_record(record_input()))
    ch.resting = _resting_one()

    def outcome() -> Any:
        return asyncio.run(
            h.handle_decision_outcome(
                DecisionOutcomeInput(
                    org="o",
                    namespace="n",
                    memory_key=d.memory_key,
                    realized_outcome="rollback took 90s",
                    success=True,
                )
            )
        )

    out = outcome()
    assert calls["resting"] == [[d.memory_key]]
    assert out.resting_documents_total == 1 and out.next.startswith(
        f"1 document rests on {d.memory_key}"
    )
    # The same outcome sent again changes nothing a document rests on.
    again = outcome()
    assert calls["resting"] == [[d.memory_key]]
    assert again.resting_documents == [] and again.next == ""


def test_a_failed_resting_read_lists_none_and_the_decision_stands(env, monkeypatch) -> None:
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app.decision_supersede import SupersedeResult
    from server.observability import degradations

    ch, calls, h = env
    old = svc.decision_key("Deploy", "Hotfix forward on a bad image?")

    async def supersede(input, *, new_key, new_row, follows):
        return SupersedeResult([old], [])

    async def unread(org, ns, keys, *, cap=20):
        raise TimeoutError("the link table did not answer")

    monkeypatch.setattr(h, "supersede_keys", supersede)
    monkeypatch.setattr(h, "resting_documents", unread)
    degradations.begin()
    out = asyncio.run(h.handle_decision_record(record_input(supersedes=[old])))
    assert out.superseded_keys == [old] and out.record_id
    assert out.resting_documents == [] and out.resting_documents_total == 0
    assert "rests on" not in out.next
    outcome = asyncio.run(
        h.handle_decision_outcome(
            DecisionOutcomeInput(
                org="o",
                namespace="n",
                memory_key=out.memory_key,
                realized_outcome="rollback took 90s",
                success=True,
            )
        )
    )
    assert outcome.updated and outcome.resting_documents == []
    assert outcome.resting_documents_total == 0 and outcome.next == ""
    assert degradations.current() == ["decision: resting_documents_unread (TimeoutError)"]


def test_the_writer_read_and_the_tombstone_are_sequential() -> None:
    # Pinned by text: a single-node engine treats the setting as a no-op, so no local
    # test can show a replica missing the delete's tombstone.
    from server.memory.store import records

    sequential = "SETTINGS select_sequential_consistency = 1"
    assert records._LIVE_WRITER_RECORD.rstrip().endswith(sequential)
    assert records._TOMBSTONE_KIND_RECORDS.rstrip().endswith(sequential)


def test_outcome_on_unknown_decision_is_not_found(env) -> None:
    from server.core.errors import NotFoundError
    from server.memory.api.models_decision import DecisionOutcomeInput

    _, _, h = env
    with pytest.raises(NotFoundError):
        asyncio.run(
            h.handle_decision_outcome(
                DecisionOutcomeInput(
                    org="o", namespace="n", memory_key="decision:nope", realized_outcome="x"
                )
            )
        )


def test_outcome_on_a_superseded_decision_is_not_found_and_writes_nothing(env) -> None:
    # A revise that kept another row leaves this one superseded with its record active.
    from server.core.errors import NotFoundError
    from server.memory.api.models_decision import DecisionOutcomeInput

    ch, calls, h = env
    d = asyncio.run(h.handle_decision_record(record_input()))
    ch.superseded.add(d.memory_key)
    sets, records = len(calls["set"]), len(calls["record"])
    with pytest.raises(NotFoundError):
        asyncio.run(
            h.handle_decision_outcome(
                DecisionOutcomeInput(
                    org="o", namespace="n", memory_key=d.memory_key, realized_outcome="x"
                )
            )
        )
    assert (len(calls["set"]), len(calls["record"])) == (sets, records)


@pytest.fixture
def maya_runs(monkeypatch):
    """A person's token, and the run people: `r-maya` is hers, `r-sam` a teammate's."""
    from server.memory.app import answer_provenance as ap
    from tests.unit.principals import acting_as, principal

    people = {"r-maya": "human:maya@example.com", "r-sam": "human:sam@example.com"}

    async def run_person(org, namespace, run_id):
        return people.get(run_id, "")

    monkeypatch.setattr(ap, "run_person", run_person)
    with acting_as(principal("writer", subject="Maya@example.com", service_account=False)):
        yield


@pytest.mark.usefixtures("maya_runs")
def test_an_in_session_decision_on_the_persons_own_run_records_whom_it_was_for(env) -> None:
    from server.memory.api.models_decision import DecisionPrecedentsInput

    ch, calls, h = env
    out = asyncio.run(
        h.handle_decision_record(
            record_input(run_id="r-maya", answered_via="in_session", decision_maker="claude")
        )
    )
    assert (out.answered_via, out.addressed_to, out.ignored_args) == (
        "in_session",
        "human:maya@example.com",
        [],
    )
    fields = calls["record"][-1].fields
    assert fields["answered_via"].value == "in_session"
    assert fields["addressed_to"].value == "human:maya@example.com"
    assert fields["question_id"].state == "absent"
    # The token's principal made it, not the name the body gave.
    assert fields["decision_maker"].value == "human:Maya@example.com"
    (row,) = asyncio.run(
        h.handle_decision_precedents(DecisionPrecedentsInput(org="o", namespace="n", query="q"))
    ).precedents
    assert (row.namespace, row.answered_via, row.addressed_to, row.question_id) == (
        "n",
        "in_session",
        "human:maya@example.com",
        "",
    )
    assert row.record_id == f"rec-{out.memory_key}"


@pytest.mark.usefixtures("maya_runs")
def test_an_outcome_keeps_the_provenance_the_record_stored(env) -> None:
    from server.memory.api.models_decision import DecisionOutcomeInput, DecisionPrecedentsInput

    ch, calls, h = env
    d = asyncio.run(
        h.handle_decision_record(
            record_input(run_id="r-maya", answered_via="in_session", decision_maker="claude")
        )
    )
    out = asyncio.run(
        h.handle_decision_outcome(
            DecisionOutcomeInput(
                org="o", namespace="n", memory_key=d.memory_key, realized_outcome="held"
            )
        )
    )
    assert out.updated
    fields = calls["record"][-1].fields
    assert fields["realized_outcome"].value == "held"
    assert fields["answered_via"].value == "in_session"
    assert fields["addressed_to"].value == "human:maya@example.com"
    assert fields["question_id"].state == "absent"
    assert fields["decision_maker"].value == "human:Maya@example.com"
    (row,) = asyncio.run(
        h.handle_decision_precedents(DecisionPrecedentsInput(org="o", namespace="n", query="q"))
    ).precedents
    assert (row.answered_via, row.addressed_to, row.realized_outcome) == (
        "in_session",
        "human:maya@example.com",
        "held",
    )


@pytest.mark.usefixtures("maya_runs")
def test_an_in_session_decision_on_a_teammates_run_is_a_plain_decision(env) -> None:
    ch, calls, h = env
    out = asyncio.run(
        h.handle_decision_record(
            record_input(run_id="r-sam", answered_via="in_session", decision_maker="claude")
        )
    )
    assert (out.answered_via, out.addressed_to, out.ignored_args) == ("", "", ["answered_via"])
    fields = calls["record"][-1].fields
    assert all(fields[f].state == "absent" for f in ("answered_via", "addressed_to"))
    assert fields["decision_maker"].value == "claude"


def test_a_handler_that_proved_the_answer_passes_its_provenance(env) -> None:
    from server.memory.domain.decision_provenance import DecisionProvenance

    ch, calls, h = env
    proved = DecisionProvenance("dashboard", "human:maya@example.com", "q-1", "human:sam")
    out = asyncio.run(h.handle_decision_record(record_input(), provenance=proved))
    assert (out.answered_via, out.addressed_to, out.ignored_args) == (
        "dashboard",
        "human:maya@example.com",
        [],
    )
    fields = calls["record"][-1].fields
    assert fields["question_id"].value == "q-1" and fields["decision_maker"].value == "human:sam"


def test_a_stored_provenance_this_build_does_not_know_reads_empty(env) -> None:
    from server.memory.api.models_decision import DecisionPrecedentsInput

    ch, calls, h = env
    out = asyncio.run(h.handle_decision_record(record_input()))
    ch.records[out.memory_key]["answered_via"] = "telepathy"
    (row,) = asyncio.run(
        h.handle_decision_precedents(DecisionPrecedentsInput(org="o", namespace="n", query="q"))
    ).precedents
    assert row.answered_via == ""


def test_ops_registered_and_search_accepts_decision_type() -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.operations.toolsets import _MCP_HIDDEN_OPS

    for name in ("decision.record", "decision.precedents", "decision.outcome"):
        assert name in OPERATIONS_BY_NAME and name not in _MCP_HIDDEN_OPS
    assert OPERATIONS_BY_NAME["decision.record"].required_role == Role.WRITER
    assert (
        MemorySearchInput(org="o", namespace="n", query="q", memory_type="decision").memory_type
        == "decision"
    )


def test_record_checks_its_depends_on_edges_as_relation_pairs(env, monkeypatch) -> None:
    import server.memory.app.ops as mops
    from server.memory.app import upstream_settle

    _, _, h = env
    seen: list[tuple[list[tuple[str, str]], str]] = []

    async def check_edges(org, writer, wanted, statement, *, op):
        seen.append((list(wanted), op))
        return upstream_settle.DependsOnCheck()

    async def linked(*rows):
        return None

    monkeypatch.setattr(upstream_settle, "check_edges", check_edges)
    monkeypatch.setattr(mops, "link_edge", linked)
    asyncio.run(h.handle_decision_record(record_input(depends_on=["fact:a", "fact:b"])))
    assert seen == [([("fact:a", "depends_on"), ("fact:b", "depends_on")], "decision.record")]


def test_a_decisions_edges_carry_no_text_of_the_decision(env, monkeypatch) -> None:
    """Every edge `decision.record` writes, `depends_on` out of the decision and `caused` or
    `influenced` into it, carries the op alone as its evidence and no explanation. Fails
    when an edge quotes the decision's scenario or outcome: an edge names no class, so the
    provenance of the memory at its other end would serve a copied decision's words
    unfenced."""
    import server.memory.app.ops as mops
    from server.memory.app import upstream_settle

    _, calls, h = env
    written: list[dict] = []

    async def check_edges(*_a, **_k):
        return upstream_settle.DependsOnCheck()

    async def linked(*rows):
        written.extend(rows)

    monkeypatch.setattr(upstream_settle, "check_edges", check_edges)
    monkeypatch.setattr(mops, "link_edge", linked)
    asked = record_input(depends_on=["fact:a"])
    asyncio.run(h.handle_decision_record(asked))
    edges = [(r["relation"], r["explanation"], list(r["evidence"])) for r in written]
    edges += [(ln.relation, ln.explanation, list(ln.evidence)) for ln in calls["link"]]
    assert edges == [
        ("depends_on", "", ["decision.record"]),
        ("caused", "", ["decision.record"]),
        ("influenced", "", ["decision.record"]),
    ]


def test_a_failed_depends_on_edge_answers_the_decisions_refusal(env, monkeypatch) -> None:
    import server.memory.app.ops as mops
    from server.core.errors import DependsOnNotLinkedError
    from server.memory.app import upstream_settle

    _, _, h = env

    async def check_edges(*_a, **_k):
        return upstream_settle.DependsOnCheck()

    async def refused(*rows):
        raise TimeoutError("ClickHouse did not answer")

    monkeypatch.setattr(upstream_settle, "check_edges", check_edges)
    monkeypatch.setattr(mops, "link_edge", refused)
    with pytest.raises(DependsOnNotLinkedError) as e:
        asyncio.run(h.handle_decision_record(record_input(depends_on=["fact:a"])))
    assert e.value.status_code == 503
    assert (
        e.value.message.startswith("decision ") and "call decision.record again" in e.value.message
    )
    assert e.value.extra["depends_on_failed"] == ["fact:a"]


def test_a_failing_closing_check_still_records_the_decision(env, monkeypatch) -> None:
    _, calls, h = env

    async def _fails(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("timeout")

    monkeypatch.setattr(h, "tombstone_kind_records", _fails)
    out = asyncio.run(h.handle_decision_record(record_input()))
    assert out.record_id == "rec-1" and len(calls["record"]) == 1 and len(calls["set"]) == 1


def test_decision_ops_do_not_honour_a_read_scope() -> None:
    # decision.outcome reads the writer's identity across every user of the key, which a
    # user- or session-scoped token must not see; the transport gate refuses a token bound
    # below the namespace for every op that does not honour a read scope.
    from server.identity.domain.read_scope import honours_read_scope

    for name in (
        "decision.record",
        "decision.precedents",
        "decision.outcome",
        "decision.pr_block",
    ):
        assert not honours_read_scope(name), name


def test_record_status_values_match_the_table_enum() -> None:
    from typing import get_args

    from server.memory.api.models_records import MemoryRecordRow

    enum = re.search(r"`status` Enum8\(([^)]*)\)", ddl("memory_records"))
    assert enum is not None
    in_table = re.findall(r"'(\w+)' = \d+", enum.group(1))
    in_model = get_args(MemoryRecordRow.model_fields["status"].annotation)
    assert tuple(in_table) == in_model == ("active", "superseded", "rejected", "tombstoned")


def test_record_passes_files_source_and_class_to_the_memory_row(env) -> None:
    from server.memory.api.models_decision import DecisionOutcomeInput

    ch, calls, h = env
    files = ["src/Processors/Transforms/ExternalDistinctTransform.h"]
    source = "knowledge:code-repo/docs/spilling.md#Spilling DISTINCT"
    d = asyncio.run(
        h.handle_decision_record(
            record_input(
                files=files,
                source_resource_id=source,
                source_class="derived",
                tags=["team:db", "decision:area:db", "decision:category:legacy"],
            )
        )
    )
    mem = calls["set"][0]
    assert "team:db" in mem.tags
    assert mem.files == files
    assert mem.source_resource_id == source
    assert mem.source_class == "derived"
    # The decision's typed record stores the class its row does.
    assert calls["record"][0].source_class == "derived"
    # An outcome rewrites the memory row; it keeps the files, even when the realized
    # outcome names another one, the citation and the declared class.
    asyncio.run(
        h.handle_decision_outcome(
            DecisionOutcomeInput(
                org="o",
                namespace="n",
                memory_key=d.memory_key,
                realized_outcome="the fix landed in src/Interpreters/Aggregator.cpp",
            )
        )
    )
    after = calls["set"][-1]
    assert after.files == files
    assert after.source_resource_id == source and after.source_class == "derived"
    assert calls["record"][-1].source_class == "derived"
    # The caller's tags stay beside the rebuilt `decision` ones, each once, including a
    # caller tag that happens to start with `decision:`.
    assert {"team:db", "decision:area:db", "decision:outcome-known"} <= set(after.tags)
    assert "decision:category:legacy" in after.tags
    assert after.tags.count("decision") == 1


@pytest.mark.parametrize(
    ("stored", "written"),
    [
        ("", "imported"),
        ("mirrored", "imported"),
        ("imported", "imported"),
        ("external", "external"),
        ("derived", "derived"),
        ("asserted", None),
        ("extracted", None),
        ("observed", None),
    ],
    ids=[
        "unclassed",
        "unknown",
        "imported",
        "external",
        "derived",
        "asserted",
        "extracted",
        "observed",
    ],
)
def test_a_rewrite_stores_the_class_its_row_is_read_by(
    monkeypatch: pytest.MonkeyPatch, stored: str, written: str | None
) -> None:
    """Fails when a rewrite over a row that stores no class, or one Loom does not know,
    declares none: the version keeps the row's text, which is read as copied, and would be
    stored as its writer's own statement. A row written in Loom declares none."""
    from server.memory.app import decision

    sent: dict[str, Any] = {}

    async def write(**fields: Any) -> str:
        sent.update(fields)
        return "written"

    monkeypatch.setattr(decision, "_write_decision", write)
    row = SimpleNamespace(
        org="o",
        namespace="n",
        memory_key="decision:deploy:x",
        valid_at=None,
        files=[],
        source_class=stored,
        source_resource_id="",
        pinned=False,
        entities=[],
    )
    writer = SimpleNamespace(agent="a", user_id="-", session_id="-", record_json="{}")
    payload = {"scenario": "Roll back or hotfix?", "outcome": "rollback"}
    asyncio.run(decision.rewrite_decision(row, writer, payload, tags=[], if_match_sha256="h"))
    assert sent["source_class"] == written


def test_record_input_refuses_a_class_the_body_may_not_declare() -> None:
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        record_input(source_class="asserted")


def test_outcome_reads_and_rewrites_the_row_of_the_recording_identity(env) -> None:
    from server.memory.api.models_decision import DecisionOutcomeInput

    _, calls, h = env
    d = asyncio.run(
        h.handle_decision_record(
            record_input(user_id="u7", session_id="s9", source_resource_id="doc:1")
        )
    )
    asyncio.run(
        h.handle_decision_outcome(
            DecisionOutcomeInput(
                org="o", namespace="n", memory_key=d.memory_key, realized_outcome="done"
            )
        )
    )
    after = calls["set"][-1]
    assert (after.agent, after.user_id, after.session_id) == ("claude", "u7", "s9")
    assert after.source_resource_id == "doc:1"


def test_files_are_detected_from_the_decisions_fields(env) -> None:
    _, calls, h = env
    path = "src/Interpreters/GraceHashJoin.cpp"
    # The statement holds the whole reasoning, path included; the row's files name it.
    asyncio.run(h.handle_decision_record(record_input(reasoning="x " * 200 + f"see {path}")))
    assert path in calls["set"][-1].value
    assert calls["set"][-1].files == [path]
    # A name the detector does not take (`.mdx`) names no file.
    asyncio.run(
        h.handle_decision_record(record_input(scenario="fourth", reasoning="docs/guide.mdx"))
    )
    written = calls["set"][-1]
    assert written.files is None and detect_value_files(written.value) == []
    # Text naming no file passes None, so a re-record keeps the row's files.
    asyncio.run(h.handle_decision_record(record_input(scenario="third")))
    assert calls["set"][-1].files is None


def _commit_verdict(first: str, second: str, *, policy: str = "", pinned: bool = False) -> str:
    """The conflict check's verdict on the decision `second` against `first` as its
    closest possible peer (identical embedding), with no run: the case in which a
    free-text fact with the same words merges."""
    from server.memory.app.conflicts import DEFAULT_CONFLICT_POLICY, check_on_commit

    peer = {
        "memory_id": "m1",
        "memory_key": "decision:first",
        "dist": 0.0,
        "scope_tags": [],
        "pinned": pinned,
        "value": first,
        "agent": "claude",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
    }
    out = asyncio.run(
        check_on_commit(
            write_scope=EVERYWHERE_KEY,
            new_user_id="-",
            org="o",
            namespace="n",
            agent="claude",
            memory_type="decision",
            memory_key="decision:second",
            new_value=second,
            new_embedding=[1.0],
            candidate_rows=[peer],
            resolved_threshold=0.8,
            resolved_duplicate_threshold=0.9,
            resolved_policy=policy or DEFAULT_CONFLICT_POLICY,
            allowlisted_keys={},
        )
    )
    return out.verdict


def _statement(category: str, scenario: str) -> str:
    return stmt.memory_value(
        {
            "category": category,
            "scenario": scenario,
            "outcome": "roll back",
            "reasoning": "it takes two minutes",
            "alternatives": ["wait"],
        }
    )


def test_decisions_under_other_keys_only_ever_conflict() -> None:
    # Two scenarios alike in every character the embedding's excerpt reads.
    head = "how the nightly compaction schedules its merges " * 30
    pairs = [
        (("ci", "a bad image"), ("db", "a bad image")),
        (("deploy", "a bad image"), ("deploys", "a bad image")),
        (("deploy", "a bad image"), ("deploy", "the bad image")),
        (("deploy", "a bad image"), ("deploy", "a bad image in production")),
        (("deploy", f"{head} on monday"), ("deploy", f"{head} on friday")),
        (("c" * 119 + "1", "a bad image"), ("c" * 119 + "2", "a bad image")),
    ]
    for first, second in pairs:
        verdict = _commit_verdict(_statement(*first), _statement(*second))
        assert verdict == "conflict", (first, second, verdict)
    # newest_wins refines a templated substitution of a free-text fact; never a decision.
    deploy, storage = _statement("deploy", "a bad image"), _statement("storage", "a bad image")
    assert _commit_verdict(deploy, storage, policy="newest_wins") == "conflict"
    # A pinned decision under another key does not refuse this one.
    assert _commit_verdict(deploy, storage, pinned=True) == "conflict"


def test_outcome_keeps_an_empty_files_list_from_the_live_row(env, monkeypatch) -> None:
    from server.memory.api.models_decision import DecisionOutcomeInput

    _, calls, h = env
    d = asyncio.run(h.handle_decision_record(record_input(files=[])))

    async def row_without_files(identity, memory_key, **kw):
        return SimpleNamespace(
            org=identity.org,
            namespace=identity.namespace,
            memory_key=memory_key,
            value="",
            status="active",
            pinned=False,
            files=[],
            source_class="asserted",
            source_resource_id="",
            tags=[],
            valid_at=None,
            entities=[],
        )

    monkeypatch.setattr(h, "get_by_key", row_without_files)
    asyncio.run(
        h.handle_decision_outcome(
            DecisionOutcomeInput(
                org="o",
                namespace="n",
                memory_key=d.memory_key,
                realized_outcome="the fix landed in src/Interpreters/Aggregator.cpp",
            )
        )
    )
    # [] is sent as the caller's list, so the realized text's path is not detected.
    assert calls["set"][-1].files == []


def test_a_foreign_pinned_decision_leaves_a_clear_write_marked_for_review(monkeypatch) -> None:
    """A pinned decision outside the writer's scope (the write names `u1`), with a peer
    below the conflict threshold: the write is clear, and the peer still asks the resolver
    to look."""
    from server.memory.app.conflicts import DEFAULT_CONFLICT_POLICY, check_on_commit

    row = {"agent": "claude", "session_id": "-", "run_id": "-"}
    pinned_elsewhere = {
        **row,
        "memory_id": "m1",
        "memory_key": "decision:first",
        "dist": 0.0,
        "scope_tags": [],
        "pinned": True,
        "value": _statement("deploy", "a bad image"),
        "user_id": "someone-else",
    }
    below_threshold = {
        **row,
        "memory_id": "m2",
        "memory_key": "decision:third",
        "dist": 0.5,
        "scope_tags": [],
        "pinned": False,
        "value": _statement("ci", "a flaky runner"),
        "user_id": "u1",
    }
    out = asyncio.run(
        check_on_commit(
            write_scope=EVERYWHERE_KEY,
            new_user_id="u1",  # with no token bound, the write's user narrows the read
            org="o",
            namespace="n",
            agent="claude",
            memory_type="decision",
            memory_key="decision:second",
            new_value=_statement("storage", "a bad image"),
            new_embedding=[1.0],
            candidate_rows=[pinned_elsewhere, below_threshold],
            resolved_threshold=0.8,
            resolved_duplicate_threshold=0.9,
            resolved_policy=DEFAULT_CONFLICT_POLICY,
            allowlisted_keys={},
        )
    )
    assert (out.verdict, out.peers, out.review) == ("clear", [], True)


def test_a_pinned_decision_peer_is_marked_conflicted_and_stays_pinned(monkeypatch) -> None:
    """A close pinned decision under another key does not refuse the write; the marking
    step flags it `conflicted` beside the new row and keeps its pin."""
    from datetime import datetime

    import server.memory.store as memory_repo
    from server.memory.app import conflicts
    from server.memory.store import MemoryRow, lifecycle

    def row(memory_id: str, key: str, pinned: bool) -> MemoryRow:
        return MemoryRow(
            memory_id=memory_id,
            org="o",
            namespace="n",
            agent="claude",
            user_id="-",
            session_id="-",
            memory_key=key,
            memory_type="decision",
            value=_statement("deploy", key),
            confidence=1.0,
            version=1,
            pinned=pinned,
            created_at=datetime(2026, 1, 1),
            expires_at=None,
            entities=[],
            status="active",
            conflict_with=[],
        )

    rows = {"new": row("new", "decision:new", False), "pin": row("pin", "decision:pin", True)}
    written: list[dict[str, Any]] = []

    async def get_by_id(memory_id, **kw):
        return rows.get(memory_id)

    async def insert(versions, ch=None, **callbacks):
        written.extend(versions)
        if on_inserted := callbacks.get("on_inserted"):
            on_inserted()

    async def mirror(versions, ch=None, **_):
        return None

    monkeypatch.setattr(memory_repo, "heads_by_ids", heads_from(get_by_id))
    monkeypatch.setattr(lifecycle, "heads_by_ids_for_write", heads_from(get_by_id))
    monkeypatch.setattr(lifecycle, "insert_memory_versions", insert)
    monkeypatch.setattr(lifecycle, "mirror_status_to_embeddings", mirror)
    monkeypatch.setattr(lifecycle, "_default_client", lambda: object())
    out = asyncio.run(
        conflicts.mark_peers_conflicted(
            org="o", namespace="n", new_memory_id="new", peer_ids=["pin"]
        )
    )
    assert out == "conflict"
    by_id = {str(r["memory_id"]): r for r in written}
    assert by_id["pin"]["status"] == "conflicted" and by_id["pin"]["pinned"] == 1
    assert by_id["pin"]["conflict_with"] == ["new"] and by_id["new"]["conflict_with"] == ["pin"]


def test_decision_outcome_does_not_honour_read_scope() -> None:
    """A token bound to one user or session is refused every `decision.*` op at the
    transport."""
    from server.identity.domain.read_scope import honours_read_scope

    assert not honours_read_scope("decision.outcome")


def test_a_secret_in_a_long_reasoning_makes_the_row_high(env) -> None:
    """The sensitivity is read from every field, so a credential keeps the row out of the
    embeddings and the pre-edit block."""
    _, calls, h = env
    token = "ghp_" + "Ab1" * 12
    reasoning = "the runner needs a token " * 20 + token
    asyncio.run(h.handle_decision_record(record_input(reasoning=reasoning)))
    assert calls["set"][-1].sensitivity == "high"


def test_the_miners_entities_go_on_the_row_unless_it_is_high(env) -> None:
    """Fails when the entities an in-process miner passes are not on the row memory.set
    writes, when a 'high' row takes them (the entity extractor mines no 'high' text), or
    when a record without them sends any (memory.set then keeps the head's)."""
    _, calls, h = env
    asyncio.run(h.handle_decision_record(record_input(), entities=["ben", "friday"]))
    assert calls["set"][-1].entities == ["ben", "friday"]
    asyncio.run(h.handle_decision_record(record_input()))
    assert calls["set"][-1].entities == []
    secret = "the runner needs a token " * 20 + "ghp_" + "Ab1" * 12
    asyncio.run(h.handle_decision_record(record_input(reasoning=secret), entities=["ben"]))
    assert (calls["set"][-1].sensitivity, calls["set"][-1].entities) == ("high", [])


def test_an_outcome_keeps_the_names_only_a_quote_writes(env) -> None:
    """Fails when decision.outcome drops a name the decision's text never wrote, such as a
    speaker's, which only a quote writes: its new text would store none, and the entity
    extractor would tag the row from the statement alone."""
    from server.memory.api.models_decision import DecisionOutcomeInput

    _, calls, h = env
    d = asyncio.run(h.handle_decision_record(record_input(), entities=["ana ruiz", "rollback"]))
    outcome = DecisionOutcomeInput(
        org="o", namespace="n", memory_key=d.memory_key, realized_outcome="rolled back in 90s"
    )
    asyncio.run(h.handle_decision_outcome(outcome))
    assert calls["set"][-1].value.endswith("Realized: rolled back in 90s.")
    assert calls["set"][-1].entities == ["ana ruiz", "rollback"]


def test_a_rewrite_keeps_the_names_but_those_it_takes_out_of_the_text() -> None:
    """Fails when a name the rewritten text no longer writes stays, when a sentinel is kept
    as a name, or when a name only an unchanged quote writes, one the new text still
    writes (as a plural) or one neither text writes is dropped."""
    stored = ["ana ruiz", "acme", "export", "postgresql", "_none_"]
    before = ["ship the export on Friday", "Acme signed off"]
    after = ["ship the exports on Friday", "shipped a day late"]
    assert svc.kept_names(stored, before, after) == ["ana ruiz", "export", "postgresql"]


def test_a_blacklisted_phrase_in_a_long_reasoning_refuses_the_whole_decision(env) -> None:
    from fastapi import HTTPException

    ch, calls, h = env
    ch.blocked = ["do-not-store-this-phrase"]
    reasoning = "the mirror was slow " * 30 + "so use do-not-store-this-phrase"
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.handle_decision_record(record_input(reasoning=reasoning)))
    assert e.value.detail["code"] == "BLACKLISTED"
    assert calls["record"] == [] and calls["set"] == []


def test_a_non_ascii_blacklisted_phrase_refuses_the_decision(env) -> None:
    from fastapi import HTTPException

    ch, calls, h = env
    ch.blocked = ["배포 금지"]
    reasoning = "the mirror was slow " * 30 + "배포 금지"
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.handle_decision_record(record_input(reasoning=reasoning)))
    assert e.value.detail["code"] == "BLACKLISTED"
    assert calls["record"] == [] and calls["set"] == []


def test_alternatives_that_read_as_a_phone_number_together_stay_unlabelled(env) -> None:
    """Each field is read on its own, so `256`, `512` and `1024` in three alternatives do
    not read as one phone number."""
    _, calls, h = env
    asyncio.run(h.handle_decision_record(record_input(alternatives=["256", "512", "1024"])))
    assert calls["set"][-1].sensitivity == ""
    # memory.set reads the statement too; it labels nothing either.
    assert detect_sensitivity(calls["set"][-1].value) == ""


def test_the_decision_maker_is_checked_too(env) -> None:
    from fastapi import HTTPException

    ch, calls, h = env
    asyncio.run(h.handle_decision_record(record_input(decision_maker="ana@example.com")))
    # The row never holds the decision maker, so it does not label the row.
    assert calls["set"][-1].sensitivity == ""
    ch.blocked = ["do-not-store-this-phrase"]
    calls["record"].clear()
    calls["set"].clear()
    with pytest.raises(HTTPException) as e:
        asyncio.run(
            h.handle_decision_record(record_input(decision_maker="do-not-store-this-phrase"))
        )
    assert e.value.detail["code"] == "BLACKLISTED"
    assert calls["record"] == [] and calls["set"] == []


def test_the_owner_is_checked_too(env, monkeypatch) -> None:
    from fastapi import HTTPException

    ch, calls, h = env
    _marks(monkeypatch, h)
    ch.blocked = ["do-not-store-this-phrase"]
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.handle_decision_record(record_input(owner="do-not-store-this-phrase")))
    assert e.value.detail["code"] == "BLACKLISTED"
    assert calls["record"] == [] and calls["set"] == []


def test_an_outcome_works_the_server_labels_out_again(monkeypatch, env) -> None:
    """The live row's `attribute:` labels are rebuilt from the text, not carried: one the
    text still supports comes back once, one it does not is dropped."""
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_attribute_tagging", True)
    _, calls, h = env
    d = asyncio.run(h.handle_decision_record(record_input(reasoning="she is pregnant")))
    labels = [t for t in calls["set"][-1].tags if t.startswith("attribute:")]
    assert labels
    calls["set"][-1].tags.append("attribute:stale")
    asyncio.run(
        h.handle_decision_outcome(
            DecisionOutcomeInput(
                org="o", namespace="n", memory_key=d.memory_key, realized_outcome="ok"
            )
        )
    )
    after = calls["set"][-1].tags
    assert [t for t in after if t.startswith("attribute:")] == labels


def test_a_decision_recorded_again_word_for_word_writes_the_same_statement(env) -> None:
    """The statement carries neither `made_at` nor `run_id`, so memory.set takes the second
    write as a restatement."""
    _, calls, h = env
    asyncio.run(h.handle_decision_record(record_input()))
    asyncio.run(h.handle_decision_record(record_input(run_id="r2")))
    first, second = calls["set"][-2:]
    assert first.value == second.value


def test_an_attribute_in_a_long_reasoning_is_labelled(monkeypatch, env) -> None:
    from server.memory.domain.sensitivity import ATTRIBUTE_TAG_PREFIX, attribute_classes
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_attribute_tagging", True)
    _, calls, h = env
    term = "she is pregnant"
    assert attribute_classes(term), "the fixture term must label an attribute"
    reasoning = "the rota changes next month " * 15 + term
    asyncio.run(h.handle_decision_record(record_input(reasoning=reasoning)))
    assert any(t.startswith(ATTRIBUTE_TAG_PREFIX) for t in calls["set"][-1].tags)


def test_a_blacklisted_realized_outcome_refuses_the_outcome(env) -> None:
    from fastapi import HTTPException

    from server.memory.api.models_decision import DecisionOutcomeInput

    ch, calls, h = env
    d = asyncio.run(h.handle_decision_record(record_input()))
    ch.blocked = ["do-not-store-this-phrase"]
    written = (len(calls["record"]), len(calls["set"]))
    with pytest.raises(HTTPException) as e:
        asyncio.run(
            h.handle_decision_outcome(
                DecisionOutcomeInput(
                    org="o",
                    namespace="n",
                    memory_key=d.memory_key,
                    realized_outcome="rolled back to do-not-store-this-phrase",
                )
            )
        )
    assert e.value.detail["code"] == "BLACKLISTED"
    assert (len(calls["record"]), len(calls["set"])) == written


def test_an_attribute_anywhere_in_a_long_decision_is_labelled(monkeypatch, env) -> None:
    from server.memory.domain.sensitivity import ATTRIBUTE_TAG_PREFIX
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_attribute_tagging", True)
    _, calls, h = env
    term = "she is pregnant"
    long = {"scenario": "s " * 1000, "outcome": "o " * 500}
    asyncio.run(h.handle_decision_record(record_input(**long, reasoning="r " * 550 + term)))
    assert any(t.startswith(ATTRIBUTE_TAG_PREFIX) for t in calls["set"][-1].tags)
    asyncio.run(
        h.handle_decision_record(record_input(scenario="another", alternatives=["wait", term]))
    )
    assert any(t.startswith(ATTRIBUTE_TAG_PREFIX) for t in calls["set"][-1].tags)


def test_a_refused_decision_is_counted_as_blacklisted(monkeypatch, env) -> None:
    from fastapi import HTTPException

    ch, _, h = env
    counted: list[str] = []
    monkeypatch.setattr(kind_records, "count_write", counted.append)
    ch.blocked = ["do-not-store-this-phrase"]
    with pytest.raises(HTTPException):
        asyncio.run(h.handle_decision_record(record_input(reasoning="do-not-store-this-phrase")))
    assert counted == ["blacklisted"]


def test_decision_attribute_labels_are_counted(monkeypatch, env) -> None:
    import server.observability.metrics as metrics
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_attribute_tagging", True)
    counted: list[str] = []
    monkeypatch.setattr(
        metrics,
        "record_attribute_tagged",
        lambda *, attribute: counted.append(attribute),
    )
    _, _, h = env
    asyncio.run(h.handle_decision_record(record_input(reasoning="she is pregnant")))
    assert counted

    # A row memory.set refuses was never labelled, so nothing is counted for it.
    from fastapi import HTTPException

    import server.memory.app.write as write_mod

    async def refused(inp):
        raise HTTPException(status_code=409, detail={"code": "LOCKED"})

    counted.clear()
    monkeypatch.setattr(write_mod, "handle_memory_set", refused)
    with pytest.raises(HTTPException):
        asyncio.run(h.handle_decision_record(record_input(reasoning="she is pregnant")))
    assert counted == []


def test_a_failed_blacklist_read_is_counted_as_an_error(monkeypatch, env) -> None:
    import server.memory.app.blacklist_guard as blacklist

    _, calls, h = env
    counted: list[str] = []
    monkeypatch.setattr(kind_records, "count_write", counted.append)

    async def unreadable(*, org, namespace, value, policy=None):
        raise RuntimeError("ClickHouse is down")

    monkeypatch.setattr(blacklist, "find_match", unreadable)
    with pytest.raises(RuntimeError):
        asyncio.run(h.handle_decision_record(record_input()))
    assert counted == ["error"] and calls["record"] == []


@pytest.mark.parametrize("postgres", [True, False])
def test_the_whole_decision_check_runs_at_the_policy_captured_under_postgres(
    monkeypatch, env, postgres
) -> None:
    """The check over every field runs at the policy captured before it, as memory.set's
    does: under Postgres its generations, so it reads no watermark; under ClickHouse-only
    the empty policy `capture_policy` returns, which keeps the timed watermark check."""
    import server.memory.app.blacklist_guard as blacklist

    _, _, h = env
    generations = {("o", "n"): 7}
    checked: list[Any] = []

    async def capture(org):
        return generations

    async def find_match(*, org, namespace, value, policy=None):
        checked.append(policy)
        return None

    if postgres:
        monkeypatch.setattr(blacklist, "capture_policy", capture)
    monkeypatch.setattr(blacklist, "find_match", find_match)
    asyncio.run(h.handle_decision_record(record_input()))
    assert checked == [generations if postgres else {}]


def test_files_come_from_the_stored_alternatives_only() -> None:
    """A path past the cut is never stored, so the blacklist never read it: no file."""
    path = "src/Interpreters/GraceHashJoin.cpp"
    near = "y " * 100 + path
    far = "y " * svc.ALTERNATIVE_CHARS + path
    stored = {"alternatives": svc.clean_alternatives([near, far])}
    assert svc.decision_files(stored) == [path]
    stored = {"alternatives": svc.clean_alternatives([far])}
    assert svc.decision_files(stored) is None


def test_a_decision_stays_proposed_until_its_outcome_or_a_decided_record(env) -> None:
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.domain.decision_schema import PROPOSED_TAG

    ch, calls, h = env
    d = asyncio.run(h.handle_decision_record(record_input(stage="proposed")))
    mem = calls["set"][-1]
    assert PROPOSED_TAG in mem.tags
    assert mem.value.startswith("Roll back or hotfix the 26.5 image? Proposed rollback because")
    # The stage is the row's, not the record's: the schema is unchanged.
    assert "stage" not in calls["record"][-1].fields
    # An outcome records that the decision was acted on: it drops the stage.
    asyncio.run(
        h.handle_decision_outcome(
            DecisionOutcomeInput(
                org="o", namespace="n", memory_key=d.memory_key, realized_outcome="rolled back"
            )
        )
    )
    mem = calls["set"][-1]
    assert PROPOSED_TAG not in mem.tags and " Decided rollback because" in mem.value
    # Recorded again as proposed, then as decided: tag and wording follow the stage; a
    # caller's tag never stands in.
    asyncio.run(h.handle_decision_record(record_input(stage="proposed")))
    assert PROPOSED_TAG in calls["set"][-1].tags
    asyncio.run(h.handle_decision_record(record_input(tags=[PROPOSED_TAG, " Decision:Proposed"])))
    mem = calls["set"][-1]
    assert PROPOSED_TAG not in mem.tags and " Decided rollback because" in mem.value
    assert not any(t.strip().lower() == PROPOSED_TAG for t in mem.tags)


def test_precedents_and_the_seed_decision_say_which_decisions_are_proposed(env) -> None:
    from server.memory.api.models_decision import DecisionPrecedentsInput

    ch, calls, h = env
    made = asyncio.run(h.handle_decision_record(record_input()))
    plan = asyncio.run(
        h.handle_decision_record(
            record_input(scenario="Spill the join?", stage="proposed", caused_by=[made.memory_key])
        )
    )
    out = asyncio.run(
        h.handle_decision_precedents(DecisionPrecedentsInput(org="o", namespace="n", query="x"))
    )
    stages = {p.memory_key: p.stage for p in out.precedents}
    assert stages == {made.memory_key: "decided", plan.memory_key: "proposed"}
    for key, stage in ((plan.memory_key, "proposed"), (made.memory_key, "decided")):
        seed = asyncio.run(h.seed_decision("o", "n", key))
        assert seed is not None and seed.stage == stage
    # A row still tagged proposed (an older server's outcome left the tag) whose outcome is
    # recorded reads as decided: it was acted on.
    ch.records[plan.memory_key]["realized_outcome"] = "shipped"
    out = asyncio.run(
        h.handle_decision_precedents(DecisionPrecedentsInput(org="o", namespace="n", query="x"))
    )
    assert plan.memory_key in ch.proposed
    assert {p.memory_key: p.stage for p in out.precedents}[plan.memory_key] == "decided"


# ------------------------------------------------------------------ trust fields


def test_a_precedent_names_its_row_and_where_it_came_from(env) -> None:
    from server.core.hashing import served_content_sha256
    from server.memory.api.models_decision import DecisionPrecedentsInput

    ch, calls, h = env
    d = asyncio.run(h.handle_decision_record(record_input()))
    (p,) = asyncio.run(
        h.handle_decision_precedents(DecisionPrecedentsInput(org="o", namespace="n", query="q"))
    ).precedents
    assert (p.memory_id, p.namespace, p.version) == (f"id-{d.memory_key}", "n", 1)
    assert p.content_sha256 == served_content_sha256(calls["set"][-1].value)
    assert (p.origin, p.check_flags, p.quote) == ("recorded", [], None)
    dumped = p.model_dump(mode="json")
    assert {"origin", "check_flags", "quote", "memory_id", "content_sha256"} <= set(dumped)


def test_precedents_read_trust_for_the_served_rows_alone(env, monkeypatch) -> None:
    """The trust read, with its links, is made for the `top_k` precedents served; a record
    whose writer's row is gone gives its place to the next."""
    from server.memory.api.models_decision import DecisionPrecedentsInput
    from server.memory.app import decision_trust

    ch, _calls, h = env
    keys = [
        asyncio.run(h.handle_decision_record(record_input(scenario=s))).memory_key
        for s in ("Roll back the image?", "Pin the runner image?", "Spill the join?")
    ]
    ch.deleted.add(keys[0])
    read: list[list[str]] = []
    real = decision_trust.trust_fields

    async def counted(org: str, rows: list[Any], **kw: Any) -> Any:
        read.append([r.memory_key for r in rows])
        return await real(org, rows, **kw)

    monkeypatch.setattr(decision_trust, "trust_fields", counted)
    out = asyncio.run(
        h.handle_decision_precedents(
            DecisionPrecedentsInput(org="o", namespace="n", query="q", top_k=1)
        )
    )
    assert [p.memory_key for p in out.precedents] == [keys[1]]
    assert out.precedents[0].memory_id == f"id-{keys[1]}"
    assert read == [[keys[1]]]


def test_a_seed_decision_whose_writer_row_is_gone_names_no_row(env) -> None:
    ch, _calls, h = env
    seed = asyncio.run(h.handle_decision_record(record_input()))
    other = asyncio.run(
        h.handle_decision_record(record_input(scenario="Pin or float the runner image?"))
    )
    ch.deleted.add(other.memory_key)
    live = asyncio.run(h.seed_decision("o", "n", seed.memory_key))
    assert live is not None and live.memory_id == f"id-{seed.memory_key}"
    gone = asyncio.run(h.seed_decision("o", "n", other.memory_key))
    assert gone is not None and (gone.memory_id, gone.origin) == ("", "recorded")


def test_an_outcome_keeps_when_a_decision_took_effect(env) -> None:
    from datetime import timedelta

    from server.core.datetimes import naive_utc_now_seconds
    from server.memory.api.models_decision import DecisionOutcomeInput, DecisionPrecedentsInput

    _ch, calls, h = env
    said = naive_utc_now_seconds() - timedelta(days=7)
    d = asyncio.run(h.handle_decision_record(record_input(valid_at=said)))
    assert calls["set"][-1].valid_at == said
    asyncio.run(
        h.handle_decision_outcome(
            DecisionOutcomeInput(
                org="o", namespace="n", memory_key=d.memory_key, realized_outcome="it held"
            )
        )
    )
    assert calls["set"][-1].valid_at == said
    # The outcome's record keeps it too, so the decision is still dated by when it was said.
    assert calls["record"][-1].valid_at == said
    (p,) = asyncio.run(
        h.handle_decision_precedents(DecisionPrecedentsInput(org="o", namespace="n", query="q"))
    ).precedents
    assert p.made_at == said.isoformat()


def test_a_decision_is_made_when_it_took_effect_else_when_it_was_recorded(env) -> None:
    """`made_at` is the record's valid_at when its writer stated one (a mined meeting
    decision: when its outcome was said), else when the record was written, on
    precedents and a chain's seed alike."""
    from server.memory.api.models_decision import DecisionPrecedentsInput

    ch, _calls, h = env
    said = datetime(2026, 11, 3, 14, 12)
    stated = asyncio.run(h.handle_decision_record(record_input(valid_at=said))).memory_key
    unstated = asyncio.run(
        h.handle_decision_record(record_input(scenario="Pin or float the runner image?"))
    ).memory_key
    written = datetime(2026, 1, 1).isoformat()  # the fake records' created_at
    out = asyncio.run(
        h.handle_decision_precedents(DecisionPrecedentsInput(org="o", namespace="n", query="q"))
    )
    made = {p.memory_key: p.made_at for p in out.precedents}
    assert made == {stated: said.isoformat(), unstated: written}
    for key, at in ((stated, said.isoformat()), (unstated, written)):
        seed = asyncio.run(h.seed_decision("o", "n", key))
        assert seed is not None and seed.made_at == at


def test_a_mined_decision_whose_writer_row_is_gone_reads_its_edges_origin(env, monkeypatch) -> None:
    """A record the extractor wrote, its row gone: never `recorded`, but the origin its
    key's edges name, else `document`."""
    from server.memory.app import decision_trust
    from server.memory.domain.lineage import EXTRACTOR_AGENT

    ch, _calls, h = env
    mined = asyncio.run(
        h.handle_decision_record(
            record_input(agent=EXTRACTOR_AGENT, user_id="-", session_id="-", scenario="Ship day?")
        )
    )
    ch.deleted.add(mined.memory_key)
    served_edges: list[Any] = []

    async def edges(org, keys):
        return {k: list(served_edges) for k in keys}

    monkeypatch.setattr(decision_trust.decision_sources, "edges_of_decisions", edges)

    def node_origin() -> str:
        row = asyncio.run(h.seed_decision("o", "n", mined.memory_key))
        assert row is not None and row.memory_id == ""
        return row.origin

    assert node_origin() == "document"
    served_edges.append(SimpleNamespace(origin="meeting", state="refused", memory_id="id-old"))
    assert node_origin() == "meeting"


def test_a_seed_decision_outside_the_read_scope_is_not_served(env, monkeypatch) -> None:
    """Under a read scope bounded to one user, the seed decision serves the caller's own
    record with its row, and none for a record another user wrote."""
    from server.identity.domain.read_scope import ReadFilters

    _ch, _calls, h = env
    mine = asyncio.run(h.handle_decision_record(record_input(user_id="u1")))
    theirs = asyncio.run(
        h.handle_decision_record(record_input(user_id="u2", scenario="Pin the runner image?"))
    )
    scope = ReadFilters("own_user", "u1", None)
    monkeypatch.setattr(h, "request_scope", lambda: scope)
    monkeypatch.setattr(kind_records, "request_scope", lambda: scope)  # the writers' read
    seed = asyncio.run(h.seed_decision("o", "n", mine.memory_key))
    assert seed is not None and seed.memory_id == f"id-{mine.memory_key}"
    assert asyncio.run(h.seed_decision("o", "n", theirs.memory_key)) is None


def _marks(
    monkeypatch, h, *, lineage: bool = True, people: bool = True, revision: bool = True
) -> None:
    """Every live server past the decision lineage mark, the people mark and the revision
    mark; a key holds no record a revision is read from unless a test says so."""
    from server.memory.store import records

    async def lineage_ready() -> bool:
        return lineage

    async def people_ready() -> bool:
        return lineage and people

    async def revision_ready() -> bool:
        return revision

    async def no_history(org, namespace, keys, *, ch=None):
        return {}

    monkeypatch.setattr(h.decision_gates, "lineage_ready", lineage_ready)
    monkeypatch.setattr(h.decision_gates, "people_ready", people_ready)
    monkeypatch.setattr(h.decision_gates, "revision_ready", revision_ready)
    monkeypatch.setattr(records, "held_decision_record_history", no_history)


def _value(fields: dict[str, Any], name: str) -> Any:
    """A record field's value as written; None for one written absent."""
    f = fields[name]
    return f.value if f.state == "value" else None


@pytest.mark.parametrize(
    "sent",
    [{"owner": "Ana Ruiz"}, {"due": "2031-04-02"}, {"evidence": [{"source_uri": "m", "turn": 1}]}],
    ids=["owner", "due", "evidence"],
)
def test_people_fields_wait_for_the_people_mark(env, monkeypatch, sent) -> None:
    """Before every live server keeps people fields, a call sending one is refused with the
    fleet gate's 503 and writes nothing."""
    from server.core.errors import OverloadedError

    _, calls, h = env
    _marks(monkeypatch, h, people=False)
    with pytest.raises(OverloadedError) as refused:
        asyncio.run(h.handle_decision_record(record_input(**sent)))
    assert refused.value.extra.get("reason") == "rollout_incomplete"
    assert calls["set"] == [] and calls["record"] == []


def test_before_the_marks_a_record_stores_no_people_key_and_reads_self(env) -> None:
    _, calls, h = env
    out = asyncio.run(h.handle_decision_record(record_input()))
    fields = calls["record"][-1].fields
    assert _value(fields, "decision_maker") == "claude"
    for name in ("decision_maker_basis", "decision_maker_ref", "owner", "revision"):
        assert _value(fields, name) is None
    assert out.people.model_dump() == {
        "decision_maker": "claude",
        "decision_maker_basis": "self",
        "unlinked": ["decision_maker"],
    }


@pytest.mark.parametrize("people", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("sent", ["", "loom-decisions"], ids=["none", "its-own"])
def test_a_decision_under_the_extractors_name_stores_no_maker(
    env, monkeypatch, people: bool, sent: str
) -> None:
    """Fails when `decision.record` under the extractor's own name, as a body the extractor
    printed is sent, stores the extractor as the decision maker, before the people mark or
    after it, so the maker backfill would have it to empty again."""
    _, calls, h = env
    _marks(monkeypatch, h, people=people)
    out = asyncio.run(
        h.handle_decision_record(record_input(agent="loom-decisions", decision_maker=sent))
    )
    fields = calls["record"][-1].fields
    assert not _value(fields, "decision_maker")
    for name in ("decision_maker_basis", "decision_maker_ref"):
        assert _value(fields, name) is None
    assert not out.people.decision_maker and out.people.decision_maker_basis is None
    # Another agent sending the extractor's name stores it as sent, and reads as no one.
    asyncio.run(h.handle_decision_record(record_input(decision_maker="loom-decisions")))
    assert _value(calls["record"][-1].fields, "decision_maker") == "loom-decisions"


def test_after_the_marks_the_server_sets_each_basis(env, monkeypatch) -> None:
    _, calls, h = env
    _marks(monkeypatch, h)
    out = asyncio.run(h.handle_decision_record(record_input(owner=" Ana Ruiz ", due="2031-04-02")))
    fields = calls["record"][-1].fields
    assert (_value(fields, "owner"), _value(fields, "owner_basis")) == ("Ana Ruiz", "asserted")
    assert (_value(fields, "due"), _value(fields, "due_basis")) == ("2031-04-02", "asserted")
    assert _value(fields, "decision_maker_basis") == "self"
    ref = json.loads(_value(fields, "owner_ref"))
    assert ref == {"group": "", "keys": [], "name": "Ana Ruiz"}
    assert out.people.model_dump() == {
        "decision_maker": "claude",
        "decision_maker_basis": "self",
        "owner": "Ana Ruiz",
        "owner_basis": "asserted",
        "due": date(2031, 4, 2),
        "due_basis": "asserted",
        "unlinked": ["decision_maker", "owner"],
    }
    # A named decision maker who is not the writer is asserted too.
    other = asyncio.run(h.handle_decision_record(record_input(decision_maker="Bob Lee")))
    assert (other.people.decision_maker, other.people.decision_maker_basis) == (
        "Bob Lee",
        "asserted",
    )


def test_a_verified_email_or_person_address_is_stored_with_its_person_keys(
    env, monkeypatch
) -> None:
    """Fails when a sent email an account holds verified, or a person address, is stored
    with no person keys, its row with no people tags, or served with no address and named
    unlinked; or when a name, or an email no account holds verified, gains keys."""
    from server.memory.app import person_identity
    from server.memory.domain.person_identity import PersonIdentity

    _, calls, h = env
    _marks(monkeypatch, h)
    verified = {"ana@example.com": ("k-ana",)}

    async def identify_principal(org, subject, **kw):
        return PersonIdentity(verified.get(subject, ()))

    async def keys_of_address(org, address):
        return PersonIdentity(("k-bob",)) if address == "entity:person/bob" else None

    async def addresses(org, identities, **kw):
        return [f"entity:person/{i.keys[0].removeprefix('k-')}" for i in identities]

    monkeypatch.setattr(person_identity, "identify_principal", identify_principal)
    monkeypatch.setattr(person_identity, "keys_of_address", keys_of_address)
    monkeypatch.setattr(person_identity, "addresses", addresses)
    sent = record_input(decision_maker="entity:person/bob", owner="ana@example.com")
    out = asyncio.run(h.handle_decision_record(sent))
    fields = calls["record"][-1].fields
    assert json.loads(_value(fields, "owner_ref"))["keys"] == ["k-ana"]
    assert json.loads(_value(fields, "decision_maker_ref"))["keys"] == ["k-bob"]
    assert {"decision:owner:k-ana", "decision:maker:k-bob"} <= set(calls["set"][-1].tags)
    assert (out.people.owner_address, out.people.decision_maker_address) == (
        "entity:person/ana",
        "entity:person/bob",
    )
    assert out.people.unlinked == []
    for name in ("Ana Ruiz", "carol@example.com"):
        out = asyncio.run(h.handle_decision_record(record_input(owner=name)))
        assert json.loads(_value(calls["record"][-1].fields, "owner_ref"))["keys"] == []
        assert out.people.owner_address is None and "owner" in out.people.unlinked
        assert not [t for t in calls["set"][-1].tags if t.startswith("decision:owner:")]


def test_a_person_in_their_own_session_records_reviewed_fields(env, monkeypatch) -> None:
    from server.memory.app import decision_evidence

    _, calls, h = env
    _marks(monkeypatch, h)
    monkeypatch.setattr(h, "is_primary_session", lambda auth: True)

    async def unread(*a: Any, **k: Any) -> Any:
        raise AssertionError("a person's fields are not checked")

    monkeypatch.setattr(decision_evidence, "check", unread)
    evidence = [{"source_uri": "m", "turn": 1}]
    out = asyncio.run(
        h.handle_decision_record(
            record_input(decision_maker="Bob Lee", owner="Ana Ruiz", evidence=evidence)
        )
    )
    assert (out.people.decision_maker_basis, out.people.owner_basis) == ("reviewed", "reviewed")


def test_evidence_that_states_a_field_stores_it_stated(env, monkeypatch) -> None:
    from server.memory.app import decision_evidence

    _, calls, h = env
    _marks(monkeypatch, h)
    asked: list[dict[str, Any]] = []

    async def check(org, namespace, refs, fields):
        asked.append(dict(fields))
        return decision_evidence.EvidenceVerdicts(frozenset({"owner"}))

    monkeypatch.setattr(decision_evidence, "check", check)
    evidence = [{"source_uri": "m", "turn": 1}]
    out = asyncio.run(
        h.handle_decision_record(
            record_input(owner="Ana Ruiz", due="2031-04-02", evidence=evidence)
        )
    )
    # The writer as decision maker is self however sent, so it is never checked.
    assert asked == [{"owner": "Ana Ruiz", "due": date(2031, 4, 2)}]
    assert (out.people.owner_basis, out.people.due_basis) == ("stated", "asserted")
    assert "evidence could not be checked" not in out.next


def test_unread_evidence_stores_asserted_and_says_so(env, monkeypatch) -> None:
    """Fails when unread evidence stores a field as anything but asserted, or `next` tells
    the caller to send the evidence again when the org's model calls are switched off,
    where sending it again cannot help."""
    from server.memory.app import decision_evidence

    _, calls, h = env
    _marks(monkeypatch, h)
    verdict = decision_evidence.EvidenceVerdicts(unread=True)

    async def check(org, namespace, refs, fields):
        return verdict

    monkeypatch.setattr(decision_evidence, "check", check)
    sent = record_input(owner="Ana Ruiz", evidence=[{"source_uri": "m", "turn": 1}])
    out = asyncio.run(h.handle_decision_record(sent))
    assert out.people.owner_basis == "asserted" and out.ignored_args == []
    assert "send `evidence` again" in out.next
    verdict = decision_evidence.EvidenceVerdicts(unread=True, calls_off=True)
    out = asyncio.run(h.handle_decision_record(sent))
    assert out.people.owner_basis == "asserted"
    assert "model calls are switched off" in out.next and "send `evidence` again" not in out.next


@pytest.mark.parametrize("field", ["owner", "outcome"])
def test_a_blacklisted_field_is_refused_before_the_evidence_check(env, monkeypatch, field) -> None:
    """Fails when a value the blacklist refuses, a people value or any other field the row
    write checks, reaches the model with the evidence before the call is refused."""
    from fastapi import HTTPException

    from server.memory.app import decision_evidence

    ch, calls, h = env
    _marks(monkeypatch, h)
    ch.blocked = ["do-not-store-this-phrase"]

    async def check(*a: Any, **k: Any) -> Any:
        raise AssertionError("a blacklisted value reached the evidence check")

    monkeypatch.setattr(decision_evidence, "check", check)
    values = {"owner": "Ana Ruiz", field: "do-not-store-this-phrase"}
    sent = record_input(**values, evidence=[{"source_uri": "m", "turn": 1}])
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.handle_decision_record(sent))
    assert e.value.detail["code"] == "BLACKLISTED"
    assert calls["record"] == [] and calls["set"] == []


def test_a_decision_maker_the_server_proved_is_self_without_sign_in(env, monkeypatch) -> None:
    """Fails when an answer to a question on a server without sign-in, whose decision
    maker is the answering agent's process and no token names a principal, stores its
    decision maker as anything but self."""
    from server.memory.domain.decision_provenance import DecisionProvenance

    _, calls, h = env
    _marks(monkeypatch, h)
    monkeypatch.setattr(h, "writer_actor", lambda fallback="": "")
    by = "process:claude"
    out = asyncio.run(
        h.handle_decision_record(
            record_input(decision_maker=by),
            provenance=DecisionProvenance("cli", question_id="q1", decision_maker=by),
        )
    )
    assert (out.people.decision_maker, out.people.decision_maker_basis) == (by, "self")
    assert _value(calls["record"][-1].fields, "decision_maker_basis") == "self"


def _mined_people() -> Any:
    """The people the decision extractor checked against its quotes."""
    from server.memory.domain.decision_people import People, PersonRef

    return People(
        decision_maker=PersonRef("Dana Smith"),
        decision_maker_basis="stated",
        owner=PersonRef("Quinn Ito"),
        owner_basis="stated",
        due=date(2031, 4, 4),
        due_basis="stated",
        due_text="by Friday",
    )


def test_a_mined_decision_stores_its_people_as_given(env, monkeypatch) -> None:
    """The extractor's people are stored as it checked them: no sent field is judged, and
    its decision maker is the person its quote names, never the writing agent."""
    from server.memory.app import decision_evidence

    _, calls, h = env
    _marks(monkeypatch, h)

    async def unread(*a: Any, **k: Any) -> Any:
        raise AssertionError("a mined decision's people are not checked again")

    monkeypatch.setattr(decision_evidence, "check", unread)
    out = asyncio.run(
        h.handle_decision_record(record_input(agent="extractor"), people=_mined_people())
    )
    fields = calls["record"][-1].fields
    assert (_value(fields, "decision_maker"), _value(fields, "decision_maker_basis")) == (
        "Dana Smith",
        "stated",
    )
    assert (_value(fields, "owner"), _value(fields, "owner_basis")) == ("Quinn Ito", "stated")
    assert (_value(fields, "due"), _value(fields, "due_text")) == ("2031-04-04", "by Friday")
    assert out.people.decision_maker == "Dana Smith"
    assert out.people.decision_maker_basis == "stated"


def test_a_mined_decision_with_no_attribution_names_no_maker(env, monkeypatch) -> None:
    from server.memory.domain.decision_people import People

    _, calls, h = env
    _marks(monkeypatch, h)
    out = asyncio.run(h.handle_decision_record(record_input(agent="extractor"), people=People()))
    fields = calls["record"][-1].fields
    assert not _value(fields, "decision_maker")
    for name in ("decision_maker_basis", "decision_maker_ref", "owner", "due"):
        assert _value(fields, name) is None
    assert not out.people.decision_maker and out.people.decision_maker_basis is None


def test_before_the_people_mark_a_mined_decision_stores_no_person(env, monkeypatch) -> None:
    """A live server would drop the people keys: none is stored, and no decision maker
    either, the extractor included."""
    _, calls, h = env
    _marks(monkeypatch, h, people=False)
    out = asyncio.run(
        h.handle_decision_record(record_input(agent="extractor"), people=_mined_people())
    )
    fields = calls["record"][-1].fields
    assert not _value(fields, "decision_maker")
    for name in ("decision_maker_basis", "decision_maker_ref", "owner", "due", "due_text"):
        assert _value(fields, name) is None
    assert not out.people.decision_maker and out.people.decision_maker_basis is None


def test_the_record_stamps_the_next_revision_read_before_the_writes(env, monkeypatch) -> None:
    """After the revision mark the record carries the key's revision plus one, read with
    sequential consistency before the row write, so a read that fails writes nothing; before
    the mark, the lineage and people marks held included, nothing is read or stamped."""
    from server.core import ch as ch_mod
    from server.memory.store import records

    _, calls, h = env
    seen: list[tuple[int, int, bool]] = []

    async def history(org, namespace, keys, *, ch=None):
        seen.append((len(calls["set"]), len(calls["record"]), ch_mod.sequential_reads_active()))
        return {keys[0]: SimpleNamespace(ordinal=4)}

    _marks(monkeypatch, h, revision=False)
    monkeypatch.setattr(records, "held_decision_record_history", history)
    asyncio.run(h.handle_decision_record(record_input()))
    assert seen == [] and _value(calls["record"][-1].fields, "revision") is None
    _marks(monkeypatch, h, people=False)
    monkeypatch.setattr(records, "held_decision_record_history", history)
    rows, written = len(calls["set"]), len(calls["record"])
    asyncio.run(h.handle_decision_record(record_input(outcome="hotfix forward")))
    assert seen == [(rows, written, True)] and len(calls["record"]) == written + 1
    assert _value(calls["record"][-1].fields, "revision") == 5

    async def unread(org, namespace, keys, *, ch=None):
        raise ConnectionError("store")

    monkeypatch.setattr(records, "held_decision_record_history", unread)
    rows = len(calls["set"])
    with pytest.raises(ConnectionError):
        asyncio.run(h.handle_decision_record(record_input(outcome="roll back first")))
    assert (len(calls["set"]), len(calls["record"])) == (rows, written + 1)


def test_the_row_carries_the_people_tags_of_the_record_it_writes(env, monkeypatch) -> None:
    """`_write_decision` drops every people tag it is given, a caller's in any case
    included, writes those of the record's people, and writes them as the row's owner of
    the people tags."""
    from server.memory.app import write as write_mod
    from server.memory.domain import record_kinds

    _, calls, h = env
    owned: list[frozenset[str]] = []
    stored = write_mod.handle_memory_set

    async def note_owner(inp: Any) -> Any:
        owned.append(record_kinds._OWNED.get())
        return await stored(inp)

    monkeypatch.setattr(write_mod, "handle_memory_set", note_owner)
    ref = json.dumps({"name": "Ana Ruiz", "keys": ["k1"], "group": ""})
    payload = {
        "category": "Deploy",
        "scenario": "s",
        "reasoning": "r",
        "outcome": "o",
        "decision_maker": "claude",
        "owner": "Ana Ruiz",
        "owner_ref": ref,
        "owner_basis": "reviewed",
    }
    asyncio.run(
        h._write_decision(
            org="o",
            namespace="n",
            agent="claude",
            user_id="-",
            session_id="-",
            run_id="r1",
            key="decision:k",
            payload=payload,
            tags=["decision", "Decision:Owner:forged", "decision:maker:forged", "plain"],
            valid_at=None,
            files=None,
            source_class=None,
            source_resource_id="",
        )
    )
    tags = calls["set"][-1].tags
    assert "decision:owner:k1" in tags and "plain" in tags
    assert not any("forged" in t for t in tags)
    assert owned == [frozenset({"decision:owner:", "decision:maker:"})]
