"""Under the Postgres authority, with Postgres refusing every connection, an op whose
rows Postgres holds, or whose write passes a refusal check Postgres holds, answers 503
POSTGRES_UNAVAILABLE and writes nothing to ClickHouse: it never falls back to a
ClickHouse-only path.

Every memory.* and knowledge.* op of the registry is sent here (`BODIES`) or exempt with
its reason (`EXEMPT`), so a new op fails the census until it is classified. The five
ops of a source worker's turn that refuse a caller that is no worker before any row
(`_TURNS`), and the worker's poll, are sent as that caller and once more as a worker,
where each answers 503 the same way. ClickHouse answers a live shared copy, a matching
chunk, a matching document and its clock, an anchor of the configured repository, and
the caller's open user-correction offers, a correction event and a decline, so a
demotion, a document search, a grep, a covering read, a move and a user-correction
decision reach the step that asks Postgres, and no other row. The only ClickHouse write
allowed is a lease in `loom._migration_lock`, such as the per-key lease a write takes in
ClickHouse, which the Postgres head replaces.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.core import ch, instances, pg
from server.core.leases import LOCK_TABLE
from server.knowledge.app import source_worker_turns
from server.knowledge.store import source_candidates
from server.memory.app import for_file
from server.memory.store import user_corrections
from server.observability import capture_consent
from server.operations.registry import ALL_OPERATIONS
from server.settings import settings
from tests.unit.ch_fake import RecordingCH, Statement

_IDENT = {"org": "o", "namespace": "n", "agent": "a"}
_KEY = {**_IDENT, "memory_key": "k"}
_TEXT = {**_KEY, "memory_type": "semantic", "value": "a stored text"}
_URI = "doc://shapes/0"
_DOC = {"org": "o", "namespace": "n", "source_uri": _URI}
_ID = str(uuid.UUID(int=7))
_SPAN = {"valid_from": "2020-01-05T00:00:00Z", "valid_to": "2020-01-15T00:00:00Z"}
_QUERY = {**_IDENT, "query": "stored text"}
_JOB = {"org": "o", "namespace": "n", "ingestion_id": _ID}
# The caller's open user-correction offers: one whose accept writes its instruction, and
# one that names the stated key `k`, whose accept reads that key's row first.
_GROUP = "a" * 16
_STATED_GROUP = "b" * 16
_OFFER = {"org": "o", "namespace": "n", "offer_id": f"uc_{_GROUP}"}
# The configured repository's trunk code namespace, and a file one of its documents covers.
_TRUNK = "code-shapes"
_FILE = "src/shapes.py"

# The case, then the op it sends and its body.
BODIES: dict[str, tuple[str, dict[str, Any]]] = {
    "memory.set": ("memory.set", _TEXT),
    "memory.set.if_match": ("memory.set", {**_TEXT, "if_match_sha256": "0" * 64}),
    "memory.set.proposed": (
        "memory.set",
        {**_TEXT, "proposed": True, "citations": [{"ref": {"key": _URI}, "quote": "a document"}]},
    ),
    "memory.set_from_messages": (
        "memory.set_from_messages",
        {**_KEY, "messages": [{"content": "I live in Paris."}]},
    ),
    "memory.append_batch": (
        "memory.append_batch",
        {**_IDENT, "entries": [{"memory_key": "k", "value": "v"}]},
    ),
    "memory.import": ("memory.import", {**_IDENT, "entries": [{"memory_key": "k", "value": "v"}]}),
    "memory.import_curated": ("memory.import_curated", {**_DOC, "content": "a document"}),
    # The key filter reads the authority's heads of its keys before any suggestion.
    "memory.suggestions.keys": (
        "memory.suggestions",
        {"org": "o", "namespace": "n", "memory_keys": ["k"]},
    ),
    # Its chunks are ClickHouse's alone, but their insert passes the refusal fence, which
    # Postgres holds under its authority.
    "memory.import_evidence": (
        "memory.import_evidence",
        {**_IDENT, "chunks": [{"session_id": "s", "content": "a chunk"}]},
    ),
    "memory.pin": ("memory.pin", _TEXT),
    "memory.unpin": ("memory.unpin", _KEY),
    "memory.lock": ("memory.lock", {**_KEY, "reason": "held"}),
    "memory.unlock": ("memory.unlock", _KEY),
    "memory.touch": ("memory.touch", {**_KEY, "ttl_seconds": 60}),
    "memory.update": ("memory.update", {**_KEY, "value": "another text"}),
    "memory.update_by_id": ("memory.update_by_id", {**_IDENT, "memory_id": _ID, "value": "v"}),
    "memory.amend": ("memory.amend", {**_KEY, "value": "v", **_SPAN}),
    "memory.apply_everywhere": (
        "memory.apply_everywhere",
        {"org": "o", "namespace": "n", "memory_key": "k"},
    ),
    "memory.apply": (
        "memory.apply",
        {**_IDENT, "target": {"keys": ["k"]}, "action": "delete", "reason": "gone"},
    ),
    "memory.delete": ("memory.delete", _KEY),
    "memory.delete_version": ("memory.delete_version", {**_KEY, "version": "1"}),
    "memory.clear": ("memory.clear", {**_IDENT, "confirm_subject": "a"}),
    "memory.restore": ("memory.restore", _KEY),
    "memory.move": ("memory.move", {**_IDENT, "from_key": "k", "to_key": "k2"}),
    "memory.copy_to": (
        "memory.copy_to",
        {**_KEY, "from_org": "o", "from_namespace": "n2", "to_namespace": "n2"},
    ),
    "memory.cross_promote": (
        "memory.cross_promote",
        {"from_org": "o", "from_namespace": "n", "from_memory_id": _ID, "to_namespace": "n2"},
    ),
    "memory.bulk_set": (
        "memory.bulk_set",
        {**_IDENT, "entries": [{"memory_key": "k", "memory_type": "semantic", "value": "v"}]},
    ),
    "memory.promote": ("memory.promote", _KEY),
    "memory.demote": ("memory.demote", _KEY),
    "memory.redact": ("memory.redact", {"org": "o", "memory_id": _ID, "version": "1"}),
    "memory.reject": ("memory.reject", _KEY),
    "memory.verify": ("memory.verify", {**_IDENT, "memory_id": _ID}),
    "memory.outcome": ("memory.outcome", {**_KEY, "outcome": "positive"}),
    "memory.get": ("memory.get", _KEY),
    "memory.get_by_id": ("memory.get_by_id", {"org": "o", "memory_id": _ID}),
    "memory.bulk_get": ("memory.bulk_get", {**_IDENT, "memory_keys": ["k"]}),
    "memory.history": ("memory.history", _KEY),
    "memory.provenance": ("memory.provenance", _KEY),
    "memory.evidence": ("memory.evidence", _KEY),
    "memory.related": ("memory.related", _KEY),
    "memory.chain": ("memory.chain", _KEY),
    "memory.changes": ("memory.changes", {**_IDENT, "since": "2020-01-01T00:00:00Z"}),
    "memory.list": ("memory.list", _IDENT),
    "memory.dedup_list": ("memory.dedup_list", {"org": "o", "namespace": "n"}),
    "memory.definitions.disputes": ("memory.definitions.disputes", _IDENT),
    # The shared heads hold the definitions it lists and the copy it traces.
    "memory.definitions.list": ("memory.definitions.list", {"org": "o", "namespace": "n"}),
    "memory.lineage": ("memory.lineage", _KEY),
    "memory.search": ("memory.search", _QUERY),
    "memory.search_trace": ("memory.search_trace", _QUERY),
    "memory.ask": ("memory.ask", _QUERY),
    "memory.brief": ("memory.brief", _QUERY),
    "memory.demonstrate": ("memory.demonstrate", _QUERY),
    "memory.user_corrections.accept.me": (
        "memory.user_corrections.accept",
        {**_OFFER, "agent": "a", "apply_to": "me"},
    ),
    "memory.user_corrections.accept.team": (
        "memory.user_corrections.accept",
        {**_OFFER, "agent": "a", "apply_to": "team"},
    ),
    "memory.user_corrections.accept.stated": (
        "memory.user_corrections.accept",
        {**_OFFER, "agent": "a", "offer_id": f"uc_{_STATED_GROUP}", "apply_to": "team"},
    ),
    # Each writes only user-correction events, through the refusal fence, which Postgres
    # holds under its authority.
    "memory.user_corrections.decline": ("memory.user_corrections.decline", _OFFER),
    "memory.user_corrections.dismiss": (
        "memory.user_corrections.dismiss",
        {"org": "o", "namespace": "n", "memory_key": "k"},
    ),
    "memory.user_corrections.undecline": (
        "memory.user_corrections.undecline",
        {"org": "o", "namespace": "n", "subject": "package manager"},
    ),
    "erasure.request.user_id": (
        "erasure.request",
        {"org": "o", "scope_type": "user_id", "scope_value": "u", "requester": "ops@example.com"},
    ),
    "knowledge.add": ("knowledge.add", {**_DOC, "content": "a document"}),
    "knowledge.upsert": ("knowledge.upsert", {**_DOC, "content": "a document"}),
    "knowledge.bulk_add": (
        "knowledge.bulk_add",
        {"org": "o", "namespace": "n", "entries": [{"source_uri": _URI, "content": "a document"}]},
    ),
    "knowledge.update_metadata": ("knowledge.update_metadata", _DOC),
    "knowledge.get": ("knowledge.get", _DOC),
    "knowledge.outline": ("knowledge.outline", _DOC),
    "knowledge.delete": ("knowledge.delete", _DOC),
    "knowledge.bulk_delete": (
        "knowledge.bulk_delete",
        {"org": "o", "namespace": "n", "source_uris": [_URI]},
    ),
    "knowledge.move": (
        "knowledge.move",
        {"org": "o", "namespace": "n", "to_namespace": "n2", "source_uris": [_URI]},
    ),
    "knowledge.restore": ("knowledge.restore", _DOC),
    "knowledge.search": ("knowledge.search", {"org": "o", "namespace": "n", "query": "document"}),
    "knowledge.grep": ("knowledge.grep", {"org": "o", "namespace": "n", "pattern": "document"}),
    "knowledge.covering": (
        "knowledge.covering",
        {"org": "o", "namespace": "n", "repo": _TRUNK, "path": _FILE},
    ),
    # A report is a Postgres head under its authority: both read it there.
    "knowledge.reports.get": (
        "knowledge.reports.get",
        {"org": "o", "namespace": "n", "report_id": "r"},
    ),
    "knowledge.reports.list": ("knowledge.reports.list", {"org": "o", "namespace": "n"}),
    "knowledge.dataset_get": ("knowledge.dataset_get", _DOC),
    "knowledge.dataset_approve": (
        "knowledge.dataset_approve",
        {**_DOC, "dataset_id": "d", "snapshot_id": "s"},
    ),
    # Its upload row is Postgres's under the Postgres authority.
    "knowledge.ingest": ("knowledge.ingest", {**_DOC, "upload_id": _ID}),
    "knowledge.ingest_status": ("knowledge.ingest_status", _JOB),
    "knowledge.ingest_cancel": ("knowledge.ingest_cancel", _JOB),
    "knowledge.ingest_retry": ("knowledge.ingest_retry", _JOB),
    # The registry its cards are read from is Postgres's under its authority.
    "knowledge.catalog": ("knowledge.catalog", {"org": "o", "namespace": "n"}),
    # The registry its pages are read from is Postgres's under its authority.
    "knowledge.source.list_org": ("knowledge.source.list_org", {"org": "o"}),
    # The namespace's mirrored sources are read from the registry, Postgres's under its
    # authority, before the item's document head.
    "knowledge.access.explain": (
        "knowledge.access.explain",
        {"org": "o", "namespace": "n", "item": "doc.md", "principal": "carol@example.com"},
    ),
    # The namespace's sources are read from the registry, Postgres's under its authority,
    # before any document head or stored link.
    "knowledge.source.locate": (
        "knowledge.source.locate",
        {"org": "o", "namespace": "n", "entries": ["notion:x"]},
    ),
    # The source it names is read from the registry, Postgres's under its authority,
    # before any held row is read or written.
    "knowledge.source.held": (
        "knowledge.source.held",
        {
            "org": "o",
            "namespace": "n",
            "name": "src",
            "action": "purge",
            "item_id": "ab",
            "confirm": "ab",
        },
    ),
    "knowledge.source.remove": (
        "knowledge.source.remove",
        {"org": "o", "namespace": "n", "name": "src", "confirm": "src"},
    ),
    "knowledge.source.worker.commit": (
        "knowledge.source.worker.commit",
        {"org": "o", "namespace": "n", "name": "src", "claim": "c", "seq": 1},
    ),
    # The status reads the source it names from the registry, Postgres's under its
    # authority, before its label counts.
    "knowledge.links.audit": (
        "knowledge.links.audit",
        {"org": "o", "namespace": "n", "source": "src", "extractor": "e1"},
    ),
    # The namespace's index state is Postgres's under its authority: each op reads it
    # first, and a set writes its method there.
    "knowledge.vector_search_set": (
        "knowledge.vector_search_set",
        {"org": "o", "namespace": "n", "method": "brute_force"},
    ),
    "knowledge.vector_search_status": (
        "knowledge.vector_search_status",
        {"org": "o", "namespace": "n"},
    ),
}

# Why an op is not sent here, as measured with Postgres refusing every connection.
_CLICKHOUSE_ROWS = "its rows are ClickHouse's alone in both modes"
_CLICKHOUSE_COPY = (
    "reads ClickHouse's copy of live rows without the barrier or any other Postgres read, "
    "so it answers with Postgres down"
)
_NO_ROW_FOUND = (
    "starts from a ClickHouse row the test does not hold, so it answers before any Postgres step"
)
_DIAGNOSTIC = "a diagnostic: it reports Postgres as unanswered and answers"
_ROLLOUT = "refused until every replica serves it, before any storage step"
_SIGNED_IN = (
    "refuses a caller with no signed-in identity, as the test's is, before it reads or "
    "writes its rows"
)
_STATIC = "answers from the deployment's configuration"
_NO_WORKER = (
    "its turn proof refuses a caller that is no service account, as the test's is, with "
    "CLAIM_LOST before it reads the registry or any other row"
)
_NO_WORKER_CLAIM = (
    "answers a caller that is no service account, as the test's is, `none` before it reads "
    "a source; the features it adds for a fleet at a migration are read from the "
    "heartbeats, Postgres's under its authority, and a fleet it could not read adds none"
)
_DOCUMENTS_DROPPED = (
    "finds no memory row for the file in the test's ClickHouse, so it asks Postgres for no "
    "head of one (a row found is kept only by its Postgres head, and the read answers 503); "
    "its documents part asks Postgres for the heads of its page and is dropped, noted, "
    "while Postgres does not answer"
)

EXEMPT: dict[str, str] = {
    **dict.fromkeys(
        (
            # A namespace's composite reads are rows of `loom.knowledge_composites`.
            "knowledge.composite.list",
            "knowledge.composite.remove",
            "knowledge.composite.set",
            "knowledge.corrections.get",
            "knowledge.corrections.list",
            "knowledge.dedup_resolve",
            "knowledge.gaps.draft",
            "knowledge.gaps.list",
            "knowledge.legal_hold.get",
            "knowledge.legal_hold.list",
            "knowledge.legal_hold.place",
            "knowledge.legal_hold.release",
            "knowledge.legal_hold.update",
            "knowledge.query_history.list",
            "knowledge.query_history.remove",
            "knowledge.reads",
            "knowledge.schema_checks.get",
            "knowledge.schema_checks.list",
            "knowledge.source.add",
            "knowledge.source.check",
            "knowledge.source.exclude",
            "knowledge.source.inspect",
            "knowledge.source.list",
            "knowledge.source.live",
            "knowledge.source.parse_links",
            "knowledge.source.push_configure",
            "knowledge.source.push_confirm",
            "knowledge.source.push_status",
            "knowledge.source.rotate",
            "knowledge.source.sync_now",
            "knowledge.source.update",
            "knowledge.suites.add_draft",
            "knowledge.suites.dismiss_drafts",
            "knowledge.suites.get",
            "knowledge.suites.list",
            "knowledge.suites.results",
            "knowledge.suites.submit_results",
            "memory.auto_retirements",
            "memory.copy_rule.delete",
            "memory.copy_rule.list",
            "memory.copy_rule.run",
            "memory.copy_rule.set",
            "memory.digests",
            "memory.extraction_retry_mine",
            "memory.extraction_status",
            "memory.extraction_status_mine",
            "memory.link",
            "memory.recall",
            "memory.record.conflicts",
            "memory.record.history",
            "memory.record.query",
            "memory.record.write",
            "memory.search_trace_log",
            "memory.user_corrections.list",
        ),
        _CLICKHOUSE_ROWS,
    ),
    **dict.fromkeys(
        (
            "knowledge.dedup_list",
            "knowledge.list",
            "memory.agents_list",
            "memory.aggregate",
            "memory.backlinks",
            "memory.export_evidence",
            "memory.exposure_summary",
            "memory.health",
            "memory.keys",
            "memory.outline",
            "memory.owner_report",
            "memory.proposals",
            "memory.stack",
            "memory.statuses",
            "memory.timeline",
        ),
        _CLICKHOUSE_COPY,
    ),
    **dict.fromkeys(
        (
            "knowledge.citations.check",
            "knowledge.query",
            "knowledge.source.set_retention",
            "knowledge.source.set_rules",
            "knowledge.synthesize",
            "memory.assign_category",
            "memory.clean_up",
            "memory.consolidate",
            "memory.consolidate_apply",
            "memory.dedup_collapse",
            "memory.dedup_resolve",
            "memory.instructions_plan",
            "memory.instructions_sync",
            "memory.outcome_run",
            "memory.reindex",
            "memory.resolve_orphan_duplicates",
            # It reads the heads of the memories its rows name, and the test's ClickHouse
            # holds no such row.
            "memory.change_requests",
            # Its ids name suggestions, which the test's ClickHouse does not hold.
            "memory.suggestion_decide",
            "memory.sweep_expired",
        ),
        _NO_ROW_FOUND,
    ),
    **dict.fromkeys(("knowledge.inspect", "memory.inspect"), _DIAGNOSTIC),
    **dict.fromkeys(
        (
            "knowledge.corrections.apply",
            "knowledge.corrections.cancel",
            "knowledge.corrections.checkpoint",
            "knowledge.corrections.close",
            "knowledge.corrections.open",
            "knowledge.query_history.add",
            "knowledge.reports.evidence",
            "knowledge.reports.request_removal",
            "knowledge.reports.submit",
            "knowledge.reports.update",
            "knowledge.schema_checks.run",
            "knowledge.schema_checks.set",
            "knowledge.source.import_archive",
            # Every action passes the fleet gate first.
            "knowledge.suites.decision_label",
            # A draw and a close pass the fleet gate first, which reads the heartbeats; a get
            # reads the task's rows, ClickHouse's alone, then its items' document heads and
            # decision records, Postgres's under its authority.
            "knowledge.suites.decision_sample",
            "knowledge.suites.publish",
            # Its kinds gate reads the heartbeats, Postgres's under its authority, and an
            # unread fleet refuses.
            "memory.set_aside",
            "memory.suggest_change",
        ),
        _ROLLOUT,
    ),
    **dict.fromkeys(
        (
            "knowledge.composite.approve",
            "knowledge.draft_decide",
            "knowledge.links.confirm",
            "knowledge.source.worker_accounts",
            "knowledge.source.worker_approve",
            "knowledge.source.worker_assign",
            "knowledge.source.worker_assign_preview",
            "knowledge.source.worker_capabilities",
            "knowledge.source.worker_disconnect",
            "knowledge.source.worker_enroll",
            "knowledge.source.worker_link",
            "knowledge.source.worker_preview",
            "knowledge.source.worker_profiles",
            "knowledge.source.worker_register",
            "knowledge.source.worker_resources",
            "knowledge.source.worker_unlink",
            "memory.change_request_decide",
            "memory.move_to_team",
            "memory.proposal_decide",
        ),
        _SIGNED_IN,
    ),
    "knowledge.formats": _STATIC,
    "knowledge.source.worker.claim": _NO_WORKER_CLAIM,
    **dict.fromkeys(
        (
            "knowledge.source.worker.put",
            "knowledge.source.worker.put_batch",
            "knowledge.source.worker.put_identities",
            "knowledge.source.worker.renew",
            "knowledge.source.worker.stored",
        ),
        _NO_WORKER,
    ),
    "memory.for_file": _DOCUMENTS_DROPPED,
}

_SHARED = {
    "memory_key": "k",
    "value": '"a stored text"',
    "memory_type": "semantic",
    "confidence": 1.0,
    "promoted_from": [],
    "promotion_event": "manual",
    "promoted_from_candidate_id": None,
    "promoted_by": "a",
    "rationale": "",
    "promoted_at": datetime(2026, 1, 1),
    "reversible_until": None,
    "tombstoned_at": None,
    "version": 1,
}
_DOCUMENT = {
    "namespace": "n",
    "source_uri": _URI,
    "revision": 1,
    "text_bytes": 10,
    "hit": 1,
    "hidden_json": "",
    "hidden_visible": [],
    "source_class": "asserted",
    "content": "a document",
}
_OFFERS = [
    {
        "group_key": group,
        "n": 2,
        "subject": "package manager",
        "claim": "uses npm",
        "instruction": "Use pnpm, not npm.",
        "stated_key": stated_key,
        "repo_tag": "",
        "reopened": 0,
        "source_class": "derived",
    }
    for group, stated_key in ((_GROUP, ""), (_STATED_GROUP, "k"))
]
# A served correction of `k`, answered to the dismiss's read of the rows it rewrites. Its
# claim stops the dismiss at the refusal probe that blanks forgotten text.
_EVENT = user_corrections.event_row(
    org="o",
    namespace="n",
    kind="correction",
    group_key=_GROUP,
    event_id="e",
    observed_at=datetime(2026, 1, 1),
    subject="package manager",
    claim="uses npm",
    memory_key="k",
    served=1,
)
# The caller's decline of the offer, answered to the undecline's read. A decline holds a
# subject and no text, so the undecline reaches the refusal fence of the insert.
_DECLINE = user_corrections.event_row(
    org="o",
    namespace="n",
    kind="decline",
    group_key=_GROUP,
    event_id="d",
    observed_at=datetime(2026, 1, 1),
    subject="package manager",
)
# A live file anchor of the document's section on `_FILE`, answered to the covering read.
_ANCHOR = {
    "namespace": "n",
    "source_uri": _URI,
    "section_key": "k1",
    "section_path": ["Shapes"],
    "section_sha256": "b" * 64,
    "anchor_key": "a1",
    "channel": "frontmatter",
    "kind": "file",
    "declared": _FILE,
    "path": _FILE,
    "qualified_name": "",
    "start_line": 0,
    "end_line": 0,
    "state": "fresh",
    "glob_class": "",
    "glob_rank": 0,
    "tracks": 0,
    "cited_names": [],
}
_CHUNK = {
    "namespace": "n",
    "source_uri": _URI,
    "chunk_idx": 0,
    "doc_version": 1,
    "content": "a document",
    "context": "",
    "tags": [],
    "chunk_metadata": "",
    "ingested_at": None,
    "agent": "-",
    "session_id": "-",
    "source_class": "",
    "distance": 0.1,
}


@pytest.fixture
def down(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """A Postgres-authority server whose Postgres refuses every connection, over a
    ClickHouse that answers a live shared copy, a chunk, a document, its clock, an anchor
    of the configured repository, the caller's open user-correction offers, a correction
    event and a decline, and no other row, and records each call."""
    import asyncpg

    from server.transport import http as http_mod

    attempts: list[str] = []

    async def refused(*_a: Any, **_k: Any) -> Any:
        attempts.append("connect")
        raise ConnectionRefusedError(111, "Connection refused")

    async def admit(*_a: Any, **_k: Any) -> None:
        return None

    async def consent_off(*_a: Any, **_k: Any) -> str:
        return "off"

    recording = (
        RecordingCH(strict=False)
        .on("FROM loom.shared FINAL", [_SHARED])
        # knowledge.search's ranking of the chunks' coded copies, then its read of the
        # hit's chunk row at its key.
        .on(re.compile(r"AS distance\s+FROM loom\.chunk_ivf\b"), [_CHUNK])
        .on(f"AS revision, {source_candidates.HIT_FIELDS} FROM loom.chunks", [_CHUNK])
        # knowledge.grep's key, size and text reads of the document.
        .on(re.compile(r"SELECT namespace, source_uri\s+FROM loom\.documents FINAL"), [_DOCUMENT])
        .on("length(content) AS text_bytes", [_DOCUMENT])
        .on(re.compile(r"revision, content\s+FROM loom\.documents FINAL"), [_DOCUMENT])
        .on("toUnixTimestamp64Milli(now64(3))", [{"cutoff_ms": 1_767_225_600_000}])
        # knowledge.covering's read of the anchors on the file.
        .on(re.compile(r"cited_names\s+FROM loom\.document_anchors FINAL"), [_ANCHOR])
        .on(user_corrections._OPEN_OFFERS_HAVING, _OFFERS)
        .on(user_corrections._REWRITE_TAILS["key"], [_EVENT])
        .on(user_corrections._REWRITE_TAILS["decline"], [_DECLINE])
    )
    monkeypatch.setattr(ch, "_ch", recording)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "pg_dsn", "postgres://loom@db.invalid:5432/loom")
    monkeypatch.setattr(settings, "auth_required", False)
    # The repository a covering read names: the deployment's scalar code entry.
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", _TRUNK)
    monkeypatch.setattr(settings, "code_repo", "example/shapes")
    monkeypatch.setattr(asyncpg, "create_pool", refused)
    monkeypatch.setattr(asyncpg, "connect", refused)
    monkeypatch.setattr(pg, "_pools", {})
    # The admission gates read their own registries; the op's storage path is the subject.
    # So does the transport's read of a namespace's capture consent, Postgres's under
    # its authority, for an op that keeps a payload: an unanswered one reads as off, and
    # with it in, an attempt a case records need not be the handler's.
    monkeypatch.setattr(capture_consent, "resolve_or_off", consent_off)
    monkeypatch.setattr("server.transport.gates.admitted", admit)
    monkeypatch.setattr("server.knowledge.app.session_admission.require", admit)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    with TestClient(app, raise_server_exceptions=False) as client:
        yield {"client": client, "ch": recording, "attempts": attempts}


def _writes(calls: list[Statement]) -> list[str]:
    """The ClickHouse writes among `calls`, a lease in the lease table aside."""
    out = []
    for s in calls:
        if s.kind == "insert":
            target = str(s.table)
        elif s.kind == "execute" and not s.sql.lstrip().upper().startswith(("SELECT", "WITH")):
            target = " ".join(s.sql.split())[:80]
        else:
            continue
        if LOCK_TABLE not in target:
            out.append(target)
    return out


def test_every_memory_and_knowledge_op_is_sent_or_exempt() -> None:
    # Fails when an op is added to the memory or knowledge plane without a body here or
    # an exemption that says why, or is listed in both.
    ops = {o.name for o in ALL_OPERATIONS if o.name.startswith(("memory.", "knowledge."))}
    sent = {op for op, _ in BODIES.values()}
    assert sorted(ops - sent - set(EXEMPT)) == []
    assert sorted(sent & set(EXEMPT)) == []
    assert sorted(set(EXEMPT) - ops) == []


@pytest.mark.parametrize("case", list(BODIES))
def test_an_op_postgres_backs_answers_503_and_writes_no_clickhouse_row(
    down: dict[str, Any], case: str
) -> None:
    # Fails when the op answers from ClickHouse alone, or writes a ClickHouse row, while
    # Postgres is unreachable.
    op, body = BODIES[case]
    r = down["client"].post(f"/v1/{op}", json=body)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "POSTGRES_UNAVAILABLE", r.text
    assert down["attempts"], f"{case} answered 503 without trying Postgres"
    assert _writes(down["ch"].calls) == []


def test_a_file_read_serves_no_document_while_postgres_is_down(
    down: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when memory.for_file serves a covering row from ClickHouse alone: its documents
    # part asks Postgres for the heads of its page, and is dropped when none answers.
    # The part's time limit is out of the way: on a slow host it ends the part before
    # Postgres is asked, and the note names the time, not the store.
    monkeypatch.setattr(for_file, "_DOCUMENTS_SECONDS", 60.0)
    body = {**_IDENT, "path": _FILE, "include_documents": True, "extra_namespaces": [_TRUNK]}
    r = down["client"].post("/v1/memory.for_file", json=body)
    assert r.status_code == 200, r.text
    answer = r.json()
    assert "documents" not in answer, answer
    noted = answer.get("degraded", [])
    assert any("documents_dropped (POSTGRES_UNAVAILABLE" in n for n in noted), answer
    assert down["attempts"], "the documents part answered without trying Postgres"
    assert _writes(down["ch"].calls) == []


_SOURCE = {"org": "o", "namespace": "n", "name": "src"}
# Each claim is in the form of its turn's kind, so the caller rule is the one refusal
# left to a caller that is no worker, and the registry read the next step of one that is.
_TURNS: dict[str, dict[str, Any]] = {
    "knowledge.source.worker.put": {
        **_SOURCE,
        "claim": "w1.1.c",
        "document_id": "d",
        "revision": "r",
        "text_sha256": "0" * 64,
        "title": "t",
        "mime_type": "text/plain",
        "payload": "p",
    },
    "knowledge.source.worker.put_batch": {
        **_SOURCE,
        "claim": "w1.1.c",
        "entries": [
            {
                "document_id": "d",
                "revision": "r",
                "text_sha256": "0" * 64,
                "title": "t",
                "mime_type": "text/plain",
                "payload": "p",
            }
        ],
    },
    "knowledge.source.worker.put_identities": {**_SOURCE, "claim": "i1.1.c", "seq": 1},
    "knowledge.source.worker.renew": {**_SOURCE, "claim": "w1.1.c", "budget_want_rps": 1.0},
    "knowledge.source.worker.stored": {**_SOURCE, "claim": "w1.1.c"},
}
_POLL = {"org": "o", "readers": ["r"], "profile_digests": ["d"]}


def test_every_op_exempt_as_no_worker_has_a_turn_to_send() -> None:
    # Fails when an op takes the reason with no case below that measures it.
    assert sorted(_TURNS) == sorted(op for op, why in EXEMPT.items() if why == _NO_WORKER)


@pytest.mark.parametrize("op", list(_TURNS))
def test_a_turn_op_of_no_worker_is_refused_before_any_row(down: dict[str, Any], op: str) -> None:
    # Fails when the op reads the registry or the turn's state, Postgres's under its
    # authority, or writes a ClickHouse row, before it has refused a caller that is no
    # service account.
    r = down["client"].post(f"/v1/{op}", json=_TURNS[op])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "CLAIM_LOST", r.text
    assert down["attempts"] == []
    assert _writes(down["ch"].calls) == []


@pytest.mark.parametrize("op", list(_TURNS))
def test_a_turn_op_of_a_worker_answers_503_and_writes_no_clickhouse_row(
    down: dict[str, Any], monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    # Fails when a worker's op answers from ClickHouse alone, or writes a ClickHouse row,
    # while Postgres is unreachable. The caller rule is made to pass, so the proof goes
    # on to the registry read, Postgres's under its authority.
    monkeypatch.setattr(source_worker_turns, "_worker_subject", lambda _org: "svc")
    r = down["client"].post(f"/v1/{op}", json=_TURNS[op])
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "POSTGRES_UNAVAILABLE", r.text
    assert down["attempts"], f"{op} answered 503 without trying Postgres"
    assert _writes(down["ch"].calls) == []


def _no_fleet_question(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leaves out the poll's question whether the fleet is at a migration, a read of the
    heartbeats that tries Postgres and answers False unread, so the attempts a case
    counts are those of the poll's own reads."""

    async def not_asked(_migration: int) -> bool:
        return False

    monkeypatch.setattr(instances, "fleet_at_cached", not_asked)


def test_a_poll_of_no_worker_is_answered_none_and_writes_no_row(
    down: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when knowledge.source.worker.claim offers a caller that is no service account
    # a turn, reads a source for it, or writes a ClickHouse row for it.
    _no_fleet_question(monkeypatch)
    r = down["client"].post("/v1/knowledge.source.worker.claim", json=_POLL)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "none", r.text
    assert down["attempts"] == [], "the poll of no worker tried a Postgres read"
    assert _writes(down["ch"].calls) == []


def test_a_poll_whose_fleet_is_unread_is_answered_and_adds_no_feature(
    down: dict[str, Any],
) -> None:
    # The poll asks whether the fleet is at a migration by reading the heartbeats, which
    # are Postgres's under its authority. Fails when that question fails the poll while
    # Postgres is unreachable, is answered without trying Postgres, or adds a feature
    # for a fleet it could not read.
    r = down["client"].post("/v1/knowledge.source.worker.claim", json=_POLL)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "none", r.text
    assert down["attempts"], "the fleet's question was answered without trying Postgres"
    assert r.json()["server_features"] == list(source_worker_turns.WORKER_FEATURES), r.text


def test_a_poll_of_a_worker_answers_503_and_writes_no_clickhouse_row(
    down: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a worker's poll is answered from ClickHouse alone, or writes a ClickHouse
    # row, while Postgres is unreachable. The caller rule is made to pass, so the poll
    # goes on to read the sources assigned to the worker, Postgres's under its authority:
    # with the fleet's question left out, the attempt asserted is that read's.
    _no_fleet_question(monkeypatch)
    monkeypatch.setattr(source_worker_turns, "_worker_subject", lambda _org: "svc")
    r = down["client"].post("/v1/knowledge.source.worker.claim", json=_POLL)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "POSTGRES_UNAVAILABLE", r.text
    assert down["attempts"], "the poll answered 503 without trying Postgres"
    assert _writes(down["ch"].calls) == []


_THREAD = {**_IDENT, "thread_id": "t"}


@pytest.mark.parametrize(
    ("op", "body"),
    [
        ("conversation.create", {**_THREAD, "title": "a title"}),
        ("conversation.update", {**_THREAD, "title": "a title"}),
        ("conversation.get", _THREAD),
    ],
)
def test_a_thread_op_answers_503_and_sends_no_thread_statement(
    down: dict[str, Any], op: str, body: dict[str, Any]
) -> None:
    # Fails when the op reads or writes ClickHouse's thread table, the heads' projection,
    # while Postgres, which holds the thread heads, is unreachable.
    r = down["client"].post(f"/v1/{op}", json=body)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "POSTGRES_UNAVAILABLE", r.text
    assert down["attempts"], f"{op} answered 503 without trying Postgres"
    assert [s for s in down["ch"].calls if "conversation_threads" in s.sql + str(s.table)] == []
