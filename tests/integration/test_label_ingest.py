"""An ingest write's label against a real ClickHouse (`labels.label_for_write` with
`Declared.implicit_empty()`, as `knowledge.source.worker.put` declares an upload of a
plain source): with no read recorded for its run or its token it is stored unlabelled and
declared `implicit`, counted by its op once its copy is stored and not when the label is
computed; once its token or its run read a namespace, that read labels it in place of
the implicit declaration, and a child run carries its parent's reads. The cases that
compute the label in this process write the run records to ClickHouse, so they skip under
the Postgres authority; the worker's put through a running server stores its copy in the
source's namespace with no label and audits the implicit declaration, and so does each
entry of its batch, under the batch's one audit row. A table source whose card says
`derived` refuses an item that declares nothing and goes on with its turn: an item that
declares `labels: []` is stored, and one whose label names a namespace is refused, since
a copy is kept in its home alone; in a batch that refusal ends the batch at its entry.
The cases through a running server skip when its auth is off: a write there has no
writer, so no label is computed for it."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.auth import machines, namespace_labels
from server.core import ch, pg
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerPutInput
from server.knowledge.app.removal_audit import address_sha256
from server.memory.app import labels, run_reads
from server.memory.domain.labels import Claims, principal_of
from server.observability import run_context
from tests.integration._resources import auth_on_sync, unique_org
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    _assigned,
    _claimed,
    _copy_row,
    _post,
    _upload,
)

WORKER = principal_of(Claims("sa:sync", token_id="jti-sync", is_service_account=True))
PUT = SimpleNamespace(
    name="knowledge.source.worker.put",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerPutInput,
)
PUT_BATCH = "knowledge.source.worker.put_batch"


async def _no_machine(name: str, **_: Any) -> None:
    return None


async def _ready() -> bool:
    return True


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    if pg.enabled():
        pytest.skip("the cases write the run records to ClickHouse")
    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(machines, "get", _no_machine)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", _ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", _ready)
    run_reads._families.clear()
    yield connected
    run_reads._families.clear()
    await connected.disconnect()


async def _read(org: str, key: str, *names: str) -> None:
    ident = run_reads.Ident(actor=WORKER.subject)
    await run_reads.store.insert(
        [run_reads._row(org, key, "read", n, 0, "", WORKER, ident) for n in names]
    )


async def _put_label(org: str) -> Any:
    ctx = labels.WriteContext(org, "c", PUT, None, WORKER, "")
    return await labels.label_for_write(ctx, labels.Declared.implicit_empty())


async def test_an_upload_no_run_read_for_is_declared_implicit_and_counted_once_stored(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        labels.metrics,
        "count_write_label_declared_empty",
        lambda op, declaration: counted.append((op, declaration)),
    )
    org = unique_org("ingest")
    got = await _put_label(org)
    assert (got.checked, got.entries, got.declaration) == (True, (), "implicit")
    assert labels.audit_fields(got)["declaration"] == "implicit"
    assert counted == []
    labels.count_stored(PUT.name, got)
    assert counted == [(PUT.name, "implicit")]


async def test_a_read_of_the_workers_token_labels_its_upload(client: Any) -> None:
    org = unique_org("ingest")
    await _read(org, "tok:jti-sync::", "r1")
    got = await _put_label(org)
    assert ([e.split("#", 1)[0] for e in got.entries], got.declaration) == (["r1"], "")


async def test_a_child_run_carries_its_parents_reads(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("ingest")
    await run_reads.begin(org, "x0", WORKER)
    await _read(org, "run:x0", "r1")
    await run_reads.begin(org, "x1", WORKER, parent="x0")
    monkeypatch.setattr(run_context, "claimed_run", lambda: "x1")
    got = await _put_label(org)
    assert [e.split("#", 1)[0] for e in got.entries] == ["r1"]
    assert got.declaration == ""


def _writer_known(base: str) -> None:
    """Skip on a server with auth off: a write there has no writer, so no label is computed
    for it, its audit row declares nothing and no label refuses it. CI runs these cases on
    the auth-on server of its isolation gates part."""
    if not auth_on_sync(base):
        pytest.skip("with auth off a write has no writer and no label is computed")


def _audited(ch_client: Any, org: str, op: str = PUT.name) -> list[dict[str, Any]]:
    """The subject of each audit row the org's uploads by `op` left in the source's home."""
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    rows = ch_client.query(
        "SELECT subject FROM loom.audit_log WHERE org = {org:String} AND namespace = "
        "{ns:String} AND event_type = {op:String}",
        parameters={"org": org, "ns": HOME, "op": op},
    ).result_rows
    return [json.loads(subject) for (subject,) in rows]


def _batch(base: str, token: str, body: dict[str, Any]) -> httpx.Response:
    """A put_batch of `body`, under a key of its own."""
    return httpx.post(
        f"{base}/v1/{PUT_BATCH}",
        json=body,
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": f"batch-{uuid.uuid4()}"},
        timeout=60,
    )


def _page(document_id: str, **declared: Any) -> dict[str, Any]:
    text = f"# Harbour rota {document_id}\n\nThe tide bell of {document_id} rings at noon."
    return _upload(document_id, text, **declared)


def test_a_plain_sources_put_is_stored_unlabelled_in_its_home_and_audited_implicit(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a worker's upload of a source whose card does not say `derived`, under
    a token no run of which recorded a read, is stored outside the source's namespace or
    with a label, or leaves no audit row declaring the implicit `labels: []`. The counter
    of implicit declarations lives in the server's process; the put's unit tests count
    it once the copy is stored (`test_source_worker_ops.py`)."""
    _writer_known(control_plane_url)
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "ingest-put"
    )
    turn = _claimed(control_plane_url, worker, org)
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    text = "# Harbour rota\n\nThe tide bell is rung at noon by the harbour keeper."
    put = _post(
        control_plane_url,
        worker,
        "knowledge.source.worker.put",
        {**mine, **_upload("page-1", text)},
    )
    assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
    row = _copy_row(ch_client, org, put.json()["source_uri"])
    assert (row["namespace"], list(row["input_namespaces"])) == (HOME, [])
    assert (int(row["label_set_id"]), list(row["reach_removed"])) == (0, [])
    (audited,) = _audited(ch_client, org)
    assert (audited["declaration"], audited["label_checked"]) == ("implicit", True)
    assert audited["source_id"] == turn["source"]["source_id"]


def test_a_derived_sources_turn_refuses_an_undeclared_item_and_goes_on(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a table source assigned as `derived` stores an item that sends neither
    `labels` nor `derived_from_run`, when that refusal ends the turn, when an item that
    declares `labels: []` is not stored unlabelled in the source's home and audited
    `external`, or when an item whose label names a namespace is stored."""
    _writer_known(control_plane_url)
    pages = [{"id": f"page-{n}"} for n in (1, 2, 3)]
    org, worker = _assigned(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        "ingest-derived",
        reader="table",
        items=pages,
        derived=True,
    )
    turn = _claimed(control_plane_url, worker, org, reader="table")
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}

    def put(document_id: str, **declared: Any) -> Any:
        text = f"# Harbour rota {document_id}\n\nThe tide bell of {document_id} rings at noon."
        body = {**mine, **_upload(document_id, text, **declared)}
        return _post(control_plane_url, worker, "knowledge.source.worker.put", body)

    undeclared = put("page-1")
    detail = undeclared.json()["detail"]
    assert (undeclared.status_code, detail["code"], detail["reason"], detail["cause"]) == (
        422,
        "VALIDATION_FAILED",
        "derivation_required",
        "derived_source",
    ), undeclared.text[:300]
    external = put("page-2", labels=[])
    assert external.status_code == 200, external.text[:300]
    assert external.json()["status"] == "stored", external.text[:300]
    labelled = put("page-3", labels=["r2"])
    detail = labelled.json()["detail"]
    assert (labelled.status_code, detail["reason"], detail["cause"]) == (
        422,
        "label_too_wide",
        "source_copy",
    ), labelled.text[:300]
    row = _copy_row(ch_client, org, external.json()["source_uri"])
    assert (row["namespace"], list(row["input_namespaces"])) == (HOME, [])
    assert (int(row["label_set_id"]), list(row["reach_removed"])) == (0, [])
    ((copies,),) = ch_client.query(
        "SELECT count() FROM loom.documents FINAL WHERE org = {org:String} "
        "AND superseded_at IS NULL",
        parameters={"org": org},
    ).result_rows
    assert int(copies) == 1
    (audited,) = _audited(ch_client, org)
    assert (audited["declaration"], audited["label_checked"]) == ("external", True)


def test_a_plain_sources_batch_is_stored_unlabelled_and_audited_implicit_by_entry(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a worker's batch of a source whose options do not say `derived`, under a
    token no run of which recorded a read, stores an entry outside the source's namespace
    or with a label, or when the batch's one audit row does not declare each stored
    entry's implicit `labels: []` under the hash of its address."""
    _writer_known(control_plane_url)
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "ingest-batch"
    )
    turn = _claimed(control_plane_url, worker, org)
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    batch = _batch(
        control_plane_url, worker, {**mine, "entries": [_page("page-1"), _page("page-2")]}
    )
    assert batch.status_code == 200, batch.text[:300]
    results = batch.json()["results"]
    assert [r["status"] for r in results] == ["stored", "stored"], batch.text[:300]
    for result in results:
        row = _copy_row(ch_client, org, result["source_uri"])
        assert (row["namespace"], list(row["input_namespaces"])) == (HOME, [])
        assert (int(row["label_set_id"]), list(row["reach_removed"])) == (0, [])
    (audited,) = _audited(ch_client, org, PUT_BATCH)
    assert (audited["source_id"], audited["stored"]) == (turn["source"]["source_id"], 2)
    labelled = audited["labels"]
    assert sorted(labelled) == sorted(address_sha256(r["source_uri"]) for r in results)
    assert {(f["declaration"], f["label_checked"]) for f in labelled.values()} == {
        ("implicit", True)
    }


def test_a_derived_sources_batch_ends_at_its_undeclared_entry(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a table source assigned as `derived` stores a batch's entry that sends
    neither `labels` nor `derived_from_run`, answers it otherwise than its put is refused
    (VALIDATION_FAILED, `derivation_required`), writes an entry after it, or does not
    store the entry before it, which declares `labels: []`."""
    _writer_known(control_plane_url)
    pages = [{"id": f"page-{n}"} for n in (1, 2, 3)]
    org, worker = _assigned(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        "ingest-batch-derived",
        reader="table",
        items=pages,
        derived=True,
    )
    turn = _claimed(control_plane_url, worker, org, reader="table")
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    entries = [_page("page-1", labels=[]), _page("page-2"), _page("page-3", labels=[])]
    batch = _batch(control_plane_url, worker, {**mine, "entries": entries})
    assert batch.status_code == 200, batch.text[:300]
    results = batch.json()["results"]
    assert [r["status"] for r in results] == ["stored", "failed", "not_attempted"], batch.text
    assert (results[1]["error_code"], results[1]["reason"]) == (
        "VALIDATION_FAILED",
        "derivation_required",
    )
    # The entry carries the class its error's body carries over HTTP.
    assert (results[1]["category"], results[1]["retryable"]) == ("input", False)
    ((copies,),) = ch_client.query(
        "SELECT count() FROM loom.documents FINAL WHERE org = {org:String} "
        "AND superseded_at IS NULL",
        parameters={"org": org},
    ).result_rows
    assert int(copies) == 1
    (audited,) = _audited(ch_client, org, PUT_BATCH)
    (declared,) = audited["labels"].values()
    assert (declared["declaration"], declared["label_checked"]) == ("external", True)
