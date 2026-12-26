"""`speaker_saga.after_mined`: after a document's decisions are mined, a namespace with no
suppression entry costs one keyed read, a document that is no meeting, chat or page mapped
by its blocks' authors never fails its mining over entries that cannot be read, and a held
meeting's quoting decisions are written on its wait row before they are purged, and purged
again by key from that row by each later pass until a purge confirms them."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from server.erasure.app import speaker_entries, speaker_saga
from server.knowledge.app import document_state, speaker_documents
from server.knowledge.app.document_state import HeadFacts

URI = "gdrive://acme/files/f1"


def _facts(metadata: dict[str, Any], *, deleted: bool = False) -> HeadFacts:
    return HeadFacts(1, deleted, None, "-", "d1", 1, metadata, ())


@dataclass
class Reads:
    facts: dict[str, HeadFacts] = field(default_factory=dict)  # what head_facts answers
    heads: list[str] = field(default_factory=list)
    loads: list[str] = field(default_factory=list)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
    r = Reads()

    async def head_facts(org: str, ns: str, uris: list[str]) -> dict[str, HeadFacts]:
        r.heads.extend(uris)
        return {u: r.facts[u] for u in uris if u in r.facts}

    async def load_current(org: str, ns: str, uris: list[str]) -> dict[str, Any]:
        r.loads.extend(uris)
        return {}

    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(speaker_documents, "load_current", load_current)
    return r


async def test_no_entry_costs_no_head_read(reads: Reads) -> None:
    assert await speaker_saga.after_mined("o", "eng", URI) == 0
    assert reads.heads == []
    assert reads.loads == []


async def _unreadable(org: str, ns: str) -> Any:
    raise RuntimeError("store down")


@pytest.mark.parametrize(
    "facts",
    [
        None,
        _facts({"ingested_format": "markdown"}),
        _facts({"ingested_format": "transcript"}, deleted=True),
    ],
)
async def test_unreadable_entries_never_fail_a_document_that_is_no_live_discussion(
    reads: Reads, monkeypatch: pytest.MonkeyPatch, facts: HeadFacts | None
) -> None:
    monkeypatch.setattr(speaker_entries, "active_entries", _unreadable)
    if facts is not None:
        reads.facts[URI] = facts
    assert await speaker_saga.after_mined("o", "eng", URI) == 0
    assert reads.loads == []


@pytest.mark.parametrize(
    "metadata",
    [
        {"ingested_format": "transcript"},
        # A page whose map names its blocks' authors, though it is no meeting.
        {"source_kind": "notion", "source_item_type": "other_document"},
    ],
    ids=["meeting", "page"],
)
async def test_unreadable_entries_fail_a_turn_mapped_document(
    reads: Reads, monkeypatch: pytest.MonkeyPatch, metadata: dict[str, Any]
) -> None:
    monkeypatch.setattr(speaker_entries, "active_entries", _unreadable)
    reads.facts[URI] = _facts(metadata)
    with pytest.raises(speaker_saga.suppression.SuppressionUnreadable):
        await speaker_saga.after_mined("o", "eng", URI)


async def _world(monkeypatch: pytest.MonkeyPatch, *, held: bool) -> tuple[Any, Any]:
    """A held (or unheld) meeting quoting Ana, whose entry keeps her out of `sw.NS`."""
    from server.knowledge.app import suppression
    from tests.unit import speaker_world as sw

    world = sw.World().install(monkeypatch)
    meeting = sw.meeting(URI, [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)])
    world.add(meeting)
    if held:
        world.holds[(sw.NS, URI)] = (7,)
    decision = sw.decision("k1", URI)
    world.quoting[URI] = [decision]
    world.stored_keys.add(decision.key)
    se = sw.entry_of(sw.stored(sw.request()))

    async def suppressor(org: str, ns: str) -> Any:
        return suppression.Suppressor.of(org, [se])

    async def entry(org: str, ns: str, entry_id: str) -> Any:
        return se if entry_id == se.entry_id else None

    async def head_facts(org: str, ns: str, uris: list[str]) -> dict[str, HeadFacts]:
        return {URI: _facts({"ingested_format": "transcript"})}

    monkeypatch.setattr(suppression, "suppressor", suppressor)
    monkeypatch.setattr(speaker_entries, "entry", entry)
    monkeypatch.setattr(document_state, "head_facts", head_facts)
    return world, se


async def test_a_held_meetings_quoting_decision_is_written_on_its_wait_row_before_the_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The purge deletes the head first: a key it leaves unconfirmed is found again by
    no read, so the wait row names it for the release to purge by key."""
    from server.erasure.store.speaker_items import key_text

    world, se = await _world(monkeypatch, held=True)
    [decision] = world.quoting[URI]
    assert await speaker_saga.after_mined("o", "eng", URI) == 1
    [wait] = world.waits
    assert wait["docs"] == {URI: (7,)}
    assert wait["decision_keys"] == {URI: [key_text(decision.key)]}
    assert wait["suppression_entry"] == se.entry_id and wait["reopen_done"] is True
    assert wait["turns"] == {URI: 1}
    assert world.calls.index("waits") < world.calls.index("purge_decisions")
    assert world.purged_keys == [[decision.key]]
    assert not world.stored_keys


async def test_a_key_left_unconfirmed_fails_the_try_and_the_next_purges_it_by_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first purge deletes the decision's head, so the next mining pass finds it
    again only on the wait row: each pass purges the row's keys until they are confirmed,
    and fails its try until then, so the document is mined again."""
    world, _se = await _world(monkeypatch, held=True)
    [decision] = world.quoting[URI]
    world.unconfirmed.add(decision.key)
    for _ in range(2):
        with pytest.raises(speaker_saga.SpeakerPurgeIncomplete):
            await speaker_saga.after_mined("o", "eng", URI)
    assert world.quoting[URI] == []
    world.unconfirmed.clear()
    assert await speaker_saga.after_mined("o", "eng", URI) == 1
    assert world.purged_keys == [[decision.key]] * 3
    assert not world.stored_keys
    assert len(world.waits) == 1  # only the pass that found the key writes it on the row


def _placed_onto(world: Any) -> Any:
    """The meeting's mined change placed onto another document's decision as a version
    said before its current one (r1) and as a superseded proposal (prop-1), both quoting
    Ana: the current version (r2) does not, so the decision is not one to purge."""
    from tests.unit import speaker_world as sw

    [mined] = world.quoting[URI]
    placed = replace(mined, quoting=False, quoted=frozenset({"r1", "prop-1"}))
    world.quoting[URI] = [placed]
    proposal = replace(sw.version("prop-1", sw.SHIP), status="superseded", proposal=True)
    world.decision_versions[placed.key] = [
        sw.version("r1", sw.SHIP, memory_versions=(2,)),
        sw.version("r2", "We ship after the review", current=True, memory_versions=(3,)),
        proposal,
    ]
    return placed


async def test_a_held_meetings_change_placed_as_an_earlier_version_or_a_proposal_is_scrubbed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a held meeting's mining leaves the person's words in a version that is
    not current or in a proposal it placed onto another document's decision: the decision
    stays, that version scrubbed and that proposal deleted as `speaker.decisions` keeps
    one, and nothing is purged or written on the wait row."""
    world, _se = await _world(monkeypatch, held=True)
    placed = _placed_onto(world)
    assert await speaker_saga.after_mined("o", "eng", URI) == 0
    assert world.waits == [] and world.purged_keys == []
    assert world.kept_changes == [
        ("restamp", placed.key, (["r1"], [])),
        ("scrub", placed.key, {"r1": [2]}),
        ("proposals", placed.key, ["prop-1"]),
    ]
    assert placed.key in world.stored_keys


async def test_a_scrub_left_by_a_held_meetings_mining_fails_its_try(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, _se = await _world(monkeypatch, held=True)
    _placed_onto(world)
    world.stamp_left = 1
    with pytest.raises(speaker_saga.SpeakerPurgeIncomplete):
        await speaker_saga.after_mined("o", "eng", URI)


async def test_an_unheld_meeting_leaves_its_decisions_to_the_saga(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, _se = await _world(monkeypatch, held=False)
    assert await speaker_saga.after_mined("o", "eng", URI) == 0
    assert world.waits == [] and world.purged_keys == []


def _cache_drop(monkeypatch: pytest.MonkeyPatch, first: Any = None) -> dict[str, Any]:
    """Stand-ins for the three deletes of `drop_answer_caches` and its write-mark bump:
    each records the removal path it runs inside and whether its writes are quorum writes.
    `first` runs inside the first delete."""
    from server.core import ch, governance_journal, namespace_write_marks

    seen: dict[str, Any] = {}

    def reading(name: str) -> Any:
        async def run(org: str, *args: Any) -> None:
            seen[name] = (governance_journal.scope_tables(), ch.quorum_writes_var.get())
            if first is not None and name == "llm_response_cache":
                await first()

        return run

    steps = speaker_saga.graph_steps
    monkeypatch.setattr(
        steps, "delete_llm_response_cache_by_namespace", reading("llm_response_cache")
    )
    monkeypatch.setattr(steps, "delete_ask_precedents_by_namespace", reading("ask_precedents"))
    monkeypatch.setattr(steps, "delete_code_answers_by_namespace", reading("code_answers"))
    monkeypatch.setattr(namespace_write_marks, "bump", reading("bump"))
    return seen


async def test_the_answer_cache_drop_deletes_inside_the_erasure_request_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when one of the three deletes of the cached answers runs outside
    `governance_journal.journalled_by("erasure.request")`, when the path entered has
    another id, when the write-mark bump runs inside it, or when the drop writes a
    governance record."""
    from server.core import governance_journal

    entered: list[str] = []
    recorded: list[Any] = []
    enter = governance_journal.journalled_by

    def journalled_by(path: str) -> Any:
        entered.append(path)
        return enter(path)

    async def record(changes: Any, **_: Any) -> list[str]:
        recorded.append(changes)
        return []

    seen = _cache_drop(monkeypatch)
    monkeypatch.setattr(governance_journal, "journalled_by", journalled_by)
    monkeypatch.setattr(governance_journal, "record", record)
    await speaker_saga.drop_answer_caches("org-a", ["team"])
    path = (frozenset({governance_journal.ALL}), True)
    assert seen == {
        "llm_response_cache": path,
        "ask_precedents": path,
        "code_answers": path,
        "bump": (frozenset(), False),
    }
    assert entered == ["erasure.request"]
    assert recorded == []


async def test_the_answer_cache_drops_delete_is_inside_its_removal_path(
    monkeypatch: pytest.MonkeyPatch, census_guard: Any
) -> None:
    """Fails when the delete from `loom.llm_response_cache`, a content table of the
    census, is sent outside a removal path that holds it: the strict guard refuses it."""
    from server.core import governance_journal

    class Sent:
        async def execute(self, sql: str, **kw: Any) -> None:
            return None

    client = Sent()
    census_guard(client)

    async def delete() -> None:
        await client.execute("DELETE FROM loom.llm_response_cache WHERE org = {org:String}")

    seen = _cache_drop(monkeypatch, first=delete)
    await speaker_saga.drop_answer_caches("org-a", ["team"])
    assert "code_answers" in seen
    assert governance_journal.bypasses() == []
