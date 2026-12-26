"""The entity suggestion pass and its worker: a pass writes each planned pair once with its
evidence, under the pass's own actor, a pair naming the same keys whichever of its records
changed; a rerun of the same window writes nothing; a decided or dropped pair stays shut until
its drop ages out, every version of it then deleted, and takes no place in its mention's open
set, the next candidates planned instead; an open pair a mention planned again leaves out gives
up its place unless the pool came back full; the open suggestions are capped; the watermark is
written last and only when it moved, at the last row a window read, so rows that share one
version are all read; the walk leaves out refused orgs, resumes past the last namespace it
finished, stops behind at its deadline, passes a namespace that fails and starts again once
done; nothing is written before the fleet holds the table; and a window of changed records
takes a few statements per kind, never one per record."""

from __future__ import annotations

import dataclasses
import json
import re
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import governance_journal
from server.core.ch import sequential_reads_var
from server.core.governance_journal import GovernanceBypass
from server.knowledge.app import entity_link_reads
from server.knowledge.domain.addresses import key
from server.memory.app import entity_suggest_pass as sp
from server.memory.domain.entity_kinds import EntityRecord, EntitySpec, pair_ends
from server.memory.domain.entity_suggest import (
    ACTOR,
    DROPPED_KEEP_DAYS,
    PAIRS_PER_PASS_MAX,
    PairCut,
    PairEvidence,
    PairRow,
)
from server.memory.store import entity_pairs as pairs_store
from server.memory.store import entity_records as records_store
from server.memory.workers import entity_resolution
from server.settings import settings
from server.workers import pass_context
from tests.unit.ch_fake import RecordingCH
from tests.unit.supervisor_fake import Passes

ORG = "acme"
T0 = datetime(2026, 12, 1)
SPEC = EntitySpec(key_pattern="[a-z][a-z0-9 -]{1,62}", suggest_min_score=0.6)
EMAIL = "email:4f0c"
BILLING = "entity:service/billing"


def _record(
    k: str,
    *names: str,
    ns: str = "eng",
    origin: str = "catalog:people/list",
    match: Sequence[str] = (),
    version: int = 1,
    name_keys: Sequence[str] = (),
) -> EntityRecord:
    return EntityRecord(
        namespace=ns,
        kind="service",
        key=k,
        origin=origin,
        partition="",
        names=names or (k,),
        name_keys=tuple(name_keys),
        aliases=(),
        match_keys=tuple(match),
        attributes={},
        state="live",
        retired_at=None,
        first_seen=T0,
        last_seen=T0,
        version=version,
    )


class World:
    """The stores one pass reads and writes, in memory: each `entity_pairs` row keeps
    every version, and a read takes the newest of each key, as FINAL does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.namespaces: list[tuple[str, str]] = [(ORG, "eng")]
        self.refused: list[str] = []
        self.kinds: dict[str, EntitySpec] = {"service": SPEC}
        self.records: list[EntityRecord] = []
        # (namespace, address, version) of each live mention link
        self.mentions: list[tuple[str, str, int]] = []
        self.aliased: set[str] = set()
        self.co: dict[frozenset[str], int] = {}
        self.versions: list[dict[str, Any]] = []
        self.marks: dict[str, pairs_store.Watermark] = {}
        self.marks_written: list[str] = []
        self.calls: list[str] = []
        self.now = time.time_ns()

        async def work_refused() -> list[str]:
            return list(self.refused)

        async def next_entity_namespace(
            org: str, ns: str, refused: Sequence[str], **kw: Any
        ) -> tuple[str, str] | None:
            return next(
                (at for at in sorted(self.namespaces) if at > (org, ns) and at[0] not in refused),
                None,
            )

        async def load_entity_kinds(org: str, ns: str) -> dict[str, EntitySpec]:
            return self.kinds

        async def mention_forms_since(
            org: str, ns: str, after: tuple[int, str], *, upto: int, limit: int, **kw: Any
        ) -> list[entity_link_reads.MentionForm]:
            newest: dict[str, int] = {}
            for n, a, v in self.mentions:
                if n == ns and after[0] <= v <= upto:
                    newest[a] = max(v, newest.get(a, 0))
            past = sorted((v, a) for a, v in newest.items() if (v, a) > after)[:limit]
            return [entity_link_reads.MentionForm(a, v) for v, a in past]

        async def entity_alias_rows(
            org: str, keys: Sequence[int], readable: Sequence[str], **kw: Any
        ) -> list[entity_link_reads.AliasRow]:
            return [
                entity_link_reads.AliasRow(key(org, a), "eng", a, a, a, "external_key")
                for a in self.aliased
                if key(org, a) in keys
            ]

        async def owned_alias_addresses(
            org: str, ns: str, owners: Sequence[str], **kw: Any
        ) -> dict[str, list[str]]:
            return {}

        async def co_mentions_many(
            org: str, ns: str, pairs: Sequence[tuple[Sequence[int], Sequence[int]]], **kw: Any
        ) -> list[int]:
            by_key = {key(org, a): a for ends in self.co for a in ends}
            return [
                self.co.get(frozenset({by_key.get(lk[0], ""), by_key.get(rk[0], "")}), 0)
                for lk, rk in pairs
            ]

        async def changed_since(
            org: str, ns: str, after: tuple[int, str, str], *, upto: int, limit: int, **kw: Any
        ) -> list[EntityRecord]:
            def at(r: EntityRecord) -> tuple[int, str, str]:
                return (r.version, r.kind, r.key)

            rows = [
                r for r in self.records if r.namespace == ns and r.version <= upto and at(r) > after
            ]
            return sorted(rows, key=at)[:limit]

        async def by_keys(
            org: str, nss: Sequence[str], kind: str, keys: Sequence[str], **kw: Any
        ) -> list[EntityRecord]:
            asked = set(keys)
            return [r for r in self.records if r.namespace in nss and r.key in asked]

        async def by_name_keys(
            org: str, ns: str, kind: str, queries: Sequence[Sequence[str]], **kw: Any
        ) -> list[list[EntityRecord]]:
            self.calls.append("by_name_keys")
            return [[r for r in self.records if r.namespace == ns] for _ in queries]

        async def holders_by_match_key(
            org: str, ns: str, kind: str, mks: Sequence[str], **kw: Any
        ) -> dict[str, list[EntityRecord]]:
            self.calls.append("holders")
            out: dict[str, list[EntityRecord]] = {}
            for m in mks:
                held = [r for r in self.records if r.namespace == ns and m in r.match_keys]
                if held:
                    out[m] = held
            return out

        async def read_watermark(org: str, ns: str, **kw: Any) -> pairs_store.Watermark:
            return self.marks.get(ns, pairs_store.Watermark())

        async def write_watermark(org: str, ns: str, w: pairs_store.Watermark, **kw: Any) -> None:
            self.marks[ns] = w
            self.marks_written.append(ns)

        async def insert(rows: Sequence[dict[str, Any]], **kw: Any) -> None:
            if rows:
                self.calls.append("insert")
            for r in rows:
                assert set(r) == set(pairs_store.COLUMNS)
            self.versions += [dict(r) for r in rows]

        async def rows_of_pairs(
            org: str, ns: str, kind: str, pairs: Sequence[tuple[str, str]], **kw: Any
        ) -> list[PairRow]:
            asked = set(pairs)
            return [
                r
                for r in self.rows(ns)
                if r.ends in asked and (not r.decision_id or r.revoked_at is None)
            ]

        async def open_naming(
            org: str, ns: str, kind: str, ends: Sequence[str], *, per_end: int, **kw: Any
        ) -> list[PairRow]:
            asked = set(ends)
            return [
                r
                for r in self.rows(ns)
                if (r.left in asked or r.right in asked) and not r.decision_id and r.state == "open"
            ]

        async def shut_naming(
            org: str, ns: str, kind: str, ends: Sequence[str], *, per_end: int, **kw: Any
        ) -> set[tuple[str, str]]:
            asked = set(ends)
            return {
                r.ends
                for r in self.rows(ns)
                if (r.left in asked or r.right in asked)
                and (r.state != "open" if not r.decision_id else r.revoked_at is None)
            }

        async def open_total(org: str, ns: str, **kw: Any) -> int:
            return len([r for r in self.rows(ns) if not r.decision_id and r.state == "open"])

        async def oldest_open(org: str, ns: str, n: int, **kw: Any) -> list[PairRow]:
            rows = [r for r in self.rows(ns) if not r.decision_id and r.state == "open"]
            return sorted(rows, key=lambda r: (r.opened_at, r.left, r.right))[:n]

        async def expired_dropped(
            org: str, ns: str, *, keep_days: int, limit: int, **kw: Any
        ) -> list[PairCut]:
            cut = self.now - keep_days * 86_400 * 10**9
            return [
                PairCut(r.kind, r.left, r.right, r.version)
                for r in self.rows(ns)
                if not r.decision_id and r.state == "dropped" and r.version < cut
            ][:limit]

        async def delete_suggestions(org: str, ns: str, cuts: Sequence[PairCut], **kw: Any) -> None:
            gone = {(c.kind, c.left, c.right): c.version for c in cuts}
            self.versions = [
                v
                for v in self.versions
                if v["decision_id"]
                or v["version"] > gone.get((v["kind"], v["left_address"], v["right_address"]), -1)
            ]

        for module, name, fake in [
            (sp.org_registry, "work_refused", work_refused),
            (sp.org_registry, "takes_work", lambda org, refused: org not in refused),
            (sp.namespace_ontology, "next_entity_namespace", next_entity_namespace),
            (sp.namespace_ontology, "load_entity_kinds", load_entity_kinds),
            (entity_link_reads, "mention_forms_since", mention_forms_since),
            (entity_link_reads, "entity_alias_rows", entity_alias_rows),
            (entity_link_reads, "owned_alias_addresses", owned_alias_addresses),
            (entity_link_reads, "co_mentions_many", co_mentions_many),
            (records_store, "changed_since", changed_since),
            (records_store, "by_keys", by_keys),
            (records_store, "by_name_keys", by_name_keys),
            (records_store, "holders_by_match_key", holders_by_match_key),
            (pairs_store, "read_watermark", read_watermark),
            (pairs_store, "write_watermark", write_watermark),
            (pairs_store, "insert", insert),
            (pairs_store, "rows_of_pairs", rows_of_pairs),
            (pairs_store, "open_naming", open_naming),
            (pairs_store, "shut_naming", shut_naming),
            (pairs_store, "open_total", open_total),
            (pairs_store, "oldest_open", oldest_open),
            (pairs_store, "expired_dropped", expired_dropped),
            (pairs_store, "delete_suggestions", delete_suggestions),
        ]:
            monkeypatch.setattr(module, name, fake)

    def rows(self, ns: str = "eng") -> list[PairRow]:
        """The newest version of each key, as FINAL reads it."""
        newest: dict[tuple[Any, ...], dict[str, Any]] = {}
        for v in self.versions:
            if v["namespace"] != ns:
                continue
            at = (v["kind"], v["left_address"], v["right_address"], v["decision_id"])
            if at not in newest or v["version"] >= newest[at]["version"]:
                newest[at] = v
        return [pairs_store._row(v) for v in newest.values()]

    def suggestions(self, ns: str = "eng") -> dict[tuple[str, str], PairRow]:
        return {r.ends: r for r in self.rows(ns) if not r.decision_id}

    def age(self, days: int) -> None:
        """Move every stored version `days` into the past."""
        for v in self.versions:
            v["version"] -= days * 86_400 * 10**9


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    yield World(monkeypatch)


def _twins(world: World) -> tuple[EntityRecord, EntityRecord]:
    a = _record("billing", "Billing API", version=10)
    b = _record("billing-v2", "billing-api", version=11)
    world.records += [a, b]
    return a, b


async def _pass(world: World, ns: str = "eng") -> sp.NamespaceOutcome:
    return await sp.namespace_pass(None, ORG, ns)  # type: ignore[arg-type]


async def test_a_pass_writes_each_pair_with_its_evidence_as_its_own(world: World) -> None:
    a, b = _twins(world)
    world.mentions.append(("eng", "entity:service/billing api", 5))
    world.co[frozenset({a.address, b.address})] = 3

    done = await _pass(world)

    got = world.suggestions()
    record_pair = got[pair_ends(a.address, b.address)]
    assert (record_pair.pair_kind, record_pair.state, record_pair.name_score) == (
        "record_record",
        "open",
        1.0,
    )
    assert record_pair.co_mentions == 3 and record_pair.shared_keys == ()
    mention_pairs = [r for r in got.values() if r.pair_kind == "mention_record"]
    assert {r.left for r in mention_pairs} | {r.right for r in mention_pairs} >= {
        "entity:service/billing api"
    }
    assert {v["actor"] for v in world.versions} == {ACTOR}
    assert {v["source_class"] for v in world.versions} == {"derived"}
    assert done.opened == len(got) == 3
    assert world.marks["eng"] == pairs_store.Watermark(
        (5, "entity:service/billing api"), (11, "service", "billing-v2")
    )


async def test_a_rerun_of_the_same_window_writes_nothing(world: World) -> None:
    _twins(world)
    world.mentions.append(("eng", "entity:service/billing api", 5))
    await _pass(world)
    written = len(world.versions)
    world.marks.clear()
    done = await _pass(world)
    assert len(world.versions) == written
    assert (done.opened, done.refreshed) == (0, 0)


async def test_new_evidence_writes_a_version_that_keeps_when_it_opened(world: World) -> None:
    a, b = _twins(world)
    await _pass(world)
    opened = world.suggestions()[pair_ends(a.address, b.address)].opened_at
    world.co[frozenset({a.address, b.address})] = 2
    world.marks.clear()
    done = await _pass(world)
    row = world.suggestions()[pair_ends(a.address, b.address)]
    assert (row.co_mentions, row.opened_at, done.refreshed) == (2, opened, 1)


async def test_an_open_pair_takes_its_records_person_keys_when_they_move(world: World) -> None:
    """A changed record whose pair is not planned again still restates the open pair
    with the person keys of both its records, the other one read by its key."""
    a, b = _twins(world)
    await _pass(world)
    [row] = world.suggestions().values()
    assert row.person_keys == ()
    world.records[:] = [
        dataclasses.replace(a, names=("Ledger",), person_keys=("pk:ada",), version=20),
        dataclasses.replace(b, person_keys=("pk:bo",)),
    ]
    await _pass(world)
    got = world.suggestions()[row.ends]
    assert (got.state, got.person_keys, got.opened_at) == (
        "open",
        ("pk:ada", "pk:bo"),
        row.opened_at,
    )


async def test_a_decided_or_dropped_pair_is_not_opened_again(world: World) -> None:
    a, b = _twins(world)
    await _pass(world)
    [row] = world.suggestions().values()
    for state in ("decided", "dropped"):
        world.versions.append(
            pairs_store.restated_row(
                ORG,
                row,
                state=state,
                reason="",
                version=time.time_ns(),
                actor=ACTOR,
                source_class="derived",
            )
        )
        world.marks.clear()
        assert (await _pass(world)).opened == 0
        assert world.suggestions()[row.ends].state == state


async def test_a_pair_under_a_decision_is_left(world: World) -> None:
    a, b = _twins(world)
    left, right = pair_ends(a.address, b.address)
    decision = {c: None for c in pairs_store.COLUMNS} | {
        "org": ORG,
        "namespace": "eng",
        "kind": "service",
        "left_address": left,
        "right_address": right,
        "decision_id": "d1",
        "pair_kind": "record_record",
        "state": "different",
        "name_score": 0.0,
        "shared_keys": [],
        "co_mentions": 0,
        "person_keys": [],
        "keep": "",
        "reason": "",
        "opened_at": T0,
        "version": 1,
    }
    world.versions.append(decision)
    assert (await _pass(world)).opened == 0
    assert world.suggestions() == {}


async def test_a_shut_pair_planned_again_takes_no_place_in_its_mentions_open_set(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pair its drop keeps shut, planned again beside a new candidate, ranks in none of
    its mention's places: the candidate opens and no open row is outranked."""
    scores = {"r1": 0.9, "r2": 0.8, "r3": 0.7, "r5": 0.65, "r4": 0.6}

    def plan_mention(
        a: str, kind: str, spec: EntitySpec, pool: Sequence[EntityRecord], *, limit: int, **_: Any
    ) -> list[PairEvidence]:
        best = sorted((r for r in pool if r.key in scores), key=lambda r: -scores[r.key])
        return [
            PairEvidence(kind, *pair_ends(a, r.address), "mention_record", scores[r.key], mention=a)
            for r in best[:limit]
        ]

    monkeypatch.setattr(sp, "plan_mention", plan_mention)
    monkeypatch.setattr(sp, "plan_record", lambda *_, **__: [])
    mention = "entity:service/billing api"
    world.records += [_record(k, version=i) for i, k in enumerate(("r1", "r2", "r3", "r4"), 1)]
    world.mentions.append(("eng", mention, 5))
    assert (await _pass(world)).opened == 4
    best = world.suggestions()[pair_ends(mention, "entity:service/r1")]
    world.versions.append(
        pairs_store.restated_row(
            ORG,
            best,
            state="dropped",
            reason="over_cap",
            version=time.time_ns(),
            actor=ACTOR,
            source_class="derived",
        )
    )
    world.records.append(_record("r5", version=6))
    world.mentions.append(("eng", mention, 7))
    done = await _pass(world)
    assert (done.opened, done.outranked) == (1, 0)
    assert {r.right: r.state for r in world.suggestions().values()} == {
        "entity:service/r1": "dropped",
        "entity:service/r2": "open",
        "entity:service/r3": "open",
        "entity:service/r4": "open",
        "entity:service/r5": "open",
    }


async def test_a_mention_whose_best_pairs_are_shut_opens_the_next_best(world: World) -> None:
    """A mention's best candidates whose pairs drops hold take none of its places: with no
    open row to fill them, the next best open in their stead, up to the limit."""
    mention = "entity:service/billing api"
    world.records += [_record(f"billing-{c}", "Billing API", version=1) for c in "abcdef"]
    for r in world.records[:2]:
        world.versions.append(
            pairs_store.pair_row(
                ORG,
                "eng",
                PairEvidence("service", *pair_ends(mention, r.address), "mention_record", 1.0),
                co_mentions=0,
                opened_at=T0,
                version=time.time_ns(),
                actor=ACTOR,
                source_class="derived",
                state="dropped",
                reason="over_cap",
            )
        )
    world.mentions.append(("eng", mention, 5))
    world.marks["eng"] = pairs_store.Watermark(records=(1, "service", "billing-f"))
    done = await _pass(world)
    assert (done.opened, done.outranked) == (4, 0)
    assert {r.right: r.state for r in world.suggestions().values()} == {
        "entity:service/billing-a": "dropped",
        "entity:service/billing-b": "dropped",
        **{f"entity:service/billing-{c}": "open" for c in "cdef"},
    }


@pytest.mark.parametrize("full", [False, True])
async def test_an_open_pair_a_mention_planned_again_leaves_out_gives_up_its_place(
    world: World, monkeypatch: pytest.MonkeyPatch, full: bool
) -> None:
    """A record renamed out of a mention's candidates gives its open pair's place to the next
    best when the mention is planned again, the pair dropped as outranked; past a full pool,
    where a record left out may lie beyond the read, the open pair keeps its stored score."""
    monkeypatch.setattr(sp, "plan_record", lambda *_, **__: [])
    mention = "entity:service/billing api"
    world.records += [_record(f"billing-{c}", "Billing API", version=1) for c in "abcd"]
    world.mentions.append(("eng", mention, 5))
    assert (await _pass(world)).opened == 4
    world.records[0] = dataclasses.replace(world.records[0], names=("Ledger",), version=6)
    world.records.append(_record("billing-e", "Billing API", version=6))
    world.mentions.append(("eng", mention, 7))
    if full:
        monkeypatch.setattr(sp, "POOL_MAX", len(world.records))
    done = await _pass(world)
    states = {r.right: r.state for r in world.suggestions().values()}
    if full:
        assert (done.opened, done.outranked) == (0, 0)
        assert states == {f"entity:service/billing-{c}": "open" for c in "abcd"}
    else:
        assert (done.opened, done.outranked) == (1, 1)
        assert states == {
            "entity:service/billing-a": "dropped",
            **{f"entity:service/billing-{c}": "open" for c in "bcde"},
        }


async def test_a_pair_names_the_same_keys_whichever_of_its_records_changed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two records that share two reused keys each plan their pair, each keeping the
    holders its own side ranks first: the pair is opened once, naming both keys, and a
    pass where only one of them changed plans it alike and writes nothing."""
    monkeypatch.setattr(settings, "knowledge_entity_name_candidates_max", 1)
    phone = "phone:9a1b"
    a = _record("a1", match=[EMAIL, phone], version=1)
    c = _record("b2", match=[phone], version=2)
    b = _record("c3", match=[EMAIL, phone], version=3)
    world.records += [a, c, b]
    done = await _pass(world)
    got = world.suggestions()
    assert got[pair_ends(a.address, b.address)].shared_keys == ("email", "phone")
    assert got[pair_ends(a.address, c.address)].shared_keys == ("phone",)
    assert done.opened == len(got) == len(world.versions) == 2
    for changed in (a, b):
        world.records.remove(changed)
        world.records.append(dataclasses.replace(changed, version=changed.version + 10))
        done = await _pass(world)
        assert (done.records, done.opened, done.refreshed) == (1, 0, 0)
    assert len(world.versions) == 2


async def test_a_dropped_pair_ages_out_whole_then_may_open_again(world: World) -> None:
    _twins(world)
    await _pass(world)
    [row] = world.suggestions().values()
    world.versions.append(
        pairs_store.restated_row(
            ORG,
            row,
            state="dropped",
            reason="outranked",
            version=time.time_ns(),
            actor=ACTOR,
            source_class="derived",
        )
    )
    world.age(DROPPED_KEEP_DAYS - 1)
    world.marks.clear()
    assert (await _pass(world)).aged_out == 0
    world.age(2)
    world.marks.clear()
    done = await _pass(world)
    assert done.aged_out == 1
    # every version of the row is gone, the open one under the drop too
    assert world.versions == []
    world.marks.clear()
    assert (await _pass(world)).opened == 1
    assert world.suggestions()[row.ends].state == "open"


async def test_the_age_out_deletes_inside_its_housekeeping_path(
    census_guard: Callable[[Any], None],
) -> None:
    """Fails when the delete of the suggestions dropped past the keep window runs outside
    `entity.suggestion_expiry`: the strict guard over the census raises on it."""
    row = {"kind": "service", "left_address": "a", "right_address": "b", "version": 1}
    ch = RecordingCH().on(pairs_store.EXPIRED_DROPPED, [row])
    census_guard(ch)
    assert await sp._age_out(ch, ORG, "eng") == 1  # type: ignore[arg-type]
    [delete] = ch.statements("DELETE FROM", kind="execute")
    assert delete.sql == pairs_store.DELETE_SUGGESTIONS
    with pytest.raises(GovernanceBypass):
        governance_journal.observe_statement(delete.sql)


async def test_the_cap_drops_the_oldest_open_suggestions(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        sp.metrics, "record_entity_suggestions", lambda s, n: counted.append((s, n))
    )
    monkeypatch.setattr(settings, "knowledge_entity_suggestions_max", 100)
    for i in range(102):
        world.records.append(_record(f"svc-{i:03}", f"Service {i:03}", version=i + 1))
    world.mentions += [("eng", f"entity:service/service {i:03}", i + 1) for i in range(102)]
    done = await _pass(world)
    assert done.dropped_over_cap == done.opened - 100 > 0
    rows = world.suggestions().values()
    assert len([r for r in rows if r.state == "open"]) == 100
    assert {r.reason for r in rows if r.state == "dropped"} == {"over_cap"}
    assert ("dropped", done.dropped_over_cap) in counted


async def test_a_lowered_cap_drains_a_window_at_a_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass drops at most a window of open suggestions past the cap and says the
    namespace has more, so a cap lowered far under the open count drains over passes."""
    monkeypatch.setattr(settings, "knowledge_entity_suggestions_max", 100)
    monkeypatch.setattr(sp, "PAIRS_PER_PASS_MAX", 2)
    world.versions = [
        pairs_store.pair_row(
            ORG,
            "eng",
            PairEvidence(
                "service", *pair_ends(f"entity:service/a{i:03}", BILLING), "record_record", 0.7
            ),
            co_mentions=0,
            opened_at=T0.replace(second=i % 60, minute=i // 60),
            version=i + 1,
            actor=ACTOR,
            source_class="derived",
        )
        for i in range(105)
    ]
    passes = [await _pass(world) for _ in range(4)]
    assert [(d.dropped_over_cap, d.full) for d in passes] == [
        (2, True),
        (2, True),
        (1, False),
        (0, False),
    ]
    rows = world.suggestions().values()
    assert len([r for r in rows if r.state == "open"]) == 100
    dropped = sorted(r.left for r in rows if r.state == "dropped")
    assert dropped == [f"entity:service/a{i:03}" for i in range(5)]


async def test_the_watermark_is_written_only_when_it_moved(world: World) -> None:
    _twins(world)
    await _pass(world)
    assert world.marks_written == ["eng"]
    await _pass(world)
    assert world.marks_written == ["eng"]


async def test_the_watermark_is_read_with_sequential_consistency(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A window starts right after the one before wrote the watermark, maybe on another
    replica: a plain read could hand back the old one, and the window would be planned,
    written and counted twice."""
    _twins(world)
    held = pairs_store.read_watermark
    sequential: list[bool] = []

    async def read(*args: Any, **kwargs: Any) -> pairs_store.Watermark:
        sequential.append(sequential_reads_var.get())
        return await held(*args, **kwargs)

    monkeypatch.setattr(pairs_store, "read_watermark", read)
    await _pass(world)
    assert sequential == [True]


async def test_a_pass_cut_before_its_watermark_writes_the_same_rows_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _twins(world)

    async def cut(*_: Any, **__: Any) -> None:
        raise RuntimeError("cut")

    real = pairs_store.write_watermark
    monkeypatch.setattr(pairs_store, "write_watermark", cut)
    with pytest.raises(RuntimeError):
        await _pass(world)
    first = world.rows()
    monkeypatch.setattr(pairs_store, "write_watermark", real)
    await _pass(world)
    assert world.rows() == first


async def test_a_namespace_with_no_entity_kind_writes_nothing(world: World) -> None:
    _twins(world)
    world.kinds = {}
    assert await _pass(world) == sp.NamespaceOutcome()
    assert world.versions == [] and world.marks_written == []


async def test_rows_that_share_one_version_are_all_read_past_a_full_window(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One write gives a chunk of records, and a write of links their addresses, one
    version: a window full of rows at that version stops at the last row it read, and
    the next pass reads on from there, so every row is planned once."""
    n = PAIRS_PER_PASS_MAX + 500
    world.records = [_record(f"svc-{i:04}", version=7) for i in range(n)]
    world.mentions = [("eng", f"entity:service/app {i:04}", 9) for i in range(n)]
    planned: list[str] = []

    def plan_record(r: EntityRecord, *_: Any, **__: Any) -> list[Any]:
        planned.append(r.address)
        return []

    def plan_mention(a: str, *_: Any, **__: Any) -> list[Any]:
        planned.append(a)
        return []

    async def no_pools(*_: Any, queries: Sequence[Any] = (), **__: Any) -> list[list[Any]]:
        return [[] for _ in queries]

    monkeypatch.setattr(sp, "plan_record", plan_record)
    monkeypatch.setattr(sp, "plan_mention", plan_mention)
    monkeypatch.setattr(
        records_store,
        "by_name_keys",
        lambda org, ns, kind, queries, **kw: no_pools(queries=queries),
    )
    passes = [await _pass(world) for _ in range(3)]
    assert [(d.records, d.mentions, d.full) for d in passes] == [
        (PAIRS_PER_PASS_MAX, PAIRS_PER_PASS_MAX, True),
        (500, 500, False),
        (0, 0, False),
    ]
    every = {r.address for r in world.records} | {a for _, a, _ in world.mentions}
    assert sorted(planned) == sorted(every)


async def test_a_row_newer_than_the_settle_bound_waits_for_a_later_pass(world: World) -> None:
    """A row may land behind one already read for as long as its version trails the
    clock: a window reads none newer than the settle bound, nor moves past it."""
    _twins(world)
    world.records.append(_record("zeta", version=time.time_ns()))
    assert (await _pass(world)).records == 2
    assert world.marks["eng"].records == (11, "service", "billing-v2")


# --- the walk -------------------------------------------------------------------------------


def _walk(world: World, monkeypatch: pytest.MonkeyPatch, seconds: float = 0.0) -> list[str]:
    """The namespaces each `namespace_pass` reaches, in order; each one takes `seconds`
    of the walk's clock."""
    seen: list[str] = []
    clock = [0.0]

    async def spy(ch: Any, org: str, ns: str) -> sp.NamespaceOutcome:
        seen.append(f"{org}/{ns}")
        clock[0] += seconds
        return sp.NamespaceOutcome()

    monkeypatch.setattr(sp, "namespace_pass", spy)
    monkeypatch.setattr(
        sp, "time", SimpleNamespace(monotonic=lambda: clock[0], time_ns=time.time_ns)
    )
    return seen


async def test_the_walk_leaves_out_refused_orgs_and_resumes_past_the_last_done(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.namespaces = [(ORG, "eng"), (ORG, "ops"), ("other", "eng")]
    world.refused = ["other"]
    seen = _walk(world, monkeypatch)
    passes = Passes(entity_resolution.WORKER, cursor=json.dumps([ORG, "eng"]))
    got = await passes.run(lambda: sp.run(None, deadline=60))  # type: ignore[arg-type]
    assert seen == ["acme/ops"]
    assert not got.behind and passes.cursor == "[]"


async def test_a_walk_cut_at_its_deadline_goes_on_from_there_and_then_starts_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supervisor keeps the last cursor a pass left, an empty one ignored: a walk
    cut at its deadline goes on from there, and once done the next starts at the first
    namespace, so none is left out after a cut."""
    world.namespaces = [(ORG, "a"), (ORG, "b"), (ORG, "c")]
    seen = _walk(world, monkeypatch, seconds=10)
    passes = Passes(entity_resolution.WORKER)
    cut = await passes.run(lambda: sp.run(None, deadline=15))  # type: ignore[arg-type]
    assert cut.behind and seen == ["acme/a", "acme/b"]
    assert passes.cursor == json.dumps([ORG, "b"])
    done = await passes.run(lambda: sp.run(None, deadline=1_000))  # type: ignore[arg-type]
    assert not done.behind and seen[2:] == ["acme/c"] and passes.cursor == "[]"
    await passes.run(lambda: sp.run(None, deadline=2_000))  # type: ignore[arg-type]
    assert seen[3:] == ["acme/a", "acme/b", "acme/c"]


async def test_a_namespace_left_a_full_window_is_passed_again_before_the_walk_goes_on(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace with a backlog ends the walk behind, so the next pass walks
    every namespace again for each of its windows: it is passed again while the pass has
    time, its windows counted together, and the walk ends idle once it is drained."""
    world.namespaces = [(ORG, "a"), (ORG, "b"), (ORG, "c")]
    seen: list[str] = []
    windows = {"b": 3}

    async def spy(ch: Any, org: str, ns: str) -> sp.NamespaceOutcome:
        seen.append(ns)
        windows[ns] = left = windows.get(ns, 1) - 1
        return sp.NamespaceOutcome(mentions=2, full=left > 0)

    monkeypatch.setattr(sp, "namespace_pass", spy)
    passes = Passes(entity_resolution.WORKER)
    got = await passes.run(lambda: sp.run(None, deadline=time.monotonic() + 60))  # type: ignore[arg-type]
    assert seen == ["a", "b", "b", "b", "c"]
    assert not got.behind and (got.namespaces, got.mentions) == (3, 10)
    assert passes.cursor == "[]"


async def test_a_walk_past_its_deadline_is_behind(world: World) -> None:
    got = await sp.run(None, deadline=time.monotonic() - 1)  # type: ignore[arg-type]
    assert got.behind and got.namespaces == 0


async def test_a_supervised_walk_ends_behind_with_a_namespace_budget_left(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supervisor's deadline clock starts before the pass: a walk longer than what is
    left of it starts no namespace with less than NAMESPACE_BUDGET_SECONDS left and
    ends behind, its outcome recorded, before the supervisor would cut it."""
    from server.auth import machines

    async def ready(ch: Any, migration: int) -> bool:
        return True

    world.namespaces = [(ORG, f"n{i:02}") for i in range(30)]
    clock = [0.0]
    starts: list[float] = []

    async def slow(ch: Any, org: str, ns: str) -> sp.NamespaceOutcome:
        starts.append(clock[0])
        clock[0] += 10
        return sp.NamespaceOutcome()

    left = 100.0  # of the supervisor's deadline as the pass starts
    fake = SimpleNamespace(monotonic=lambda: clock[0], time_ns=time.time_ns)
    monkeypatch.setattr(machines, "fleet_at", ready)
    monkeypatch.setattr(sp, "namespace_pass", slow)
    monkeypatch.setattr(sp, "time", fake)
    monkeypatch.setattr(entity_resolution, "time", fake)
    monkeypatch.setattr(pass_context, "time_left", lambda: left - clock[0])
    passes = Passes(entity_resolution.WORKER)
    got = await passes.run(lambda: entity_resolution.run_pass(RecordingCH()))  # type: ignore[arg-type]
    assert got["behind"] and got["namespaces"] == len(starts) == 4
    assert max(starts) < left - entity_resolution.NAMESPACE_BUDGET_SECONDS
    assert clock[0] <= left and passes.cursor == json.dumps([ORG, "n03"])


async def test_a_transient_error_is_retried_then_the_namespace_skipped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.errors import BackendUnavailableError

    tries: list[int] = []

    async def flaky(ch: Any, org: str, ns: str) -> sp.NamespaceOutcome:
        tries.append(1)
        raise BackendUnavailableError("down")

    noted: list[str] = []
    monkeypatch.setattr(sp, "namespace_pass", flaky)
    monkeypatch.setattr(sp, "_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(sp.pass_context, "note_failure", lambda e, what="": noted.append(what))
    got = await sp.run(None, deadline=time.monotonic() + 60)  # type: ignore[arg-type]
    assert len(tries) == 3 and noted == ["entity_resolution.namespace"]
    assert got.namespaces == 0


async def test_a_namespace_that_fails_is_noted_and_the_walk_goes_on(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused statement, or any other error that is not transient, fails its
    namespace once: the walk notes it and goes on, so one namespace cannot stop it."""
    world.namespaces = [(ORG, "a"), (ORG, "b")]
    seen: list[str] = []

    async def failing(ch: Any, org: str, ns: str) -> sp.NamespaceOutcome:
        seen.append(ns)
        if ns == "a":
            raise RuntimeError("Field value too long")
        return sp.NamespaceOutcome()

    monkeypatch.setattr(sp, "namespace_pass", failing)
    passes = Passes(entity_resolution.WORKER)
    ctx: list[Any] = []

    async def body() -> sp.Progress:
        ctx.append(sp.pass_context.current())
        return await sp.run(None, deadline=time.monotonic() + 60)  # type: ignore[arg-type]

    got = await passes.run(body)
    assert seen == ["a", "b"] and got.namespaces == 1
    assert ctx[0].count == 1 and ctx[0].failures[0][:2] == (
        "entity_resolution.namespace",
        "RuntimeError",
    )
    assert passes.cursor == "[]"


async def test_the_worker_waits_for_the_fleet_and_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import machines

    async def behind(ch: Any, migration: int) -> bool:
        return False

    monkeypatch.setattr(machines, "fleet_at", behind)
    _twins(world)
    got = await entity_resolution.run_pass(RecordingCH())  # type: ignore[arg-type]
    assert got == {"waiting": "fleet"}
    assert world.versions == []


# --- statements -----------------------------------------------------------------------------


def test_every_read_by_ends_takes_two_index_branches_and_no_or_across_the_ends() -> None:
    for sql in (pairs_store.OPEN_NAMING, pairs_store.SHUT_NAMING):
        flat = " ".join(sql.split())
        assert flat.count("UNION ALL") == 1
        assert "left_address IN {ends:Array(String)}" in flat
        assert "right_address IN {ends:Array(String)} AND left_address NOT IN" in flat
        assert flat.startswith("SELECT * FROM (") and flat.endswith("LIMIT {n:UInt32}")
    for sql in (
        pairs_store.PAIR_ROWS,
        pairs_store.OPEN_NAMING,
        pairs_store.SHUT_NAMING,
        pairs_store.OPEN_SUGGESTION_FORMS,
    ):
        assert not re.search(r"left_address IN [^)]* OR right_address", sql)


async def test_a_read_by_ends_pages_on_past_a_full_page_and_cuts_no_row() -> None:
    """A record named by more open suggestions than a page serves is read page by page,
    each page read on from the last pair the one before served, so no row naming it is
    cut and each one's person keys follow the record."""
    stored = [
        pairs_store.pair_row(
            ORG,
            "eng",
            PairEvidence(
                "service", *pair_ends(f"entity:service/a{i:03}", BILLING), "mention_record", 0.7
            ),
            co_mentions=0,
            opened_at=T0,
            version=1,
            actor=ACTOR,
            source_class="derived",
        )
        for i in range(120)
    ]

    def page(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        past = [
            r
            for r in stored
            if (r["left_address"], r["right_address"]) > (params["al"], params["ar"])
        ]
        return past[: params["n"]]

    ch = RecordingCH().on("FROM loom.entity_pairs FINAL", page)
    got = await pairs_store.open_naming(ORG, "eng", "service", [BILLING], per_end=50, ch=ch)  # type: ignore[arg-type]
    assert [r.left for r in got] == [r["left_address"] for r in stored]
    assert [(c.params["al"], c.params["n"]) for c in ch.calls] == [
        ("", 50),
        ("entity:service/a049", 50),
        ("entity:service/a099", 50),
    ]
    flat = " ".join(pairs_store.OPEN_NAMING.split())
    assert flat.count("(left_address, right_address) > ({al:String}, {ar:String})") == 2


def test_a_read_of_known_pairs_takes_both_ends_and_is_never_cut() -> None:
    """The filter reads each planned pair by its two ends, the sort key, at most its
    suggestion row and one decision: a decided pair's rows cannot fall past a bound and
    the pair open again."""
    flat = " ".join(pairs_store.PAIR_ROWS.split())
    assert "(left_address, right_address) IN {pairs:Array(Tuple(String, String))}" in flat
    assert "LIMIT 2 BY left_address, right_address LIMIT {n:UInt32}" in flat


async def test_reads_and_deletes_bind_their_lists_a_form_field_at_a_time() -> None:
    """A list a statement binds is cut where it outgrows one form field: the pairs a
    filter reads and the rows an age-out deletes."""
    from server.core.ch_params import FIELD_BYTES, rendered_width

    long = "entity:service/" + "x" * 200
    pairs = [(f"{long}-{i:05}", f"{long}-{i:05}z") for i in range(800)]
    cuts = [PairCut("service", a, b, i) for i, (a, b) in enumerate(pairs)]
    ch = RecordingCH().on("FROM loom.entity_pairs FINAL", [])
    await pairs_store.rows_of_pairs(ORG, "eng", "service", pairs, ch=ch)  # type: ignore[arg-type]
    await pairs_store.delete_suggestions(ORG, "eng", cuts, ch=ch)  # type: ignore[arg-type]
    reads = ch.statements("FROM loom.entity_pairs FINAL")
    deletes = ch.statements("DELETE FROM loom.entity_pairs")
    assert len(reads) > 1 and len(deletes) > 1
    for stmt in [*reads, *deletes]:
        for name, value in stmt.params.items():
            if isinstance(value, list):
                assert sum(map(rendered_width, value)) <= FIELD_BYTES, name
    assert sum(len(s.params["pairs"]) for s in reads) == len(pairs)
    assert sum(len(s.params["cuts"]) for s in deletes) == len(cuts)


async def test_the_decisions_between_wide_ends_or_each_end_inside_its_own_terms() -> None:
    # ends wider than one parameter: each end's terms are ORed inside its own
    # parentheses, and the two ends are ANDed, never ORed across
    ch = RecordingCH().on(pairs_store.TABLE, [])
    wide = [f"entity:person/{n:060}" for n in range(2_000)]
    await pairs_store.decisions_among("acme", "person", [("people", wide)], ch=ch)  # type: ignore[arg-type]
    (read,) = ch.calls
    names = [name for name in read.params if name.startswith("ends")]
    assert len(names) > 1 and sorted(e for n in names for e in read.params[n]) == wide

    def end(column: str) -> str:
        return "(" + " OR ".join(f"{column} IN {{{n}:Array(String)}}" for n in names) + ")"

    both = f"revoked_at IS NULL AND {end('left_address')} AND {end('right_address')} AND ("
    assert both in " ".join(read.sql.split())


def test_aged_out_rows_are_deleted_up_to_their_own_cut_and_decisions_never() -> None:
    flat = " ".join(pairs_store.DELETE_SUGGESTIONS.split())
    assert "decision_id = ''" in flat
    assert "version <= transform(" in flat
    assert "lightweight_deletes_sync = 2" in flat


async def test_a_window_of_changed_records_takes_a_few_statements_per_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2,000 changed records, each holding a key three records of one origin share: per
    200 records one pool statement and one holders statement, and one co-mention count
    per 500 pairs, never a statement a record."""
    recs = [
        _record(f"svc-{i:04}", f"svc {i:04}", match=[f"email:{i // 3:04}"], version=i + 1)
        for i in range(2_000)
    ]
    stored = {r.address: _pool_row(r) for r in recs}

    def holders(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {**row, "mk": m}
            for m in params["mks"]
            for row in stored.values()
            if m in row["match_keys"]
        ]

    ch = (
        RecordingCH()
        .on("ARRAY JOIN {queries", [])
        .on("arrayIntersect(match_keys, {mks", holders)
        .on("FROM loom.address_alias_owners FINAL", [])
        .on("FROM loom.item_link_ends FINAL", [])
        .install(monkeypatch)
    )

    async def changed(*_: Any, **__: Any) -> list[EntityRecord]:
        return recs

    async def none(*_: Any, **__: Any) -> list[Any]:
        return []

    async def kinds(*_: Any) -> dict[str, EntitySpec]:
        return {"service": SPEC}

    monkeypatch.setattr(sp.namespace_ontology, "load_entity_kinds", kinds)
    monkeypatch.setattr(records_store, "changed_since", changed)
    monkeypatch.setattr(entity_link_reads, "mention_forms_since", none)
    monkeypatch.setattr(pairs_store, "rows_of_pairs", none)
    monkeypatch.setattr(pairs_store, "open_naming", none)
    monkeypatch.setattr(pairs_store, "read_watermark", lambda *a, **k: _zero())
    monkeypatch.setattr(pairs_store, "write_watermark", none)
    monkeypatch.setattr(pairs_store, "insert", none)
    monkeypatch.setattr(pairs_store, "open_total", lambda *a, **k: _zero_int())
    monkeypatch.setattr(pairs_store, "expired_dropped", none)

    await sp.namespace_pass(ch, ORG, "eng")  # type: ignore[arg-type]

    def count(needle: str) -> int:
        return len([c for c in ch.calls if needle in c.sql])

    # 667 keys, 1,999 pairs (three of each key's three holders, one of the last two)
    assert count("ARRAY JOIN {queries") == 10
    assert count("arrayIntersect(match_keys, {mks") == 10
    assert count("FROM loom.item_link_ends FINAL") == 4
    assert count("FROM loom.address_alias_owners FINAL") == 4
    [first] = [c for c in ch.calls if "ARRAY JOIN {queries" in c.sql][:1]
    assert len(first.params["queries"]) == records_store.NAME_QUERIES_MAX


async def test_co_mentions_bind_a_form_field_of_keys_at_a_time() -> None:
    """Pairs whose ends own many aliases outgrow one form field before 500 pairs: the
    count is cut into more statements, and each answer goes back to its own pair."""
    from server.core.ch_params import FIELD_BYTES, rendered_width

    pairs = [([i * 1_000 + j for j in range(60)], [10**12 + i]) for i in range(300)]

    def count(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # each pair's count is the least key of its left end, so a wrong index shows
        firsts: dict[int, int] = {}
        for p, side, k in params["ends"]:
            if side == 1:
                firsts[p] = min(k, firsts.get(p, k))
        return [{"p": p, "n": k} for p, k in firsts.items()]

    ch = RecordingCH().on("FROM loom.item_link_ends FINAL", count)
    got = await entity_link_reads.co_mentions_many(ORG, "eng", pairs, ch=ch)  # type: ignore[arg-type]
    assert got == [i * 1_000 for i in range(300)]
    assert len(ch.calls) > 1
    for stmt in ch.calls:
        assert sum(map(rendered_width, stmt.params["keys"])) <= FIELD_BYTES
        assert sum(map(rendered_width, stmt.params["ends"])) <= FIELD_BYTES


# The columns a pool statement selects (`records_store._POOL_RECORD`): a fake answers no
# others, so a record built from a column the pool leaves unread fails here, as it does
# against ClickHouse.
_POOL_COLUMNS = tuple(c.split(" AS ")[-1] for c in records_store._POOL_RECORD.split(", "))


def _pool_row(r: EntityRecord) -> dict[str, Any]:
    """`r` as a pool statement answers it: its `_POOL_COLUMNS` alone."""
    row = dataclasses.asdict(r)
    return {c: row[c] for c in _POOL_COLUMNS}


def _pool_read(stored: Sequence[EntityRecord]) -> Any:
    """Answer `by_name_keys`' statement as ClickHouse does: per query, the records holding
    one of its keys, most keys in common first and then by key, `pool` of each
    (`LIMIT {pool} BY qi`), `limit` in all."""

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = []
        for qi, keys in params["queries"]:
            held = [(len(set(r.name_keys) & set(keys)), r) for r in stored]
            ranked = sorted((h for h in held if h[0]), key=lambda h: (-h[0], h[1].key))
            rows += [{"qi": qi, **_pool_row(r), "overlap": n} for n, r in ranked[: params["pool"]]]
        return rows[: params["limit"]]

    return answer


async def test_a_batched_pool_read_serves_each_name_what_a_one_name_read_does() -> None:
    """The blocking read of many names, cut into statements of NAME_QUERIES_MAX names and
    of a form field's keys, gives each name the pool a read of that name alone gives it,
    a name with no key none."""
    stored = [
        _record(f"r-{i:03}", name_keys=[f"k:{i % 7}", f"k:{i % 11}", f"w:{i % 5}"])
        for i in range(60)
    ]
    queries = [[f"k:{i % 7}", f"w:{i % 3}"] if i % 9 else [] for i in range(450)]
    queries[1] = [f"k:{'x' * 40}{j}" for j in range(2_000)]  # past one form field alone
    ch = RecordingCH().on("ARRAY JOIN {queries", _pool_read(stored))

    async def read(qs: Sequence[Sequence[str]]) -> list[list[EntityRecord]]:
        return await records_store.by_name_keys(
            ORG,
            "eng",
            "service",
            qs,
            history_days=30,
            pool=5,
            ch=ch,  # type: ignore[arg-type]
        )

    batched = await read(queries)
    statements = len(ch.calls)
    alone = [(await read([q]))[0] for q in queries]
    assert batched == alone and any(batched) and batched[0] == []
    assert statements > len(queries) // records_store.NAME_QUERIES_MAX


async def _zero() -> pairs_store.Watermark:
    return pairs_store.Watermark()


async def _zero_int() -> int:
    return 0


async def test_a_retracted_alias_names_no_end_of_a_pair() -> None:
    """A record end is its address and the live aliases it owns: the owner-keyed alias
    read keeps no tombstone, so a document that mentions only a retracted alias gives
    the pair no co-mention."""
    ch = RecordingCH().on(
        "FINAL",
        [{"namespace": "eng", "owner_uri": "entity:service/billing", "alias_address": "x"}],
    )
    owned_read = await entity_link_reads.owned_alias_addresses(
        ORG,
        "eng",
        ["entity:service/billing"],
        ch=ch,  # type: ignore[arg-type]
    )
    [stmt] = ch.calls
    assert "AND removed = 0" in " ".join(stmt.sql.split())
    assert stmt.params["names"] == [("eng", "entity:service/billing", "entity:service/billing")]
    assert owned_read == {"entity:service/billing": ["x"]}
    owned = {"entity:service/billing": ["entity:service/pay"]}
    assert sp._end_keys(ORG, "entity:service/billing", "", owned) == [
        key(ORG, "entity:service/billing"),
        key(ORG, "entity:service/pay"),
    ]
    assert sp._end_keys(ORG, "entity:service/billing", "", {}) == [
        key(ORG, "entity:service/billing")
    ]
    mention = "entity:service/billing api"
    assert sp._end_keys(ORG, mention, mention, owned) == [key(ORG, mention)]
