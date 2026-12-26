"""The audit row of `stewardship.assign` and of `stewardship.review` names its target by
its key or address, so it carries the target's label (`row_labels`) and is listed only to
a reader of that label: a memory or a document stored in the namespace's derived shadow,
and one whose row carries a removal, live or deleted, under either authority. The head
read of an assign or a review notes the target's rows the caller's label scope admits for
the request's audit rows (`audit_label`), and never a row it hides; an assign that finds
nothing stored and changes nothing reads no head and notes the label rows alone; the list
and `get`, which write no audit row, read no label row of a memory they serve
(docs/architecture/labels.md#audit-rows-of-labelled-rows).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from pydantic import BaseModel

from server.core import label_scope, pg, request_work
from server.core.datetimes import naive_utc_now
from server.core.errors import OverloadedError
from server.knowledge.store import pg_documents
from server.memory.api.models_stewardship import (
    StewardshipAssignInput,
    StewardshipReviewInput,
)
from server.memory.app import stewardship as app
from server.memory.store import pg_memory
from server.observability.audit import audit_row, input_subject
from tests.unit.principals import acting_as
from tests.unit.test_stewardship_assign import ANA, BO, NS, ORG, SHA, Postgres, _get, _list, _World
from tests.unit.test_stewardship_assign import world as world  # the table and the grants
from tests.unit.test_stewardship_documents import URI, _Library
from tests.unit.test_stewardship_documents import library as library  # the documents
from tests.unit.test_stewardship_label_scope import (
    AGENT,
    DOCUMENT,
    ENTRY,
    KEY,
    PERSON,
    SET_ID,
    SHADOW,
    SLA,
    SUMMARY,
    Target,
    _labelled,
    _of,
    _reads,
    documents_from_the_store,
    moved_to_the_shadow,
)

# The label entry an audit row stores of a row in the shadow, and of one carrying a removal.
SHADOWED = {
    "namespace": SHADOW,
    "input_namespaces": [],
    "label_set_id": SET_ID,
    "reach_removed": [],
}
REMOVED = {"namespace": NS, "input_namespaces": [], "label_set_id": 0, "reach_removed": [ENTRY]}
LABEL = {"shadow": SHADOWED, "removal": REMOVED}


async def _audited(op: str, handler: Callable[[Any], Awaitable[Any]], body: BaseModel) -> Any:
    """The `row_labels` of the transport's audit row of `op` over `body`, a call of its own
    request: what the row stores once the handler has run, None for none."""
    with request_work.bind(request_work.RequestWork()):
        await handler(body)
        row = audit_row(op, ORG, NS, "a", input_subject(body))
    return json.loads(row["subject"]).get("row_labels")


async def _assigned(target: Target, **fields: Any) -> Any:
    body = StewardshipAssignInput(**_of(target), **fields)
    return await _audited("stewardship.assign", app.handle_stewardship_assign, body)


async def _reviewed(target: Target, sha: str = SHA) -> Any:
    body = StewardshipReviewInput(**_of(target), result="needs_evidence", if_match_sha256=sha)
    with acting_as(PERSON):
        return await _audited("stewardship.review", app.handle_stewardship_review, body)


def _attests(monkeypatch: pytest.MonkeyPatch) -> None:
    """A memory review's attestation path, which is the verify handler's (its keyed read
    of the head notes a live row too), answers the version it read, so a case checks the
    note of the stewardship head read alone."""

    async def attested(input: StewardshipReviewInput, target: Target) -> int:
        return 7

    monkeypatch.setattr(app, "_attest_or_revoke", attested)


@pytest.mark.parametrize("form", ["shadow", "removal"])
async def test_an_assign_and_a_review_of_a_labelled_memory_carry_its_label(
    world: _World, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """Fails when the head an assign or a review reads of bot x's memory goes unnoted: the
    audit row, which names the key, is then listed to every reader of the namespace,
    those whom `memory.get` answers `found: false` included. An assign that changes
    nothing names it too."""
    _labelled(world, form)
    _reads(label=True)
    _attests(monkeypatch)
    assert await _assigned(SUMMARY, steward="") == [LABEL[form]]
    assert world.rows == []
    assert await _assigned(SUMMARY, steward=ANA, review_every_days=90) == [LABEL[form]]
    assert await _reviewed(SUMMARY) == [LABEL[form]]


@pytest.mark.parametrize("form", ["shadow", "removal"])
async def test_an_assign_of_a_deleted_labelled_memory_carries_its_tombstones_label(
    world: _World, form: str
) -> None:
    """A deleted memory reads `missing` to a reader of its label, and an admin may still
    change or end its item. Fails when the tombstone it is judged by goes unnoted: it
    carries the label of the row it replaced, and the item stays hidden from a caller who
    could not read that row."""
    _labelled(world, form)
    _reads(label=True)
    await _assigned(SUMMARY, steward=ANA, review_every_days=90)
    world.deletes(KEY, agent=AGENT, namespace=SHADOW if form == "shadow" else NS, version=9)
    assert await _assigned(SUMMARY, review_every_days=60) == [LABEL[form]]
    assert await _assigned(SUMMARY, review_every_days=0) == [LABEL[form]]


@pytest.mark.parametrize("form", ["shadow", "removal"])
async def test_an_assign_that_changes_nothing_of_a_deleted_memory_carries_its_label(
    world: _World, form: str
) -> None:
    """With nothing stored and nothing changed, an assign reads no head and notes the key's
    label rows alone (`_note_targets`). Fails when the newest deleted row, which the key is
    judged by, goes unnoted: the audit row, which names the key, would be listed to every
    reader of the namespace, a reader the label hides included."""
    _labelled(world, form)
    _reads(label=True)
    world.deletes(KEY, agent=AGENT, namespace=SHADOW if form == "shadow" else NS, version=9)
    assert await _assigned(SUMMARY, steward="") == [LABEL[form]]
    assert world.rows == []


@pytest.mark.parametrize("deleted", [False, True], ids=["live", "deleted"])
async def test_under_postgres_an_assign_and_a_review_of_a_memory_carrying_a_removal_carry_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, deleted: bool
) -> None:
    """The authority's head carries the removal, which the caller holds: the head served,
    and a deleted one, is noted from the authority's label columns, for an assign that
    changes nothing too."""
    _reads(label=True)
    _attests(monkeypatch)
    postgres = Postgres(monkeypatch)
    (head,) = postgres.heads.values()
    head["reach_removed"] = [ENTRY]
    target: Target = ("memory", *SLA)
    assert await _assigned(target, steward="") == [REMOVED]
    assert world.rows == []
    assert await _assigned(target, steward=ANA, review_every_days=90) == [REMOVED]
    if deleted:
        head.update(tombstoned_at=naive_utc_now(), version=9)
        assert await _assigned(target, review_every_days=60) == [REMOVED]
    else:
        assert await _reviewed(target) == [REMOVED]


async def test_under_postgres_the_label_rows_of_a_head_read_again_are_read_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority an assign reads its target's label rows before the head,
    after the wait for ClickHouse (inside `published_reads`), and once more for a head it
    reads again. ClickHouse trails the head, so the head is read again, and the memory is
    deleted between the two label reads. Fails when the first read serves the second: the
    deleted key would still count as a live head ClickHouse trails, and the call would ask
    for a retry rather than change the item of a memory that reads `missing`."""
    _reads(label=True)
    postgres = Postgres(monkeypatch)
    target: Target = ("memory", *SLA)
    await _assigned(target, steward=ANA, review_every_days=90)
    postgres.published = 7
    read = pg_memory.label_heads_by_identity_keys
    reads = 0

    async def deleted_after_the_first_read(keys: Any, **kwargs: Any) -> Any:
        nonlocal reads
        reads += 1
        got = await read(keys, **kwargs)
        if reads == 1:
            (head,) = postgres.heads.values()
            head.update(tombstoned_at=naive_utc_now(), version=9)
        return got

    monkeypatch.setattr(pg_memory, "label_heads_by_identity_keys", deleted_after_the_first_read)
    assert await _assigned(target, review_every_days=60) is None
    assert reads == 2
    assert [i.state for i in (await _list()).items] == ["missing"]


@pytest.mark.parametrize("form", ["shadow", "removal"])
async def test_an_assignment_notes_the_label_on_a_head_published_during_the_read(
    world: _World, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """A new memory can become visible after the audit read found no row."""
    _reads(label=True)
    postgres = Postgres(monkeypatch)
    (_, head) = postgres.heads.popitem()
    read = pg_memory.label_heads_by_identity_keys

    async def publish_after_read(keys: Any, **kwargs: Any) -> Any:
        found = await read(keys, **kwargs)
        copied = {**head, **LABEL[form]}
        postgres.heads[(ORG, copied["namespace"], "-", "-", "-", SLA[0])] = copied
        return found

    monkeypatch.setattr(pg_memory, "label_heads_by_identity_keys", publish_after_read)
    target: Target = ("memory", *SLA)
    assert await _assigned(target, steward=ANA, review_every_days=90) == [LABEL[form]]


async def test_under_postgres_an_assign_of_a_memory_moved_to_the_shadow_carries_its_label(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Put under stewardship while every reader read it, the memory is then written again
    by a labelled write, which stores it in the shadow. The old version cannot answer
    during publication. The caller who reads the label sees the live item and the
    assignment takes the label of the new head."""
    _reads(label=True)
    postgres = Postgres(monkeypatch)
    target: Target = ("memory", *SLA)
    assert await _assigned(target, steward=ANA, review_every_days=90) is None
    (head,) = postgres.heads.values()
    head.update(tombstoned_at=naive_utc_now(), version=9)
    postgres.heads[(ORG, SHADOW, "-", "-", "-", SLA[0])] = {
        **head,
        "version": 10,
        "tombstoned_at": None,
        "namespace": SHADOW,
        "label_set_id": SET_ID,
    }
    with pytest.raises(OverloadedError, match="changed while its state was read"):
        await _list()
    postgres.published = 10
    assert [i.state for i in (await _list()).items] == ["never_reviewed"]
    assert await _assigned(target, review_every_days=60) == [SHADOWED]


async def test_an_assign_and_a_review_of_a_document_carrying_a_removal_carry_its_label(
    world: _World, library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the document an assign or a review reads goes unnoted, live or
    deleted: a document has no attestation, so a review writes its row alone and nothing
    else of the call reads the document with its label. The caller holds the removal, so
    its label scope leaves no row of the namespace out, and the label columns are read
    for the note, one statement for each of its names for each call."""
    _reads(label=True)
    library.rows[URI]["reach_removed"] = [ENTRY]
    ch = documents_from_the_store(monkeypatch, library)
    assert await _assigned(DOCUMENT, steward=ANA, review_every_days=90) == [REMOVED]
    assert await _reviewed(DOCUMENT, library.rows[URI]["content_sha256"]) == [REMOVED]
    library.delete()
    assert await _assigned(DOCUMENT, review_every_days=60) == [REMOVED]
    assert len(ch.statements("reach_removed")) == 6


@pytest.mark.parametrize("deleted", [False, True], ids=["live", "deleted"])
async def test_an_assign_of_a_document_stored_in_the_shadow_carries_its_label(
    world: _World, library: _Library, monkeypatch: pytest.MonkeyPatch, deleted: bool
) -> None:
    """Put under stewardship while every reader read it, the document is written again by
    a labelled write, which stores it in the shadow and deletes its row under the
    namespace with a tombstone that carries that row's own label. Fails when the address
    is judged by that tombstone: the audit row of an admin's change, which names the
    address, would be listed to every reader of the namespace. The shadow's live row, or
    its tombstone once deleted there, is noted, and an answer that changes nothing names
    it too."""
    _reads(label=True)
    shadow: dict[str, dict[str, Any]] = {}
    documents_from_the_store(monkeypatch, library, shadow)
    assert await _assigned(DOCUMENT, steward=ANA, review_every_days=90) is None
    moved_to_the_shadow(library, shadow, deleted=deleted)
    assert await _assigned(DOCUMENT, review_every_days=60) == [SHADOWED]
    assert await _assigned(DOCUMENT, review_every_days=60) == [SHADOWED]


@pytest.mark.parametrize("deleted", [False, True], ids=["live", "deleted"])
async def test_an_assign_that_changes_nothing_of_a_document_stored_in_the_shadow_carries_it(
    world: _World, library: _Library, monkeypatch: pytest.MonkeyPatch, deleted: bool
) -> None:
    """With nothing stored and nothing changed, an assign reads no head and notes the
    address's label rows alone (`document_reads.note_documents`). Fails when they go
    unnoted: the audit row, which names the address, would be listed to every reader of the
    namespace, a reader the label hides included; and when the call reads a head, which no
    answer of it needs."""
    _reads(label=True)
    shadow: dict[str, dict[str, Any]] = {}
    documents_from_the_store(monkeypatch, library, shadow)
    moved_to_the_shadow(library, shadow, deleted=deleted)
    assert await _assigned(DOCUMENT, steward="") == [SHADOWED]
    assert (library.served_asked, library.read, world.rows) == ([], [], [])


async def test_a_document_in_a_capped_shadow_is_judged_by_the_entries_it_carries(
    world: _World, library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loader could not read the shadow's label sets whole, so a row there is judged by
    the entries it carries (`input_namespaces`), which the caller holds, as `knowledge.get`
    serves it. Fails when the label read leaves those entries out: the document would be no
    item to a caller who is served it, and the note of an admin's assign would store none
    of them, unlike the receipt of the write and a memory's note."""
    held = "r1#0"

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        admit = label_scope.AdmitContext(allowed=frozenset({held}))
        return label_scope.LabelScope(targets=targets, capped=frozenset({SHADOW}), admit=admit)

    label_scope.install(loader)
    shadow: dict[str, dict[str, Any]] = {}
    documents_from_the_store(monkeypatch, library, shadow)
    assert await _assigned(DOCUMENT, steward=ANA, review_every_days=90) is None
    moved_to_the_shadow(library, shadow)
    label = label_scope.label_identity([held], 0)
    shadow[URI].update(label_set_id=label, input_namespaces=[held])
    assert [(i.target_key, i.state) for i in (await _list()).items] == [(URI, "missing")]
    entries = {"input_namespaces": [held], "label_set_id": label, "reach_removed": []}
    assert await _assigned(DOCUMENT, review_every_days=60) == [{"namespace": SHADOW, **entries}]


async def test_a_document_row_the_caller_is_not_served_is_not_noted(
    world: _World, library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The address holds a live document under the namespace, which every reader reads,
    and one in the shadow under a label set the caller does not read: a write since under
    the other name stays, and reads resolve the two by the served one. Fails when the
    hidden one is noted: the caller's own audit row of the call would be dropped from its
    audit list, which would tell it that document exists."""
    _reads(label=False)
    shadow = {
        URI: {"version": 2, "superseded_at": None, "label_set_id": SET_ID, "reach_removed": []}
    }
    documents_from_the_store(monkeypatch, library, shadow)
    assert await _assigned(DOCUMENT, steward=ANA, review_every_days=90) is None
    assert await _reviewed(DOCUMENT, library.rows[URI]["content_sha256"]) is None


async def test_under_postgres_a_documents_committed_head_carries_its_label(
    world: _World, library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the newer of the committed head and ClickHouse's row
    answers: a removal the head carries and ClickHouse's older row does not is noted."""
    _reads(label=True)
    documents_from_the_store(monkeypatch, library)
    head = {"source_uri": URI, "version": 2, "label_set_id": 0, "reach_removed": [ENTRY]}

    async def committed(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {URI: pg_documents.Head(head, owed=True)} if ns == NS and URI in uris else {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", committed)
    assert await _assigned(DOCUMENT, steward=ANA, review_every_days=90) == [REMOVED]


async def test_under_postgres_a_document_committed_in_the_shadow_is_judged_by_its_head(
    world: _World, library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the labelled write that moved the document to the
    shadow is committed, and ClickHouse holds neither its row there nor the tombstone it
    left under the namespace, so each name's committed head answers. Fails when the
    shadow's committed head is not read: the address would be judged by the namespace's
    tombstone, which every reader reads, so an admin's assign would carry no label and a
    caller without it would be listed the item."""
    _reads(label=True)
    documents_from_the_store(monkeypatch, library)
    assert await _assigned(DOCUMENT, steward=ANA, review_every_days=90) is None
    moved = {
        NS: {"version": 3, "superseded_at": naive_utc_now(), "label_set_id": 0},
        SHADOW: {"version": 2, "superseded_at": None, "label_set_id": SET_ID},
    }

    async def committed(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        row = {"source_uri": URI, "input_namespaces": [], "reach_removed": [], **moved[ns]}
        return {URI: pg_documents.Head(row, owed=True)} if URI in uris else {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", committed)
    assert await _assigned(DOCUMENT, review_every_days=60) == [SHADOWED]
    assert [i.state for i in (await _list()).items] == ["missing"]
    _reads(label=False)
    assert list((await _list()).items) == []


async def test_a_memory_version_the_caller_is_not_served_is_not_noted(world: _World) -> None:
    """Bot x's key holds a version under the namespace, which every reader reads, and one
    in the shadow under a label set the caller does not read. Fails when the hidden one is
    noted: the caller's own audit row of the assign would be dropped from its audit list,
    which would tell it that version exists."""
    world.holds(KEY, agent=AGENT)
    world.holds(KEY, agent=AGENT, namespace=SHADOW, label_set_id=SET_ID, version=8)
    _reads(label=False)
    assert await _assigned(SUMMARY, steward=ANA, review_every_days=90) is None
    assert await _assigned(SUMMARY, review_every_days=60) is None


async def test_only_an_assign_or_a_review_reads_its_targets_label_rows(world: _World) -> None:
    """The namespace names no row, so its assign reads none; an assign that finds nothing
    stored and changes nothing reads the target's label rows alone, and no head; an item's
    assign reads its target's label rows once; the list and `get`, which write no audit
    row, read none of a target they serve."""
    _reads(label=True)
    assert await _assigned(("namespace", "", "-"), steward=BO) is None
    assert world.rows_asked == []
    assert await _assigned(("memory", *SLA), steward="") is None
    assert (len(world.rows_asked), world.asked) == (1, [])
    world.rows_asked.clear()
    assert await _assigned(("memory", *SLA), steward=ANA, review_every_days=90) is None
    assert len(world.rows_asked) == 1
    world.rows_asked.clear()
    assert [i.target_key for i in (await _list()).items] == [SLA[0]]
    assert (await _get()).found
    assert world.rows_asked == []


@pytest.mark.parametrize("form", ["shadow", "removal"])
async def test_one_label_read_serves_an_assign_of_a_target_the_head_read_serves_no_row_for(
    world: _World, form: str
) -> None:
    """A deleted memory is a target `live_revisions` serves no row for, which the head
    read judges by its label rows (`_unserved`): the rows it read are the ones the call
    notes, so one statement serves the call."""
    _labelled(world, form)
    _reads(label=True)
    await _assigned(SUMMARY, steward=ANA, review_every_days=90)
    world.deletes(KEY, agent=AGENT, namespace=SHADOW if form == "shadow" else NS, version=9)
    world.rows_asked.clear()
    assert await _assigned(SUMMARY, review_every_days=60) == [LABEL[form]]
    assert len(world.rows_asked) == 1
