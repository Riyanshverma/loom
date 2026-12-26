"""`purge_decisions`: its fence, the order of its deletes, every incarnation's id, the
history's mutation held back while entity rows remain, and edges written `deleted` only
for keys whose rows read clean, in ClickHouse and, under Postgres, in the authority, and
with no content send of the namespace still in flight. Also a kept decision's proposals
deleted only while one is stored."""

from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch_params, content_keys, governance_journal, lease_writes, rmt_carry
from server.core.datetimes import UNIX_EPOCH
from server.knowledge.app import resting_documents
from server.memory.app import decision_purge as app
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX
from server.memory.store import decision_purge as store
from server.memory.store import pg_memory
from tests.unit.ch_fake import RecordingCH

ORG = "acme"


def _key(ns: str, k: str) -> tuple[str, str, str, str, str]:
    return (ns, EXTRACTOR_AGENT, "-", "-", k)


class _Edge(SimpleNamespace):
    pass


class _World:
    def __init__(self) -> None:
        self.log: list[str] = []
        self.heads: dict[tuple, Any] = {}
        self.incarnations: dict[str, set[str]] = {}
        self.entity_rows: set[str] = set()  # ids with entity rows
        self.versions_left: set[str] = set()  # keys whose history is still readable
        self.running: dict[str, int] = {}
        self.edges: dict[tuple, list[Any]] = {}
        self.edge_writes: list[tuple[list[Any], dict[str, Any]]] = []
        self.fences: list[dict[str, Any]] = []
        self.fence_fails: set[str] = set()
        self.pg_pairs: list[list[tuple[str, str]]] = []
        self.pg_sagas: list[str] = []
        # Under Postgres: the extractor's record heads and the rows its pending record
        # jobs carry, by key; and the record ids each Postgres step scrubbed.
        self.record_heads: dict[str, set[str]] = {}
        self.pending_records: dict[str, set[str]] = {}
        self.record_scrubs: list[set[str]] = []
        self.deleted_records: list[list[str]] = []
        self.review_ids: list[list[str]] = []
        self.inside = False
        self.instant = False  # a mutation sent finishes before the residue reads
        # The fence block's time, and the content sends each call's wait leaves.
        self.block_s = 57.0
        self.sends_left: list[list[Any]] = []
        self.waits: list[float] = []
        self.focused: list[tuple[str, str, list[str]]] = []  # focus_resting calls
        self.focus_fails = False
        # The identity each store step bound, and the promoted rows' heads under Postgres.
        self.identities: list[tuple[Any, ...]] = []
        self.shared_heads: dict[str, str] = {}
        # The derived purge's one call over the keys taken whole, and the groups that fail.
        self.key_calls: list[tuple[str, list[str], list[tuple[str, ...]]]] = []
        self.failing: set[tuple[str, str, str]] = set()
        # The rows each group's statements were told the call keeps.
        self.kept: list[list[tuple[str, ...]]] = []
        # Each mutation sent: its table and what it binds (ids, or rows by identity and key).
        self.sent: list[tuple[str, list[Any]]] = []
        self.mutations_fail = False
        # The tag each call's mutations carry.
        self.tags: list[str] = []
        # The names each key's rows hold, each prune of the alias map, and a prune that
        # leaves a row. The names a write adds that the read inside the fence sees. The ids
        # of link rows naming a name whose memory row is gone, and of those the ids with a
        # live Postgres head.
        self.names: dict[str, list[str]] = {}
        self.names_in_fence: dict[str, list[str]] = {}
        self.unbacked: set[str] = set()
        self.live_heads: set[str] = set()
        self.prunes: list[dict[str, Any]] = []
        self.prune_fails = False


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    def note(name: str) -> None:
        w.log.append(f"{name}{'@fence' if w.inside else ''}")

    async def heads(keys: list, **kw: Any) -> dict:
        note("heads")
        assert kw == {"sequential": True, "include_tombstoned": True}
        return {k: w.heads[k] for k in keys if k in w.heads}

    async def incarnations(org: str, ns: str, keys: list[str], **kw: Any) -> dict:
        note("incarnations")
        w.identities.append(("incarnations", kw["identity"]))
        return {k: set(w.incarnations.get(k, set())) for k in keys if k in w.incarnations}

    async def record_ids(org: str, ns: str, keys: list[str], **kw: Any) -> dict:
        note("record_ids")
        w.identities.append(("record_ids", kw["identity"], kw["derived"]))
        return {}

    async def shared_keys(org: str, ns: str, keys: list[str], **kw: Any) -> set[str]:
        note("shared_keys")
        return set()

    @contextlib.asynccontextmanager
    async def fenced_many(names: list[str], **kw: Any) -> AsyncIterator[Any]:
        w.fences.append({"names": names, **kw})
        if any(g in w.fence_fails for g in kw.get("gates", ())):
            raise lease_writes.FenceUnavailableError("busy", kind="busy")
        w.inside = True
        try:
            with rmt_carry.under_lease(time.monotonic() + w.block_s):
                yield lambda _v: None
        finally:
            w.inside = False

    async def in_scope(org: str, namespaces: Any, conn: Any = None) -> list[Any]:
        note("sends")
        assert namespaces == ["team"] or len(namespaces) == 1
        return ["row"] if w.sends_left else []

    async def wait_gone(org: str, seen: list[Any], *, until: float | None = None) -> list[Any]:
        assert until is not None
        w.waits.append(until - time.monotonic())
        return w.sends_left.pop(0) if w.sends_left else []

    async def delete_embeddings(org: str, ns: str, keys: list[str], **kw: Any) -> None:
        note(f"embeddings:{kw['vectors']}")

    async def request_index_purge(spec: Any, org: str, ns: str, **kw: Any) -> None:
        assert spec is MEMORY_CHUNK_INDEX
        note(f"chunk_vectors:{kw['vectors']}")

    async def delete_rows(
        org: str, ns: str, keys: list[str], ids: dict, records: list, **kw: Any
    ) -> int:
        note("rows")
        w.deleted_records.append(list(records))
        w.identities.append(("rows", kw["identity"], kw["derived"]))
        w.kept.append(list(kw["kept"]))
        return 1

    async def graph_owned_only(pair: Any, org: str, ns: str, keys: list[str]) -> list[int]:
        note("graph_owned_only")
        return [1]

    async def delete_graph(pair: Any, org: str, ns: str, owned: list[int]) -> int:
        note("graph_delete")
        return 1

    async def delete_links(org: str, ns: str, keys: list[str]) -> int:
        note("links")
        return 4

    async def delete_after_graph(org: str, ns: str, keys: list[str], ids: dict, **kw: Any) -> int:
        note("after_graph")
        return 1

    async def delete_derived(org: str, ns: str, keys: list[str], **kw: Any) -> int:
        note("derived")
        w.identities.append(("derived", kw["identity"]))
        if kw["identity"] in w.failing:
            raise RuntimeError("store down")
        return 1

    async def delete_key_derived(org: str, ns: str, whole: list[str], rows: list) -> int:
        note("key_derived")
        w.key_calls.append((ns, list(whole), list(rows)))
        return 1

    async def delete_reviews(org: str, ns: str, memory_ids: list[str]) -> None:
        note("reviews")
        w.review_ids.append(list(memory_ids))

    async def unfinished(*, tables: Any = store.MUTATION_TABLES) -> dict[str, int]:
        return {t: n for t, n in w.running.items() if t in tables}

    async def send_mutations(org: str, ns: str, rows: dict, *, tag: str = "") -> list[str]:
        """As the store decides: the entity rows by the ids they hold, the history of the
        rows none of whose ids they hold, each table only while it runs none."""
        note("mutations")
        w.tags.append(tag)
        if w.mutations_fail:
            raise RuntimeError("mutations refused")
        held = sorted({i for v in rows.values() for i in v} & w.entity_rows)
        ready = sorted(
            r for r, v in rows.items() if r[3] in w.versions_left and not set(v) & set(held)
        )
        sent = [
            (table, values)
            for table, values in (("entity_edge_rows", held), ("memory_versions", ready))
            if values and table not in w.running
        ]
        if w.instant and ready and "memory_versions" not in w.running:
            w.versions_left -= {r[3] for r in ready}
        w.sent += sent
        return [table for table, _ in sent]

    async def delete_heads(org: str, ns: str, keys: list[str], **kw: Any) -> None:
        note("heads_delete")
        w.identities.append(("heads_delete", kw["identity"]))

    async def residue(org: str, ns: str, keys: list[str], ids: dict, **kw: Any) -> dict[str, int]:
        note("residue")
        owner = {i: k for k, v in ids.items() for i in v}
        left = {k: 1 for k in keys if k in w.versions_left}
        for i in w.entity_rows:
            if i in owner:
                left[owner[i]] = left.get(owner[i], 0) + 1
        return left

    async def edges_of_decisions(org: str, keys: list) -> dict:
        note("edges")
        return {k: w.edges.get(k, [_Edge(key=k, state="live")]) for k in keys}

    async def set_edge_state(edges: list, **kw: Any) -> int:
        note("set_edge_state")
        w.edge_writes.append((list(edges), kw))
        return len(edges)

    async def downgrade(org: str, ns: str, key: str) -> tuple[int, int]:
        note("downgrade")
        return 0, 0

    async def announce(changes: list, **_: Any) -> bool:
        note("announce")
        return True

    async def delete_pg(org: str, pairs: list, *, rows: list, saga: str = "") -> int:
        note("pg")
        ns = rows[0]["namespace"]
        w.pg_pairs.append(list(pairs))
        w.pg_sagas.append(saga)
        gone = set(pairs)
        w.heads = {k: h for k, h in w.heads.items() if (k[1], h.memory_id) not in gone}
        w.shared_heads = {k: i for k, i in w.shared_heads.items() if (ns, i) not in gone}
        return len(pairs)

    async def pg_heads(keys: list, **kw: Any) -> dict:
        note("pg_heads")
        assert kw == {"include_tombstoned": True}
        return {k: w.heads[k] for k in keys if k in w.heads}

    async def pg_record_ids(org: str, ns: str, keys: list[str], **kw: Any) -> dict[str, set[str]]:
        note("pg_record_ids")
        w.identities.append(("pg_record_ids", kw["writer"], kw["schemas"]))
        out: dict[str, set[str]] = {}
        for held in (w.record_heads, w.pending_records):
            for k in keys:
                if k in held:
                    out.setdefault(k, set()).update(held[k])
        return out

    async def purge_record_heads(
        org: str, ns: str, keys: list[str], record_ids: set[str], **kw: Any
    ) -> dict[str, set[str]]:
        note("pg_records")
        gone = {k: w.record_heads.pop(k) for k in keys if k in w.record_heads}
        w.record_scrubs.append(set(record_ids).union(*gone.values()))
        w.pending_records = {k: v for k, v in w.pending_records.items() if k not in keys}
        return gone

    async def pg_record_heads(org: str, ns: str, keys: list[str], **kw: Any) -> set[str]:
        note("pg_record_heads")
        return {k for k in keys if k in w.record_heads}

    async def wait_projections(org: str, ns: str, *, wait_s: float) -> None:
        note("wait_projections")
        assert wait_s > 0

    async def names_held(org: str, ns: str, keys: list[str], ids: dict, **kw: Any) -> list[str]:
        note("names")
        held = {n for k in keys for n in w.names.get(k, ())}
        if w.inside:
            held.update(n for k in keys for n in w.names_in_fence.get(k, ()))
        return sorted(held)

    async def links_without_rows(org: str, ns: str, names: Any) -> set[str]:
        note("links_without_rows")
        return set(w.unbacked)

    async def heads_by_ids(org: str, ns: str, ids: list[str]) -> dict[str, Any]:
        note("heads_by_ids")
        return {i: {} for i in ids if i in w.live_heads}

    async def prune_names(org: str, candidates: set, *, others: str, params: dict) -> int:
        note("prune")
        w.prunes.append({"candidates": candidates, "others": others, **params})
        if w.prune_fails:
            raise app.entity_names.EntityNamesLeft("1 alias map row still names an erased name")
        return len(candidates)

    monkeypatch.setattr(app, "memory_rows_by_identity_keys", heads)
    for name, fn in {
        "incarnations": incarnations,
        "record_ids": record_ids,
        "shared_keys": shared_keys,
        "delete_embeddings": delete_embeddings,
        "delete_rows": delete_rows,
        "request_index_purge": request_index_purge,
        "graph_owned_only": graph_owned_only,
        "delete_graph": delete_graph,
        "delete_links": delete_links,
        "delete_after_graph": delete_after_graph,
        "delete_derived": delete_derived,
        "delete_key_derived": delete_key_derived,
        "unfinished_mutations": unfinished,
        "send_mutations": send_mutations,
        "delete_heads": delete_heads,
        "residue": residue,
        "names_held": names_held,
        "links_without_rows": links_without_rows,
    }.items():
        monkeypatch.setattr(app.store, name, fn)
    monkeypatch.setattr(app.entity_names, "prune_names", prune_names)
    monkeypatch.setattr(app.graph_write_marks, "wait_projections", wait_projections)
    monkeypatch.setattr(app.lease_writes, "fenced_many", fenced_many)
    monkeypatch.setattr(app.decision_sources, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(app.decision_sources, "set_edge_state", set_edge_state)
    monkeypatch.setattr(app, "downgrade_consolidated_dependents", downgrade)
    monkeypatch.setattr(app.webhooks, "announce", announce)
    monkeypatch.setattr(app, "memory_change", lambda r, v: {"memory_id": r.memory_id, "v": v})
    monkeypatch.setattr(app.pg_memory, "delete_pg_memory_keys", delete_pg)
    monkeypatch.setattr(app.pg_memory, "heads_by_keys", pg_heads)
    monkeypatch.setattr(app.pg_memory, "heads_by_ids", heads_by_ids)
    monkeypatch.setattr(app.pg_records, "record_ids_of", pg_record_ids)
    monkeypatch.setattr(app.pg_records, "purge_writer_heads", purge_record_heads)
    monkeypatch.setattr(app.pg_records, "writer_head_keys", pg_record_heads)

    async def promoted_heads(org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        note("pg_shared_heads")
        return {
            k: app.pg_shared.PromotedHead(w.shared_heads[k], None)
            for k in keys
            if k in w.shared_heads
        }

    monkeypatch.setattr(app.pg_shared, "promoted_heads", promoted_heads)
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    monkeypatch.setattr(app.decision_reviews, "delete_by_memory_ids", delete_reviews)
    monkeypatch.setattr(app.content_deliveries, "in_scope", in_scope)
    monkeypatch.setattr(app.content_deliveries, "wait_gone", wait_gone)

    async def focus_resting(org: str, ns: str, keys: list[str]) -> int:
        note("focus_resting")
        w.focused.append((org, ns, list(keys)))
        if w.focus_fails:
            raise RuntimeError("focus store down")
        return len(keys)

    monkeypatch.setattr(resting_documents, "focus_resting", focus_resting)
    return w


def _head(memory_id: str) -> Any:
    return SimpleNamespace(
        memory_id=memory_id,
        tombstoned_at=None,
        version=7,
        org=ORG,
        namespace="team",
        agent=EXTRACTOR_AGENT,
        user_id="-",
        session_id="-",
        memory_key="decision:a",
    )


async def test_mutations_behind_reads_each_table(monkeypatch: pytest.MonkeyPatch) -> None:
    real = store.unfinished_mutations
    for running, behind in (
        ({"memory_versions": 2}, True),
        ({"memory_versions": 1, "entity_edge_rows": 1, "entity_triple_rows": 1}, False),
        ({}, False),
    ):

        async def unfinished(*, tables: Any = store.MUTATION_TABLES, r: Any = running) -> dict:
            return r

        monkeypatch.setattr(app.store, "unfinished_mutations", unfinished)
        assert await app.mutations_behind() is behind
    ch = RecordingCH().on("system.mutations", [{"table": "memory_versions", "n": 2}])
    assert await real(ch=ch) == {"memory_versions": 2}
    assert "GROUP BY table" in ch.calls[0].sql
    assert ch.calls[0].params["tables"] == list(store.MUTATION_TABLES)


async def test_only_the_extractors_decisions_are_purged(world: _World) -> None:
    with pytest.raises(ValueError):
        await app.purge_decisions(
            ORG, [("team", "someone", "-", "-", "k")], cause="retention", pass_id="p", vectors="now"
        )
    assert world.log == []


async def test_keys_of_another_identity_are_purged_without_lineage(world: _World) -> None:
    shared = ("-", "-", "-")
    world.instant = True
    world.versions_left = {"proven_query:q:1"}
    keys = [("team", *shared, "proven_query:q:1"), ("team", *shared, "proven_query:q:2")]
    with pytest.raises(ValueError):
        await app.purge_keys(
            ORG,
            [*keys, _key("team", "decision:a")],
            identity=shared,
            lineage=False,
            cause="erasure",
            pass_id="s1",
            vectors="now",
        )
    assert world.log == []
    confirmed = await app.purge_keys(
        ORG,
        keys,
        identity=shared,
        lineage=False,
        cause="erasure",
        pass_id="s1",
        vectors="now",
        tag="erasure:s1:step",
    )
    # Both keys' rows read clean once the history's mutation ran; no edge is read or
    # written and no page is queued. Every mutation carries the caller's tag.
    assert confirmed == keys
    assert world.tags and set(world.tags) == {"erasure:s1:step"}
    assert not {"edges", "set_edge_state", "focus_resting"} & set(world.log)
    assert world.edge_writes == [] and world.focused == []
    assert {step[1] for step in world.identities if step[0] == "incarnations"} == {shared}


async def test_the_deletes_run_inside_the_fence_and_the_rest_outside(world: _World) -> None:
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m2")}
    world.incarnations = {"decision:a": {"m1"}}
    world.versions_left = {"decision:a", "decision:b"}
    world.instant = True
    keys = [_key("team", "decision:a"), _key("team", "decision:b"), _key("team", "decision:c")]
    confirmed = await app.purge_decisions(
        ORG,
        keys,
        cause="retention",
        pass_id="p1",
        vectors="window",
        due_by=datetime(2026, 12, 4, tzinfo=UTC),
    )
    assert confirmed == 3
    (fence,) = world.fences
    assert fence["wait_s"] > 0 and fence["gates"] and fence["names"]
    assert fence["names"] == sorted(fence["names"])
    assert world.log == [
        "heads",
        "incarnations",
        "record_ids",
        "pg_record_ids",
        "shared_keys",
        "wait_projections",
        "names",
        "names@fence",
        "pg@fence",
        "pg_records@fence",
        "sends@fence",
        "embeddings:window@fence",
        "rows@fence",
        # The chunk index's purge, once the chunks it copies are gone.
        "chunk_vectors:window@fence",
        "graph_owned_only@fence",
        "graph_delete@fence",
        "graph_owned_only@fence",
        "graph_delete@fence",
        "links@fence",
        "after_graph@fence",
        "reviews@fence",
        "heads_delete@fence",
        "mutations@fence",
        "downgrade",
        "downgrade",
        "downgrade",
        "announce",
        "residue",
        "pg_heads",
        "pg_record_heads",
        "edges",
        "set_edge_state",
        "focus_resting",
    ]
    # every incarnation's id reaches Postgres, and their review records go with them
    assert sorted(world.pg_pairs[0]) == [("team", "m1"), ("team", "m2")]
    assert world.review_ids == [["m1", "m2"]]
    # the group's one send of its history's mutation, the rows with a history left
    assert world.sent == [
        ("memory_versions", [(*store.EXTRACTOR, k) for k in ("decision:a", "decision:b")])
    ]
    (written, kw) = world.edge_writes[0]
    assert kw == {"state": "deleted", "cause": "retention", "pass_id": "p1"}
    assert len(written) == 3


async def test_the_names_only_the_group_holds_are_pruned_before_its_rows_go_and_after(
    world: _World,
) -> None:
    """The names the group's rows hold go to the prune before the fence, and with those a
    write added inside it, again once the rows are gone. No row of an id the key held, and
    no link row whose memory row is gone, holds one, unless Postgres still holds a live
    head of its id (a publication pending)."""
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m2")}
    world.incarnations = {"decision:a": {"m1"}}
    world.names = {"decision:a": ["ana ruiz", "friday"]}
    world.names_in_fence = {"decision:a": ["monday"]}
    world.unbacked = {"x1", "x2"}
    world.live_heads = {"x2"}
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="erasure", pass_id="p", vectors="now") == 1
    others, params = store.name_holders({"m1", "m2", "x1"})
    before, after = world.prunes
    assert before == {
        "candidates": {("team", "ana ruiz"), ("team", "friday")},
        "others": others,
        **params,
    }
    assert after == {**before, "candidates": before["candidates"] | {("team", "monday")}}
    log = world.log
    assert log.index("wait_projections") < log.index("names") < log.index("prune")
    assert log.index("prune") < log.index("names@fence") < log.index("pg@fence")
    last = len(log) - 1 - log[::-1].index("prune")
    assert log.index("heads_delete@fence") < log.index("wait_projections", last - 4) < last
    assert last < log.index("residue")


async def test_a_prune_that_leaves_a_name_fails_the_group_before_its_rows_go(
    world: _World,
) -> None:
    """A row left naming a pruned name raises before the fence, so none of the group's
    rows goes and the next call reads its names again; no edge is written."""
    world.names = {"decision:a": ["ana ruiz"]}
    world.prune_fails = True
    keys = [_key("team", "decision:a")]
    with pytest.raises(app.entity_names.EntityNamesLeft):
        await app.purge_decisions(ORG, keys, cause="erasure", pass_id="p", vectors="now")
    assert world.log[-1] == "prune" and world.fences == [] and world.edge_writes == []


async def test_a_busy_fence_leaves_its_group_for_the_next_call(world: _World) -> None:
    from server.memory.store import refusals

    gate = refusals.forget_fence(
        [
            {
                "org": ORG,
                "namespace": "one",
                "agent": EXTRACTOR_AGENT,
                "user_id": "-",
                "session_id": "-",
                "memory_key": "k",
            }
        ]
    ).gates[0]
    world.fence_fails = {gate}
    confirmed = await app.purge_decisions(
        ORG, [_key("one", "k"), _key("two", "k")], cause="retention", pass_id="p", vectors="now"
    )
    assert confirmed == 1
    assert world.log.count("residue") == 1 and world.log.count("pg@fence") == 1


async def test_a_key_committed_again_during_the_deletes_stays_unconfirmed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres a delivery's send holds no stripe, so a key committed again after the
    purge's Postgres delete can land between its ClickHouse deletes: its head keeps the key
    unconfirmed until a call removes it from both stores."""
    head = (ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a")
    world.heads = {head: _head("m1")}
    commits = [_head("m2")]

    async def delete_embeddings(org: str, ns: str, keys: list[str], **kw: Any) -> None:
        if commits:
            world.heads[head] = commits.pop()

    monkeypatch.setattr(app.store, "delete_embeddings", delete_embeddings)
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.edge_writes == []
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.pg_pairs == [[("team", "m1")], [("team", "m2")]]
    assert len(world.edge_writes) == 1


async def test_a_content_send_left_at_the_budget_keeps_the_group_for_the_next_call(
    world: _World,
) -> None:
    """Under Postgres the namespace's content delivery rows are read after the Postgres
    deletes and waited for up to half the fence block's time left; the ClickHouse deletes
    run whatever the wait left, and a row still there answers 0 with no residue read and
    no edge written. The next call, the row gone, deletes again and confirms."""
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m1")}
    world.block_s = 40.0
    world.sends_left = [["row"]]
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert 19 < world.waits[0] <= 20
    first = world.log[: world.log.index("downgrade")]
    assert first.index("pg@fence") < first.index("sends@fence") < first.index("rows@fence")
    assert "announce" in world.log
    assert "residue" not in world.log and world.edge_writes == []
    world.log.clear()
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert "sends@fence" in world.log and "rows@fence" in world.log
    assert "residue" in world.log and len(world.edge_writes) == 1


async def test_a_content_send_that_answers_in_the_wait_is_purged_in_one_call(
    world: _World,
) -> None:
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m1")}
    world.sends_left = [[]]  # the row went while the purge waited
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.waits and len(world.edge_writes) == 1


async def test_the_wait_for_content_sends_runs_inside_a_fence() -> None:
    with pytest.raises(RuntimeError, match="inside its fence"):
        await app._content_sends_left(ORG, "team")


async def test_clickhouse_alone_reads_no_postgres_heads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app.pg, "enabled", lambda: False)
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m1")}
    world.record_heads = {"decision:a": {"r1"}}
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert not [step for step in world.log if step.startswith("pg")]
    assert "sends@fence" not in world.log
    assert world.deleted_records == [[]]


async def test_postgres_record_heads_and_pending_rows_go_first_then_clickhouse(
    world: _World,
) -> None:
    """A record whose send is pending is in no ClickHouse table: its id comes from the
    record job, and the Postgres step scrubs it with the heads' ids before any
    ClickHouse delete, which names them all."""
    world.record_heads = {"decision:a": {"r1"}}
    world.pending_records = {"decision:b": {"r2"}}
    keys = [_key("team", "decision:a"), _key("team", "decision:b")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 2
    assert world.record_scrubs == [{"r1", "r2"}]
    assert world.deleted_records == [["r1", "r2"]]
    steps = [step for step in world.log if step.endswith("@fence") and step != "names@fence"]
    assert steps[:4] == ["pg@fence", "pg_records@fence", "sends@fence", "embeddings:now@fence"]
    assert world.record_heads == {} and world.pending_records == {}
    assert world.pg_sagas == [""]


async def test_an_erasures_purge_names_its_saga_to_the_postgres_delete(world: _World) -> None:
    """A speaker erasure's purge passes its saga, so the mark of the keys it deletes raises
    that saga's receipt (`keys_retired`)."""
    keys = [_key("team", "decision:a")]
    assert (
        await app.purge_decisions(
            ORG, keys, cause="erasure", pass_id="e1", vectors="now", saga="e1"
        )
        == 1
    )
    assert world.pg_sagas == ["e1"]


async def test_a_record_head_committed_after_the_reads_is_purged_in_clickhouse_too(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that committed between the reads and the record lock left a head the
    reads missed: the Postgres step deletes it and names it, so its rows a send may have
    landed are deleted from ClickHouse with the rest."""
    real = app.pg_memory.delete_pg_memory_keys

    async def delete_pg(org: str, pairs: list, *, rows: list, saga: str = "") -> int:
        world.record_heads["decision:a"] = {"r9"}
        return await real(org, pairs, rows=rows, saga=saga)

    monkeypatch.setattr(app.pg_memory, "delete_pg_memory_keys", delete_pg)
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.record_scrubs == [{"r9"}] and world.deleted_records == [["r9"]]


async def test_a_record_head_written_during_the_deletes_keeps_its_key_unconfirmed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write after the record lock commits a new head the next call removes: until
    then its key's edges stay live."""
    writes = [{"r2"}]

    async def delete_embeddings(org: str, ns: str, keys: list[str], **kw: Any) -> None:
        if writes:
            world.record_heads["decision:a"] = writes.pop()

    monkeypatch.setattr(app.store, "delete_embeddings", delete_embeddings)
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.edge_writes == []
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.record_scrubs == [set(), {"r2"}]


async def test_a_group_with_entity_rows_waits_one_more_call_for_its_history(
    world: _World,
) -> None:
    world.heads = {(ORG, "team", EXTRACTOR_AGENT, "-", "-", "decision:a"): _head("m2")}
    world.incarnations = {"decision:a": {"m1", "m2"}}
    world.entity_rows = {"m1"}
    world.versions_left = {"decision:a"}
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.sent == [("entity_edge_rows", ["m1"])]
    assert "heads_delete@fence" in world.log and world.edge_writes == []
    # the entity mutation finished
    world.entity_rows = set()
    world.sent.clear()
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.sent == [("memory_versions", [(*store.EXTRACTOR, "decision:a")])]
    # the history's mutation finished
    world.versions_left = set()
    world.sent.clear()
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.sent == []


async def test_an_unfinished_history_mutation_is_not_queued_again(world: _World) -> None:
    world.versions_left = {"decision:a"}
    world.running = {"memory_versions": 1}
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.sent == [] and "rows@fence" in world.log


async def test_six_hundred_keys_go_in_two_groups(world: _World) -> None:
    keys = [_key("team", f"decision:{i:04d}") for i in range(600)]
    world.versions_left = {k[4] for k in keys}
    await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now")
    assert len(world.fences) == 2
    assert [table for table, _ in world.sent] == ["memory_versions"] * 2


async def test_an_erasure_deletes_every_edge_and_another_cause_the_live_ones(world: _World) -> None:
    k = _key("team", "decision:a")
    world.edges = {k: [_Edge(key=k, state="deleted"), _Edge(key=k, state="live")]}
    await app.purge_decisions(ORG, [k], cause="retention", pass_id="p", vectors="now")
    assert [e.state for e in world.edge_writes[-1][0]] == ["live"]
    await app.purge_decisions(ORG, [k], cause="erasure", pass_id="p", vectors="now")
    assert [e.state for e in world.edge_writes[-1][0]] == ["deleted", "live"]


async def test_a_group_too_wide_for_one_field_is_cut(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = [_key("team", f"decision:{i:016x}") for i in range(500)]
    world.incarnations = {
        k[4]: {f"{i:08d}-0000-0000-0000-{j:012d}" for j in range(40)} for i, k in enumerate(keys)
    }
    world.names = {keys[0][4]: ["ana ruiz"]}
    parts: list[dict] = []
    checked: list[tuple[list[str], dict]] = []

    async def delete_rows(
        org: str, ns: str, part: list[str], ids: dict, records: list, **kw: Any
    ) -> int:
        parts.append(ids)
        return 1

    async def residue(org: str, ns: str, part: list[str], ids: dict, **kw: Any) -> dict[str, int]:
        checked.append((list(part), ids))
        return {}

    monkeypatch.setattr(app.store, "delete_rows", delete_rows)
    monkeypatch.setattr(app.store, "residue", residue)
    confirmed = await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now")
    assert len(parts) > 1 and confirmed == 500
    # the residue check binds the same parts as the deletes, never the whole group
    assert [ids for _, ids in checked] == parts
    assert sorted(k for part, _ in checked for k in part) == sorted(k[4] for k in keys)
    for ids in parts:
        width = 2 + sum(ch_params.rendered_width(i) for v in ids.values() for i in v)
        assert width <= ch_params.FIELD_BYTES
    # the prune of the group's names holds none of its ids a holder, bound a field at a time
    every = {i for ids in parts for v in ids.values() for i in v}
    others, params = app.store.name_holders(every)
    assert len(params) > 1 and all(ch_params.fits(ids) for ids in params.values())
    for prune in world.prunes:
        assert prune["others"] == others
        assert {i for name in params for i in prune[name]} == every


async def test_the_embeddings_go_before_their_vectors_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any]] = []

    async def within(spec: Any, org: str, ns: str, **kw: Any) -> None:
        calls.append(("within", kw.get("due_by")))

    async def now(spec: Any, org: str, ns: str, **kw: Any) -> None:
        calls.append(("now", kw.get("due_by")))

    monkeypatch.setattr(store.index_state, "request_purge_within", within)
    monkeypatch.setattr(store.index_state, "request_purge", now)
    ch = RecordingCH()
    due = datetime(2026, 12, 4, tzinfo=UTC)
    await store.delete_embeddings(ORG, "team", ["k"], vectors="now", ch=ch)
    await store.delete_embeddings(ORG, "team", ["k"], vectors="window", due_by=due, ch=ch)
    assert calls == [("now", None), ("within", due)]
    assert all("memory_embeddings" in s.sql for s in ch.statements(kind="execute"))


async def test_graph_ownership_binds_the_unshared_keys() -> None:
    ch = RecordingCH().on("cityHash64", [{"h": 11}])
    owned = await store.graph_owned_only(store.GRAPH_PAIRS[0], ORG, "team", ["k1"], ch=ch)
    assert owned == [11]
    read = ch.calls[0]
    assert read.params == {"org": ORG, "ns": "team", "keys": ["k1"]}
    assert "countIf(memory_key NOT IN {keys:Array(String)}) = 0" in read.sql
    await store.delete_graph(store.GRAPH_PAIRS[0], ORG, "team", owned, ch=ch)
    assert "DELETE FROM loom.entity_edges" in ch.calls[1].sql


@pytest.mark.parametrize("pair", store.GRAPH_PAIRS, ids=lambda pair: pair[0])
async def test_the_graph_delete_is_inside_the_purges_path(
    census_guard: Callable[[Any], None], pair: tuple[str, str, str]
) -> None:
    """The purge deletes the graph rows only its keys link inside `decision.purge`, the
    one path it holds."""
    ch = RecordingCH()
    census_guard(ch)
    with governance_journal.not_journalled("decision.purge"):
        assert await store.delete_graph(pair, ORG, "team", [11], ch=ch) == 1
    assert f"DELETE FROM {pair[0]} " in ch.calls[0].sql


async def test_residue_counts_every_incarnation_for_its_key() -> None:
    ch = RecordingCH()
    ch.on("FROM loom.memory WHERE", [])
    ch.on("FROM loom.memory_versions", [])
    ch.on("FROM loom.entity_edge_rows", [{"id": "m1", "n": 2}])
    ch.on("FROM loom.entity_triple_rows", [])
    left = await store.residue(ORG, "team", ["K"], {"K": {"m1", "m2"}}, ch=ch)
    assert left == {"K": 2}
    for s in ch.calls[2:]:
        assert sorted(s.params["ids"]) == ["m1", "m2"]


async def test_a_kept_decisions_proposals_are_deleted_only_while_one_is_stored() -> None:
    # The first read finds one stored and the delete goes; a rerun's read finds none and
    # sends no delete.
    ch = RecordingCH().on("FROM loom.decision_proposals", [{"n": 1}], times=1)
    ch.on("FROM loom.decision_proposals", [{"n": 0}])
    key = _key("team", "decision:a")
    for _ in range(2):
        await store.delete_proposals(ORG, key, ["p1", "p1"], ch=ch)
    assert len(ch.statements("SELECT count() AS n FROM loom.decision_proposals")) == 2
    (delete,) = ch.statements("DELETE FROM loom.decision_proposals", kind="execute")
    assert delete.params["ids"] == ["p1"] and delete.params["key"] == "decision:a"
    await store.delete_proposals(ORG, key, [], ch=ch)
    assert len(ch.calls) == 3


async def test_the_census_counts_the_edges_naming_a_deleted_proposal() -> None:
    """Fails when the census of a kept decision with deleted proposals and no scrubbed
    version leaves out the edges whose quotes support only those proposals."""
    ch = RecordingCH().on("SELECT count() AS n FROM loom.decision_sources", [{"n": 1}])
    ch.on("SELECT count() AS n FROM loom.decision_proposals", [{"n": 0}])
    key = _key("team", "decision:a")
    left = await store.scrub_left(ORG, "team", [], [], [], [(key, "p1")], ch=ch)
    assert left == {"loom.decision_sources": 1}
    edges, _proposals = ch.statements()
    assert edges.params["stamped"] == ["p1"] and edges.params["stamped_keys"] == ["decision:a"]
    assert "IN {stamped:Array(String)}" in edges.sql


async def test_the_postgres_delete_is_one_transaction_in_the_commits_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.domain import pg_followers
    from server.memory.store import refusals

    sent: list[str] = []
    marks: list[tuple[Any, ...]] = []

    class Conn:
        async def execute(self, sql: str, *args: Any) -> None:
            sent.append(sql)
            if sql == content_keys._MARK:
                marks.append(args)

        async def fetchval(self, sql: str, *args: Any) -> int:
            sent.append(sql)
            return 0

        async def fetchrow(self, sql: str, *args: Any) -> dict:
            sent.append(sql)
            return {"n": 1, "left_s": [2.5], "live": 1}

        @contextlib.asynccontextmanager
        async def transaction(self) -> AsyncIterator[None]:
            sent.append("BEGIN")
            yield
            sent.append("COMMIT")

    @contextlib.asynccontextmanager
    async def dedicated(**kw: Any) -> AsyncIterator[Conn]:
        assert kw == {"session_class": "long"}
        yield Conn()

    async def lock(conn: Any, rows: Any, **_: Any) -> None:
        sent.append("lock_postgres")

    async def scrub(conn: Any, org: str, pairs: Any) -> list[float]:
        sent.append(f"scrub_memories {[(ns, str(m)) for ns, m in pairs]}")
        return [1.0]

    async def apply(conn: Any, org: str, kind: Any, delta: int, **_: Any) -> None:
        sent.append(f"usage_counts.apply {delta}")

    waited: list[list[float]] = []

    async def wait_out(leases: Any) -> None:
        sent.append("wait_out")
        waited.append(list(leases))

    monkeypatch.setattr(pg_memory.pg, "dedicated", dedicated)
    monkeypatch.setattr(pg_memory.pg, "wait_out", wait_out)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(pg_memory.jobs, "scrub_memories", scrub)
    monkeypatch.setattr(pg_memory.usage_counts, "apply", apply)
    one = "00000000-0000-0000-0000-000000000001"
    pairs = [("team", one), ("team", one)]
    rows = [{"org": ORG, "namespace": "team"}]
    n = await pg_memory.delete_pg_memory_keys(ORG, pairs, rows=rows, saga="e1")
    assert n == 1
    order = [
        "BEGIN",
        "lock_postgres",
        "FROM loom.memory_current c WHERE",
        "loom.scope_generations",
        "FOR UPDATE OF d",
        pg_followers.lock_markers_sql(pg_memory._pairs_where("r.")),
        pg_followers.lock_late_sql(pg_memory._pairs_where("r.")),
        "DELETE FROM loom.memory_usage_counters",
        # the deliveries, found by seq in the journal rows deleted after them
        "DELETE FROM loom.memory_deliveries d USING owed",
        pg_followers.delete_followers_sql(pg_memory._pairs_where("r.")),
        "DELETE FROM loom.memory_current",
        # the promoted rows' heads at the same ids; their sources go by cascade
        "DELETE FROM loom.shared_current",
        pg_followers.DELETE_CONTENT_KEYS_SQL,
        f"scrub_memories {[('team', one)]}",
        "usage_counts.apply -1",
        content_keys._MARK,
        "COMMIT",
        "wait_out",
    ]
    at = [next(i for i, sql in enumerate(sent) if needle in sql) for needle in order]
    assert at == sorted(at)
    # The deliveries are found by seq in the journal, as an erasure page's are.
    (locking,) = [sql for sql in sent if sql.startswith("SELECT 1 FROM loom.memory_deliveries d")]
    assert "FROM loom.memory_journal r WHERE" in locking
    # one statement scrubs every pair's jobs
    assert sum(sql.startswith("scrub_memories") for sql in sent) == 1
    assert waited == [[2.5, 1.0]]
    # The mark, last, raises the saga's receipt.
    assert marks == [(ORG, ["e1"])]


async def test_no_pairs_send_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def dedicated(**_: Any) -> Any:
        raise AssertionError("no transaction for no pairs")

    monkeypatch.setattr(pg_memory.pg, "dedicated", dedicated)
    assert await pg_memory.delete_pg_memory_keys(ORG, [], rows=[]) == 0


async def test_a_confirmed_group_focuses_its_resting_pages(world: _World) -> None:
    world.versions_left = {"decision:b"}
    keys = [_key("team", "decision:a"), _key("team", "decision:b")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert world.focused == [(ORG, "team", ["decision:a"])]
    assert world.log.index("focus_resting") > world.log.index("set_edge_state")


async def test_a_group_with_nothing_confirmed_focuses_nothing(world: _World) -> None:
    world.versions_left = {"decision:a"}
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 0
    assert world.focused == []


async def test_a_failed_focus_leaves_the_purge_confirmed(world: _World) -> None:
    world.focus_fails = True
    keys = [_key("team", "decision:a")]
    assert await app.purge_decisions(ORG, keys, cause="retention", pass_id="p", vectors="now") == 1
    assert len(world.edge_writes) == 1 and world.focused == [(ORG, "team", ["decision:a"])]


DUE = datetime(2026, 12, 4, tzinfo=UTC)
PERSON = ("agent-x", "u1", "s1")
DERIVED_ARGS: dict[str, Any] = {"cause": "rolling_expired", "pass_id": "p", "due_by": DUE}


@contextlib.contextmanager
def _noting(noted: list[str]) -> Iterator[None]:
    """The pass failures `note_failure` records, by what failed."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(app.pass_context, "note_failure", lambda e, what="": noted.append(what))
        yield


async def test_a_derived_purge_binds_each_identity_and_writes_no_edge(world: _World) -> None:
    """Each group is one identity's keys: every step binds it, records of any schema, the
    tables only a derived row fills, vectors in the purge window, and no edge or focus, an
    extractor decision's included: its own cascade and the decision purge that follows own
    them. The tables that name no writer go once, before the groups, at the
    keys no kept row holds, which are taken whole, and the suggestions of the rows at the
    other keys; every group's statements know the kept rows."""
    rows = [
        (ORG, "team", "agent-x", "-", "-", "note:a"),
        (ORG, "team", *PERSON, "note:b"),
        (ORG, "team", *PERSON, "note:c"),
        (ORG, "team", *store.EXTRACTOR, "decision:e"),
    ]
    kept = [
        (ORG, "team", "agent-y", "-", "-", "note:b"),
        (ORG, "team", "agent-y", "-", "-", "note:c"),
    ]
    done = await app.purge_derived(ORG, "team", rows, kept=kept, **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(rows), set(rows))
    assert world.kept == [[i[2:] for i in kept]] * 3
    assert len(world.fences) == 3
    groups = [("agent-x", "-", "-"), PERSON, store.EXTRACTOR]
    for step in ("rows", "derived", "heads_delete", "pg_record_ids"):
        bound = [i[1:] for i in world.identities if i[0] == step]
        want = {"rows": (True,), "pg_record_ids": (None,)}.get(step, ())
        assert bound == [(identity, *want) for identity in groups]
    assert world.key_calls == [
        ("team", ["decision:e", "note:a"], [(*PERSON, "note:b"), (*PERSON, "note:c")])
    ]
    assert world.log.index("key_derived") < world.log.index("incarnations")
    assert "embeddings:window@fence" in world.log and "embeddings:now@fence" not in world.log
    assert not {"edges", "set_edge_state", "focus_resting"} & set(world.log)
    assert world.edge_writes == [] and world.focused == []


async def test_a_derived_call_sends_every_writers_mutations_once(world: _World) -> None:
    """The groups delete and check their rows; the mutations of the rows they leave go
    once, after the groups, in one fence over every writer's rows, so the history of the
    rows of many writers is one statement and no group waits for another's. A row whose
    id an entity table holds keeps its history until that mutation is done."""
    rows = [
        (ORG, "team", "agent-x", "-", "-", "note:a"),
        (ORG, "team", *PERSON, "note:b"),
        (ORG, "team", "agent-y", "u2", "s2", "note:c"),
        (ORG, "team", "agent-z", "-", "-", "note:d"),
    ]
    world.versions_left = {"note:a", "note:b", "note:c", "note:d"}
    world.incarnations = {"note:d": {"m-d"}}
    world.entity_rows = {"m-d"}
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(rows), set())
    assert world.log.count("mutations@fence") == 1
    last_residue = max(i for i, step in enumerate(world.log) if step == "residue")
    assert world.log.index("mutations@fence") > last_residue
    assert len(world.fences) == 5
    assert world.fences[-1]["names"] == sorted(world.fences[-1]["names"])
    assert set(world.fences[-1]["gates"]) == {g for f in world.fences[:-1] for g in f["gates"]}
    assert world.sent == [
        ("entity_edge_rows", ["m-d"]),
        ("memory_versions", sorted(r[2:] for r in rows[:3])),
    ]
    # Every mutation finished: the next pass confirms each row and sends none.
    world.versions_left, world.entity_rows = set(), set()
    world.log.clear()
    world.sent.clear()
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(rows), set(rows))
    assert len(world.fences) == 9 and world.sent == []


async def test_a_failed_send_of_the_mutations_leaves_the_rows_confirmed(world: _World) -> None:
    world.versions_left = {"note:b"}
    world.mutations_fail = True
    noted: list[str] = []
    rows = [(ORG, "team", *PERSON, "note:a"), (ORG, "team", "agent-x", "-", "-", "note:b")]
    with _noting(noted):
        done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(rows), {rows[0]}) and noted == ["purge_derived"]


async def test_a_busy_fence_deletes_none_of_its_writers_rows(world: _World) -> None:
    """A group whose fence is busy deletes nothing: its rows are answered neither deleted
    nor confirmed and take no mutation, while the other writer's group goes on."""
    from server.memory.store import refusals

    person = (ORG, "team", *PERSON, "note:a")
    agent = (ORG, "team", "agent-x", "-", "-", "note:b")
    world.versions_left = {"note:a", "note:b"}
    columns = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
    world.fence_fails = set(refusals.forget_fence([dict(zip(columns, person, strict=True))]).gates)
    done = await app.purge_derived(ORG, "team", [person, agent], kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge({agent}, set())
    assert world.sent == [("memory_versions", [agent[2:]])]


async def test_a_failing_group_leaves_only_its_own_rows(world: _World) -> None:
    """A writer whose group fails keeps its rows for the next pass, noted; the other
    writers' groups still run."""
    world.failing = {PERSON}
    noted: list[str] = []
    rows = [(ORG, "team", *PERSON, "note:b"), (ORG, "team", "agent-x", "-", "-", "note:a")]
    with _noting(noted):
        done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge({rows[1]}, {rows[1]}) and noted == ["purge_derived"]


async def test_a_stopped_pass_starts_no_further_group(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = iter([False, False, True])
    monkeypatch.setattr(app.pass_context, "stop_requested", lambda: next(asked))
    rows = [(ORG, "team", "agent-x", "-", "-", "note:a"), (ORG, "team", *PERSON, "note:b")]
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge({rows[0]}, {rows[0]}) and len(world.fences) == 1


async def test_a_pass_stopped_before_the_call_sends_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tables that name no writer wait with the groups: a pass asked to stop before
    the call deletes nothing at the keys."""
    monkeypatch.setattr(app.pass_context, "stop_requested", lambda: True)
    rows = [(ORG, "team", "agent-x", "-", "-", "note:a")]
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(), set())
    assert world.log == [] and world.key_calls == []


async def test_no_row_sends_no_statement(world: _World) -> None:
    done = await app.purge_derived(ORG, "team", [], kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(), set())
    assert world.log == []


async def test_a_derived_row_with_history_left_is_deleted_but_unconfirmed(world: _World) -> None:
    world.versions_left = {"note:b"}
    rows = [(ORG, "team", *PERSON, "note:a"), (ORG, "team", *PERSON, "note:b")]
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert done == app.DerivedPurge(set(rows), {rows[0]})


async def test_a_promoted_rows_head_goes_by_its_own_id(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres a promoted row's head has an id no memory row holds: the purge reads
    it, deletes it with the group's pairs, and a head still there keeps the key."""
    world.shared_heads = {"note:a": "s-1", "note:b": "s-2"}
    rows = [(ORG, "team", *store.SHARED, "note:a"), (ORG, "team", *store.SHARED, "note:b")]

    async def delete_pg(org: str, pairs: list, *, rows: list, saga: str = "") -> int:
        world.pg_pairs.append(list(pairs))
        world.shared_heads.pop("note:a")  # note:b was promoted again since the reads
        return 1

    monkeypatch.setattr(app.pg_memory, "delete_pg_memory_keys", delete_pg)
    done = await app.purge_derived(ORG, "team", rows, kept=(), **DERIVED_ARGS)
    assert sorted(world.pg_pairs[0]) == [("team", "s-1"), ("team", "s-2")]
    assert done == app.DerivedPurge(set(rows), {rows[0]})


async def test_the_authoritys_heads_join_the_identities_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres a head a send has not landed counts, at its own write time, and the
    authority's id wins; another hand's delete there counts no write. A promoted head names
    no id: its own is no memory row's."""
    seen = datetime(2026, 12, 1, tzinfo=UTC)
    later = datetime(2026, 12, 2, 8, 30)  # naive, as Postgres answers a timestamp
    person = (ORG, "team", *PERSON, "note:b")

    async def identities_at(org: str, ns: str, keys: list[str]) -> dict:
        return {person: store.Held(seen, "m-ch")}

    async def pg_heads(org: str, ns: str, keys: list[str]) -> list:
        return [(*PERSON, "note:b", later, "m-pg"), ("agent-x", "-", "-", "note:a", None, "m-a")]

    async def promoted_heads(org: str, ns: str, keys: list[str]) -> dict:
        return {"note:s": app.pg_shared.PromotedHead("s-1", later)}

    monkeypatch.setattr(app.store, "identities_at", identities_at)
    monkeypatch.setattr(app.pg_memory, "identities_at_keys", pg_heads)
    monkeypatch.setattr(app.pg_shared, "promoted_heads", promoted_heads)
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    found = await app.derived_identities(ORG, "team", ["note:a", "note:b", "note:s"])
    aware = later.replace(tzinfo=UTC)
    assert found == {
        person: store.Held(aware, "m-pg"),
        (ORG, "team", "agent-x", "-", "-", "note:a"): store.Held(UNIX_EPOCH, "m-a"),
        (ORG, "team", *store.SHARED, "note:s"): store.Held(aware, ""),
    }


async def test_the_extractors_statements_bind_its_identity_and_decision_records() -> None:
    ch = RecordingCH().on("memory_record_versions", [])
    await store.record_ids(ORG, "team", ["k"], ch=ch)
    await store.record_ids(ORG, "team", ["k"], identity=PERSON, derived=True, ch=ch)
    mine, theirs = ch.calls
    assert "schema_name = 'decision'" in mine.sql and "schema_name" not in theirs.sql
    assert (mine.params["agent"], mine.params["user"], mine.params["session"]) == store.EXTRACTOR
    assert (theirs.params["agent"], theirs.params["user"], theirs.params["session"]) == PERSON
    ch = RecordingCH()
    await store.delete_rows(ORG, "team", ["k"], {"k": {"m1"}}, ["r1"], ch=ch)
    deletes = [s.sql for s in ch.statements(kind="execute")]
    assert all("schema_name = 'decision'" in s for s in deletes if "loom.memory_records " in s)


async def test_a_long_values_chunks_go_by_their_set_session_alone() -> None:
    """A long value's chunks carry its `memory.set` session: the delete binds that session
    with the parent key, so a conversation's chunks naming the key as their parent stay."""
    ch = RecordingCH()
    await store.delete_rows(ORG, "team", ["k2", "k1"], {}, [], identity=PERSON, ch=ch)
    (chunks,) = ch.statements("loom.memory_chunks", kind="execute")
    assert "session_id IN {sessions:Array(String)}" in chunks.sql
    assert "parent_memory_key IN {user_keys:Array(String)}" in chunks.sql
    assert chunks.params["sessions"] == ["memory.set:k1", "memory.set:k2"]
    assert chunks.params["user_keys"] == ["k1", "k2"]
    assert (chunks.params["agent"], chunks.params["user"]) == PERSON[:2]


async def test_a_kept_row_keeps_what_serves_its_writer_at_the_key(
    census_guard: Callable[[Any], None],
) -> None:
    """Same agent and user, key k in two sessions, only one purged: the statements that
    name no session (a long value's chunks, the reinforcement and entity vector rows)
    leave k, and those bound to the session still take it. A kept row of the same agent
    and session under another user keeps the transcript chunk links and procedure runs at
    its key j."""
    kept = [("agent-x", "u1", "-", "k"), ("agent-x", "u2", "s1", "j")]
    ch = RecordingCH()
    census_guard(ch)
    with governance_journal.not_journalled("decision.purge"):
        await store.delete_rows(ORG, "team", ["k", "j"], {}, [], identity=PERSON, kept=kept, ch=ch)
        await store.delete_after_graph(
            ORG, "team", ["k", "j"], {}, identity=PERSON, kept=kept, ch=ch
        )
        await store.delete_derived(ORG, "team", ["k", "j"], identity=PERSON, kept=kept, ch=ch)
    sent = {s.sql.split()[2]: s.params for s in ch.statements(kind="execute")}
    for table in ("loom.memory_chunks", "loom.memory_reinforcement", "loom.entity_vectors"):
        assert sent[table]["user_keys"] == ["j"], table
    assert sent["loom.memory_chunks"]["sessions"] == ["memory.set:j"]
    for table in ("loom.memory_chunk_sources", "loom.procedure_runs"):
        assert sent[table]["session_keys"] == ["k"], table
    for table in (
        "loom.memory_doc_stats",
        "loom.decision_proposals",
        "loom.memory_user_corrections",
    ):
        assert sent[table]["keys"] == ["j", "k"], table


async def test_a_statement_every_key_of_which_is_kept_is_not_sent() -> None:
    kept = [("agent-x", "u1", "-", "k"), ("agent-x", "u2", "s1", "k")]
    ch = RecordingCH()
    await store.delete_rows(ORG, "team", ["k"], {}, [], identity=PERSON, kept=kept, ch=ch)
    await store.delete_after_graph(ORG, "team", ["k"], {}, identity=PERSON, kept=kept, ch=ch)
    sent = await store.delete_derived(ORG, "team", ["k"], identity=PERSON, kept=kept, ch=ch)
    tables = {s.sql.split()[2] for s in ch.statements(kind="execute")}
    assert not tables & {
        "loom.memory_chunks",
        "loom.memory_reinforcement",
        "loom.entity_vectors",
        "loom.memory_chunk_sources",
        "loom.procedure_runs",
    }
    assert sent == 1 and "loom.memory_user_corrections" in tables


async def test_identities_at_reads_every_writer_its_history_and_the_promoted_rows() -> None:
    """The history counts, so a row whose head a purge deleted is found again; a row's
    write time leaves out another hand's delete, and a promoted row's is its promotion's."""
    at = datetime(2026, 12, 1, 9)
    ch = RecordingCH().on(
        "SELECT agent",
        [
            {
                "agent": "agent-x",
                "user_id": "u1",
                "session_id": "s1",
                "memory_key": "k",
                "written_at": at,
                "memory_id": "m-1",
            },
            {
                "agent": store.SHARED[0],
                "user_id": "-",
                "session_id": "-",
                "memory_key": "k",
                "written_at": at,
                "memory_id": "",
            },
        ],
    )
    found = await store.identities_at(ORG, "team", ["k", "k"], ch=ch)
    aware = at.replace(tzinfo=UTC)
    assert found == {
        (ORG, "team", *PERSON, "k"): store.Held(aware, "m-1"),
        (ORG, "team", *store.SHARED, "k"): store.Held(aware, ""),
    }
    (read,) = ch.calls
    for table in ("loom.memory", "loom.memory_versions", "loom.shared", "loom.shared_versions"):
        assert f"FROM {table} WHERE" in read.sql
    assert "FINAL" not in read.sql
    assert "tombstoned_at IS NULL OR startsWith(source_trace, {cascaded:String})" in read.sql
    assert read.params == {
        "org": ORG,
        "ns": "team",
        "shared": store.SHARED[0],
        "cascaded": "decision_cascade:privacy:",
        "keys": ["k"],
    }


async def test_the_derived_tables_go_by_the_rows_identity(
    census_guard: Callable[[Any], None],
) -> None:
    """A person's row takes its transcript chunk links, procedure runs and corrections,
    the promoted row its copies: each bound to the group's identity."""
    for identity, tables in (
        (
            PERSON,
            ["loom.memory_chunk_sources", "loom.procedure_runs", "loom.memory_user_corrections"],
        ),
        (store.SHARED, ["loom.shared", "loom.shared_versions"]),
    ):
        ch = RecordingCH()
        census_guard(ch)
        with governance_journal.not_journalled("decision.purge"):
            sent = await store.delete_derived(ORG, "team", ["k"], identity=identity, ch=ch)
        deletes = ch.statements(kind="execute")
        assert sent == len(deletes) == len(tables)
        assert [s.sql.split()[2] for s in deletes] == tables
        assert all(
            (s.params["agent"], s.params["user"], s.params["session"]) == identity for s in deletes
        )


async def test_a_purged_procedures_runs_go_by_its_agent_and_session() -> None:
    """A run names the agent and session that reported it and no user: the purged row's
    runs go by those and its keys, at each key no kept row holds under both."""
    kept = [("agent-x", "u2", "s1", "j"), ("agent-y", "u1", "s1", "k")]
    ch = RecordingCH()
    await store.delete_derived(ORG, "team", ["k", "j"], identity=PERSON, kept=kept, ch=ch)
    (runs,) = ch.statements("loom.procedure_runs", kind="execute")
    assert (
        "agent = {agent:String} AND session_id = {session:String}"
        " AND memory_key IN {session_keys:Array(String)}"
    ) in runs.sql
    assert "user_id" not in runs.sql and "lightweight_deletes_sync = 2" in runs.sql
    assert (runs.params["agent"], runs.params["session"]) == (PERSON[0], PERSON[2])
    assert runs.params["session_keys"] == ["k"]


async def test_the_tables_that_name_no_writer_go_once_for_the_keys_taken_whole(
    census_guard: Callable[[Any], None],
) -> None:
    """The key's procedure runs and learning candidates, and every version of a suggestion
    at a whole key or of a purged row at another key, with its rejections, by
    fingerprint: one scan of the namespace's suggestions each."""
    ch = (
        RecordingCH()
        .on("memory_key IN {keys:Array(String)} OR", [{"fingerprint": b"f" * 64}])
        .on("IN {rows:Array(Tuple(", [{"fingerprint": b"g" * 64}])
    )
    census_guard(ch)
    with governance_journal.not_journalled("decision.purge"):
        sent = await store.delete_key_derived(ORG, "team", ["k"], [(*PERSON, "kept")], ch=ch)
    deletes = ch.statements(kind="execute")
    assert sent == len(deletes) == 4
    assert [s.sql.split()[2] for s in deletes] == [
        "loom.procedure_runs",
        "loom.learnings_queue",
        "loom.memory_suggestions",
        "loom.memory_suggestion_rejections",
    ]
    assert all(s.params["keys"] == ["k"] for s in deletes[:2])
    assert all(s.params["prints"] == ["f" * 64, "g" * 64] for s in deletes[2:])
    at_keys, of_rows = ch.statements(kind="query_all")
    assert "target_key IN {keys:Array(String)}" in at_keys.sql and "FINAL" not in at_keys.sql
    assert of_rows.params["rows"] == [(*PERSON, "kept")] and "FINAL" not in of_rows.sql


async def test_keys_taken_whole_wider_than_one_field_go_a_part_at_a_time() -> None:
    """A call may take thousands of keys whole: each statement binds a part of them that
    fits one form field, and together the parts bind every key once."""
    keys = [f"note:{i:06d}-{'x' * 40}" for i in range(3000)]
    assert not ch_params.fits(keys)
    ch = RecordingCH().on("SELECT DISTINCT fingerprint", [])
    sent = await store.delete_key_derived(ORG, "team", keys, [], ch=ch)
    deletes = ch.statements(kind="execute")
    tables = ("loom.procedure_runs", "loom.learnings_queue")
    assert sent == len(deletes) > len(tables)
    for table in tables:
        bound = [s.params["keys"] for s in deletes if s.sql.split()[2] == table]
        assert all(ch_params.fits(part) for part in bound), table
        assert [k for part in bound for k in part] == sorted(keys), table


async def test_no_key_taken_whole_and_no_suggestion_found_deletes_none() -> None:
    ch = RecordingCH().on("IN {rows:Array(Tuple(", [])
    assert await store.delete_key_derived(ORG, "team", [], [(*PERSON, "k")], ch=ch) == 0
    assert not ch.statements(kind="execute")
    assert len(ch.statements(kind="query_all")) == 1


async def test_the_shared_identitys_residue_counts_the_promoted_copies() -> None:
    ch = RecordingCH().on("FROM loom.shared WHERE", [{"memory_key": "k", "n": 1}]).on("", [])
    left = await store.residue(ORG, "team", ["k"], {}, identity=store.SHARED, ch=ch)
    assert left == {"k": 1}
    assert len(ch.statements("FROM loom.shared")) == 2


_ROW_COLUMNS = ("agent", "user_id", "session_id", "memory_key")


def _history_of(held: set[tuple[str, ...]]) -> Callable[[str, dict[str, Any]], list[Any]]:
    """The history read: the rows it binds that still hold a version."""
    return lambda sql, params: [
        dict(zip(_ROW_COLUMNS, r, strict=True)) for r in params["rows"] if r in held
    ]


async def test_one_mutation_a_table_takes_what_it_holds_of_every_writers_rows() -> None:
    """The entity rows go by the ids a table holds, the history by identity and key, one
    statement a table for the rows of every writer. A row whose id an entity table holds
    keeps its history, a row with no version left takes none, and a table running a
    mutation takes none."""
    a = ("agent-x", "-", "-", "note:a")
    b = (*PERSON, "note:b")
    c = (*store.EXTRACTOR, "decision:e")
    d = ("agent-y", "u2", "s2", "note:d")
    e = ("agent-z", "-", "-", "note:e")
    rows = {a: {"m-a"}, b: {"m-b"}, c: set(), d: {"m-d"}, e: {"m-e"}}
    ch = (
        RecordingCH()
        .on("system.mutations", [{"table": "entity_triple_rows", "n": 1}])
        .on("FROM loom.entity_edge_rows", [{"id": "m-a"}])
        .on("FROM loom.entity_triple_rows", [{"id": "m-b"}])
        .on("FROM loom.memory_versions", _history_of({c, d}))
    )
    sent = await store.send_mutations(ORG, "team", rows, ch=ch)
    assert sent == ["entity_edge_rows", "memory_versions"]
    (history_read,) = ch.statements("FROM loom.memory_versions", kind="query_all")
    assert history_read.params["rows"] == sorted([c, d, e])
    edges, history = ch.statements(kind="execute")
    assert edges.sql.startswith("ALTER TABLE loom.entity_edge_rows DELETE")
    assert edges.params["ids"] == ["m-a"]
    assert history.sql.startswith("ALTER TABLE loom.memory_versions DELETE")
    assert "(agent, user_id, session_id, memory_key) IN {rows:" in history.sql
    assert history.params["rows"] == sorted([c, d])


async def test_a_tagged_call_s_mutations_carry_the_tag_in_their_predicate() -> None:
    """The tag rides each statement's predicate as a tautology, which `system.mutations`
    keeps in the command for the caller to find its own; an untagged call binds none."""
    rows = {("agent-x", "-", "-", "note:a"): {"m-a"}, ("agent-y", "-", "-", "note:b"): set()}
    for tag in ("erasure:e1:step", ""):
        ch = (
            RecordingCH()
            .on("system.mutations", [])
            .on("FROM loom.entity_edge_rows", [{"id": "m-a"}])
            .on("FROM loom.entity_triple_rows", [])
            .on("FROM loom.memory_versions", _history_of(set(rows)))
        )
        sent = await store.send_mutations(ORG, "team", rows, tag=tag, ch=ch)
        assert sent == ["entity_edge_rows", "memory_versions"]
        for statement in ch.statements(kind="execute"):
            carried = statement.sql.endswith(" AND ({tag:String} = {tag:String})")
            assert carried is bool(tag)
            assert statement.params.get("tag") == (tag or None)


async def test_rows_wider_than_one_field_take_one_mutation_a_call() -> None:
    """A table takes one statement a call, binding the part of its list one form field
    holds: the rest is still held, and a later call sends it."""
    rows = {("agent-x", "u1", f"s{i:05d}", f"note:{i:05d}-{'x' * 40}"): set() for i in range(2000)}
    held = set(rows)
    ch = RecordingCH().on("system.mutations", []).on("FROM loom.memory_versions", _history_of(held))
    assert await store.send_mutations(ORG, "team", rows, ch=ch) == ["memory_versions"]
    (first,) = ch.statements(kind="execute")
    part = first.params["rows"]
    assert part == ch_params.fitting(sorted(rows)) and len(part) < len(rows)
    held.difference_update(part)  # that mutation finished
    assert await store.send_mutations(ORG, "team", rows, ch=ch) == ["memory_versions"]
    later = ch.statements(kind="execute")[1]
    assert later.params["rows"] == ch_params.fitting(sorted(held))


async def test_a_running_history_mutation_skips_the_reads_that_would_send_it() -> None:
    """While the history runs a mutation it takes none, so it is not read, and an entity
    table running one is not read either: no history waits on what it holds."""
    rows = {(*PERSON, "note:a"): {"m-a"}}
    running = [{"table": "memory_versions", "n": 1}, {"table": "entity_triple_rows", "n": 1}]
    ch = (
        RecordingCH()
        .on("system.mutations", running)
        .on("FROM loom.entity_edge_rows", [{"id": "m-a"}])
    )
    assert await store.send_mutations(ORG, "team", rows, ch=ch) == ["entity_edge_rows"]
    reads = [s.sql for s in ch.statements(kind="query_all")]
    assert not [sql for sql in reads if "loom.memory_versions" in sql]
    assert not [sql for sql in reads if "loom.entity_triple_rows" in sql]


async def test_rows_with_nothing_left_take_no_mutation() -> None:
    ch = RecordingCH().on("system.mutations", []).on("", [])
    rows = {(*PERSON, "note:a"): {"m-a"}}
    assert await store.send_mutations(ORG, "team", rows, ch=ch) == []
    assert not ch.statements(kind="execute")
