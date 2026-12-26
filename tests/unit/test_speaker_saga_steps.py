"""The speaker saga's steps over a world in memory (`speaker_world`): each step records
what it is about to change before the write, a legal hold wins, decisions go before the
rewrite that loses the text they are matched on, a purge left unconfirmed keeps its step
open, and the census finds what a step left.

A defect these fail on: a rewrite of a held document, a decision outside the erasure's
reach purged, an unconfirmed decision purge taken as done, a name-only document found
after the preview rewritten, a deferred removal given an invented hold, a wait row
missing for a silent attendee, versions purged under a hold placed since, a census
that reports 0 while a turn, a decision or a row below a head remains, and one that
never clears after a rewrite stopped between its conflict and its second record.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import keyed_hash
from server.core.datetimes import naive_utc_now
from server.core.errors import PreconditionFailedError
from server.core.listed_names import quoted_name
from server.erasure.api.erasure import ErasureStatusOutput
from server.erasure.app import handlers, hold_waits, saga_steps, speaker_entries, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.receipts import HELD_OUTSIDE
from server.erasure.domain.scope_sentences import SCOPE_SENTENCES, UNATTRIBUTED_CLAUSE
from server.erasure.domain.scopes import in_reach, read_speaker_scope
from server.erasure.store import census, speaker_items
from server.knowledge.app import document_state, legal_holds, speaker_documents, suppression
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.speaker_documents import Rewritten
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.speaker_text import PLACEHOLDER
from server.knowledge.store.speaker_matches import Pending
from server.memory.app import speaker_decisions
from server.memory.domain.decision_verdicts import Judged
from server.memory.domain.lineage import MemoryKey
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import BEN, DEMO, NS, SHIP, World

PERSON_KEYS = ("pk-ana",)
PLANNING = "zoom://acme/meetings/planning"
INTERVIEW = "zoom://acme/meetings/interview"
STANDUP = "zoom://acme/meetings/standup"
# The hold read by address itself, kept before the world stands it in.
_HELD_DOCUMENTS = legal_holds.held_documents


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World().install(monkeypatch)


def _planning(**kw: Any) -> Any:
    return sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], **kw)


def _selected(*uris: str, labels: tuple[str, ...] = ("Ana Ruiz",)) -> dict[str, Any]:
    return {NS: {u: list(labels) for u in uris}}


def _run(world: World, **req: Any) -> speaker_saga.SpeakerRun:
    reach = req.pop("reach", "scope")
    keys = req.pop("person_keys", ())
    return sw.run_of(sw.stored(sw.request(**req), reach=reach, person_keys=keys))


async def _all_steps(run: speaker_saga.SpeakerRun) -> None:
    for _name, step in speaker_saga.SPEAKER_STEPS:
        await step(run)


def test_the_steps_run_suppress_decisions_derived_added_entities_rewrite_code_rows_receipts_then_purge() -> (
    None
):
    assert [n for n, _ in speaker_saga.SPEAKER_STEPS] == [
        "speaker.suppress",
        "speaker.decisions",
        "speaker.derived",
        "speaker.added",
        "speaker.entities",
        "speaker.rewrite",
        "speaker.code_rows",
        "speaker.receipts",
        "speaker.purge_versions",
    ]
    assert speaker_saga.SPEAKER_STEP_NAMES == tuple(n for n, _ in speaker_saga.SPEAKER_STEPS)


# ---- speaker.entities ----


@pytest.mark.parametrize(("reach", "bound"), [("scope", [NS, "sales"]), ("org", None)])
async def test_the_entities_step_keys_the_stored_emails_in_the_confirmations_reach(
    world: World, reach: str, bound: list[str] | None
) -> None:
    """The stored scope holds each email as its person hash, the value a record's person
    key is drawn from: the step keys those, and erases in every namespace of the org only
    under an org-wide confirmation."""
    world.entity_rows = {"loom.entity_records": 2, "loom.item_links": 3}
    run = _run(
        world, emails=[" Ana@Acme.com", "dee@example.com"], namespaces=[NS, "sales"], reach=reach
    )
    assert await speaker_saga.step_entities(run) == 5
    stored = sorted(person_hash(sw.ORG, "email", e) for e in ("ana@acme.com", "dee@example.com"))
    assert world.entity_scopes == [(keyed_hash.contact_keys(stored), bound)]
    assert await speaker_saga.speaker_residue(run) == {}


async def test_the_entities_step_reaches_the_mirrors_a_namespace_admin_s_request_includes(
    world: World,
) -> None:
    """Fails when a namespace admin's erasure leaves the person's mention links, and its
    census leaves them uncounted, in a mirror whose copies its decisions and rewrite steps
    reach."""
    world.entity_rows = {"loom.item_links": 1}
    run = _run(world, mirrors={MIRROR: "include", OTHER_MIRROR: "leave"})
    assert await speaker_saga.step_entities(run) == 1
    assert await speaker_saga.speaker_residue(run) == {}
    assert [bound for _keys, bound in world.entity_scopes] == [[NS, MIRROR], [NS, MIRROR]]


async def test_the_entities_step_of_a_scope_with_no_email_reads_nothing(world: World) -> None:
    world.entity_rows = {"loom.entity_records": 1}
    run = _run(world, emails=[], slack_ids=[SLACK_ID])
    assert await speaker_saga.step_entities(run) == 0
    assert "loom.entity_records" not in await speaker_saga.speaker_residue(run)
    assert world.entity_scopes == [] and "entities" not in world.calls


async def test_an_unloaded_entity_key_fails_the_entities_step_and_its_census(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the entity hash key no person key can be matched: the step and the census
    fail, so the saga runs them again, and neither erases nor counts anything."""
    from server.memory.app import entity_key

    async def unloaded() -> None:
        raise keyed_hash.EntityKeyUnavailable("not loaded")

    monkeypatch.setattr(entity_key, "ensure", unloaded)
    world.entity_rows = {"loom.entity_records": 1}
    run = _run(world)
    with pytest.raises(keyed_hash.EntityKeyUnavailable):
        await speaker_saga.step_entities(run)
    with pytest.raises(keyed_hash.EntityKeyUnavailable):
        await speaker_saga.speaker_residue(run)
    assert world.entity_scopes == [] and "entities" not in world.calls
    assert world.entity_rows == {"loom.entity_records": 1}


async def test_an_entity_row_left_reopens_the_entities_step(world: World) -> None:
    run = _run(world)
    world.entity_rows = {"loom.address_alias_owners": 1, "loom.entity_pairs": 2}
    residue = await speaker_saga.speaker_residue(run)
    assert residue == {"loom.address_alias_owners": 1, "loom.entity_pairs": 2}
    assert census.steps_to_reopen(residue, "speaker") == {"speaker.entities"}


# ---- speaker.receipts ----

SLACK_ID = "U0ACME42"


async def test_receipts_bind_the_scope_and_every_mirror_it_had(world: World) -> None:
    world.mirrors = {"m-7f3a": "eng", "m-01bc": "eng"}
    world.receipt_values = [f"unmapped:{SLACK_ID}", "unmapped:U0OTHER"]
    world.receipt_rows = {"loom.read_receipts_private": 2, "loom.agent_events": 1}
    run = _run(world, slack_ids=[SLACK_ID], namespaces=[NS, "sales"])
    assert await speaker_saga.step_receipts(run) == 3
    # Deleted mirrors too: the registry is read with live_only False.
    assert world.calls[0] == f"mirrors:{NS},sales:False"
    assert world.receipt_scopes == [
        ([NS, "sales", "m-7f3a", "m-01bc"], [f"unmapped:{SLACK_ID}".lower()])
    ]
    assert world.calls[-2:] == ["receipts", "events"]


async def test_an_address_of_a_loom_principal_is_dropped_and_another_kept(world: World) -> None:
    world.receipt_values = [sw.EMAIL, "user:Ana@Acme.com", "ben@acme.com", "user:dee@example.com"]
    run = _run(world, emails=[sw.EMAIL, "dee@example.com"])
    world.principals = {"dee@example.com"}
    await speaker_saga.step_receipts(run)
    # One check per distinct address the rows hold, every one before any statement.
    held = [c for c in world.calls if c.startswith("held:")]
    assert sorted(held) == ["held:ana@acme.com", "held:dee@example.com"]
    assert world.calls.index("receipts") > max(world.calls.index(c) for c in held)
    assert world.receipt_scopes[-1][1] == ["ana@acme.com"]


async def test_the_census_reuses_the_steps_principal_checks(world: World) -> None:
    """Each check may read the org's whole ledger: a run checks an address once, and the
    census checks only an address the rows have named since the step."""
    world.receipt_values = [sw.EMAIL]
    run = _run(world, emails=[sw.EMAIL, "dee@example.com"])
    await speaker_saga.step_receipts(run)
    world.receipt_values = [sw.EMAIL, "user:dee@example.com"]
    await speaker_saga.speaker_residue(run)
    held = [c for c in world.calls if c.startswith("held:")]
    assert held == ["held:ana@acme.com", "held:dee@example.com"]


async def test_an_unreadable_principal_check_sends_no_statement(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(org: str, email: str, **kw: Any) -> bool:
        raise RuntimeError("directory unreadable")

    monkeypatch.setattr(speaker_saga.aliases, "held_by_loom_principal", unreadable)
    world.receipt_values = [sw.EMAIL]
    world.receipt_rows = {"loom.read_receipts": 1}
    run = _run(world)
    with pytest.raises(RuntimeError):
        await speaker_saga.step_receipts(run)
    assert "receipts" not in world.calls and "events" not in world.calls
    assert world.receipt_rows == {"loom.read_receipts": 1}


@pytest.mark.parametrize(
    ("values", "principals"),
    [
        ([], set()),  # the rows name nobody of the person's
        (["ben@acme.com", "unmapped:U0OTHER"], set()),  # only other people
        ([sw.EMAIL], {sw.EMAIL}),  # only a Loom principal's address
    ],
)
async def test_no_spelling_sends_no_statement(
    world: World, values: list[str], principals: set[str]
) -> None:
    world.receipt_values = values
    world.principals = principals
    world.receipt_rows = {"loom.read_receipts": 1}
    run = _run(world, names=["Ana Ruiz"])
    assert await speaker_saga.step_receipts(run) == 0
    assert "receipts" not in world.calls and "events" not in world.calls


async def test_the_census_counts_receipts_and_ledger_rows_and_reopens_their_step(
    world: World,
) -> None:
    world.receipt_values = [f"unmapped:{SLACK_ID}"]
    world.receipt_rows = {
        "loom.read_receipts": 1,
        "loom.read_receipts_private": 2,
        "loom.agent_events_private": 3,
        "loom.agent_spend_hourly": 1,
    }
    run = _run(world, slack_ids=[SLACK_ID])
    residue = await speaker_saga.speaker_residue(run)
    assert residue == {
        "loom.read_receipts": 1,
        "loom.read_receipts_private": 2,
        "events:loom.agent_events_private": 3,
        "events:loom.agent_spend_hourly": 1,
    }
    assert census.steps_to_reopen(residue, "speaker") == {"speaker.receipts"}
    await speaker_saga.step_receipts(run)
    assert await speaker_saga.speaker_residue(run) == {}


# ---- speaker.suppress ----


async def test_suppress_writes_one_entry_per_namespace_once_then_waits_for_turns(
    world: World,
) -> None:
    req = sw.request(
        namespaces=[NS, "sales"],
        selection=_selected(PLANNING),
        titles={NS: {INTERVIEW: "keep", PLANNING: "retitle"}},
    )
    run = sw.run_of(sw.stored(req, narrowed={NS: {PLANNING: ["Ana Ruiz"]}}, reach="org"))
    assert await speaker_saga.step_suppress(run) == 2
    entry = world.entries[(NS, speaker_entries.entry_id_of(sw.ERASURE_ID, NS))]
    assert entry["kept_titles"] == {address_sha256(INTERVIEW)}
    assert entry["retitled"] == {address_sha256(PLANNING)}
    assert entry["selected"] == {
        address_sha256(PLANNING): (person_hash(sw.ORG, "name", "Ana Ruiz"),)
    }
    assert entry["decision_reach"] == ("*",)
    assert entry["counts"] == {"emails": 1, "slack_user_ids": 0, "speaker_names": 0}
    assert sw.EMAIL not in json.dumps(entry, default=str)
    assert "suppressed_at" in run.detail
    assert world.calls[-1] == "wait_turns"
    # A resume writes nothing again and keeps the first time.
    first = run.detail["suppressed_at"]
    assert await speaker_saga.step_suppress(run) == 0
    assert run.detail["suppressed_at"] == first


async def test_a_namespace_at_its_cap_refuses_the_entry(world: World) -> None:
    world.active_counts[NS] = speaker_saga.settings.erasure_keep_out_max_entries
    with pytest.raises(speaker_saga.SuppressionsFull, match="10,000") as e:
        await speaker_saga.step_suppress(_run(world))
    assert str(e.value).startswith(quoted_name(NS) + " already keeps")
    assert world.entries == {}


# ---- speaker.decisions ----


async def test_quoting_decisions_in_reach_are_recorded_before_they_are_purged(
    world: World,
) -> None:
    world.add(_planning())
    here, there = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING, ns="repo")
    world.quoting[PLANNING] = [here, there]
    world.stored_keys |= {here.key, there.key}
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.step_decisions(run) == 1
    assert world.purged_keys == [[here.key]]
    assert world.calls.index("record") < world.calls.index("purge_decisions")
    assert world.decisions() == {here.key}
    assert run.counts["decisions_purged"] == 1
    # A copy in a namespace the erasure does not reach stays, and is counted.
    assert run.counts["decisions_outside_scope"] == 1
    assert there.key in world.stored_keys


async def test_an_org_admins_erasure_reaches_every_namespace(world: World) -> None:
    world.add(_planning())
    there = sw.decision("k2", PLANNING, ns="repo")
    world.quoting[PLANNING] = [there]
    run = _run(world, selection=_selected(PLANNING), reach="org")
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[there.key]]
    assert run.counts["decisions_outside_scope"] == 0


@pytest.mark.parametrize(("include", "purged"), [(False, []), (True, ["k3"])])
async def test_a_decision_that_only_names_the_person_goes_only_when_asked(
    world: World, include: bool, purged: list[str]
) -> None:
    world.add(_planning())
    world.quoting[PLANNING] = [sw.decision("k3", PLANNING, naming=True)]
    await speaker_saga.step_decisions(
        _run(world, selection=_selected(PLANNING), include_naming=include)
    )
    assert [k[4] for keys in world.purged_keys for k in keys] == purged


async def test_an_unconfirmed_purge_leaves_the_step_open_with_its_keys_recorded(
    world: World,
) -> None:
    world.add(_planning())
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.unconfirmed.add(d.key)
    run = _run(world, selection=_selected(PLANNING))
    with pytest.raises(speaker_saga.SpeakerPurgeIncomplete, match="1 decisions"):
        await speaker_saga.step_decisions(run)
    assert world.decisions() == {d.key}
    assert run.counts["decisions_purged"] == 0
    # The next run purges the recorded key, found again or not.
    world.unconfirmed.clear()
    world.quoting.clear()
    assert await speaker_saga.step_decisions(run) == 1
    assert world.purged_keys[-1] == [d.key]


async def test_a_replay_purges_exactly_the_recorded_keys(world: World) -> None:
    key = (NS, "extractor", "-", "-", "k9")
    run = sw.run_of(sw.stored(sw.request()), replay=True)
    await run.record([speaker_items.decision_item(key)])
    world.add(_planning())
    world.quoting[PLANNING] = [sw.decision("k1", PLANNING)]
    assert await speaker_saga.step_decisions(run) == 1
    assert world.purged_keys == [[key]]
    assert "find_decisions" not in world.calls


async def _recorded_planning(run: speaker_saga.SpeakerRun) -> None:
    """The item `speaker.rewrite` records for PLANNING before its write."""
    await run.record([("document", NS, PLANNING, speaker_items.dumps({"rev": 2}))])


async def test_a_late_edge_from_a_recorded_document_is_purged(world: World) -> None:
    late = (NS, "extractor", "-", "-", "late")
    world.late[NS] = [(late, PLANNING, 2)]
    run = _run(world)
    await _recorded_planning(run)
    await speaker_saga.step_decisions(run)
    assert world.purged_keys == [[late]]


async def test_the_late_edge_cut_is_the_edge_clock_to_its_millisecond(world: World) -> None:
    """An edge written in the same second as the step starts, but before it, is not
    a late extraction, whose key would go whatever it quotes. The cut is the store's
    clock, which stamps `changed_at`, kept to the millisecond."""
    world.edge_now = datetime(2026, 10, 2, 15, 0, 31, 897000)
    run = _run(world)
    await _recorded_planning(run)
    await speaker_saga.step_decisions(run)
    assert run.detail["decisions_started_at"] == "2026-10-02T15:00:31.897"
    assert world.late_since == [world.edge_now]
    world.edge_now = datetime(2026, 10, 2, 15, 5)
    await speaker_saga.step_decisions(run)  # a resumed step keeps its first cut
    assert world.late_since[-1] == datetime(2026, 10, 2, 15, 0, 31, 897000)


# ---- speaker.rewrite ----


async def test_a_selected_document_is_recorded_then_rewritten_without_the_persons_turns(
    world: World,
) -> None:
    world.add(_planning())
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.step_rewrite(run) == 1
    head = world.head(PLANNING)
    assert SHIP not in head.text and DEMO in head.text and PLACEHOLDER in head.text
    assert [p.email for p in head.turn_map.participants] == [BEN.email]
    item = world.recorded("document", NS)[PLANNING]
    assert (item["rev"], item["turns"], item["participants"], item["new"]) == (2, 1, 1, False)
    assert len(item["removed"]) == 1 and len(item["removed"][0]) == sm.REMOVED_KEY_CHARS
    assert world.calls.index("record") < world.calls.index(f"rewrite:{PLANNING}")
    # A rerun over the saga's own rewrite, the revision just above the record, keeps it.
    assert await speaker_saga.step_rewrite(run) == 0
    assert world.recorded("document", NS)[PLANNING] == item


async def test_a_late_decision_only_an_earlier_version_quotes_is_kept_and_scrubbed(
    world: World,
) -> None:
    """Mined from the document's current text since `speaker.decisions` ran, it is judged
    as that step judges it: kept, with its quoting earlier version recorded and scrubbed
    before the rewrite, never purged."""
    world.add(_planning())
    late = dataclasses.replace(
        sw.decision("late", PLANNING), quoting=False, quoted=frozenset({"r1"})
    )
    world.quoting[PLANNING] = [late]
    world.judged[late.key] = Judged("scrub_only", scrub={"r1": (2,)}, quoted=frozenset({"r1"}))
    run = _run(world, selection=_selected(PLANNING))
    await speaker_saga.step_rewrite(run)
    assert world.purged_keys == []
    assert world.recorded(speaker_items.DECISION_KEPT)[speaker_items.key_text(late.key)][
        "scrub"
    ] == {"r1": [2]}
    assert world.kept_changes[:2] == [
        ("restamp", late.key, (["r1"], [])),
        ("scrub", late.key, {"r1": [2]}),
    ]


async def test_a_late_decision_whose_kept_item_holds_its_judgement_is_not_written_again(
    world: World,
) -> None:
    """Fails when the rewrite step rewrites a kept decision whose recorded changes its
    judgement adds nothing to: `speaker.decisions` wrote them, and the census holds that
    step open while they hold anything."""
    world.add(_planning())
    late = dataclasses.replace(
        sw.decision("late", PLANNING), quoting=False, quoted=frozenset({"r1"})
    )
    world.quoting[PLANNING] = [late]
    world.judged[late.key] = Judged("scrub_only", scrub={"r1": (2,)}, quoted=frozenset({"r1"}))
    item = (sw.ERASURE_ID, speaker_items.DECISION_KEPT, NS, speaker_items.key_text(late.key))
    world.item_store[item] = speaker_items.dumps(
        {"scrub": {"r1": [2]}, "proposals": [], "clear": False}
    )
    await speaker_saga.step_rewrite(_run(world, selection=_selected(PLANNING)))
    assert world.kept_changes == [] and world.purged_keys == []


async def test_a_late_kept_decision_is_counted_and_its_caches_dropped_by_the_version_purge(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when only the rewrite step's own judgement drops a late kept decision's cached
    answers: a retry of that step after its writes (the item already holds the judgement)
    changes nothing, so the purge of versions counts every recorded kept decision, names
    its namespace among the reached and drops its namespace's answers."""
    world.add(_planning())
    late = dataclasses.replace(
        sw.decision("late", PLANNING, ns="ops"), quoting=False, quoted=frozenset({"r1"})
    )
    world.quoting[PLANNING] = [late]
    world.judged[late.key] = Judged("scrub_only", scrub={"r1": (2,)}, quoted=frozenset({"r1"}))
    item = (sw.ERASURE_ID, speaker_items.DECISION_KEPT, "ops", speaker_items.key_text(late.key))
    world.item_store[item] = speaker_items.dumps(
        {"scrub": {"r1": [2]}, "proposals": [], "clear": False}
    )
    dropped: list[set[str]] = []

    async def drop_caches(org: str, namespaces: Any) -> None:
        dropped.append(set(namespaces))

    monkeypatch.setattr(speaker_saga, "drop_answer_caches", drop_caches)
    run = _run(world, selection=_selected(PLANNING), reach="org")
    await speaker_saga.step_rewrite(run)
    assert world.kept_changes == [] and dropped == []
    await speaker_saga.step_purge_versions(run)
    assert dropped == [{NS, "ops"}]
    assert run.counts["decisions_person_removed"] == 1
    # The receipt shows the erasure to the admins of the namespace it changed.
    assert run.detail["reached"] == ["ops"]


async def test_a_late_decision_whose_current_version_quotes_goes_before_the_rewrite(
    world: World,
) -> None:
    world.add(_planning())
    late = sw.decision("late", PLANNING)
    world.quoting[PLANNING] = [late]
    world.judged[late.key] = Judged("quoting", quoted=frozenset({"r2"}))
    run = _run(world, selection=_selected(PLANNING))
    await speaker_saga.step_rewrite(run)
    assert world.purged_keys == [[late.key]]
    assert world.kept_changes == []
    assert world.calls.index("purge_decisions") < world.calls.index(f"rewrite:{PLANNING}")


def _late_purged_at_a_shared_key(world: World, monkeypatch: pytest.MonkeyPatch) -> MemoryKey:
    """A decision mined from PLANNING since `speaker.decisions` ran, judged for purge, at
    a key where another writer's record and live row hold the person's keys; each people
    clear is named in `world.calls`."""
    world.add(_planning())
    late = sw.decision("late", PLANNING)
    world.quoting[PLANNING] = [late]
    world.judged[late.key] = Judged("quoting", quoted=frozenset({"r2"}), clear=True)
    other = (NS, "planner", "-", "-", "late")
    world.people_rows = {other: {"loom.memory_records": 1, "loom.memory": 1}}
    clear = speaker_decisions.clear_people

    async def cleared(org: str, key: MemoryKey, person_keys: Any) -> int:
        world.calls.append("clear_people")
        return await clear(org, key, person_keys)

    monkeypatch.setattr(speaker_decisions, "clear_people", cleared)
    return late.key


async def test_a_late_purged_decisions_key_is_cleared_of_the_persons_keys_after_its_purge(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The purge takes the extractor's rows alone: another writer's record and live row at
    the key lose the person's keys, after the purge."""
    key = _late_purged_at_a_shared_key(world, monkeypatch)
    run = _run(world, selection=_selected(PLANNING), person_keys=PERSON_KEYS)
    await speaker_saga.step_rewrite(run)
    assert world.purged_keys == [[key]]
    keys = sorted(await run.person_keys())
    assert world.kept_changes == [("restamp", key, ([], keys)), ("clear", key, keys)]
    assert world.calls.index("purge_decisions") < world.calls.index("clear_people")
    assert world.people_rows == {(NS, "planner", "-", "-", "late"): {}}


async def test_a_late_purged_decisions_key_is_not_cleared_while_its_purge_is_unconfirmed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rewrite step clears the key of a decision whose purge it left
    unconfirmed: `speaker.decisions`, which the census reopens, purges it again and only
    then writes the recorded clear."""
    key = _late_purged_at_a_shared_key(world, monkeypatch)
    world.unconfirmed.add(key)
    run = _run(world, selection=_selected(PLANNING), person_keys=PERSON_KEYS)
    await speaker_saga.step_rewrite(run)
    assert world.purged_keys == [[key]] and world.kept_changes == []
    assert world.recorded(speaker_items.DECISION_KEPT) == {
        speaker_items.key_text(key): {"scrub": {}, "proposals": [], "clear": True}
    }
    world.unconfirmed.clear()
    world.calls.clear()
    await speaker_saga.step_decisions(run)
    assert world.purged_keys[-1] == [key]
    assert [c[0] for c in world.kept_changes] == ["restamp", "clear"]
    assert world.calls.index("purge_decisions") < world.calls.index("clear_people")


async def test_a_held_document_is_listed_and_left_with_a_wait_row(world: World) -> None:
    world.add(_planning())
    world.holds[(NS, PLANNING)] = (7,)
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.step_rewrite(run) == 0
    assert world.rewritten == []
    assert set(world.recorded("held", NS)) == {PLANNING}
    [wait] = world.waits
    assert wait["docs"] == {PLANNING: (7,)}
    assert wait["turns"] == {PLANNING: 1}
    assert wait["source_names"] == {PLANNING: "zoom"}
    assert wait["reopen_done"] is True
    assert wait["suppression_entry"] == speaker_entries.entry_id_of(sw.ERASURE_ID, NS)


def _hold_on_plans(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The hold read by address itself beside one active hold, H-7 on the source `plans`:
    ClickHouse stores no row at any address, and the head committed in Postgres at an
    address is the head the world loads there."""

    async def held_set(org: str, ns: str) -> HeldSet:
        return HeldSet({"plans": (7,)}, {})

    async def no_row(org: str, ns: str, uris: Sequence[str], **_: Any) -> dict[str, Any]:
        return {}

    async def committed(
        org: str, ns: str, uris: Sequence[str], **_: Any
    ) -> dict[str, frozenset[str]]:
        return {u: world.live[(ns, u)].source_names for u in uris if (ns, u) in world.live}

    monkeypatch.setattr(legal_holds, "held_documents", _HELD_DOCUMENTS)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds.store, "source_tags_of", no_row)
    monkeypatch.setattr(legal_holds.store, "committed_names_of", committed)


async def test_a_document_held_through_its_committed_head_is_listed_and_left(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add(_planning(source="plans"))
    _hold_on_plans(world, monkeypatch)
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.step_rewrite(run) == 0
    assert world.rewritten == []
    assert set(world.recorded("held", NS)) == {PLANNING}
    [wait] = world.waits
    assert wait["docs"] == {PLANNING: (7,)}
    assert wait["turns"] == {PLANNING: 1}
    assert wait["source_names"] == {PLANNING: "plans"}


async def test_an_email_match_found_after_the_preview_is_rewritten_and_counted(
    world: World,
) -> None:
    world.add(_planning())
    run = _run(world)
    await speaker_saga.step_rewrite(run)
    assert world.rewritten == [PLANNING]
    assert world.recorded("document", NS)[PLANNING]["new"] is True
    await speaker_saga.step_purge_versions(run)
    assert run.counts["found_after_preview"] == 1


async def test_a_name_only_match_outside_the_selection_is_counted_never_rewritten(
    world: World,
) -> None:
    named = sw.meeting(STANDUP, [("Ana Ruiz", SHIP)], participants=())
    world.add(named)
    run = _run(world, emails=[], names=["Ana Ruiz"])
    assert await speaker_saga.step_rewrite(run) == 0
    assert world.rewritten == []
    assert run.counts["name_only_not_erased"] == 1


async def test_a_silent_attendee_is_taken_off_the_participants(world: World) -> None:
    silent = sw.meeting(STANDUP, [("Ben Ode", DEMO)])
    world.add(silent)
    run = _run(world, selection=_selected(STANDUP))
    assert await speaker_saga.step_rewrite(run) == 1
    head = world.head(STANDUP)
    assert head.text == silent.text
    assert [p.name for p in head.turn_map.participants] == ["Ben Ode"]
    assert world.recorded("document", NS)[STANDUP]["participants"] == 1


async def test_a_nameless_attendee_matched_by_email_is_selected_as_unnamed_and_taken_off(
    world: World,
) -> None:
    """An attendee listed by email alone, with no name and no turn, is listed under
    `(unnamed)`: a selection of that label takes the entry off the participants, and one
    that leaves the document out keeps it."""
    nameless = sw.Participant("", sw.EMAIL, "")
    attended = sw.meeting(STANDUP, [("Ben Ode", DEMO)], participants=(nameless, BEN))
    ana = sm.ClearPerson.of([sw.EMAIL], [], [])
    listed = sm.match_turn_map(ana, attended.turn_map, attended.text, selected=None)
    assert (listed.labels, listed.participants, listed.turn_ids) == ((sm.UNNAMED,), (0,), ())
    world.add(attended)
    kept = _run(world, selection=_selected(STANDUP, labels=()))
    assert await speaker_saga.step_rewrite(kept) == 0
    assert world.head(STANDUP).turn_map.participants == (nameless, BEN)
    run = _run(world, selection=_selected(STANDUP, labels=(sm.UNNAMED,)))
    assert await speaker_saga.step_rewrite(run) == 1
    head = world.head(STANDUP)
    assert head.text == attended.text
    assert [p.email for p in head.turn_map.participants] == [BEN.email]


async def test_a_moved_head_is_read_again_planned_and_rewritten_once_more(
    world: World,
) -> None:
    world.add(_planning())
    world.conflicts[PLANNING] = 1
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.step_rewrite(run) == 1
    assert world.calls.count(f"rewrite:{PLANNING}") == 2
    assert SHIP not in world.head(PLANNING).text


async def test_two_conflicts_store_nothing_and_leave_the_document_to_the_census(
    world: World,
) -> None:
    world.add(_planning())
    world.conflicts[PLANNING] = 2
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.step_rewrite(run) == 0
    assert world.rewritten == []
    residue = await speaker_saga.speaker_residue(run)
    assert residue["loom.discussion_turns"] == 2  # the turn and the participant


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


async def test_a_head_written_during_the_rewrite_that_a_hold_covers_is_listed_and_left(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second try reads the holds and the head's tags after it loads the head written
    since: one under a held source gets the `held` record and the wait row of a page's
    held document, and the planned head's record stays."""
    first = _planning()
    world.add(first)
    _hold_on_plans(world, monkeypatch)
    committed = legal_holds.store.committed_names_of
    loads_at_each_read: list[int] = []

    async def counted(
        org: str, ns: str, uris: Sequence[str], **kw: Any
    ) -> dict[str, frozenset[str]]:
        loads_at_each_read.append(world.loads.count(("current", PLANNING)))
        return await committed(org, ns, uris, **kw)

    monkeypatch.setattr(legal_holds.store, "committed_names_of", counted)
    # The head written since holds two turns of the person, the planned head one.
    later = "The review starts on Thursday at noon for the team"
    turns = [("Ana Ruiz", SHIP), ("Ben Ode", DEMO), ("Ana Ruiz", later)]
    written = sw.meeting(PLANNING, turns, revision=3, source="plans")
    _written_as_the_rewrite_runs(world, monkeypatch, first, written)
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.step_rewrite(run) == 0
    # Each hold read follows the load of the head it covers.
    assert loads_at_each_read == [1, 2]
    assert world.rewritten == []
    assert SHIP in world.head(PLANNING).text
    assert set(world.recorded("held", NS)) == {PLANNING}
    [wait] = world.waits
    assert wait["docs"] == {PLANNING: (7,)}
    assert wait["turns"] == {PLANNING: 2}
    assert wait["source_names"] == {PLANNING: "plans"}
    assert world.recorded("document", NS)[PLANNING]["rev"] == first.row.revision
    await speaker_saga.step_purge_versions(run)
    assert world.below[(NS, PLANNING)] == 1
    assert run.counts["documents_rewritten"] == 0
    assert await speaker_saga.speaker_residue(run) == {}


async def test_a_head_written_during_the_rewrite_under_a_hold_placed_since_is_listed_and_left(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second try asks for the holds as they are once it has loaded the head: a hold
    placed after the page's read is in the answer."""
    first = _planning()
    world.add(first)
    # The hold read by address itself: a held set handed to it holds only what that set read.
    monkeypatch.setattr(legal_holds, "held_documents", _HELD_DOCUMENTS)
    _written_as_the_rewrite_runs(world, monkeypatch, first, _planning(revision=3), hold=(7,))
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.step_rewrite(run) == 0
    assert world.rewritten == []
    assert set(world.recorded("held", NS)) == {PLANNING}
    [wait] = world.waits
    assert wait["docs"] == {PLANNING: (7,)}
    assert wait["source_names"] == {PLANNING: "zoom"}


async def test_holds_that_cannot_be_read_at_the_second_try_fail_the_rewrite_step(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _planning()
    world.add(first)
    _written_as_the_rewrite_runs(world, monkeypatch, first, _planning(revision=3))

    async def held_documents(
        org: str, ns: str, uris: Sequence[str], **kw: Any
    ) -> dict[str, tuple[int, ...]]:
        assert org == sw.ORG
        if world.loads.count(("current", PLANNING)) > 1:  # the second try's read
            raise HoldsUnreadable("ConnectionError")
        return {}

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    run = _run(world, selection=_selected(PLANNING))
    with pytest.raises(HoldsUnreadable):
        await speaker_saga.step_rewrite(run)
    assert world.rewritten == []
    assert SHIP in world.head(PLANNING).text


async def test_a_second_try_stopped_inside_record_waits_has_recorded_no_address_held(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_hold_waits` writes the wait row before the `held` item, and a page's second tries
    stop at the first failure among them: one stopped inside `record_waits` has recorded
    no address `held`, so every address recorded `held` has its wait row."""
    first = _planning()
    world.add(first, sw.meeting(STANDUP, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    world.conflicts[STANDUP] = 1
    _written_as_the_rewrite_runs(world, monkeypatch, first, _planning(revision=3), hold=(7,))
    inside = asyncio.Event()
    held_documents = legal_holds.held_documents

    async def unreadable_for_the_other(
        org: str, ns: str, uris: Sequence[str], **kw: Any
    ) -> dict[str, tuple[int, ...]]:
        assert org == sw.ORG
        if list(uris) == [STANDUP]:  # its second try's read, which fails the page
            await inside.wait()
            raise HoldsUnreadable("ConnectionError")
        return await held_documents(org, ns, uris, **kw)

    async def record_waits(*a: Any, **kw: Any) -> int:
        inside.set()
        return await asyncio.Future()  # stopped here as the other document's read fails

    monkeypatch.setattr(legal_holds, "held_documents", unreadable_for_the_other)
    monkeypatch.setattr(hold_waits, "record_waits", record_waits)
    run = _run(world, selection=_selected(PLANNING, STANDUP))
    with pytest.raises(HoldsUnreadable):
        await asyncio.wait_for(speaker_saga.step_rewrite(run), 5)
    assert inside.is_set()
    waiting = {u for wait in world.waits for u in wait["docs"]}
    assert set(world.recorded("held", NS)) <= waiting


async def test_a_title_naming_the_person_is_retitled_or_kept_as_chosen(world: World) -> None:
    interview = sw.meeting(
        INTERVIEW, [("Ben Ode", DEMO), ("Ana Ruiz", SHIP)], title="Interview: Ana Ruiz"
    )
    kept = sw.meeting(STANDUP, [("Ana Ruiz", SHIP)], title="1:1 Ana Ruiz")
    world.add(interview, kept)
    run = _run(
        world,
        names=["Ana Ruiz"],
        selection=_selected(INTERVIEW, STANDUP),
        titles={NS: {INTERVIEW: "retitle", STANDUP: "keep"}},
    )
    await speaker_saga.step_rewrite(run)
    assert world.head(INTERVIEW).row.title == "Meeting · 2026-10-02 15:00 UTC"
    assert world.head(STANDUP).row.title == "1:1 Ana Ruiz"
    assert set(world.recorded("title_kept", NS)) == {STANDUP}
    await speaker_saga.step_purge_versions(run)
    assert (run.counts["titles_rewritten"], run.counts["titles_kept"]) == (1, 1)


async def test_a_rule_note_naming_the_person_is_retitled_after_the_rewrites(
    world: World,
) -> None:
    world.add(sw.meeting(INTERVIEW, [("Ana Ruiz", SHIP)], title="Interview: Ana Ruiz"))
    world.notes[(NS, INTERVIEW)] = "Interview: Ana Ruiz"
    world.notes[(NS, "zoom://acme/meetings/old")] = "1:1 Ana Ruiz 2026-11-04 11:15 UTC"
    world.notes[(NS, "zoom://acme/meetings/other")] = "Budget review"
    run = _run(world, names=["Ana Ruiz"], selection=_selected(INTERVIEW), retitle_later=True)
    await speaker_saga.step_rewrite(run)
    assert world.notes == {
        (NS, INTERVIEW): "Meeting · 2026-10-02 15:00 UTC",
        (NS, "zoom://acme/meetings/old"): "Meeting · 2026-11-04 11:15 UTC",
        (NS, "zoom://acme/meetings/other"): "Budget review",
    }
    assert await speaker_saga.note_residue(run, NS) == 0


async def test_a_deleted_document_is_recorded_removed_for_good_then_purged(
    world: World,
) -> None:
    world.add(_planning(), deleted=True)
    run = _run(world, selection=_selected(PLANNING))
    await speaker_saga.step_rewrite(run)
    assert world.rewritten == []  # a new live revision would undelete it
    assert world.recorded("deleted", NS)[PLANNING]["doc_id"] == f"d-2-{PLANNING}"
    assert world.calls.index("record") < world.calls.index(f"remove_deleted:{PLANNING}")
    await speaker_saga.step_purge_versions(run)
    assert (NS, PLANNING) not in world.gone
    assert run.counts["deleted_documents_purged"] == 1


async def test_a_removal_a_hold_defers_waits_on_the_hold_the_holds_read_now_name(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add(_planning(), deleted=True)
    world.deferred.add(PLANNING)

    async def hold_placed_since(org: str, ns: str, uris: Any, *, held: Any = None) -> Any:
        return {u: (9,) for u in uris} if held is None else {}

    monkeypatch.setattr(speaker_saga.legal_holds, "held_documents", hold_placed_since)
    run = _run(world, selection=_selected(PLANNING))
    await speaker_saga.step_rewrite(run)
    [wait] = world.waits
    assert wait["docs"] == {PLANNING: (9,)}
    assert set(world.recorded("held", NS)) == {PLANNING}


async def test_a_deferred_removal_no_hold_names_runs_the_step_again(world: World) -> None:
    world.add(_planning(), deleted=True)
    world.deferred.add(PLANNING)
    run = _run(world, selection=_selected(PLANNING))
    with pytest.raises(speaker_saga.SpeakerPurgeIncomplete, match="legal holds"):
        await speaker_saga.step_rewrite(run)
    assert world.waits == []  # never a wait row on a hold that does not exist


# ---- speaker.purge_versions ----


async def test_versions_below_each_rewritten_head_are_purged_and_counted(world: World) -> None:
    world.add(_planning())
    run = _run(world, selection=_selected(PLANNING))
    await speaker_saga.step_rewrite(run)
    assert world.below[(NS, PLANNING)] == 1
    await speaker_saga.step_purge_versions(run)
    assert world.below[(NS, PLANNING)] == 0
    assert (run.counts["documents_rewritten"], run.counts["turns_removed"]) == (1, 1)


async def test_a_hold_placed_since_the_rewrite_wins_over_the_purge(world: World) -> None:
    world.add(_planning())
    run = _run(world, selection=_selected(PLANNING))
    await speaker_saga.step_rewrite(run)
    world.holds[(NS, PLANNING)] = (3,)
    await speaker_saga.step_purge_versions(run)
    assert world.below[(NS, PLANNING)] == 1
    assert set(world.recorded("held", NS)) == {PLANNING}
    assert [w["docs"] for w in world.waits] == [{PLANNING: (3,)}]
    assert run.counts["documents_rewritten"] == 0
    assert await speaker_saga.speaker_residue(run) == {}


async def test_a_hold_through_the_committed_head_placed_since_the_rewrite_wins_over_the_purge(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add(_planning(source="plans"))
    run = _run(world, selection=_selected(PLANNING))
    await speaker_saga.step_rewrite(run)
    _hold_on_plans(world, monkeypatch)
    await speaker_saga.step_purge_versions(run)
    assert world.below[(NS, PLANNING)] == 1
    assert set(world.recorded("held", NS)) == {PLANNING}
    assert [w["docs"] for w in world.waits] == [{PLANNING: (7,)}]
    assert run.counts["documents_rewritten"] == 0


def _purges_below(world: World, uri: str) -> list[str]:
    """The purge calls below a head that name `uri`."""
    return [c for c in world.calls if c.startswith("purge_below:") and uri in c]


def _listed_above_a_version(world: World) -> None:
    """PLANNING with Ana's turn in its head and in one version below it, listed `held` in
    the saga's items."""
    world.below_head(_planning(revision=1))
    world.add(_planning())
    world.item_store[(sw.ERASURE_ID, "held", NS, PLANNING)] = ""


def _wait_row_reads(world: World, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Each read of the wait rows from here on, as (org, namespace, erasure id, addresses),
    answered by the world."""
    stored_rows = hold_waits.store.stored_rows
    asked: list[Any] = []

    async def recorded(
        org: str, ns: str, erasure_id: str, uris: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        asked.append((org, ns, erasure_id, list(uris)))
        return await stored_rows(org, ns, erasure_id, uris)

    monkeypatch.setattr(hold_waits.store, "stored_rows", recorded)
    return asked


async def test_the_saga_holds_an_address_it_listed_that_a_wait_row_of_the_erasure_names(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_held` answers the addresses the saga listed `held` that a wait row of the erasure
    names: an address with the item alone or the row alone is not among them, the wait
    rows are read for the run's org, the namespace asked about and the erasure, and a page
    with no address listed reads no wait row."""
    run = _run(world, selection=_selected(PLANNING, STANDUP, INTERVIEW))
    await run.record([("held", NS, u, "") for u in (PLANNING, STANDUP)])
    world.rows([PLANNING, INTERVIEW], speaker_entries.entry_id_of(sw.ERASURE_ID, NS))
    asked = _wait_row_reads(world, monkeypatch)
    assert await speaker_saga._held(run, NS, [PLANNING, STANDUP, INTERVIEW]) == {PLANNING}
    assert asked == [(sw.ORG, NS, sw.ERASURE_ID, [PLANNING, STANDUP])]
    assert await speaker_saga._held(run, NS, [INTERVIEW]) == set()
    assert len(asked) == 1


async def test_a_listed_address_no_wait_row_names_is_purged_below_its_head_and_counted(
    world: World,
) -> None:
    """An address listed `held` that no wait row of the erasure names is read as any
    other: with no hold on it, the purge takes the versions below the rewritten head,
    counts the document, and the census counts nothing there."""
    _listed_above_a_version(world)
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.step_rewrite(run) == 1
    await speaker_saga.step_purge_versions(run)
    assert world.below[(NS, PLANNING)] == 0
    assert f"purge_below:{PLANNING}" in world.calls
    assert world.waits == []
    assert run.counts["documents_rewritten"] == 1
    assert await speaker_saga.speaker_residue(run) == {}


async def test_the_purge_lists_again_a_listed_address_no_wait_row_names_that_a_hold_covers(
    world: World,
) -> None:
    """The census counts an address listed `held` that no wait row names, and the purge
    reads the holds before it purges there: under a hold it writes the wait row, lists
    the address and purges nothing, and from then on the saga holds it."""
    _listed_above_a_version(world)
    world.holds[(NS, PLANNING)] = (7,)
    run = _run(world, selection=_selected(PLANNING))
    rewritten = {
        "rev": 2,
        "turns": 1,
        "participants": 1,
        "retitled": False,
        "new": False,
        "removed": [],
    }
    await run.record([("document", NS, PLANNING, speaker_items.dumps(rewritten))])
    assert await speaker_saga.speaker_residue(run) == {
        "loom.discussion_turns": 2,
        "versions:loom.chunks": 1,
    }
    await speaker_saga.step_purge_versions(run)
    assert [w["docs"] for w in world.waits] == [{PLANNING: (7,)}]
    assert PLANNING in world.wait_rows
    assert world.below[(NS, PLANNING)] == 1
    assert _purges_below(world, PLANNING) == []
    assert set(world.recorded("held", NS)) == {PLANNING}
    assert await speaker_saga.speaker_residue(run) == {}


async def test_a_document_listed_under_a_hold_stays_held_once_the_hold_is_released(
    world: World,
) -> None:
    """A rewritten document the purge listed under a hold has its wait row and its item:
    with the hold released, a second purge takes no version below its head and counts no
    document there, and the census leaves the address to the release of its wait row."""
    world.below_head(_planning(revision=1))
    world.add(_planning())
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.step_rewrite(run) == 1
    assert set(world.recorded("document", NS)) == {PLANNING}
    world.holds[(NS, PLANNING)] = (7,)
    await speaker_saga.step_purge_versions(run)
    assert set(world.recorded("held", NS)) == {PLANNING}
    assert PLANNING in world.wait_rows
    del world.holds[(NS, PLANNING)]
    await speaker_saga.step_purge_versions(run)
    # The version stored below the head and the head the rewrite replaced.
    assert world.below[(NS, PLANNING)] == 2
    assert _purges_below(world, PLANNING) == []
    assert run.counts["documents_rewritten"] == 0
    assert await speaker_saga.speaker_residue(run) == {}


async def test_a_done_wait_row_holds_its_listed_address(world: World) -> None:
    """A wait row the release leg finished names its address as a waiting one does: the
    saga holds the listed address, the purge takes no version below its recorded head,
    and the census counts nothing there."""
    _listed_above_a_version(world)
    [row] = world.rows([PLANNING], speaker_entries.entry_id_of(sw.ERASURE_ID, NS))
    row["state"] = hold_waits.DONE
    run = _run(world, selection=_selected(PLANNING))
    await run.record([("document", NS, PLANNING, speaker_items.dumps({"rev": 2}))])
    assert await speaker_saga._held(run, NS, [PLANNING]) == {PLANNING}
    await speaker_saga.step_purge_versions(run)
    assert world.below[(NS, PLANNING)] == 1
    assert _purges_below(world, PLANNING) == []
    assert world.waits == []
    assert await speaker_saga.speaker_residue(run) == {}


async def test_wait_rows_that_cannot_be_read_fail_the_purge_and_the_census(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of the wait rows that fails raises out of the purge and the census: nothing
    is purged below the listed head, and no wait row is written."""
    _listed_above_a_version(world)
    run = _run(world, selection=_selected(PLANNING))
    await run.record([("document", NS, PLANNING, speaker_items.dumps({"rev": 2}))])

    async def unreadable(*a: Any, **kw: Any) -> dict[str, dict[str, Any]]:
        raise RuntimeError("the wait rows cannot be read")

    monkeypatch.setattr(hold_waits.store, "stored_rows", unreadable)
    with pytest.raises(RuntimeError, match="the wait rows cannot be read"):
        await speaker_saga.step_purge_versions(run)
    with pytest.raises(RuntimeError, match="the wait rows cannot be read"):
        await speaker_saga.speaker_residue(run)
    assert world.below[(NS, PLANNING)] == 1
    assert _purges_below(world, PLANNING) == []
    assert world.waits == [] and world.wait_rows == {}


async def test_an_erased_address_listed_held_that_no_wait_row_names_is_purged_below_its_head(
    world: World,
) -> None:
    """A listed document whose head holds none of the person's turns above a version that
    does is recorded `erased`; listed `held` with no wait row and no hold, the purge
    takes the version below its head and counts the copy."""
    d = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)])
    world.add(d)
    world.preview(d)
    world.add(sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=3))
    world.below_head(d)
    world.item_store[(sw.ERASURE_ID, "held", NS, PLANNING)] = ""
    run = _from_preview(world)
    await _all_steps(run)
    assert set(world.recorded("erased", NS)) == {PLANNING}
    assert world.below[(NS, PLANNING)] == 0
    assert f"purge_below:{PLANNING}" in world.calls
    assert run.counts["copies_purged"] == 1
    assert world.waits == []
    assert await speaker_saga.speaker_residue(run) == {}


def _kept_out_of_planning(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """PLANNING a live meeting held through its committed head (H-7 on `plans`), in a
    namespace whose one entry keeps the person out: what `after_mined` reads."""
    _hold_on_plans(world, monkeypatch)
    se = sw.entry_of(sw.stored(sw.request()))

    async def suppressor(org: str, ns: str) -> suppression.Suppressor:
        return suppression.Suppressor.of(org, [se])

    async def entry(org: str, ns: str, entry_id: str) -> sm.SuppressionEntry | None:
        return se if entry_id == se.entry_id else None

    async def head_facts(org: str, ns: str, uris: list[str]) -> dict[str, HeadFacts]:
        meeting = {"ingested_format": "transcript"}
        return {PLANNING: HeadFacts(1, False, None, "-", "d1", 1, meeting, ())}

    monkeypatch.setattr(suppression, "suppressor", suppressor)
    monkeypatch.setattr(speaker_entries, "entry", entry)
    monkeypatch.setattr(document_state, "head_facts", head_facts)


async def test_a_decision_mined_from_a_document_held_through_its_committed_head_is_purged(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`after_mined` reads the document as held through the head committed in Postgres:
    the mined decision that quotes the person an entry keeps out is written by its key
    on the document's wait row, then purged."""
    world.add(_planning(source="plans"))
    _kept_out_of_planning(world, monkeypatch)
    decision = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [decision]
    world.stored_keys.add(decision.key)
    assert await speaker_saga.after_mined(sw.ORG, NS, PLANNING) == 1
    [wait] = world.waits
    assert wait["docs"] == {PLANNING: (7,)}
    assert wait["decision_keys"] == {PLANNING: [speaker_items.key_text(decision.key)]}
    assert wait["source_names"] == {PLANNING: "plans"}
    assert world.calls.index("waits") < world.calls.index("purge_decisions")
    assert world.purged_keys == [[decision.key]]
    assert not world.stored_keys


# Fails when `after_mined` judges a held document's decisions at its head alone: one mined
# from the version below the head where the person spoke as "A. Ruiz", tied to her email,
# goes as soon as it is mined too, and the one quoting Ben there stays.
async def test_a_decision_mined_below_a_held_head_that_quotes_the_person_is_purged(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier = "Friday works if the review lands before then"
    world.below_head(
        sw.timed(
            PLANNING,
            [("Ben Ode", DEMO, 0), ("A. Ruiz", earlier, 1_000)],
            (Participant("A. Ruiz", sw.EMAIL, ""), BEN),
            revision=1,
            source="plans",
        )
    )
    world.add(
        sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)], source="plans")
    )
    _kept_out_of_planning(world, monkeypatch)
    hers, his = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 1, 2), (his, 1, 1)]
    world.stored_keys |= {hers.key, his.key}
    assert await speaker_saga.after_mined(sw.ORG, NS, PLANNING) == 1
    [wait] = world.waits
    assert wait["decision_keys"] == {PLANNING: [speaker_items.key_text(hers.key)]}
    assert world.purged_keys == [[hers.key]]
    assert world.stored_keys == {his.key}


# ---- verify.residue ----


async def test_a_completed_run_leaves_no_residue(world: World) -> None:
    world.add(_planning(), sw.meeting(STANDUP, [("Ben Ode", DEMO)]))
    world.add(sw.meeting(INTERVIEW, [("Ana Ruiz", SHIP)]), deleted=True)
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.stored_keys.add(d.key)
    run = _run(world, selection=_selected(PLANNING, STANDUP, INTERVIEW))
    await _all_steps(run)
    holder: dict[str, Any] = {}
    run.detail["suppressed_at"] = (naive_utc_now() - timedelta(seconds=600)).isoformat()
    assert await speaker_saga.step_verify(run, holder) == 0
    assert holder["count"] == 0
    assert holder["verified_at"] is not None


async def test_the_census_counts_a_turn_a_decision_and_a_row_below_a_head(
    world: World,
) -> None:
    world.add(_planning())
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.stored_keys.add(d.key)
    world.unconfirmed.add(d.key)
    run = _run(world, selection=_selected(PLANNING))
    with pytest.raises(speaker_saga.SpeakerPurgeIncomplete):
        await speaker_saga.step_decisions(run)
    await speaker_saga.step_rewrite(run)
    residue = await speaker_saga.speaker_residue(run)
    assert residue == {"versions:loom.chunks": 1, "decisions:loom.memory": 1}
    holder: dict[str, Any] = {}
    with pytest.raises(saga_steps.ErasureResidueError):
        await speaker_saga.step_verify(run, holder)
    assert holder["count"] == 2


@pytest.mark.parametrize(
    ("deleted", "counted"),
    [(False, {"loom.discussion_turns": 2}), (True, {"loom.documents": 1})],
    ids=["live", "deleted"],
)
async def test_the_census_counts_a_listed_head_until_a_wait_row_of_the_erasure_names_it(
    world: World, deleted: bool, counted: dict[str, int]
) -> None:
    """The census counts what a selected head listed `held` holds of the person, live
    (her turn and her participant) or deleted (the document), and nothing there once a
    wait row of the erasure names the address."""
    world.add(_planning(), deleted=deleted)
    world.item_store[(sw.ERASURE_ID, "held", NS, PLANNING)] = ""
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.speaker_residue(run) == counted
    world.rows([PLANNING], speaker_entries.entry_id_of(sw.ERASURE_ID, NS))
    assert await speaker_saga.speaker_residue(run) == {}


async def test_a_removed_turn_back_under_another_label_is_residue(world: World) -> None:
    world.add(_planning())
    run = _run(world, selection=_selected(PLANNING))
    await speaker_saga.step_rewrite(run)
    recorded = world.recorded("document", NS)[PLANNING]
    # A rerun over the saga's own rewrite, the revision just above the record, which
    # holds none of the turns it removed, keeps the record.
    await speaker_saga.step_rewrite(run)
    assert world.recorded("document", NS)[PLANNING] == recorded
    await speaker_saga.step_purge_versions(run)
    # A re-sync stores Ana's turn again under a participant whose email it lost: no
    # identifier of the erasure matches it, its hash does.
    nameless = sw.Participant("Ana Ruiz", "", "")
    world.add(
        sw.meeting(
            PLANNING,
            [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)],
            participants=(nameless, BEN),
            revision=4,
        )
    )
    assert await speaker_saga.speaker_residue(run) == {"loom.discussion_turns": 1}
    # The rewrite the census reopens keeps the record too: the revision just above it is
    # the saga's own rewrite.
    await speaker_saga.step_rewrite(run)
    assert world.recorded("document", NS)[PLANNING] == recorded
    assert await speaker_saga.speaker_residue(run) == {"loom.discussion_turns": 1}


@pytest.mark.parametrize(("ago", "slept"), [(30, 90), (200, None)])
async def test_verify_waits_out_the_settle_window_since_the_entries(
    world: World, monkeypatch: pytest.MonkeyPatch, ago: int, slept: int | None
) -> None:
    sleeps: list[float] = []

    async def sleep(s: float) -> None:
        sleeps.append(s)

    monkeypatch.setattr(speaker_saga.asyncio, "sleep", sleep)
    run = _run(world)
    run.detail["suppressed_at"] = (naive_utc_now() - timedelta(seconds=ago)).isoformat()
    await speaker_saga.step_verify(run, {})
    if slept is None:
        assert sleeps == []
    else:
        [s] = sleeps
        assert slept - 2 <= s <= slept


# ---- replay ----


async def test_a_replay_after_a_restore_rewrites_the_recorded_head_again_and_purges_below(
    world: World,
) -> None:
    """A restore brings back the text the saga rewrote, the person's turn in it, as a new
    live revision with versions below it. The replay rewrites the recorded head again,
    purges what is below it, and counts nothing twice."""
    world.add(_planning())
    scope = sw.stored(sw.request(selection=_selected(PLANNING)))
    first = sw.run_of(scope)
    await speaker_saga.step_rewrite(first)
    await speaker_saga.step_purge_versions(first)
    counted = dict(first.counts)
    assert counted["documents_rewritten"] == 1

    world.add(_planning(revision=7))
    world.below[(NS, PLANNING)] = 4
    world.calls.clear()
    replay = sw.run_of(scope, detail=json.loads(json.dumps(first.detail)), replay=True)
    await speaker_saga.step_rewrite(replay)
    await speaker_saga.step_purge_versions(replay)
    head = world.head(PLANNING)
    assert SHIP not in head.text and DEMO in head.text and PLACEHOLDER in head.text
    assert f"rewrite:{PLANNING}" in world.calls and f"purge_below:{PLANNING}" in world.calls
    assert world.below[(NS, PLANNING)] == 0
    assert replay.counts["documents_rewritten"] == counted["documents_rewritten"]
    assert replay.counts["turns_removed"] == counted["turns_removed"]


async def test_a_replay_runs_the_steps_under_the_claim_and_names_a_failed_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    claimed: list[str] = []

    class Claim:
        async def __aenter__(self) -> None:
            claimed.append("in")

        async def __aexit__(self, *a: Any) -> None:
            claimed.append("out")

    async def start_run(*a: Any, **kw: Any) -> speaker_saga.SpeakerRun:
        assert kw["replay"] is True
        return _run(world)

    async def failing(run: speaker_saga.SpeakerRun) -> int:
        raise RuntimeError("store down")

    monkeypatch.setattr(speaker_saga, "saga_claim", lambda org, eid: Claim())
    monkeypatch.setattr(speaker_saga, "start_run", start_run)
    row: dict[str, Any] = {}
    await speaker_saga.replay_steps(
        sw.ORG, sw.ERASURE_ID, "{}", row, [("speaker.suppress", speaker_saga.step_suppress)]
    )  # type: ignore[arg-type]
    assert claimed == ["in", "out"]
    assert "suppressed_at" in json.loads(row["detail"])
    with pytest.raises(saga_steps.ErasureStepError) as e:
        await speaker_saga.replay_steps(
            sw.ORG, sw.ERASURE_ID, "{}", row, [("speaker.rewrite", failing)]
        )  # type: ignore[arg-type]
    assert "speaker.rewrite" in str(e.value)


# ---- the preview record and paging ----


def _from_preview(world: World, **req: Any) -> speaker_saga.SpeakerRun:
    """The run of a request that names the preview record PREVIEW_ID, with only edits."""
    return sw.run_of(sw.stored(sw.request(preview_id=sw.PREVIEW_ID, **req)))


async def test_suppress_copies_the_preview_record_under_the_erasure_id(world: World) -> None:
    world.add(_planning())
    world.preview(_planning())
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    [label] = world.recorded(speaker_items.PREVIEW_DOC, NS)[PLANNING]["matched"]
    assert label == sm.label_hash(sw.ORG, "Ana Ruiz")
    assert set(world.recorded(speaker_items.PREVIEW_NAMESPACE)) == {""}
    # Copied before the entry, so a step never reads a selection without it.
    assert world.calls.index("record") < world.calls.index(f"entry:{NS}")
    # Again on a resume: the same rows, keyed.
    rows = dict(world.item_store)
    await speaker_saga.step_suppress(run)
    assert world.item_store == rows


# Fails when a saga whose preview record is gone erases the edits alone and succeeds.
async def test_suppress_fails_closed_without_the_record_and_a_resume_reads_its_copy(
    world: World,
) -> None:
    world.add(_planning())
    run = _from_preview(world)
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.step_suppress(run)
    assert (e.value.extra.get("reason"), e.value.extra.get("namespace")) == ("preview_stale", NS)
    assert "preview again" in e.value.message
    assert f"entry:{NS}" not in world.calls
    world.preview(_planning())
    await speaker_saga.step_suppress(run)
    # The marker is copied last: a saga that holds it holds the namespace's record.
    copied = [kind for (eid, kind, _n, _k) in world.item_store if eid == sw.ERASURE_ID]
    assert copied[-1] == speaker_items.PREVIEW_NAMESPACE
    # A resume once the TTL ended the record goes on from the copy.
    for key in [k for k in world.item_store if k[0] == sw.PREVIEW_ID]:
        del world.item_store[key]
    await speaker_saga.step_suppress(run)
    assert PLANNING in world.recorded(speaker_items.PREVIEW_DOC, NS)


# Fails when a reconcile runs again, or leaves to the recovery worker, a speaker erasure
# whose saga would stop at its first step for want of the preview record it erases by.
async def test_a_preview_is_lost_only_when_neither_the_record_nor_the_sagas_copy_holds_it(
    world: World,
) -> None:
    world.add(_planning())
    scope = sw.stored(sw.request(preview_id=sw.PREVIEW_ID))
    assert await speaker_saga.preview_lost(sw.ORG, sw.ERASURE_ID, scope)
    world.preview(_planning(), age=speaker_items.PREVIEW_COPYABLE)  # too old to copy
    assert await speaker_saga.preview_lost(sw.ORG, sw.ERASURE_ID, scope)
    world.preview(_planning())
    assert not await speaker_saga.preview_lost(sw.ORG, sw.ERASURE_ID, scope)
    # The saga's copy holds it once the record is gone.
    await speaker_saga.step_suppress(sw.run_of(scope))
    for key in [k for k in world.item_store if k[0] == sw.PREVIEW_ID]:
        del world.item_store[key]
    assert not await speaker_saga.preview_lost(sw.ORG, sw.ERASURE_ID, scope)
    # A scope an earlier build stored names no record: its selection is all it erases.
    assert not await speaker_saga.preview_lost(sw.ORG, sw.ERASURE_ID, sw.stored(sw.request()))


# Fails when a saga copies a record merges may have begun to remove at its TTL: the
# documents gone from it would be neither erased nor counted.
async def test_suppress_copies_no_record_within_an_hour_of_its_ttl(world: World) -> None:
    world.add(_planning())
    world.preview(_planning(), age=speaker_items.PREVIEW_COPYABLE)
    run = _from_preview(world)
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.step_suppress(run)
    assert (e.value.extra.get("reason"), e.value.extra.get("namespace")) == ("preview_stale", NS)
    assert world.recorded(speaker_items.PREVIEW_DOC) == {}
    assert f"entry:{NS}" not in world.calls
    # A minute younger, the record is copied whole.
    world.preview(_planning(), age=speaker_items.PREVIEW_COPYABLE - timedelta(minutes=1))
    await speaker_saga.step_suppress(run)
    assert PLANNING in world.recorded(speaker_items.PREVIEW_DOC, NS)


# Fails when the copy reads run hashes, a few hundred KB a row, ITEM_PAGE rows at a time,
# or hands one insert more than WRITE_BYTES of them.
async def test_the_record_copy_reads_and_inserts_in_bounded_batches_its_marker_last(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    uris = [f"zoom://acme/meetings/m{i}" for i in range(5)]
    docs = [sw.meeting(u, [("Ana Ruiz", SHIP)]) for u in uris]
    world.add(*docs)
    world.preview(*docs)
    runs = speaker_items.dumps({"runs": ["0" * 64] * 4})
    for u in uris:
        world.item_store[(sw.PREVIEW_ID, speaker_items.PREVIEW_RUNS, NS, u)] = runs
    # The person keys row stays in the record: the stored scope holds its keys.
    record = {
        k: v
        for k, v in world.item_store.items()
        if k[0] == sw.PREVIEW_ID and k[1] != speaker_items.PREVIEW_PERSON_KEYS
    }
    bound = 2 * max(len(v) for v in record.values())
    monkeypatch.setattr(speaker_items, "WRITE_BYTES", bound)
    monkeypatch.setattr(speaker_items, "RUNS_PAGE", 2)
    inserts: list[list[Any]] = []
    insert = speaker_items.insert_items

    async def counted(org: str, erasure_id: str, at: Any, rows: Any, **kw: Any) -> None:
        inserts.append(list(rows))
        await insert(org, erasure_id, at, rows, **kw)

    monkeypatch.setattr(speaker_items, "insert_items", counted)
    await speaker_saga.step_suppress(_from_preview(world))
    assert len(inserts) >= 3
    assert all(sum(len(r[3]) for r in rows) <= bound for rows in inserts)
    assert inserts[-1][-1][0] == speaker_items.PREVIEW_NAMESPACE
    copied = {(kind, ns, key): v for rows in inserts for kind, ns, key, v in rows}
    assert copied == {(kind, ns, key): v for (_id, kind, ns, key), v in record.items()}
    reads = [n for kind, _ns, n in world.item_reads if kind == speaker_items.PREVIEW_RUNS]
    assert reads == [2, 2, 2]


# Fails when a row built from a copy behind an included line is judged without the words
# the preview read there, a left line's copies are copied, or a mirror's `preview_doc`
# rows are, which would give the mirror a selection that leaves its other copies.
async def test_suppress_copies_the_run_rows_of_the_copies_behind_an_included_line_alone(
    world: World,
) -> None:
    included, left = "acl-0123456789abcdef01234567", "acl-76543210fedcba9876543210"
    world.add(_planning())
    world.preview(_planning())
    copy = "drive://acme/planning-copy"
    for mirror in (included, left):
        for kind, value in (
            (speaker_items.PREVIEW_DOC, {"state": speaker_items.MIRROR_STATE}),
            (speaker_items.PREVIEW_RUNS, {"runs": ["0" * 64]}),
        ):
            key = (sw.PREVIEW_ID, kind, mirror, copy)
            world.item_store[key] = speaker_items.dumps(value)
    run = _from_preview(world, mirrors={included: "include", left: "leave"})
    await speaker_saga.step_suppress(run)
    copied = {(kind, ns) for (eid, kind, ns, _k) in world.item_store if eid == sw.ERASURE_ID}
    assert {(kind, ns) for kind, ns in copied if ns != NS} == {
        (speaker_items.PREVIEW_RUNS, included)
    }
    assert world.recorded(speaker_items.PREVIEW_RUNS, included) == {copy: {"runs": ["0" * 64]}}
    # Before the namespace's marker: a saga that holds the marker holds them too.
    order = [k[1:3] for k in world.item_store if k[0] == sw.ERASURE_ID]
    marker = order.index((speaker_items.PREVIEW_NAMESPACE, NS))
    assert order.index((speaker_items.PREVIEW_RUNS, included)) < marker
    assert await run.selection(included) == {}


# Fails when an org-wide erasure makes one insert a namespace to copy its record.
async def test_the_record_copy_of_many_small_namespaces_shares_one_insert(world: World) -> None:
    spread = [f"team{i}" for i in range(5)]
    for ns in spread:
        world.preview(ns=ns)  # each answered with nothing listed: a marker alone
    await speaker_saga.step_suppress(_from_preview(world, namespaces=spread))
    assert world.calls.count("record") == 1
    assert all(world.recorded(speaker_items.PREVIEW_NAMESPACE, ns) for ns in spread)


async def test_a_recorded_document_the_request_does_not_name_is_erased_with_every_name(
    world: World,
) -> None:
    standup = sw.meeting(STANDUP, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    world.add(_planning(), standup)
    world.preview(_planning(), standup)
    # The request carries one edit: the standup left out. The planning meeting is erased
    # with the names the preview matched, though the request never names it.
    run = _from_preview(world, selection={NS: {STANDUP: []}})
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    assert world.rewritten == [PLANNING]
    assert world.recorded("document", NS)[PLANNING]["new"] is False
    assert SHIP in world.head(STANDUP).text


# Fails when the rewrite reads a namespace's copied record again for its name-only count.
async def test_the_rewrite_reads_each_namespaces_record_once(world: World) -> None:
    for ns in (NS, "sales"):
        world.preview(ns=ns)
    run = _from_preview(world, namespaces=[NS, "sales"])
    await speaker_saga.step_suppress(run)
    world.item_reads.clear()
    await speaker_saga.step_rewrite(run)
    reads = [ns for kind, ns, _n in world.item_reads if kind == speaker_items.PREVIEW_DOC]
    assert reads == [NS, "sales"]


async def test_a_scope_an_earlier_build_stored_copies_nothing_and_erases_its_selection(
    world: World,
) -> None:
    world.add(_planning())
    run = _run(world, selection=_selected(PLANNING))
    await speaker_saga.step_suppress(run)
    assert world.recorded(speaker_items.PREVIEW_DOC) == {}
    await speaker_saga.step_rewrite(run)
    assert world.recorded("document", NS)[PLANNING]["new"] is False


async def test_strong_matches_past_the_selection_are_paged_and_each_recorded_first(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More matches than one read lists, and more than a page of documents, all erased
    by one run with no bound on their number; each recorded before its rewrite."""
    monkeypatch.setattr(speaker_saga, "MATCH_PAGE", 3)
    monkeypatch.setattr(speaker_saga, "PAGE", 2)
    uris = [f"zoom://acme/meetings/m{i:02}" for i in range(7)]
    world.add(*(sw.meeting(u, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]) for u in uris))
    world.preview()
    rewrite = speaker_saga.speaker_documents.rewrite_document
    unrecorded: list[str] = []

    async def recorded_first(org: str, ns: str, d: Any, *a: Any, **kw: Any) -> Any:
        if d.source_uri not in world.recorded("document", ns):
            unrecorded.append(d.source_uri)
        return await rewrite(org, ns, d, *a, **kw)

    monkeypatch.setattr(speaker_saga.speaker_documents, "rewrite_document", recorded_first)
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    assert await speaker_saga.step_rewrite(run) == 7
    assert sorted(world.rewritten) == uris
    assert unrecorded == []
    await speaker_saga.step_purge_versions(run)
    assert run.counts["found_after_preview"] == 7
    assert await speaker_saga.speaker_residue(run) == {}


async def test_more_owed_documents_than_one_read_lists_name_the_namespace_as_a_quoted_name(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the text of `SpeakerDeliveriesOwed` holds the namespace's name outside
    `quoted_name`."""
    name = "team' corp"

    async def too_many(org: str, ns: str) -> list[Any]:
        raise speaker_saga.OwedHeadsTooMany(ns)

    monkeypatch.setattr(speaker_saga.speaker_documents, "owed_heads", too_many)
    with pytest.raises(speaker_saga.SpeakerDeliveriesOwed) as e:
        await speaker_saga._owed(_run(world), name)
    assert f"documents of {quoted_name(name)} wait" in str(e.value)


# Fails when a listed document the reads answer no row of is recorded gone while Postgres
# holds a head of it that ClickHouse does not: that head keeps the person's turns.
async def test_a_listed_document_with_a_head_clickhouse_does_not_hold_fails_the_rewrite(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[Any] = []

    async def unpublished(org: str, ns: str, uris: Any) -> list[str]:
        asked.append((ns, list(uris)))
        return list(uris)

    monkeypatch.setattr(speaker_saga.speaker_documents, "unpublished_heads", unpublished)
    run = _run(world, selection=_selected(PLANNING))
    with pytest.raises(speaker_saga.SpeakerHeadsUnpublished) as e:
        await speaker_saga.step_rewrite(run)
    assert asked == [(NS, [PLANNING])]
    assert f"1 documents of {quoted_name(NS)} have a head ClickHouse does not hold" in str(e.value)
    assert world.recorded("erased", NS) == world.recorded("already_removed", NS) == {}
    assert world.rewritten == []


# Fails when only the addresses the deleted read answers no row of are asked: ClickHouse
# holds an older deleted row of the meeting under a head it lacks, the row is planned and
# recorded for removal, and the erasure completes with the person's turns in that head.
async def test_a_listed_document_read_deleted_under_a_head_clickhouse_does_not_hold_fails_the_rewrite(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add(_planning(), deleted=True)
    asked: list[Any] = []

    async def unpublished(org: str, ns: str, uris: Any) -> list[str]:
        asked.append((ns, list(uris)))
        return list(uris)

    monkeypatch.setattr(speaker_saga.speaker_documents, "unpublished_heads", unpublished)
    run = _run(world, selection=_selected(PLANNING))
    with pytest.raises(speaker_saga.SpeakerHeadsUnpublished) as e:
        await speaker_saga.step_rewrite(run)
    assert asked == [(NS, [PLANNING])]
    assert "loom reconcile --restored clickhouse --point <time> --apply" in str(e.value)
    assert "loom reconcile --restored postgres --point <time> --apply" in str(e.value)
    assert world.recorded("deleted", NS) == world.recorded("erased", NS) == {}
    assert not any(c.startswith("remove_deleted:") for c in world.calls)


# Fails when a listed document the live read answers an older row of, one without the
# person's turns, is recorded gone while Postgres holds a head of it that ClickHouse does
# not: that head keeps the person's turns.
async def test_a_listed_document_read_live_under_a_head_clickhouse_does_not_hold_fails_the_rewrite(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add(sw.meeting(PLANNING, [("Ben Ode", DEMO)], (BEN,)))
    asked: list[Any] = []

    async def unpublished(org: str, ns: str, uris: Any) -> list[str]:
        asked.append((ns, list(uris)))
        return list(uris)

    monkeypatch.setattr(speaker_saga.speaker_documents, "unpublished_heads", unpublished)
    run = _run(world, selection=_selected(PLANNING))
    with pytest.raises(speaker_saga.SpeakerHeadsUnpublished) as e:
        await speaker_saga.step_rewrite(run)
    assert asked == [(NS, [PLANNING])]
    assert f"1 documents of {quoted_name(NS)} have a head ClickHouse does not hold" in str(e.value)
    assert world.recorded("erased", NS) == world.recorded("already_removed", NS) == {}
    assert world.rewritten == []


async def test_recorded_decisions_are_purged_a_batch_at_a_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_saga, "DECISION_BATCH", 2)
    world.add(_planning())
    found = [sw.decision(f"k{i}", PLANNING) for i in range(5)]
    world.quoting[PLANNING] = found
    world.stored_keys |= {d.key for d in found}
    run = _run(world, selection=_selected(PLANNING))
    assert await speaker_saga.step_decisions(run) == 5
    assert [len(keys) for keys in world.purged_keys] == [2, 2, 1]
    assert run.counts["decisions_purged"] == 5
    assert ("decision", None, 2) in world.item_reads
    assert "decisions:loom.memory" not in await speaker_saga.speaker_residue(run)


# Fails when the census counts a decision mined late from two pages of documents twice.
async def test_the_census_counts_a_late_decision_of_two_pages_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_saga, "ITEM_PAGE", 1)
    late = (NS, "extractor", "-", "-", "late")
    world.late[NS] = [(late, PLANNING, 2), (late, STANDUP, 2)]
    run = _run(world)
    rev = speaker_items.dumps({"rev": 2})
    await run.record([("document", NS, uri, rev) for uri in (PLANNING, STANDUP)])
    assert await speaker_saga.speaker_residue(run) == {"loom.decision_sources": 1}
    assert len(world.late_since) == 2  # one read a page


async def test_the_census_reads_the_recorded_items_a_page_at_a_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_saga, "ITEM_PAGE", 2)
    uris = [f"zoom://acme/meetings/m{i:02}" for i in range(5)]
    world.add(*(sw.meeting(u, [("Ana Ruiz", SHIP)]) for u in uris))
    run = _run(world, selection=_selected(*uris))
    await _all_steps(run)
    # A re-sync brings one person's turn back: the census finds it on the last page.
    world.add(sw.meeting(uris[-1], [("Ana Ruiz", SHIP)], revision=9))
    world.item_reads.clear()
    assert await speaker_saga.speaker_residue(run) == {"loom.discussion_turns": 2}
    reads = [limit for kind, _ns, limit in world.item_reads if kind == "document"]
    assert len(reads) >= 3 and set(reads) == {2}


# ---- what the source removed, the code rows and the mirrors ----

LOGIN = "github:octo-ana"
MIRROR = "acl-0123456789abcdef0123abcd"
OTHER_MIRROR = "acl-fedcba9876543210fedcabcd"


def _removed_since(world: World, *, held: bool) -> Any:
    """PLANNING previewed with Ana's passage, then a revision without her; `held`: a
    revision below the head still holds her words."""
    d = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)])
    world.add(d)
    world.preview(d)
    world.add(sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=3))
    if held:
        world.copies[(NS, PLANNING)] = [d.text]
        world.below[(NS, PLANNING)] = 2
    return d


# Fails when a passage a copy still holds is reported already removed, or one no copy holds
# has its versions purged and counted as erased.
@pytest.mark.parametrize("held", [False, True], ids=["no-copy", "a-copy-holds-it"])
async def test_a_passage_the_source_removed_is_erased_from_its_copies_or_already_removed(
    world: World, held: bool
) -> None:
    _removed_since(world, held=held)
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    assert world.rewritten == []
    erased, removed = world.recorded("erased", NS), world.recorded("already_removed", NS)
    assert (set(erased), set(removed)) == (({PLANNING}, set()) if held else (set(), {PLANNING}))
    if held:
        assert await speaker_saga.speaker_residue(run) == {"versions:loom.chunks": 2}
    await speaker_saga.step_purge_versions(run)
    assert (run.counts["copies_purged"], run.counts["already_removed"]) == (
        (1, 0) if held else (0, 1)
    )
    assert world.copies.get((NS, PLANNING)) is None
    assert (f"purge_below:{PLANNING}" in world.calls) is held
    assert await speaker_saga.speaker_residue(run) == {}
    # A resume records nothing again.
    await speaker_saga.step_rewrite(run)
    assert world.recorded("erased", NS) == erased
    assert world.recorded("already_removed", NS) == removed


def _said_below(world: World, *, names: Sequence[str] = ()) -> Any:
    """PLANNING previewed at revision 2, where Ana Ruiz says SHIP in turn 1, a speaker
    labelled "Ana" with no participant says DEMO in turn 2 and Ben Ode closes in turn 3;
    then a revision 3 by Ben alone, with revision 2 kept below it."""
    said = sw.timed(
        PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ana", DEMO, 5_000), ("Ben Ode", DEMO, 9_000)]
    )
    world.add(said)
    world.preview(said, names=names)
    world.add(sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=3))
    world.below_head(said)
    return said


# Fails when `speaker.decisions` judges a decision by the head alone: one mined from the
# version below a listed document's head that quotes the person's turn there stays once
# the source took that turn out of the head, though `speaker.purge_versions` purges the
# version. A decision quoting another speaker there stays, and the page's edges are read
# once.
async def test_a_decision_quoting_the_person_in_a_version_below_the_head_is_purged(
    world: World,
) -> None:
    _said_below(world)
    hers, his = sw.decision("k1", PLANNING), sw.decision("k3", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 2, 1), (his, 2, 3)]
    world.stored_keys |= {hers.key, his.key}
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    assert await speaker_saga.step_decisions(run) == 1
    assert world.decisions() == {hers.key}
    assert world.purged_keys == [[hers.key]] and his.key in world.stored_keys
    assert f"turn_maps:{PLANNING}@2" in world.calls
    assert [c for c in world.calls if c.startswith("edges:")] == [f"edges:{NS}:{PLANNING}"]
    assert run.counts["decisions_purged"] == 1


# Fails when the person's turns in a version below the head are read past the request's
# narrowing: a decision quoting the namesake the admin left in the document would go.
@pytest.mark.parametrize("narrowed", [False, True])
async def test_a_version_below_the_head_is_judged_by_the_names_the_request_keeps(
    world: World, narrowed: bool
) -> None:
    _said_below(world, names=["Ana"])
    hers, namesakes = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 2, 1), (namesakes, 2, 2)]
    edits = {NS: {PLANNING: ["Ana Ruiz"]}} if narrowed else None
    run = _from_preview(world, names=["Ana"], selection=edits)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_decisions(run)
    assert world.decisions() == ({hers.key} if narrowed else {hers.key, namesakes.key})


# Fails when a decision mined from a version below a head the saga rewrites is judged by
# the head's labels and words alone: there the person spoke under another label, tied to
# their email, in words the head no longer holds, and the turn the decision quotes is
# theirs in the map of the revision it cites, whatever the head's turn of that number is.
async def test_a_decision_from_a_version_below_a_head_that_still_holds_the_person_is_purged(
    world: World,
) -> None:
    earlier = "Friday works if the review lands before then"
    old = sw.timed(
        PLANNING,
        [("Ben Ode", DEMO, 0), ("A. Ruiz", earlier, 1_000)],
        (Participant("A. Ruiz", sw.EMAIL, ""), BEN),
        revision=1,
    )
    world.below_head(old)
    head = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)])
    world.add(head)
    world.preview(head)
    hers, his = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 1, 2), (his, 1, 1)]
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_decisions(run)
    assert world.decisions() == {hers.key}


def _quoted_below_a_listed_head(world: World, *, deleted: bool) -> tuple[Any, Any]:
    """PLANNING listed at its head, live or deleted, where Ana Ruiz says SHIP; in revision
    1 below it she spoke as "A. Ruiz", tied to her email, in turn 2, and Ben in turn 1.
    The decisions mined from revision 1: hers quotes turn 2, his turn 1."""
    earlier = "Friday works if the review lands before then"
    old = sw.timed(
        PLANNING,
        [("Ben Ode", DEMO, 0), ("A. Ruiz", earlier, 1_000)],
        (Participant("A. Ruiz", sw.EMAIL, ""), BEN),
        revision=1,
    )
    world.below_head(old)
    head = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)])
    world.add(head, deleted=deleted)
    world.preview()
    hers, his = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 1, 2), (his, 1, 1)]
    return hers, his


# Fails when `speaker.purge_versions` purges the versions below a head without judging the
# decisions mined from them: a saga whose `speaker.decisions` and `speaker.rewrite` a build
# that judged at the heads alone completed, resumed by this build at the purge, would leave
# the decision quoting the person in the version below, and the maps that tell it would go.
# The one quoting Ben there stays.
@pytest.mark.parametrize("deleted", [False, True])
async def test_the_version_purge_judges_the_decisions_below_a_head_first(
    world: World, deleted: bool
) -> None:
    hers, _his = _quoted_below_a_listed_head(world, deleted=deleted)
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    # The rewrite judges at the head alone, where she said nothing a decision quotes.
    assert world.decisions() == set() and world.purged_keys == []
    assert set(world.recorded("deleted" if deleted else "document", NS)) == {PLANNING}
    world.calls.clear()
    await speaker_saga.step_purge_versions(run)
    assert world.decisions() == {hers.key} and world.purged_keys == [[hers.key]]
    purge = f"purge_deleted:{PLANNING}" if deleted else f"purge_below:{PLANNING}"
    assert world.calls.index("purge_decisions") < world.calls.index(purge)
    assert (NS, PLANNING) not in world.versions
    assert run.counts["decisions_purged"] == 1


# Fails when a decision outside the reach that only the version purge finds goes uncounted,
# or one `speaker.decisions` counted already is counted again by the purge: it stays, and
# the receipt counts it once.
@pytest.mark.parametrize("decisions_step", [False, True])
async def test_a_decision_outside_the_reach_found_by_the_version_purge_is_counted_once(
    world: World, decisions_step: bool
) -> None:
    _quoted_below_a_listed_head(world, deleted=False)
    there = sw.decision("k9", PLANNING, ns="repo")
    world.mined[(NS, PLANNING)] = [(there, 1, 2)]
    world.stored_keys.add(there.key)
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    if decisions_step:
        await speaker_saga.step_decisions(run)
    await speaker_saga.step_rewrite(run)
    await speaker_saga.step_purge_versions(run)
    assert world.purged_keys == [] and there.key in world.stored_keys
    assert set(world.recorded(speaker_items.OUTSIDE)) == {speaker_items.key_text(there.key)}
    assert run.counts["decisions_outside_scope"] == 1


# Fails when a census that reopens `speaker.decisions` lowers `decisions_outside_scope`:
# the reopened step finds only what the version purge left, and the decision outside the
# reach that the purge found still stays and is counted.
async def test_a_reopened_decisions_step_keeps_the_outside_count(world: World) -> None:
    _quoted_below_a_listed_head(world, deleted=False)
    there = sw.decision("k9", PLANNING, ns="repo")
    world.mined[(NS, PLANNING)] = [(there, 1, 2)]
    world.stored_keys.add(there.key)
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    await speaker_saga.step_purge_versions(run)
    assert run.counts["decisions_outside_scope"] == 1
    await speaker_saga.step_decisions(run)
    assert there.key in world.stored_keys
    assert run.counts["decisions_outside_scope"] == 1


# Fails when the version purge takes a version before the decisions it judged there are
# recorded and purged: a run cut by a failed decision purge would leave the decision with
# no map left to tell it. Resumed, the step purges it and then the version, once each.
async def test_a_version_purge_cut_before_its_decision_purge_keeps_the_version(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    hers, _his = _quoted_below_a_listed_head(world, deleted=False)
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    purge = speaker_decisions.purge
    cut = [True]

    async def cut_once(org: str, keys: Sequence[MemoryKey], *, erasure_id: str) -> Any:
        if cut:
            cut.clear()
            raise RuntimeError("the decision purge was cut")
        return await purge(org, keys, erasure_id=erasure_id)

    monkeypatch.setattr(speaker_decisions, "purge", cut_once)
    with pytest.raises(RuntimeError, match="cut"):
        await speaker_saga.step_purge_versions(run)
    assert world.decisions() == {hers.key} and world.purged_keys == []
    assert (NS, PLANNING) in world.versions
    await speaker_saga.step_purge_versions(run)
    assert world.purged_keys == [[hers.key]]
    assert (NS, PLANNING) not in world.versions
    await speaker_saga.step_purge_versions(run)
    assert world.purged_keys == [[hers.key]]


# Fails when a version below a listed head is read by every name the request gives: there
# a speaker labelled "Ana" with no participant, whom the head the preview read shows as
# another person, is under a label the preview never showed, so a decision quoting that
# turn stays. One quoting the person's own label there goes.
async def test_a_version_below_a_listed_head_is_judged_by_the_labels_the_preview_showed(
    world: World,
) -> None:
    names = ["Ana Ruiz", "Ana"]
    world.below_head(
        sw.timed(
            PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ana", DEMO, 5_000), ("Ben Ode", DEMO, 9_000)]
        )
    )
    gomez = Participant("Ana Gomez", "gomez@acme.com", "")
    head = sw.timed(
        PLANNING,
        [("Ana Ruiz", SHIP, 1_000), ("Ana Gomez", DEMO, 5_000), ("Ben Ode", DEMO, 9_000)],
        (sw.ANA, gomez, BEN),
        revision=3,
    )
    world.add(head)
    world.preview(head, names=names)
    hers, namesakes = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 2, 1), (namesakes, 2, 2)]
    run = _from_preview(world, names=names)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_decisions(run)
    assert world.decisions() == {hers.key}


# Fails when a narrowing drops the person's ties to their email below the head: the admin
# unticked a namesake's "Ana", and the person, under a label the preview never showed but
# tied to their email in the version below, is still the person, so a decision quoting
# them there goes. One quoting the namesake there stays.
async def test_a_narrowing_keeps_the_persons_email_ties_in_a_version_below_the_head(
    world: World,
) -> None:
    earlier = "Friday works if the review lands before then"
    world.below_head(
        sw.timed(
            PLANNING,
            [("Ben Ode", DEMO, 0), ("A. Ruiz", earlier, 1_000), ("Ana", DEMO, 5_000)],
            (Participant("A. Ruiz", sw.EMAIL, ""), BEN),
            revision=1,
        )
    )
    head = sw.timed(
        PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ana", DEMO, 5_000), ("Ben Ode", DEMO, 9_000)]
    )
    world.add(head)
    world.preview(head, names=["Ana"])
    hers, namesakes = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 1, 2), (namesakes, 1, 3)]
    run = _from_preview(world, names=["Ana"], selection={NS: {PLANNING: ["Ana Ruiz"]}})
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_decisions(run)
    assert world.decisions() == {hers.key}


# Fails when a narrowing adds a label the preview did not match in the document: a
# hand-built request naming "Ana" there would have a namesake's turn under that name in a
# version below the head taken for the person's, and a decision quoting it purged.
async def test_a_narrowing_never_adds_a_label_the_preview_did_not_show(world: World) -> None:
    world.below_head(
        sw.timed(
            PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ana", DEMO, 5_000), ("Ben Ode", DEMO, 9_000)]
        )
    )
    head = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)], revision=3)
    world.add(head)
    world.preview(head, names=["Ana"])
    hers, namesakes = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 2, 1), (namesakes, 2, 2)]
    run = _from_preview(world, names=["Ana"], selection={NS: {PLANNING: ["Ana Ruiz", "Ana"]}})
    await speaker_saga.step_suppress(run)
    assert await run.selection(NS) == {PLANNING: (sm.label_hash(sw.ORG, "Ana Ruiz"),)}
    await speaker_saga.step_decisions(run)
    assert world.decisions() == {hers.key}


# Fails when a document found past the preview is followed by a name alone in a version
# below its head, alone there or beside a turn tied to the person's email: another person
# may share the name, so a decision quoting that turn stays. One quoting the turn tied to
# the email goes.
@pytest.mark.parametrize("beside", [False, True], ids=["name-alone", "beside-the-email"])
async def test_a_version_below_an_unlisted_head_is_never_followed_by_a_name_alone(
    world: World, beside: bool
) -> None:
    turns = [("Ana", DEMO, 5_000), ("Ben Ode", DEMO, 9_000)]
    if beside:
        world.below_head(sw.timed(STANDUP, [("Ana Ruiz", SHIP, 1_000), *turns], revision=1))
    else:
        world.below_head(sw.timed(STANDUP, turns, (BEN,), revision=1))
    world.add(sw.timed(STANDUP, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)]))
    world.preview(names=["Ana"])
    hers, namesakes = sw.decision("k1", STANDUP), sw.decision("k2", STANDUP)
    world.mined[(NS, STANDUP)] = [(namesakes, 1, 2 if beside else 1)]
    if beside:
        world.mined[(NS, STANDUP)].append((hers, 1, 1))
    run = _from_preview(world, names=["Ana"])
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_decisions(run)
    assert world.decisions() == ({hers.key} if beside else set())
    assert f"turn_maps:{STANDUP}@1" in world.calls


# Fails when the deleted pages of a scope namespace judge a listed document by its head
# alone: one whose head the source deleted, or which has no head left at all, keeps the
# version below that the person spoke in, and a decision quoting them there stays.
@pytest.mark.parametrize("head", ["deleted", "none"])
async def test_a_decision_quoting_the_person_below_a_deleted_or_missing_head_is_purged(
    world: World, head: str
) -> None:
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)])
    world.preview(said)
    world.below_head(said)
    if head == "deleted":
        world.add(sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=3), deleted=True)
    hers, his = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 2, 1), (his, 2, 2)]
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_decisions(run)
    assert world.decisions() == {hers.key}


# Fails when a document whose head no longer holds the person is left out of the naming
# judgement although a version below it holds their turns: asked to, the erasure also
# purges the decisions mined from it that name them without quoting.
@pytest.mark.parametrize("include", [False, True], ids=["quoting", "naming-too"])
async def test_a_document_the_person_left_has_its_naming_decisions_judged_by_the_request(
    world: World, include: bool
) -> None:
    _said_below(world)
    hers = sw.decision("k1", PLANNING)
    naming = sw.decision("k2", PLANNING, naming=True)
    world.mined[(NS, PLANNING)] = [(hers, 2, 1)]
    world.quoting[PLANNING] = [naming]
    run = _from_preview(world, include_naming=include)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_decisions(run)
    assert world.decisions() == ({hers.key, naming.key} if include else {hers.key})


# Fails when the rewrite loads a listed document again to judge it gone, or a resume judges
# a document the saga rewrote, whose head no longer holds the person, as erased.
async def test_the_rewrite_judges_a_removed_passage_from_the_head_it_loaded(
    world: World,
) -> None:
    _removed_since(world, held=True)
    interview = sw.meeting(INTERVIEW, [("Ben Ode", DEMO), ("Ana Ruiz", SHIP)])
    world.add(interview)
    world.preview(interview)
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    world.loads.clear()
    await speaker_saga.step_rewrite(run)
    assert world.rewritten == [INTERVIEW] and set(world.recorded("erased", NS)) == {PLANNING}
    assert sorted(world.loads).count(("current", PLANNING)) == 1
    world.rewritten.clear()
    await speaker_saga.step_rewrite(run)
    assert world.rewritten == [] and set(world.recorded("erased", NS)) == {PLANNING}
    assert world.recorded("already_removed", NS) == {}


# Fails when a listed document whose head lost the person's turns but keeps a title naming
# them is recorded gone as well as retitled or removed: the receipt would count it twice,
# and only on a first pass.
@pytest.mark.parametrize("head", ["live", "deleted"])
async def test_a_retitled_document_the_person_left_is_never_also_recorded_gone(
    world: World, head: str
) -> None:
    title = "Planning with Ana Ruiz"
    d = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)], title=title)
    world.add(d)
    world.preview(d, names=["Ana Ruiz"])
    world.add(
        sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), title=title, revision=3),
        deleted=head == "deleted",
    )
    if head == "deleted":
        del world.live[(NS, PLANNING)]
    world.copies[(NS, PLANNING)] = [d.text]
    run = _from_preview(world, names=["Ana Ruiz"], titles={NS: {PLANNING: "retitle"}})
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    written = "document" if head == "live" else "deleted"
    assert set(world.recorded(written, NS)) == {PLANNING}
    assert world.recorded("erased", NS) == world.recorded("already_removed", NS) == {}
    await speaker_saga.step_purge_versions(run)
    counted = "documents_rewritten" if head == "live" else "deleted_documents_purged"
    assert (run.counts[counted], run.counts["copies_purged"], run.counts["already_removed"]) == (
        1,
        0,
        0,
    )
    assert world.copies.get((NS, PLANNING)) is None


async def test_a_listed_document_with_no_head_left_is_purged_whole(world: World) -> None:
    d = _removed_since(world, held=True)
    del world.live[(NS, PLANNING)]
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    assert world.recorded("erased", NS)[PLANNING] == {"rev": 0, "deleted": False}
    await speaker_saga.step_purge_versions(run)
    assert f"purge_headless:{PLANNING}" in world.calls
    assert world.copies.get((NS, PLANNING)) is None and SHIP in d.text
    assert run.counts["copies_purged"] == 1


# Fails when the release takes an `erased` document by its head's turns: a deleted head or
# none at all holds none of the person's, so the hold's end would leave every copy below.
@pytest.mark.parametrize("head", ["deleted", "none"])
async def test_an_erased_document_held_at_the_purge_goes_once_its_hold_is_released(
    world: World, monkeypatch: pytest.MonkeyPatch, head: str
) -> None:
    d = _removed_since(world, held=True)
    last = world.live.pop((NS, PLANNING))
    if head == "deleted":
        world.add(last, deleted=True)
    scope = sw.stored(sw.request(preview_id=sw.PREVIEW_ID))
    run = sw.run_of(scope)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    assert world.recorded("erased", NS)[PLANNING]["deleted"] is (head == "deleted")
    world.holds[(NS, PLANNING)] = (7,)
    await speaker_saga.step_purge_versions(run)
    [wait] = world.waits
    assert world.copies[(NS, PLANNING)] == [d.text]

    async def entry(org: str, ns: str, entry_id: str) -> sm.SuppressionEntry | None:
        return sw.entry_of(scope) if entry_id == wait["suppression_entry"] else None

    monkeypatch.setattr(speaker_entries, "entry", entry)
    del world.holds[(NS, PLANNING)]
    rows = world.rows([PLANNING], wait["suppression_entry"])
    # No ReleaseLeft: the count read after the purge found no row left.
    await speaker_saga.erase_released(sw.ORG, NS, [PLANNING], erasure_id=sw.ERASURE_ID, rows=rows)
    assert world.copies.get((NS, PLANNING)) is None and (NS, PLANNING) not in world.gone


# Fails when the release removes whatever deleted head a document recorded `erased` has:
# while the hold kept it, the source wrote the address again and deleted the new
# document, which never named the person. Only the rows below it are the saga's.
async def test_a_released_erased_document_keeps_a_deleted_head_written_since(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _removed_since(world, held=True)
    last = world.live.pop((NS, PLANNING))
    world.add(last, deleted=True)
    scope = sw.stored(sw.request(preview_id=sw.PREVIEW_ID))
    run = sw.run_of(scope)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    world.holds[(NS, PLANNING)] = (7,)
    await speaker_saga.step_purge_versions(run)
    [wait] = world.waits
    world.below_head(world.gone.pop((NS, PLANNING)))
    again = sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=5)
    world.add(again, deleted=True)

    async def entry(org: str, ns: str, entry_id: str) -> sm.SuppressionEntry | None:
        return sw.entry_of(scope) if entry_id == wait["suppression_entry"] else None

    monkeypatch.setattr(speaker_entries, "entry", entry)
    del world.holds[(NS, PLANNING)]
    rows = world.rows([PLANNING], wait["suppression_entry"])
    await speaker_saga.erase_released(sw.ORG, NS, [PLANNING], erasure_id=sw.ERASURE_ID, rows=rows)
    assert world.gone[(NS, PLANNING)] == again and (NS, PLANNING) not in world.privacy
    assert world.copies.get((NS, PLANNING)) is None and world.below[(NS, PLANNING)] == 0


# Fails when the release purges an `erased` document with no head without reading the
# holds again: a hold placed after the release leg chose its waits would lose every copy.
async def test_an_erased_document_with_no_head_held_again_at_its_release_waits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = _removed_since(world, held=True)
    del world.live[(NS, PLANNING)]
    scope = sw.stored(sw.request(preview_id=sw.PREVIEW_ID))
    run = sw.run_of(scope)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    world.holds[(NS, PLANNING)] = (7,)
    await speaker_saga.step_purge_versions(run)
    [wait] = world.waits

    async def entry(org: str, ns: str, entry_id: str) -> sm.SuppressionEntry | None:
        return sw.entry_of(scope) if entry_id == wait["suppression_entry"] else None

    monkeypatch.setattr(speaker_entries, "entry", entry)
    world.holds[(NS, PLANNING)] = (8,)  # placed once the first hold's release was read
    rows = world.rows([PLANNING], wait["suppression_entry"])
    with pytest.raises(hold_waits.ReleaseLeft):
        await speaker_saga.erase_released(
            sw.ORG, NS, [PLANNING], erasure_id=sw.ERASURE_ID, rows=rows
        )
    assert world.copies[(NS, PLANNING)] == [d.text]
    assert f"purge_headless:{PLANNING}" not in world.calls


async def test_code_rows_lose_the_text_of_each_login_the_person_matched(world: World) -> None:
    world.logins = ("octo-ana",)
    run = _run(world, upstream_ids=[LOGIN], namespaces=[NS, "sales"])
    assert await speaker_saga.step_code_rows(run) == 2
    assert world.stripped == [(NS, ("octo-ana",)), ("sales", ("octo-ana",))]
    assert run.counts["code_rows_stripped"] == 2
    assert sm.CODE_HOST_KIND in run.detail["upstream_holders"]
    # Run again, the step strips the rows it finds and counts them.
    world.stripped.clear()
    await speaker_saga.step_code_rows(run)
    assert world.stripped == [(NS, ("octo-ana",)), ("sales", ("octo-ana",))]


# Fails when the strip or its census reads every scope namespace: only a history read from
# the code host names its authors by login, and an author of the same name in another
# history is another forge's account, which the preview never listed.
async def test_code_rows_are_stripped_and_counted_only_where_the_history_names_logins(
    world: World,
) -> None:
    world.logins = ("octo-ana",)
    world.code_hosted = (NS,)
    run = _run(world, upstream_ids=[LOGIN], namespaces=[NS, "sales"])
    assert await speaker_saga.step_code_rows(run) == 1
    assert world.stripped == [(NS, ("octo-ana",))]
    await speaker_saga.speaker_residue(run)
    assert world.code_counted == [(NS,)]


async def test_a_replay_strips_the_code_rows_again_without_counting_them(
    world: World,
) -> None:
    world.logins = ("octo-ana",)
    run = _run(world, upstream_ids=[LOGIN])
    await speaker_saga.step_code_rows(run)
    replay = _run(world, upstream_ids=[LOGIN])
    replay.replay = True
    replay.counts.update(run.counts)
    await speaker_saga.step_code_rows(replay)
    assert world.stripped == [(NS, ("octo-ana",))] * 2
    assert replay.counts["code_rows_stripped"] == run.counts["code_rows_stripped"] == 1


async def test_a_person_with_no_login_strips_no_code_row(world: World) -> None:
    world.logins = ("octo-ana",)
    run = _run(world)
    assert await speaker_saga.step_code_rows(run) == 0
    assert world.stripped == [] and run.counts.get("code_rows_stripped", 0) == 0
    assert sm.CODE_HOST_KIND not in run.detail.get("upstream_holders", [])


# Fails when a late or read-back decision outside a namespace admin's reach is dropped
# without a count: it stays, quoting the person, and the receipt must say so.
async def test_late_and_read_back_decisions_outside_the_reach_are_counted_not_purged(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    late_here, late_there = (NS, "extractor", "-", "-", "late"), ("ops", "x", "-", "-", "l2")
    back_here, back_there = (NS, "extractor", "-", "-", "back"), ("sales", "x", "-", "-", "b2")
    world.late[NS] = [(late_here, PLANNING, 2), (late_there, PLANNING, 2)]
    world.logins = ("octo-ana",)
    cited: list[list[str]] = []

    async def authored_changes(org: str, ns: str, logins: Any, **kw: Any) -> list[int]:
        return [41] if kw["after"] == 0 else []

    async def read_back(org: str, ns: str, uris: list[str]) -> list[Any]:
        cited.append(uris)
        return [back_here, back_there]

    monkeypatch.setattr(speaker_saga.person_rows, "citation_repositories", lambda org: {NS: "a/b"})
    monkeypatch.setattr(speaker_saga.speaker_code_rows, "authored_changes", authored_changes)
    monkeypatch.setattr(speaker_saga.speaker_decisions, "read_back", read_back)
    run = _run(world, upstream_ids=[LOGIN])
    await _recorded_planning(run)
    await speaker_saga.step_decisions(run)
    assert world.decisions() == {late_here, back_here} and len(cited) == 1
    assert run.counts["decisions_outside_scope"] == 2


def test_a_decision_in_an_included_mirror_is_in_a_namespace_admins_reach() -> None:
    scope = sw.run_of(
        sw.stored(sw.request(mirrors={MIRROR: "include", OTHER_MIRROR: "leave"}))
    ).scope
    namespaces = (NS, MIRROR, OTHER_MIRROR, "sales")
    assert {ns for ns in namespaces if in_reach(scope, ns)} == {NS, MIRROR}


# Fails when a version purge run after the saga's items ended rebuilds the receipt's counts
# or its mirror line from what is left: with every item kind gone it reads nothing, and the
# receipt keeps at least what the earlier run reported.
async def test_a_version_purge_after_the_items_ended_keeps_every_count(world: World) -> None:
    copy = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], ns=MIRROR)
    world.add(_planning(), copy)
    world.preview(_planning())
    world.live_mirrors = {NS: MIRROR}
    d = sw.decision("k1", PLANNING)
    world.quoting[PLANNING] = [d]
    world.stored_keys.add(d.key)
    run = _from_preview(world, mirrors={MIRROR: "include"})
    await _all_steps(run)
    counts, lines = dict(run.counts), dict(run.detail["mirror_lines"])
    assert (counts["documents_rewritten"], counts["decisions_purged"]) == (1, 1)
    assert lines == {MIRROR: 1}
    world.item_store.clear()
    await speaker_saga.step_purge_versions(run)
    assert run.counts == counts and run.detail["mirror_lines"] == lines


@pytest.mark.parametrize("choice", ["include", "leave"])
async def test_an_included_mirror_line_is_erased_and_a_left_one_untouched(
    world: World, choice: str
) -> None:
    copy = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], ns=MIRROR)
    world.add(_planning(), copy)
    world.preview(_planning())
    world.live_mirrors = {NS: MIRROR}
    run = _from_preview(world, mirrors={MIRROR: choice})
    await _all_steps(run)
    # The entry is the scope's: the mirror's writes are kept out by their home's.
    assert {ns for ns, _id in world.entries} == {NS}
    assert SHIP not in world.head(PLANNING).text
    assert (SHIP in world.head(PLANNING, ns=MIRROR).text) is (choice == "leave")
    assert run.counts["documents_rewritten"] == 1
    assert run.detail.get("mirror_lines") == ({MIRROR: 1} if choice == "include" else None)
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when a held copy in an included mirror waits on an entry of the mirror, which holds
# none: its release finds no entry and marks the wait done with the person's turns left.
async def test_a_held_copy_in_an_included_mirror_is_erased_once_its_hold_is_released(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], ns=MIRROR)
    world.add(_planning(), copy)
    world.preview(_planning())
    world.live_mirrors = {NS: MIRROR}
    world.holds[(MIRROR, PLANNING)] = (7,)
    scope = sw.stored(sw.request(preview_id=sw.PREVIEW_ID, mirrors={MIRROR: "include"}))
    run = sw.run_of(scope)
    await _all_steps(run)
    home = speaker_entries.entry_id_of(sw.ERASURE_ID, NS)
    [wait] = world.waits
    assert (wait["namespace"], wait["suppression_entry"]) == (MIRROR, home)
    assert world.entries[(NS, home)]["decision_reach"] == (NS, MIRROR)
    assert SHIP in world.head(PLANNING, ns=MIRROR).text

    async def entry(org: str, ns: str, entry_id: str) -> sm.SuppressionEntry | None:
        return sw.entry_of(scope) if (ns, entry_id) == (NS, home) else None

    monkeypatch.setattr(speaker_entries, "entry", entry)
    del world.holds[(MIRROR, PLANNING)]
    rows = world.rows([PLANNING], wait["suppression_entry"])
    await speaker_saga.erase_released(
        sw.ORG, MIRROR, [PLANNING], erasure_id=sw.ERASURE_ID, rows=rows
    )
    assert SHIP not in world.head(PLANNING, ns=MIRROR).text
    assert DEMO in world.head(PLANNING, ns=MIRROR).text


async def test_the_census_reads_a_held_copy_in_an_included_mirror_by_its_wait_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy a hold covers in an included mirror, whose documents the census reads from
    the versions alone, is listed `held` there with a wait row in the mirror: the census
    reads the wait rows of the mirror for it, counts nothing of it while the row names it,
    and her turn and her participant in the copy's head where none does."""
    copy = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], ns=MIRROR)
    world.add(_planning(), copy)
    world.preview(_planning())
    world.live_mirrors = {NS: MIRROR}
    world.holds[(MIRROR, PLANNING)] = (7,)
    run = _from_preview(world, mirrors={MIRROR: "include"})
    await _all_steps(run)
    assert set(world.recorded("held", MIRROR)) == {PLANNING}
    assert PLANNING in world.wait_rows
    asked = _wait_row_reads(world, monkeypatch)
    assert await speaker_saga.speaker_residue(run) == {}
    # The copy is listed in the mirror alone, so the wait rows are read there alone.
    assert asked == [(sw.ORG, MIRROR, sw.ERASURE_ID, [PLANNING])]
    world.wait_rows.clear()
    assert await speaker_saga.speaker_residue(run) == {"loom.discussion_turns": 2}


# ---- an included mirror's versions below the head ----


def _mirror_copy_left(world: World, head: str) -> Any:
    """PLANNING in MIRROR: a version naming Ana below a head without her, live or deleted
    (the source edited or deleted it after the preview), or with no head left at all; the
    scope's namespace previewed with nothing listed, MIRROR its live mirror."""
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)], ns=MIRROR)
    world.below_head(said)
    if head != "none":
        left = sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=3, ns=MIRROR)
        world.add(left, deleted=head == "deleted")
    world.preview()
    world.live_mirrors = {NS: MIRROR}
    return said


async def _all_but_the_purge(run: speaker_saga.SpeakerRun) -> None:
    for name, step in speaker_saga.SPEAKER_STEPS:
        if name != "speaker.purge_versions":
            await step(run)


# Fails when an included mirror is read by its heads alone: a head the source edited or
# deleted after the preview hides the version below it that still holds the person's
# words, which the purge, the mirror line and the census then all miss.
@pytest.mark.parametrize("head", ["live", "deleted", "none"])
async def test_a_mirror_version_below_a_head_that_left_the_person_is_purged_and_counted(
    world: World, head: str
) -> None:
    _mirror_copy_left(world, head)
    run = _from_preview(world, mirrors={MIRROR: "include"})
    await _all_but_the_purge(run)
    assert world.rewritten == []
    value: dict[str, Any] = {"rev": 0 if head == "none" else 3, "deleted": head == "deleted"}
    if head == "deleted":
        value["doc_id"] = f"d-3-{PLANNING}"
    assert world.recorded("erased", MIRROR) == {PLANNING: value}
    # The census passes only once the purge took the version.
    left = {"versions:loom.documents" if head == "deleted" else "versions:loom.chunks": 1}
    assert await speaker_saga.speaker_residue(run) == left
    await speaker_saga.step_purge_versions(run)
    purge = {"live": "purge_below", "deleted": "purge_deleted", "none": "purge_headless"}[head]
    assert f"{purge}:{PLANNING}" in world.calls
    assert (MIRROR, PLANNING) not in world.versions and (MIRROR, PLANNING) not in world.copies
    assert ((MIRROR, PLANNING) in world.live) is (head == "live")  # a live head stays
    assert (MIRROR, PLANNING) not in world.gone  # a deleted one goes whole
    assert run.detail["mirror_lines"] == {MIRROR: 1}
    assert run.counts["copies_purged"] == 0  # the scope's counts hold none of the mirror's
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when `speaker.decisions` reads an included mirror by its heads alone, or judges a
# decision there by the head's turns: one mined from the version below a head the source
# edited or deleted, or below no head at all, quoting the person there, would stay.
@pytest.mark.parametrize("head", ["live", "deleted", "none"])
async def test_a_decision_quoting_the_person_in_a_mirror_version_below_the_head_is_purged(
    world: World, head: str
) -> None:
    _mirror_copy_left(world, head)
    hers, his = sw.decision("k1", PLANNING, ns=MIRROR), sw.decision("k2", PLANNING, ns=MIRROR)
    world.mined[(MIRROR, PLANNING)] = [(hers, 2, 1), (his, 2, 2)]
    run = _from_preview(world, mirrors={MIRROR: "include"})
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_decisions(run)
    assert world.decisions() == {hers.key}
    assert world.purged_keys == [[hers.key]]


# Fails when the census reads an included mirror by its heads alone: a run that stopped
# before recording the version below would complete with the person's words stored.
async def test_the_census_counts_a_mirror_version_no_step_recorded_and_reopens_its_step(
    world: World,
) -> None:
    _mirror_copy_left(world, "live")
    run = _from_preview(world, mirrors={MIRROR: "include"})
    await speaker_saga.step_suppress(run)
    residue = await speaker_saga.speaker_residue(run)
    assert residue == {"loom.discussion_turns": 1}
    assert census.steps_to_reopen(residue, "speaker") == {"speaker.rewrite"}
    await speaker_saga.step_rewrite(run)
    residue = await speaker_saga.speaker_residue(run)
    assert residue == {"versions:loom.chunks": 1}
    assert census.steps_to_reopen(residue, "speaker") == {"speaker.purge_versions"}
    await speaker_saga.step_purge_versions(run)
    assert await speaker_saga.speaker_residue(run) == {}


async def _resume_until_clean(run: speaker_saga.SpeakerRun, tries: int = 4) -> list[dict]:
    """The censuses of a saga resumed until one finds nothing, each resume running in
    order the steps the last census reopens (`census.steps_to_reopen`): every residue
    read, the last one empty unless `tries` ran out."""
    seen: list[dict] = []
    for _ in range(tries):
        residue = await speaker_saga.speaker_residue(run)
        seen.append(residue)
        if not residue:
            break
        reopen = census.steps_to_reopen(residue, "speaker")
        for name, step in speaker_saga.SPEAKER_STEPS:
            if name in reopen:
                await step(run)
    return seen


# Fails when a mirror document a step records `erased` once `speaker.purge_versions`
# completed is not erased by the resumes the census reopens: its census key must reopen
# the step that purges it, and under a deleted head, which only that step's removal
# record keeps from a restore, a key that reopened the rewrite alone would fail every
# resume on the same count. S6a can find such a document only at the census.
@pytest.mark.parametrize("head", ["live", "deleted", "none"])
async def test_a_mirror_document_recorded_after_the_purge_is_erased_by_the_resumes(
    world: World, head: str
) -> None:
    world.preview()
    world.live_mirrors = {NS: MIRROR}
    run = _from_preview(world, mirrors={MIRROR: "include"})
    await _all_steps(run)
    assert await speaker_saga.speaker_residue(run) == {}
    _mirror_copy_left(world, head)
    seen = await _resume_until_clean(run)
    purge = {"versions:loom.documents": 1} if head == "deleted" else {"versions:loom.chunks": 1}
    assert seen == [{"loom.discussion_turns": 1}, purge, {}]
    assert (MIRROR, PLANNING) not in world.versions
    if head == "deleted":
        assert (MIRROR, PLANNING) not in world.gone and (MIRROR, PLANNING) in world.privacy


# Fails when a mirror document the person never spoke in, at its head or below it, is
# recorded, purged or counted on the line.
async def test_a_mirror_document_that_never_named_the_person_is_untouched(world: World) -> None:
    old = sw.timed(STANDUP, [("Ben Ode", DEMO, 9_000)], (BEN,), ns=MIRROR)
    world.below_head(old)
    world.add(sw.timed(STANDUP, [("Ben Ode", SHIP, 9_000)], (BEN,), revision=3, ns=MIRROR))
    _mirror_copy_left(world, "live")
    run = _from_preview(world, mirrors={MIRROR: "include"})
    await _all_steps(run)
    assert set(world.recorded("erased", MIRROR)) == {PLANNING}
    assert not any(STANDUP in call for call in world.calls)
    assert world.versions[(MIRROR, STANDUP)] == [old] and world.below[(MIRROR, STANDUP)] == 1
    assert world.head(STANDUP, ns=MIRROR).row.revision == 3
    assert run.detail["mirror_lines"] == {MIRROR: 1}
    assert await speaker_saga.speaker_residue(run) == {}


# ---- versions below the head in a scope namespace ----


def _scope_copy_left(world: World, head: str) -> Any:
    """PLANNING in NS: a version naming Ana by her email below a head without her, live or
    deleted (the source edited or deleted it before the preview, which so lists nothing),
    or with no head left at all."""
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)])
    world.below_head(said)
    if head != "none":
        left = sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=3)
        world.add(left, deleted=head == "deleted")
    world.preview()
    return said


# Fails when a scope namespace is read by its heads alone: a document whose head stopped
# naming the person before the preview is not listed, and the version below it that still
# holds the person's words is left by the rewrite, the purge and the census.
@pytest.mark.parametrize("head", ["live", "deleted", "none"])
async def test_a_version_below_a_head_that_left_the_person_before_the_preview_is_purged(
    world: World, head: str
) -> None:
    _scope_copy_left(world, head)
    run = _from_preview(world)
    await _all_but_the_purge(run)
    assert world.rewritten == []
    value: dict[str, Any] = {"rev": 0 if head == "none" else 3, "deleted": head == "deleted"}
    if head == "deleted":
        value["doc_id"] = f"d-3-{PLANNING}"
    assert world.recorded("erased", NS) == {PLANNING: value}
    # The census passes only once the purge took the version.
    left = {"versions:loom.documents" if head == "deleted" else "versions:loom.chunks": 1}
    assert await speaker_saga.speaker_residue(run) == left
    await speaker_saga.step_purge_versions(run)
    purge = {"live": "purge_below", "deleted": "purge_deleted", "none": "purge_headless"}[head]
    assert f"{purge}:{PLANNING}" in world.calls
    assert (NS, PLANNING) not in world.versions and (NS, PLANNING) not in world.copies
    assert ((NS, PLANNING) in world.live) is (head == "live")  # a live head stays
    assert (NS, PLANNING) not in world.gone  # a deleted one goes whole
    assert run.counts["copies_purged"] == 1
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when `speaker.decisions` reads a scope namespace by its heads alone: a decision
# mined from the version below a head that left the person before the preview, or below
# no head at all, quoting the person there, would stay.
@pytest.mark.parametrize("head", ["live", "deleted", "none"])
async def test_a_decision_quoting_the_person_below_a_head_the_preview_did_not_list_is_purged(
    world: World, head: str
) -> None:
    _scope_copy_left(world, head)
    hers, his = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 2, 1), (his, 2, 2)]
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_decisions(run)
    assert world.decisions() == {hers.key}
    assert world.purged_keys == [[hers.key]]


# Fails when the census reads a scope namespace by its heads alone: a run whose rewrite
# did not record the version below (one a build before this ran) would complete with the
# person's words stored.
async def test_the_census_counts_a_scope_version_no_step_recorded_and_reopens_its_step(
    world: World,
) -> None:
    _scope_copy_left(world, "live")
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    residue = await speaker_saga.speaker_residue(run)
    assert residue == {"loom.discussion_turns": 1}
    assert census.steps_to_reopen(residue, "speaker") == {"speaker.rewrite"}
    await speaker_saga.step_rewrite(run)
    residue = await speaker_saga.speaker_residue(run)
    assert residue == {"versions:loom.chunks": 1}
    assert census.steps_to_reopen(residue, "speaker") == {"speaker.purge_versions"}
    await speaker_saga.step_purge_versions(run)
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when `speaker.rewrite` records `erased` a document found past the preview before
# it judges the decisions mined from its versions: in a saga a build N-1 stored, N-1's
# `speaker.decisions` read heads alone and never found the document, and N-1 may run
# `speaker.purge_versions` after this step and purge those versions unjudged. A census
# reopens only the rewrite, never `speaker.decisions`. One quoting another speaker there
# stays, and the purge finds nothing more.
@pytest.mark.parametrize("head", ["live", "deleted", "none"])
async def test_a_document_is_recorded_erased_only_once_its_decisions_are_purged(
    world: World, head: str
) -> None:
    _scope_copy_left(world, head)
    hers, his = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 2, 1), (his, 2, 2)]
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    if head == "live":
        residue = await speaker_saga.speaker_residue(run)
        assert census.steps_to_reopen(residue, "speaker") == {"speaker.rewrite"}
    await speaker_saga.step_rewrite(run)
    assert set(world.recorded("erased", NS)) == {PLANNING}
    assert world.decisions() == {hers.key} and world.purged_keys == [[hers.key]]
    await speaker_saga.step_purge_versions(run)
    assert world.purged_keys == [[hers.key]]
    assert (NS, PLANNING) not in world.versions


# Fails when `speaker.purge_versions` purges a deleted document recorded `erased` without
# judging every version of it first: written over between the read of its head and its
# removal, the address keeps the new head and loses every row below it, the version where
# the person spoke included. A decision mined from that version after the rewrite (one
# this run never judged) goes before the rows, and the one quoting Ben stays.
async def test_an_erased_deleted_document_written_over_since_has_its_decisions_judged_first(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope_copy_left(world, "deleted")
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    assert world.recorded("erased", NS)[PLANNING]["deleted"] is True
    hers, his = sw.decision("k1", PLANNING), sw.decision("k2", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 2, 1), (his, 2, 2)]
    remove = speaker_documents.remove_deleted

    async def written_over(org: str, ns: str, docs: Any, **kw: Any) -> Any:
        world.below_head(world.gone.pop((ns, PLANNING)))
        world.add(sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=4))
        return await remove(org, ns, docs, **kw)

    monkeypatch.setattr(speaker_documents, "remove_deleted", written_over)
    world.calls.clear()
    await speaker_saga.step_purge_versions(run)
    assert world.decisions() == {hers.key} and world.purged_keys == [[hers.key]]
    assert world.calls.index("purge_decisions") < world.calls.index(f"purge_below:{PLANNING}")
    assert (NS, PLANNING) not in world.versions
    assert world.head(PLANNING).row.revision == 4


# Fails when a rewrite cut before the decision purge has recorded the document `erased`:
# a resume skips a recorded document, so its decisions would wait for this build's purge
# alone. Resumed, the step purges the decision, then records the document.
async def test_a_rewrite_cut_before_its_decision_purge_records_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope_copy_left(world, "live")
    hers = sw.decision("k1", PLANNING)
    world.mined[(NS, PLANNING)] = [(hers, 2, 1)]
    run = _from_preview(world)
    await speaker_saga.step_suppress(run)
    purge = speaker_decisions.purge
    cut = [True]

    async def cut_once(org: str, keys: Sequence[MemoryKey], *, erasure_id: str) -> Any:
        if cut:
            cut.clear()
            raise RuntimeError("the decision purge was cut")
        return await purge(org, keys, erasure_id=erasure_id)

    monkeypatch.setattr(speaker_decisions, "purge", cut_once)
    with pytest.raises(RuntimeError, match="cut"):
        await speaker_saga.step_rewrite(run)
    assert world.recorded("erased", NS) == {} and world.purged_keys == []
    await speaker_saga.step_rewrite(run)
    assert set(world.recorded("erased", NS)) == {PLANNING}
    assert world.purged_keys == [[hers.key]]


# Fails when a head that names the person by a name alone is rewritten, or when the
# version below it that names them by email is kept: the head stays, since another person
# may share the name, and only the rows below it go.
async def test_a_head_naming_the_person_by_name_alone_has_the_version_below_purged(
    world: World,
) -> None:
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)])
    world.below_head(said)
    head = sw.timed(
        PLANNING,
        [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)],
        (Participant("Ana Ruiz", "", ""), BEN),
        revision=3,
    )
    world.add(head)
    world.preview()
    run = _from_preview(world, names=["Ana Ruiz"])
    assert speaker_saga.plan_document(run, NS, head, {}) is None
    await _all_steps(run)
    assert world.rewritten == []
    assert world.recorded("erased", NS) == {PLANNING: {"rev": 3, "deleted": False}}
    assert (NS, PLANNING) not in world.versions
    assert world.head(PLANNING).text == head.text
    assert run.counts["copies_purged"] == 1
    # Erased below its head, it is no name-alone match left unerased.
    assert run.counts["name_only_not_erased"] == 0
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when the count of name-alone matches leaves out the documents recorded `erased`
# before it reads the pending heads: a head with no map of speaker keys is found only
# there, and erased below its head it is no name-alone match left unerased either.
async def test_a_pending_head_recorded_erased_is_no_name_alone_match(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)])
    world.below_head(said)
    head = sw.timed(
        PLANNING,
        [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)],
        (Participant("Ana Ruiz", "", ""), BEN),
        revision=3,
    )
    world.add(head)
    world.preview()
    by_hash = speaker_documents.matching_by_hash

    async def no_name_keys(org: str, ns: str, person: Any, *, name_only: bool, **kw: Any) -> Any:
        return [] if name_only else await by_hash(org, ns, person, name_only=False, **kw)

    async def pending(org: str, ns: str, *, limit: int) -> list[Pending]:
        return [Pending(PLANNING, 3, False)] if ns == NS else []

    monkeypatch.setattr(speaker_documents, "matching_by_hash", no_name_keys)
    monkeypatch.setattr(speaker_documents, "pending_uris", pending)
    run = _from_preview(world, names=["Ana Ruiz"])
    await speaker_saga.step_suppress(run)
    await speaker_saga.step_rewrite(run)
    assert world.recorded("erased", NS) == {PLANNING: {"rev": 3, "deleted": False}}
    assert run.counts["name_only_not_erased"] == 0


# Fails when a hold changes what becomes of a scope document whose head names the person
# by a name alone: the saga keeps that head and records the document `erased`, so the
# release of its hold keeps it too, live or deleted, and purges only the version below
# that names them by email.
@pytest.mark.parametrize("head", ["live", "deleted"])
async def test_a_held_head_naming_the_person_by_name_alone_is_kept_on_release(
    world: World, monkeypatch: pytest.MonkeyPatch, head: str
) -> None:
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)])
    world.below_head(said)
    named = sw.timed(
        PLANNING,
        [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)],
        (Participant("Ana Ruiz", "", ""), BEN),
        revision=3,
    )
    world.add(named, deleted=head == "deleted")
    world.preview()
    scope = sw.stored(sw.request(preview_id=sw.PREVIEW_ID, names=["Ana Ruiz"]))
    run = sw.run_of(scope)
    await _all_but_the_purge(run)
    assert world.recorded("erased", NS) == {PLANNING: {"rev": 3, "deleted": False}}
    world.holds[(NS, PLANNING)] = (7,)
    await speaker_saga.step_purge_versions(run)
    [wait] = world.waits
    assert world.copies[(NS, PLANNING)] == [said.text]

    async def entry(org: str, ns: str, entry_id: str) -> sm.SuppressionEntry | None:
        return sw.entry_of(scope) if entry_id == wait["suppression_entry"] else None

    monkeypatch.setattr(speaker_entries, "entry", entry)
    del world.holds[(NS, PLANNING)]
    rows = world.rows([PLANNING], wait["suppression_entry"])
    await speaker_saga.erase_released(sw.ORG, NS, [PLANNING], erasure_id=sw.ERASURE_ID, rows=rows)
    assert world.rewritten == []
    if head == "live":
        assert world.head(PLANNING).text == named.text
    else:
        assert world.gone[(NS, PLANNING)] == named
    assert (NS, PLANNING) not in world.privacy
    assert (NS, PLANNING) not in world.copies and (NS, PLANNING) not in world.versions


# Fails when a version that names the person by a name alone, which another person may
# share, finds a document the preview did not list.
async def test_a_version_naming_the_person_by_name_alone_is_never_followed(
    world: World,
) -> None:
    said = sw.timed(
        STANDUP,
        [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)],
        (Participant("Ana Ruiz", "", ""), BEN),
    )
    world.below_head(said)
    world.add(sw.timed(STANDUP, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=3))
    world.mined[(NS, STANDUP)] = [(sw.decision("k1", STANDUP), 2, 1)]
    world.preview()
    run = _from_preview(world, names=["Ana Ruiz"])
    await _all_steps(run)
    assert world.recorded("erased", NS) == {} and world.decisions() == set()
    assert world.versions[(NS, STANDUP)] == [said]
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when a document the request left out is followed to the versions below its head.
async def test_a_document_the_request_left_out_keeps_the_versions_below_its_head(
    world: World,
) -> None:
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)])
    world.below_head(said)
    head = sw.timed(PLANNING, [("Ana Ruiz", DEMO, 1_000), ("Ben Ode", SHIP, 9_000)], revision=3)
    world.add(head)
    world.mined[(NS, PLANNING)] = [(sw.decision("k1", PLANNING), 2, 1)]
    world.preview(head)
    run = _from_preview(world, selection={NS: {PLANNING: []}})
    await _all_steps(run)
    assert world.rewritten == [] and world.recorded("erased", NS) == {}
    assert world.decisions() == set()
    assert world.versions[(NS, PLANNING)] == [said]
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when a receipt field reads other than what the saga did: the scope's counts, the
# mirror line's count of every document erased there, a version purged below a head
# included, and the fixed words.
async def test_the_receipt_reads_back_every_field_of_a_saga_with_a_mirror(world: World) -> None:
    world.add(_planning())
    world.preview(_planning())
    _mirror_copy_left(world, "live")
    world.preview(_planning())
    world.add(sw.meeting(INTERVIEW, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], ns=MIRROR))
    req = sw.request(preview_id=sw.PREVIEW_ID, mirrors={MIRROR: "include", OTHER_MIRROR: "leave"})
    scope = sw.stored(req)
    detail = json.loads(speaker_saga.registered_detail(None, "scope"))
    run = sw.run_of(scope, detail=detail)
    await _all_steps(run)
    assert await speaker_saga.speaker_residue(run) == {}
    row = {"detail": json.dumps(run.detail)}
    out = ErasureStatusOutput(found=True, erasure_id=sw.ERASURE_ID)
    stored = handlers._detail_of(row)
    handlers._set_speaker_counts(out, handlers._detail_counts(stored))
    handlers._set_speaker_receipt(out, read_speaker_scope(scope), stored, None)
    fields = (*handlers._SPEAKER_COUNTS, "left_out", "matched_ids", "mirror_lines")
    fields += ("upstream_holders", "held_outside", "unattributed", "scope_sentence")
    assert out.model_dump(include=set(fields)) == {
        "documents_rewritten": 1,
        "turns_removed": 1,
        "titles_rewritten": 0,
        "titles_kept": 0,
        "decisions_purged": 0,
        "decisions_person_removed": 0,
        "decisions_outside_scope": 0,
        "found_after_preview": 0,
        "name_only_not_erased": 0,
        "deleted_documents_purged": 0,
        "copies_purged": 0,
        "already_removed": 0,
        "code_rows_stripped": 0,
        "left_out": 0,
        "matched_ids": [],
        # INTERVIEW's head rewritten, PLANNING's version below its head purged
        "mirror_lines": [
            {"code": MIRROR, "choice": "include", "count": 2, "derived": None},
            {"code": OTHER_MIRROR, "choice": "leave", "count": None, "derived": None},
        ],
        "upstream_holders": ["recording"],
        "held_outside": list(HELD_OUTSIDE),
        "unattributed": UNATTRIBUTED_CLAUSE,
        "scope_sentence": SCOPE_SENTENCES[detail["view"]],
    }
    assert world.recorded("document", MIRROR).keys() == {INTERVIEW}
    assert world.recorded("erased", MIRROR).keys() == {PLANNING}


# Fails when the census leaves out a mirror document the saga recorded once a later write
# stores a head that names the person there: the records' own counts read only the rows
# below the head or of the document removed, a new document deleted at once included, so
# the saga would complete with the person's words in the head. Or when the mirror line
# then counts the document under both of its records. Or, for a document recorded
# `erased` with its deleted head (`erased:deleted`), when the purge run again removes the
# address by that record: the removal takes the new head, tombstoning the rewritten one,
# and its record of the address then names the new document, so the purge of the one
# recorded never finds a record and the step waits forever.
@pytest.mark.parametrize(
    ("recorded", "head"),
    [
        ("erased", "live"),
        ("erased", "deleted"),
        ("erased:deleted", "live"),
        ("erased:deleted", "deleted"),
        ("deleted", "live"),
        ("deleted", "deleted"),
        ("document", "deleted"),
    ],
)
async def test_a_head_written_since_that_names_the_person_at_a_recorded_mirror_document_is_counted(
    world: World, recorded: str, head: str
) -> None:
    recorded, _, copy_head = recorded.partition(":")
    if recorded == "erased":
        _mirror_copy_left(world, copy_head or "live")
    else:
        said = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], ns=MIRROR)
        world.add(said, deleted=recorded == "deleted")
        world.preview()
        world.live_mirrors = {NS: MIRROR}
    run = _from_preview(world, mirrors={MIRROR: "include"})
    await _all_steps(run)
    assert set(world.recorded(recorded, MIRROR)) == {PLANNING}
    assert run.detail["mirror_lines"] == {MIRROR: 1}
    assert await speaker_saga.speaker_residue(run) == {}
    # The source writes the document again, a new one, Ana speaking, live or deleted at
    # once.
    world.live.pop((MIRROR, PLANNING), None)
    again = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)], revision=5, ns=MIRROR)
    world.add(again, deleted=head == "deleted")
    residue = await speaker_saga.speaker_residue(run)
    left = {"loom.documents": 1} if head == "deleted" else {"loom.discussion_turns": 2}
    assert residue == left
    assert census.steps_to_reopen(residue, "speaker") == {"speaker.rewrite"}
    await speaker_saga.step_rewrite(run)
    await speaker_saga.step_purge_versions(run)
    assert await speaker_saga.speaker_residue(run) == {}
    if head == "live":
        assert SHIP not in world.head(PLANNING, ns=MIRROR).text  # rewritten, not removed
    else:
        assert (MIRROR, PLANNING) not in world.gone
        assert world.recorded("deleted", MIRROR)[PLANNING]["doc_id"] == again.row.doc_id
    assert run.detail["mirror_lines"] == {MIRROR: 1}  # one document, once


# Fails when the purge and the census read an address recorded `erased` with its deleted
# head by that record alone: the source wrote the address again since, a version naming
# the person below a head that does not. The census reads only the document removed, and
# the purge it reopens tombstones the new head, then finds no record of the document
# recorded and waits forever.
async def test_a_document_written_since_over_a_removed_mirror_document_is_kept(
    world: World,
) -> None:
    _mirror_copy_left(world, "deleted")
    run = _from_preview(world, mirrors={MIRROR: "include"})
    await _all_steps(run)
    assert world.recorded("erased", MIRROR)[PLANNING]["deleted"] is True
    assert await speaker_saga.speaker_residue(run) == {}
    # A new document: Ana in its first version, Ben alone in its head.
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000)], revision=4, ns=MIRROR)
    world.below_head(said)
    again = sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=5, ns=MIRROR)
    world.add(again)
    assert await speaker_saga.speaker_residue(run) == {"versions:loom.chunks": 1}
    await speaker_saga.step_purge_versions(run)
    assert world.head(PLANNING, ns=MIRROR) == again and (MIRROR, PLANNING) not in world.gone
    assert (MIRROR, PLANNING) not in world.versions
    assert world.privacy[(MIRROR, PLANNING)] == f"d-3-{PLANNING}"
    assert run.detail["mirror_lines"] == {MIRROR: 1}
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when a scope namespace's census skips a deleted document at an address the saga
# recorded `deleted`: the source wrote the address again and deleted the new document
# while it still names the person, which `deleted_residue` reads as a write after the
# removal.
async def test_a_new_deleted_document_at_an_address_recorded_deleted_is_counted(
    world: World,
) -> None:
    world.add(_planning(), deleted=True)
    run = _run(world, selection=_selected(PLANNING))
    await _all_steps(run)
    assert await speaker_saga.speaker_residue(run) == {}
    again = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)], revision=5)
    world.add(again, deleted=True)
    assert await speaker_saga.speaker_residue(run) == {"loom.documents": 1}
    await speaker_saga.step_rewrite(run)
    await speaker_saga.step_purge_versions(run)
    assert (NS, PLANNING) not in world.gone
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when the census skips a deleted document found since whose head names the person
# in its title alone: `speaker.rewrite` removes such a head for good, since its plan
# writes a neutral title and a new live revision would undelete it, so the census counts
# it and reopens that step.
async def test_a_new_deleted_document_titled_by_the_person_is_counted(world: World) -> None:
    world.add(_planning(), deleted=True)
    run = _run(world, selection=_selected(PLANNING), names=["Ana Ruiz"], retitle_later=True)
    await _all_steps(run)
    assert await speaker_saga.speaker_residue(run) == {}
    again = sw.meeting(PLANNING, [("Ben Ode", DEMO)], (BEN,), title="1:1 Ana Ruiz", revision=5)
    world.add(again, deleted=True)
    residue = await speaker_saga.speaker_residue(run)
    assert residue == {"loom.documents": 1}
    assert census.steps_to_reopen(residue, "speaker") == {"speaker.rewrite"}
    await speaker_saga.step_rewrite(run)
    await speaker_saga.step_purge_versions(run)
    assert (NS, PLANNING) not in world.gone
    assert world.privacy[(NS, PLANNING)] == again.row.doc_id
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when a scope namespace's census counts a document recorded `erased` with its
# deleted head and no removal record under a key that reopens the rewrite alone: only
# `speaker.purge_versions` writes that record, so the resumes would rerun the rewrite and
# fail on the same count for good.
async def test_a_scope_document_recorded_erased_under_a_deleted_head_reopens_the_purge(
    world: World,
) -> None:
    _removed_since(world, held=True)
    last = world.live.pop((NS, PLANNING))
    world.add(last, deleted=True)
    run = _from_preview(world)
    await _all_but_the_purge(run)
    value = {"rev": 3, "deleted": True, "doc_id": last.row.doc_id}
    assert world.recorded("erased", NS) == {PLANNING: value}
    seen = await _resume_until_clean(run)
    assert seen == [{"versions:loom.documents": 1}, {}]
    assert census.steps_to_reopen(seen[0], "speaker") == {"speaker.purge_versions"}
    assert (NS, PLANNING) not in world.gone and world.privacy[(NS, PLANNING)] == last.row.doc_id


# Fails when a scope namespace's purge removes an address recorded `erased` with its
# deleted head by that record alone once the source wrote the address again: the removal
# takes the new head and its record then names it, so the purge of the document recorded
# never finds a record and the step waits forever.
@pytest.mark.parametrize("head", ["live", "deleted"])
async def test_a_late_write_at_a_scope_address_recorded_erased_under_a_deleted_head_is_erased(
    world: World, head: str
) -> None:
    _removed_since(world, held=True)
    last = world.live.pop((NS, PLANNING))
    world.add(last, deleted=True)
    run = _from_preview(world)
    await _all_steps(run)
    value = {"rev": 3, "deleted": True, "doc_id": last.row.doc_id}
    assert world.recorded("erased", NS) == {PLANNING: value}
    assert await speaker_saga.speaker_residue(run) == {}
    again = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)], revision=5)
    world.add(again, deleted=head == "deleted")
    residue = await speaker_saga.speaker_residue(run)
    assert census.steps_to_reopen(residue, "speaker") == {"speaker.rewrite"}
    await speaker_saga.step_rewrite(run)
    await speaker_saga.step_purge_versions(run)
    assert await speaker_saga.speaker_residue(run) == {}
    if head == "live":
        assert SHIP not in world.head(PLANNING).text  # rewritten, not removed
    else:
        assert (NS, PLANNING) not in world.gone


# Fails when the purge of a mirror document recorded `erased` with its deleted head lets
# the removal take whatever head it finds: a document the source wrote there between the
# purge's read and the removal would be recorded and tombstoned, and the purge of the
# document recorded would find no record and wait forever.
async def test_a_document_written_as_the_purge_removes_a_deleted_mirror_document_is_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mirror_copy_left(world, "deleted")
    run = _from_preview(world, mirrors={MIRROR: "include"})
    await _all_but_the_purge(run)
    assert world.recorded("erased", MIRROR)[PLANNING]["deleted"] is True
    again = sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=5, ns=MIRROR)
    sw.written_at_removal(world, monkeypatch, again)
    await speaker_saga.step_purge_versions(run)
    assert world.head(PLANNING, ns=MIRROR) == again and (MIRROR, PLANNING) not in world.gone
    assert (MIRROR, PLANNING) not in world.versions and (MIRROR, PLANNING) not in world.privacy
    assert run.detail["mirror_lines"] == {MIRROR: 1}
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when the rewrite's removal of a deleted document takes whatever head it finds: a
# document the source wrote there between the rewrite's read and the removal would be
# recorded and tombstoned, and the purge of the document recorded `deleted` would find no
# record and wait forever.
async def test_a_document_written_as_the_rewrite_removes_a_deleted_one_is_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed = _planning()
    world.add(removed, deleted=True)
    run = _run(world, selection=_selected(PLANNING))
    again = sw.timed(PLANNING, [("Ben Ode", DEMO, 9_000)], (BEN,), revision=5)
    sw.written_at_removal(world, monkeypatch, again)
    await _all_steps(run)
    assert world.recorded("deleted", NS)[PLANNING]["doc_id"] == removed.row.doc_id
    assert world.head(PLANNING) == again and (NS, PLANNING) not in world.gone
    assert (NS, PLANNING) not in world.versions and (NS, PLANNING) not in world.privacy
    assert run.counts["deleted_documents_purged"] == 1
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when a mirror document whose head names the person by a name alone is skipped
# while a version below names them by email: no plan is made for a name-only head, and
# the version below is the person's words.
async def test_a_mirror_head_naming_the_person_by_name_alone_has_the_version_below_purged(
    world: World,
) -> None:
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)], ns=MIRROR)
    world.below_head(said)
    # The head's map knows her by her label alone: no email, no Slack id.
    head = sw.timed(
        PLANNING,
        [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)],
        (Participant("Ana Ruiz", "", ""), BEN),
        revision=3,
        ns=MIRROR,
    )
    world.add(head)
    world.preview()
    world.live_mirrors = {NS: MIRROR}
    run = _from_preview(world, names=["Ana Ruiz"], mirrors={MIRROR: "include"})
    match = sm.match_turn_map(run.person, head.turn_map, head.text, selected=None)
    assert match.basis == "name_only"
    assert speaker_saga.plan_document(run, MIRROR, head, {}) is None
    await _all_steps(run)
    assert world.rewritten == []  # a name another person may share is never erased
    assert set(world.recorded("erased", MIRROR)) == {PLANNING}
    assert (MIRROR, PLANNING) not in world.versions
    assert world.head(PLANNING, ns=MIRROR).text == head.text
    assert run.detail["mirror_lines"] == {MIRROR: 1}
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when a mirror document whose deleted head names the person by a name alone is
# removed for good: another person may share the name, so the head is kept, as a live one
# is, and only the version below that names them by email goes.
async def test_a_deleted_mirror_head_naming_the_person_by_name_alone_is_kept(
    world: World,
) -> None:
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)], ns=MIRROR)
    world.below_head(said)
    head = sw.timed(
        PLANNING,
        [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)],
        (Participant("Ana Ruiz", "", ""), BEN),
        revision=3,
        ns=MIRROR,
    )
    world.add(head, deleted=True)
    world.preview()
    world.live_mirrors = {NS: MIRROR}
    run = _from_preview(world, names=["Ana Ruiz"], mirrors={MIRROR: "include"})
    assert speaker_saga.plan_document(run, MIRROR, head, {}) is None
    await _all_steps(run)
    assert world.recorded("erased", MIRROR) == {PLANNING: {"rev": 3, "deleted": False}}
    assert world.gone[(MIRROR, PLANNING)] == head and (MIRROR, PLANNING) not in world.privacy
    assert (MIRROR, PLANNING) not in world.versions
    assert run.detail["mirror_lines"] == {MIRROR: 1}
    assert await speaker_saga.speaker_residue(run) == {}


# Fails when a hold on a mirror document recorded `erased` loses the version below its
# head to the purge, or when its release leaves that version: the release purges below
# the head as `speaker.purge_versions` would have.
async def test_a_held_mirror_document_that_left_the_person_is_purged_below_its_head_on_release(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = _mirror_copy_left(world, "live")
    scope = sw.stored(sw.request(preview_id=sw.PREVIEW_ID, mirrors={MIRROR: "include"}))
    run = sw.run_of(scope)
    await _all_but_the_purge(run)
    assert set(world.recorded("erased", MIRROR)) == {PLANNING}
    world.holds[(MIRROR, PLANNING)] = (7,)
    await speaker_saga.step_purge_versions(run)
    home = speaker_entries.entry_id_of(sw.ERASURE_ID, NS)
    [wait] = world.waits
    assert (wait["namespace"], wait["suppression_entry"]) == (MIRROR, home)
    assert world.copies[(MIRROR, PLANNING)] == [said.text]
    assert run.detail["mirror_lines"] == {MIRROR: 0}
    assert await speaker_saga.speaker_residue(run) == {}

    async def entry(org: str, ns: str, entry_id: str) -> sm.SuppressionEntry | None:
        return sw.entry_of(scope) if (ns, entry_id) == (NS, home) else None

    monkeypatch.setattr(speaker_entries, "entry", entry)
    del world.holds[(MIRROR, PLANNING)]
    rows = world.rows([PLANNING], wait["suppression_entry"])
    await speaker_saga.erase_released(
        sw.ORG, MIRROR, [PLANNING], erasure_id=sw.ERASURE_ID, rows=rows
    )
    assert f"purge_below:{PLANNING}" in world.calls
    assert (MIRROR, PLANNING) not in world.copies and (MIRROR, PLANNING) not in world.versions
    assert DEMO in world.head(PLANNING, ns=MIRROR).text


# Fails when the release of a held mirror document whose head names the person by a name
# alone erases that head, rewriting a live one or removing a deleted one for good: the
# saga keeps it, since another person may share the name, and the release judges it as
# the saga does, purging only the version below that names them by email.
@pytest.mark.parametrize("head", ["live", "deleted"])
async def test_a_held_mirror_head_naming_the_person_by_name_alone_is_kept_on_release(
    world: World, monkeypatch: pytest.MonkeyPatch, head: str
) -> None:
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)], ns=MIRROR)
    world.below_head(said)
    named = sw.timed(
        PLANNING,
        [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)],
        (Participant("Ana Ruiz", "", ""), BEN),
        revision=3,
        ns=MIRROR,
    )
    world.add(named, deleted=head == "deleted")
    world.preview()
    world.live_mirrors = {NS: MIRROR}
    scope = sw.stored(
        sw.request(preview_id=sw.PREVIEW_ID, names=["Ana Ruiz"], mirrors={MIRROR: "include"})
    )
    run = sw.run_of(scope)
    await _all_but_the_purge(run)
    assert world.recorded("erased", MIRROR) == {PLANNING: {"rev": 3, "deleted": False}}
    world.holds[(MIRROR, PLANNING)] = (7,)
    await speaker_saga.step_purge_versions(run)
    home = speaker_entries.entry_id_of(sw.ERASURE_ID, NS)
    [wait] = world.waits
    assert world.copies[(MIRROR, PLANNING)] == [said.text]

    async def entry(org: str, ns: str, entry_id: str) -> sm.SuppressionEntry | None:
        return sw.entry_of(scope) if (ns, entry_id) == (NS, home) else None

    monkeypatch.setattr(speaker_entries, "entry", entry)
    del world.holds[(MIRROR, PLANNING)]
    rows = world.rows([PLANNING], wait["suppression_entry"])
    await speaker_saga.erase_released(
        sw.ORG, MIRROR, [PLANNING], erasure_id=sw.ERASURE_ID, rows=rows
    )
    assert world.rewritten == []
    if head == "live":
        assert world.head(PLANNING, ns=MIRROR).text == named.text
    else:
        assert world.gone[(MIRROR, PLANNING)] == named
    assert (MIRROR, PLANNING) not in world.privacy
    assert (MIRROR, PLANNING) not in world.copies and (MIRROR, PLANNING) not in world.versions


async def _release_in_mirror(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    selected: dict[str, frozenset[str]] | None = None,
) -> list[str]:
    """The release of PLANNING's wait in MIRROR, NS's live mirror, by NS's entry of
    `scope` (narrowed by `selected`): the addresses it leaves waiting."""
    home = speaker_entries.entry_id_of(sw.ERASURE_ID, NS)

    async def entry(org: str, ns: str, entry_id: str) -> sm.SuppressionEntry | None:
        return sw.entry_of(scope, selected=selected) if (ns, entry_id) == (NS, home) else None

    monkeypatch.setattr(speaker_entries, "entry", entry)
    world.live_mirrors = {NS: MIRROR}
    rows = world.rows([PLANNING], home)
    try:
        await speaker_saga.erase_released(
            sw.ORG, MIRROR, [PLANNING], erasure_id=sw.ERASURE_ID, rows=rows
        )
    except hold_waits.ReleaseLeft as e:
        return sorted(e.left)
    return []


# Fails when the release's second try at a mirror document whose rewrite conflicted
# judges the head the source wrote since by every match: one that names the person by a
# name alone is kept, as the saga keeps it, and only the rows below it go.
async def test_a_released_mirror_head_written_since_naming_the_person_by_name_alone_is_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)], ns=MIRROR)
    world.add(said)
    named = sw.timed(
        PLANNING,
        [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)],
        (Participant("Ana Ruiz", "", ""), BEN),
        revision=3,
        ns=MIRROR,
    )
    rewrite = speaker_documents.rewrite_document

    async def written_since(org: str, ns: str, d: Any, *args: Any, **kw: Any) -> Rewritten:
        if d == said:  # the source writes the address as the first rewrite runs
            world.below_head(world.live.pop((MIRROR, PLANNING)))
            world.add(named)
            return Rewritten(False, True, d.row.revision, 0, 0, False)
        return await rewrite(org, ns, d, *args, **kw)

    monkeypatch.setattr(speaker_documents, "rewrite_document", written_since)
    scope = sw.stored(
        sw.request(preview_id=sw.PREVIEW_ID, names=["Ana Ruiz"], mirrors={MIRROR: "include"})
    )
    assert (
        sm.match_turn_map(
            sw.entry_of(scope).person, named.turn_map, named.text, selected=None
        ).basis
        == "name_only"
    )
    assert await _release_in_mirror(world, monkeypatch, scope) == []
    assert world.rewritten == []
    assert world.head(PLANNING, ns=MIRROR).text == named.text
    assert (MIRROR, PLANNING) not in world.versions


# Fails when the rewrite's second try at a mirror document keeps a head the source wrote
# since that names the person by a name alone, while the document's record still names
# the turns the first plan removed: that head holds one of them byte for byte, which the
# census counts as a removed turn back, so every resume reruns the rewrite, which keeps
# the head again, and the saga never completes. Or when the record names the kept head's
# revision: a decision mined from that head, which stays, would read as one mined late
# from a head the saga rewrote, and be purged whatever it quotes.
async def test_a_mirror_head_written_during_the_rewrite_naming_the_person_by_name_alone_is_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = sw.timed(PLANNING, [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)], ns=MIRROR)
    world.add(said)
    named = sw.timed(
        PLANNING,
        [("Ana Ruiz", SHIP, 1_000), ("Ben Ode", DEMO, 9_000)],
        (Participant("Ana Ruiz", "", ""), BEN),
        revision=3,
        ns=MIRROR,
    )
    rewrite = speaker_documents.rewrite_document

    async def written_since(org: str, ns: str, d: Any, *args: Any, **kw: Any) -> Rewritten:
        if d == said:  # the source writes the address as the first rewrite runs
            world.below_head(world.live.pop((MIRROR, PLANNING)))
            world.add(named)
            return Rewritten(False, True, d.row.revision, 0, 0, False)
        return await rewrite(org, ns, d, *args, **kw)

    monkeypatch.setattr(speaker_documents, "rewrite_document", written_since)
    # A decision the extractor mines from the kept head once it is written.
    mined = (MIRROR, "extractor", "-", "-", "from-the-kept-head")
    world.late[MIRROR] = [(mined, PLANNING, named.row.revision)]
    world.preview()
    world.live_mirrors = {NS: MIRROR}
    run = _from_preview(world, names=["Ana Ruiz"], mirrors={MIRROR: "include"})
    await _all_steps(run)
    assert world.rewritten == []
    assert world.head(PLANNING, ns=MIRROR).text == named.text
    value = world.recorded("document", MIRROR)[PLANNING]
    assert (value["rev"], value["removed"], value["turns"]) == (said.row.revision, [], 0)
    assert (MIRROR, PLANNING) not in world.versions
    assert run.detail["mirror_lines"] == {MIRROR: 1}
    assert await _resume_until_clean(run) == [{}]
    assert mined not in {k for keys in world.purged_keys for k in keys}


def _written_during_the_rewrite(
    world: World, monkeypatch: pytest.MonkeyPatch, ns: str
) -> tuple[Any, Any]:
    """PLANNING in `ns` with Ana's turn under her email, and the head its source writes as
    the saga's first rewrite of it runs: her words byte for byte under a participant with
    no email, which a match by email, or by a name another person may share, does not tie
    to her. That rewrite answers the conflict; (the head read, the head written)."""
    read = _planning(ns=ns)
    written = _planning(participants=(Participant("Ana Ruiz", "", ""), BEN), revision=3, ns=ns)
    world.add(read)
    rewrite = speaker_documents.rewrite_document

    async def written_since(org: str, at: str, d: Any, *args: Any, **kw: Any) -> Rewritten:
        if d == read:
            world.below_head(world.live.pop((ns, PLANNING)))
            world.add(written)
            return Rewritten(False, True, d.row.revision, 0, 0, False)
        return await rewrite(org, at, d, *args, **kw)

    monkeypatch.setattr(speaker_documents, "rewrite_document", written_since)
    return read, written


def _run_at(world: World, where: str, read: Any) -> speaker_saga.SpeakerRun:
    """The run of an erasure by email over PLANNING, the head `read`: `listed` by the
    preview of NS, `found` after a preview of NS that listed nothing, or in an included
    `mirror`, by Ana's name as well."""
    if where == "listed":
        world.preview(read)
        return _from_preview(world)
    world.preview()
    if where == "found":
        return _from_preview(world)
    world.live_mirrors = {NS: MIRROR}
    return _from_preview(world, names=["Ana Ruiz"], mirrors={MIRROR: "include"})


_AT_REWRITE = speaker_saga.SPEAKER_STEP_NAMES.index("speaker.rewrite")


async def _steps_before_the_rewrite(run: speaker_saga.SpeakerRun) -> None:
    for _name, step in speaker_saga.SPEAKER_STEPS[:_AT_REWRITE]:
        await step(run)


async def _steps_from_the_rewrite(run: speaker_saga.SpeakerRun) -> None:
    """The resume of a saga that stopped in `speaker.rewrite`: that step and the rest, the
    other half of `_steps_before_the_rewrite`."""
    for _name, step in speaker_saga.SPEAKER_STEPS[_AT_REWRITE:]:
        await step(run)


# Fails when the rewrite's second try at a listed document of a scope namespace keeps a
# head the source wrote since that ties none of its turns to the person, and the receipt
# leaves the document out, counts the turns the first plan would have removed, or the
# census finds the turn that head still holds byte for byte.
async def test_a_head_written_during_the_rewrite_with_nothing_to_change_is_counted_with_no_turn(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    read, written = _written_during_the_rewrite(world, monkeypatch, NS)
    world.preview(read)
    run = _from_preview(world)
    await _all_steps(run)
    assert world.rewritten == []
    assert world.head(PLANNING).text == written.text
    value = world.recorded("document", NS)[PLANNING]
    assert (value["rev"], value["removed"], value["turns"]) == (read.row.revision, [], 0)
    assert (value["participants"], value["retitled"], value["new"]) == (0, False, False)
    assert (NS, PLANNING) not in world.versions
    counts = {k: run.counts[k] for k in ("documents_rewritten", "turns_removed")}
    assert counts == {"documents_rewritten": 1, "turns_removed": 0}
    assert run.counts["titles_rewritten"] == run.counts["found_after_preview"] == 0
    assert await _resume_until_clean(run) == [{}]


async def test_a_head_written_during_the_rewrite_with_nothing_to_change_gets_no_hold_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second try reads no hold for a head written since with nothing to change: the
    page's read, which is handed the namespace's held set, is the step's only one."""
    read, _written = _written_during_the_rewrite(world, monkeypatch, NS)
    world.preview(read)
    run = _from_preview(world)
    await _steps_before_the_rewrite(run)
    held_documents = legal_holds.held_documents
    reads: list[tuple[list[str], bool]] = []

    async def counted(
        org: str, ns: str, uris: Sequence[str], **kw: Any
    ) -> dict[str, tuple[int, ...]]:
        assert org == sw.ORG
        reads.append((list(uris), kw.get("held") is not None))
        return await held_documents(org, ns, uris, **kw)

    monkeypatch.setattr(legal_holds, "held_documents", counted)
    assert await speaker_saga.step_rewrite(run) == 0
    assert world.rewritten == []
    assert reads == [([PLANNING], True)]


# Fails when a rerun of `speaker.rewrite` after a stop between the conflict and the second
# try's record leaves the first record: it names the turn the head written since holds
# byte for byte, which the census counts as a removed turn back, so every resume reruns
# the rewrite, which records nothing, and the saga never completes. A document found
# after the preview whose head written since names the person by no strong match is on
# no candidate page of the rerun. Or when the record replaced loses whether the document
# was found after the preview.
@pytest.mark.parametrize("where", ["listed", "found", "mirror"])
async def test_a_rerun_after_a_stop_between_the_conflict_and_the_second_record_keeps_the_head(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    ns = MIRROR if where == "mirror" else NS
    read, written = _written_during_the_rewrite(world, monkeypatch, ns)
    run = _run_at(world, where, read)
    stops: list[str] = []
    load = speaker_documents.load_current

    async def stopping(org: str, at: str, uris: Sequence[str]) -> dict[str, Any]:
        # The step stops as the second try reads the head written since.
        if world.live.get((ns, PLANNING)) == written and not stops:
            stops.append(PLANNING)
            raise ConnectionError("the step stops")
        return await load(org, at, uris)

    monkeypatch.setattr(speaker_documents, "load_current", stopping)
    await _steps_before_the_rewrite(run)
    with pytest.raises(ConnectionError):
        await speaker_saga.step_rewrite(run)
    assert stops == [PLANNING]
    assert world.recorded("document", ns)[PLANNING]["removed"] != []
    await _steps_from_the_rewrite(run)
    assert world.rewritten == []
    assert world.head(PLANNING, ns=ns).text == written.text
    value = world.recorded("document", ns)[PLANNING]
    assert (value["rev"], value["removed"], value["turns"]) == (read.row.revision, [], 0)
    assert (value["participants"], value["retitled"], value["new"]) == (0, False, where != "listed")
    assert (ns, PLANNING) not in world.versions
    if ns == NS:
        counts = [run.counts[k] for k in ("documents_rewritten", "turns_removed")]
        assert counts == [1, 0]
        assert run.counts["found_after_preview"] == int(where == "found")
    else:
        assert run.detail["mirror_lines"] == {MIRROR: 1}
    assert await _resume_until_clean(run) == [{}]


# Fails when the rewrite's second try records the head written since, which still ties
# the person's turn to them, and its own rewrite conflicts with a source head that no
# longer does: the step finishes with the second record naming a turn that head holds
# byte for byte, which the census counts as a removed turn back. In a mirror, once
# `speaker.purge_versions` purged the versions that named the person, no page finds the
# document again, and the saga never completes.
@pytest.mark.parametrize("where", ["listed", "found", "mirror"])
async def test_a_second_try_whose_rewrite_meets_a_head_that_unties_the_person_keeps_that_head(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    ns = MIRROR if where == "mirror" else NS
    read = _planning(ns=ns)
    tied = _planning(revision=3, ns=ns)
    untied = _planning(participants=(Participant("Ana Ruiz", "", ""), BEN), revision=4, ns=ns)
    world.add(read)
    run = _run_at(world, where, read)

    async def written_since(org: str, at: str, d: Any, *args: Any, **kw: Any) -> Rewritten:
        # The source writes the address as each rewrite runs.
        world.below_head(world.live.pop((ns, PLANNING)))
        world.add(tied if d == read else untied)
        return Rewritten(False, True, d.row.revision, 0, 0, False)

    monkeypatch.setattr(speaker_documents, "rewrite_document", written_since)
    await _all_steps(run)
    assert world.head(PLANNING, ns=ns) == untied
    value = world.recorded("document", ns)[PLANNING]
    assert (value["rev"], value["removed"], value["turns"]) == (tied.row.revision, [], 0)
    assert value["new"] is (where != "listed")
    assert (ns, PLANNING) not in world.versions
    if ns == NS:
        counts = [run.counts[k] for k in ("documents_rewritten", "turns_removed")]
        assert counts == [1, 0]
        assert run.counts["found_after_preview"] == int(where == "found")
    else:
        assert run.detail["mirror_lines"] == {MIRROR: 1}
    assert await _resume_until_clean(run) == [{}]


# Fails when the pass over the records takes a head just above a record that still ties
# the person's turn to them for a source's write that untied it: a held document found
# after the preview, whose rewrite stopped once the source wrote the next revision, is
# left to its hold, and its record keeps the turn its release removes.
async def test_a_held_head_just_above_its_record_that_still_ties_the_person_keeps_the_record(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = _planning()
    world.add(read)
    run = _run_at(world, "found", read)

    async def stopped(org: str, at: str, d: Any, *args: Any, **kw: Any) -> Rewritten:
        # The source writes the address again as the rewrite runs, and the step stops.
        world.below_head(world.live.pop((NS, PLANNING)))
        world.add(_planning(revision=3))
        raise ConnectionError("the step stops")

    monkeypatch.setattr(speaker_documents, "rewrite_document", stopped)
    await _steps_before_the_rewrite(run)
    with pytest.raises(ConnectionError):
        await speaker_saga.step_rewrite(run)
    recorded = world.recorded("document", NS)[PLANNING]
    assert (recorded["rev"], recorded["new"], len(recorded["removed"])) == (2, True, 1)
    world.holds[(NS, PLANNING)] = (7,)
    await speaker_saga.step_rewrite(run)
    assert set(world.recorded("held", NS)) == {PLANNING}
    assert world.recorded("document", NS)[PLANNING] == recorded


# Fails when the pass over the records judges a head the source wrote after the pass read
# the head's revision: the revision read is the saga's own rewrite, just above the record,
# and the head loaded, one more above, holds the removed turn back under a participant no
# identifier ties to the person. Taken for the head just above the record, it would clear
# the record, and the census would no longer count the turn.
async def test_a_head_written_after_the_pass_read_its_revision_keeps_the_record(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add(_planning())
    run = _run(world, selection=_selected(PLANNING))
    await speaker_saga.step_rewrite(run)
    recorded = world.recorded("document", NS)[PLANNING]
    assert world.head(PLANNING).row.revision == recorded["rev"] + 1
    back = _planning(participants=(Participant("Ana Ruiz", "", ""), BEN), revision=4)
    heads = speaker_documents.version_heads
    reads: list[list[str]] = []

    async def written_after_the_read(org: str, ns: str, uris: Sequence[str]) -> dict[str, int]:
        found = await heads(org, ns, uris)
        reads.append(list(uris))
        if len(reads) == 1:  # the source writes once the pass read the revision
            world.below_head(world.live.pop((NS, PLANNING)))
            world.add(back)
        return found

    monkeypatch.setattr(speaker_documents, "version_heads", written_after_the_read)
    await speaker_saga._record_kept(run, NS, await run.selection(NS))
    # The pass's own read, its only one, is the one the write follows.
    assert reads == [[PLANNING]]
    assert world.head(PLANNING) == back
    assert world.recorded("document", NS)[PLANNING] == recorded
    await speaker_saga.step_purge_versions(run)
    assert await speaker_saga.speaker_residue(run) == {"loom.discussion_turns": 1}


# Fails when a rewrite refused for a leak leaves its record, a source then writes the head
# just above it with the person's words under a participant no identifier ties to them,
# and no rerun records that head kept: the census counts the turn as a removed turn back
# at every resume.
async def test_a_source_write_after_a_rewrite_refused_for_a_leak_is_kept(world: World) -> None:
    read = _planning()
    world.add(read)
    world.leaky.add(PLANNING)
    run = _run_at(world, "listed", read)
    await _all_steps(run)
    assert world.rewritten == []
    assert world.recorded("document", NS)[PLANNING]["removed"] != []
    # The refusal left the head with the person's turn and participant.
    assert await speaker_saga.speaker_residue(run) == {"loom.discussion_turns": 2}
    world.below_head(world.live.pop((NS, PLANNING)))
    world.add(_planning(participants=(Participant("Ana Ruiz", "", ""), BEN), revision=3))
    assert await _resume_until_clean(run) == [
        {"loom.discussion_turns": 1, "versions:loom.chunks": 1},
        {},
    ]
    value = world.recorded("document", NS)[PLANNING]
    assert (value["rev"], value["removed"], value["turns"]) == (read.row.revision, [], 0)
    counts = [run.counts[k] for k in ("documents_rewritten", "turns_removed")]
    assert counts == [1, 0]


# Fails when the pass over the records loads a document whose record names no removed
# turn (a silent attendee taken off) or whose head moved more than one revision past the
# record: neither head can be a source's write just above a record with a turn to keep.
async def test_the_pass_over_the_records_loads_only_heads_just_above_a_removal(
    world: World,
) -> None:
    world.add(
        _planning(),
        sw.meeting(STANDUP, [("Ben Ode", DEMO)]),
        sw.meeting(INTERVIEW, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]),
    )
    run = _run(world, selection=_selected(PLANNING, STANDUP, INTERVIEW))
    assert await speaker_saga.step_rewrite(run) == 3
    recorded = world.recorded("document", NS)
    assert (recorded[STANDUP]["removed"], recorded[STANDUP]["participants"]) == ([], 1)
    # The source writes PLANNING twice since the saga's rewrite.
    world.add(_planning(revision=world.head(PLANNING).row.revision + 2))
    world.loads.clear()
    await speaker_saga._record_kept(run, NS, await run.selection(NS))
    assert world.loads == [("current", INTERVIEW)]


# Fails when the release of a held mirror copy applies the choices made for the document
# at the same address in the namespace it mirrors, whose entry it reads: the saga reads a
# mirror with no preview, so every match of the person goes there, not only the labels
# the narrowing kept, and a title naming them is neutral under `retitle_later`, though
# the home document's title was kept.
async def test_a_released_mirror_copy_takes_none_of_its_home_documents_choices(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = "The budget goes to the board next week for approval"
    turns = [("Ana Ruiz", SHIP), ("Ana R.", other), ("Ben Ode", DEMO)]
    world.add(sw.meeting(PLANNING, turns, title="1:1 Ana Ruiz", ns=MIRROR))
    scope = sw.stored(
        sw.request(
            names=["Ana Ruiz", "Ana R."],
            retitle_later=True,
            titles={NS: {PLANNING: "keep"}},
            mirrors={MIRROR: "include"},
        )
    )
    selected = {address_sha256(PLANNING): frozenset({person_hash(sw.ORG, "name", "Ana Ruiz")})}
    assert await _release_in_mirror(world, monkeypatch, scope, selected) == []
    head = world.head(PLANNING, ns=MIRROR)
    assert SHIP not in head.text and other not in head.text and DEMO in head.text
    assert head.row.title != "1:1 Ana Ruiz"
