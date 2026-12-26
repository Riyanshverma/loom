"""The speaker release runner: once a legal hold is released, `erase_released` erases what
the hold kept, by the entry's person and choices, and answers `ReleaseLeft` for what it
could not finish, so those wait rows stay waiting.

A defect these fail on: a runner hold_waits does not find, a document still held or
conflicted twice reported done, a narrowed label or a kept title erased, a decision
outside the entry's reach purged, a document rewritten or reported done before its
quoting decisions are confirmed purged, a key an unconfirmed purge left that no later
pass purges (its head is gone, so no read finds it again), also once a namespace erasure
removed the entry, a deleted document whose removal a hold deferred purged, a silent
attendee left on a document reported done, a held deleted document's rows left below a
deleted head written since, a document written as the removal ran reported done before
a try judged it, a held deleted head that names the person in its title alone kept, and
a document deleted as its rewrite ran reported done with its deleted head kept.
"""

from __future__ import annotations

import dataclasses
import inspect
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import pytest

from server.core import governance_journal
from server.erasure.app import hold_waits, speaker_entries, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import speaker_items
from server.erasure.store.speaker_items import key_text
from server.knowledge.app import legal_holds, removal_requests, speaker_documents
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.speaker_documents import Rewritten
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.speaker_text import PLACEHOLDER
from server.knowledge.store.document_purge import PurgeResult
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import BEN, DEMO, NS, ORG, SHIP, World

PLANNING = "zoom://acme/meetings/planning"
STANDUP = "zoom://acme/meetings/standup"
ENTRY = speaker_entries.entry_id_of(sw.ERASURE_ID, NS)
# The hold read by address itself, kept before the world stands it in.
_HELD_DOCUMENTS = legal_holds.held_documents


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World().install(monkeypatch)


def _entry(monkeypatch: pytest.MonkeyPatch, entry: sm.SuppressionEntry | None) -> None:
    async def read(org: str, ns: str, entry_id: str) -> sm.SuppressionEntry | None:
        assert entry_id == ENTRY
        return entry

    monkeypatch.setattr(speaker_entries, "entry", read)


def _scope(**req: Any) -> str:
    reach = req.pop("reach", "scope")
    return sw.stored(sw.request(**req), reach=reach)


async def _release(world: World, *uris: str) -> list[str]:
    """The addresses the runner leaves waiting."""
    rows = world.rows(uris, ENTRY)
    try:
        await speaker_saga.erase_released(ORG, NS, list(uris), erasure_id=sw.ERASURE_ID, rows=rows)
    except hold_waits.ReleaseLeft as e:
        return sorted(e.left)
    return []


def test_the_runner_is_registered_and_hold_waits_does_not_import_the_saga() -> None:
    runner = hold_waits.RELEASE_RUNNERS["speaker"]
    assert runner.run is speaker_saga.erase_released
    assert runner.finished is removal_requests.after_waits_done
    assert "server.erasure.app.speaker_saga" in hold_waits.RUNNER_MODULES
    imports = re.findall(r"^\s*(?:from|import) .*$", inspect.getsource(hold_waits), re.M)
    assert not [line for line in imports if "speaker_saga" in line]


async def test_a_released_meeting_is_erased_with_its_quoting_decisions_and_versions(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.stored_keys.add(d.key)
    assert await _release(world, PLANNING) == []
    head = world.head(PLANNING)
    assert SHIP not in head.text and DEMO in head.text and PLACEHOLDER in head.text
    assert world.purged_keys == [[d.key]]
    assert world.below[(NS, PLANNING)] == 0
    assert world.calls.index("purge_decisions") < world.calls.index(f"rewrite:{PLANNING}")


# Fails when the release judges a held document's decisions by its head alone and then
# purges the versions below it: a decision mined from a version below, quoting the person
# there under another label tied to their email, would stay with no map left to tell.
# One quoting another speaker there stays, and so does one quoting a namesake by a name
# alone, which the entry cannot tell the preview showed.
async def test_a_released_document_has_the_decisions_below_its_head_purged_first(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope(names=["Ana"])))
    earlier = "Friday works if the review lands before then"
    world.below_head(
        sw.timed(
            PLANNING,
            [("Ben Ode", DEMO, 0), ("A. Ruiz", earlier, 1_000), ("Ana", DEMO, 5_000)],
            (Participant("A. Ruiz", sw.EMAIL, ""), BEN),
            revision=1,
        )
    )
    world.add(sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)]))
    hers, his, namesakes = (sw.decision(k, PLANNING) for k in ("k1", "k2", "k3"))
    world.mined[(NS, PLANNING)] = [(hers, 1, 2), (his, 1, 1), (namesakes, 1, 3)]
    world.stored_keys |= {hers.key, his.key, namesakes.key}
    assert await _release(world, PLANNING) == []
    assert world.purged_keys == [[hers.key]]
    assert world.calls.index("purge_decisions") < world.calls.index(f"purge_below:{PLANNING}")


# Fails when the release purges every row of a held document the saga recorded `erased`
# with no head left before it judges the decisions mined from those rows: no head is
# loaded, so only the keys the wait row names went, and the decision quoting the person
# in the version its edge cites stayed with no map left to tell it. The key is noted on
# the row first, and while it is unconfirmed the address waits with its rows.
@pytest.mark.parametrize("confirmed", [True, False])
async def test_a_released_headless_document_has_its_decisions_purged_first(
    world: World, monkeypatch: pytest.MonkeyPatch, confirmed: bool
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.below_head(sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)]))
    erased = speaker_items.dumps({"rev": 0, "deleted": False})
    world.item_store[(sw.ERASURE_ID, "erased", NS, PLANNING)] = erased
    hers, his = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 2, 1), (his, 2, 2)]
    world.stored_keys |= {hers.key, his.key}
    if not confirmed:
        world.unconfirmed.add(hers.key)
    left = await _release(world, PLANNING)
    assert world.purged_keys == [[hers.key]]
    assert world.wait_rows[PLANNING]["decision_keys"] == [key_text(hers.key)]
    if confirmed:
        assert left == []
        purge = world.calls.index(f"purge_headless:{PLANNING}")
        assert world.calls.index("purge_decisions") < purge
        assert (NS, PLANNING) not in world.versions
    else:
        assert left == [PLANNING]
        assert f"purge_headless:{PLANNING}" not in world.calls
        assert (NS, PLANNING) in world.versions


async def test_a_decision_only_an_earlier_version_quotes_stays_at_the_release(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release judges a decision on the released document alone and changes no
    decision it keeps: one whose current version does not quote the person there is never
    purged for an earlier version's quote."""
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    d = dataclasses.replace(sw.decision("k1", PLANNING), quoting=False, quoted=frozenset({"r1"}))
    world.quoting[PLANNING] = [d]
    world.stored_keys.add(d.key)
    assert await _release(world, PLANNING) == []
    assert world.purged_keys == []


async def test_a_removed_entry_erases_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, None)
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]))
    assert await _release(world, PLANNING) == []
    assert world.rewritten == [] and world.calls == []


async def test_a_missing_entry_still_purges_the_keys_its_rows_name_in_other_namespaces(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace erasure removes the entry with its namespace's rows, not a quoting
    decision of the entry's org-wide reach that an earlier purge left unconfirmed."""
    _entry(monkeypatch, None)
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]))
    key = sw.decision("k1", PLANNING, ns="repo").key
    world.stored_keys.add(key)
    world.unconfirmed.add(key)
    world.rows([PLANNING, STANDUP], ENTRY)[0]["decision_keys"] = [key_text(key)]
    assert await _release(world, PLANNING, STANDUP) == [PLANNING]
    world.unconfirmed.clear()
    assert await _release(world, PLANNING, STANDUP) == []
    assert world.purged_keys == [[key], [key]]
    assert world.rewritten == [] and not world.stored_keys


async def test_a_document_still_held_waits(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]))
    world.holds[(NS, PLANNING)] = (8,)
    assert await _release(world, PLANNING) == [PLANNING]
    assert world.rewritten == []


async def test_a_narrowed_label_and_a_kept_title_stay(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = _scope(
        names=["Ana Ruiz", "Ana R."], retitle_later=True, titles={NS: {PLANNING: "keep"}}
    )
    selected = {address_sha256(PLANNING): frozenset({person_hash(ORG, "name", "Ana Ruiz")})}
    _entry(monkeypatch, sw.entry_of(scope, selected=selected))
    other = "The budget goes to the board next week for approval"
    world.add(
        sw.meeting(
            PLANNING,
            [("Ana Ruiz", SHIP), ("Ana R.", other), ("Ben Ode", DEMO)],
            title="1:1 Ana Ruiz",
        )
    )
    assert await _release(world, PLANNING) == []
    head = world.head(PLANNING)
    assert SHIP not in head.text
    assert f"Ana R.: {other}" in head.text
    assert head.row.title == "1:1 Ana Ruiz"


async def test_a_decision_outside_the_entrys_reach_is_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]))
    here, there = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING, ns="repo")
    world.quoting[PLANNING] = [here, there]
    assert await _release(world, PLANNING) == []
    assert world.purged_keys == [[here.key]]


async def test_decisions_left_unconfirmed_are_purged_again_by_key_before_the_text_goes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first purge deletes the decision's head, so the next pass cannot find it
    again: the key it wrote on the wait row before that purge is purged again, and only
    then is the text rewritten and the row done."""
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]))
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.stored_keys.add(d.key)
    world.unconfirmed.add(d.key)
    assert await _release(world, PLANNING) == [PLANNING]
    assert world.rewritten == []
    assert world.wait_rows[PLANNING]["decision_keys"] == [key_text(d.key)]
    assert world.calls.index("wait_row") < world.calls.index("purge_decisions")
    assert await _release(world, PLANNING) == [PLANNING]
    world.unconfirmed.clear()
    assert await _release(world, PLANNING) == []
    assert world.purged_keys == [[d.key], [d.key], [d.key]]
    assert world.rewritten == [PLANNING]
    assert not world.stored_keys
    assert len(world.wait_writes) == 1  # a key already on the row is not written again


async def test_a_document_purged_whole_since_still_has_its_recorded_decisions_purged(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    key = sw.decision("k1", PLANNING).key
    world.stored_keys.add(key)
    world.unconfirmed.add(key)
    world.rows([PLANNING], ENTRY)[0]["decision_keys"] = [key_text(key)]
    assert await _release(world, PLANNING) == [PLANNING]
    world.unconfirmed.clear()
    assert await _release(world, PLANNING) == []
    assert world.purged_keys == [[key], [key]]


async def test_a_second_conflict_leaves_that_document_and_erases_the_other(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(
        sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]),
        sw.meeting(STANDUP, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]),
    )
    world.conflicts[PLANNING] = 2
    assert await _release(world, PLANNING, STANDUP) == [PLANNING]
    assert world.rewritten == [STANDUP]


def _written_as_the_rewrite_runs(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    read: Any,
    written: Any,
    hold: tuple[int, ...] = (),
) -> None:
    """The first rewrite of `read` answers a conflict: its source writes `written` at the
    address as that rewrite runs, and with `hold` a hold of those numbers is placed on the
    address then."""
    rewrite = speaker_documents.rewrite_document

    async def written_since(org: str, ns: str, d: Any, *args: Any, **kw: Any) -> Rewritten:
        if d == read:
            world.below_head(world.live.pop((NS, PLANNING)))
            world.add(written)
            if hold:
                world.holds[(NS, PLANNING)] = hold
            return Rewritten(False, True, d.row.revision, 0, 0, False)
        return await rewrite(org, ns, d, *args, **kw)

    monkeypatch.setattr(speaker_documents, "rewrite_document", written_since)


async def test_a_head_written_as_the_rewrite_ran_that_a_hold_covers_waits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second try reads the holds after it loads the head written since: one under a
    held source is left waiting, unwritten, with every row below it kept."""
    _entry(monkeypatch, sw.entry_of(_scope()))
    first = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    world.add(first, sw.meeting(STANDUP, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    loads_at_each_read: list[int] = []
    handed_a_set: list[bool] = []

    async def held_documents(
        org: str, ns: str, uris: Sequence[str], **kw: Any
    ) -> dict[str, tuple[int, ...]]:
        assert org == ORG
        if PLANNING in uris:
            loads_at_each_read.append(world.loads.count(("current", PLANNING)))
            handed_a_set.append(kw.get("held") is not None)
        heads = {u: world.live.get((ns, u)) for u in uris}
        return {u: (7,) for u, d in heads.items() if d is not None and "plans" in d.source_names}

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    written = sw.meeting(
        PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], revision=3, source="plans"
    )
    _written_as_the_rewrite_runs(world, monkeypatch, first, written)
    assert await _release(world, PLANNING, STANDUP) == [PLANNING]
    assert world.rewritten == [STANDUP]
    assert SHIP in world.head(PLANNING).text
    assert world.below[(NS, PLANNING)] == 1
    assert not [c for c in world.calls if c.startswith("purge_below:") and PLANNING in c]
    # Each hold read follows the load of the head it covers.
    assert loads_at_each_read == [1, 2]
    # The page's read is handed the held set it read; the second try reads its own.
    assert handed_a_set == [True, False]


async def test_a_head_written_as_the_rewrite_ran_under_a_hold_placed_since_waits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second try asks for the holds as they are once it has loaded the head: a hold
    placed on the document after the page's read is in the answer, and the document is
    left waiting, unwritten, with the row below its head kept."""
    _entry(monkeypatch, sw.entry_of(_scope()))
    first = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    world.add(first)
    # The hold read by address itself: a held set handed to it holds only what that set read.
    monkeypatch.setattr(legal_holds, "held_documents", _HELD_DOCUMENTS)
    written = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], revision=3)
    _written_as_the_rewrite_runs(world, monkeypatch, first, written, hold=(7,))
    assert await _release(world, PLANNING) == [PLANNING]
    assert world.rewritten == []
    assert SHIP in world.head(PLANNING).text
    assert world.below[(NS, PLANNING)] == 1
    assert not [c for c in world.calls if c.startswith("purge_below:") and PLANNING in c]


async def test_a_head_written_as_the_rewrite_ran_with_nothing_to_change_that_a_hold_covers_waits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second try reads the holds before it judges the head written since: one under a
    held source that holds nothing of the person is left waiting, with the row below it kept."""
    _entry(monkeypatch, sw.entry_of(_scope()))
    first = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    world.add(first)
    written = sw.meeting(PLANNING, [("Ben Ode", DEMO)], (BEN,), revision=3, source="plans")
    _written_as_the_rewrite_runs(world, monkeypatch, first, written)

    async def held_documents(
        org: str, ns: str, uris: Sequence[str], **kw: Any
    ) -> dict[str, tuple[int, ...]]:
        assert org == ORG
        heads = {u: world.live.get((ns, u)) for u in uris}
        return {u: (7,) for u, d in heads.items() if d is not None and "plans" in d.source_names}

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    assert await _release(world, PLANNING) == [PLANNING]
    assert world.head(PLANNING) == written
    assert world.below[(NS, PLANNING)] == 1
    assert not [c for c in world.calls if c.startswith("purge_below:") and PLANNING in c]


async def test_holds_that_cannot_be_read_at_the_second_try_leave_the_page_unfinished(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    first = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    world.add(first)
    written = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], revision=3)
    _written_as_the_rewrite_runs(world, monkeypatch, first, written)

    async def held_documents(
        org: str, ns: str, uris: Sequence[str], **kw: Any
    ) -> dict[str, tuple[int, ...]]:
        assert org == ORG
        if world.loads.count(("current", PLANNING)) > 1:  # the second try's read
            raise HoldsUnreadable("ConnectionError")
        return {}

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    with pytest.raises(HoldsUnreadable):
        await _release(world, PLANNING)
    assert world.rewritten == []
    assert not [c for c in world.calls if c.startswith("purge_below:")]


async def test_a_head_that_moved_once_is_rewritten_by_the_second_try_and_not_left(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One conflict and no hold: the second try rewrites the head it loads again, and the
    call purges below it."""
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    world.conflicts[PLANNING] = 1
    assert await _release(world, PLANNING) == []
    assert world.calls.count(f"rewrite:{PLANNING}") == 2
    assert world.rewritten == [PLANNING]
    assert SHIP not in world.head(PLANNING).text
    assert world.below[(NS, PLANNING)] == 0


async def test_a_silent_attendee_is_taken_off_and_the_row_is_done(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    silent = sw.meeting(STANDUP, [("Ben Ode", DEMO)])
    world.add(silent)
    assert await _release(world, STANDUP) == []
    head = world.head(STANDUP)
    assert head.text == silent.text
    assert head.turn_map.participants == (BEN,)


async def test_a_deleted_document_is_removed_for_good_unless_a_hold_defers_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(
        sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]),
        sw.meeting(STANDUP, [("Ana Ruiz", SHIP)]),
        deleted=True,
    )
    world.deferred.add(STANDUP)
    assert await _release(world, PLANNING, STANDUP) == [STANDUP]
    assert (NS, PLANNING) not in world.gone
    assert (NS, STANDUP) in world.gone
    assert [c for c in world.calls if c.startswith("purge_deleted")] == [
        "purge_deleted:" + PLANNING
    ]


# Fails when the release leaves a held deleted document's rows below a deleted head
# written at its address since that does not name the person: during the hold, or between
# the release's read and its removal, which the removal leaves (`moved`) waiting for the
# next try to judge. Below any deleted head but one that holds the person, or the one an
# `erased` record names, the rows go and the head stays.
@pytest.mark.parametrize("written", ["during the hold", "at the removal"])
async def test_a_held_deleted_document_below_a_deleted_head_written_since_is_purged(
    world: World, monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]), deleted=True)
    again = sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=5)
    if written == "during the hold":
        world.below_head(world.gone.pop((NS, PLANNING)))
        world.add(again, deleted=True)
    else:
        sw.written_at_removal(world, monkeypatch, again, deleted=True)
        # The document written as the removal ran was never judged: it waits one try.
        assert await _release(world, PLANNING) == [PLANNING]
        assert world.gone[(NS, PLANNING)] == again and (NS, PLANNING) in world.versions
    assert await _release(world, PLANNING) == []
    assert world.gone[(NS, PLANNING)] == again and (NS, PLANNING) not in world.privacy
    assert (NS, PLANNING) not in world.versions and world.below[(NS, PLANNING)] == 0


# Fails when the release finishes a held document deleted between its load and its
# rewrite: the rewrite's second try found no live head and answered as though nothing
# were left to do, so the rows below were purged and the deleted head kept the person's
# turns, restorable. The next try judges the deleted head and removes it for good.
async def test_a_held_document_deleted_as_the_release_rewrites_it_is_removed_at_the_next_try(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    said = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    world.add(said)

    async def deleted_meanwhile(org: str, ns: str, d: Any, *args: Any, **kw: Any) -> Rewritten:
        world.add(world.live.pop((NS, PLANNING)), deleted=True)
        return Rewritten(False, True, d.row.revision, 0, 0, False)

    monkeypatch.setattr(speaker_documents, "rewrite_document", deleted_meanwhile)
    assert await _release(world, PLANNING) == [PLANNING]
    assert world.gone[(NS, PLANNING)] == said and (NS, PLANNING) not in world.privacy
    assert await _release(world, PLANNING) == []
    assert world.privacy[(NS, PLANNING)] == said.row.doc_id and (NS, PLANNING) not in world.gone


# Fails when the release finishes a held document purged whole as its rewrite ran: the
# rewrite's second try found no head and answered as though nothing were left to do. The
# next try reads the address with no head, and every row of the document the saga
# recorded `erased` that is still stored goes.
async def test_a_held_document_purged_as_the_release_rewrites_it_goes_headless_at_the_next_try(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    erased = speaker_items.dumps({"rev": 1, "deleted": False})
    world.item_store[(sw.ERASURE_ID, "erased", NS, PLANNING)] = erased

    async def purged_meanwhile(org: str, ns: str, d: Any, *args: Any, **kw: Any) -> Rewritten:
        del world.live[(NS, PLANNING)]
        world.below[(NS, PLANNING)] = 1  # a copy the source's purge left
        return Rewritten(False, True, d.row.revision, 0, 0, False)

    monkeypatch.setattr(speaker_documents, "rewrite_document", purged_meanwhile)
    assert await _release(world, PLANNING) == [PLANNING]
    assert f"purge_headless:{PLANNING}" not in world.calls
    assert await _release(world, PLANNING) == []
    assert f"purge_headless:{PLANNING}" in world.calls and world.below[(NS, PLANNING)] == 0


# Fails when the release keeps a held deleted document whose head names the person in its
# title alone: `speaker.rewrite` removes such a head for good, since its plan writes a
# neutral title and a new live revision would undelete it, so the release removes it too.
async def test_a_held_deleted_document_titled_by_the_person_is_removed_for_good(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope(names=["Ana Ruiz"], retitle_later=True)))
    titled = sw.meeting(PLANNING, [("Ben Ode", DEMO)], (BEN,), title="1:1 Ana Ruiz")
    world.add(titled, deleted=True)
    assert await _release(world, PLANNING) == []
    assert world.privacy[(NS, PLANNING)] == titled.row.doc_id
    assert f"purge_deleted:{PLANNING}" in world.calls and (NS, PLANNING) not in world.gone


def _guarded(
    purge: Callable[..., Awaitable[PurgeResult]],
) -> Callable[..., Awaitable[PurgeResult]]:
    """`purge`, handing the guard a delete from a content table first, as a purge sends."""

    async def send(*args: Any, **kw: Any) -> PurgeResult:
        governance_journal.observe_statement("DELETE FROM loom.chunks WHERE org = {org:String}")
        return await purge(*args, **kw)

    return send


async def test_the_leg_runs_the_release_purges_inside_the_erasures_journal_path(
    world: World, monkeypatch: pytest.MonkeyPatch, census_guard: Callable[[Any], None]
) -> None:
    """Run as the release leg runs it (`hold_waits._attempt`), the runner purges inside
    the erasure's journal path: the strict guard lets the purge below a rewritten head and
    the whole purge of a deleted document through, and neither row waits."""
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    world.add(sw.meeting(STANDUP, [("Ana Ruiz", SHIP)]), deleted=True)
    for name in ("purge_older_versions", "purge_deleted"):
        monkeypatch.setattr(speaker_documents, name, _guarded(getattr(speaker_documents, name)))
    runner, rows = hold_waits.RELEASE_RUNNERS["speaker"], world.rows([PLANNING, STANDUP], ENTRY)
    assert await hold_waits._attempt(ORG, NS, runner, sw.ERASURE_ID, rows) == (set(), False)
    assert {f"purge_below:{PLANNING}", f"purge_deleted:{STANDUP}"} <= set(world.calls)


async def test_document_residue_flags_a_returned_turn_and_a_row_below_the_head(
    world: World,
) -> None:
    se = sw.entry_of(_scope())
    nameless = sw.Participant("Ana Ruiz", "", "")
    back = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)], participants=(nameless,))
    clean = sw.meeting(STANDUP, [("Ben Ode", DEMO)], participants=(BEN,))
    world.add(back, clean)
    removed = {PLANNING: frozenset(sm.removed_turn_keys(back.turn_map, back.text, (1,)))}
    residue = speaker_saga.document_residue
    assert await residue(ORG, NS, se, [PLANNING, STANDUP], removed, mirror=False) == {PLANNING}
    world.below[(NS, STANDUP)] = 1
    assert await residue(ORG, NS, se, [STANDUP], {}, mirror=False) == {STANDUP}


# Fails when the release finishes a held document whose head ClickHouse does not hold at
# its version: neither load answers a row of it, so it is judged purged whole, the keys
# its row names and every row of the `erased` document are purged and its row is done,
# while that head holds the person's turns. Its row waits and nothing of it is purged.
async def test_a_released_document_whose_head_clickhouse_does_not_hold_waits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry(monkeypatch, sw.entry_of(_scope()))
    world.add(sw.meeting(STANDUP, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    world.below_head(sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)]))
    erased = speaker_items.dumps({"rev": 0, "deleted": False})
    world.item_store[(sw.ERASURE_ID, "erased", NS, PLANNING)] = erased
    key = sw.decision("k1", PLANNING).key
    world.stored_keys.add(key)
    rows = world.rows([PLANNING, STANDUP], ENTRY)
    rows[0]["decision_keys"] = [key_text(key)]
    asked: list[tuple[str, list[str]]] = []

    async def unpublished(org: str, ns: str, uris: Sequence[str]) -> list[str]:
        asked.append((ns, list(uris)))
        return [PLANNING]

    monkeypatch.setattr(speaker_documents, "unpublished_heads", unpublished)
    run = await hold_waits._run_groups(ORG, NS, {("speaker", sw.ERASURE_ID): rows}, None)
    assert world.purged_keys == [] and key in world.stored_keys
    assert f"purge_headless:{PLANNING}" not in world.calls
    assert (NS, PLANNING) in world.versions and world.below[(NS, PLANNING)] == 1
    assert run.left and dict(run.finished) == {"speaker": [rows[1]]}
    assert world.rewritten == [STANDUP]
    assert asked == [(NS, [PLANNING, STANDUP])]
