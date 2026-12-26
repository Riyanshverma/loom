"""`privacy_remove` under the Postgres authority: a call that names an address with a head
above the row its facts read answered, or a head and no row there, is refused whole with
`HeadMoved` (409) before it writes a record, a tombstone or an audit row."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

import pytest

from server.core import ch_params, pg
from server.core.hashing import sha256_text
from server.knowledge.app import document_removals as app
from server.knowledge.app import document_state, removal_requests
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.removal_audit import REMOVED
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import document_removals as store
from server.knowledge.store import documents, pg_documents
from server.knowledge.store.pg_documents import HeadMoved, HeadUnpublished
from tests.unit.test_document_removals import (
    ACTOR,
    DOC_A,
    DOC_B,
    NS,
    ORG,
    RULE,
    _head,
    _Holds,
    _remove,
    _World,
)
from tests.unit.test_document_removals import world as world  # the fixture

ONE, TWO = "doc://made-up/one", "doc://made-up/two"
# A recording's transcript and the address of its summary (`summary_address`).
TRANSCRIPT = "https://api.zoom.us/v2/meetings/rec1/recordings"
SUMMARY = "https://api.zoom.us/v2/meetings/rec1/meeting_summary"
CALLS = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="calls",
    kind="recording",
    source_id="id-calls",
    config={"provider": "zoom", "ids": ["85746065432"]},
)
# The real facts read: the `world` fixture puts a stand-in in its place.
_HEAD_FACTS = document_state.head_facts


class _HeadRead:
    """`writes.unpublished_head`: keeps each `read` it is handed and answers `kept` for
    a list that names it. Every read names `scope`, an org and a namespace. `refusal`
    stands in for `writes.head_refusal`: `kept` is a head the facts read leaves out, or
    with `moved` one a write committed since that read."""

    def __init__(self, kept: str | None, scope: tuple[str, str] = (ORG, NS)) -> None:
        self.kept, self.scope = kept, scope
        self.reads: list[dict[str, int]] = []
        self.moved = False

    async def __call__(self, org: str, namespace: str, read: dict[str, int]) -> str | None:
        assert (org, namespace) == self.scope
        self.reads.append(dict(read))
        return self.kept if self.kept in read else None

    async def refusal(self, org: str, namespace: str, uri: str) -> HeadMoved:
        assert (org, namespace, uri) == (*self.scope, self.kept)
        return HeadMoved(uri) if self.moved else HeadUnpublished(uri)


@pytest.fixture
def settled(monkeypatch: pytest.MonkeyPatch) -> list[list[Removal]]:
    """The records each call of `removal_requests.after_removals` was handed."""
    seen: list[list[Removal]] = []

    async def after_removals(org: str, ns: str, removals: Sequence[Removal]) -> int:
        seen.append(list(removals))
        return 0

    monkeypatch.setattr(removal_requests, "after_removals", after_removals)
    return seen


def _head_read(
    monkeypatch: pytest.MonkeyPatch, kept: str | None, scope: tuple[str, str] = (ORG, NS)
) -> _HeadRead:
    read = _HeadRead(kept, scope)
    monkeypatch.setattr(app.writes, "unpublished_head", read)
    monkeypatch.setattr(app.writes, "head_refusal", read.refusal)
    return read


class Unread(RuntimeError):
    """What `_unread_heads` raises: a head read that fails."""


def _unread_heads(monkeypatch: pytest.MonkeyPatch) -> None:
    """`writes.unpublished_head` raises `Unread`."""

    async def unread(org: str, namespace: str, read: dict[str, int]) -> str | None:
        raise Unread

    monkeypatch.setattr(app.writes, "unpublished_head", unread)


def _nothing_written(w: _World, settled: list[list[Removal]]) -> bool:
    return (w.rows, w.tombstoned, w.audits, settled) == ({}, [], [], [])


# Fails when the removal writes a record before it asks about the heads of its call.
@pytest.mark.parametrize(
    ("row", "version"),
    [
        (None, 0),
        (_head()._replace(version=7), 7),
        (_head(deleted=True)._replace(version=7), 7),
    ],
    ids=["no row", "a live row", "a deleted row"],
)
async def test_a_removal_is_refused_before_any_record_while_an_address_has_a_head_above_the_row_it_read(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    settled: list[list[Removal]],
    row: HeadFacts | None,
    version: int,
) -> None:
    read = _head_read(monkeypatch, ONE)
    world.heads = {TWO: _head(DOC_B)._replace(version=9)} | ({ONE: row} if row else {})
    with pytest.raises(HeadMoved) as refused:
        await _remove([ONE, TWO])
    assert (refused.value.source_uri, refused.value.status_code) == (ONE, 409)
    assert refused.value.to_detail()["reason"] == "head_unpublished"
    assert _nothing_written(world, settled)
    assert read.reads == [{ONE: version, TWO: 9}]


# Fails when the removal answers the reason of a head ClickHouse does not hold for a head
# a write committed after its facts read: it holds no claim across its two reads.
async def test_a_removal_refused_for_a_head_written_since_its_facts_read_keeps_the_answer_of_a_moved_head(
    world: _World, monkeypatch: pytest.MonkeyPatch, settled: list[list[Removal]]
) -> None:
    read = _head_read(monkeypatch, ONE)
    read.moved = True
    world.heads = {ONE: _head()._replace(version=7)}
    with pytest.raises(HeadMoved) as refused:
        await _remove([ONE])
    assert not isinstance(refused.value, HeadUnpublished)
    assert "reason" not in refused.value.to_detail()
    assert _nothing_written(world, settled)


# Fails when a refused call writes over the open record of its cause.
async def test_a_refused_removal_leaves_an_open_record_as_it_is(
    world: _World, monkeypatch: pytest.MonkeyPatch, settled: list[list[Removal]]
) -> None:
    world.heads = {ONE: _head()}
    written = await app.record_candidates(
        ORG, NS, [ONE], cause="rule", source=None, change_id="c1", deletes_at=None, decided=RULE
    )
    (before,) = world.records(ONE)
    assert (written, before["state"]) == (1, "candidate")
    world.heads = {}  # the facts read answers no row of the address
    _head_read(monkeypatch, ONE)
    with pytest.raises(HeadMoved):
        await _remove([ONE], cause="rule", change_id="c1", decided=RULE)
    assert world.records(ONE) == [before]
    assert (world.tombstoned, world.audits, settled) == ([], [], [])


# Fails when a refused call records a deferral for an address a hold covers, or the head
# read is asked only about the addresses no hold covers.
@pytest.mark.parametrize("kept", [ONE, TWO], ids=["the unheld address", "the held address"])
async def test_a_refused_removal_beside_a_hold_defers_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch, settled: list[list[Removal]], kept: str
) -> None:
    _head_read(monkeypatch, kept)
    world.heads = {TWO: _head(DOC_B)}
    with pytest.raises(HeadMoved) as refused:
        await _remove([ONE, TWO], held=_Holds({TWO: (7,)}))
    assert refused.value.source_uri == kept
    assert _nothing_written(world, settled)


# Fails when a head read that fails is taken as no head: the removal raises the read's
# error and writes nothing.
async def test_a_removal_raises_the_error_of_a_head_read_that_fails(
    world: _World, monkeypatch: pytest.MonkeyPatch, settled: list[list[Removal]]
) -> None:
    _unread_heads(monkeypatch)
    world.heads = {ONE: _head()}
    with pytest.raises(Unread):
        await _remove([ONE])
    assert _nothing_written(world, settled)


# Fails when `expected` is compared first: the call answers `moved` from a row that is
# not the address's head.
async def test_a_removal_is_refused_before_it_compares_expected(
    world: _World, monkeypatch: pytest.MonkeyPatch, settled: list[list[Removal]]
) -> None:
    _head_read(monkeypatch, ONE)
    world.heads = {ONE: _head(DOC_A)}
    with pytest.raises(HeadMoved) as refused:
        await _remove([ONE], expected={ONE: DOC_B})
    assert refused.value.source_uri == ONE
    assert _nothing_written(world, settled)


# Fails when the head read refuses a call no address of which has a head above its row,
# or is handed another version than the facts read answered.
async def test_a_removal_with_no_head_above_its_rows_goes_on(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _head_read(monkeypatch, None)
    gone, never = "doc://made-up/gone", "doc://made-up/never"
    world.heads = {
        ONE: _head()._replace(version=7),
        gone: _head(DOC_B, deleted=True)._replace(version=9),
    }
    result = await _remove([ONE, ONE, gone, never])
    assert (result.removed, result.deferred, result.moved) == ([ONE, gone], [], [])
    (rec,) = world.records(ONE)
    assert (rec["state"], rec["kind"], rec["cause"], rec["doc_id"]) == (
        "removed",
        "privacy",
        "retention",
        DOC_A,
    )
    assert [r["doc_id"] for r in world.records(gone)] == [DOC_B]
    assert world.records(never) == []
    assert world.tombstoned == [([ONE], app.REVIEW_ROUTE, ACTOR)]
    assert [(event, len(subjects)) for event, _, subjects in world.audits] == [(REMOVED, 2)]
    assert read.reads == [{ONE: 7, gone: 9, never: 0}]


# Fails when the heads of a call are read in one statement whatever its size: a list of
# long addresses is wider than one bound parameter.
async def test_a_removal_reads_the_heads_once_for_each_list_a_parameter_carries(
    world: _World, monkeypatch: pytest.MonkeyPatch, settled: list[list[Removal]]
) -> None:
    width = ch_params.FIELD_BYTES // 2 - 100
    first, second, third = (f"doc://made-up/{n}".ljust(width, "x") for n in "123")
    read = _head_read(monkeypatch, third)
    world.heads = {u: _head() for u in (first, second, third)}
    with pytest.raises(HeadMoved) as refused:
        await _remove([first, second, third])
    assert refused.value.source_uri == third
    assert [list(r) for r in read.reads] == [[first, second], [third]]
    assert _nothing_written(world, settled)


async def test_under_the_clickhouse_authority_a_removal_sends_no_head_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def document_heads(*_: Any, **__: Any) -> Any:
        raise AssertionError("a head read under the ClickHouse authority")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(documents, "document_heads", document_heads)
    world.heads = {ONE: _head()}
    result = await _remove([ONE, TWO])
    assert result.removed == [ONE]
    assert [r["state"] for r in world.records(ONE)] == ["removed"]
    assert world.tombstoned == [([ONE], app.REVIEW_ROUTE, ACTOR)]


async def test_a_repair_the_funnel_refuses_raises_and_leaves_its_records_removed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads = {ONE: _head(DOC_A), TWO: _head(DOC_B)}
    await _remove([ONE, TWO])
    records = [store.removal(r) for u in (ONE, TWO) for r in world.records(u)]
    world.audits.clear()

    async def bulk_delete(input: Any, *, review_route: str) -> None:
        raise HeadMoved(ONE)

    monkeypatch.setattr(app.writes, "handle_knowledge_bulk_delete", bulk_delete)
    with pytest.raises(HeadMoved) as refused:
        await app.tombstone_again(ORG, NS, records, actor=ACTOR, pass_id="p2")
    assert refused.value.source_uri == ONE
    assert world.audits == []
    assert [r["state"] for u in (ONE, TWO) for r in world.records(u)] == ["removed", "removed"]


class _Row(NamedTuple):
    """A ClickHouse row or a Postgres head of an address, as the store stand-ins hold it."""

    version: int
    doc_id: str
    deleted: bool = False
    owed: bool = False  # a head's delivery of this version is still owed to ClickHouse

    def facts(self, uri: str) -> dict[str, Any]:
        return {
            "source_uri": uri,
            "version": self.version,
            "superseded_at": datetime(2026, 11, 2, tzinfo=UTC) if self.deleted else None,
            "user_id": "-",
            "doc_id": self.doc_id,
            "revision": 3,
            "metadata": {},
            "tags": ["source:tracker"],
        }


class _Stores:
    """The four store reads under the real facts read and the real head read."""

    def __init__(self) -> None:
        self.heads: dict[str, _Row] = {}  # Postgres
        self.rows: dict[str, _Row] = {}  # ClickHouse
        self.committed_since = 0  # versions a write added to each head after the facts read
        # each read of the `purged` privacy removal records: the addresses it asked for
        self.records_asked: list[list[tuple[str, str, str]]] = []


@pytest.fixture
def stores(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Stores:
    """`privacy_remove` on the real `document_state.head_facts` and the real
    `writes.unpublished_head`, under the Postgres authority, over stand-ins for the store
    functions the two read. The read of the `purged` privacy removal records, which the
    facts read sends for a head still owed above ClickHouse's row, answers no record."""
    s = _Stores()

    async def purges(addresses: Sequence[tuple[str, str, str]], *, ch: Any = None) -> list[Any]:
        s.records_asked.append(list(addresses))
        return []

    async def heads(
        org: str, ns: str, uris: Sequence[str], *, columns: tuple[str, ...] = ()
    ) -> dict[str, pg_documents.Head]:
        assert (org, ns) == (ORG, NS)
        return {u: pg_documents.Head(h.facts(u), h.owed) for u, h in s.heads.items() if u in uris}

    async def head_hashes(
        org: str, ns: str, held: Mapping[str, int]
    ) -> dict[str, pg_documents.HeadHash]:
        assert (org, ns) == (ORG, NS)
        return {
            u: pg_documents.HeadHash(h.version + s.committed_since, h.deleted, "", "-", 3)
            for u, h in s.heads.items()
            if u in held
        }

    async def read(
        org: str, ns: str, uris: list[str], include_superseded: bool, *_: Any
    ) -> list[dict[str, Any]]:
        assert (org, ns) == (ORG, NS)
        return [
            r.facts(u)
            for u, r in s.rows.items()
            if u in uris and (include_superseded or not r.deleted)
        ]

    async def head_rows(
        ch: Any, org: str, ns: str, uris: list[str], deleted: bool
    ) -> dict[str, documents.DocumentHead]:
        assert (org, ns) == (ORG, NS)
        return {
            u: documents.DocumentHead(r.version, "", "-", 3, r.deleted)
            for u, r in s.rows.items()
            if u in uris and (deleted or not r.deleted)
        }

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(pg_documents, "head_hashes", head_hashes)
    monkeypatch.setattr(store, "purges", purges)
    monkeypatch.setattr(documents, "_read", read)
    monkeypatch.setattr(documents, "_head_rows", head_rows)
    monkeypatch.setattr(documents, "_default_client", lambda: object())
    monkeypatch.setattr(document_state, "head_facts", _HEAD_FACTS)
    return s


# Fails when the removal does not ask about a head the facts read left out.
@pytest.mark.parametrize(
    "row",
    [None, _Row(3, DOC_A, deleted=True), _Row(3, DOC_A)],
    ids=["no row", "an older deleted row", "an older live row"],
)
async def test_a_removal_is_refused_over_a_published_head_clickhouse_holds_no_row_of(
    world: _World, stores: _Stores, settled: list[list[Removal]], row: _Row | None
) -> None:
    stores.heads = {ONE: _Row(9, DOC_B), TWO: _Row(5, DOC_A)}
    stores.rows = {TWO: _Row(5, DOC_A)} | ({ONE: row} if row else {})
    with pytest.raises(HeadMoved) as refused:
        await _remove([ONE, TWO])
    assert (refused.value.source_uri, refused.value.status_code) == (ONE, 409)
    assert _nothing_written(world, settled)


# Fails when the head read refuses a head ClickHouse holds, or is owed, at its version,
# or when the facts read answers a head still owed above ClickHouse's row without asking
# once for the `purged` privacy removal records at its address.
@pytest.mark.parametrize(
    ("head", "row", "doc_id"),
    [
        (_Row(9, DOC_B, owed=True), None, DOC_B),
        (_Row(9, DOC_B, owed=True), _Row(3, DOC_A), DOC_B),
        (_Row(9, DOC_B), _Row(9, DOC_B), DOC_B),
        (_Row(5, DOC_A), _Row(9, DOC_B), DOC_B),
        (None, _Row(9, DOC_B), DOC_B),
    ],
    ids=[
        "a head still owed, no row",
        "a head still owed over an older row",
        "a head at the row's version",
        "a row above its head",
        "a row with no head",
    ],
)
async def test_a_removal_goes_on_where_the_facts_read_answered_the_head(
    world: _World, stores: _Stores, head: _Row | None, row: _Row | None, doc_id: str
) -> None:
    stores.heads = {ONE: head} if head else {}
    stores.rows = {ONE: row} if row else {}
    result = await _remove([ONE, TWO])
    assert (result.removed, result.deferred, result.moved) == ([ONE], [], [])
    assert [(r["state"], r["doc_id"]) for r in world.records(ONE)] == [("removed", doc_id)]
    assert world.records(TWO) == []
    assert world.tombstoned == [([ONE], app.REVIEW_ROUTE, ACTOR)]
    owed = head is not None and head.owed
    assert stores.records_asked == ([[(ORG, NS, sha256_text(ONE))]] if owed else [])


# Fails when a head one version above the row the facts read answered does not refuse
# the call: a write that commits between the two reads.
async def test_a_removal_is_refused_when_a_write_commits_between_its_two_reads(
    world: _World, stores: _Stores, settled: list[list[Removal]]
) -> None:
    stores.heads = {ONE: _Row(5, DOC_A)}
    stores.rows = {ONE: _Row(5, DOC_A)}
    stores.committed_since = 1
    with pytest.raises(HeadMoved) as refused:
        await _remove([ONE])
    assert refused.value.source_uri == ONE
    assert _nothing_written(world, settled)


def _no_live_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """`sources.copies_at` answers no live copy at any address."""

    async def copies_at(org: str, ns: str, tag: str, uris: list[str], **_: Any) -> dict[str, bool]:
        assert (org, ns, tag) == (ORG, NS, "source:calls")
        return {}

    monkeypatch.setattr(app.source_store, "copies_at", copies_at)


async def _remove_transcript() -> app.RemoveResult:
    return await _remove([TRANSCRIPT], source=CALLS, cause="rule", decided=RULE)


# Fails when a recording transcript's removal asks only about the summaries ClickHouse
# holds live: the transcript is removed while its summary's address has such a head.
@pytest.mark.parametrize(
    ("row", "version"),
    [(None, 0), (_head(DOC_B, deleted=True, version=7), 7)],
    ids=["no row", "a deleted row"],
)
async def test_a_recording_transcript_s_removal_is_refused_while_its_summary_s_address_has_a_head_above_the_row_it_read(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    settled: list[list[Removal]],
    row: HeadFacts | None,
    version: int,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    _no_live_summary(monkeypatch)
    read = _head_read(monkeypatch, SUMMARY)
    world.heads = {TRANSCRIPT: _head(version=5)} | ({SUMMARY: row} if row else {})
    with pytest.raises(HeadMoved) as refused:
        await _remove_transcript()
    assert (refused.value.source_uri, refused.value.status_code) == (SUMMARY, 409)
    assert _nothing_written(world, settled)
    assert read.reads == [{TRANSCRIPT: 5, SUMMARY: version}]


# The same over the real facts read and the real head read: a head that owes nothing at
# the summary's address, of which ClickHouse holds no row.
async def test_a_recording_transcript_s_removal_is_refused_over_a_published_head_clickhouse_holds_no_row_of_at_its_summary_s_address(
    world: _World, stores: _Stores, monkeypatch: pytest.MonkeyPatch, settled: list[list[Removal]]
) -> None:
    _no_live_summary(monkeypatch)
    stores.heads = {TRANSCRIPT: _Row(5, DOC_A), SUMMARY: _Row(9, DOC_B)}
    stores.rows = {TRANSCRIPT: _Row(5, DOC_A)}
    with pytest.raises(HeadMoved) as refused:
        await _remove_transcript()
    assert (refused.value.source_uri, refused.value.status_code) == (SUMMARY, 409)
    assert _nothing_written(world, settled)


# Fails when the summary's address of a transcript is removed, or recorded, with no live
# summary there, or when the removal is refused with no head above the rows it read.
@pytest.mark.parametrize(
    ("row", "version"),
    [(None, 0), (_head(DOC_B, deleted=True, version=7), 7)],
    ids=["nothing stored", "a published deleted row"],
)
async def test_a_recording_transcript_s_removal_takes_no_summary_s_address_without_a_live_summary(
    world: _World, monkeypatch: pytest.MonkeyPatch, row: HeadFacts | None, version: int
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    _no_live_summary(monkeypatch)
    read = _head_read(monkeypatch, None)
    world.heads = {TRANSCRIPT: _head(version=5)} | ({SUMMARY: row} if row else {})
    result = await _remove_transcript()
    assert (result.removed, result.deferred, result.moved) == ([TRANSCRIPT], [], [])
    assert world.records(SUMMARY) == []
    assert world.tombstoned == [([TRANSCRIPT], app.REVIEW_ROUTE, ACTOR)]
    assert [(event, len(subjects)) for event, _, subjects in world.audits] == [(REMOVED, 1)]
    assert read.reads == [{TRANSCRIPT: 5, SUMMARY: version}]


def _facts_reads(world: _World, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The addresses of each facts read the removal sends, over `world.heads`."""
    reads: list[list[str]] = []

    async def head_facts(org: str, ns: str, uris: Sequence[str]) -> dict[str, HeadFacts]:
        assert (org, ns) == (ORG, NS)
        reads.append(list(uris))
        return {u: world.heads[u] for u in uris if u in world.heads}

    monkeypatch.setattr(app.document_state, "head_facts", head_facts)
    return reads


# Fails when the facts read names the summary's address of a transcript under the
# ClickHouse authority, where no head is asked about: the address is read for nothing.
async def test_under_the_clickhouse_authority_a_recording_transcript_s_removal_reads_the_facts_of_the_transcript_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    _no_live_summary(monkeypatch)
    facts = _facts_reads(world, monkeypatch)
    world.heads = {TRANSCRIPT: _head(version=5)}
    result = await _remove_transcript()
    assert result.removed == [TRANSCRIPT] and world.records(SUMMARY) == []
    assert facts == [[TRANSCRIPT]]


# Fails when the facts read leaves out the summary's address of a transcript under the
# Postgres authority: the head question is then asked on no row of that address.
async def test_under_the_postgres_authority_a_recording_transcript_s_removal_reads_the_facts_of_its_summary_s_address_too(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    _no_live_summary(monkeypatch)
    facts = _facts_reads(world, monkeypatch)
    read = _head_read(monkeypatch, None)
    world.heads = {TRANSCRIPT: _head(version=5)}
    result = await _remove_transcript()
    assert result.removed == [TRANSCRIPT] and world.records(SUMMARY) == []
    assert facts == [[TRANSCRIPT, SUMMARY]]
    assert read.reads == [{TRANSCRIPT: 5, SUMMARY: 0}]
