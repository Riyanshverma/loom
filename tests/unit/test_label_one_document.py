"""A document address has one current document across a namespace and its derived shadow:
a delete acts on the document its caller is served, judged by the target's rules wherever
it is stored, and removes the one under the other name once a document the caller is
served there is judged too; it answers a caller served none as for a missing document, and
keeps a document a legal hold covers without saying so. A write stored apart from a
document it replaces is judged as a write over it, and a published write removes an older
document under the other name and keeps a newer one. A read is served the newest document
its scope admits under either name, a capped shadow's included. The documents live in a
dict read through `documents.get_one`, under a label scope that serves or hides the
shadow's label set; `knowledge.delete`'s own steps and the review verdicts run as
written."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.core.errors import (
    AuthInsufficientError,
    DocumentLockedError,
    HoldsUnreadableError,
    LegalHoldError,
)
from server.knowledge.api.models_knowledge import (
    KnowledgeDeleteInput,
    KnowledgeDeleteOutput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import document_rules, legal_holds, source_claims, writes
from server.knowledge.domain.legal_holds import Hold, HoldsUnreadable, Target
from server.knowledge.domain.review_rules import review_rules_of
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import legal_holds as holds_store
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved, HeadUnpublished
from server.memory.app import labels as write_labels
from tests.unit.source_claims_fake import claims as claims  # the fixture

# The hold check and the delete of a found document as written, before a fixture
# replaces them.
_ASSERT_NOT_HELD = legal_holds.assert_not_held
_DELETE_FOUND = writes._delete_found

ORG, NS, URI = "acme", "c", "docs://plan.md"
SHADOW = naming.shadow_of(NS)
LABELLED = 7  # the shadow's label set
AGENT = "sa:writer"  # an agent: no person's actor
PERSON = "human:ada@example.com"
SET_AT = datetime(2030, 1, 1)


def _doc(
    namespace: str, version: int, *tags: str, protected_by: str = "", removed: str = ""
) -> DocumentRow:
    """A live document at URI; `removed`, a removal entry it carries (`reach_removed`)."""
    return DocumentRow(
        org=ORG,
        namespace=namespace,
        source_uri=URI,
        doc_id="11111111-1111-1111-1111-111111111111",
        title="Plan",
        content="text",
        tags=list(tags),
        version=version,
        revision=version,
        ingested_at=SET_AT,
        label_set_id=LABELLED if namespace == SHADOW else 0,
        protected_by=protected_by,
        protected_at=SET_AT if protected_by else None,
        reach_removed=[removed] if removed else [],
    )


@dataclass
class World:
    live: dict[str, DocumentRow] = field(default_factory=dict)  # namespace -> live document
    acted: list[str] = field(default_factory=list)  # where a document went, in order
    addressed: set[str] = field(default_factory=set)  # the namespaces the inputs named
    checked: list[tuple[str, Any]] = field(default_factory=list)  # hold checks: name, tags
    filed: list[str] = field(default_factory=list)  # the namespaces removals are filed under
    chunks: dict[str, int] = field(default_factory=dict)  # orphan chunks, by namespace
    held_sources: set[str] = field(default_factory=set)  # sources a hold of `c` covers
    prefixes: dict[str, list[str]] = field(default_factory=dict)  # protected, by namespace
    review: str = "off"  # the target's Agent drafts setting
    rules_read: list[set[str]] = field(default_factory=list)

    def put(self, doc: DocumentRow) -> None:
        self.live[doc.namespace] = doc


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def get_one(org: str, namespace: str, uri: str, **_: Any) -> DocumentRow | None:
        return w.live.get(namespace) if uri == URI else None

    async def delete_found(
        input: KnowledgeDeleteInput, namespace: str, doc: DocumentRow | None, active: int, *_: Any
    ) -> KnowledgeDeleteOutput:
        w.addressed.add(input.namespace)
        if doc is None:  # a source with no document: its orphan chunks go
            w.chunks.pop(namespace, None)
            w.acted.append(f"orphans of {namespace}")
            return writes._delete_answer(None, deleted=active > 0, chunks=active)
        assert doc.namespace == namespace
        w.live.pop(namespace)
        w.acted.append(namespace)
        return writes._delete_answer(doc, deleted=True, chunks=0)

    async def chunks(org: str, namespace: str, uri: str) -> int:
        return 0 if namespace in w.live else w.chunks.get(namespace, 0)

    @asynccontextmanager
    async def removal(path: str, *, namespace: str, **_: Any) -> Any:
        w.filed.append(namespace)
        yield []

    async def assert_not_held(org: str, namespace: str, uris: list[str], **kw: Any) -> None:
        assert kw.get("scope") is not None, "the head is read through the label scope"
        w.checked.append((namespace, kw.get("prior_names")))

    async def held_set(org: str, namespace: str) -> Any:
        assert namespace == NS, "the target's holds cover both names"
        return SimpleNamespace(covers=lambda names, uri: tuple(1 for _ in w.held_sources & names))

    async def rules_for_many(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
        w.rules_read.append(set(namespaces))
        stored = {
            ns: [{"prefix": p, "set_by": PERSON, "set_at": SET_AT} for p in w.prefixes.get(ns, [])]
            for ns in namespaces
        }
        return {ns: review_rules_of(stored[ns], w.review if ns == NS else "off") for ns in stored}

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(writes, "_delete_found", delete_found)
    monkeypatch.setattr(writes.governance_journal, "removal", removal)
    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", chunks)
    monkeypatch.setattr(legal_holds, "assert_not_held", assert_not_held)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(document_rules, "rules_for_many", rules_for_many)
    monkeypatch.setattr(document_rules, "review_actor", lambda: AGENT)
    return w


def _scope(monkeypatch: pytest.MonkeyPatch, *, served: bool, unheld: str = "") -> None:
    """The request reads the target, and the shadow's label set when `served`; a target
    row carrying the removal entry `unheld` is one it does not read."""
    shadows = {SHADOW: (LABELLED,)} if served else {}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        lapsed = {NS: (unheld,)} if unheld else {}
        return label_scope.LabelScope(targets=targets, shadows=shadows, unheld=lapsed)

    monkeypatch.setattr(label_scope, "_loader", loader)


async def _delete(**fields: Any) -> KnowledgeDeleteOutput:
    return await writes.handle_knowledge_delete(
        KnowledgeDeleteInput(org=ORG, namespace=NS, source_uri=URI, **fields)
    )


async def test_a_delete_acts_on_the_served_shadow_document_and_removes_the_targets(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.put(_doc(NS, 1))
    world.put(_doc(SHADOW, 2, "source:wiki"))
    _scope(monkeypatch, served=True)
    out = await _delete()
    assert (out.deleted, world.acted, world.live) == (True, [SHADOW, NS], {})
    # The request keeps naming the target: only the store calls go to the shadow.
    assert world.addressed == {NS} and world.filed == [NS, NS]
    # The target's holds, before the claim and again on the served document's own tags.
    assert world.checked == [(NS, None), (NS, {URI: frozenset({"wiki"})})]


async def test_a_delete_served_the_target_document_removes_an_older_shadow_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.put(_doc(SHADOW, 1))
    world.put(_doc(NS, 2))
    _scope(monkeypatch, served=True)
    out = await _delete()
    assert (out.deleted, world.acted) == (True, [NS, SHADOW])
    # Again under the claim, on the source tags of the shadow document removed with it.
    assert world.checked == [(NS, None), (NS, {URI: frozenset()})]


async def test_a_delete_served_no_document_removes_the_hidden_one_as_for_a_missing_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer to a caller served no document tells a hidden one from none:
    both answers go through `knowledge.delete`'s own steps and must match byte for byte."""
    _scope(monkeypatch, served=False)
    missing = await _delete()
    world.put(_doc(SHADOW, 2))
    hidden = await _delete()
    assert hidden.model_dump_json() == missing.model_dump_json() and not hidden.deleted
    assert (world.acted, world.live) == ([SHADOW], {})


@pytest.mark.parametrize("orphans", [0, 3], ids=["no chunks", "orphan chunks"])
async def test_a_delete_served_no_document_retires_the_orphans_a_missing_one_would(
    world: World, monkeypatch: pytest.MonkeyPatch, orphans: int
) -> None:
    """Fails when a caller served no document skips the missing document's steps: the
    target's orphan chunks at the address stay, and the answer differs from the one for
    a missing document with those chunks."""
    _scope(monkeypatch, served=False)
    world.chunks[NS] = orphans
    missing = await _delete()
    world.chunks[NS] = orphans
    world.put(_doc(SHADOW, 2))
    world.acted.clear()
    hidden = await _delete()
    assert hidden.model_dump_json() == missing.model_dump_json()
    assert (hidden.deleted, hidden.chunks_tombstoned) == (orphans > 0, orphans)
    retired = [f"orphans of {NS}"] if orphans else []
    assert (world.acted, world.live) == ([SHADOW, *retired], {})


async def test_a_hidden_document_under_the_target_holds_its_chunks(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the chunks of a target document the caller is not served are counted as
    the address's orphans: the answer would count a document the caller cannot read."""
    _scope(monkeypatch, served=False, unheld="r9")
    missing = await _delete()
    world.put(_doc(NS, 2, removed="r9"))
    world.chunks[NS] = 3
    hidden = await _delete()
    assert hidden.model_dump_json() == missing.model_dump_json()
    assert (world.acted, world.live) == ([NS], {})


async def _failing_count(org: str, namespace: str, uri: str) -> int:
    """The chunk count of a store that fails under the shadow."""
    if namespace == SHADOW:
        raise RuntimeError("store unavailable")
    return 0


async def test_a_failure_removing_a_hidden_document_answers_as_for_a_missing_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a backend error while a delete served no document removes a hidden one
    reaches the caller: the error tells the caller the address holds a document it cannot
    read. The document stays for the next delete or write of the address."""
    _scope(monkeypatch, served=False)
    missing = await _delete()
    world.put(_doc(SHADOW, 2))
    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", _failing_count)
    hidden = await _delete()
    assert hidden.model_dump_json() == missing.model_dump_json()
    assert (world.acted, sorted(world.live)) == ([], [SHADOW])


async def _unreadable_holds(org: str, namespace: str) -> Any:
    raise HoldsUnreadable("store unavailable")


@pytest.mark.parametrize("served", [False, True], ids=["hidden", "served"])
@pytest.mark.parametrize(
    ("failure", "refusal"),
    [
        ("store", RuntimeError),
        ("holds unread", HoldsUnreadableError),
        ("held", LegalHoldError),
        ("held since", LegalHoldError),
        ("moved", HeadMoved),
    ],
)
async def test_a_document_left_under_the_other_name_fails_the_delete_only_when_served(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    served: bool,
    failure: str,
    refusal: type[Exception],
) -> None:
    """Fails when the other name's document that stays after the served one was deleted is
    answered wrongly: one the caller is not served must leave the delete's answer as it
    is, and one it is served must fail the call, since that document would still be
    served. It stays on a backend error, holds that cannot be read, a hold of the target
    its removal reads, one placed after that read (the store's refusal of its tombstone),
    or a head that moved since its read."""
    world.put(_doc(SHADOW, 1, "source:wiki"))
    world.put(_doc(NS, 2))
    _scope(monkeypatch, served=served)
    if failure == "store":
        monkeypatch.setattr(knowledge_repo, "count_active_for_doc", _failing_count)
    elif failure == "holds unread":
        monkeypatch.setattr(legal_holds, "held_set", _unreadable_holds)
    elif failure == "held":
        world.held_sources.add("wiki")
    else:  # the store refuses the shadow's tombstone
        found = writes._delete_found
        refused = HeadMoved(URI) if failure == "moved" else LegalHoldError("held", namespace=NS)

        async def refusing(input: KnowledgeDeleteInput, namespace: str, *args: Any) -> Any:
            if namespace == SHADOW:
                raise refused
            return await found(input, namespace, *args)

        monkeypatch.setattr(writes, "_delete_found", refusing)
    if served:
        with pytest.raises(refusal):
            await _delete()
    else:
        assert (await _delete()).deleted
    assert (world.acted, sorted(world.live)) == ([NS], [SHADOW])


@pytest.mark.parametrize("served", [False, True], ids=["hidden", "served"])
async def test_a_document_left_over_a_head_clickhouse_does_not_hold_names_the_reason_when_served(
    world: World, monkeypatch: pytest.MonkeyPatch, served: bool
) -> None:
    """Fails when the other name's document that stays over a head ClickHouse does not
    hold is answered wrongly once the served one was deleted. The store refuses its
    tombstone at the commit, and its removal as written (`_delete_found`) reads the head's
    version around a read of the row to choose the refusal: one the caller is served fails
    the call with 409 `reason: "head_unpublished"`, the served document deleted, and one
    it is not served leaves the delete's answer as it is."""
    world.put(_doc(SHADOW, 1, "source:wiki"))
    world.put(_doc(NS, 2))
    _scope(monkeypatch, served=served)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    deletes = writes._delete_found  # the fixture's, which deletes what it is given
    head = 5  # the shadow's head: above its row, at a version ClickHouse does not hold
    head_reads: list[str] = []

    async def delete_found(input: KnowledgeDeleteInput, namespace: str, *args: Any) -> Any:
        found = _DELETE_FOUND if namespace == SHADOW else deletes
        return await found(input, namespace, *args)

    async def insert_one(row: dict[str, Any], *, over: int, **_: Any) -> None:
        """The commit, which refuses a tombstone written over a row below the head."""
        assert (row["namespace"], row["superseded_at"] is None, over) == (SHADOW, False, 1)
        raise HeadMoved(URI)

    async def head_versions(org: str, namespace: str, uris: Any) -> dict[str, int]:
        assert (namespace, list(uris)) == (SHADOW, [URI])
        head_reads.append("version")
        return {URI: head}

    async def head_columns(
        org: str, namespace: str, uris: list[str], columns: Any, **_: Any
    ) -> dict[str, dict[str, Any]]:
        assert (namespace, uris) == (SHADOW, [URI])
        head_reads.append("row")
        return {URI: {"source_uri": URI, "version": 1, "superseded_at": None}}

    monkeypatch.setattr(writes, "_delete_found", delete_found)
    monkeypatch.setattr(documents_repo, "insert_one", insert_one)
    monkeypatch.setattr(documents_repo, "head_versions", head_versions)
    monkeypatch.setattr(documents_repo, "head_columns", head_columns)
    if served:
        with pytest.raises(HeadUnpublished) as refused:
            await _delete()
        detail = refused.value.to_detail()
        assert (detail["code"], detail["reason"]) == ("PRECONDITION_FAILED", "head_unpublished")
        assert refused.value.source_uri == URI
    else:
        assert (await _delete()).deleted
    assert head_reads == ["version", "row", "version"]
    # The served document is deleted and the other name's stays, whoever is served it.
    assert (world.acted, sorted(world.live)) == ([NS], [SHADOW])


def _held(monkeypatch: pytest.MonkeyPatch, world: World, source: str) -> None:
    """The target's legal holds as written, one active hold on `source` covering every
    document that carries its tag, judged on the heads in `world` by a caller who does not
    administer the namespace."""
    hold = Hold(
        org=ORG,
        namespace=NS,
        hold_no=1,
        state="active",
        reason="",
        targets=(Target("source", source),),
        placed_by=PERSON,
        placed_at=SET_AT,
        updated_by=PERSON,
        updated_at=SET_AT,
        released_by="",
        released_at=None,
        erased_at=None,
        version=1,
    )

    async def active(org: str, namespace: str) -> list[Hold]:
        return [hold]

    async def heads(ch: Any, sql: str, params: dict[str, Any], *_: Any) -> list[Any]:
        """The head at URI under the namespace read, with its label columns when asked."""
        doc = world.live.get(params["ns"])
        if doc is None:
            return []
        row = {"source_uri": URI, "stags": doc.tags, "title": doc.title}
        if "label_set_id" in sql:
            row |= {"label_set_id": doc.label_set_id, "reach_removed": doc.reach_removed}
        return [row]

    async def not_admin(*_: Any) -> bool:
        return False

    monkeypatch.setattr(legal_holds, "assert_not_held", _ASSERT_NOT_HELD)
    monkeypatch.setattr(legal_holds, "_active_holds", active)
    monkeypatch.setattr(holds_store, "query_all_sliced", heads)
    monkeypatch.setattr(legal_holds.authz, "row_reach", not_admin)
    world.held_sources.add(source)


async def test_a_source_hold_on_a_hidden_target_head_does_not_refuse(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the holds are judged on the source tags of a target head the caller is
    not served: a delete of the served shadow document would be refused 423, which tells
    the caller the hidden head carries a held source. The served document's own tags, and
    the address, still refuse."""
    _held(monkeypatch, world, "wiki")
    _scope(monkeypatch, served=True, unheld="r9")
    world.put(_doc(NS, 1, "source:wiki", removed="r9"))
    world.put(_doc(SHADOW, 2))
    out = await _delete()
    # The hidden head stays, as the hold on its source keeps it, and is not named.
    assert (out.deleted, world.acted, list(world.live)) == (True, [SHADOW], [NS])

    world.put(_doc(SHADOW, 3, "source:wiki"))
    with pytest.raises(LegalHoldError):
        await _delete()
    assert sorted(world.live) == [NS, SHADOW]


async def test_a_held_shadow_document_removed_with_the_served_target_refuses(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the holds are judged on the served target head's tags alone: the hold on
    the source of the served shadow document removed with it keeps that document, the
    delete answers deleted=True, and the next read serves the held document."""
    _held(monkeypatch, world, "wiki")
    _scope(monkeypatch, served=True)
    world.put(_doc(SHADOW, 1, "source:wiki"))
    world.put(_doc(NS, 2, "source:docs"))
    with pytest.raises(LegalHoldError):
        await _delete()
    assert (world.acted, sorted(world.live)) == ([], [NS, SHADOW])


async def test_a_held_hidden_document_stays_and_the_answer_says_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope(monkeypatch, served=False)
    missing = await _delete()
    world.put(_doc(SHADOW, 2, "source:wiki"))
    world.held_sources.add("wiki")
    out = await _delete()
    assert out.model_dump_json() == missing.model_dump_json()
    assert (world.acted, list(world.live)) == ([], [SHADOW])


async def test_a_protected_prefix_of_the_target_refuses_a_delete_served_from_the_shadow(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the document stored in the shadow is judged by the shadow's rules, which
    no one sets: the agent deletes under the target's protected prefix."""
    world.put(_doc(SHADOW, 2))
    world.prefixes[NS] = ["docs://"]
    _scope(monkeypatch, served=True)
    with pytest.raises(DocumentLockedError):
        await _delete()
    assert (world.acted, list(world.live), world.rules_read) == ([], [SHADOW], [{NS}])


async def test_a_protected_target_document_refuses_a_delete_served_from_the_shadow(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the document under the other name goes unjudged: the agent's delete of
    the shadow's revision removes a document a person protected."""
    world.put(_doc(NS, 1, protected_by=PERSON))
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    with pytest.raises(DocumentLockedError):
        await _delete()
    assert (world.acted, sorted(world.live)) == ([], [NS, SHADOW])


async def test_a_delete_that_keeps_the_served_document_keeps_the_other_too(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.put(_doc(NS, 1))
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    out = await _delete(expected_revision=1)
    assert (out.outcome, out.revision) == ("conflict", 2)
    assert (world.acted, sorted(world.live)) == ([], [NS, SHADOW])


def _upsert_apart(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A write whose label stores it in the shadow; the steps past the judge are recorded."""
    ran: list[str] = []

    async def label_for_write(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(entries=("r1",), person="")

    async def record_write(*_: Any, **__: Any) -> None:
        ran.append("record_write")

    async def upsert(*_: Any, **__: Any) -> Any:
        ran.append("upsert")
        raise AssertionError("the write is refused before it is stored")

    monkeypatch.setattr(write_labels, "label_for_write", label_for_write)
    monkeypatch.setattr(write_labels, "record_write", record_write)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    return ran


async def _upsert() -> Any:
    return await writes.handle_knowledge_upsert_op(
        KnowledgeUpsertInput(org=ORG, namespace=NS, source_uri=URI, content="new text")
    )


async def test_a_write_stored_apart_from_a_protected_document_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the write stored in the shadow publishes and then removes the target's
    protected document: an agent's write over it would be refused."""
    world.put(_doc(NS, 1, protected_by=PERSON))
    _scope(monkeypatch, served=True)
    ran = _upsert_apart(monkeypatch)
    with pytest.raises(DocumentLockedError) as refused:
        await _upsert()
    # Judged as the write's own op over the target's document.
    assert str(refused.value).startswith("knowledge.upsert refused: ")
    assert (refused.value.extra["reason"], refused.value.extra["refused_action"]) == (
        "document_protected",
        "upsert",
    )
    assert (ran, list(world.live)) == ([], [NS])


async def test_a_write_stored_apart_that_would_be_a_draft_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No draft held under the shadow replaces the target's document: under Agent drafts
    the write over it is refused, 403 `review_required`."""
    world.put(_doc(NS, 1))
    world.review = "agent_drafts"
    _scope(monkeypatch, served=True)
    ran = _upsert_apart(monkeypatch)
    with pytest.raises(AuthInsufficientError) as refused:
        await _upsert()
    assert str(refused.value).startswith("knowledge.upsert refused: ")
    assert refused.value.extra == {"reason": "review_required", "refused_action": "upsert"}
    assert (ran, world.rules_read) == ([], [{NS}])


async def test_a_published_write_removes_an_older_document_under_the_other_name(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.put(_doc(NS, 1))
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    await writes._supersede_other_name(ORG, SHADOW, URI)
    assert (world.acted, list(world.live)) == ([NS], [SHADOW])


async def test_a_document_protected_since_the_write_was_judged_stays(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The removal judges again from the head read under the claim: a protection set
    between the write's judge and its publish keeps the document."""
    world.put(_doc(NS, 1, protected_by=PERSON))
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    await writes._supersede_other_name(ORG, SHADOW, URI)
    assert (world.acted, sorted(world.live)) == ([], [NS, SHADOW])


async def test_a_newer_document_under_the_other_name_stays(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.put(_doc(SHADOW, 2))
    world.put(_doc(NS, 3))  # written under the target since
    _scope(monkeypatch, served=True)
    await writes._supersede_other_name(ORG, SHADOW, URI)
    assert (world.acted, sorted(world.live)) == ([], [NS, SHADOW])


@pytest.mark.parametrize("expected_revision", [None, 0])
async def test_a_write_over_a_document_its_caller_is_not_served_answers_as_over_none(
    monkeypatch: pytest.MonkeyPatch, expected_revision: int | None
) -> None:
    """Fails when a write stored in the shadow settles against, is judged over, inherits
    from or answers with another label's document at its address: its answer differs from
    a first write's at an empty address (`unchanged` for the same text, a conflict that
    names that document), or its row carries that document's label or settings. That
    document goes, as one the caller is not served goes with a delete."""
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch)
    removed: list[DocumentRow] = []

    async def remove_unserved(org: str, docs: list[DocumentRow]) -> int:
        removed.extend(docs)
        for d in docs:
            gone = {"version": d.version + 1, "superseded_at": SET_AT}
            store.documents[d.source_uri] = d.model_copy(update=gone)
        return len(docs)

    monkeypatch.setattr(writes, "_remove_unserved", remove_unserved)

    def body(uri: str, revision: int | None) -> KnowledgeUpsertInput:
        return KnowledgeUpsertInput(
            org=ORG,
            namespace=SHADOW,
            source_uri=uri,
            content="the same text",
            title="T",
            expected_revision=revision,
        )

    await writes.handle_knowledge_upsert(body(URI, None))  # another label's document
    other = {"label_set_id": LABELLED, "auto_anchors_off": 1}
    store.documents[URI] = store.documents[URI].model_copy(update=other)
    # The caller reads the target and no label set of its shadow.
    unserved = label_scope.LabelScope(targets=(NS,), shadows={})
    over_hidden = await writes.handle_knowledge_upsert(body(URI, expected_revision), scope=unserved)
    first = await writes.handle_knowledge_upsert(
        body("docs://other.md", expected_revision), scope=unserved
    )
    assert over_hidden.outcome == "published"
    # The revision is numbered past the removed document's (`next_revision`).
    differ = {"doc_id", "source_uri", "revision"}
    assert over_hidden.model_dump(exclude=differ) == first.model_dump(exclude=differ)
    assert [(d.label_set_id, d.superseded_at) for d in removed] == [(LABELLED, None)]
    stored = store.documents[URI]
    assert stored.superseded_at is None and stored.doc_id == over_hidden.doc_id
    assert (stored.label_set_id, stored.auto_anchors_off) == (0, 0)


async def test_a_refusal_to_remove_a_hidden_document_still_reads_the_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch)
    previous = _doc(SHADOW, 1)
    newer = _doc(SHADOW, 2)
    store.documents[URI] = previous

    async def moved(org: str, docs: list[DocumentRow]) -> None:
        assert org == ORG and docs == [previous]
        # Only the read under the write's claim sees the version that refused removal.
        store.behind[URI] = previous
        store.documents[URI] = newer
        raise HeadMoved(URI)

    monkeypatch.setattr(writes, "_remove_unserved", moved)
    result = await writes.handle_knowledge_upsert(
        KnowledgeUpsertInput(org=ORG, namespace=SHADOW, source_uri=URI, content="new text"),
        scope=label_scope.LabelScope(targets=(NS,), shadows={}),
    )
    assert result.outcome == "published"
    assert store.documents[URI].revision == newer.revision + 1
    assert store.documents[URI].label_set_id == 0


async def test_a_capped_shadow_serves_the_document_its_request_holds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the document a request is served at an address skips a shadow whose
    label sets the loader could not read whole: a search or a listing reads that shadow
    and judges its rows by the entries the request holds, so `knowledge.get` would answer
    missing for a document they serve. A shadow document carrying an entry the request
    does not hold stays unserved."""
    held = "c#1"
    world.put(_doc(NS, 1))
    labelled = _doc(SHADOW, 2).model_copy(
        update={"input_namespaces": [held], "label_set_id": label_scope.label_identity([held], 0)}
    )
    world.put(labelled)

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        admit = label_scope.AdmitContext(allowed=frozenset({held}))
        return label_scope.LabelScope(targets=targets, capped=frozenset({SHADOW}), admit=admit)

    monkeypatch.setattr(label_scope, "_loader", loader)
    assert await source_claims.served_document(ORG, NS, URI) == labelled
    other = [held, "other#1"]
    world.put(
        labelled.model_copy(
            update={"input_namespaces": other, "label_set_id": label_scope.label_identity(other, 0)}
        )
    )
    assert await source_claims.served_document(ORG, NS, URI) == world.live[NS]


async def test_a_live_document_is_served_before_a_newer_deleted_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read that keeps deleted documents is served the target's tombstone
    over the live shadow document a labelled write published: removing the target's
    document wrote that tombstone at a later version, so the read would answer a deleted
    document while a live one stands. A deleted document is served when none is live."""
    labelled = _doc(SHADOW, 2)
    tombstone = _doc(NS, 3).model_copy(update={"superseded_at": SET_AT})
    world.put(labelled)
    world.put(tombstone)
    _scope(monkeypatch, served=True)
    assert await source_claims.served_document(ORG, NS, URI, include_superseded=True) == labelled
    world.live.pop(SHADOW)
    assert await source_claims.served_document(ORG, NS, URI, include_superseded=True) == tombstone
