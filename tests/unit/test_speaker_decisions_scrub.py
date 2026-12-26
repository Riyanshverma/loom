"""A kept decision's writes: its records rewritten once from storage, each change built
from the version read, its scrubbed versions' edges stamped and memory versions redacted,
and its people tags cleared over the live heads it read; and the census of what kept
decisions still hold. The stores are fakes; the statements are checked by their own
tests.

A defect these fail on: a record rewritten from a stale copy, a kept record left holding
the person's keys or written outside the erasure form that drops its lower versions, a
record whose keys alone go losing a conflict that never held the person, a record moved
since the read reported as done, an edge a stamp left reported as done, a tag clear lost
to a head written since its read, a census that reads one decision a statement, and one
that passes under the Postgres authority while a scrubbed version's revision or a cleared
tag is still held there.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg
from server.memory.app import speaker_decisions as sd
from server.memory.domain.decision_verdicts import Kept
from server.memory.store import record_rewrites
from server.memory.store.decision_purge import HeldRecord
from server.memory.store.pg_memory import AdmissionContendedError
from tests.unit.ch_fake import RecordingCH

KEY = ("eng", sd.EXTRACTOR_AGENT, "-", "-", "decision.launch")
KEYS = ("pk-ana",)
R1 = "00000000-0000-0000-0000-0000000000a1"
R2 = "00000000-0000-0000-0000-0000000000a2"


def _record(**over: Any) -> str:
    return json.dumps(
        {
            "outcome": "ship on friday",
            "owner": "Ana Ruiz",
            "owner_ref": json.dumps({"name": "Ana Ruiz", "keys": ["pk-ana"]}),
            **over,
        }
    )


async def test_each_kept_record_is_rewritten_once_from_the_version_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = [[HeldRecord(R1, 4, _record()), HeldRecord(R2, 7, _record())]]
    asked: list[dict[str, Any]] = []
    writes: list[tuple[dict[str, Any], dict[str, Any]]] = []

    async def records_holding(org: str, ns: str, key: str, person_keys: Any, ids: Any, **kw: Any):
        asked.append({"keys": list(person_keys), "ids": sorted(ids), "after": kw["after"]})
        return pages.pop(0) if pages else []

    async def restamp_records(org: str, ns: str, schema: str, key: str, changes: Any, **kw: Any):
        writes.append((dict(changes), kw))
        return len(changes) - (R2 in changes)

    monkeypatch.setattr(sd.purge_store, "records_holding", records_holding)
    monkeypatch.setattr(sd.record_writes, "restamp_records", restamp_records)
    left = await sd.restamp_kept("acme", KEY, {R1}, person_keys=KEYS)
    # One record moved since its read: the caller runs it again.
    assert left == 1
    assert asked[0] == {"keys": ["pk-ana"], "ids": [R1], "after": sd._FIRST_RECORD}
    # Both in the erasure form, which drops the lower versions holding the texts or keys:
    # the scrubbed record with every conflict naming it, the record whose keys alone go
    # with its owner and decision maker conflicts holding the keys alone.
    [(scrubbed, scrub_kw), (cleared, clear_kw)] = writes
    assert scrub_kw == {"scrub": True}
    assert clear_kw == {"scrub": True, "conflict_keys": KEYS}
    changes = scrubbed | cleared
    assert {rid: c.read_version for rid, c in changes.items()} == {R1: 4, R2: 7}
    assert list(scrubbed) == [R1] and list(cleared) == [R2]
    assert changes[R1].record_json["outcome"] == "" and changes[R1].record_json["scrubbed"]
    assert changes[R2].record_json["outcome"] == "ship on friday"
    for c in changes.values():
        assert json.loads(str(c.record_json["owner_ref"]))["keys"] == []
        assert c.record_json["owner"] == "Ana Ruiz"


async def test_a_kept_decision_with_nothing_to_rewrite_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def records_holding(*_a: Any, **_kw: Any) -> list[HeldRecord]:
        return []

    async def restamp_records(*_a: Any, **_kw: Any) -> int:
        raise AssertionError("nothing to rewrite")

    monkeypatch.setattr(sd.purge_store, "records_holding", records_holding)
    monkeypatch.setattr(sd.record_writes, "restamp_records", restamp_records)
    assert await sd.restamp_kept("acme", KEY, set(), person_keys=KEYS) == 0


async def test_a_kept_decision_changing_no_record_reads_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kept decision whose only change is a proposal deleted scrubs no version and
    clears no key: no record is read for it."""

    async def records_holding(*_a: Any, **_kw: Any) -> list[HeldRecord]:
        raise AssertionError("no record to rewrite")

    monkeypatch.setattr(sd.purge_store, "records_holding", records_holding)
    assert await sd.restamp_kept("acme", KEY, {}, person_keys=frozenset()) == 0


@pytest.mark.parametrize(("conflict_keys", "keys"), [(None, None), (KEYS, list(KEYS))])
async def test_the_erasure_form_deletes_the_conflicts_holding_the_keys_it_is_given(
    conflict_keys: Any, keys: Any
) -> None:
    """A scrubbed record loses every conflict row naming it; a record whose keys alone go
    keeps every conflict but its owner and decision maker ones holding the keys, such as
    an open one on the outcome or between two other people. Both lose every lower
    version."""
    ch = RecordingCH()
    await record_rewrites.delete_below(
        "acme",
        "eng",
        "decision",
        KEY[4],
        [R1],
        ["outcome", "owner_ref"],
        version=9,
        conflict_keys=conflict_keys,
        ch=ch,
    )
    sent = ch.statements(kind="execute")
    assert [s.sql.split()[2] for s in sent] == [
        "loom.memory_records",
        "loom.memory_record_fields",
        "loom.memory_record_versions",
        "loom.memory_record_conflicts",
    ]
    conflicts = sent[-1]
    assert ("field_name IN" in conflicts.sql) is (keys is not None)
    assert conflicts.params.get("person_keys") == keys


async def test_the_people_tags_are_cleared_over_heads_read_again_after_a_contention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ident = ("acme", *KEY)
    tags = ["decision", f"decision:owner:{KEYS[0]}", "decision:owner:pk-ben"]
    heads = [SimpleNamespace(tags=tags, version=3), SimpleNamespace(tags=tags, version=5)]
    written: list[list[Any]] = []
    attempts = {"n": 0}

    async def tagged_heads(*_a: Any, **_kw: Any) -> list[Any]:
        return [ident]

    async def rows_by_identity(idents: Any, **_kw: Any) -> dict[Any, Any]:
        return {ident: heads.pop(0)}

    def build(head: Any, *, version: int, tags: list[str]) -> dict[str, Any]:
        return {"over": head.version, "tags": tags}

    async def insert(rows: Any, read: Any) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise AdmissionContendedError("a head was written since its read")
        written.append(list(rows))

    monkeypatch.setattr(sd.purge_store, "tagged_heads", tagged_heads)
    monkeypatch.setattr(sd, "memory_rows_by_identity_keys", rows_by_identity)
    monkeypatch.setattr(sd, "build_memory_version_row", build)
    monkeypatch.setattr(sd, "version_over", lambda head, version: version)
    monkeypatch.setattr(sd, "insert_versions_over_heads", insert)
    assert await sd.clear_people("acme", KEY, KEYS) == 1
    assert written == [[{"over": 5, "tags": ["decision", "decision:owner:pk-ben"]}]]


async def test_a_scrub_stamps_the_edges_reports_those_left_and_redacts_each_memory_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stamped: list[tuple[list[str], str | None]] = []
    redacted: list[tuple[int, str, dict[str, Any]]] = []

    async def active(org: str, ns: str, keys: Any) -> list[Any]:
        return [SimpleNamespace(record_id=R2, identity=KEY[1:4])]

    async def stamp(org: str, key: Any, ids: Any, *, active_id: str | None, cause: str) -> int:
        stamped.append((list(ids), active_id))
        return 0

    async def unstamped(org: str, key: Any, ids: Any, *, active_id: str | None) -> int:
        return 1  # an edge rewritten since the stamp's read

    async def version_ids(org: str, versions: Any) -> dict[Any, str]:
        assert sorted(versions) == [(KEY, 2), (KEY, 3)]
        return {(KEY, 2): "m-1", (KEY, 3): "m-1"}

    async def target(org: str, memory_id: str, version: int) -> Any:
        return SimpleNamespace(redacted_at=None)

    async def redact(org: str, t: Any, version: int, **kw: Any) -> Any:
        redacted.append((version, kw["memory_id"], kw))
        return SimpleNamespace(refused_head=False)

    monkeypatch.setattr(sd.records, "active_decision_records", active)
    monkeypatch.setattr(sd.store, "stamp_versions", stamp)
    monkeypatch.setattr(sd.store, "unstamped", unstamped)
    monkeypatch.setattr(sd.purge_store, "version_ids", version_ids)
    monkeypatch.setattr(sd, "find_history_target", target)
    monkeypatch.setattr(sd.curation, "redact_version", redact)
    assert await sd.scrub_versions("acme", KEY, {R1: (3, 2)}, redacted_by="erasure") == 1
    assert stamped == [([R1], R2)]
    assert [(v, m) for v, m, _ in redacted] == [(2, "m-1"), (3, "m-1")]
    assert all(kw["stated_only"] and not kw["gated"] for _v, _m, kw in redacted)


async def test_a_memory_version_that_is_the_live_head_again_is_reported_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`memory.redact` refuses the live head: the scrub reports it left, so the step runs
    again rather than passing a census that counts it."""

    async def active(org: str, ns: str, keys: Any) -> list[Any]:
        return []

    async def none_left(*_a: Any, **_kw: Any) -> int:
        return 0

    async def version_ids(org: str, versions: Any) -> dict[Any, str]:
        return {kv: "m-1" for kv in versions}

    async def target(org: str, memory_id: str, version: int) -> Any:
        return SimpleNamespace(redacted_at=None)

    async def redact(org: str, t: Any, version: int, **kw: Any) -> Any:
        return SimpleNamespace(refused_head=version == 3)

    monkeypatch.setattr(sd.records, "active_decision_records", active)
    monkeypatch.setattr(sd.store, "stamp_versions", none_left)
    monkeypatch.setattr(sd.store, "unstamped", none_left)
    monkeypatch.setattr(sd.purge_store, "version_ids", version_ids)
    monkeypatch.setattr(sd, "find_history_target", target)
    monkeypatch.setattr(sd.curation, "redact_version", redact)
    assert await sd.scrub_versions("acme", KEY, {R1: (2, 3)}, redacted_by="erasure") == 1


@pytest.mark.parametrize("left", [0, 1])
async def test_a_proposal_goes_once_the_edges_naming_it_are_stamped(
    monkeypatch: pytest.MonkeyPatch, left: int
) -> None:
    """A mined change stored as a proposal leaves its source's edge naming it: the edge's
    quotes are emptied under the erasure cause before the proposal is deleted, and an
    edge the stamp left keeps the proposal for the next run, which finds it again."""
    calls: list[tuple[Any, ...]] = []

    async def stamp(org: str, key: Any, ids: Any, *, active_id: str | None, cause: str) -> int:
        calls.append(("stamp", list(ids), active_id, cause))
        return 1 - left

    async def unstamped(org: str, key: Any, ids: Any, *, active_id: str | None) -> int:
        return left

    async def delete(org: str, key: Any, ids: Any) -> None:
        calls.append(("delete", list(ids)))

    monkeypatch.setattr(sd.store, "stamp_versions", stamp)
    monkeypatch.setattr(sd.store, "unstamped", unstamped)
    monkeypatch.setattr(sd.purge_store, "delete_proposals", delete)
    assert await sd.delete_proposals("acme", KEY, ["prop-1"]) == left
    stamped = ("stamp", ["prop-1"], None, sd.ERASURE_CAUSE)
    assert calls == ([stamped] if left else [stamped, ("delete", ["prop-1"])])
    calls.clear()
    assert await sd.delete_proposals("acme", KEY, []) == 0 and calls == []


KEY2 = ("eng", "planner", "-", "-", "decision.review")


@pytest.fixture
def census(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    seen: dict[str, list[Any]] = {"scrub": [], "people": [], "pg": [], "tags": []}

    async def scrub_left(org: str, ns: str, keys: Any, rids: Any, vers: Any, props: Any):
        seen["scrub"].append((list(keys), list(rids), list(vers), list(props)))
        return {"loom.memory_record_fields": 1} if rids else {}

    async def people_left(org: str, ns: str, keys: Any, person_keys: Any) -> dict[str, int]:
        seen["people"].append(list(keys))
        return {"loom.memory": len(keys)} if keys else {}

    async def version_ids(org: str, versions: Any) -> dict[Any, str]:
        return {kv: "m-1" for kv in versions}

    async def text_left(ends: Any, versions: Any) -> dict[str, int]:
        seen["pg"].append((list(ends), list(versions)))
        return {"memory_journal": len(versions)} if versions else {}

    async def tagged_left(org: str, ns: str, keys: Any, tags: Any) -> int:
        seen["tags"].append((list(keys), list(tags)))
        return 1

    monkeypatch.setattr(sd.purge_store, "scrub_left", scrub_left)
    monkeypatch.setattr(sd.purge_store, "people_left", people_left)
    monkeypatch.setattr(sd.purge_store, "version_ids", version_ids)
    monkeypatch.setattr(sd.pg_memory, "text_left", text_left)
    monkeypatch.setattr(sd.pg_memory, "tagged_left", tagged_left)
    return seen


KEPT = [
    Kept(KEY, {R1: (3,)}, ("p1",), clear=False),
    Kept(KEY2, {}, (), clear=True),
]


async def test_the_census_reads_a_page_of_kept_decisions_a_statement(
    census: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    out = await sd.kept_residue("acme", "eng", KEPT, person_keys=KEYS)
    assert out == {"decision_scrub:loom.memory_record_fields": 1, "decision_people:loom.memory": 1}
    assert census["scrub"] == [([KEY[4]], [R1], [(KEY, 3)], [(KEY, "p1")])]
    assert census["people"] == [[KEY2[4]]]
    assert census["pg"] == census["tags"] == []
    monkeypatch.setattr(sd, "PURGE_BATCH", 1)
    await sd.kept_residue("acme", "eng", KEPT, person_keys=KEYS)
    assert len(census["scrub"]) == 3  # one more statement for each page of one


async def test_the_census_counts_what_the_postgres_authority_still_holds(
    census: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    out = await sd.kept_residue("acme", "eng", KEPT, person_keys=KEYS)
    assert out["decision_scrub:pg:memory_journal"] == 1
    assert out["decision_people:pg:memory_current"] == 1
    # The scrubbed version's revision by its memory id, and the cleared key's tags.
    assert census["pg"] == [([], [(("acme", *KEY), "m-1", 3)])]
    assert census["tags"] == [
        ([KEY2[4]], [f"decision:owner:{KEYS[0]}", f"decision:maker:{KEYS[0]}"])
    ]
