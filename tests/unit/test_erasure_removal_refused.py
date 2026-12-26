"""A person erasure whose document removal the privacy removal funnel refuses over a head
ClickHouse does not hold at its version fails with `SpeakerHeadsUnpublished`: the three
calls of `speaker_documents` into the funnel raise it, a step's ledger row and audit row
name the step and that kind, and a release leaves its rows waiting."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import pytest

import server.erasure.app.saga as saga
from server.core import ch_params
from server.core.listed_names import quoted_name
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import hold_waits, speaker_added, speaker_derived, speaker_saga
from server.erasure.domain.failure_reason import caller_reason, shown_reason
from server.erasure.store import census as erasure_census
from server.knowledge.app import document_removals, legal_holds, speaker_documents
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.knowledge.store.document_purge import PurgeResult
from server.knowledge.store.pg_documents import HeadMoved, HeadUnpublished
from tests.unit.test_document_removals import DOC_A, DOC_B, _head, _World
from tests.unit.test_document_removals import world as world  # the fixture

ORG, NS, E1 = "org-a", "a", "e1"
ONE, TWO = "doc://made-up/one", "doc://made-up/two"
NO_HOLDS = HeldSet(sources={}, docs={})
REFUSED = f"documents of {quoted_name(NS)} have a head ClickHouse does not hold"


class _Later(HeadMoved):
    """A refusal of the funnel that is a subclass of `HeadMoved`."""


class _Reads:
    """The two head reads of a refused call. `kept` is the address the funnel's own read
    (`writes.unpublished_head`) answers for a list that names it; `waiting` is what the
    count read (`speaker_documents.unpublished_heads`) answers of the list it is asked,
    which `asked` keeps."""

    def __init__(self) -> None:
        self.kept: str | None = ONE
        self.waiting: list[str] = []
        self.asked: list[tuple[str, str, list[str]]] = []

    async def unpublished_head(self, org: str, namespace: str, read: dict[str, int]) -> str | None:
        return self.kept if self.kept in read else None

    async def head_refusal(self, org: str, namespace: str, uri: str) -> HeadMoved:
        """`writes.head_refusal` of a head the facts read leaves out."""
        return HeadUnpublished(uri)

    async def unpublished_heads(self, org: str, ns: str, uris: Sequence[str]) -> list[str]:
        self.asked.append((org, ns, list(uris)))
        return [u for u in self.waiting if u in uris]


@pytest.fixture
def reads(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Reads:
    r = _Reads()

    async def no_source(org: str, ns: str, name: str) -> None:
        return None

    monkeypatch.setattr(document_removals.writes, "unpublished_head", r.unpublished_head)
    monkeypatch.setattr(document_removals.writes, "head_refusal", r.head_refusal)
    monkeypatch.setattr(speaker_documents, "unpublished_heads", r.unpublished_heads)
    monkeypatch.setattr(speaker_documents.sources_store, "get_source", no_source)
    return r


def _list_delete_refuses(monkeypatch: pytest.MonkeyPatch, error: HeadMoved) -> None:
    """The funnel's list delete raises `error`, as it does for a head written between the
    funnel's own head read and the delete's."""

    async def bulk_delete(input: Any, *, review_route: str) -> None:
        raise error

    monkeypatch.setattr(document_removals.writes, "handle_knowledge_bulk_delete", bulk_delete)


def _nothing_written(w: _World) -> bool:
    return (w.rows, w.tombstoned, w.audits) == ({}, [], [])


def _is_the_sagas_refusal(e: BaseException, count: int) -> bool:
    """`e` is the saga's refusal of `count` documents of the namespace, raised from the
    funnel's, and its text names no address."""
    text = str(e)
    return (
        text.startswith(f"{count} {REFUSED}; `loom reconcile --restored clickhouse")
        and isinstance(e.__cause__, HeadMoved)
        and "doc://" not in text
    )


# Fails when `erase_derived` raises the funnel's refusal as it is.
@pytest.mark.parametrize(
    ("waiting", "count"),
    [([], 1), ([ONE, TWO], 2)],
    ids=["the count read names none", "the count read names both"],
)
async def test_a_refused_removal_of_a_document_erased_whole_raises_the_sagas_refusal(
    world: _World, reads: _Reads, waiting: list[str], count: int
) -> None:
    world.heads = {ONE: _head(DOC_A), TWO: _head(DOC_B)}
    reads.waiting = waiting
    with pytest.raises(speaker_saga.SpeakerHeadsUnpublished) as refused:
        await speaker_documents.erase_derived(
            ORG, NS, {ONE: 3, TWO: 3}, erasure_id=E1, held=NO_HOLDS
        )
    assert _is_the_sagas_refusal(refused.value, count)
    assert reads.asked == [(ORG, NS, [ONE, TWO])]
    assert _nothing_written(world)


# Fails when `erase_derived` counts the documents of every address of its call: the count
# read is asked for the group the funnel refused, and an address whose head is past the
# revision judged is in no group.
async def test_the_count_read_is_asked_for_the_refused_group_alone(
    world: _World, reads: _Reads
) -> None:
    world.heads = {ONE: _head(DOC_A), TWO: _head(DOC_B)}
    with pytest.raises(speaker_saga.SpeakerHeadsUnpublished) as refused:
        # The head of TWO stands at revision 3: the call leaves it as revised.
        await speaker_documents.erase_derived(
            ORG, NS, {ONE: 3, TWO: 2}, erasure_id=E1, held=NO_HOLDS
        )
    assert _is_the_sagas_refusal(refused.value, 1)
    assert reads.asked == [(ORG, NS, [ONE])]
    assert _nothing_written(world)


# Fails when a tombstone the list delete refuses after the funnel's own head read raises
# the funnel's refusal as it is, or when only `HeadMoved` itself is caught.
@pytest.mark.parametrize("error", [HeadMoved, _Later], ids=["HeadMoved", "a subclass"])
async def test_a_removal_whose_tombstone_is_refused_raises_the_sagas_refusal(
    world: _World, reads: _Reads, monkeypatch: pytest.MonkeyPatch, error: type[HeadMoved]
) -> None:
    world.heads = {ONE: _head(DOC_A), TWO: _head(DOC_B)}
    reads.kept = None
    _list_delete_refuses(monkeypatch, error(ONE))
    with pytest.raises(speaker_saga.SpeakerHeadsUnpublished) as refused:
        await speaker_documents.erase_derived(
            ORG, NS, {ONE: 3, TWO: 3}, erasure_id=E1, held=NO_HOLDS
        )
    assert _is_the_sagas_refusal(refused.value, 1)
    # The funnel records before it tombstones: the records of the call stay.
    assert [r["state"] for u in (ONE, TWO) for r in world.records(u)] == ["removed", "removed"]
    assert (world.tombstoned, world.audits) == ([], [])


# Fails when `remove_deleted` raises the funnel's refusal as it is.
async def test_a_refused_removal_of_a_deleted_document_raises_the_sagas_refusal(
    world: _World, reads: _Reads
) -> None:
    world.heads = {ONE: _head(DOC_A, deleted=True)}
    with pytest.raises(speaker_saga.SpeakerHeadsUnpublished) as refused:
        await speaker_documents.remove_deleted(ORG, NS, {ONE: DOC_A}, erasure_id=E1, held=NO_HOLDS)
    assert _is_the_sagas_refusal(refused.value, 1)
    assert reads.asked == [(ORG, NS, [ONE])]
    assert _nothing_written(world)


# Fails when the repair of a purge's `unremoved` addresses raises the funnel's refusal as
# it is.
async def test_a_refused_tombstone_of_a_purge_raises_the_sagas_refusal(
    world: _World, reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads = {ONE: _head(DOC_A)}
    reads.kept = None
    await document_removals.privacy_remove(
        ORG,
        NS,
        [ONE],
        cause="erasure",
        source=None,
        pass_id=E1,
        actor=SPEAKER_ERASURE_ACTOR,
        held=NO_HOLDS,
        decided=document_removals.decided_for(None, "erasure"),
    )
    assert [r["state"] for r in world.records(ONE)] == ["removed"]
    world.tombstoned.clear()
    world.audits.clear()

    async def purge_documents(org: str, ns: str, uris: Sequence[str], **_: Any) -> PurgeResult:
        # The head is live again under its `removed` record.
        return PurgeResult(done=[], left=list(uris), statements=0, unremoved=list(uris))

    monkeypatch.setattr(speaker_documents.document_purge, "purge_documents", purge_documents)
    _list_delete_refuses(monkeypatch, HeadMoved(ONE))
    with pytest.raises(speaker_saga.SpeakerHeadsUnpublished) as refused:
        await speaker_documents.purge_deleted(
            ORG, NS, {ONE: DOC_A}, erasure_id=E1, actor=SPEAKER_ERASURE_ACTOR
        )
    assert _is_the_sagas_refusal(refused.value, 1)
    assert reads.asked == [(ORG, NS, [ONE])]
    assert [r["state"] for r in world.records(ONE)] == ["removed"]
    assert (world.tombstoned, world.audits) == ([], [])


# Fails when the count read is handed the addresses of a call in one list whatever its
# size: a list of long addresses is wider than one bound parameter.
async def test_the_count_read_is_asked_once_for_each_list_a_parameter_carries(
    world: _World, reads: _Reads
) -> None:
    width = ch_params.FIELD_BYTES // 2 - 100
    first, second, third = (f"doc://made-up/{n}".ljust(width, "x") for n in "123")
    world.heads = {u: _head(DOC_A, deleted=True) for u in (first, second, third)}
    reads.kept = third
    reads.waiting = [first, third]
    with pytest.raises(speaker_saga.SpeakerHeadsUnpublished) as refused:
        await speaker_documents.remove_deleted(
            ORG, NS, dict.fromkeys((third, first, second), DOC_A), erasure_id=E1, held=NO_HOLDS
        )
    assert _is_the_sagas_refusal(refused.value, 2)
    assert [asked for _, _, asked in reads.asked] == [[first, second], [third]]


# Fails when a count read that fails is taken as no document waiting: the call raises the
# read's error, and no refusal with a count is built.
async def test_a_refused_removal_raises_the_error_of_a_count_read_that_fails(
    world: _World, reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Unread(RuntimeError):
        pass

    async def unread(org: str, ns: str, uris: Sequence[str]) -> list[str]:
        raise Unread

    monkeypatch.setattr(speaker_documents, "unpublished_heads", unread)
    world.heads = {ONE: _head(DOC_A)}
    with pytest.raises(Unread):
        await speaker_documents.erase_derived(ORG, NS, {ONE: 3}, erasure_id=E1, held=NO_HOLDS)
    assert _nothing_written(world)


async def _erase_judged() -> int:
    res, _revised = await speaker_documents.erase_derived(
        ORG, NS, {ONE: 3, TWO: 3}, erasure_id=E1, held=NO_HOLDS
    )
    return len(res.done)


async def _erase_added() -> int:
    res, _revised = await speaker_documents.erase_derived(
        ORG, NS, dict.fromkeys((ONE, TWO)), erasure_id=E1, held=NO_HOLDS
    )
    return len(res.done)


async def _remove_deleted() -> int:
    res = await speaker_documents.remove_deleted(
        ORG, NS, {ONE: DOC_A}, erasure_id=E1, held=NO_HOLDS
    )
    return len(res.removed)


async def _run_one_step(
    monkeypatch: pytest.MonkeyPatch, step: str, step_fn: Callable[[], Awaitable[int]]
) -> tuple[Any, list[dict[str, Any]], list[dict[str, Any]]]:
    """`run_saga` over a saga whose one step is `step_fn` under the name `step`: its
    answer, its checkpoints and the arguments of its audit rows."""
    checkpoints: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []

    async def fake_checkpoint(**kw: Any) -> None:
        checkpoints.append(kw)

    async def fake_emit(**kw: Any) -> None:
        audits.append(kw)

    async def fake_census(
        org: str,
        st: str,
        sv: Any,
        *,
        ch: Any = None,
        spellings: Any = (),
        named: Any = None,
        **_: Any,
    ) -> dict[str, int]:
        return {"loom.memory": 0}

    async def fake_saga(
        org: str, namespace: Any, *, completed: set[str], row: Any, verify: Any = None, **_: Any
    ) -> list[Any]:
        return [await saga._do_step(step_name=step, step_fn=step_fn, completed=completed, row=row)]

    monkeypatch.setattr(saga, "_saga_namespace", fake_saga)
    monkeypatch.setattr(saga, "checkpoint", fake_checkpoint)
    monkeypatch.setattr(saga.audit, "emit", fake_emit)
    monkeypatch.setattr(erasure_census, "residue_census", fake_census)
    monkeypatch.setattr(erasure_census, "table_residue", fake_census)
    out = await saga.run_saga(
        input=ErasureRequestInput(
            org=ORG,
            scope_type="namespace_list",
            scope_value='{"namespaces": ["a"]}',
            requester="ci",
        ),
        row={"id": E1, "actor": "human:ci"},
        erasure_id=E1,
        requested_at=saga.datetime.now(saga.UTC).replace(tzinfo=None),
        previously_completed=set(),
    )
    return out, checkpoints, audits


# Fails when the reason a step stores for a refused removal is not its name and the kind
# `SpeakerHeadsUnpublished`, when the step is recorded completed, or when the refusal's
# text, the count and the namespace, does not reach the saga's log.
@pytest.mark.usefixtures("no_mirrors")
@pytest.mark.parametrize(
    ("step", "step_fn", "deleted"),
    [
        ("speaker.derived", _erase_judged, False),
        ("speaker.added", _erase_added, False),
        ("speaker.purge_versions", _remove_deleted, True),
    ],
    ids=["speaker.derived", "speaker.added", "speaker.purge_versions"],
)
async def test_a_step_whose_removal_is_refused_records_its_step_and_the_kind(
    world: _World,
    reads: _Reads,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: str,
    step_fn: Callable[[], Awaitable[int]],
    deleted: bool,
) -> None:
    world.heads = {ONE: _head(DOC_A, deleted=deleted), TWO: _head(DOC_B, deleted=deleted)}
    with caplog.at_level(logging.ERROR, logger=saga.__name__):
        out, checkpoints, audits = await _run_one_step(monkeypatch, step, step_fn)
    assert f"1 {REFUSED}" in caplog.text
    reason = f"{step}: SpeakerHeadsUnpublished"
    terminal = checkpoints[-1]
    assert (out.status, terminal["status"]) == ("failed", "failed")
    assert terminal["failure_reason"] == out.failure_reason == shown_reason(reason) == reason
    (failed,) = [a for a in audits if a["event_type"] == "erasure.failed"]
    assert failed["subject"]["error"] == reason
    assert terminal["steps_completed"] == out.steps_completed == []
    assert failed["subject"]["steps_completed"] == []
    assert "doc://" not in f"{terminal} {audits} {out}"
    # The recovery worker's terminal row keeps the same reason whole.
    abandoned = f"max_attempts (5) exceeded; last: {reason}"
    assert caller_reason(abandoned) == abandoned
    assert _nothing_written(world)


# Fails when a release whose removal is refused marks a row done, or its runner fails
# with the funnel's refusal as it is.
@pytest.mark.parametrize(
    "run",
    [speaker_derived.release_erase, speaker_added.release_erase],
    ids=["a derived document", "an added document"],
)
async def test_a_release_whose_removal_is_refused_leaves_its_rows_waiting(
    world: _World,
    reads: _Reads,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    run: Callable[..., Awaitable[None]],
) -> None:
    async def held_now(org: str, namespace: str, uris: Sequence[str]) -> tuple[HeldSet, dict]:
        return NO_HOLDS, {}

    monkeypatch.setattr(legal_holds, "held_now", held_now)
    world.heads = {ONE: _head(DOC_A)}
    page = [{"source_uri": ONE, "decision_keys": [f"{speaker_derived.REVISION_KEY}3"]}]
    with caplog.at_level(logging.WARNING, logger=hold_waits.__name__):
        done = await hold_waits._attempt(ORG, NS, hold_waits.ReleaseRunner(run=run), E1, page)
    assert done is None  # every row of the call stays waiting
    (warning,) = [r for r in caplog.records if r.name == hold_waits.__name__]
    assert isinstance(warning.args, tuple) and warning.args[-1] == "SpeakerHeadsUnpublished"
    assert "doc://" not in warning.getMessage()
    assert _nothing_written(world)
