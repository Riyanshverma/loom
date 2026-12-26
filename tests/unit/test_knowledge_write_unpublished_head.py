"""A text write or a delete of an address whose head ClickHouse does not hold, under the
Postgres authority: a read of the document leaves such a head out, so the write is
answered before it stores, embeds or inserts anything (409 `reason: "head_unpublished"`,
or a `conflict` for a write with `expected_revision`), and a delete carries the reason
only where the head is one that read leaves out."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import Any

import pytest

from server.core import errors, pg
from server.core.label_scope import LabelScope
from server.core.store import governance_outbox
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeBulkDeleteInput,
    KnowledgeDeleteInput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import screening
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import writes as kh
from server.knowledge.domain import mark_notes, screen, write_outcome
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import pg_documents
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.test_knowledge_bulk_entry_labels import calls as calls  # the fixture
from tests.unit.test_knowledge_write_claims import _Claimed

ONE = "doc://made-up/one"
TWO = "doc://made-up/two"
HEAD = 1_000  # the version of a head the read of the document leaves out
# The handlers as written, for a case that takes the label stand-ins of `calls`.
UPSERT, BULK_ADD = kh.handle_knowledge_upsert, kh.handle_knowledge_bulk_add

Op = Callable[..., Awaitable[Any]]


class _Kept(_Claimed):
    """`_Claimed` under the Postgres authority with `kept`, the heads a read of the
    document leaves out, each at its version: the reads of head facts answer them, the
    read of the document does not, and the commit refuses a write that read a lower
    version, as `pg_documents.commit` does. Any other source's head is at its row's
    version."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self.postgres = True
        monkeypatch.setattr(pg, "enabled", lambda: True)
        self.kept: dict[str, int] = {}
        self.commits = 0  # how many commits were sent
        self.head_reads = 0  # how many times the heads' versions were read

    async def head_versions(self, org: str, namespace: str, uris: Any) -> dict[str, int]:
        self.head_reads += 1
        rows = {u: self.documents[u].version for u in uris if u in self.documents}
        return rows | {u: self.kept[u] for u in uris if u in self.kept}

    async def document_heads(
        self, org: str, namespace: str, uris: list[str], **kw: Any
    ) -> dict[str, documents_repo.DocumentHead]:
        heads = await super().document_heads(org, namespace, uris, **kw)
        return heads | {
            u: documents_repo.DocumentHead(self.kept[u], "", "-", 0) for u in uris if u in self.kept
        }

    async def insert_many(self, rows: list[Any], **kw: Any) -> int:
        self.commits += 1
        for row in rows:
            uri = row["source_uri"]
            if self.kept.get(uri, 0) > kw["over"].get(uri, 0):
                raise HeadMoved(uri)
        return await super().insert_many(rows, **kw)

    def counts(self) -> tuple[int, int, int]:
        """Texts the embedder received, chunk rows inserted, own chunk versions retired."""
        return len(self.embedder.texts), len(self.chunks), len(self.own_retirements)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Kept:
    return _Kept(monkeypatch)


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The governance records a removal writes."""
    written: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], **_: Any) -> None:
        written.extend(rows)

    monkeypatch.setattr(governance_outbox, "insert_pg", insert)
    monkeypatch.setattr(governance_outbox, "insert_ch", insert)
    return written


async def _upsert(content: str = "new text", uri: str = ONE, **more: Any) -> Any:
    body = KnowledgeUpsertInput(
        org="org-a", namespace="a", source_uri=uri, content=content, title="T", **more
    )
    return await kh.handle_knowledge_upsert(body)


async def _add(content: str = "new text", uri: str = ONE, **more: Any) -> Any:
    body = KnowledgeAddInput(
        org="org-a", namespace="a", source_uri=uri, content=content, title="T", **more
    )
    return await kh.handle_knowledge_add(body)


async def _bulk_add(*entries: dict[str, Any]) -> Any:
    body = KnowledgeBulkAddInput(org="org-a", namespace="a", entries=list(entries))
    return await kh.handle_knowledge_bulk_add(body)


def _entry(uri: str, content: str, **more: Any) -> dict[str, Any]:
    return {"source_uri": uri, "content": content, "title": "T", **more}


async def _delete(**more: Any) -> Any:
    body = KnowledgeDeleteInput(org="org-a", namespace="a", source_uri=ONE, **more)
    return await kh.handle_knowledge_delete(body)


async def _bulk_delete() -> Any:
    body = KnowledgeBulkDeleteInput(org="org-a", namespace="a", source_uris=[ONE, TWO])
    return await kh.handle_knowledge_bulk_delete(body)


WRITES = pytest.mark.parametrize("write", [_upsert, _add])
DELETES = pytest.mark.parametrize("delete", [_delete, _bulk_delete])
OLDER = pytest.mark.parametrize("older", [False, True], ids=["no row", "an older live row"])


def _leaves_out_a_head(store: _Kept, *, older: bool) -> None:
    """The address has a head a read of the document leaves out, over no row or, with
    `older`, over a live row at revision 1."""
    if older:
        asyncio.run(_upsert("first text"))
    store.kept[ONE] = HEAD


def _replaced_after_its_first_read(store: _Kept, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another write replaces the head of the address once its version was read."""
    head_versions = store.head_versions

    async def replaced_after_the_first(org: str, namespace: str, uris: Any) -> dict[str, int]:
        found = await head_versions(org, namespace, uris)
        store.kept[ONE] = HEAD + 1
        return found

    monkeypatch.setattr(documents_repo, "head_versions", replaced_after_the_first)


def _head_reads_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every read of the heads' versions fails from here on."""

    async def fails(org: str, namespace: str, uris: Any) -> dict[str, int]:
        raise RuntimeError("made-up")

    monkeypatch.setattr(documents_repo, "head_versions", fails)


def _refusal(run: Coroutine[Any, Any, Any]) -> HeadMoved:
    with pytest.raises(HeadMoved) as refused:
        asyncio.run(run)
    return refused.value


def _names_the_reason(error: HeadMoved, uri: str = ONE) -> None:
    """The 409 of a head ClickHouse does not hold: its class, code, reason and text."""
    assert isinstance(error, pg_documents.HeadUnpublished)
    assert error.status_code == 409 and error.source_uri == uri
    detail = error.to_detail()
    assert detail["code"] == "PRECONDITION_FAILED"
    assert detail["reason"] == "head_unpublished"
    assert "retry_after_s" not in detail
    message = detail["message"]
    assert repr(uri) in message
    assert "--restored clickhouse" in message and "--restored postgres" in message
    answered = errors.classified(detail, error.status_code)
    assert (answered["category"], answered["retryable"]) == ("input", False)


@WRITES
@OLDER
def test_an_unguarded_text_write_over_an_unpublished_head_is_refused_before_it_embeds(
    store: _Kept, write: Op, older: bool
) -> None:
    """Fails when the write embeds its text, inserts a chunk or sends its commit before
    it is refused, or when the refusal carries no reason."""
    _leaves_out_a_head(store, older=older)
    before, commits = store.counts(), store.commits
    _names_the_reason(_refusal(write()))
    assert store.counts() == before
    assert store.commits == commits
    live = store.documents.get(ONE)
    assert (live.content if live else None) == ("first text" if older else None)


def test_the_refusal_is_the_same_each_time_it_is_sent_and_stores_nothing(store: _Kept) -> None:
    """Fails when a repeat of the refused write embeds or inserts anything."""
    _leaves_out_a_head(store, older=True)
    before = store.counts()
    for _ in range(3):
        _names_the_reason(_refusal(_upsert()))
        assert store.counts() == before


@OLDER
def test_a_guarded_text_write_over_an_unpublished_head_answers_conflict_before_it_embeds(
    store: _Kept, older: bool
) -> None:
    """Fails when a write that names the revision a read serves embeds before it answers
    `conflict`, or when its note tells the caller to read the document again."""
    _leaves_out_a_head(store, older=older)
    before, commits = store.counts(), store.commits
    out = asyncio.run(_upsert(expected_revision=1 if older else 0))
    assert store.counts() == before
    assert store.commits == commits
    assert (out.outcome, out.written, out.conflict) == ("conflict", False, True)
    assert out.current == write_outcome.live_of(store.documents.get(ONE)).current()
    assert out.revision == (1 if older else 0)
    assert out.note == mark_notes.refusal_text("conflict_unpublished", uri=ONE)


def test_a_guard_on_another_revision_keeps_its_own_note(store: _Kept) -> None:
    """Fails when the note of a head the read leaves out reaches a write whose
    `expected_revision` is not the revision a read serves: the guard answers that one."""
    _leaves_out_a_head(store, older=True)
    before = store.counts()
    out = asyncio.run(_upsert(expected_revision=7))
    assert store.counts() == before
    assert (out.outcome, out.written, out.conflict) == ("conflict", False, True)
    assert out.note == mark_notes.conflict_note(ONE, out.current, expected=7)


def test_a_bulk_add_with_an_unguarded_entry_over_an_unpublished_head_is_refused_whole_before_it_embeds(
    store: _Kept,
) -> None:
    """Fails when a list embeds an entry or inserts a chunk before the entry over the
    head refuses the call."""
    store.kept[ONE] = HEAD
    before, commits = store.counts(), store.commits
    refused = _refusal(_bulk_add(_entry(ONE, "text of one"), _entry(TWO, "text of two")))
    _names_the_reason(refused)
    assert store.counts() == before
    assert store.commits == commits
    assert TWO not in store.documents


def test_a_bulk_add_names_the_first_unguarded_address_in_address_order(store: _Kept) -> None:
    """Fails when the refusal of a list names another address than the first, in address
    order, of its unguarded entries over such a head."""
    store.kept |= {ONE: HEAD, TWO: HEAD}
    refused = _refusal(_bulk_add(_entry(TWO, "text of two"), _entry(ONE, "text of one")))
    _names_the_reason(refused, ONE)


def test_a_bulk_add_writes_the_other_entries_beside_a_guarded_entry_over_an_unpublished_head(
    store: _Kept,
) -> None:
    """Fails when the guarded entry over the head is embedded or leaves a chunk row, or
    when the entry beside it is not written."""
    store.kept[ONE] = HEAD
    out = asyncio.run(
        _bulk_add(_entry(ONE, "text of one", expected_revision=0), _entry(TWO, "text of two"))
    )
    by_uri = {o.source_uri: o for o in out.outcomes}
    assert (by_uri[ONE].outcome, by_uri[ONE].written, by_uri[ONE].conflict) == (
        "conflict",
        False,
        True,
    )
    assert by_uri[ONE].current == write_outcome.NOTHING_LIVE.current()
    assert (by_uri[TWO].outcome, by_uri[TWO].written) == ("published", True)
    assert len(store.embedder.texts) == 1 and "text of two" in store.embedder.texts[0]
    assert {c["source_uri"] for c in store.chunks} == {TWO}
    assert store.own_retirements == []
    assert store.documents[TWO].content == "text of two" and ONE not in store.documents


def test_a_head_gone_at_the_second_read_is_left_to_the_commit(
    store: _Kept, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a head above its row at the first read alone refuses the write: one
    deleted since is no head the read of the document left out."""
    store.kept[ONE] = HEAD
    head_versions = store.head_versions

    async def gone_after_the_first(org: str, namespace: str, uris: Any) -> dict[str, int]:
        found = await head_versions(org, namespace, uris)
        store.kept.pop(ONE, None)
        return found

    monkeypatch.setattr(documents_repo, "head_versions", gone_after_the_first)
    out = asyncio.run(_upsert())
    assert (out.outcome, out.written) == ("published", True)
    assert store.head_reads == 2
    assert store.documents[ONE].content == "new text"


def test_a_head_at_another_version_at_the_second_read_is_left_to_the_commit(
    store: _Kept, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a head another write replaced between the two reads is answered as one
    the read left out: the commit refuses that write, with the text of a moved head."""
    store.kept[ONE] = HEAD
    _replaced_after_its_first_read(store, monkeypatch)
    before = store.counts()
    refused = _refusal(_upsert())
    assert not isinstance(refused, pg_documents.HeadUnpublished)
    assert "reason" not in refused.to_detail()
    assert store.commits == 1
    assert store.counts()[0] == before[0] + 1


def test_a_write_over_a_head_at_its_rows_version_reads_the_heads_once(store: _Kept) -> None:
    """Fails when a write that is not refused reads the heads' versions a second time, or
    when a head at the version of its row refuses it."""
    asyncio.run(_upsert("first text"))
    store.head_reads = 0
    out = asyncio.run(_upsert("second text"))
    assert (out.outcome, out.written) == ("published", True)
    assert store.head_reads == 1


@DELETES
def test_a_delete_over_an_unpublished_head_names_the_reason(store: _Kept, delete: Op) -> None:
    """Fails when a delete refused for a head the read of the document leaves out
    carries no reason, or deletes or retires anything."""
    store.kept[ONE] = HEAD
    _names_the_reason(_refusal(delete()))
    assert store.documents == {} and store.commits == 0
    assert store.retired == set() and store.own_retirements == []


@DELETES
def test_a_delete_refused_for_a_head_a_full_read_serves_keeps_the_answer_of_a_moved_head(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, delete: Op
) -> None:
    """Fails when a delete names the reason for a head a write committed between its read
    of the document and its read of the head: a read of the document serves that one."""
    asyncio.run(_upsert("first text"))
    landed = store.documents.pop(ONE)
    document_heads = store.document_heads

    async def a_write_lands(org: str, namespace: str, uris: list[str], **kw: Any) -> Any:
        store.documents[ONE] = landed
        return await document_heads(org, namespace, uris, **kw)

    monkeypatch.setattr(documents_repo, "document_heads", a_write_lands)
    commits = store.commits
    refused = _refusal(delete())
    assert not isinstance(refused, pg_documents.HeadUnpublished)
    assert "reason" not in refused.to_detail()
    assert refused.message == f"{ONE!r} was written by another request after this one read it"
    assert store.documents[ONE] == landed and store.commits == commits
    assert store.retired == set() and store.own_retirements == []


def test_a_single_delete_of_an_older_live_row_over_an_unpublished_head_names_the_reason(
    store: _Kept, records: list[dict[str, Any]]
) -> None:
    """Fails when a single delete whose tombstone the commit refused over a head the read
    of the document leaves out carries no reason, or deletes, retires or records
    anything."""
    _leaves_out_a_head(store, older=True)
    served, commits = store.documents[ONE], store.commits
    _names_the_reason(_refusal(_delete()))
    assert store.commits == commits + 1  # the tombstone's, refused
    assert store.documents == {ONE: served}
    assert store.retired == set() and store.own_retirements == []
    assert records == []


def test_a_single_delete_of_an_older_live_row_keeps_the_answer_of_a_moved_head(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]]
) -> None:
    """Fails when a single delete whose tombstone the commit refused names the reason for
    a head another write replaced since: that head is at another version after the read
    of the row than before it."""
    _leaves_out_a_head(store, older=True)
    _replaced_after_its_first_read(store, monkeypatch)
    served, commits = store.documents[ONE], store.commits
    refused = _refusal(_delete())
    assert type(refused) is HeadMoved
    assert "reason" not in refused.to_detail()
    assert refused.message == f"{ONE!r} was written by another request after this one read it"
    assert store.commits == commits + 1
    assert store.documents == {ONE: served}
    assert store.retired == set() and store.own_retirements == []
    assert records == []


def test_a_guarded_single_delete_of_an_older_live_row_over_an_unpublished_head_answers_conflict(
    store: _Kept, records: list[dict[str, Any]]
) -> None:
    """Fails when a delete that names the revision a read serves is refused with a 409,
    or deletes, retires or records anything, where its tombstone's commit is refused."""
    _leaves_out_a_head(store, older=True)
    served, commits, reads = store.documents[ONE], store.commits, store.head_reads
    out = asyncio.run(_delete(expected_revision=1))
    assert (out.outcome, out.deleted, out.written, out.conflict) == ("conflict", False, False, True)
    assert out.current == write_outcome.live_of(served).current() and out.revision == 1
    assert store.commits == commits + 1 and store.head_reads == reads
    assert store.documents == {ONE: served}
    assert store.retired == set() and store.own_retirements == []
    assert records == []


async def _list_add() -> Any:
    return await _bulk_add(_entry(ONE, "text of one"), _entry(TWO, "text of two"))


@pytest.mark.parametrize("call", [_upsert, _add, _list_add, _delete, _bulk_delete])
def test_a_head_read_that_fails_raises_out_of_the_call_and_nothing_is_stored(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]], call: Op
) -> None:
    """Fails when a write or a delete goes on, or answers, after its read of the head's
    version failed: a write reads it first, a delete to choose its refusal."""
    store.kept[ONE] = HEAD
    _head_reads_fail(monkeypatch)
    before, commits = store.counts(), store.commits
    with pytest.raises(RuntimeError, match="made-up"):
        asyncio.run(call())
    assert store.counts() == before and store.commits == commits
    assert store.documents == {}
    assert store.retired == set() and records == []


def test_a_head_read_that_fails_after_a_refused_tombstone_leaves_no_removal_record(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]]
) -> None:
    """Fails when a single delete whose tombstone the commit refused keeps the record of
    its removal while it reads the head's version to choose its refusal: that read runs
    inside the removal, which writes on its way out the record a failed read left."""
    _leaves_out_a_head(store, older=True)
    _head_reads_fail(monkeypatch)
    served, commits = store.documents[ONE], store.commits
    with pytest.raises(RuntimeError, match="made-up"):
        asyncio.run(_delete())
    assert store.commits == commits + 1  # the tombstone's, refused
    assert store.documents == {ONE: served}
    assert store.retired == set() and store.own_retirements == []
    assert records == []


def test_a_guarded_write_under_a_label_scope_names_the_row_the_scope_admits(store: _Kept) -> None:
    """Fails when the `conflict` of a guarded write over such a head names a live row the
    label scope of its request does not admit: it answers as over no document."""
    _leaves_out_a_head(store, older=True)
    removal = "b#1:public"  # a removal entry the row carries and the request does not hold
    store.documents[ONE] = store.documents[ONE].model_copy(update={"reach_removed": [removal]})
    scope = LabelScope(targets=("a",), unheld={"a": (removal,)})
    before, commits = store.counts(), store.commits
    body = KnowledgeUpsertInput(
        org="org-a",
        namespace="a",
        source_uri=ONE,
        content="new text",
        title="T",
        expected_revision=0,
    )
    out = asyncio.run(kh.handle_knowledge_upsert(body, scope=scope))
    assert store.counts() == before and store.commits == commits
    assert (out.outcome, out.written, out.conflict) == ("conflict", False, True)
    assert out.current == write_outcome.NOTHING_LIVE.current()
    assert (out.revision, out.doc_id) == (0, "")
    assert out.note == mark_notes.refusal_text("conflict_unpublished", uri=ONE)


def test_a_reindex_alone_over_an_unpublished_head_names_the_reason(store: _Kept) -> None:
    """Fails when a `knowledge.update_metadata` that asks `reindex` and changes nothing
    else answers anything but the refusal of the write it sends, or embeds for it."""
    _leaves_out_a_head(store, older=True)
    before, commits = store.counts(), store.commits
    edit = KnowledgeUpdateMetadataInput(org="org-a", namespace="a", source_uri=ONE, reindex=True)
    _names_the_reason(_refusal(kh.handle_knowledge_update_metadata(edit)))
    assert store.counts() == before and store.commits == commits
    assert store.documents[ONE].content == "first text"


def test_a_bulk_add_asks_only_about_the_entries_it_would_write(store: _Kept) -> None:
    """Fails when a list refuses, or answers `conflict`, for an entry over such a head
    that it would not write (one the served row already holds), or reads the heads'
    versions more than once for a call that writes over none."""
    _leaves_out_a_head(store, older=True)
    store.head_reads = 0
    out = asyncio.run(
        _bulk_add(_entry(ONE, "first text", expected_revision=1), _entry(TWO, "text of two"))
    )
    by_uri = {o.source_uri: o for o in out.outcomes}
    assert (by_uri[ONE].outcome, by_uri[ONE].written, by_uri[ONE].conflict) == (
        "unchanged",
        False,
        False,
    )
    assert (by_uri[TWO].outcome, by_uri[TWO].written) == ("published", True)
    assert store.head_reads == 1
    assert store.documents[ONE].content == "first text"
    assert store.documents[TWO].content == "text of two"


def test_a_bulk_add_entry_written_alone_answers_the_refusal_as_its_own_outcome(
    store: _Kept, calls: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an unguarded entry written alone under a label over such a head refuses
    the call, is embedded, or answers no reason, or when the plain entry beside it is not
    written."""
    monkeypatch.setattr(kh, "handle_knowledge_upsert", UPSERT)
    monkeypatch.setattr(kh, "handle_knowledge_bulk_add", BULK_ADD)
    store.kept[ONE] = HEAD
    body = KnowledgeBulkAddInput(
        org="org-a",
        namespace="a",
        entries=[_entry(ONE, "text of one", labels=["b"]), _entry(TWO, "text of two")],
    )
    out = asyncio.run(kh.handle_knowledge_bulk_add_op(body))
    by_uri = {o.source_uri: o for o in out.outcomes}
    assert (by_uri[ONE].outcome, by_uri[ONE].written) == ("refused", False)
    refused = by_uri[ONE].refused
    assert (refused.code, refused.reason) == ("PRECONDITION_FAILED", "head_unpublished")
    assert repr(ONE) in refused.message
    assert (by_uri[TWO].outcome, by_uri[TWO].written) == ("published", True)
    assert len(store.embedder.texts) == 1 and "text of two" in store.embedder.texts[0]
    assert store.documents[TWO].content == "text of two" and ONE not in store.documents


def test_a_source_workers_batch_reads_no_head_version_and_its_commit_decides(store: _Kept) -> None:
    """Fails when a source worker's batch, which brings its own read of its rows, reads
    the heads' versions or is answered before its commit."""
    store.kept[ONE] = HEAD

    @contextlib.asynccontextmanager
    async def guard() -> AsyncIterator[None]:
        yield

    text = "text of one"
    batch = kh.SourceBatch(
        author="worker",
        review_route=turns.WORKER_PUT_BATCH,
        commit_guard=guard,
        priors={},
        screens={
            ONE: screening.Screened(text, "T", "", screen.NO_EDITS, (), (), (), (), 0, 0, False)
        },
    )
    body = KnowledgeBulkAddInput(org="org-a", namespace="a", entries=[_entry(ONE, text)])
    commits, reads = store.commits, store.head_reads
    refused = _refusal(kh.store_source_batch(body, batch))
    assert type(refused) is HeadMoved and "reason" not in refused.to_detail()
    assert store.commits == commits + 1 and store.head_reads == reads
    assert ONE not in store.documents


def test_a_guarded_write_the_served_row_holds_answers_unchanged_over_an_unpublished_head(
    store: _Kept,
) -> None:
    """Fails when a write with `expected_revision` whose text the served revision holds
    is refused or answers `conflict` over such a head: it stores nothing and sends no
    commit, so the comparison a commit makes does not reach it."""
    _leaves_out_a_head(store, older=True)
    before, commits, reads = store.counts(), store.commits, store.head_reads
    out = asyncio.run(_upsert("first text", expected_revision=1))
    assert store.counts() == before
    assert store.commits == commits
    assert (out.outcome, out.written, out.conflict) == ("unchanged", False, False)
    assert store.head_reads == reads + 1
