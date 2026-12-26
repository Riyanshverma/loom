"""memory.redact deletes the typed record written with a redacted version of a decision,
requirement, hypothesis or experiment.

A kind's record op writes the version's row and a record of the same fields. A redaction
of a historical version reads the key's version stamps and its writer's records, names
the records of the redacted versions (`redaction_lineage.records_of_versions`) and
deletes them from the four record tables, each purge bounded by org, namespace, the
kind's schema and the key, and a decision's proposals built on them. A version of any
other memory reads no record table, a failed purge fails the redaction, and a repeat
finds nothing. The statements are read from a recording client; the integration suite
runs them.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

import server.memory.store as memory_repo
from server.core.hashing import sha256_value
from server.memory.api.models_crud import MemoryRedactInput
from server.memory.app import curation
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.record_kinds import KINDS, row_text
from server.memory.domain.redaction_lineage import (
    ERASURE_SCRUB_REASON,
    RecordStamp,
    Version,
    records_of_versions,
)
from server.memory.store import pg_memory, pg_records, redaction
from server.memory.store.history import HistoryTarget
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

_OLD = "00000000-0000-0000-0000-0000000000a1"
_NEW = "00000000-0000-0000-0000-0000000000a2"
_MEMORY = "00000000-0000-0000-0000-0000000000ff"
_KEY = "decision:storage:which-store"
_IDENTITY = ("acme", "team", "agent-1", "u1", "-", _KEY)
_RECORD_TABLES = (
    "loom.memory_records",
    "loom.memory_record_fields",
    "loom.memory_record_conflicts",
    "loom.memory_record_versions",
)
# A decision's purges: the proposals built on its records go before the version mirror.
_DECISION_TABLES = (*_RECORD_TABLES[:3], "loom.decision_proposals", _RECORD_TABLES[3])


def _fields(outcome: str) -> dict[str, str]:
    return {
        "category": "storage",
        "scenario": "which store holds the sessions",
        "reasoning": "it fits the write rate",
        "outcome": outcome,
    }


def _sha(outcome: str) -> str:
    return sha256_value(memory_value(_fields(outcome)))


def _target(**over: Any) -> HistoryTarget:
    row = {
        "org": "acme",
        "memory_id": _MEMORY,
        "namespace": "team",
        "agent": "agent-1",
        "user_id": "u1",
        "session_id": "-",
        "memory_key": _KEY,
        "version": 10,
        "content_sha256": _sha("old"),
        "tags": ["decision", "decision:category:storage"],
        "memory_type": "decision",
    }
    return HistoryTarget.from_row({**row, **over})


def _head(version: int = 20) -> Any:
    return SimpleNamespace(memory_id=_MEMORY, version=version)


def _ch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    rows_per_table: int = 2,
    old: str = json.dumps(_fields("old")),
    new: str = json.dumps(_fields("new")),
    old_sha: str = _sha("old"),
    new_sha: str = _sha("new"),
    beside: Sequence[dict[str, Any]] = (),
) -> RecordingCH:
    """The key's two versions and the two decision records written with them, and the
    records `beside`; every count twin finds `rows_per_table` rows."""
    ch = RecordingCH()
    ch.on(
        "argMin(record_json, version)",
        [
            {"rid": _OLD, "schema": "decision", "first_version": 11, "fields": old},
            *beside,
            {"rid": _NEW, "schema": "decision", "first_version": 21, "fields": new},
        ],
    )
    ch.on(
        "FROM loom.memory_versions",
        [{"version": 10, "sha": old_sha}, {"version": 20, "sha": new_sha}],
    )
    ch.on("SELECT count() AS n", [{"n": rows_per_table}])
    ch.install(monkeypatch)
    bumps: list[tuple[str, str, str]] = []

    async def bump(org: str, namespace: str, plane: str) -> None:
        bumps.append((org, namespace, plane))

    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    ch.bumps = bumps  # type: ignore[attr-defined]
    return ch


def _table(sql: str) -> str:
    return sql.split()[2]


async def test_a_redaction_deletes_the_record_written_with_that_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the purge the fields of the redacted version stay in the four tables and
    in the proposals built on its record. Each statement is a lightweight delete bounded
    by org and namespace, by the schema in the record tables, and by the key where the
    table's sort key has it; only the record written with the redacted version is
    named, never the head's."""
    ch = _ch(monkeypatch)

    assert await curation._purge_kind_records("acme", _target(), [10], _head()) == 1

    purges = ch.statements(kind="execute")
    assert [_table(s.sql) for s in purges] == list(_DECISION_TABLES)
    for s in purges:
        assert s.sql.endswith("SETTINGS lightweight_deletes_sync = 2")
        assert "org = {org:String} AND namespace = {ns:String}" in s.sql
        assert (s.params["org"], s.params["ns"]) == ("acme", "team")
        assert s.params["ids"] == [_OLD]
    records, fields, conflicts, proposals, versions = purges
    for s in (records, fields, conflicts, versions):
        assert s.sql.startswith("DELETE FROM loom.memory_record")
        assert "schema_name IN {schemas:Array(String)}" in s.sql
        assert s.params["schemas"] == ["decision"]
    for s in (records, conflicts, proposals, versions):
        assert "memory_key = {key:String}" in s.sql and s.params["key"] == _KEY
    for s in (records, fields, versions):
        assert "record_id IN {ids:Array(UUID)}" in s.sql
    # A conflict row holds both records' values of a field: it goes by either id.
    assert "prior_record_id IN {ids:Array(UUID)}" in conflicts.sql
    assert "incoming_record_id IN {ids:Array(UUID)}" in conflicts.sql
    # A proposal built on the record holds its fields with the changes its source stated.
    assert "base_record_id IN {ids:Array(String)}" in proposals.sql
    # Each purge has a count twin over the same predicate.
    counts = ch.statements("SELECT count() AS n")
    for count, purge in zip(counts, purges, strict=True):
        where = purge.sql.split("\nWHERE ", 1)[1].split("\nSETTINGS", 1)[0]
        assert count.sql == f"SELECT count() AS n FROM {_table(purge.sql)} WHERE {where}"
    # The record read is the writer's: another writer's record of the key is no candidate.
    candidates = ch.statements("argMin(record_json, version)")[0]
    assert "identity_agent = {agent:String}" in candidates.sql
    assert "user_id = {u:String} AND session_id = {sid:String}" in candidates.sql
    assert (candidates.params["agent"], candidates.params["u"], candidates.params["sid"]) == (
        "agent-1",
        "u1",
        "-",
    )
    assert (candidates.params["ns"], candidates.params["key"]) == ("team", _KEY)
    # `decision.record` links no memory: a record a caller linked to one is its own.
    assert candidates.sql.count("AND memory_id IS NULL") == 2
    # A delete moves no write mark of its own.
    assert ch.bumps == [("acme", "team", "record")]  # type: ignore[attr-defined]


def test_the_version_mirror_is_purged_last() -> None:
    """The record read finds a record by its version rows: purged first, a failure in a
    later table would leave rows no repeat can name."""
    scrubs = redaction.kind_record_scrubs("acme", "team", _KEY, [_NEW, _OLD], ["decision"])
    assert [s.table for s in scrubs] == list(_DECISION_TABLES)
    assert scrubs[-1].table == "loom.memory_record_versions"
    assert all(s.params["ids"] == [_OLD, _NEW] for s in scrubs)


@pytest.mark.parametrize(
    "target",
    [
        _target(memory_type="fact", tags=["team"]),
        _target(memory_type="", tags=[]),
    ],
)
async def test_a_plain_fact_reads_no_record_table(
    monkeypatch: pytest.MonkeyPatch, target: HistoryTarget
) -> None:
    """A strict client fails the test on any statement: a redaction of a memory of no
    kind pays nothing for the record purge."""
    ch = RecordingCH().install(monkeypatch)
    assert await curation._purge_kind_records("acme", target, [10], _head()) == 0
    assert ch.calls == []


@pytest.mark.parametrize(
    "target", [_target(memory_type="fact"), _target(memory_type=None, tags=[])]
)
async def test_a_row_tagged_as_a_decision_or_of_unknown_type_is_read(
    monkeypatch: pytest.MonkeyPatch, target: HistoryTarget
) -> None:
    """A row tagged `decision` is one whatever its type, and a journal revision whose
    payload was cleared names neither type nor tags: both read the key's records."""
    ch = _ch(monkeypatch)
    assert await curation._purge_kind_records("acme", target, [10], _head()) == 1
    assert [_table(s.sql) for s in ch.statements(kind="execute")] == list(_DECISION_TABLES)


def _claim(claim: str) -> dict[str, str]:
    return {"name": "cold cache", "claim": claim, "refutation_criterion": "hit rate over 0.9"}


def _claim_sha(claim: str) -> str:
    return sha256_value(row_text("hypothesis", _claim(claim)))


async def test_a_redaction_of_a_hypothesis_deletes_its_record_under_its_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the kind's schema the purge would keep every hypothesis record's text."""
    ch = _ch(
        monkeypatch,
        old=json.dumps(_claim("The cache is cold")),
        new=json.dumps(_claim("The cache is warm")),
        old_sha=_claim_sha("The cache is cold"),
        new_sha=_claim_sha("The cache is warm"),
    )
    target = _target(memory_type="hypothesis", tags=[], content_sha256=_claim_sha("x"))
    assert await curation._purge_kind_records("acme", target, [10], _head()) == 1
    (read,) = ch.statements("argMin(record_json, version)")
    assert read.params["schemas"] == ["hypothesis"]
    purges = ch.statements(kind="execute")
    assert [_table(s.sql) for s in purges] == list(_RECORD_TABLES)
    assert all((s.params["schemas"], s.params["ids"]) == (["hypothesis"], [_OLD]) for s in purges)


async def test_a_revision_of_no_type_reads_every_kind_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _ch(monkeypatch)
    target = _target(memory_type=None, tags=[])
    assert await curation._purge_kind_records("acme", target, [10], _head()) == 1
    (read,) = ch.statements("argMin(record_json, version)")
    assert read.params["schemas"] == sorted(spec.schema for spec in KINDS.values())
    purges = ch.statements(kind="execute")
    # The decision's schema is among them: its proposals go by the record ids alone.
    assert [_table(s.sql) for s in purges] == list(_DECISION_TABLES)
    records = [s for s in purges if _table(s.sql) in _RECORD_TABLES]
    assert all(s.params["schemas"] == read.params["schemas"] for s in records)


def test_a_kind_record_that_states_a_redacted_version_is_deleted() -> None:
    """A hypothesis record stamped after the head (an overlapping write's late record) is
    the redacted version's when its `row_text` hashes to that version's content hash; the
    head's own record stays. Read with the decision rule, its text would name no version."""
    history = [Version(10, _claim_sha("The cache is cold")), Version(20, _claim_sha("warm"))]
    late = RecordStamp(_OLD, 25, json.dumps(_claim("The cache is cold")), "hypothesis")
    head = RecordStamp(_NEW, 21, json.dumps(_claim("warm")), "hypothesis")
    assert records_of_versions(history, [10], [late, head], live=20) == [_OLD]
    as_decision = late._replace(schema="decision")
    assert records_of_versions(history, [10], [as_decision, head], live=20) == []


async def test_a_decision_without_a_record_reads_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record read is the guard: with no record of the writer under the key, the
    version history is not read and nothing is deleted."""
    ch = RecordingCH().on("argMin(record_json, version)", []).install(monkeypatch)
    assert await curation._purge_kind_records("acme", _target(), [10], _head()) == 0
    assert len(ch.calls) == 1


async def test_a_repeat_finds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a purge the record read no longer returns the record: the repeat answers 0
    and issues no delete. A table whose count twin finds no row is not deleted from."""
    ch = RecordingCH()
    ch.on(
        "argMin(record_json, version)",
        [
            {
                "rid": _NEW,
                "schema": "decision",
                "first_version": 21,
                "fields": json.dumps(_fields("new")),
            }
        ],
    )
    ch.on(
        "FROM loom.memory_versions",
        [{"version": 10, "sha": _sha("old")}, {"version": 20, "sha": _sha("new")}],
    )
    ch.install(monkeypatch)
    assert await curation._purge_kind_records("acme", _target(), [10], _head()) == 0
    assert ch.statements(kind="execute") == []

    empty = _ch(monkeypatch, rows_per_table=0)
    assert await curation._purge_kind_records("acme", _target(), [10], _head()) == 1
    assert empty.statements(kind="execute") == []
    assert len(empty.statements("SELECT count() AS n")) == len(_DECISION_TABLES)


async def test_a_failed_record_purge_fails_the_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """A purge that raises reaches the caller before the derived rows are purged and
    before any answer: nothing reports `redacted: true` with a record left."""
    after: list[str] = []

    async def head(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(
            memory_id=_MEMORY,
            version=20,
            lock_mode="",
            lock_until=None,
            redacted_at=None,
            content_sha256=_sha("new"),
            value="new",
        )

    async def no_profiles(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def redact_versions(*_a: Any, **_k: Any) -> list[int]:
        return []

    async def derivatives(*_a: Any, **_k: Any) -> list[Any]:
        after.append("derived rows")
        return []

    async def refuse(sql: str, params: Any = None, **_k: Any) -> None:
        raise RuntimeError("the delete did not finish")

    ch = _ch(monkeypatch)
    monkeypatch.setattr(ch, "execute", refuse)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", head)
    monkeypatch.setattr(memory_repo, "profile_keys_built_from", no_profiles)
    monkeypatch.setattr(memory_repo, "redact_versions", redact_versions)
    monkeypatch.setattr(memory_repo, "shared_copies", no_profiles)
    monkeypatch.setattr(memory_repo, "key_derivative_scrubs", derivatives)
    monkeypatch.setattr("server.code.domain.index.repos.require_registry_read", lambda: None)
    monkeypatch.setattr("server.memory.domain.lock.assert_unlocked", lambda *a, **kw: None)

    with pytest.raises(RuntimeError, match="did not finish"):
        await curation.redact_version(
            "acme", _target(), 10, memory_id=_MEMORY, reason="pii", redacted_by="ops"
        )
    assert after == []
    assert ch.bumps == []  # type: ignore[attr-defined]


# The record of version 10 as a person erasure leaves a version it scrubbed: its texts
# emptied and marked scrubbed; and one marked so that still holds its text.
_SCRUBBED = json.dumps(
    {"category": "storage", "scenario": "", "reasoning": "", "outcome": "", "scrubbed": True}
)
_MARKED_ONLY = json.dumps({**_fields("old"), "scrubbed": True})


@pytest.mark.parametrize(
    ("old", "stated_only", "purged"),
    [
        (_SCRUBBED, True, 0),
        (_SCRUBBED, False, 1),
        (json.dumps(_fields("old")), True, 1),
        (_MARKED_ONLY, True, 1),
    ],
)
async def test_a_person_erasure_purges_only_the_records_stating_the_text(
    monkeypatch: pytest.MonkeyPatch, old: str, stated_only: bool, purged: int
) -> None:
    """A person erasure scrubs a kept decision's earlier version: it emptied that version's
    record in place and keeps it, so the redaction it runs purges no record a scrub left.
    A record still stating the version's text is purged whatever asked, one marked
    scrubbed included."""
    ch = _ch(monkeypatch, old=old)
    assert (
        await curation._purge_kind_records(
            "acme", _target(), [10], _head(), stated_only=stated_only
        )
        == purged
    )
    deletes = [_table(s.sql) for s in ch.statements(kind="execute")]
    assert deletes == (list(_DECISION_TABLES) if purged else [])


_BESIDE = "00000000-0000-0000-0000-0000000000a3"


@pytest.mark.parametrize(("stated_only", "purged"), [(True, 0), (False, 2)])
async def test_a_person_erasure_keeps_a_record_stamped_in_a_scrubbed_versions_span(
    monkeypatch: pytest.MonkeyPatch, stated_only: bool, purged: int
) -> None:
    """Two overlapping writes stamped two records in version 10's span: the erasure emptied
    the one it scrubbed and kept the other as written, which states no version's text.
    The erasure's redaction of version 10 purges neither; `memory.redact`'s purges both,
    as written with the version. Fails when the erasure deletes a record it kept."""
    beside = {"rid": _BESIDE, "schema": "decision", "first_version": 12}
    _ch(monkeypatch, old=_SCRUBBED, beside=[{**beside, "fields": json.dumps(_fields("other"))}])
    assert (
        await curation._purge_kind_records(
            "acme", _target(), [10], _head(), stated_only=stated_only
        )
        == purged
    )


async def test_under_postgres_the_journals_versions_bound_a_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The journal holds a version ClickHouse does not have yet. Its stamp is the same
    wall-clock stamp a record carries, so it ends the redacted version's span: without
    it the record written with the undelivered version would be deleted too."""
    ch = RecordingCH()
    ch.on(
        "argMin(record_json, version)",
        [
            {
                "rid": _OLD,
                "schema": "decision",
                "first_version": 11,
                "fields": json.dumps(_fields("old")),
            },
            {"rid": _NEW, "schema": "decision", "first_version": 16, "fields": "{}"},
        ],
    )
    ch.on("FROM loom.memory_versions", [{"version": 10, "sha": _sha("old")}])
    ch.on("SELECT count() AS n", [{"n": 1}])
    ch.install(monkeypatch)
    asked: list[tuple[Any, ...]] = []

    async def journal(key: Any, memory_ids: Any) -> list[Version]:
        asked.append((key, list(memory_ids)))
        return [Version(10, _sha("old")), Version(15, "e" * 64), Version(20, _sha("new"))]

    async def bump(*_a: Any) -> None:
        return None

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_memory, "key_versions", journal)
    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    purged = _postgres_records(monkeypatch, ch)

    assert await curation._purge_kind_records("acme", _target(), [10], _head()) == 1
    assert asked == [(_IDENTITY, [_MEMORY])]
    assert {tuple(s.params["ids"]) for s in ch.statements(kind="execute")} == {(_OLD,)}
    assert purged == [("acme", "team", _KEY, [_OLD], ["decision"], 0)]


def _postgres_records(
    monkeypatch: pytest.MonkeyPatch,
    ch: RecordingCH,
    *,
    heads: Sequence[pg_records.Head] = (),
    pending: Sequence[dict[str, Any]] = (),
) -> list[tuple[Any, ...]]:
    """The writer's record heads and the rows its pending record jobs carry; returns each
    Postgres purge with the number of ClickHouse deletes already sent when it ran."""
    purged: list[tuple[Any, ...]] = []

    async def writer_heads(org: str, ns: str, keys: Any, schemas: Any, writer: Any) -> list:
        assert (org, ns, list(keys), writer) == ("acme", "team", [_KEY], ("agent-1", "u1", "-"))
        return list(heads)

    async def pending_records(org: str, ns: str, keys: Any, schemas: Any, writer: Any) -> list:
        assert (org, ns, list(keys), writer) == ("acme", "team", [_KEY], ("agent-1", "u1", "-"))
        return list(pending)

    async def purge(org: str, ns: str, key: str, ids: Any, schemas: Any) -> None:
        sent = len(ch.statements(kind="execute"))
        purged.append((org, ns, key, list(ids), list(schemas), sent))

    monkeypatch.setattr(pg_records, "writer_heads", writer_heads)
    monkeypatch.setattr(pg_records, "pending_records", pending_records)
    monkeypatch.setattr(pg_records, "purge_records", purge)
    return purged


async def test_under_postgres_a_record_whose_send_is_pending_is_purged_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record written with the redacted version never reached ClickHouse: its row is
    in a pending record job, which the redaction reads and scrubs (with its head, in one
    transaction) before any ClickHouse delete. A row of a record a caller linked to a
    memory is its own and is not read."""
    ch = RecordingCH()
    new = {
        "rid": _NEW,
        "schema": "decision",
        "first_version": 21,
        "fields": json.dumps(_fields("new")),
    }
    ch.on("argMin(record_json, version)", [new])
    ch.on("FROM loom.memory_versions", [{"version": 10, "sha": _sha("old")}])
    ch.on("SELECT count() AS n", [{"n": 1}])
    ch.install(monkeypatch)

    async def journal(key: Any, memory_ids: Any) -> list[Version]:
        return [Version(10, _sha("old")), Version(20, _sha("new"))]

    async def bump(*_a: Any) -> None:
        return None

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_memory, "key_versions", journal)
    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    linked = "00000000-0000-0000-0000-0000000000b1"
    pending = [
        {"record_id": _OLD, "version": 11, "record_json": json.dumps(_fields("old")),
         "schema_name": "decision", "memory_id": None},
        {"record_id": linked, "version": 12, "record_json": json.dumps(_fields("old")),
         "schema_name": "decision", "memory_id": _MEMORY},
    ]  # fmt: skip
    # The head of the newer record, also delivered: it counts once.
    head = pg_records.Head("decision", _KEY, _NEW, None, 21, json.dumps(_fields("new")))
    purged = _postgres_records(monkeypatch, ch, heads=[head], pending=pending)

    assert await curation._purge_kind_records("acme", _target(), [10], _head()) == 1
    assert purged == [("acme", "team", _KEY, [_OLD], ["decision"], 0)]
    assert {tuple(s.params["ids"]) for s in ch.statements(kind="execute")} == {(_OLD,)}


async def test_the_record_stamps_keep_each_record_once_at_its_first_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH()
    ch.on(
        "argMin(record_json, version)",
        [{"rid": _NEW, "schema": "decision", "first_version": 21, "fields": "{}"}],
    )
    ch.install(monkeypatch)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    _postgres_records(
        monkeypatch,
        ch,
        heads=[pg_records.Head("decision", _KEY, _NEW, None, 30, "{}")],
        pending=[
            {"record_id": _OLD, "version": 25, "record_json": "{}", "schema_name": "decision",
             "memory_id": None},
            {"record_id": _OLD, "version": 11, "record_json": "{}", "schema_name": "decision",
             "memory_id": None},
        ],
    )  # fmt: skip
    stamps = await redaction.kind_records(_IDENTITY, ["decision"])
    assert [(s.record_id, s.first_version) for s in stamps] == [(_OLD, 11), (_NEW, 21)]


async def test_clickhouse_alone_reads_and_purges_no_postgres_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refused(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a ClickHouse-only redaction reached Postgres")

    for name in ("writer_heads", "pending_records", "purge_records"):
        monkeypatch.setattr(pg_records, name, refused)
    ch = _ch(monkeypatch)
    assert await curation._purge_kind_records("acme", _target(), [10], _head()) == 1
    assert [_table(s.sql) for s in ch.statements(kind="execute")] == list(_DECISION_TABLES)


@pytest.mark.parametrize("reason", [ERASURE_SCRUB_REASON, "pii", "person erasure 7", ""])
def test_a_caller_may_not_send_the_person_erasure_scrub_reason(reason: str) -> None:
    """A redaction a restore replays keeps the records a person erasure kept when its
    reason is the erasure's, so `memory.redact` refuses that reason from a caller and
    takes any other. Fails when a caller's redaction can be replayed by the erasure's
    narrower rule."""
    body = {"org": "acme", "memory_id": _MEMORY, "version": 10, "reason": reason}
    if reason == ERASURE_SCRUB_REASON:
        with pytest.raises(pydantic.ValidationError, match="may not be"):
            MemoryRedactInput(**body)
    else:
        assert MemoryRedactInput(**body).reason == reason


_PURGED = [("acme", "team", _KEY, [_OLD], ("decision",))]


@pytest.mark.parametrize(
    ("reason", "old", "purges"),
    [
        ("pii|ops", json.dumps(_fields("old")), _PURGED),
        ("pii|ops", _SCRUBBED, _PURGED),
        ("person erasure|ops", _SCRUBBED, []),
        ("person erasure|ops", json.dumps(_fields("old")), _PURGED),
    ],
)
async def test_reconcile_runs_the_record_purge_of_a_recorded_redaction(
    monkeypatch: pytest.MonkeyPatch, reason: str, old: str, purges: list[tuple[Any, ...]]
) -> None:
    """`loom reconcile` runs a recorded redaction again through `redact_version`, so a
    redaction recorded without the purge deletes the record when it is replayed. A person
    erasure's scrub of a version of a decision it keeps purges no record it scrubbed when
    replayed: the erasure emptied the version's record and keeps it in the decision's
    history; a record still stating the version's text is purged whatever the reason."""
    from server.memory.app import restore_reconcile

    purged: list[tuple[Any, ...]] = []

    async def find(org: str, memory_id: str, version: int) -> HistoryTarget:
        return _target()

    async def head(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(
            memory_id=_MEMORY,
            version=20,
            lock_mode="",
            lock_until=None,
            redacted_at=None,
            content_sha256=_sha("new"),
            value="new",
        )

    async def no_rows(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def no_counts(*_a: Any, **_k: Any) -> dict[str, int]:
        return {}

    async def zero(*_a: Any, **_k: Any) -> int:
        return 0

    async def purge(org: str, namespace: str, key: str, ids: Any, schemas: Any) -> None:
        purged.append((org, namespace, key, list(ids), tuple(schemas)))

    async def empty(*_a: Any, **_k: Any) -> str:
        return ""

    async def none(*_a: Any, **_k: Any) -> None:
        return None

    _ch(monkeypatch, old=old)
    monkeypatch.setattr(memory_repo, "find_history_target", find)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", head)
    monkeypatch.setattr(memory_repo, "profile_keys_built_from", no_rows)
    monkeypatch.setattr(memory_repo, "redact_versions", no_rows)
    monkeypatch.setattr(memory_repo, "key_derivative_scrubs", no_rows)
    monkeypatch.setattr(memory_repo, "run_scrubs", no_counts)
    monkeypatch.setattr(memory_repo, "shared_copies", no_rows)
    monkeypatch.setattr(memory_repo, "purge_kind_records", purge)
    monkeypatch.setattr(memory_repo, "delete_llm_response_cache_by_key", zero)
    monkeypatch.setattr(memory_repo, "delete_code_answers_by_key", zero)
    monkeypatch.setattr(memory_repo, "delete_ask_precedents_by_key", zero)
    monkeypatch.setattr(curation, "_live_link_inputs", empty)
    monkeypatch.setattr(curation.webhooks, "announce", zero)
    monkeypatch.setattr("server.memory.app.definition_review.redact_candidates", none)
    monkeypatch.setattr("server.memory.app.link_suggestions.scrub_redacted", zero)
    monkeypatch.setattr("server.code.domain.index.repos.require_registry_read", lambda: None)

    entry = {"org": "acme", "memory_id": _MEMORY, "version": 10, "redaction_reason": reason}
    assert await restore_reconcile.replay_redaction(entry, "clickhouse") == "redacted"
    assert purged == purges


_OTHER_WRITER = "00000000-0000-0000-0000-0000000000b1"
_OTHER_NAMESPACE = "00000000-0000-0000-0000-0000000000b2"
_OTHER_SCHEMA = "00000000-0000-0000-0000-0000000000b3"
_OTHER_KEY = "00000000-0000-0000-0000-0000000000b4"
_CALLERS = "00000000-0000-0000-0000-0000000000b5"
_SCHEMA_ID = "00000000-0000-0000-0000-0000000000c1"


def _record_rows() -> list[str]:
    """The redacted record and the head's, and one record each of another writer,
    namespace, schema and key, and one a caller linked to a memory, in every record
    table; conflict rows name the redacted record as the prior and as the incoming
    record."""
    records = [
        # record id, namespace, schema, key, agent, first version, linked memory
        (_OLD, "team", "decision", _KEY, "agent-1", 11, "NULL"),
        (_NEW, "team", "decision", _KEY, "agent-1", 21, "NULL"),
        (_OTHER_WRITER, "team", "decision", _KEY, "agent-2", 12, "NULL"),
        (_OTHER_NAMESPACE, "other", "decision", _KEY, "agent-1", 11, "NULL"),
        (_OTHER_SCHEMA, "team", "hypothesis", _KEY, "agent-1", 11, "NULL"),
        (_OTHER_KEY, "team", "decision", "decision:storage:another", "agent-1", 11, "NULL"),
        (_CALLERS, "team", "decision", _KEY, "agent-1", 12, f"'{_MEMORY}'"),
    ]
    out = []
    for rid, ns, schema, key, agent, first, linked in records:
        fields = json.dumps(_fields("new" if rid == _NEW else "old"))
        # The mirror keeps each stamp; the current table holds the newest.
        for table, versions in (
            ("memory_records", (first + 8,)),
            ("memory_record_versions", (first, first + 8)),
        ):
            for version in versions:
                out.append(
                    f"INSERT INTO loom.{table} (record_id, org, namespace, schema_id, "
                    "schema_name, memory_key, memory_id, identity_agent, user_id, session_id, "
                    f"record_json, version) VALUES ('{rid}', 'acme', '{ns}', '{_SCHEMA_ID}', "
                    f"'{schema}', '{key}', {linked}, '{agent}', 'u1', '-', '{fields}', {version})"
                )
        out.append(
            "INSERT INTO loom.memory_record_fields (org, namespace, schema_name, record_id, "
            f"field_name, field_type, value_string, version) VALUES ('acme', '{ns}', "
            f"'{schema}', '{rid}', 'outcome', 'string', 'old', {first})"
        )
    for prior, incoming, ns in (
        (_OLD, _NEW, "team"),
        (_OTHER_WRITER, _OLD, "team"),
        (_OTHER_WRITER, _NEW, "team"),
        (_OLD, _NEW, "other"),
    ):
        out.append(
            "INSERT INTO loom.memory_record_conflicts (org, namespace, schema_name, "
            "memory_key, field_name, prior_value, incoming_value, prior_record_id, "
            f"incoming_record_id) VALUES ('acme', '{ns}', 'decision', '{_KEY}', 'outcome', "
            f"'old', 'new', '{prior}', '{incoming}')"
        )
    # Proposals: two versions of one built on the redacted record, and one each built on
    # the head's record, in another namespace and under another key.
    for proposal, ns, key, base, version in (
        ("p1", "team", _KEY, _OLD, 1),
        ("p1", "team", _KEY, _OLD, 2),
        ("p2", "team", _KEY, _NEW, 1),
        ("p3", "other", _KEY, _OLD, 1),
        ("p4", "team", "decision:storage:another", _OLD, 1),
    ):
        out.append(
            "INSERT INTO loom.decision_proposals (org, namespace, agent, memory_key, "
            "proposal_id, base_record_id, record_json, said_at, doc_namespace, source_uri, "
            f"state, version) VALUES ('acme', '{ns}', 'agent-1', '{key}', '{proposal}', "
            f"'{base}', '{json.dumps(_fields('new'))}', '2026-12-01 00:00:00', 'docs', "
            f"'https://example.com/{proposal}', 'pending', {version})"
        )
    return out


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_record_read_and_each_purge_select_the_writers_records_of_the_key() -> None:
    """The statements run on the tables as the schema declares them. The read returns the
    writer's records of the key of the named kinds with their first stamps, fields and
    schema, never another writer's, namespace's, kind's or key's, and never one a caller wrote with
    a `memory_id` (`decision.record` sets none). Each purge selects every row of the
    named record and no other row; the conflict purge takes a row that names the record
    on either side, in this namespace only, and the proposal purge every version of a
    proposal of the key built on it."""
    tables = [
        ddl("memory_records"),
        ddl("memory_record_versions"),
        ddl("memory_record_fields"),
        ddl("memory_record_conflicts"),
        ddl("decision_proposals"),
    ]
    ch = LocalCH(*tables, *_record_rows())

    found = await redaction.kind_records(_IDENTITY, ["decision"], ch=ch)
    assert [(r.record_id, r.first_version) for r in found] == [(_OLD, 11), (_NEW, 21)]
    assert json.loads(found[0].record_json) == _fields("old")
    assert {r.schema for r in found} == {"decision"}
    other = await redaction.kind_records(_IDENTITY, ["hypothesis"], ch=ch)
    assert [(r.record_id, r.schema) for r in other] == [(_OTHER_SCHEMA, "hypothesis")]

    selected = {}
    for scrub in redaction.kind_record_scrubs("acme", "team", _KEY, [_OLD], ["decision"]):
        row = await ch.query_one(scrub.count_sql(), scrub.params)
        selected[scrub.table] = int(row["n"])
        every = await ch.query_one(f"SELECT count() AS n FROM {scrub.table}")
        assert int(every["n"]) > selected[scrub.table]
    assert selected == {
        "loom.memory_records": 1,
        "loom.memory_record_fields": 1,
        "loom.memory_record_conflicts": 2,
        "loom.decision_proposals": 2,
        "loom.memory_record_versions": 2,
    }
