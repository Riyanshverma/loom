"""knowledge.source.worker.put_batch: up to 500 documents of a claimed turn in one call,
each answered as its put would be and written whole or not at all, the call stopped at
the first entry that fails. What one batch writes and reads, which entry ends it, what a
document type's bytes cost, and the bounds of a call. The registry, the lease table and
the documents are in memory."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

import httpx
import pydantic
import pytest

from server.core import idempotency, pg
from server.core.errors import (
    BackendUnavailableError,
    LegalHoldError,
    LoomServerError,
    ModelCallDeferred,
    ModelCallRefused,
    ModelEndpointInsecure,
    ProviderUnavailableError,
    ValidationError,
)
from server.core.pg_lease import PublicationPending
from server.embedding import EmbedderInputTooLarge
from server.embedding.embedder import EmbedderKeyMissing
from server.erasure.app import speaker_entries
from server.knowledge.api.models_knowledge import _KnowledgeBulkEntry
from server.knowledge.api.models_source_worker import (
    BATCH_ENTRIES_MAX,
    BATCH_TEXT_BYTES_MAX,
    KnowledgeSourceWorkerPutBatchInput,
)
from server.knowledge.api.ops_source_worker import knowledge_source_worker_put_batch
from server.knowledge.app import (
    document_effects,
    extractors,
    ingest_lane,
    item_links_write,
    legal_holds,
    mirrors,
    screening,
    source_push_turns,
    writes,
)
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app.anchoring import AnchorOutcome
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.mcp_worker_read import MAX_LIVE_TEXT_BYTES
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import access_list, screen
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.extract.artifact import Artifact, Block, Coverage
from server.knowledge.domain.item_links import WriteCounts
from server.knowledge.domain.source_controls import Controls
from server.knowledge.domain.source_fields import BYTES_KEY
from server.knowledge.domain.sources import MIRRORED_ACCESS, mirror_uri_suffix
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import held_items
from server.knowledge.store import sources as source_store
from server.knowledge.store import vector_copy as copy_repo
from server.memory.app import labels as write_labels
from server.memory.domain.labels import LabelSet
from server.settings import settings
from server.transport import gates
from tests.unit import test_keep_out_content as kept
from tests.unit import test_source_worker_mirrored as mirrored
from tests.unit import test_source_worker_ops as ops
from tests.unit.principals import acting_as
from tests.unit.test_bulk_screening import CLOUD
from tests.unit.test_bulk_screening import reads as reads  # the fixture
from tests.unit.test_source_worker_mirrored import mirror as mirror  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import suite as suite  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

PUT_BATCH = "knowledge.source.worker.put_batch"
PDF = "application/pdf"
PDF_BYTES = b"%PDF-1.7 tide tables for the north quay"


def _entry(document_id: str, text: str | None = None, **fields: Any) -> dict[str, Any]:
    return ops._upload(
        document_id, text or f"# {document_id}\n\nThe text of {document_id}.", **fields
    )


def _document(document_id: str, data: bytes = PDF_BYTES, **fields: Any) -> dict[str, Any]:
    """An entry of a document type: base64 of its bytes and their hash."""
    return {
        "document_id": document_id,
        "revision": "r1",
        "text_sha256": hashlib.sha256(data).hexdigest(),
        "title": "Tide tables",
        "mime_type": PDF,
        "payload": base64.b64encode(data).decode(),
        "payload_encoding": "base64",
        **fields,
    }


def _body(claim: str, *entries: dict[str, Any]) -> dict[str, Any]:
    return {
        "org": ops.ORG,
        "namespace": ops.HOME,
        "name": "notes",
        "claim": claim,
        "entries": list(entries),
    }


def _batch(claim: str, *entries: dict[str, Any], auth: Any = None) -> Any:
    async def call() -> Any:
        with acting_as(ops._worker() if auth is None else auth):
            return await ingest_lane.handle_knowledge_source_worker_put_batch(
                KnowledgeSourceWorkerPutBatchInput(**_body(claim, *entries))
            )

    return asyncio.run(call())


def _statuses(answer: Any) -> list[str]:
    return [r.status for r in answer.results]


class _Extractor:
    """The deployment's extractor: each call it takes, and what it answers."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error: BaseException | None = None

    async def extract(self, data: bytes, **kw: Any) -> Artifact:
        self.calls.append({"data": data, **kw})
        if self.error is not None:
            raise self.error
        return Artifact(
            format=kw["declared_format"],
            parser="test",
            parser_version="1",
            blocks=(
                Block(id="b0", type="heading", text="Tide tables", depth=1),
                Block(id="b1", type="paragraph", text="High water is two hours after transit."),
            ),
            coverage=Coverage(unit="pages", total=1, extracted=1),
        )


@pytest.fixture
def lane(world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch) -> ops._Library:
    """The library, with the one read of the copies at a batch's addresses
    (`documents_at`) answered from it, as the statement reads the live rows."""

    async def documents_at(
        org: str, namespace: str, uris: Any, **_: Any
    ) -> dict[str, dict[str, Any]]:
        library.stored_at_reads.append(("batch", sorted(uris)))
        out: dict[str, dict[str, Any]] = {}
        for uri in uris:
            row = library.docs.get(uri)
            if row is None or row.get("superseded_at") is not None:
                continue
            metadata = json.loads(row["metadata"] or "{}")
            shown = library._shown(uri)
            out[uri] = {
                "actor": row["actor"],
                "title": row["title"],
                "source_revision": metadata.get("source_revision", ""),
                "bytes_sha256": metadata.get("source_bytes_sha256", ""),
                "content_sha256": shown["content_sha256"],
                "searchable": shown["searchable"],
                "access": shown["access"],
                "unfurl_json": str(row.get("unfurl_json") or ""),
            }
        return out

    world.documents_at = documents_at  # type: ignore[attr-defined]
    monkeypatch.setattr(ingest_lane, "store", world)
    monkeypatch.setattr(ingest_lane, "utc_now", lambda: world.now)
    return library


@pytest.fixture
def extractor(monkeypatch: pytest.MonkeyPatch) -> _Extractor:
    fake = _Extractor()
    monkeypatch.setattr(extractors, "extract", fake.extract)
    return fake


def test_a_batch_stores_each_entry_as_its_put_would_in_one_write(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch's entries are not stored as the source's imported copies with a
    put's tags and metadata, or take more than one embedding call, one chunks insert, one
    documents commit and one audit row."""
    src = world.assign()
    claim = ops._claim().claim
    commits: list[int] = []

    async def insert_many(batch: Any, **kw: Any) -> int:
        commits.append(len(batch))
        return await lane.insert_many(batch, **kw)

    monkeypatch.setattr(documents_repo, "insert_many", insert_many)
    answer = _batch(claim, _entry("page-1"), _entry("page-2"), _entry("page-3"))
    uris = [assigned_uri(src.source_id, f"page-{n}") for n in (1, 2, 3)]
    assert [(r.status, r.source_uri) for r in answer.results] == [("stored", u) for u in uris]
    assert lane.copies(src.source_id) == sorted(uris)
    # One chunks insert, then the three rows in one commit.
    assert (commits, lane.writes, lane.embedder.calls) == ([3], 4, 1)
    row = lane.docs[uris[0]]
    assert (row["actor"], row["source_class"]) == (domain.SYNC_WORKER_ACTOR, "imported")
    assert row["tags"] == ["source-kind:design_doc", "source:notes", f"source-id:{src.source_id}"]
    metadata = json.loads(row["metadata"])
    assert metadata["source_document_id"] == "page-1"
    assert metadata["source_revision"] == "r1"
    assert metadata["source_worker_subject"] == ops.WORKER
    (audit,) = [a for a in lane.audits if a["event_type"] == PUT_BATCH]
    assert audit["subject"]["source_id"] == src.source_id and audit["subject"]["stored"] == 3
    assert not any(u in json.dumps(audit, default=str) for u in uris)


# The columns two writes of one copy stamp each their own: the row's id, its version and
# when it was ingested.
_PER_WRITE = frozenset({"doc_id", "ingested_at", "version"})


@pytest.mark.parametrize("access", ["namespace", "mirrored"])
def test_a_batch_stores_the_copy_a_put_of_its_entry_stores(
    world: ops._World, lane: ops._Library, mirror: mirrored._Mirrors, access: str
) -> None:
    """Fails when any column of the copy a batch stores, its content, hash, list,
    revision, tags and metadata among them, differs from the copy a put of the same entry
    stores, but those each write stamps (`_PER_WRITE`)."""
    if access == "mirrored":
        src = mirrored._mirrored(world)
        entry = _entry("page-1", access=mirrored._list())
        uri = assigned_uri(src.source_id, "page-1") + mirror_uri_suffix(src.source_id)
    else:
        src = world.assign()
        entry = _entry("page-1")
        uri = assigned_uri(src.source_id, "page-1")
    claim = ops._claim().claim
    assert ops._put(claim, entry).status == "stored"
    put = lane.docs.pop(uri)
    lane.chunked.clear()
    answer = _batch(claim, entry)
    assert [(r.status, r.source_uri) for r in answer.results] == [("stored", uri)]
    stored = lane.docs[uri]
    assert stored.keys() == put.keys()
    assert {k: v for k, v in stored.items() if k not in _PER_WRITE} == {
        k: v for k, v in put.items() if k not in _PER_WRITE
    }
    assert (access == "mirrored") == bool(stored["access_json"])


def test_each_answered_entry_counts_the_links_and_facets_its_copy_left_out(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when a batch entry's copy keeps a malformed link or facet value, leaves out
    a well-formed one, its result counts other than what it left out, or one whose text
    is too large to store counts any, as a put's does not."""
    src = world.assign()
    claim = ops._claim().claim
    link = {"relation": "cites", "target": "https://acme.example.com/a"}
    entries = {"links": [link, {"relation": "cites"}], "facets": {"team": [3]}}
    declared = _entry("page-1", **entries)
    over = "a" * (MAX_LIVE_TEXT_BYTES + 1)
    large = _entry("page-3", over, payload=ops._gzip(over), payload_encoding="gzip", **entries)
    answer = _batch(claim, declared, _entry("page-2"), large)
    assert [(r.status, r.links_invalid, r.facets_invalid) for r in answer.results] == [
        ("stored", 1, 1),
        ("stored", 0, 0),
        ("too_large", 0, 0),
    ]
    metadata = json.loads(lane.docs[assigned_uri(src.source_id, "page-1")]["metadata"])
    assert metadata["entry_links"] == [{**link, "attributes": {}}]
    assert "entry_facets" not in metadata
    # An entry answered without a write counts them as a put would.
    again = _batch(claim, declared)
    assert [(r.status, r.links_invalid, r.facets_invalid) for r in again.results] == [
        ("unchanged", 1, 1)
    ]


# What the derive of each copy a write stores counts in `_derives`: a link the registry
# refused, one the write found invalid, one past the item's cap, a facet value its rule
# dropped and one of a field no rule's id names.
DERIVED = WriteCounts(
    invalid=1,
    refused={"relation_unknown": 1},
    capped=1,
    facets_dropped=1,
    reasons={"attribute_type": 1, "relation_unknown": 1, "facet:undeclared": 1},
)


def _derives(monkeypatch: pytest.MonkeyPatch, *, clean: Sequence[str] = ()) -> list[str]:
    """Each copy a write stores derived, among its effects, as `DERIVED`, or with
    nothing to count when its address is among `clean`, its counts kept where the
    write's link writes keep them (`item_links_write.counts_into`); the copies derived,
    in order. A put's answer is held to the real derive in `test_entry_links_derive.py`:
    this one keys each count to its batch entry."""
    derived: list[str] = []

    async def effects(ctxs: Sequence[WriteContext]) -> list[AnchorOutcome]:
        owners = item_links_write._OWNERS.get()
        for c in ctxs:
            if owners is not None and c.row is not None:
                owners[c.source_uri] = WriteCounts() if c.source_uri in clean else DERIVED
                derived.append(c.source_uri)
        return [AnchorOutcome() for _ in ctxs]

    monkeypatch.setattr(document_effects, "after_publish_many", effects)
    return derived


def test_each_stored_entry_answers_what_its_copys_derive_did_not_store(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch entry's result leaves out what its copy's derive did not
    store, answers another entry's, or answers it for an entry no write derived, as a
    put's answer does not."""
    src = world.assign()
    claim = ops._claim().claim
    copies = [assigned_uri(src.source_id, d) for d in ("page-1", "page-2")]
    derived = _derives(monkeypatch, clean=copies[1:])
    malformed = _entry("page-1", links=[{"relation": ""}])
    answer = _batch(claim, malformed, _entry("page-2"))
    assert derived == copies
    assert [
        (r.status, r.links_invalid, r.links_refused, r.links_capped, r.facets_dropped)
        for r in answer.results
    ] == [("stored", 2, {"relation_unknown": 1}, 1, 2), ("stored", 0, {}, 0, 0)]
    again = _batch(claim, malformed)
    assert [
        (r.status, r.links_invalid, r.links_refused, r.links_capped, r.facets_dropped)
        for r in again.results
    ] == [("unchanged", 1, {}, 0, 0)]


def test_a_batch_sent_again_is_unchanged_and_writes_nothing(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when the entries of a batch already stored are written or embedded again,
    or are not answered `unchanged` at their addresses; a new text is still written."""
    src = world.assign()
    claim = ops._claim().claim
    entries = (_entry("page-1"), _entry("page-2"))
    assert _statuses(_batch(claim, *entries)) == ["stored", "stored"]
    writes, calls = lane.writes, lane.embedder.calls
    again = _batch(claim, *entries)
    assert _statuses(again) == ["unchanged", "unchanged"]
    assert again.results[0].source_uri == assigned_uri(src.source_id, "page-1")
    assert (lane.writes, lane.embedder.calls) == (writes, calls)
    changed = _batch(claim, entries[0], _entry("page-2", "# page-2\n\nA new text."))
    assert _statuses(changed) == ["unchanged", "stored"]
    assert lane.embedder.calls == calls + 1


def test_the_sources_retention_and_window_keep_entries_out_as_a_put_does(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry past retention, or before the first-run window with no copy, is
    written, or one with a copy or with no item time is kept out: each is answered as
    its put would be, and the batch goes on."""
    src = world.assign()
    claim = ops._claim().claim

    def days(n: int) -> str:
        return (ops.START - timedelta(days=n)).isoformat()

    assert _statuses(_batch(claim, _entry("page-1", modified_at=days(100)))) == ["stored"]

    async def controls_of(s: Any) -> Controls:
        return Controls(s.source_id, 365, "all", backfill_days=10)

    monkeypatch.setattr(turns.source_controls, "controls_of", controls_of)
    turns._turn_controls.clear()
    try:
        answer = _batch(
            claim,
            _entry("page-1", "# page-1\n\nA new text.", modified_at=days(100)),
            _entry("page-2", modified_at=days(100)),
            _entry("page-3", modified_at=days(400)),
            _entry("page-4", modified_at=""),
            _entry("page-5", modified_at=days(5)),
        )
    finally:
        turns._turn_controls.clear()
    assert _statuses(answer) == ["stored", "unchanged", "unchanged", "stored", "stored"]
    assert lane.copies(src.source_id) == [
        assigned_uri(src.source_id, page) for page in ("page-1", "page-4", "page-5")
    ]


def test_a_moved_entry_is_held_for_the_window_by_its_listed_copy(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry before the window at an id with no copy is kept out although it
    names as `moved_from` a listed id the source holds its copy at, as a put of it is
    stored, or when one naming an id with no copy, or with a document another writer
    made, is stored; the listed copies are read in the batch's one read."""
    src = world.assign()
    claim = ops._claim().claim
    old = (ops.START - timedelta(days=100)).isoformat()
    assert _statuses(_batch(claim, _entry("page-1", modified_at=old))) == ["stored"]
    theirs = documents_repo.build_document_row(
        prior=None,
        org=ops.ORG,
        namespace=ops.HOME,
        source_uri=assigned_uri(src.source_id, "page-9"),
        content="A member's own.",
        actor="human:wes",
        version=1,
    )
    lane.docs[theirs["source_uri"]] = dict(theirs)

    async def controls_of(s: Any) -> Controls:
        return Controls(s.source_id, backfill_days=10)

    monkeypatch.setattr(turns.source_controls, "controls_of", controls_of)
    turns._turn_controls.clear()
    lane.stored_at_reads.clear()
    try:
        answer = _batch(
            claim,
            _entry("page-2", modified_at=old, moved_from="page-8"),
            _entry("page-3", modified_at=old, moved_from="page-9"),
            _entry("page-4", modified_at=old, moved_from="page-1"),
        )
    finally:
        turns._turn_controls.clear()
    assert _statuses(answer) == ["unchanged", "unchanged", "stored"]
    assert lane.copies(src.source_id) == [
        assigned_uri(src.source_id, page) for page in ("page-1", "page-4")
    ]
    pages = ("page-1", "page-2", "page-3", "page-4", "page-8", "page-9")
    assert [read for read in lane.stored_at_reads if read[0] == "batch"] == [
        ("batch", sorted(assigned_uri(src.source_id, page) for page in pages))
    ]


def test_an_entry_past_retention_is_answered_as_its_put_before_any_screen(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when put and put_batch decide in different orders: an upload past retention
    whose address another writer holds, or whose text the source's policy refuses, is
    answered `unchanged` by both, and neither screens it."""
    src = world.assign()
    claim = ops._claim().claim
    taken = assigned_uri(src.source_id, "page-1")
    theirs = documents_repo.build_document_row(
        prior=None,
        org=ops.ORG,
        namespace=ops.HOME,
        source_uri=taken,
        content="A member's own.",
        actor="human:wes",
        version=1,
    )
    lane.docs[taken] = dict(theirs)
    screened: list[str] = []

    async def screen_text(**kw: Any) -> Any:
        screened.append("put")
        raise AssertionError("an upload kept out is screened")

    async def screen_until_refused(*_: Any, **__: Any) -> Any:
        screened.append("batch")
        raise AssertionError("an entry kept out is screened")

    async def controls_of(s: Any) -> Controls:
        return Controls(s.source_id, 30, "all", secret_policy="refuse")

    monkeypatch.setattr(screening, "screen_text", screen_text)
    monkeypatch.setattr(screening, "screen_until_refused", screen_until_refused)
    monkeypatch.setattr(turns.source_controls, "controls_of", controls_of)
    old = (ops.START - timedelta(days=40)).isoformat()
    entries = (_entry("page-1", modified_at=old), _entry("page-2", f"key {CLOUD}", modified_at=old))
    turns._turn_controls.clear()
    try:
        batch = _statuses(_batch(claim, *entries))
        puts = [ops._put(claim, entry).status for entry in entries]
    finally:
        turns._turn_controls.clear()
    assert batch == puts == ["unchanged", "unchanged"]
    assert screened == [] and lane.docs[taken] == dict(theirs)


def test_the_batch_stops_at_the_first_entry_that_fails(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when an entry at an address another writer holds does not end the batch
    with its put's code and that code's class, when an entry before it is not stored, or
    when an entry after it is written or answered anything but `not_attempted`. Only the
    failed entry carries a class."""
    src = world.assign()
    claim = ops._claim().claim
    taken = assigned_uri(src.source_id, "page-2")
    theirs = documents_repo.build_document_row(
        prior=None,
        org=ops.ORG,
        namespace=ops.HOME,
        source_uri=taken,
        content="A member's own.",
        actor="human:wes",
        version=1,
    )
    lane.docs[taken] = dict(theirs)
    answer = _batch(claim, _entry("page-1"), _entry("page-2"), _entry("page-3"))
    assert _statuses(answer) == ["stored", "failed", "not_attempted"]
    failed = answer.results[1]
    assert (failed.error_code, failed.source_uri) == ("SOURCE_ADDRESS_TAKEN", "")
    assert [(r.category, r.retryable) for r in answer.results] == [
        ("", False),
        ("input", False),
        ("", False),
    ]
    assert lane.copies(src.source_id) == [assigned_uri(src.source_id, "page-1")]
    assert lane.docs[taken] == dict(theirs)


def test_an_invalid_entry_ends_the_batch_without_repeating_its_payload(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when an entry whose hash is not its text's is not answered VALIDATION_FAILED,
    when the answer repeats its text, or when anything after it is written."""
    world.assign()
    claim = ops._claim().claim
    bad = _entry("page-2", text_sha256="0" * 64)
    answer = _batch(claim, _entry("page-1"), bad, _entry("page-3"))
    assert _statuses(answer) == ["stored", "failed", "not_attempted"]
    assert answer.results[1].error_code == "VALIDATION_FAILED"
    assert "page-2" not in answer.model_dump_json()
    assert lane.writes == 2  # the first entry's chunks and its row


def test_a_derived_batch_reads_its_card_only_for_an_entry_that_declares_nothing(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch whose every entry declares what it came from reads the card's
    `derived` flag, which cannot change what it stores, or when an entry of a derived
    table source that declares nothing is not refused, ending the batch."""
    src = world.assign(reader="table")
    cards: list[str] = []

    async def card_derived(org: str, namespace: str, key: str, source_id: str, **_: Any) -> bool:
        cards.append(source_id)
        return True

    monkeypatch.setattr(source_push_turns.catalog_store, "card_derived", card_derived)
    claim = ops._claim(readers=["table"]).claim
    declared = _batch(claim, _entry("page-1", labels=[]), _entry("page-2", labels=[]))
    assert (_statuses(declared), cards) == (["stored", "stored"], [])
    mixed = _batch(claim, _entry("page-3", labels=[]), _entry("page-4"), _entry("page-5"))
    assert _statuses(mixed) == ["stored", "failed", "not_attempted"]
    assert (mixed.results[1].error_code, mixed.results[1].reason) == (
        "VALIDATION_FAILED",
        "derivation_required",
    )
    assert cards == [src.source_id]
    assert len(lane.copies(src.source_id)) == 3


def test_the_cap_counts_each_new_copy_of_the_call(world: ops._World, lane: ops._Library) -> None:
    """Fails when the copies a batch is about to write are not counted against the
    source's cap, or when an entry over the cap ends the batch."""
    src = world.assign(max_documents=2)
    claim = ops._claim().claim
    answer = _batch(claim, _entry("page-1"), _entry("page-2"), _entry("page-3"))
    assert _statuses(answer) == ["stored", "stored", "over_cap"]
    assert len(lane.copies(src.source_id)) == 2
    # A copy held already is no new copy: its new text is written at the cap.
    full = _batch(claim, _entry("page-1", "# page-1\n\nNew."), _entry("page-4"))
    assert _statuses(full) == ["stored", "over_cap"]


def test_a_refused_embedding_answers_every_entry_over_budget(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when the gateway's refusal of the batch's embedding call writes an entry or
    is answered otherwise than `over_budget` for each entry it would have written."""
    world.assign()
    claim = ops._claim().claim

    def refuse() -> None:
        raise ModelCallRefused("over budget")

    lane.embedder.during = refuse
    answer = _batch(claim, _entry("page-1"), _entry("page-2"))
    assert _statuses(answer) == ["over_budget", "over_budget"]
    assert lane.writes == 0


def test_an_embedding_call_not_sent_for_its_endpoint_fails_the_batch_with_that_error(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when a batch whose embedding call was not sent, for an endpoint the scope's
    posture refuses, answers its entries `over_budget`: a count that leaves the source
    `ok` and names the gateway's budget, where the answer must name the endpoint's
    setting. The first entry to write answers `failed` with MODEL_ENDPOINT_INSECURE and
    no wait, an entry answered before it keeps its answer, and nothing is written."""
    src = world.assign()
    claim = ops._claim().claim

    def held() -> None:
        raise ModelEndpointInsecure("the embedding endpoint is plain HTTP", hold_s=300.0)

    lane.embedder.during = held
    answer = _batch(claim, _entry("page-1"), _entry("page-2"))
    assert _statuses(answer) == ["failed", "not_attempted"]
    first = answer.results[0]
    assert (first.error_code, first.retry_after_s) == ("MODEL_ENDPOINT_INSECURE", 0)
    assert lane.embedder.calls == 1  # the sentinel: the refusal is the embedding call's
    assert lane.writes == 0 and lane.audits == [] and lane.copies(src.source_id) == []
    # After an answered entry too: that one keeps its answer and the first to write fails.
    lane.embedder.during = None
    assert _statuses(_batch(claim, _entry("page-1"))) == ["stored"]
    writes = lane.writes
    lane.embedder.during = held
    after = _batch(claim, _entry("page-1"), _entry("page-2"), _entry("page-3"))
    assert _statuses(after) == ["unchanged", "failed", "not_attempted"]
    assert after.results[1].error_code == "MODEL_ENDPOINT_INSECURE"
    assert lane.writes == writes and lane.copies(src.source_id) == _uris(src, "page-1")


def test_a_window_refused_as_too_long_splits_the_batch(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when an embedder's length refusal of a batch of several entries is not
    answered BATCH_SPLIT at its first entry, with no class, or of a batch of one entry
    otherwise than VALIDATION_FAILED `too_large`, the caller's to fix; nothing is written
    either way."""
    world.assign()
    claim = ops._claim().claim

    def too_long() -> None:
        raise EmbedderInputTooLarge("a window is too long")

    lane.embedder.during = too_long
    several = _batch(claim, _entry("page-1"), _entry("page-2"))
    assert _statuses(several) == ["failed", "not_attempted"]
    split = several.results[0]
    assert (split.error_code, split.category, split.retryable) == ("BATCH_SPLIT", "", False)
    one = _batch(claim, _entry("page-1"))
    assert (one.results[0].error_code, one.results[0].reason) == ("VALIDATION_FAILED", "too_large")
    assert (one.results[0].category, one.results[0].retryable) == ("input", False)
    assert lane.writes == 0


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (ProviderUnavailableError("the embedder did not answer"), "PROVIDER_UNAVAILABLE"),
        (EmbedderKeyMissing("tide-embed", "compatible", "no key"), "PROVIDER_REFUSED"),
    ],
    ids=["unavailable", "key-missing"],
)
def test_a_provider_down_answers_its_code_with_a_wait(
    world: ops._World, lane: ops._Library, failure: LoomServerError, code: str
) -> None:
    """Fails when an embedder a background pass holds on (`failures.dependency_of`),
    one that did not answer or that has no key, ends the batch without its code, without
    a wait the worker can honour, or with a class that does not send the entry again
    after it."""
    world.assign()
    claim = ops._claim().claim

    def down() -> None:
        raise failure

    lane.embedder.during = down
    answer = _batch(claim, _entry("page-1"), _entry("page-2"))
    assert _statuses(answer) == ["failed", "not_attempted"]
    failed = answer.results[0]
    assert (failed.error_code, failed.retry_after_s) == (code, 30)
    assert (failed.category, failed.retryable) == ("dependency", True)
    assert lane.writes == 0


def test_a_claim_lost_before_any_entry_refuses_the_call(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when a batch under a claim that is not the turn's is answered with a status
    rather than refused 409 CLAIM_LOST, or writes anything."""
    world.assign()
    ops._claim()
    with pytest.raises(LoomServerError) as refused:
        _batch("not-the-claim", _entry("page-1"))
    assert (refused.value.status_code, refused.value.to_detail()["code"]) == (409, "CLAIM_LOST")
    assert lane.writes == 0


def test_a_document_type_is_extracted_once_and_its_bytes_are_kept(
    world: ops._World, lane: ops._Library, extractor: _Extractor
) -> None:
    """Fails when a document type's copy does not hold the extractor's Markdown and the
    hash of its bytes, or when the same bytes sent again are extracted or written again;
    new bytes are extracted."""
    src = world.assign()
    claim = ops._claim().claim
    answer = _batch(claim, _document("file-1"), _entry("page-1"))
    assert _statuses(answer) == ["stored", "stored"]
    assert [(c["declared_format"], c["media_type"]) for c in extractor.calls] == [("pdf", PDF)]
    row = lane.docs[assigned_uri(src.source_id, "file-1")]
    assert row["content"].startswith("# Tide tables")
    metadata = json.loads(row["metadata"])
    assert metadata["source_bytes_sha256"] == hashlib.sha256(PDF_BYTES).hexdigest()
    assert metadata["ingested_format"] == "pdf"
    writes = lane.writes
    assert _statuses(_batch(claim, _document("file-1"))) == ["unchanged"]
    assert (len(extractor.calls), lane.writes) == (1, writes)
    assert _statuses(_batch(claim, _document("file-1", PDF_BYTES + b" revised"))) == ["stored"]
    assert len(extractor.calls) == 2


def test_a_document_type_no_extractor_takes_is_answered_and_the_batch_goes_on(
    world: ops._World, lane: ops._Library, extractor: _Extractor
) -> None:
    """Fails when a type no extractor converts, or one the extractor cannot read, ends
    the batch or is sent to the extractor as another type; an extractor that is busy ends
    it with its code and the wait it asked for."""
    world.assign()
    claim = ops._claim().claim
    unknown = _document("file-1", mime_type="application/x-tide-chart")
    answer = _batch(claim, unknown, _entry("page-1"))
    assert _statuses(answer) == ["no_extractor", "stored"]
    assert extractor.calls == []
    extractor.error = extractors.ExtractionFailed("corrupt", "the file does not parse")
    failed = _batch(claim, _document("file-2"), _entry("page-2"))
    assert _statuses(failed) == ["extraction_failed", "stored"]
    assert failed.results[0].reason == "corrupt"
    extractor.error = extractors.ExtractorBusy("every slot is taken", retry_after_s=12.5)
    busy = _batch(claim, _document("file-3"), _entry("page-3"))
    assert _statuses(busy) == ["failed", "not_attempted"]
    assert (busy.results[0].error_code, busy.results[0].retry_after_s) == (
        "EXTRACTOR_UNAVAILABLE",
        13,
    )


@pytest.mark.parametrize(
    "error",
    [
        extractors.FormatUnavailable("the extractor for pdf does not declare it"),
        extractors.ExtractorRefused("the extractor refused the credential"),
    ],
    ids=["format_undeclared", "credential_refused"],
)
def test_an_extractor_the_deployment_set_wrong_is_answered_and_the_batch_goes_on(
    world: ops._World, lane: ops._Library, extractor: _Extractor, error: Exception
) -> None:
    """Fails when an extractor that does not declare the type, or refuses the server's
    credential, ends the batch with a wait that never mends it, rather than answering
    `no_extractor` and going on to the entries after it."""
    world.assign()
    claim = ops._claim().claim
    extractor.error = error
    answer = _batch(claim, _document("file-1"), _entry("page-1"))
    assert [(r.status, r.retry_after_s) for r in answer.results] == [
        ("no_extractor", 0),
        ("stored", 0),
    ]


def test_one_screen_and_one_read_of_the_copies_serve_the_batch(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch screens its texts or reads the copies at its addresses once per
    entry rather than once for the call."""
    world.assign()
    claim = ops._claim().claim
    screens: list[int] = []
    original = screening.screen_until_refused

    async def counted(org: str, namespace: str, texts: Any, policy: Any = None) -> Any:
        screens.append(len(texts))
        return await original(org, namespace, texts, policy)

    monkeypatch.setattr(screening, "screen_until_refused", counted)
    _batch(claim, _entry("page-1"), _entry("page-2"), _entry("page-3"))
    assert screens == [3]
    assert [r for r in lane.stored_at_reads if r[0] == "batch"] == [
        (
            "batch",
            sorted(assigned_uri(world.rows["notes"].source_id, f"page-{n}") for n in (1, 2, 3)),
        )
    ]


@pytest.mark.parametrize(
    ("entries", "rule"),
    [
        ([_entry(f"page-{n}") for n in range(BATCH_ENTRIES_MAX + 1)], "at most 500"),
        ([_document(f"file-{n}") for n in range(5)], "at most 4"),
        ([_entry("page-1"), _entry("page-1")], "named twice"),
        ([_entry("page-1", payload_encoding="base64")], "base64 for a document type"),
        ([_document("file-1", payload_encoding="identity")], "base64 for a document type"),
        ([], "at least 1"),
    ],
    ids=["too-many", "too-many-files", "repeated-id", "base64-text", "identity-file", "none"],
)
def test_a_call_past_its_bounds_is_refused_whole(entries: list[dict[str, Any]], rule: str) -> None:
    """Fails when a call with more than 500 entries, more than four document types, an id
    named twice, or an encoding that does not fit its type is accepted, or when the op's
    description names another bound on a call's texts than the one it applies."""
    with pytest.raises(pydantic.ValidationError) as refused:
        KnowledgeSourceWorkerPutBatchInput(**_body("claim", *entries))
    assert rule in str(refused.value)
    assert f"{BATCH_TEXT_BYTES_MAX:,} bytes" in str(KnowledgeSourceWorkerPutBatchInput.__doc__)


def test_the_copies_at_a_batchs_addresses_are_one_keyed_statement() -> None:
    """Fails when the read of a batch's copies sends its addresses in the statement's
    text or parameters rather than as the external table, reads outside the scope, or
    reads past one row for each address it names."""
    seen: dict[str, Any] = {}

    class _Client:
        async def query_all(self, sql: str, *, params: Any, external_data: Any) -> list[Any]:
            seen.update(sql=sql, params=params, external=external_data)
            return []

    uris = ["source-doc:s:b", "source-doc:s:a", "source-doc:s:a"]
    assert asyncio.run(source_store.documents_at("acme", "docs", uris, ch=_Client())) == {}
    assert seen["params"] == {"org": "acme", "ns": "docs", "n": 2, "bytes_key": BYTES_KEY}
    assert seen["sql"].endswith("LIMIT 1 BY source_uri LIMIT {n:UInt32}")
    assert "source-doc:" not in seen["sql"]
    assert "source_uri IN (SELECT source_uri FROM listed)" in seen["sql"]
    sent = [
        json.loads(line)["source_uri"]
        for line in seen["external"].files[0].data.decode().splitlines()
    ]
    assert sent == ["source-doc:s:a", "source-doc:s:b"]
    assert asyncio.run(source_store.documents_at("acme", "docs", [], ch=_Client())) == {}


async def test_the_screen_stops_at_the_first_text_its_policy_refuses(
    reads: list[list[str]],
) -> None:
    """Fails when the screens of the texts before a refused one are not answered, or the
    refusal does not name its entry."""
    pol = screening.ScreenPolicy("refuse", allow=())
    texts = [
        ("docs/c.md", "plain", "C", ""),
        ("docs/a.md", f"key {CLOUD}", "A", ""),  # the fixture's person released it in b.md
        ("docs/d.md", "plain too", "D", ""),
    ]
    screens, refused = await screening.screen_until_refused("acme", "eng", texts, pol)
    assert [s.content for s in screens] == ["plain"]
    assert refused is not None and refused.extra["entry"] == 1
    clean, none = await screening.screen_until_refused("acme", "eng", texts[:1], pol)
    assert (len(clean), none) == (1, None)


def test_an_entry_its_policy_refuses_ends_the_batch_as_its_put_answers(
    world: ops._World,
    lane: ops._Library,
    monkeypatch: pytest.MonkeyPatch,
    reads: list[list[str]],
) -> None:
    """Fails when an entry the source's policy refuses is not answered as its put is
    refused (VALIDATION_FAILED, `secret_refused`), when the value shows in the answer, or
    when the entries before it are not stored and those after it are."""
    src = world.assign()
    claim = ops._claim().claim

    async def refusing(s: Any) -> Controls:
        return Controls(s.source_id, secret_policy="refuse")

    monkeypatch.setattr(turns.source_controls, "controls_of", refusing)
    turns._turn_controls.clear()
    try:
        answer = _batch(claim, _entry("page-1"), _entry("page-2", f"key {CLOUD}"), _entry("page-3"))
    finally:
        turns._turn_controls.clear()
    assert _statuses(answer) == ["stored", "failed", "not_attempted"]
    failed = answer.results[1]
    assert (failed.error_code, failed.reason) == ("VALIDATION_FAILED", "secret_refused")
    assert CLOUD not in answer.model_dump_json()
    assert lane.copies(src.source_id) == [assigned_uri(src.source_id, "page-1")]


def _erased_among(monkeypatch: pytest.MonkeyPatch, found: Any) -> list[list[str]]:
    """`speaker_entries.erased_whole_among` answering the entries of `found` that erased
    any of the addresses, or raising `found`; the address hashes of each read."""
    reads: list[list[str]] = []

    async def erased_whole_among(org: str, ns: str, ats: Any) -> tuple[Any, ...]:
        reads.append(list(ats))
        if isinstance(found, Exception):
            raise found
        return tuple(e for e in found if any(at in e.added for at in ats))

    monkeypatch.setattr(speaker_entries, "erased_whole_among", erased_whole_among)
    return reads


def test_an_entry_a_keep_out_holds_is_unchanged_from_one_read_and_its_copy_retired(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the keep-out is read once per entry, when an entry that names the
    person at an address an erasure erased whole is stored or keeps the source's copy
    there, or when the other entries of the batch are not stored."""
    src = world.assign()
    uri = lane.seed(src.source_id, "page-1")
    reads = _erased_among(monkeypatch, (kept._worker_entry(src, "page-1"),))
    claim = ops._claim().claim
    named = "Questions go to ana@acme.com"
    answer = _batch(claim, _entry("page-1", named, revision="r2"), _entry("page-2", named))
    assert [(r.status, r.source_uri) for r in answer.results] == [
        ("unchanged", uri),
        ("stored", assigned_uri(src.source_id, "page-2")),
    ]
    assert reads == [[address_sha256(uri), address_sha256(assigned_uri(src.source_id, "page-2"))]]
    assert lane.deletes == [[uri]]
    assert lane.copies(src.source_id) == [assigned_uri(src.source_id, "page-2")]


def test_an_unreadable_keep_out_ends_the_turn_before_any_entry(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch whose keep-out list cannot be read stores an entry, answers a
    status, or keeps the turn's lease."""
    src = world.assign()
    _erased_among(monkeypatch, RuntimeError("store down"))
    claim = ops._claim().claim
    with pytest.raises(LoomServerError) as refused:
        _batch(claim, _entry("page-1"), _entry("page-2"))
    assert refused.value.to_detail()["code"] == "CLAIM_LOST"
    assert world.leases == {} and lane.copies(src.source_id) == []


def _uris(src: Any, *document_ids: str) -> list[str]:
    return sorted(assigned_uri(src.source_id, d) for d in document_ids)


def _five() -> list[dict[str, Any]]:
    return [_entry(f"page-{n}") for n in range(1, 6)]


def test_the_texts_a_call_holds_are_bounded_however_far_they_inflate(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the inflated texts of a call are not bounded, so a body of small gzip
    payloads can hold far more text than it carries until the write: the entry whose text
    passes the bound must answer BATCH_SPLIT, the entries before it be stored, and
    nothing of it or after it be written."""
    src = world.assign()
    claim = ops._claim().claim
    monkeypatch.setattr(ingest_lane, "BATCH_TEXT_BYTES_MAX", 2_500)
    texts = [f"# page-{n}\n\n" + "High water at the quay. " * 42 for n in range(1, 5)]
    entries = [
        _entry(f"page-{n}", text, payload=ops._gzip(text), payload_encoding="gzip")
        for n, text in enumerate(texts, 1)
    ]
    assert all(len(e["payload"]) * 4 < len(t) for e, t in zip(entries, texts, strict=True))
    answer = _batch(claim, *entries)
    assert _statuses(answer) == ["stored", "stored", "failed", "not_attempted"]
    assert answer.results[2].error_code == "BATCH_SPLIT"
    assert lane.copies(src.source_id) == _uris(src, "page-1", "page-2")


@pytest.mark.parametrize("answered", ["unchanged", "too_large", "extracted"])
def test_the_texts_a_call_inflates_count_against_the_bound_when_none_is_written(
    world: ops._World,
    lane: ops._Library,
    extractor: _Extractor,
    monkeypatch: pytest.MonkeyPatch,
    answered: str,
) -> None:
    """Fails when a text the call inflates or extracts for an entry it answers without a
    write, one the exclusion list names or one past the live bound, is not counted
    against the bound: reading it costs the call as much as a text it writes, so a body
    of small gzip payloads answered so would inflate without limit. The entry whose text
    passes the bound must answer BATCH_SPLIT, and the entries after it not_attempted."""
    src = world.assign()
    claim = ops._claim().claim
    monkeypatch.setattr(ingest_lane, "BATCH_TEXT_BYTES_MAX", 2_500)
    texts = [f"# page-{n}\n\n" + "High water at the quay. " * 42 for n in range(1, 5)]
    entries = [
        _entry(f"page-{n}", text, payload=ops._gzip(text), payload_encoding="gzip")
        for n, text in enumerate(texts, 1)
    ]
    if answered == "unchanged":
        names = frozenset(assigned_uri(src.source_id, f"page-{n}") for n in range(1, 5))

        async def excluded_addresses(turn: Any) -> frozenset[str]:
            return names

        monkeypatch.setattr(turns, "excluded_addresses", excluded_addresses)
    elif answered == "too_large":
        # Each text is past the live bound, and is inflated up to it.
        for module in (turns, ingest_lane):
            monkeypatch.setattr(module, "MAX_LIVE_TEXT_BYTES", 1_000)
    else:
        # Each extracted text is past the live bound, and counts up to it.
        monkeypatch.setattr(ingest_lane, "MAX_LIVE_TEXT_BYTES", 20)
        monkeypatch.setattr(ingest_lane, "BATCH_TEXT_BYTES_MAX", 50)
        entries = [_document(f"file-{n}") for n in range(1, 5)]
    answer = _batch(claim, *entries)
    status = "too_large" if answered == "extracted" else answered
    assert _statuses(answer) == [status, status, "failed", "not_attempted"]
    assert answer.results[2].error_code == "BATCH_SPLIT"
    assert lane.copies(src.source_id) == []
    assert len(extractor.calls) == (3 if answered == "extracted" else 0)


def test_a_wait_at_the_write_refuses_the_call_until_an_earlier_entry_is_answered(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when the gateway's wait on the write's embedding call (MODEL_CALL_DEFERRED)
    is kept as an entry's status while no entry before the first to write is answered: an
    entry answered after it would turn the wait into an answer the replay cache keeps,
    and the worker would never send the batch again under its key. After an answered
    entry the first to write fails with the code, no entry is `over_budget`, and nothing
    is written."""
    src = world.assign()
    claim = ops._claim().claim
    assert _statuses(_batch(claim, _entry("page-1"))) == ["stored"]
    writes = lane.writes

    def defer() -> None:
        raise ModelCallDeferred("wait for the gateway", retry_after_s=3)

    lane.embedder.during = defer
    for entries in ((_entry("page-2"), _entry("page-1")), (_entry("page-2"), _entry("page-3"))):
        with pytest.raises(ModelCallDeferred):
            _batch(claim, *entries)
    answer = _batch(claim, _entry("page-1"), _entry("page-2"), _entry("page-3"))
    assert _statuses(answer) == ["unchanged", "failed", "not_attempted"]
    assert (answer.results[1].error_code, answer.results[1].retry_after_s) == (
        "MODEL_CALL_DEFERRED",
        3,
    )
    assert lane.writes == writes
    assert lane.copies(src.source_id) == _uris(src, "page-1")


def test_a_claim_lost_at_the_write_is_refused_until_an_earlier_entry_is_answered(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when the turn's guard refusing the write writes an entry, is not refused 409
    CLAIM_LOST while no entry before the first to write is answered, unchanged ones
    after it included, or is not that entry's status once an earlier one is answered."""
    src = world.assign()
    claim = ops._claim().claim
    assert _statuses(_batch(claim, _entry("page-1"))) == ["stored"]
    writes = lane.writes
    lease = domain.turn_lease_name(ops.ORG, ops.HOME, "notes")
    held = world.leases[lease]

    def moved() -> None:
        world.leases[lease] = ("ws:" + "0" * 64, world.now, ops.BOUND)

    lane.embedder.during = moved
    answer = _batch(claim, _entry("page-1"), _entry("page-2"), _entry("page-3"))
    assert _statuses(answer) == ["unchanged", "failed", "not_attempted"]
    assert answer.results[1].error_code == "CLAIM_LOST"
    for entries in ((_entry("page-2"), _entry("page-1")), (_entry("page-2"),)):
        world.leases[lease] = held
        with pytest.raises(LoomServerError) as refused:
            _batch(claim, *entries)
        assert (refused.value.status_code, refused.value.to_detail()["code"]) == (
            409,
            "CLAIM_LOST",
        )
    assert lane.writes == writes
    assert lane.copies(src.source_id) == _uris(src, "page-1")


@pytest.mark.parametrize("where", ["commit", "retirement"])
def test_a_write_whose_rows_are_in_answers_its_entries_stored(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when a documents commit answered PUBLICATION_PENDING, or a retirement of the
    older versions that did not finish (OlderNotRetired), fails the batch: the rows are
    in, and a worker told otherwise sends them again."""
    src = world.assign()
    claim = ops._claim().claim
    if where == "commit":

        async def pending(batch: Any, **kw: Any) -> int:
            await lane.insert_many(batch, **kw)
            raise PublicationPending()

        monkeypatch.setattr(documents_repo, "insert_many", pending)
    else:

        async def unfinished(*_: Any, **__: Any) -> None:
            raise documents_repo.OlderNotRetired(RuntimeError("the retirement timed out"))

        monkeypatch.setattr(writes, "_retire_overtaken", unfinished)
    answer = _batch(claim, _entry("page-1"), _entry("page-2"))
    uris = [assigned_uri(src.source_id, f"page-{n}") for n in (1, 2)]
    assert [(r.status, r.source_uri) for r in answer.results] == [("stored", u) for u in uris]
    assert lane.copies(src.source_id) == sorted(uris)


def test_a_failed_commit_writes_no_entry_and_keeps_no_chunk(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a documents commit that fails leaves a row or a live chunk of any entry,
    answers anything but INTERNAL_ERROR at the first entry, or reads a store's message
    that names a size as the embedder's length answer (BATCH_SPLIT)."""
    src = world.assign()
    claim = ops._claim().claim
    retired: list[list[tuple[str, int]]] = []

    async def refused(batch: Any, **_: Any) -> int:
        raise RuntimeError("value too large for the column")

    async def retire_versions(org: str, ns: str, own: Any, **_: Any) -> None:
        retired.append(sorted(own))
        lane.chunked.difference_update(own)

    monkeypatch.setattr(documents_repo, "insert_many", refused)
    monkeypatch.setattr(knowledge_repo, "retire_versions", retire_versions)
    answer = _batch(claim, *_five())
    assert _statuses(answer) == ["failed"] + ["not_attempted"] * 4
    assert answer.results[0].error_code == "INTERNAL_ERROR"
    assert lane.copies(src.source_id) == [] and lane.chunked == set()
    assert [len(own) for own in retired] == [5]


def test_a_providers_length_answer_splits_a_batch_of_several_entries(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when the provider's own 400 length answer to the batch's one many-input
    request is not read as a length answer: several entries answer BATCH_SPLIT at the
    first, one entry VALIDATION_FAILED `too_large`, never INTERNAL_ERROR, and nothing is
    written."""
    world.assign()
    claim = ops._claim().claim
    request = httpx.Request("POST", "https://embed.example.com/v1/embeddings")

    def too_long() -> None:
        raise httpx.HTTPStatusError(
            "Client error '400 Bad Request' for url 'https://embed.example.com/v1/embeddings'",
            request=request,
            response=httpx.Response(
                400,
                json={"error": {"message": "This model's maximum context length is 8192 tokens"}},
                request=request,
            ),
        )

    lane.embedder.during = too_long
    several = _batch(claim, _entry("page-1"), _entry("page-2"))
    assert _statuses(several) == ["failed", "not_attempted"]
    assert several.results[0].error_code == "BATCH_SPLIT"
    one = _batch(claim, _entry("page-1"))
    assert (one.results[0].error_code, one.results[0].reason) == ("VALIDATION_FAILED", "too_large")
    assert lane.writes == 0


def test_an_entry_past_the_chunk_cap_ends_the_batch_at_its_place(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the chunk cap refuses the whole batch rather than the entry past it, or
    when the one embedding call carries a window of that entry or of one after it."""
    src = world.assign()
    claim = ops._claim().claim
    sent: list[list[str]] = []
    embed_many = lane.embedder.embed_many

    async def recorded(texts: list[str]) -> list[list[float]]:
        sent.append(list(texts))
        return await embed_many(texts)

    monkeypatch.setattr(lane.embedder, "embed_many", recorded)
    monkeypatch.setattr(settings, "knowledge_ingest_max_chunks", 1)
    long = "# page-3\n\n" + "\n\n".join(
        f"Tide {n}. " + "The quay floods. " * 200 for n in range(30)
    )
    entries = _five()
    entries[2] = _entry("page-3", long)
    answer = _batch(claim, *entries)
    assert _statuses(answer) == ["stored", "stored", "failed", "not_attempted", "not_attempted"]
    assert answer.results[2].error_code == "VALIDATION_FAILED"
    assert len(sent) == 1 and len(sent[0]) == 2  # the one window of each of entries 1-2
    assert lane.copies(src.source_id) == _uris(src, "page-1", "page-2")


def test_an_entry_whose_key_cannot_be_stored_ends_the_batch_at_its_place(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry whose row the storage authority cannot store refuses the whole
    batch, or when an entry after it is written."""
    src = world.assign()
    claim = ops._claim().claim
    unstorable = assigned_uri(src.source_id, "page-3")

    def check_storable(rows: Any) -> None:
        if any(r["source_uri"] == unstorable for r in rows):
            raise ValidationError("source_uri: holds text the store cannot keep")

    monkeypatch.setattr(documents_repo, "check_storable", check_storable)
    answer = _batch(claim, *_five())
    assert _statuses(answer) == ["stored", "stored", "failed", "not_attempted", "not_attempted"]
    assert answer.results[2].error_code == "VALIDATION_FAILED"
    assert lane.copies(src.source_id) == _uris(src, "page-1", "page-2")


def test_an_entry_that_drops_a_held_source_tag_ends_the_batch_alone(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the holds are read for an entry that keeps every source tag of its
    prior row, or when an entry that drops a held one refuses the whole batch rather than
    ending it at that entry with the class of its code, the caller's to fix."""
    src = world.assign()
    held = lane.seed(src.source_id, "page-3", tags=["source:harbour"])
    claim = ops._claim().claim
    read: list[list[str]] = []

    async def assert_not_held(org: str, namespace: str, uris: Any, **_: Any) -> None:
        if uris:
            read.append(list(uris))
        if held in uris:
            raise LegalHoldError("a legal hold keeps the document's source tag")

    monkeypatch.setattr(legal_holds, "assert_not_held", assert_not_held)
    answer = _batch(claim, *_five())
    assert _statuses(answer) == ["stored", "stored", "failed", "not_attempted", "not_attempted"]
    refused = answer.results[2]
    assert (refused.error_code, refused.category, refused.retryable) == (
        "LEGAL_HOLD",
        "input",
        False,
    )
    assert read == [[held]]
    assert lane.copies(src.source_id) == _uris(src, "page-1", "page-2", "page-3")
    assert lane.docs[held]["tags"] == ["source:harbour"]


@pytest.mark.suite_gate
def test_an_entry_a_required_suite_holds_ends_the_batch_and_is_recorded(
    world: ops._World, lane: ops._Library, suite: Any
) -> None:
    """Fails when an entry a required suite holds refuses the whole batch, lets an entry
    after it be written, or is not recorded in the source's state as its put records it."""
    src = world.assign()
    claim = ops._claim().claim
    entries = _five()
    suite.passed = {ops._sha(e) for n, e in enumerate(entries) if n != 2}
    answer = _batch(claim, *entries)
    assert _statuses(answer) == ["stored", "stored", "failed", "not_attempted", "not_attempted"]
    assert answer.results[2].error_code == "CHECKS_REQUIRED"
    assert lane.copies(src.source_id) == _uris(src, "page-1", "page-2")
    held = world.detail()["checks_held"]
    assert list(held) == [ops._key(src, "page-3")]
    assert held[ops._key(src, "page-3")]["content_sha256"] == ops._sha(entries[2])


def _derived(world: ops._World, monkeypatch: pytest.MonkeyPatch, **assignment: Any) -> Any:
    """A new table source of the world, assigned with `assignment`, whose card says it
    carries content built from Loom reads."""
    src = world.assign(reader="table", **assignment)

    async def card_derived(org: str, namespace: str, key: str, source_id: str, **_: Any) -> bool:
        return source_id == src.source_id

    monkeypatch.setattr(source_push_turns.catalog_store, "card_derived", card_derived)
    return src


def test_a_derived_sources_undeclared_entry_ends_the_batch_before_it_is_read(
    world: ops._World,
    lane: ops._Library,
    extractor: _Extractor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a derived source's entry that declares nothing is extracted, stored, or
    answered otherwise than its put is refused (VALIDATION_FAILED, `derivation_required`),
    or when an entry after it is written; an entry before it is stored and audited with
    its declaration."""
    src = _derived(world, monkeypatch)
    claim = ops._claim(readers=["table"]).claim
    answer = _batch(
        claim, _entry("page-1", labels=[]), _document("file-2"), _entry("page-3", labels=[])
    )
    assert _statuses(answer) == ["stored", "failed", "not_attempted"]
    assert (answer.results[1].error_code, answer.results[1].reason) == (
        "VALIDATION_FAILED",
        "derivation_required",
    )
    assert extractor.calls == []
    (uri,) = lane.copies(src.source_id)
    (audit,) = [a for a in lane.audits if a["event_type"] == PUT_BATCH]
    assert audit["subject"]["labels"][address_sha256(uri)]["declaration"] == "external"


def test_each_entrys_own_label_reaches_its_row(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry is labelled from another entry's declaration, from none, or
    when the label computed for it is not the one its row stores."""
    src = world.assign()
    claim = ops._claim().claim
    declared: list[write_labels.Declared] = []

    async def label_for_write(ctx: Any, d: write_labels.Declared, **_: Any) -> LabelSet:
        declared.append(d)
        return LabelSet((), (), "bot", "service_account", derived_from_run=d.derived_from_run)

    monkeypatch.setattr(turns.write_labels, "label_for_write", label_for_write)
    answer = _batch(claim, _entry("page-1", derived_from_run="run-7"), _entry("page-2"))
    assert _statuses(answer) == ["stored", "stored"]
    assert declared == [
        write_labels.Declared(labels=None, derived_from_run="run-7"),
        write_labels.Declared.implicit_empty(),
    ]
    rows = [lane.docs[assigned_uri(src.source_id, f"page-{n}")] for n in (1, 2)]
    assert [row["derived_from_run"] for row in rows] == ["run-7", ""]


def test_a_mirrored_batch_is_stored_in_the_mirror_with_each_entrys_list(
    world: ops._World,
    lane: ops._Library,
    mirror: mirrored._Mirrors,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mirrored source's batch makes its mirror more than once, stores a
    copy outside it, without its own list or outside the mirror's spend, or ends the
    batch at an entry without a list, which answers `access_missing` alone and is counted
    once the private scope is left."""
    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        ingest_lane.metrics, "record_access_withheld", lambda reason, n: counted.append((reason, n))
    )
    src = mirrored._mirrored(world)
    claim = ops._claim().claim
    bob = mirrored._list(emails=["bob@example.com"])
    answer = _batch(
        claim,
        _entry("page-1", access=mirrored._list()),
        _entry("page-2"),
        _entry("page-3", access=bob),
    )
    suffix = mirror_uri_suffix(src.source_id)
    uris = [assigned_uri(src.source_id, f"page-{n}") + suffix for n in (1, 2, 3)]
    assert [(r.status, r.source_uri, r.reason) for r in answer.results] == [
        ("stored", uris[0], ""),
        ("access_missing", "", "absent"),
        ("stored", uris[2], ""),
    ]
    rows = [lane.docs[uris[0]], lane.docs[uris[2]]]
    assert [row["namespace"] for row in rows] == [mirrored.MIRROR] * 2
    assert [access_list.from_json(row["access_json"]).emails for row in rows] == [
        ("ann@example.com",),
        ("bob@example.com",),
    ]
    billed = (ops.ORG, mirrored.MIRROR, "source_worker", src.source_id)
    assert mirror.made == 1 and billed in mirror.billed
    assert [r for r in lane.stored_at_reads if r[0] == "batch"] == [("batch", sorted(uris))]
    assert counted == [("absent", 1)]


def test_a_mirrored_batch_with_no_list_makes_no_mirror_and_stores_nothing(
    world: ops._World, lane: ops._Library, mirror: mirrored._Mirrors
) -> None:
    """Fails when a mirrored source with no mirror yet, sent entries that carry no list,
    makes a mirror, reads or stores a copy, or does not answer each entry
    `access_missing`."""
    mirrored._mirrored(world)
    claim = ops._claim().claim
    answer = _batch(claim, _entry("page-1"), _entry("page-2"))
    assert [(r.status, r.reason) for r in answer.results] == [("access_missing", "absent")] * 2
    assert (mirror.made, lane.docs, lane.stored_at_reads) == (0, {}, [])


def test_a_mirrored_batch_whose_embedding_call_was_not_sent_fails_with_that_error(
    world: ops._World, lane: ops._Library, mirror: mirrored._Mirrors
) -> None:
    """Fails when a mirrored source's batch whose embedding call was not sent, for an
    endpoint the mirror's posture refuses, answers `over_budget` or stores a copy. The
    first entry to write answers `failed` with MODEL_ENDPOINT_INSECURE and no wait, and
    an entry after it answers `not_attempted`, one without a list included."""
    mirrored._mirrored(world)
    claim = ops._claim().claim

    def held() -> None:
        raise ModelEndpointInsecure("the embedding endpoint is plain HTTP", hold_s=300.0)

    lane.embedder.during = held
    answer = _batch(claim, _entry("page-1", access=mirrored._list()), _entry("page-2"))
    assert [(r.status, r.reason) for r in answer.results] == [
        ("failed", ""),
        ("not_attempted", ""),
    ]
    first = answer.results[0]
    assert (first.error_code, first.retry_after_s) == ("MODEL_ENDPOINT_INSECURE", 0)
    assert lane.embedder.calls == 1 and lane.docs == {} and lane.audits == []


def test_a_batch_into_a_live_mirror_sets_the_latch_once_before_it_writes(
    world: ops._World,
    lane: ops._Library,
    mirror: mirrored._Mirrors,
    mirror_latch_world: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a batch into a mirror the namespace already has writes an entry while
    the deployment's mirror latch cannot be set, answers the entry that needed it other
    than `failed` with a 503's code and wait or a later one other than `not_attempted`,
    or checks the latch more than once per call."""
    checks: list[str] = []
    real = mirrors.latch_before_write

    async def counted() -> None:
        checks.append("latch")
        await real()

    monkeypatch.setattr(mirrors, "latch_before_write", counted)
    mirror.live = mirrored.MIRROR
    mirrored._mirrored(world)
    claim = ops._claim().claim
    entries = (
        _entry("page-1"),
        _entry("page-2", access=mirrored._list()),
        _entry("page-3", access=mirrored._list()),
    )
    mirror_latch_world.fault = "wrong_engine"
    refused = _batch(claim, *entries)
    assert _statuses(refused) == ["access_missing", "failed", "not_attempted"]
    failed = refused.results[1]
    assert (failed.error_code, failed.retry_after_s) == ("BACKEND_UNAVAILABLE", 5)
    assert lane.docs == {} and not mirror_latch_world.enabled and checks == ["latch"]
    mirror_latch_world.fault = ""
    checks.clear()
    answer = _batch(claim, *entries)
    assert _statuses(answer) == ["access_missing", "stored", "stored"]
    assert mirror_latch_world.enabled and checks == ["latch"] and mirror.made == 0


async def test_a_screen_of_other_text_than_the_entrys_is_refused(reads: list[list[str]]) -> None:
    """Fails when the bulk write takes an entry whose text is not the one its screen left,
    or one with no screen: it would embed a text no screen read."""
    policy = screening.ScreenPolicy("mask", allow=())
    texts = [("docs/a.md", "The quay floods at noon.", "A", "")]
    (seen,), refused = await screening.screen_until_refused("acme", "eng", texts, policy)
    assert refused is None
    entry = _KnowledgeBulkEntry(source_uri="docs/a.md", content="The quay floods.", title="A")
    with pytest.raises(RuntimeError, match="not the text its screen left"):
        writes._prescreened([entry], {"docs/a.md": seen})
    with pytest.raises(RuntimeError, match="not the text its screen left"):
        writes._prescreened([entry], {})
    same = entry.model_copy(update={"content": seen.content})
    assert writes._prescreened([same], {"docs/a.md": seen}) == {"docs/a.md": seen}


@pytest.mark.suite_gate
def test_a_refused_embedding_answers_over_budget_up_to_the_entry_a_check_cut(
    world: ops._World, lane: ops._Library, suite: Any
) -> None:
    """Fails when the gateway's refusal of the embedding call answers `over_budget` for
    the entry a required suite holds, which a put of it alone is refused for, or for an
    entry after it; the entries before it are over budget and nothing is written."""
    src = world.assign()
    claim = ops._claim().claim
    entries = _five()
    suite.passed = {ops._sha(e) for n, e in enumerate(entries) if n != 2}

    def refuse() -> None:
        raise ModelCallRefused("over budget")

    lane.embedder.during = refuse
    answer = _batch(claim, *entries)
    assert _statuses(answer) == [
        "over_budget",
        "over_budget",
        "failed",
        "not_attempted",
        "not_attempted",
    ]
    assert answer.results[2].error_code == "CHECKS_REQUIRED"
    assert lane.writes == 0
    assert list(world.detail()["checks_held"]) == [ops._key(src, "page-3")]


def test_the_audit_row_names_the_first_labels_not_computed_from_reads(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when copies whose label is computed from the writer's reads alone take
    places among the labels the call's one audit row names: past its bound, the row must
    name as many labels as it may, those of the first copies that hold one."""
    src = world.assign()
    claim = ops._claim().claim

    async def label_for_write(ctx: Any, d: write_labels.Declared, **_: Any) -> LabelSet:
        return LabelSet((), (), "bot", "service_account", derived_from_run=d.derived_from_run)

    monkeypatch.setattr(turns.write_labels, "label_for_write", label_for_write)
    bound = turns.write_labels.AUDITED_ENTRIES
    computed = [_entry(f"page-{n}") for n in range(3)]
    cited = [_entry(f"page-{n}", derived_from_run="run-7") for n in range(3, bound + 4)]
    answer = _batch(claim, *computed, *cited)
    assert _statuses(answer) == ["stored"] * (bound + 4)
    (audit,) = [a for a in lane.audits if a["event_type"] == PUT_BATCH]
    assert audit["subject"]["stored"] == bound + 4
    assert list(audit["subject"]["labels"]) == [
        address_sha256(assigned_uri(src.source_id, f"page-{n}")) for n in range(3, bound + 3)
    ]


def test_a_mirrored_batch_makes_its_mirror_only_for_a_list_it_accepts(
    world: ops._World,
    lane: ops._Library,
    mirror: mirrored._Mirrors,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mirrored source with no mirror has one made for a batch whose lists
    are all refused, or that ends before its first entry with a list: a put of each entry
    would make none. The first list accepted makes it, once."""
    _derived(world, monkeypatch, access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    claim = ops._claim(readers=["table"]).claim
    ahead = mirrored._list(age=-timedelta(minutes=10))
    refused = _batch(claim, _entry("page-1", access=ahead, labels=[]), _entry("page-2", labels=[]))
    assert [(r.status, r.reason) for r in refused.results] == [
        ("access_missing", "checked_at"),
        ("access_missing", "absent"),
    ]
    ended = _batch(claim, _entry("page-1"), _entry("page-2", access=mirrored._list(), labels=[]))
    assert _statuses(ended) == ["failed", "not_attempted"]
    assert (mirror.made, lane.docs) == (0, {})
    listed = [_entry(f"page-{n}", access=mirrored._list(), labels=[]) for n in (1, 2)]
    assert _statuses(_batch(claim, *listed)) == ["stored", "stored"]
    assert mirror.made == 1


def test_a_list_withheld_after_the_entry_that_ended_the_batch_is_not_counted(
    world: ops._World,
    lane: ops._Library,
    mirror: mirrored._Mirrors,
    monkeypatch: pytest.MonkeyPatch,
    reads: list[list[str]],
) -> None:
    """Fails when an access list withheld from an entry after the one that ended the
    batch is counted: that entry answers `not_attempted`, and the worker sends it again,
    which counts it then."""
    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        ingest_lane.metrics, "record_access_withheld", lambda reason, n: counted.append((reason, n))
    )
    mirrored._mirrored(world)
    claim = ops._claim().claim

    async def refusing(s: Any) -> Controls:
        return Controls(s.source_id, secret_policy="refuse")

    monkeypatch.setattr(turns.source_controls, "controls_of", refusing)
    turns._turn_controls.clear()
    try:
        answer = _batch(
            claim,
            _entry("page-1", access=mirrored._list()),
            _entry("page-2", f"key {CLOUD}", access=mirrored._list()),
            _entry("page-3"),
        )
    finally:
        turns._turn_controls.clear()
    assert _statuses(answer) == ["stored", "failed", "not_attempted"]
    assert counted == []


def test_a_list_sent_to_a_namespace_source_ends_the_batch_as_its_put_is_refused(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when an entry that sends an access list to a source every reader of its
    namespace reads is answered otherwise than its put is refused (VALIDATION_FAILED,
    `namespace_source`), when an entry before it is not stored, or one after it is."""
    src = world.assign()
    claim = ops._claim().claim
    answer = _batch(
        claim, _entry("page-1"), _entry("page-2", access=mirrored._list()), _entry("page-3")
    )
    assert _statuses(answer) == ["stored", "failed", "not_attempted"]
    assert (answer.results[1].error_code, answer.results[1].reason) == (
        "VALIDATION_FAILED",
        "namespace_source",
    )
    assert lane.copies(src.source_id) == _uris(src, "page-1")


class _Vectors:
    """The vectors the library's live chunks hold, by embedding input, and the addresses
    each lookup at a write's own addresses named."""

    def __init__(self) -> None:
        self.stored: dict[str, list[float]] = {}
        self.lookups: list[list[str]] = []


@pytest.fixture
def vectors(lane: ops._Library, monkeypatch: pytest.MonkeyPatch) -> _Vectors:
    fake = _Vectors()
    insert_chunks = knowledge_repo.insert_chunks  # the library's

    async def inserted(batch: Any, **kw: Any) -> int:
        fake.stored.update({r["embed_input_sha256"]: list(r["embedding"]) for r in batch})
        return await insert_chunks(batch, **kw)

    async def vectors_by_input(
        org: str,
        namespace: str,
        model: str,
        dim: int,
        shas: Any,
        *,
        from_copy: bool,
        source_uris: Any = None,
    ) -> dict[str, list[float]]:
        if source_uris is not None:
            fake.lookups.append(list(source_uris))
        return {sha: fake.stored[sha] for sha in shas if sha in fake.stored}

    monkeypatch.setattr(knowledge_repo, "insert_chunks", inserted)
    monkeypatch.setattr(copy_repo, "vectors_by_input", vectors_by_input)
    return fake


def test_a_new_revision_of_a_held_text_is_written_whole_with_its_vectors_reused(
    world: ops._World, lane: ops._Library, vectors: _Vectors, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy that holds the entry's text under another revision costs an
    embedding call or a row write of its own (put's `keeps_chunks`), is not written whole
    in the batch's one chunks insert and one documents commit, or when its windows are
    not looked up at the batch's addresses; a new text beside them embeds its own windows
    alone."""
    src = world.assign()
    claim = ops._claim().claim
    entries = [_entry(f"page-{n}") for n in (1, 2, 3)]
    assert _statuses(_batch(claim, *entries)) == ["stored"] * 3
    calls, writes = lane.embedder.calls, lane.writes
    vectors.lookups.clear()
    commits: list[int] = []

    async def row_alone(*_: Any, **__: Any) -> bool:
        raise AssertionError("a batch writes no copy's row alone")

    async def insert_many(batch: Any, **kw: Any) -> int:
        commits.append(len(batch))
        return await lane.insert_many(batch, **kw)

    monkeypatch.setattr(turns, "keeps_chunks", row_alone)
    monkeypatch.setattr(documents_repo, "insert_many", insert_many)
    moved = [{**e, "revision": "r2"} for e in entries]
    assert _statuses(_batch(claim, *moved)) == ["stored"] * 3
    # One chunks insert, then the three rows in one commit.
    assert (lane.embedder.calls, commits, lane.writes) == (calls, [3], writes + 4)
    assert vectors.lookups == [_uris(src, "page-1", "page-2", "page-3")]
    assert all(
        lane.chunk_revisions.get((uri, lane.docs[uri]["version"])) == lane.docs[uri]["revision"]
        for uri in _uris(src, "page-1", "page-2", "page-3")
    )
    sent: list[list[str]] = []
    embed_many = lane.embedder.embed_many

    async def recorded(texts: list[str]) -> list[list[float]]:
        sent.append(list(texts))
        return await embed_many(texts)

    monkeypatch.setattr(lane.embedder, "embed_many", recorded)
    changed = _entry("page-3", "# page-3\n\nThe quay floods at the spring tide.", revision="r3")
    assert _statuses(_batch(claim, {**moved[0], "revision": "r3"}, changed)) == ["stored"] * 2
    assert len(sent) == 1 and len(sent[0]) == 1 and "spring tide" in sent[0][0]


@pytest.mark.parametrize("policy", ["mask", "hold"])
def test_no_value_the_screen_takes_out_reaches_the_embedder(
    world: ops._World,
    lane: ops._Library,
    monkeypatch: pytest.MonkeyPatch,
    reads: list[list[str]],
    policy: str,
) -> None:
    """Fails when a credential-shaped value in a batch's text reaches the embedding call
    or the stored copy, or a window that holds a held value's placeholder is embedded
    rather than stored with no vector, as a put stores it."""
    src = world.assign()
    claim = ops._claim().claim

    async def controls_of(s: Any) -> Controls:
        return Controls(s.source_id, secret_policy=policy)

    sent: list[str] = []
    rows: list[dict[str, Any]] = []
    embed_many = lane.embedder.embed_many
    insert_chunks = knowledge_repo.insert_chunks  # the library's

    async def recorded(texts: list[str]) -> list[list[float]]:
        sent.extend(texts)
        return await embed_many(texts)

    async def inserted(batch: Any, **kw: Any) -> int:
        rows.extend(batch)
        return await insert_chunks(batch, **kw)

    async def insert_held(batch: Any, **_: Any) -> int:
        return len(batch)

    async def stored_rows(org: str, namespace: str, keys: Any, **_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(turns.source_controls, "controls_of", controls_of)
    monkeypatch.setattr(lane.embedder, "embed_many", recorded)
    monkeypatch.setattr(knowledge_repo, "insert_chunks", inserted)
    monkeypatch.setattr(held_items, "insert_held", insert_held)
    monkeypatch.setattr(held_items, "stored_rows", stored_rows)
    turns._turn_controls.clear()
    try:
        answer = _batch(
            claim, _entry("page-1"), _entry("page-2", f"Moorings.\n\nkey {CLOUD}"), _entry("page-3")
        )
    finally:
        turns._turn_controls.clear()
    assert _statuses(answer) == ["stored"] * 3
    uri = assigned_uri(src.source_id, "page-2")
    assert sent and not any(CLOUD in text for text in sent)
    assert CLOUD not in lane.docs[uri]["content"]
    held = [r for r in rows if r["embed_last_error"] == screen.HELD_UNEMBEDDED]
    assert all(r["embedding"] for r in rows if r not in held)
    assert len(sent) == len(rows) - len(held)
    if policy == "mask":
        assert screen.mask("cloud_key") in lane.docs[uri]["content"] and held == []
    else:
        assert held and all(r["source_uri"] == uri and r["embedding"] == [] for r in held)


def test_the_unchanged_rule_is_one_text_comparison_for_put_and_the_batch(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when put or the batch decides `unchanged` by a text comparison of its own
    rather than `same_content`: answering no, a copy of the same text and revision is
    written by both, and put writes no row alone; answering yes, a new text at the copy's
    revision is `unchanged` for both."""
    world.assign()
    claim = ops._claim().claim
    assert _statuses(_batch(claim, _entry("page-1"), _entry("page-2"))) == ["stored"] * 2

    async def row_alone(*_: Any, **__: Any) -> bool:
        raise AssertionError("no row is written alone for a text the rule does not hold")

    monkeypatch.setattr(turns, "keeps_chunks", row_alone)
    monkeypatch.setattr(turns, "same_content", lambda held, seen: False)
    assert _statuses(_batch(claim, _entry("page-1"))) == ["stored"]
    assert ops._put(claim, _entry("page-2")).status == "stored"
    monkeypatch.setattr(turns, "same_content", lambda held, seen: True)
    assert _statuses(_batch(claim, _entry("page-1", "# page-1\n\nNot the copy's."))) == [
        "unchanged"
    ]
    assert ops._put(claim, _entry("page-2", "# page-2\n\nNor this.")).status == "unchanged"


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
def test_a_batch_whose_replay_store_cannot_answer_is_refused(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a keyed put_batch whose replay store cannot answer is let through to its
    handler under either storage authority, rather than refused 503 to be sent again with
    its key: run without its stored answer, a batch sent again could answer otherwise than
    the first."""

    async def down(*_: Any) -> idempotency.CacheResult:
        raise idempotency.unanswered()

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(idempotency, "check_owned" if postgres else "check", down)
    target = gates.Target(
        org=ops.ORG, namespace=ops.HOME, named_namespace=ops.HOME, register_namespace=ops.HOME
    )
    batch = KnowledgeSourceWorkerPutBatchInput(**_body("claim", _entry("page-1")))
    with pytest.raises(BackendUnavailableError) as refused:
        asyncio.run(
            gates.idempotency_check(
                knowledge_source_worker_put_batch,
                ops._worker(),
                target,
                "batch-1",
                batch,
                transport="http",
            )
        )
    assert refused.value.status_code == 503 and refused.value.extra["retryable"] is True
