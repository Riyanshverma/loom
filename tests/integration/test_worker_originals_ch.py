"""A source worker's originals against a running server and its ClickHouse: an upload
under the turn's claim is the sync's, stored where the source's copies live, refused to
any other caller, claim or source, a query naming another org's source among them, and
to a body that does not hash as sent; a put with no upload says whether the bytes are
needed, and with one extracts a document and stores it with the file as its original; an
upload of other bytes, or another org's, is not the put's; a transcript put stores a
meeting copy and names the path it refuses; and the open jobs of several addresses are
read in one statement, and counted but for one.

The document cases skip when the server's extractor declares no PDF, as the probe
answers it (`no_extractor`)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.fixtures.office_files import pdf
from tests.integration import _in_process
from tests.integration._resources import unique_org
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    NONE_LEFT_OUT,
    _assigned,
    _claimed,
    _post,
)

pytestmark = pytest.mark.usefixtures("ch_target_required")

PUT = "knowledge.source.worker.put"
CLAIM_HEADER = "X-Loom-Source-Claim"
SYNC = "worker:knowledge-source-sync"
PAGE = pdf(["Tide tables\nHigh water at the quay follows the moon's transit."], [])
OTHER_PAGE = pdf(["Harbour dues\nA berth is charged by the metre each night."], [])


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _upload(
    base: str,
    token: str,
    org: str,
    data: bytes,
    *,
    claim: str = "",
    source: str = "",
    sha256: str = "",
) -> httpx.Response:
    """POST /v1/knowledge.upload of `data`, under `claim` for `source` when given."""
    params = {"org": org, "namespace": HOME, "filename": "tide-tables.pdf"}
    params["sha256"] = sha256 or _sha(data)
    if source:
        params["source"] = source
    headers = {"Authorization": f"Bearer {token}"}
    if claim:
        headers[CLAIM_HEADER] = claim
    return httpx.post(
        f"{base}/v1/knowledge.upload", params=params, headers=headers, content=data, timeout=30
    )


def _uploads(ch_client: Any, org: str) -> list[tuple[Any, ...]]:
    """The org's upload rows: namespace, actor, user_id, source_class and file name."""
    return list(
        ch_client.query(
            "SELECT namespace, actor, user_id, source_class, filename FROM loom.knowledge_uploads"
            " WHERE org = {org:String} ORDER BY created_at",
            parameters={"org": org},
        ).result_rows
    )


def _original(data: bytes, document_id: str = "page-1", **fields: Any) -> dict[str, Any]:
    return {
        "document_id": document_id,
        "revision": "r1",
        "title": "Tide tables",
        "payload_kind": "original",
        "filename": "tide-tables.pdf",
        "media_type": "application/pdf",
        "content_sha256": _sha(data),
        "size_bytes": len(data),
        **fields,
    }


def _turn(base: str, mint_test_token: Any, ch_client: Any, orgs: Any, label: str) -> Any:
    """A fresh org's assigned source, its worker's token and the body of its turn's puts."""
    org, worker = _assigned(base, mint_test_token, ch_client, orgs, label)
    turn = _claimed(base, worker, org)
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    return org, worker, mine


def test_an_upload_under_the_claim_is_the_syncs_where_the_source_lives(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when an upload under a turn's claim is written as anyone's but the sync's or
    away from the source's namespace, is taken from a caller, claim or source that is not
    the turn's or without its pair, or is stored when its bytes do not hash as sent."""
    base = control_plane_url
    org, worker, mine = _turn(base, mint_test_token, ch_client, worker_source_org, "orig-up")
    claim = mine["claim"]
    stored = _upload(base, worker, org, PAGE, claim=claim, source="notes")
    assert stored.status_code == 201, stored.text[:300]
    assert (stored.json()["namespace"], stored.json()["format"]) == (HOME, "pdf")
    # The row names the format alone, whatever file name the query sent.
    assert _uploads(ch_client, org) == [(HOME, SYNC, "-", "imported", "original.pdf")]
    person = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    for token, sent, source, status, code in (
        (worker, "not-the-claim", "notes", 409, "CLAIM_LOST"),
        (worker, claim, "other", 409, "CLAIM_LOST"),
        (person, claim, "notes", 409, "CLAIM_LOST"),
        (worker, claim, "", 400, "VALIDATION_FAILED"),
        (worker, "", "notes", 400, "VALIDATION_FAILED"),
    ):
        refused = _upload(base, token, org, PAGE, claim=sent, source=source)
        assert refused.status_code == status, refused.text[:300]
        assert refused.json()["detail"]["code"] == code and claim not in refused.text
    wrong = _upload(base, worker, org, PAGE, claim=claim, source="notes", sha256="0" * 64)
    assert wrong.status_code == 422, wrong.text[:300]
    assert wrong.json()["detail"]["code"] == "CHECKSUM_MISMATCH"
    assert len(_uploads(ch_client, org)) == 1
    # A query naming another org's source, under either turn's claim, is refused by the
    # role gate before any claim is read: the answer tells nothing of that org's turns.
    other, _, theirs = _turn(base, mint_test_token, ch_client, worker_source_org, "orig-up-other")
    for sent in (claim, theirs["claim"]):
        foreign = _upload(base, worker, other, PAGE, claim=sent, source="notes")
        assert foreign.status_code == 403, foreign.text[:300]
        assert foreign.json()["detail"]["code"] == "AUTH_INSUFFICIENT", foreign.text[:300]
        assert sent not in foreign.text
    assert _uploads(ch_client, other) == []


def test_a_document_original_is_asked_for_then_extracted_and_kept_as_its_original(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the probe asks for bytes the server cannot read or already read, when
    the put of an upload is not extracted and stored with the file as its original, when
    a new title extracts the file again, or when an upload of other bytes or of another
    org is put as the copy."""
    base = control_plane_url
    org, worker, mine = _turn(base, mint_test_token, ch_client, worker_source_org, "orig-doc")
    asked = _post(base, worker, PUT, {**mine, **_original(PAGE)})
    assert asked.status_code == 200, asked.text[:300]
    if asked.json()["status"] == "no_extractor":
        pytest.skip("the server's extractor declares no PDF")
    assert (asked.json()["status"], asked.json()["format"]) == ("upload_required", "pdf")
    huge = _post(base, worker, PUT, {**mine, **_original(PAGE, size_bytes=2**31 + 1)})
    assert huge.json()["status"] == "too_large", huge.text[:300]

    up = _upload(base, worker, org, PAGE, claim=mine["claim"], source="notes")
    assert up.status_code == 201, up.text[:300]
    upload_id = up.json()["upload_id"]
    put = _post(base, worker, PUT, {**mine, **_original(PAGE, upload_id=upload_id)})
    assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
    uri = put.json()["source_uri"]
    (row,) = ch_client.query(
        "SELECT blob_path, original_filename, metadata FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        " AND superseded_at IS NULL",
        parameters={"org": org, "ns": HOME, "uri": uri},
    ).result_rows
    assert (row[0], row[1]) == (_sha(PAGE), "tide-tables.pdf")
    metadata = json.loads(row[2])
    assert metadata["source_bytes_sha256"] == _sha(PAGE) and "extraction_coverage" in metadata
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")

    def downloaded() -> bytes:
        got = httpx.get(
            f"{base}/v1/knowledge.download",
            params={"org": org, "namespace": HOME, "source_uri": uri},
            headers={"Authorization": f"Bearer {viewer}"},
            timeout=30,
        )
        assert got.status_code == 200, got.text[:300]
        return got.content

    assert downloaded() == PAGE

    # The same bytes need no upload; a new title writes the text again, read from no file.
    again = _post(base, worker, PUT, {**mine, **_original(PAGE)})
    assert again.json() == {
        "status": "unchanged",
        "source_uri": uri,
        "format": "pdf",
        **NONE_LEFT_OUT,
    }
    retitled = _post(base, worker, PUT, {**mine, **_original(PAGE, title="Spring tides")})
    assert retitled.json()["status"] == "stored", retitled.text[:300]
    assert downloaded() == PAGE

    # An upload whose size is not the put's is not its copy, and stores nothing.
    other = _upload(base, worker, org, OTHER_PAGE, claim=mine["claim"], source="notes")
    assert other.status_code == 201, other.text[:300]
    sent = _original(OTHER_PAGE, "page-2", upload_id=other.json()["upload_id"])
    mismatch = _post(base, worker, PUT, {**mine, **sent, "size_bytes": len(OTHER_PAGE) + 1})
    assert mismatch.json()["status"] == "object_mismatch", mismatch.text[:300]
    stored = _post(base, worker, "knowledge.source.worker.stored", mine)
    assert [i["document_id"] for i in stored.json()["items"]] == ["page-1"]

    # Another org's worker naming this upload is asked for its own bytes.
    _, theirs, their_turn = _turn(
        base, mint_test_token, ch_client, worker_source_org, "orig-doc-other"
    )
    foreign = _post(base, theirs, PUT, {**their_turn, **_original(PAGE, upload_id=upload_id)})
    assert foreign.json()["status"] == "upload_required", foreign.text[:300]


def test_a_transcript_put_stores_a_meeting_copy_and_names_the_path_it_refuses(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a worker's transcript is not stored as a transcript with no original,
    or when a refused one echoes a value instead of naming its path."""
    base = control_plane_url
    org, worker, mine = _turn(base, mint_test_token, ch_client, worker_source_org, "orig-tx")
    said = "We ship the quillfeather export on Friday."
    doc = {
        "title": "Weekly planning",
        "turns": [{"speaker": "Ana Ruiz", "start": 1.0, "end": 4.0, "text": said}],
    }

    def transcript(payload: str) -> dict[str, Any]:
        return {
            "document_id": "page-1",
            "revision": "r1",
            "title": "",
            "payload_kind": "transcript",
            "payload": payload,
            "text_sha256": hashlib.sha256(payload.encode()).hexdigest(),
        }

    put = _post(base, worker, PUT, {**mine, **transcript(json.dumps(doc))})
    assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
    (row,) = ch_client.query(
        "SELECT title, blob_path, metadata FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        " AND superseded_at IS NULL",
        parameters={"org": org, "ns": HOME, "uri": put.json()["source_uri"]},
    ).result_rows
    assert (row[0], row[1]) == ("Weekly planning", "")
    assert json.loads(row[2])["ingested_format"] == "transcript"
    secret = "quillfeather-board-minutes"
    refused = _post(base, worker, PUT, {**mine, **transcript(json.dumps({"turns": secret}))})
    assert refused.status_code == 422, refused.text[:300]
    assert "turns" in refused.text and secret not in refused.text


def test_the_open_jobs_of_several_addresses_are_read_at_once(ch_client: Any) -> None:
    """Fails when the open jobs of a commit's retired addresses miss one, answer an ended
    job or another address's, or leave out the bytes a job transcribes; or when the count
    of a source's open media items counts an ended job, or the address a put replaces."""
    from server.knowledge.app import ingest_jobs
    from server.knowledge.store import ingestions

    org = unique_org("orig-open")
    later = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=6)

    def job(uri: str, sha: str, state: str = "pending") -> dict[str, Any]:
        """A job no worker takes: its next attempt is hours ahead."""
        return ingestions.ingestion_row(
            org=org,
            namespace="docs",
            ingestion_id=str(uuid.uuid4()),
            source_uri=uri,
            upload_id=str(uuid.uuid4()),
            sha256=sha,
            state=state,
            next_attempt_at=later,
        )

    a, b = job("media:a", "a" * 64), job("media:b", "b" * 64)
    rows = (a, b, job("media:a", "c" * 64, "cancelled"), job("media:c", "d" * 64))

    async def read() -> tuple[list[dict[str, str]], list[int]]:
        for row in rows:
            await ingestions.insert_ingestion(row)
        try:
            found = await ingest_jobs.open_at(org, "docs", ["media:a", "media:b"])
            counts = [
                await ingestions.open_media_items(org, "docs", "media:", besides=uri)
                for uri in ("", "media:a")
            ]
            return found, counts
        finally:
            for row in rows:
                await ingestions.insert_ingestion(ingestions.ingestion_row(row, state="cancelled"))

    found, counts = _in_process.run(read)
    assert sorted((j["ingestion_id"], j["sha256"]) for j in found) == sorted(
        [(a["ingestion_id"], "a" * 64), (b["ingestion_id"], "b" * 64)]
    )
    assert counts == [3, 2]
