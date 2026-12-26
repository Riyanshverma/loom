"""Keeping and offering proven queries: an answer keeps one shared record per statement
shape of each live source it cited, written through the memory write path as its asker,
under the label `memory.set` computes, with the server's reserved trace, a key already
kept counting as kept, and no statement text in a log line; nothing is kept before every
live process runs the migration, for an asker who may not write the namespace, under a
label that names a person or a namespace or that is refused, from a source that is gone
or not ClickHouse, or from an answer that read a mirror, more than
one namespace, for a narrowed audience, another namespace's text, stored content, or a
live result read as one person or for an operation's own audience; and a refusal offers
at most three records of the same registration over the tables it names, the store order
kept, a record of another value or registration, classed `high`, or under a label the
reader does not hold left out, and notes as served only those its bounded rewrite lists."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Coroutine, Iterable, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.assistant.app import runtime
from server.auth.bot_flags import BotFlags
from server.auth.context import current_auth, set_current_auth
from server.auth.jwt import AuthInfo
from server.core import label_scope, naming
from server.core.ch import current_query_tag, query_tag
from server.core.label_scope import LabelScope
from server.live.app import proven
from server.live.domain import digests
from server.live.domain.model import Operation, Registration, SourceRow, Spec
from server.live.domain.proven import (
    EXAMPLE_KEYS_READ,
    EXAMPLES_MAX,
    CitedStatement,
    record_key,
    run_tag,
)
from server.live.domain.sqltext import parameterize
from server.live.store import proven as proven_store
from server.memory import store as memory_store
from server.memory.app import query as memory_query
from server.memory.domain.labels import LabelSet
from server.operations.base import Role
from tests.fixtures.live.clickhouse import ch_operation
from tests.unit._proven_rows import NAME, NS, RUN, proven_value, source_row
from tests.unit.ch_fake import RecordingCH

SQL = "SELECT sku, count() AS n FROM shop.orders WHERE status = 'paid' GROUP BY sku"
# What the answer of `_keep` read: the cited statement's source alone.
READS = frozenset({f"{NS}/{NAME}"})


def _cited(sql: str = SQL, name: str = NAME) -> CitedStatement:
    return CitedStatement(
        namespace=NS,
        source_name=name,
        sql=sql,
        statement_digest=digests.statement_digest(sql),
        columns=(("sku", "String"), ("n", "UInt64")),
        as_of=datetime(2026, 11, 2, 10, tzinfo=UTC),
    )


def _keep(*statements: CitedStatement, reads: Iterable[str] = READS) -> None:
    asyncio.run(proven.keep("acme", RUN, list(statements), reads))


class _World:
    def __init__(self) -> None:
        self.ready = True
        self.sources: dict[str, SourceRow] = {NAME: source_row()}
        # The approved operations of each source, by name.
        self.operations: dict[str, dict[str, Operation]] = {}
        self.writes: list[Any] = []
        self.written_as: list[dict[str, Any]] = []
        self.refusal: Exception | None = None
        self.counted: list[tuple[str, int]] = []
        self.reach_asked: list[tuple[str, str, Role]] = []
        self.noted: list[tuple[str, str, str, list[str]]] = []
        # The label `memory.set` computes for the asker's write, or the refusal of it.
        self.label = LabelSet((), (), "person", "person")
        self.label_refusal: Exception | None = None
        self.labelled: list[tuple[str, str, str]] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    w = _World()

    async def fleet_at_cached(migration: int) -> bool:
        return w.ready

    async def row(org: str, namespace: str, name: str, **_: Any) -> SourceRow | None:
        return w.sources.get(name)

    async def active_spec(reg: Registration) -> Spec | None:
        found = w.operations.get(reg.source_name)
        return None if found is None else Spec("spec-1", reg.namespace, reg.source_name, found)

    async def handle_memory_set(write: Any, **kw: Any) -> Any:
        w.writes.append(write)
        w.written_as.append(kw)
        if w.refusal is not None:
            raise w.refusal
        return SimpleNamespace()

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        """The gate's answer for the bound asker's own roles; a writer when none is bound."""
        w.reach_asked.append((org, namespace, role))
        asker = current_auth()
        return asker is None or any(r.value >= role.value for r in asker.roles)

    async def label_for_write(ctx: Any, declared: Any) -> LabelSet:
        w.labelled.append((ctx.org, ctx.target, ctx.op.name))
        if w.label_refusal is not None:
            raise w.label_refusal
        return w.label

    def record(*, result: str, n: int = 1) -> None:
        w.counted.append((result, n))

    def note_shared_served(op: str, org: str, namespace: str, rows: list[Any]) -> None:
        w.noted.append((op, org, namespace, [r.memory_key for r in rows]))

    monkeypatch.setattr(proven.instances, "fleet_at_cached", fleet_at_cached)
    # `registrations.head` reads the registration through `row`.
    monkeypatch.setattr(proven.registrations, "row", row)
    monkeypatch.setattr(proven.registrations, "active_spec", active_spec)
    monkeypatch.setattr(proven, "handle_memory_set", handle_memory_set)
    monkeypatch.setattr(proven.labels, "label_for_write", label_for_write)
    monkeypatch.setattr(proven.authz, "row_reach", row_reach)
    monkeypatch.setattr(proven.metrics, "record_live_proven", record)
    monkeypatch.setattr(proven, "note_shared_served", note_shared_served)
    yield w
    set_current_auth(None)


def test_a_cited_statement_is_kept_as_a_shared_record_with_the_server_s_trace(
    world: _World,
) -> None:
    _keep(_cited())
    (write,) = world.writes
    shape = parameterize(SQL)
    assert shape is not None
    assert (write.org, write.namespace, write.agent, write.user_id, write.session_id) == (
        "acme",
        NS,
        "-",
        "-",
        "-",
    )
    assert write.memory_key == record_key(NAME, shape.shape, RUN)
    assert (write.memory_type, write.source_class, write.if_match_sha256) == (
        "proven_query",
        "derived",
        "absent",
    )
    assert write.tags == ["live-source:orders", "live-table:shop.orders"]
    assert write._trace == f"live.proven:{run_tag(RUN)}"
    # The label `memory.set` computes for the asker's write in the request, computed once.
    assert world.labelled == [("acme", NS, "memory.set")]
    assert write._label is world.label and world.written_as == [{}]
    assert world.reach_asked == [("acme", NS, Role.WRITER)]
    assert write.value == {
        "statement": (
            "SELECT sku, count() AS n FROM shop.orders WHERE status = {p1:String} GROUP BY sku"
        ),
        "params": [{"name": "p1", "type": "String"}],
        "example": {"p1": "paid"},
        "statement_digest": digests.statement_digest(SQL),
        "shape": shape.shape,
        "tables": ["shop.orders"],
        "registration": f"{NS}/{NAME}",
        "source_id": "src-1",
        "engine": "clickhouse",
        "columns": [["sku", "String"], ["n", "UInt64"]],
        "as_of": "2026-11-02T10:00:00Z",
        "run": run_tag(RUN),
    }
    assert world.counted == [("kept", 1)]


def test_one_answer_keeps_one_record_per_shape_and_a_retry_finds_it_kept(world: _World) -> None:
    other_value = SQL.replace("'paid'", "'open'")
    _keep(_cited(), _cited(other_value))
    assert len(world.writes) == 1
    world.refusal = HTTPException(409, detail={"code": "PRECONDITION_FAILED"})
    _keep(_cited())
    assert world.counted == [("kept", 1), ("kept", 1)]


@pytest.mark.parametrize(
    ("change", "sql"),
    [
        ({"deleted": True}, SQL),
        ({"engine": "postgres"}, SQL),
        # Not a query, and a query of no table of the source.
        ({}, "DESCRIBE TABLE shop.orders"),
        ({}, "SELECT 1 FROM system.one"),
    ],
)
def test_a_statement_with_no_record_to_keep_is_skipped(
    world: _World, change: dict[str, Any], sql: str
) -> None:
    world.sources[NAME] = source_row(**change)
    _keep(_cited(sql))
    assert world.writes == [] and world.counted == [("skipped", 1)]


def test_a_source_that_is_gone_or_a_refused_write_skips_and_a_failed_store_never_raises(
    world: _World,
) -> None:
    _keep(_cited(name="gone"))
    world.refusal = HTTPException(422, detail={"code": "VALUE_TOO_LARGE"})
    _keep(_cited())
    world.refusal = HTTPException(503, detail={"code": "BACKEND_UNAVAILABLE"})
    _keep(_cited())
    assert world.counted == [("skipped", 1), ("skipped", 1)]


@pytest.mark.parametrize(
    "entries",
    [("user:ana@example.com/claude",), ("finance",)],
    ids=["person", "namespace"],
)
def test_a_record_whose_label_names_a_person_or_a_namespace_writes_nothing(
    world: _World, entries: tuple[str, ...]
) -> None:
    """Fails when a record whose label names a person's entry or a namespace is written:
    `memory.set` stores it in the namespace's derived shadow, a person's under their
    handle, where the candidates read never finds it, so it would be kept for no
    refusal."""
    world.label = dataclasses.replace(world.label, entries=entries)
    _keep(_cited())
    assert world.labelled == [("acme", NS, "memory.set")]
    assert world.writes == [] and world.counted == [("skipped", 1)]


def test_a_refused_label_writes_nothing_and_a_failed_label_read_never_raises(
    world: _World,
) -> None:
    world.label_refusal = HTTPException(422, detail={"code": "LABEL_TOO_WIDE"})
    _keep(_cited())
    world.label_refusal = HTTPException(503, detail={"code": "BACKEND_UNAVAILABLE"})
    _keep(_cited())
    assert world.writes == [] and world.counted == [("skipped", 1)]


@pytest.mark.parametrize(
    "asker",
    [
        AuthInfo(
            subject="ana@example.com",
            org="acme",
            namespaces=(NS,),
            roles=(Role.VIEWER,),
            is_service_account=False,
        ),
        # A read-only bot's token, every role of which `verify_token` serves at viewer.
        AuthInfo(
            subject="sa:reporter",
            org="acme",
            namespaces=(NS,),
            roles=(Role.VIEWER,),
            is_service_account=True,
            bot_flags=BotFlags(read_only=True),
        ),
    ],
    ids=["viewer", "read-only-bot"],
)
def test_an_asker_who_may_only_read_the_namespace_keeps_nothing(
    world: _World, asker: AuthInfo
) -> None:
    """Fails when an asker whose own `memory.set` there is refused writes a record every
    reader of the namespace recalls."""
    set_current_auth(asker)
    _keep(_cited())
    assert world.reach_asked == [("acme", NS, Role.WRITER)]
    assert world.writes == [] and world.counted == [("skipped", 1)]


def test_nothing_is_kept_before_every_live_process_runs_the_migration(world: _World) -> None:
    world.ready = False
    _keep(_cited())
    assert world.writes == [] and world.counted == []


@pytest.mark.parametrize(
    ("read", "kept"),
    [
        # Another source read as its registration, and its operation for every reader.
        (f"{NS}/events", True),
        (f"{NS}/events/daily", True),
        # A source of one person's own account, one read as a person, and an operation of
        # the first.
        (f"{NS}/mine", False),
        (f"{NS}/theirs", False),
        (f"{NS}/mine/daily", False),
        # An operation sent with a person's credential from a source read as its
        # registration.
        (f"{NS}/events/inbox", False),
        # An operation with an audience of its own.
        (f"{NS}/events/admins", False),
        # What cannot be told: an operation not approved now, a source gone, a composite
        # route, and a call that names no address.
        (f"{NS}/events/gone", False),
        (f"{NS}/removed", False),
        (f"{NS}/composite/daily", False),
        ("", False),
    ],
)
def test_an_answer_that_read_a_live_result_only_some_readers_read_keeps_nothing(
    world: _World, read: str, kept: bool
) -> None:
    """Fails when an answer that also read rows as one person, or for an operation's own
    audience, keeps a record every reader of the namespace recalls: the model could copy
    what those rows held into the statement's literals."""
    world.sources |= {
        "events": source_row(source_name="events"),
        "mine": source_row(source_name="mine", credential_mode="connected"),
        "theirs": source_row(source_name="theirs", credential_mode="obo"),
        "removed": source_row(source_name="removed", deleted=True),
    }
    world.operations = {
        "events": {
            "daily": ch_operation(),
            "inbox": dataclasses.replace(ch_operation("inbox"), credential_mode="connected"),
            "admins": ch_operation("admins", audience=("role:admin",)),
        },
        "mine": {"daily": ch_operation()},
    }
    _keep(_cited(), reads={f"{NS}/{NAME}", read})
    assert len(world.writes) == int(kept)
    assert world.counted == [("kept", 1) if kept else ("skipped", 1)]


def test_a_statement_on_a_source_of_one_person_s_account_is_never_kept(world: _World) -> None:
    """Fails when the cited statement itself ran on a source that reads one person's
    account: its literals may be values only that person reads."""
    world.sources[NAME] = source_row(credential_mode="connected")
    _keep(_cited(), _cited(SQL.replace("'paid'", "'open'")))
    assert world.writes == [] and world.counted == [("skipped", 2)]


def _cited_pair() -> tuple[dict[str, Any], dict[str, Any]]:
    request = {"source": f"{NS}/{NAME}", "sql": SQL}
    reply = {
        "op": f"{NS}/{NAME}",
        "generated": True,
        "status": "ok",
        "statement_digest": digests.statement_digest(SQL),
    }
    return request, reply


def _receipt(op: str) -> Any:
    return SimpleNamespace(op=op)


@pytest.mark.parametrize(
    ("ticket", "carried", "ops", "kept"),
    [
        # One namespace, no mirror, live results alone and an op that holds no content.
        ({}, set(), ("live.query", "insights.catalog"), True),
        ({"mirrored": True}, set(), ("live.query",), False),
        ({"members": (NS, "acme-docs")}, set(), ("live.query",), False),
        # An answer for an audience narrower than the asker's, whose conversation the
        # namespace's other readers do not see; one that narrows nothing keeps.
        ({"answer_reach": SimpleNamespace(narrowed=True)}, set(), ("live.query",), False),
        ({"answer_reach": SimpleNamespace(narrowed=False)}, set(), ("live.query",), True),
        # A result that held another namespace's text, or the text of none.
        ({}, {("acme", "acme-docs")}, ("live.query",), False),
        ({}, {("acme", "")}, ("live.query",), False),
        ({}, {("acme", NS)}, ("live.query",), True),
        # A read of stored content, which may serve a row of one user or one audience.
        ({}, set(), ("live.query", "memory.search"), False),
        ({}, set(), ("live.query", "knowledge.search"), False),
        ({}, set(), ("live.query", "code.read_file"), False),
    ],
)
def test_an_answer_keeps_records_only_when_it_read_nothing_beyond_its_namespace(
    ticket: dict[str, Any], carried: set[tuple[str, str]], ops: tuple[str, ...], kept: bool
) -> None:
    """Fails when an answer whose statements could quote text a namespace's readers do not
    all read keeps a record every reader of the namespace recalls."""
    base = {"org": "acme", "namespace": NS, "mirrored": False, "members": (NS,)}
    held = SimpleNamespace(**(base | {"answer_reach": None} | ticket))
    state = SimpleNamespace(carried=carried, receipts=[_receipt(op) for op in ops])
    assert runtime._may_keep_proven(held, state) is kept  # type: ignore[arg-type]
    assert runtime._may_keep_proven(held, None) is False  # type: ignore[arg-type]


def test_a_kept_answer_keeps_its_cited_statements_after_it_with_what_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the keep task is not handed the address of every live call of the answer
    that read rows, which decide whether it keeps anything."""
    started: list[str] = []
    kept: list[tuple[str, list[str], frozenset[str]]] = []
    cited: list[list[tuple[dict[str, Any], dict[str, Any]]]] = [[_cited_pair()], []]

    async def keep(org: str, run_id: str, statements: Any, reads: frozenset[str]) -> None:
        kept.append((run_id, [s.sql for s in statements], reads))

    def deferred(coro: Coroutine[Any, Any, Any], *, name: str) -> None:
        started.append(name)
        asyncio.run(coro)

    monkeypatch.setattr(runtime.live_proven, "keep", keep)
    monkeypatch.setattr(runtime, "create_deferred_task", deferred)
    monkeypatch.setattr(runtime.evidence, "cited_live_calls", lambda *_: cited.pop(0))
    _, reply = _cited_pair()
    receipts = [
        SimpleNamespace(
            op="live.query",
            result={
                "calls": [reply, {"op": f"{NS}/tickets/open", "status": "ok"}],
            },
        ),
        SimpleNamespace(op="live.query", result={"calls": [{"op": "x/y", "status": "refused"}]}),
        SimpleNamespace(op="insights.catalog", result={"calls": [{"op": "a/b", "status": "ok"}]}),
    ]
    ticket = SimpleNamespace(org="acme", namespace=NS, mirrored=False, members=(NS,))
    runtime._keep_proven(ticket, RUN, receipts, [])  # type: ignore[arg-type]
    # No ad hoc statement cited: nothing to keep.
    runtime._keep_proven(ticket, RUN, receipts, [])  # type: ignore[arg-type]
    assert started == ["live.proven.keep"]
    assert kept == [(RUN, [SQL], {f"{NS}/{NAME}", f"{NS}/tickets/open"})]


def test_no_statement_literal_table_or_run_reaches_the_log(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """The kept value holds the statement's literals: a log line names only the outcome."""
    caplog.set_level(logging.DEBUG)
    _keep(_cited())
    world.refusal = HTTPException(422, detail={"code": "VALUE_TOO_LARGE"})
    _keep(_cited())
    world.refusal = None
    _keep(_cited(name="gone"), _cited("SELECT 1 FROM system.one"))
    world.sources[NAME] = source_row(deleted=True)
    _keep(_cited())
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "proven query kept" in text and "VALUE_TOO_LARGE" in text
    assert "not every reader of its namespace reads" in text
    for secret in ("paid", "shop.orders", "status", RUN, run_tag(RUN), "SELECT"):
        assert secret not in text


def _record(key: str, value: dict[str, Any], namespace: str = NS) -> Any:
    return SimpleNamespace(memory_key=key, value=value, namespace=namespace)


def test_a_refusal_offers_the_registration_s_records_in_the_store_s_order(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[Any, ...]] = []
    held = {
        "k1": _record("k1", proven_value()),
        "k2": _record("k2", proven_value(source_id="src-0")),  # an earlier registration's
        "k3": _record("k3", {"note": "not a proven query"}),
        "k5": _record("k5", proven_value(example={"p1": 9})),
        "k6": _record("k6", proven_value(example={"p1": 6})),
        "k7": _record("k7", proven_value(example={"p1": 5})),
        # A head the row read found in the namespace's shadow.
        "k8": _record("k8", proven_value(example={"p1": 8}), naming.shadow_of(NS)),
    }

    async def example_keys(
        org: str, ns: str, name: str, source_id: str, tags: list[str], **_: Any
    ) -> list[str]:
        asked.append((org, ns, name, source_id, tags))
        return ["k8", "k5", "k1", "k2", "k3", "k4", "k6", "k7"]

    async def shared_rows(org: str, ns: str, keys: list[str]) -> list[Any]:
        return [held[k] for k in keys if k in held]

    monkeypatch.setattr(proven.store, "example_keys", example_keys)
    monkeypatch.setattr(proven, "shared_rows", shared_rows)
    offered = asyncio.run(proven.examples(source_row(), ["shop.orders"]))
    assert [(r.memory_key, q.memory_key, q.example) for r, q in offered] == [
        ("k5", "k5", {"p1": 9}),
        ("k1", "k1", {"p1": 7}),
        ("k6", "k6", {"p1": 6}),
    ]
    assert asked == [("acme", NS, NAME, "src-1", ["live-table:shop.orders"])]
    # Nothing is served before a refusal lists them.
    assert world.counted == [] and world.noted == []
    # No table of the source named: no read.
    assert asyncio.run(proven.examples(source_row(), [])) == [] and len(asked) == 1


def test_only_the_records_a_bounded_rewrite_lists_are_served(world: _World) -> None:
    """Fails when a record the rewrite's bound left out is noted as served, receipted or
    counted as returned: the caller never read it."""
    offered = [(_record(k, proven_value()), SimpleNamespace(memory_key=k)) for k in "abc"]
    listed = {"proven_queries": [{"memory_key": "a"}, {"memory_key": "b"}]}
    proven.note_served(source_row(), offered, listed)  # type: ignore[arg-type]
    assert world.noted == [("live.query", "acme", NS, ["a", "b"])]
    assert world.counted == [("returned", 2)]
    # A rewrite that lists none, or has no proven queries, serves none.
    proven.note_served(source_row(), offered, {"proven_queries": []})  # type: ignore[arg-type]
    proven.note_served(source_row(), offered, {"text": "x"})  # type: ignore[arg-type]
    assert len(world.noted) == 1 and len(world.counted) == 1


def test_a_store_that_fails_offers_none(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def example_keys(*_: Any, **__: Any) -> list[str]:
        raise RuntimeError("store down")

    monkeypatch.setattr(proven.store, "example_keys", example_keys)
    assert asyncio.run(proven.examples(source_row(), ["shop.orders"])) == []


def test_the_examples_read_under_the_request_s_tag_and_their_step_s(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read leaves the request's tag as it found it: a later statement of the request
    carries the request's alone."""
    tags: list[str] = []

    async def example_keys(*_: Any, **__: Any) -> list[str]:
        tags.append(current_query_tag())
        return ["k1"]

    async def shared_rows(org: str, ns: str, keys: list[str]) -> list[Any]:
        tags.append(current_query_tag())
        return [_record("k1", proven_value())]

    monkeypatch.setattr(proven.store, "example_keys", example_keys)
    monkeypatch.setattr(proven, "shared_rows", shared_rows)
    with query_tag("live.query req-1"):
        assert len(asyncio.run(proven.examples(source_row(), ["shop.orders"]))) == 1
        assert current_query_tag() == "live.query req-1"
    assert tags == ["live.query req-1 live.proven.examples"] * 2


def test_the_candidates_read_takes_the_registration_s_records_with_room_for_look_alikes() -> None:
    """Fails when a live source of the same name that was removed, or a record whose value
    is not a proven query's, takes the places of the registration's own: the read leaves
    out the removed one's before it keeps one per shape, and reads more than a refusal
    offers."""
    ch = RecordingCH().on("FROM loom.memory", [{"memory_key": "k1"}])
    keys = asyncio.run(
        proven_store.example_keys("acme", NS, NAME, "src-1", ["live-table:shop.orders"], ch=ch)  # type: ignore[arg-type]
    )
    assert keys == ["k1"]
    (read,) = ch.calls
    assert "AND JSONExtractString(value, 'source_id') = {source_id:String}" in read.sql
    assert read.sql.index("source_id") < read.sql.index("LIMIT 1 BY")
    assert read.params["source_id"] == "src-1"
    assert read.params["limit"] == EXAMPLE_KEYS_READ > EXAMPLES_MAX


def test_the_candidates_read_leaves_out_a_record_the_reader_s_label_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the candidates' read takes a namespace term of its own instead of the
    request's label condition, or reads the namespace's shadow: a record whose label the
    reader does not hold would take its shape's place, and a shadow record would be
    offered under a read receipt naming the source's namespace."""
    entry = "finance#0:default_label"
    shadow = naming.shadow_of(NS)

    async def hiding(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(
            targets=targets,
            unheld={t: (entry,) for t in targets or ()},
            shadows={naming.shadow_of(t): (7,) for t in targets or ()},
        )

    monkeypatch.setattr(label_scope, "_loader", hiding)
    ch = RecordingCH().on("FROM loom.memory", [])
    asyncio.run(
        proven_store.example_keys("acme", NS, NAME, "src-1", ["live-table:shop.orders"], ch=ch)  # type: ignore[arg-type]
    )
    (read,) = ch.calls
    assert "namespace = {ns:String}" not in read.sql
    assert "hasAny(reach_removed" in read.sql
    assert read.sql.index("reach_removed") < read.sql.index("LIMIT 1 BY")
    bound = list(read.params.values())
    assert NS in bound and [entry] in bound and shadow not in bound


def test_a_record_classed_high_is_never_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an offer reads a `high` record into a model's context: the candidates'
    read leaves them out, and so does the read of their rows."""
    ch = RecordingCH().on("FROM loom.memory", [{"memory_key": "k1"}])
    keys = asyncio.run(
        proven_store.example_keys("acme", NS, NAME, "src-1", ["live-table:shop.orders"], ch=ch)  # type: ignore[arg-type]
    )
    assert keys == ["k1"]
    assert "AND sensitivity != 'high'" in ch.calls[0].sql
    asked: list[dict[str, Any]] = []

    async def get_many_by_keys(identity: Any, keys: list[str], **kw: Any) -> list[Any]:
        asked.append({"identity": identity, "keys": keys, **kw})
        return []

    monkeypatch.setattr(memory_store, "get_many_by_keys", get_many_by_keys)
    monkeypatch.setattr(memory_query, "request_scope", lambda: "scope")
    assert asyncio.run(memory_query.shared_rows("acme", NS, ["k1"])) == []
    (read,) = asked
    assert read["exclude_high_sensitivity"] is True and read["scope"] == "scope"
    assert (read["identity"].agent, read["identity"].user_id, read["identity"].session_id) == (
        "-",
        "-",
        "-",
    )
