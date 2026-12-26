"""The privacy removal and purge of documents on the real schema, under either storage
authority (CI runs the file in the ClickHouse parts and in `integration-postgres`): a
removed document leaves every read at once, a purge batch deletes every version and copy
of it in every table that holds one, its original and, at the purge window's rebuild,
its vector copies, `knowledge.restore` answers `purged`, the audit trail names the
document by its address hash alone, and an ingestion run whose job row is gone deletes
the chunk version it saved as its own clock stamp and sent no document row for, and no
other row.

A defect these fail on: a table of `PURGED_TABLES` a statement does not reach or refuses,
a read that still serves a removed document, an original or a vector copy left, a
remaining document a search through the rebuilt index does not find, a
document written again at the address losing its live version (before the purge or while
it runs), a re-upload queued since the removal losing its job, a live head still carrying
the removed `doc_id` read as written again, a record marked `purged` while a row is left,
a per-item label set still holding the document or read whole again once its items are
cited again, and an audit row that carries the title or the address.

Each case runs the worker's batch on its own records, not a pass, so another test's
records are left alone. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import background, governance_journal, pg
from server.core.label_scope import ItemRef, item_set_id
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeRestoreInput,
    KnowledgeSearchInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import (
    chunk_writes,
    document_removals,
    ingest_jobs,
    ingest_run,
    writes,
)
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.restore import handle_knowledge_restore
from server.knowledge.domain.document_links import target_key
from server.knowledge.domain.removals import Decided, NoHolds, Removal
from server.knowledge.store import (
    blobs,
    document_links,
    document_purge,
    documents,
    ingestions,
)
from server.knowledge.store import document_removals as removals_store
from server.knowledge.workers import blob_gc
from server.knowledge.workers import document_purge as worker
from server.memory.app import labels
from server.memory.store import label_item_sets, label_item_sets_pg
from server.settings import settings
from tests.integration._eventually import eventually
from tests.integration._in_process import stores
from tests.integration._resources import unique_org

ACTOR = "worker:knowledge-retention"
TITLE = "Quarterly roadmap secrets"


@pytest.fixture(autouse=True)
async def _stores() -> AsyncIterator[None]:
    """Each case's in-process store calls, on the loop the tests share. The scan-slot
    wait runs on every exit path, so a failing search case still leaves the pool closed."""
    async with stores():
        yield
        await _scan_slots_released()


async def _add(org: str, ns: str, uri: str, content: str, *, original: bytes = b"") -> Any:
    out = await writes.handle_knowledge_upsert(
        KnowledgeUpsertInput(
            org=org,
            namespace=ns,
            source_uri=uri,
            content=content,
            title=TITLE,
            original_bytes_b64=base64.b64encode(original).decode() if original else None,
        )
    )
    assert out.written, out
    return out


async def _remove(org: str, ns: str, uri: str) -> document_removals.RemoveResult:
    return await document_removals.privacy_remove(
        org,
        ns,
        [uri],
        cause="retention",
        source=None,
        pass_id="p_t1",
        actor=ACTOR,
        held=NoHolds(),
        decided=Decided("retention"),
    )


async def _records(org: str, ns: str, state: str) -> list[Removal]:
    return await document_removals.removals_where(org, ns, state=state, limit=100)


async def _purge(org: str, ns: str) -> tuple[int, int, int]:
    """The worker's batch over the namespace's removed records, purged and recorded:
    (purged, left, deferred)."""
    batch = await document_removals.purge_batch(org, ns, await _records(org, ns, "removed"), "p_t2")
    counts = await worker._record(batch, "p_t2")
    return counts["purged"], counts["left"], counts["deferred"]


async def _scan_slots_released() -> None:
    """Under the Postgres authority a search's scan slot is released by a task sent
    `memory_search_slot_linger_ms` after it answers: wait out that delay and the task, so
    the release lands before `stores` closes the pool, not during or after that close."""
    await asyncio.sleep(settings.memory_search_slot_linger_ms / 1000)
    assert await background.drain_task_sets(timeout_s=10)


def _left(ch_client: Any, org: str, ns: str, uri: str) -> dict[str, int]:
    """Rows of the address in each ClickHouse table of `PURGED_TABLES` that has a
    `source_uri` column, every version, no FINAL. A label item names its document's
    namespace as its `mirror`."""
    tables = [
        t.removeprefix("loom.") for t in document_purge.PURGED_TABLES if t.startswith("loom.")
    ]
    columns: dict[str, set[str]] = {}
    for table, name in ch_client.query(
        "SELECT table, name FROM system.columns WHERE database = 'loom'"
        " AND name IN ('source_uri', 'namespace', 'mirror') AND table IN {t:Array(String)}",
        parameters={"t": tables},
    ).result_rows:
        columns.setdefault(str(table), set()).add(str(name))
    out = {}
    for table, held in sorted(columns.items()):
        if "source_uri" not in held:
            continue
        of = "namespace" if "namespace" in held else "mirror"
        n = ch_client.query(
            f"SELECT count() FROM loom.{table} WHERE org = {{o:String}}"
            f" AND {of} = {{n:String}} AND source_uri = {{u:String}}",
            parameters={"o": org, "n": ns, "u": uri},
        ).result_rows[0][0]
        if n:
            out[table] = int(n)
    return out


async def _sets_holding(org: str, item: ItemRef) -> list[int]:
    """The per-item label sets that hold `item`, in the store that keeps them."""
    store = label_item_sets_pg if pg.enabled() else label_item_sets
    return await store.sets_holding(org, [item])


async def _retired(org: str, set_id: int) -> bool:
    store = label_item_sets_pg if pg.enabled() else label_item_sets
    return await store.retired(org, set_id)


async def _gone(ch_client: Any, org: str, ns: str, uri: str) -> None:
    """No row of the address in any table. The postings' last delete is not waited for
    (`chunk_terms.delete_versions`), so its rows may stay a moment."""

    async def none_left() -> bool:
        return not _left(ch_client, org, ns, uri)

    await eventually(none_left, description=f"no row of {uri}")


async def _audit(ch_client: Any, org: str, ns: str, count: int) -> list[tuple[str, str]]:
    """The namespace's document audit rows, oldest first, once there are `count`."""

    async def rows() -> list[tuple[str, str]]:
        found = [
            (str(e), str(s))
            for e, s in ch_client.query(
                "SELECT event_type, subject FROM loom.audit_log WHERE org = {o:String}"
                " AND namespace = {n:String} AND startsWith(event_type, 'knowledge.document.')"
                " ORDER BY ts",
                parameters={"o": org, "n": ns},
            ).result_rows
        ]
        return found if len(found) == count else []

    return await eventually(rows, description=f"{count} document audit rows")


async def _restore(org: str, ns: str, uri: str) -> Any:
    return await handle_knowledge_restore(
        KnowledgeRestoreInput(org=org, namespace=ns, source_uri=uri)
    )


# One row of each mark table for the address, as a living document's code marks leave
# them: no op writes a mark on a document without a repo.
_MARKS = (
    "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
    " mark_id, worst_state, opened_at, changed_at, version) SELECT {o:String}, {n:String},"
    " {u:String}, 's1', 'code', generateUUIDv4(), 'changed', now64(3), now64(3), 1",
    "INSERT INTO loom.document_marks (org, namespace, source_uri, section_key, cause, mark_id,"
    " open, worst_state, opened_at, changed_at, version) SELECT {o:String}, {n:String},"
    " {u:String}, 's1', 'code', generateUUIDv4(), 1, 'changed', now64(3), now64(3), 1",
    "INSERT INTO loom.document_mark_events (org, day, namespace, source_uri, mark_id, at,"
    " cause, event, opened_at) SELECT {o:String}, today(), {n:String}, {u:String},"
    " generateUUIDv4(), now64(3), 'code', 'opened', now64(3)",
)


async def test_a_removed_document_leaves_every_table(ch_client: Any) -> None:
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/roadmap.md"
    original = f"%PDF roadmap original {uuid.uuid4().hex}".encode()
    for insert in _MARKS:
        ch_client.command(insert, parameters={"o": org, "n": ns, "u": uri})
    # A per-item label set that holds the document and another item of its namespace.
    item, other = ItemRef(ns, uri), ItemRef(ns, "notes/other.md")
    carried = await labels.record_item_set(org, [item, other])
    await _add(org, ns, uri, "First draft of the roadmap.\n\nIt names the launch.")
    await _add(
        org, ns, uri, "Second draft of the roadmap.\n\nIt names the price.", original=original
    )
    removed = await _remove(org, ns, uri)
    assert removed.removed == [uri] and await documents.get_one(org, ns, uri) is None
    before = await _restore(org, ns, uri)
    assert (before.restored, before.reason, before.purge_cause) == (False, "purged", "retention")
    held = _left(ch_client, org, ns, uri)
    assert {"documents", "chunks", "chunk_supersessions", "document_parses"} <= set(held)
    assert {"document_open_marks", "document_marks", "document_mark_events"} <= set(held)
    sha = hashlib.sha256(original).hexdigest()
    assert await blobs.locate(org, ns, sha) is not None
    assert await _sets_holding(org, item) == [carried]

    assert await _purge(org, ns) == (1, 0, 0)
    await _gone(ch_client, org, ns, uri)
    assert await blobs.locate(org, ns, sha) is None
    # The set is retired, so no label that carries it is read by anyone.
    assert await _sets_holding(org, item) == []
    assert await _sets_holding(org, other) == [carried]
    assert await _retired(org, carried)
    (record,) = await _records(org, ns, "purged")
    assert record.source_uri == uri and record.pass_id == "p_t2"
    # The purge's rewrite carries how the removal was decided.
    assert (record.mechanism, record.listing_count, record.profile_digest) == ("retention", 0, "")
    after = await _restore(org, ns, uri)
    assert (after.reason, after.purge_cause, after.doc_id) == ("purged", "retention", record.doc_id)

    events = await _audit(ch_client, org, ns, 2)
    assert [e for e, _ in events] == ["knowledge.document.removed", "knowledge.document.purged"]
    for _, subject in events:
        assert address_sha256(uri) in subject
        assert uri not in subject and TITLE not in subject
        assert json.loads(subject)["mechanism"] == "retention"
    # A write that cites the same items stores them under another id: the retired set
    # never loads whole again.
    again = await labels.record_item_set(org, [item, other])
    assert again == item_set_id([item, other], 1) != carried
    assert await _sets_holding(org, item) == [again]


async def test_a_revoked_source_s_document_answers_purged_with_its_cause(ch_client: Any) -> None:
    """The removal a revoked token's purge makes: `knowledge.restore` names the cause, in
    the document's namespace alone, and the source's records of the cause are counted by
    state from the clock's start."""
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "threads/design-1"
    since = datetime.now(UTC) - timedelta(minutes=1)
    out = await writes.handle_knowledge_upsert(
        KnowledgeUpsertInput(
            org=org,
            namespace=ns,
            source_uri=uri,
            content="The thread that settled the launch date.",
            title=TITLE,
            tags=["source:eng-chat"],
        )
    )
    assert out.written, out
    removed = await document_removals.privacy_remove(
        org,
        ns,
        [uri],
        cause="credential_revoked",
        source=None,
        pass_id="p_t1",
        actor=ACTOR,
        held=NoHolds(),
        decided=Decided("revocation"),
    )
    assert removed.removed == [uri] and await documents.get_one(org, ns, uri) is None

    async def counted(cause: str, after: datetime) -> dict[str, int]:
        return await removals_store.state_counts(
            org, ns, cause=cause, source_name="eng-chat", since=after
        )

    assert await counted("credential_revoked", since) == {"removed": 1}
    assert await _purge(org, ns) == (1, 0, 0)
    await _gone(ch_client, org, ns, uri)
    after = await _restore(org, ns, uri)
    assert (after.restored, after.reason, after.purge_cause) == (
        False,
        "purged",
        "credential_revoked",
    )
    assert await counted("credential_revoked", since) == {"purged": 1}
    assert await counted("retention", since) == {}
    assert await counted("credential_revoked", datetime.now(UTC) + timedelta(hours=1)) == {}
    elsewhere = await _restore(org, f"{ns}-other", uri)
    assert (elsewhere.reason, elsewhere.purge_cause) == ("not_found", "")


# A decision mark's rows and a rests_on edge of the address, as the build that links
# decisions leaves them: an open mark, a closed episode and a part's close.
_DECISION_MARKS = (
    "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
    " mark_id, worst_state, opened_at, changed_at, version) SELECT {o:String}, {n:String},"
    " {u:String}, '', 'decision', generateUUIDv4(), 'revised', now64(3), now64(3), 1",
    "INSERT INTO loom.document_marks (org, namespace, source_uri, section_key, cause, mark_id,"
    " open, worst_state, opened_at, changed_at, version) SELECT {o:String}, {n:String},"
    " {u:String}, '', 'decision', generateUUIDv4(), 0, 'revised', now64(3), now64(3), 1",
    "INSERT INTO loom.document_mark_events (org, day, namespace, source_uri, mark_id, at,"
    " cause, event, how, opened_at) SELECT {o:String}, today(), {n:String}, {u:String},"
    " generateUUIDv4(), now64(3), 'decision', 'part_closed', 'confirmed', now64(3)",
)


async def test_a_removed_document_takes_its_rests_on_edges_and_decision_marks(
    ch_client: Any,
) -> None:
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/retries.md"
    key = "decision:" + "c" * 16
    edge = document_links.link_row(
        org=org,
        namespace=ns,
        source_uri=uri,
        kind="rests_on",
        edge_id=str(uuid.uuid4()),
        declared_by="frontmatter",
        target_namespace="team",
        target_uri=key,
        target_key=target_key(org, "team", key),
        target_revision=1,
        target_revision_now=1,
    )
    for insert in _DECISION_MARKS:
        ch_client.command(insert, parameters={"o": org, "n": ns, "u": uri})
    await _add(org, ns, uri, "Retries rest on a decision.")
    await document_links.insert([edge])
    await _remove(org, ns, uri)
    marked = {"document_open_marks", "document_marks", "document_mark_events"}
    assert {*marked, "document_links", "document_link_targets"} <= set(
        _left(ch_client, org, ns, uri)
    )
    assert await _purge(org, ns) == (1, 0, 0)
    await _gone(ch_client, org, ns, uri)


async def test_a_document_written_again_keeps_its_new_version(ch_client: Any) -> None:
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/plan.md"
    await _add(org, ns, uri, "The old plan names a customer.")
    await _remove(org, ns, uri)
    revision = int((await _add(org, ns, uri, "The new plan names nobody.")).revision)
    assert await _purge(org, ns) == (1, 0, 0)
    doc = await documents.get_one(org, ns, uri)
    assert doc is not None and doc.content == "The new plan names nobody."
    assert doc.revision == revision
    old = ch_client.query(
        "SELECT count() FROM loom.documents WHERE org = {o:String} AND namespace = {n:String}"
        " AND source_uri = {u:String} AND revision < {r:UInt64}",
        parameters={"o": org, "n": ns, "u": uri, "r": revision},
    ).result_rows[0][0]
    assert old == 0


async def test_a_live_head_with_the_removed_id_is_tombstoned_again(ch_client: Any) -> None:
    """A removal that recorded but stopped before its tombstone, as a restore racing it
    leaves the document: the batch tombstones it again, purges it whole and only then
    marks the record purged."""
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/race.md"
    await _add(org, ns, uri, "A document a restore brought back.")

    async def no_tombstone(*_: Any) -> None:
        return None

    kept = document_removals._tombstone
    document_removals._tombstone = no_tombstone  # type: ignore[assignment]
    try:
        await _remove(org, ns, uri)
    finally:
        document_removals._tombstone = kept  # type: ignore[assignment]
    assert await documents.get_one(org, ns, uri) is not None

    assert await _purge(org, ns) == (1, 0, 0)
    assert await documents.get_one(org, ns, uri) is None
    await _gone(ch_client, org, ns, uri)
    events = await _audit(ch_client, org, ns, 3)
    assert [e for e, _ in events].count("knowledge.document.removed") == 2


async def test_a_transcripts_turn_map_is_purged(ch_client: Any) -> None:
    from tests.integration.test_discussion_turns import _listed, _write_recording

    org, ns = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}"
    f = _listed(uuid.uuid4().hex[:10])
    await _write_recording(org, ns, f)
    await _remove(org, ns, f["uri"])

    def turns() -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.discussion_turns WHERE org = {o:String}"
                " AND namespace = {n:String}",
                parameters={"o": org, "n": ns},
            ).result_rows[0][0]
        )

    assert turns() == 1
    assert await _purge(org, ns) == (1, 0, 0)
    assert turns() == 0
    await _gone(ch_client, org, ns, f["uri"])


@pytest.mark.parametrize("cause", ["source_retired", "deleted"])
async def test_a_removal_takes_only_a_privacy_cause(cause: str) -> None:
    with pytest.raises(ValueError):
        await document_removals.privacy_remove(
            "o",
            "n",
            ["u"],
            cause=cause,
            source=None,
            pass_id="p",
            actor=ACTOR,
            held=NoHolds(),
            decided=Decided("retention"),
        )


async def test_the_record_keeps_the_removal_time(ch_client: Any) -> None:
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/time.md"
    start = datetime.now(UTC)
    await _add(org, ns, uri, "Text.")
    await _remove(org, ns, uri)
    record = await document_removals.removal_of(org, ns, uri)
    assert record is not None and record.state == "removed" and record.changed_at is not None
    assert record.changed_at.replace(tzinfo=None) >= start.replace(tzinfo=None, microsecond=0)


async def test_a_removed_document_leaves_every_read_at_once() -> None:
    """The removal's tombstone takes the document out of `knowledge.get`, search,
    `knowledge.grep`, `context.pack` and `knowledge.citations.check` before any purge."""
    from server.core import request_work
    from server.knowledge.api.models_citations import KnowledgeCitationsCheckInput
    from server.knowledge.api.models_grep import KnowledgeGrepInput
    from server.knowledge.app.citations import handle_knowledge_citations_check
    from server.knowledge.app.document_reads import handle_knowledge_get
    from server.knowledge.app.grep import handle_knowledge_grep
    from server.knowledge.app.knowledge_search import handle_knowledge_search
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack

    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/vault.md"
    word = f"vault{uuid.uuid4().hex[:10]}"
    quote = f"the {word} ledger lists the north keys"
    at = {"org": org, "namespace": ns}

    async def reads(revision: int) -> dict[str, bool]:
        with request_work.bind(request_work.RequestWork()):
            got = await handle_knowledge_get(KnowledgeGetInput(**at, source_uri=uri))
            hits = await handle_knowledge_search(
                KnowledgeSearchInput(
                    **at, query=word, namespace_scope="this", search_mode="lexical"
                )
            )
            grep = await handle_knowledge_grep(KnowledgeGrepInput(**at, pattern=word))
            pack = await handle_context_pack(
                ContextPackInput(**at, agent="a", query=word, include_knowledge=True)
            )
            cited = await handle_knowledge_citations_check(
                KnowledgeCitationsCheckInput(
                    **at, citations=[{"ref": {"key": uri, "version": revision}, "quote": quote}]
                )
            )
        return {
            "get": got.found,
            "search": any(h.source_uri == uri for h in hits.results),
            "grep": any(line.source_uri == uri for line in grep.lines),
            "context.pack": word in pack.rendered,
            "citations.check": cited.citations[0].verdict == "found",
        }

    out = await _add(org, ns, uri, f"Vault notes.\n\nIn short, {quote}.")
    before = await reads(int(out.revision))
    await _remove(org, ns, uri)
    after = await reads(int(out.revision))
    assert all(before.values()), before
    assert not any(after.values()), after


async def test_a_write_while_the_purge_runs_keeps_its_version(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that lands after step 0 read the floors and before the deletes numbers a
    revision above every one step 0 read: no delete reaches it, in `loom.documents` or
    in the tables with no revision column (a mark of the new document stays)."""
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/race-write.md"
    purge_slice = document_purge._purge_slice
    written: list[int] = []

    async def write_then_purge(*args: Any, **kw: Any) -> int:
        if not written:
            out = await _add(org, ns, uri, "Written while the purge ran.")
            written.append(int(out.revision))
            ch_client.command(_MARKS[1], parameters={"o": org, "n": ns, "u": uri})
        return await purge_slice(*args, **kw)

    await _add(org, ns, uri, "The removed text names a customer.")
    await _remove(org, ns, uri)
    monkeypatch.setattr(document_purge, "_purge_slice", write_then_purge)
    await _purge(org, ns)
    doc = await documents.get_one(org, ns, uri)
    assert doc is not None and doc.content == "Written while the purge ran."
    assert doc.revision == written[0]
    assert _left(ch_client, org, ns, uri)["document_marks"] == 1


async def _queue(org: str, ns: str, uri: str, **fields: Any) -> str:
    """A pending ingestion job of the address, as `knowledge.ingest` queues one before
    any `loom.documents` row exists, with `fields` over its defaults."""
    row = ingestions.ingestion_row(
        **{
            "org": org,
            "namespace": ns,
            "ingestion_id": str(uuid.uuid4()),
            "source_uri": uri,
            "upload_id": str(uuid.uuid4()),
            "sha256": "0" * 64,
            "state": "pending",
            **fields,
        }
    )
    await ingest_jobs.submit(row)
    return str(row["ingestion_id"])


async def _queue_around_the_removal(
    monkeypatch: pytest.MonkeyPatch, org: str, ns: str, uri: str
) -> tuple[tuple[int, int], list[str]]:
    """Queue a job of the address before its removal, one after it and one while the
    first batch runs. Answers that batch and the three job ids in that order."""
    purge_slice = document_purge._purge_slice
    queued: list[str] = []

    async def queue_then_purge(*args: Any, **kw: Any) -> int:
        queued.append(await _queue(org, ns, uri))
        return await purge_slice(*args, **kw)

    await _add(org, ns, uri, "The removed text names a customer.")
    queued.append(await _queue(org, ns, uri))
    await _remove(org, ns, uri)
    queued.append(await _queue(org, ns, uri))
    monkeypatch.setattr(document_purge, "_purge_slice", queue_then_purge)
    batch = await _purge(org, ns)
    monkeypatch.setattr(document_purge, "_purge_slice", purge_slice)
    return batch, queued


async def _only_the_removed_job_went(org: str, ns: str, uri: str, queued: list[str]) -> None:
    """The job queued before the removal is gone, the two queued since it stay, and the
    record reads `purged`."""
    before, after, during = queued
    jobs = {i: await ingest_jobs.get(org, ns, i) for i in queued}
    assert jobs[before] is None
    assert jobs[after] is not None and jobs[during] is not None
    (record,) = await _records(org, ns, "purged")
    assert record.source_uri == uri


async def test_a_job_queued_since_the_removal_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    """The open job queued before the removal goes with the document; a re-upload queued
    after the removal, before the pass or while the purge runs, has no `loom.documents`
    row yet and keeps its job. The record reads `purged`."""
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/requeued.md"
    batch, queued = await _queue_around_the_removal(monkeypatch, org, ns, uri)
    assert batch == (1, 0, 0)
    await _only_the_removed_job_went(org, ns, uri, queued)


async def test_a_run_whose_job_row_is_gone_deletes_its_chunk_version_alone(
    ch_client: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A run that finds its job's row gone deletes the chunk version it saved as its own
    clock stamp and sent no document row for (`ingest_run._drop_unsent`), by the org,
    namespace, address and version it holds: the address's published version and another
    address keep every row, no retirement is written, no delete fails and each runs on
    its journal path."""
    org, ns = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}"
    uri, other = "notes/unsent.md", "notes/kept.md"
    await _add(org, ns, uri, "The published text of the first document.")
    await _add(org, ns, other, "The published text of the second document.")
    assert await background.drain_task_sets(timeout_s=10)
    head = await documents.get_one(org, ns, uri)
    assert head is not None
    published, kept = _left(ch_client, org, ns, uri), _left(ch_client, org, ns, other)
    version = documents.version_past(head.version)

    def stored(table: str) -> int:
        """Rows of the address at the run's version in `table`, no FINAL."""
        return int(
            ch_client.query(
                f"SELECT count() FROM loom.{table} WHERE org = {{o:String}}"
                " AND namespace = {n:String} AND source_uri = {u:String}"
                " AND doc_version = {v:UInt64}",
                parameters={"o": org, "n": ns, "u": uri, "v": version},
            ).result_rows[0][0]
        )

    # The run's chunks, as a recheck copies them to its version before its document row.
    assert await chunk_writes.copy_revision(
        org,
        ns,
        uri,
        revision=head.revision,
        upto_version=head.version,
        to_namespace=ns,
        to_version=version,
        to_revision=head.revision,
    )
    assert stored("chunks") > 0 and stored("chunk_ivf") > 0
    counted = governance_journal.bypasses()
    job = {"org": org, "namespace": ns, "ingestion_id": str(uuid.uuid4()), "source_uri": uri}
    noted = ingest_run._UNSENT.set((uri, version))
    try:
        with caplog.at_level(logging.WARNING, logger=ingest_run.log.name):
            await ingest_run._drop_unsent(job)
    finally:
        ingest_run._UNSENT.reset(noted)

    assert [r for r in caplog.records if r.name == ingest_run.log.name] == []
    assert governance_journal.bypasses() == counted
    assert (stored("chunks"), stored("chunk_ivf"), stored("chunk_supersessions")) == (0, 0, 0)

    async def as_published() -> bool:  # the postings' last delete is not waited for
        return _left(ch_client, org, ns, uri) == published

    await eventually(as_published, description=f"the published rows of {uri} alone")
    assert _left(ch_client, org, ns, other) == kept
    after = await documents.get_one(org, ns, uri)
    assert after is not None and (after.version, after.revision) == (head.version, head.revision)


async def test_an_indexed_documents_vector_copies_leave_at_the_windows_rebuild(
    ch_client: Any,
) -> None:
    """In a namespace with a document vector index, the purge joins the purge window,
    closed by the removal's time plus `PURGE_DUE_BY` (the record's `changed_at` reads as
    naive UTC), and the audit after the window closed rebuilds the index without the
    purged document's copies; another document's copies stay, and a semantic search
    through the rebuilt index finds that document and not the purged one."""
    from server.core import request_work
    from server.core.vectors.index import domain as vi
    from server.knowledge.app.knowledge_search import handle_knowledge_search
    from tests.integration import _vector_index

    org, ns = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}"
    uri, kept = "notes/indexed.md", "notes/kept.md"
    purged_text, kept_text = (
        "The indexed text names a customer.",
        "Another document of the namespace stays.",
    )

    async def through_the_index(query: str) -> list[str]:
        """The addresses a semantic search returns, nearest first; it reads the index."""
        with request_work.bind(request_work.RequestWork()):
            out = await handle_knowledge_search(
                KnowledgeSearchInput(
                    org=org,
                    namespace=ns,
                    query=query,
                    namespace_scope="this",
                    search_mode="semantic",
                )
            )
        assert (out.vector_methods, out.vector_index_skipped) == (["hnsw"], []), out
        return [hit.source_uri for hit in out.results]

    def copies(address: str) -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.chunk_vectors WHERE org = {o:String}"
                " AND namespace = {n:String} AND source_uri = {u:String}",
                parameters={"o": org, "n": ns, "u": address},
            ).result_rows[0][0]
        )

    await _vector_index.set_method(org, ns)
    out = await _add(org, ns, uri, purged_text)
    model = str(out.embedding_model)
    await _add(org, ns, kept, kept_text)
    await _vector_index.build_until_ready(org, ns, model=model)
    await _remove(org, ns, uri)
    # the removal 23 hours old: its window closes at once
    (record,) = await _records(org, ns, "removed")
    (row,) = (
        await removals_store.stored(org, ns, [(record.address_sha256, record.removal_id)])
    ).values()
    old = datetime.now(UTC) - timedelta(hours=23)
    await removals_store.insert([{**row, "changed_at": old}])
    assert copies(uri) > 0 and copies(kept) > 0
    assert await _purge(org, ns) == (1, 0, 0)
    # in the store that holds the state: Postgres's under the Postgres authority
    (due,) = [
        r["detail"]["due_at"]
        for r in await _vector_index.state_rows(org)
        if r["namespace"] == ns and r["slot"] == vi.PURGE_DUE
    ]
    closes = datetime.fromisoformat(due).replace(tzinfo=UTC)
    assert closes < datetime.now(UTC) - timedelta(minutes=50)

    await _vector_index.audit_due(org, ns)
    rebuilt = await _vector_index.build_until_ready(org, ns, model=model)
    assert rebuilt.build == vi.READY
    assert copies(uri) == 0 and copies(kept) > 0
    kept_hits = await through_the_index(kept_text)
    purged_hits = await through_the_index(purged_text)
    assert kept_hits[:1] == [kept]
    assert uri not in purged_hits


def _hold_document(ch_client: Any, org: str, ns: str, uri: str) -> None:
    """One active legal hold of the namespace on the address: the columns a hold needs;
    the rest take their defaults."""
    now = datetime.now(UTC).replace(tzinfo=None)
    ch_client.insert(
        "loom.legal_holds",
        [[org, ns, 1, "active", "Matter 14", [("document", uri, "")], ACTOR, now, 1]],
        column_names=[
            "org",
            "namespace",
            "hold_no",
            "state",
            "reason",
            "targets",
            "placed_by",
            "placed_at",
            "version",
        ],
    )


@pytest.mark.parametrize("held", [False, True])
async def test_a_purge_deletes_the_original_an_open_job_of_its_address_names(
    ch_client: Any, held: bool
) -> None:
    """An open job of the address, queued before its removal and not due for hours, names
    the document's original as its file and a second original as its artifact. The purge
    deletes the job and, in the same pass, the document's original; the record reads
    `purged`. The second original, which no purged version names, is the sweep's: it goes
    once nothing names it, and stays while the namespace has an active legal hold, which
    covers another document here and keeps that document's original too."""
    org, ns, uri = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}", "notes/queued.md"
    original = f"%PDF queued original {uuid.uuid4().hex}".encode()
    sha = hashlib.sha256(original).hexdigest()
    await _add(org, ns, uri, "The removed text names a customer.", original=original)
    extra = await blobs.put(org, ns, f"an artifact no document names {uuid.uuid4().hex}".encode())
    later = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=6)
    job = await _queue(org, ns, uri, sha256=sha, artifact_sha256=extra, next_attempt_at=later)
    kept = f"%PDF held original {uuid.uuid4().hex}".encode()
    kept_sha = hashlib.sha256(kept).hexdigest()
    if held:
        await _add(org, ns, "notes/held.md", "The plan as it was filed.", original=kept)
        _hold_document(ch_client, org, ns, "notes/held.md")
    assert (await _remove(org, ns, uri)).removed == [uri]

    batch = await _purge(org, ns)
    assert await blobs.locate(org, ns, sha) is None
    assert batch == (1, 0, 0)
    assert await ingest_jobs.get(org, ns, job) is None
    assert await blobs.locate(org, ns, extra) is not None
    assert (await blobs.locate(org, ns, kept_sha) is not None) == held

    await blob_gc.sweep_namespace(org, ns, 0)
    assert (await blobs.locate(org, ns, extra) is not None) == held
    assert await blobs.locate(org, ns, sha) is None
    assert (await blobs.locate(org, ns, kept_sha) is not None) == held


async def test_a_purge_keeps_the_original_a_held_deleted_document_names(ch_client: Any) -> None:
    """Two removed documents of one namespace name the same original bytes, and a legal
    hold covers the address of the first. The purge pass writes the held document's
    record `deferred` and purges the other; the original stays, as the stored head of
    the held document names it."""
    org, ns = unique_org("dpurge"), f"dp-{uuid.uuid4().hex[:6]}"
    held, free = "notes/held.md", "notes/free.md"
    original = f"%PDF shared original {uuid.uuid4().hex}".encode()
    sha = hashlib.sha256(original).hexdigest()
    await _add(org, ns, held, "The plan as it was filed.", original=original)
    await _add(org, ns, free, "A second filing of the same plan.", original=original)
    for uri in (held, free):
        assert (await _remove(org, ns, uri)).removed == [uri]
    _hold_document(ch_client, org, ns, held)
    assert await blobs.locate(org, ns, sha) is not None

    assert await _purge(org, ns) == (1, 0, 1)
    await _gone(ch_client, org, ns, free)
    assert await blobs.locate(org, ns, sha) is not None
    (deferred,) = await _records(org, ns, "deferred")
    (purged,) = await _records(org, ns, "purged")
    assert (deferred.source_uri, purged.source_uri) == (held, free)
    assert "documents" in _left(ch_client, org, ns, held)
