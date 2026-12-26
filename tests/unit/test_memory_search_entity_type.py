"""`memory.search` with `entity_type`, through the real handler: the vector leg, the
ontology snapshot, the type rows, the row-entity read and the page store are faked. A
search serves only rows naming an entity of the type or a subtype; a namespace where the
type is not one is not searched; a check that cannot decide leaves hits out or refuses,
and never serves an unchecked row."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import itertools
import json
import re
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.core.ch_params import FIELD_BYTES
from server.core.errors import BackendUnavailableError, PastTimeUnsupportedError, ValidationError
from server.identity.domain import type_tree
from server.identity.domain.type_tree import TypeEntry
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchTraceInput,
    TypeCheck,
    _MemorySearchHit,
)
from server.memory.app import type_filter
from server.memory.app.search import handler, type_check
from server.memory.app.search.trace import handle_memory_search_trace
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SKIP_INDEX_NAMES, SearchHit, SearchQuery, TypeNames
from server.memory.store import entity_type_rows
from server.memory.store.rows import IdentityKey
from server.observability import degradations
from tests.unit._memory_search_pkg import patch_handler_name
from tests.unit.memory_search_fakes import _FakeCH, _FakeEmbedder, install_search_fakes

HOME = "ns"
# A customer is a kind of account; a service is not.
TYPES = type_tree.build(
    [
        TypeEntry("account", "accepted", ("acct",)),
        TypeEntry("customer", "accepted", parent="account"),
        TypeEntry("service", "accepted"),
        TypeEntry("vendor", "pending"),
    ]
)
LABELS = {"acme": "customer", "globex": "account", "checkout": "service"}
CAPPED = RuntimeError("Code: 158. DB::Exception: Limit for rows to read exceeded")


def _id(key: str, ns: str = HOME) -> IdentityKey:
    return ("o", ns, "a", "-", "-", key)


class _TypedCH(_FakeCH):
    """The page blob a search parks, the type rows (`labels`, each of agent `a` unless
    `agent_of` names another) and each row's entities; `fail` maps a read (`set`, `vote`,
    `entities`, or `set:<namespace>` and `vote:<namespace>` for a read of the namespace)
    to what it raises. Records every statement."""

    def __init__(self) -> None:
        self.blob: str | None = None
        self.labels = dict(LABELS)
        self.agent_of: dict[str, str] = {}
        self.entities: dict[str, list[str]] = {}
        # The namespace of a row outside the searched one, by its key.
        self.namespace_of: dict[str, str] = {}
        self.fail: dict[str, Exception] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        if table == "loom.context_blobs":
            self.blob = rows[0]["content"]

    async def query_one(self, sql: str, params: dict | None = None) -> Any:
        if "loom.context_blobs" in sql and self.blob is not None:
            return {"content": self.blob}
        return None

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[Any]:
        at = dict(params or {})
        self.calls.append((sql, at))
        if "groupArray(entity) AS entities" in sql:
            if "set" in self.fail:
                raise self.fail["set"]
            sets = {
                at[f"ns{i}"]: [e for e, t in self.labels.items() if t in at[f"t{i}"]]
                for i in itertools.takewhile(lambda i: f"ns{i}" in at, itertools.count())
            }
            for ns in sets:
                if f"set:{ns}" in self.fail:
                    raise self.fail[f"set:{ns}"]
            return [
                {"namespace": ns, "entities": held}
                for ns, entities in sets.items()
                if (held := [e for e in entities if self._in_scope(e, at)])
            ]
        if "WITH voting" in sql:
            for read in ("vote", f"vote:{at.get('ns')}"):
                if read in self.fail:
                    raise self.fail[read]
            return [
                {"entity": e, "entity_type": self.labels[e], "rows": 1}
                for e in at["entities"]
                if e in self.labels and self.labels[e] in at["acc"] and self._in_scope(e, at)
            ]
        if "any(entities) AS entities" in sql:
            if "entities" in self.fail:
                raise self.fail["entities"]
            return [
                {
                    "namespace": self.namespace_of.get(k, HOME),
                    "agent": "a",
                    "user_id": "-",
                    "session_id": "-",
                    "memory_key": k,
                    "entities": self.entities[k],
                }
                for k in at["keys"]
                if k in self.entities
            ]
        return []

    def _in_scope(self, entity: str, at: dict[str, Any]) -> bool:
        """Whether the entity's type rows are of the agent a read is bound to, if any."""
        agent = self.agent_of.get(entity, "a")
        return at.get("ts_agent", agent) == agent

    def reads(self, part: str) -> list[tuple[str, dict[str, Any]]]:
        return [(s, p) for s, p in self.calls if part in s]


class _World:
    """A namespace's rows, the types and entities they name, and the reads made."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import server.core.ch as ch_mod
        from server.identity.app import namespace_ontology

        self.env = install_search_fakes(monkeypatch)
        self.ch = _TypedCH()
        patch_handler_name(monkeypatch, "get_client", lambda: self.ch)
        monkeypatch.setattr(ch_mod, "get_client", lambda: self.ch)
        self.heads: dict[IdentityKey, dict[str, Any]] = {}
        self.trees: dict[str, Any] = {HOME: TYPES}
        self.snapshot_fails = False

        async def _heads(keys: Any) -> dict[IdentityKey, dict[str, Any]]:
            return {k: self.heads[k] for k in keys if k in self.heads}

        async def _snapshot(org: str, namespace: str) -> Any:
            if self.snapshot_fails:
                raise RuntimeError("the vocabulary did not load")
            return SimpleNamespace(types=self.trees[namespace])

        patch_handler_name(monkeypatch, "guidance_heads", _heads)
        monkeypatch.setattr(namespace_ontology, "load_snapshot", _snapshot)

    def row(self, key: str, sim: float, entities: list[str], ns: str = HOME) -> None:
        sha = hashlib.sha256(key.encode()).hexdigest()
        self.env.hits_by_ns.setdefault(ns, []).append(
            SearchHit(
                memory_key=key,
                memory_type="semantic",
                content_excerpt=f"we decided {key}",
                distance=1.0 - sim,
                rank_score=sim,
                version=1,
                identity=("a", "-", "-"),
                content_sha256=sha,
            )
        )
        if ns != HOME:
            self.ch.namespace_of[key] = ns
        self.heads[_id(key, ns)] = {
            "version": 1,
            "status": "active",
            "actor": "human:ada@example.com",
            "sensitivity": "",
            "content_sha256": sha,
            "tombstoned_at": None,
            "redacted_at": None,
            "expires_at": None,
            "valid_to": None,
        }
        self.ch.entities[key] = entities


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World(monkeypatch)
    w.row("acme-renewal", 0.9, ["acme"])
    w.row("checkout-deploy", 0.8, ["checkout"])
    w.row("globex-contract", 0.7, ["globex", "checkout"])
    w.row("no-entities", 0.6, [])
    return w


async def _search(**more: Any) -> Any:
    base: dict[str, Any] = {
        "org": "o",
        "namespace": HOME,
        "agent": "a",
        "query": "what did we agree with the customer",
        "top_k": 5,
        "auto_touch": False,
    }
    degradations.begin()
    return await handler.handle_memory_search(MemorySearchInput(**{**base, **more}))


def _keys(out: Any) -> list[str]:
    return [h.memory_key for h in out.results]


def _bound(world: _World) -> set[tuple[str, ...] | None]:
    """The entity names each leg's query bound, None for one that read every type."""
    return {
        None if q.entity_names is None else q.entity_names.names for q in world.env.search_queries
    }


async def test_a_search_serves_only_rows_naming_an_entity_of_the_type_or_a_subtype(
    world: _World,
) -> None:
    out = await _search(entity_type="account")
    # acme is a customer, a kind of account; globex an account; checkout a service.
    assert _keys(out) == ["acme-renewal", "globex-contract"]
    assert out.retrieval_work["entity_type_dropped"] == 2
    assert out.type_check == TypeCheck(ranked_only=[], skipped=[], partial=False)
    # The legs read only the rows naming an entity the type rows give the type.
    assert _bound(world) == {("acme", "globex")}
    # An alias names the type too; the stamp is private.
    assert _keys(await _search(entity_type="acct")) == ["acme-renewal", "globex-contract"]
    assert "_typed" not in str(out.results[0].model_dump())


async def test_without_a_type_nothing_is_read_or_dropped(world: _World) -> None:
    out = await _search()
    assert _keys(out) == ["acme-renewal", "checkout-deploy", "globex-contract", "no-entities"]
    assert world.ch.reads("entity_type_rows") == []
    assert "entity_type_dropped" not in out.retrieval_work
    assert "type_check" not in out.model_dump()
    assert _bound(world) == {None}


@pytest.mark.parametrize(
    ("spelling", "reason"),
    [("vendor", "entity_type_pending"), ("supplier", "entity_type_unknown")],
)
async def test_a_type_that_names_no_accepted_one_is_refused(
    world: _World, spelling: str, reason: str
) -> None:
    with pytest.raises(ValidationError) as e:
        await _search(entity_type=spelling)
    assert e.value.extra["reason"] == reason
    assert world.env.search_queries == []


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ({"scope": "shared"}, "entity_type filters the namespace's own memories"),
        ({"recent_first": 3}, "^entity_type cannot be combined with recent_first$"),
        ({"anchor_first": 2}, "^entity_type cannot be combined with anchor_first$"),
    ],
)
async def test_a_type_is_refused_beside_rows_it_cannot_check(
    world: _World, field: dict[str, Any], message: str
) -> None:
    """Fails when a type is served beside the shared scope, whose rows carry no type rows,
    or beside a tier, which places rows after the check."""
    with pytest.raises(ValidationError, match=message):
        await _search(entity_type="account", **field)
    assert world.env.search_queries == [] and world.ch.calls == []


async def test_a_type_is_refused_beside_a_time_field(world: _World) -> None:
    from datetime import UTC, datetime

    with pytest.raises(PastTimeUnsupportedError, match="entity_type"):
        await _search(entity_type="account", as_of=datetime(2026, 1, 1, tzinfo=UTC))


async def test_the_type_rows_are_read_for_the_searchs_agent_user_and_session(
    world: _World,
) -> None:
    """Fails when the set read or the vote counts type rows of another writer than the
    search reads, or narrows them by a run, which type rows do not carry."""
    await _search(entity_type="account", user_id="u", session_id="s", run_id="r")
    (set_sql, set_params), *_ = world.ch.reads("groupArray(entity) AS entities")
    for sql, params in (set_sql, set_params), *world.ch.reads("WITH voting"):
        assert "agent = {ts_agent:String}" in sql and "run_id" not in sql
        assert (params["ts_agent"], params["ts_user_id"], params["ts_session_id"]) == (
            "a",
            "u",
            "s",
        )
    # A search across agents counts every agent's rows.
    world.ch.calls.clear()
    await _search(entity_type="account", agent="*")
    assert all("ts_agent" not in p for _, p in world.ch.reads("entity_type_rows"))


async def test_a_type_past_the_set_bound_is_checked_on_the_ranked_hits(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    out = await _search(entity_type="account", explain=True)
    assert _keys(out) == ["acme-renewal", "globex-contract"]
    assert out.type_check == TypeCheck(ranked_only=[HOME], skipped=[], partial=False)
    assert _bound(world) == {None}
    assert (
        f"entity_type checked on ranked hits in {HOME}: its legs read every type, so fewer "
        "hits may show" in out.score_explanation
    )
    assert type_check.GATED in out.score_explanation


async def test_a_set_past_one_form_field_is_bound_in_as_many_as_it_needs(
    world: _World,
) -> None:
    """Fails when a set's names are bound in one parameter past `FIELD_BYTES`, which
    ClickHouse refuses, or when a name is lost between the parameters."""
    names = [f"entity-{i:05d}".ljust(60, "x") for i in range(3_000)]
    world.ch.labels = dict.fromkeys(names, "account")
    await _search(entity_type="account")
    (bound,) = _bound(world)
    assert bound == tuple(sorted(names))
    where, params = _build_where(world.env.search_queries[0])
    lists = [params[k] for k in params if k.startswith("etype")]
    assert len(lists) > 1 and any("etype_1:Array(String)" in w for w in where)
    assert all(len(format_bind_value(part)) <= FIELD_BYTES for part in lists)
    assert [n for part in lists for n in part] == sorted(names)


async def test_the_type_set_is_read_beside_the_querys_embedding(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the set read waits for the query's embedding, which it does not need:
    the embed here ends only once the set read started, or after a second."""
    order: list[str] = []
    read = asyncio.Event()
    query_all = world.ch.query_all

    async def recorded(sql: str, params: dict[str, Any] | None = None, **more: Any) -> list[Any]:
        if "groupArray(entity) AS entities" in sql:
            order.append("set read")
            read.set()
        return await query_all(sql, params, **more)

    class _Embedder(_FakeEmbedder):
        async def embed(self, text: str) -> list[float]:
            try:
                await asyncio.wait_for(read.wait(), 1.0)
            except TimeoutError:
                pass
            order.append("embedded")
            return await super().embed(text)

    world.ch.query_all = recorded  # type: ignore[method-assign]
    patch_handler_name(monkeypatch, "get_embedder", lambda: _Embedder())
    assert _keys(await _search(entity_type="account")) == ["acme-renewal", "globex-contract"]
    assert order[:2] == ["set read", "embedded"]


async def test_the_vote_reads_only_the_entities_of_the_set_the_legs_bound(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the vote reads an entity outside the set its namespace's legs bound,
    which has no type row of the type within the same bounds and so cannot pass, or
    leaves one out of a namespace checked on its ranked hits."""
    assert _keys(await _search(entity_type="account")) == ["acme-renewal", "globex-contract"]
    ((_, params),) = world.ch.reads("WITH voting")
    assert params["entities"] == ["acme", "globex"]
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    world.ch.calls.clear()
    assert _keys(await _search(entity_type="account")) == ["acme-renewal", "globex-contract"]
    ((_, params),) = world.ch.reads("WITH voting")
    assert params["entities"] == ["acme", "checkout", "globex"]


async def test_the_entities_a_leg_read_with_its_row_are_not_read_again(world: _World) -> None:
    """Fails when the check point-reads the entities of a row the fact leg read them with:
    only a row whose leg read none is point-read."""
    world.env.hits_by_ns[HOME] = [
        dataclasses.replace(hit, entities=world.ch.entities[hit.memory_key] or None)
        for hit in world.env.hits_by_ns[HOME]
    ]
    assert _keys(await _search(entity_type="account")) == ["acme-renewal", "globex-contract"]
    ((_, params),) = world.ch.reads("any(entities) AS entities")
    assert params["keys"] == ["no-entities"]


def test_a_short_set_is_bound_where_the_entities_index_prunes() -> None:
    """Fails when a set the bloom filter index on `entities` prunes for is bound with
    `arrayExists`, which the index cannot use, or a longer one with `hasAny`, which
    compares each element a row holds with every name."""
    short = TypeNames(tuple(f"entity-{i:03d}" for i in range(SKIP_INDEX_NAMES)))
    assert short.term("entities")[0] == "hasAny(entities, {etype:Array(String)})"
    long = TypeNames((*short.names, "entity-999"))
    assert long.term("entities")[0] == "arrayExists(v -> v IN {etype:Array(String)}, entities)"


async def test_a_set_read_past_its_row_cap_checks_every_namespace_on_its_ranked_hits(
    world: _World,
) -> None:
    world.ch.fail["set"] = CAPPED
    out = await _search(entity_type="account")
    assert _keys(out) == ["acme-renewal", "globex-contract"]
    assert out.type_check is not None and out.type_check.ranked_only == [HOME]


async def test_a_capped_vote_leaves_its_namespaces_hits_out_and_says_so(world: _World) -> None:
    world.ch.fail["vote"] = CAPPED
    out = await _search(entity_type="account")
    assert _keys(out) == []
    assert out.type_check is not None and out.type_check.partial
    assert any("entity_types_capped" in d for d in out.degraded)


@pytest.mark.parametrize("read", ["set", "vote", "entities"])
async def test_a_failed_type_read_refuses_the_search(world: _World, read: str) -> None:
    world.ch.fail[read] = RuntimeError("the read did not answer")
    with pytest.raises(BackendUnavailableError) as e:
        await _search(entity_type="account")
    assert e.value.extra["reason"] == "entity_types_unread"


async def test_an_unread_vocabulary_refuses_the_search(world: _World) -> None:
    world.snapshot_fails = True
    with pytest.raises(BackendUnavailableError) as e:
        await _search(entity_type="account")
    assert e.value.extra["reason"] == "ontology_unread"
    # Without a type the vocabulary is not read.
    assert _keys(await _search())


async def test_rows_a_stage_adds_after_the_check_are_not_served(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Session summaries, observations and computed rows join after the type check: with a
    type none is served or parked, each is counted."""
    real = handler._floor_and_computed_evidence

    def _late(key: str, source: str) -> _MemorySearchHit:
        return _MemorySearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt=f"a {source} row",
            distance=0.0,
            similarity=1.0,
            source=source,
        )

    async def _with_late_rows(ctx: Any, run: Any, hits: list[Any]) -> Any:
        hits, aggregate, support = await real(ctx, run, hits)
        late = [_late("summary:s1", "session_summary"), _late("obs:1", "observation")]
        ctx.page_tail.append(_late("summary:s2", "session_summary"))
        return late + hits, aggregate, support

    checked = (await _search(top_k=1, paging=True, entity_type="account")).retrieval_work
    monkeypatch.setattr(handler, "_floor_and_computed_evidence", _with_late_rows)
    out = await _search(top_k=1, paging=True, entity_type="account")
    assert _keys(out) == ["acme-renewal"]
    # The rows the check dropped, and the two late ones that reached the served rows.
    assert out.retrieval_work["entity_type_dropped"] == checked["entity_type_dropped"] + 2
    blob = world.ch.blob
    assert blob is not None and "globex-contract" in blob and "summary:s2" not in blob


async def test_a_hit_that_names_no_stored_row_is_never_typed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hit that names no stored row is kept, when the entities a hit carries
    are read again, or when the check resolves the type again where the read that found
    the hits resolved it."""

    def hit(key: str, **fields: Any) -> _MemorySearchHit:
        out = _MemorySearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt=key,
            distance=0.1,
            similarity=0.9,
            entities=["acme"],
            **fields,
        )
        out._row_identity = ("a", "-", "-")
        return out

    hits = [
        hit("chunk:s1:0", source="chunk"),
        hit("acme-renewal"),
        hit("summary:s1", source="session_summary"),
    ]
    asked = MemorySearchInput(org="o", namespace=HOME, query="q", entity_type="account")
    resolved = await type_filter.resolve_each("o", [HOME], "account")
    scope = type_check.TypeScope(
        "account", resolved, {HOME: None}, entity_type_rows.scope_where(asked)
    )

    async def resolved_again(*_: Any) -> Any:
        raise AssertionError("the type was resolved again")

    monkeypatch.setattr(type_check, "resolve_each", resolved_again)
    answer = TypeCheck()
    assert await type_check.typed_hits(asked, hits, scope, answer) == {1}
    assert not answer.partial
    # The entities a hit carries are not read again; a hit with none has its row's read.
    assert world.ch.reads("any(entities) AS entities") == []
    hits[1].entities = []
    assert await type_check.typed_hits(asked, hits, scope, answer) == {1}
    ((_, params),) = world.ch.reads("any(entities) AS entities")
    assert params["keys"] == ["acme-renewal"]
    # Read without a type scope, no hit is kept.
    assert await type_check.typed_hits(asked, hits, None, answer) == set()


async def test_a_page_keeps_its_first_pages_type(world: _World) -> None:
    for i in range(3):
        world.row(f"acme-{i}", 0.5 - i / 100, ["acme"])
    first = await _search(top_k=2, paging=True, entity_type="account")
    assert _keys(first) == ["acme-renewal", "globex-contract"] and first.next_page
    again = await _search(top_k=2, page=first.next_page, entity_type="account")
    assert _keys(again) == ["acme-0", "acme-1"]
    # A page call that sends no type reads the page as parked.
    assert _keys(await _search(top_k=2, page=first.next_page)) == ["acme-0", "acme-1"]
    with pytest.raises(ValidationError, match="entity_type cannot change between pages"):
        await _search(top_k=2, page=first.next_page, entity_type="service")
    untyped = await _search(top_k=2, paging=True)
    with pytest.raises(ValidationError, match="entity_type cannot change between pages"):
        await _search(top_k=2, page=untyped.next_page, entity_type="account")


async def test_a_later_page_answers_the_type_check_its_search_parked(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a later page of a search checked on its ranked hits leaves its
    `type_check` out, or when a page parked without one does not serve its rows."""
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    for i in range(3):
        world.row(f"acme-{i}", 0.5 - i / 100, ["acme"])
    first = await _search(top_k=2, paging=True, entity_type="account")
    checked = TypeCheck(ranked_only=[HOME], skipped=[], partial=False)
    assert first.type_check == checked and first.next_page
    again = await _search(top_k=2, page=first.next_page)
    assert (_keys(again), again.type_check) == (["acme-0", "acme-1"], checked)
    # A page that names the type and holds no check serves its rows and answers none, sent
    # with the same type or with none.
    assert world.ch.blob is not None
    blob = json.loads(world.ch.blob)
    del blob["type_check"]
    world.ch.blob = json.dumps(blob)
    for sent in ({}, {"entity_type": "account"}):
        older = await _search(top_k=2, page=first.next_page, **sent)
        assert (_keys(older), older.type_check) == (["acme-0", "acme-1"], None)


async def test_a_later_page_names_only_the_namespaces_its_reader_still_reads(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An `all_mine` search whose fan-out holds a namespace whose tree names no such type.
    Fails when a later page leaves that namespace out of `type_check.skipped` while the
    caller reads it, or names it once they no longer do."""
    from server.auth.fanout import Fanout

    reads = [HOME, "ops"]

    async def fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=tuple(reads), cap=32)

    monkeypatch.setattr("server.memory.app.search.scope.resolve_fanout", fanout)
    monkeypatch.setattr("server.auth.fanout.resolve_fanout", fanout)
    world.trees["ops"] = type_tree.build([TypeEntry("ticket", "accepted")])
    for i in range(3):
        world.row(f"acme-{i}", 0.5 - i / 100, ["acme"])
    first = await _search(top_k=2, paging=True, entity_type="account", namespace_scope="all_mine")
    assert first.type_check is not None and first.type_check.skipped == ["ops"]
    again = await _search(top_k=2, page=first.next_page)
    assert again.type_check is not None and again.type_check.skipped == ["ops"]
    reads.remove("ops")
    narrowed = await _search(top_k=2, page=first.next_page)
    assert narrowed.type_check == TypeCheck(ranked_only=[], skipped=[], partial=False)


async def test_the_trace_refuses_a_type(world: _World) -> None:
    """The trace runs no type check: it would show rows memory.search drops."""
    with pytest.raises(ValidationError, match="entity_type is not served by memory.search_trace"):
        await handle_memory_search_trace(
            MemorySearchTraceInput(org="o", namespace=HOME, query="q", entity_type="account")
        )
    assert world.env.search_queries == []


def test_the_fact_leg_binds_the_type_set() -> None:
    """Fails when the leg reads past the set, or reads every row for a namespace the type
    resolved in none of whose entities it names."""
    q = SearchQuery(
        org="o",
        namespace=HOME,
        scope="private",
        agent="a",
        embedding_model="m",
        query_vec=[0.0],
        top_k=5,
        entity_names=TypeNames(("acme", "globex")),
    )
    where, params = _build_where(q)
    assert "hasAny(e.entities, {etype:Array(String)})" in where
    assert params["etype"] == ["acme", "globex"]
    empty_where, empty_params = _build_where(
        SearchQuery(**{**vars(q), "entity_names": TypeNames(())})
    )
    assert "hasAny(e.entities, {etype:Array(String)})" in empty_where
    assert empty_params["etype"] == []
    open_where, open_params = _build_where(SearchQuery(**{**vars(q), "entity_names": None}))
    assert not any("etype" in w for w in open_where) and "etype" not in open_params


def test_a_namespaces_names_are_cut_into_parameters_once_a_column(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when each statement cuts the type's names into parameters again: at 10,000
    names a cut takes tens of milliseconds of the event loop, and a typed search binds
    them in each of its legs."""
    from server.core.label_scope import LabelScope
    from server.memory.app.search import sql
    from server.memory.domain import search_types

    cuts: list[str] = []
    real = search_types.has_one_of

    def counted(column: str, values: Any, name: str) -> Any:
        cuts.append(column)
        return real(column, values, name)

    monkeypatch.setattr(search_types, "has_one_of", counted)
    names = TypeNames(("acme", "globex"))
    q = SearchQuery(
        org="o",
        namespace=HOME,
        scope="private",
        agent="a",
        embedding_model="m",
        query_vec=[0.0],
        top_k=5,
        entity_names=names,
    )
    assert _build_where(q) == _build_where(q)
    label = LabelScope(targets=(HOME,))
    for build in (sql._key_match_where, sql._anchor_pool_where, sql._digest_descent_where):
        params: dict[str, Any] = {}
        build(_arm_input(), params, label, names)
        assert params["etype"] == ["acme", "globex"]
    assert cuts == ["e.entities", "entities"]


async def test_each_namespace_resolves_the_type_in_its_own_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace whose vocabulary lacks the type is searched, or when the
    search is refused while another namespace holds the type."""
    from server.identity.app import namespace_ontology

    other = type_tree.build([TypeEntry("ticket", "accepted")])
    trees = {HOME: TYPES, "ops": other}

    async def snapshot(org: str, namespace: str) -> Any:
        return SimpleNamespace(types=trees[namespace])

    monkeypatch.setattr(namespace_ontology, "load_snapshot", snapshot)
    resolved = await type_filter.resolve_each("o", [HOME, "ops"], "account")
    assert list(resolved.filters) == [HOME] and resolved.skipped == ("ops",)
    assert resolved.filters[HOME].names == {"account", "customer"}
    # Refused in the first namespace's words only when no namespace holds the type.
    with pytest.raises(ValidationError) as e:
        await type_filter.resolve_each("o", ["ops", HOME], "service-desk")
    assert e.value.extra["reason"] == "entity_type_unknown" and "ops" in str(e.value)
    scope = type_check.TypeScope("account", resolved, {HOME: TypeNames(("acme",))}, ([], {}))
    assert scope.answer() == TypeCheck(ranked_only=[], skipped=["ops"], partial=False)
    assert scope.names_for("ops") == TypeNames(()) and scope.names_for(HOME) == TypeNames(("acme",))
    assert (
        "entity_type: account is not an accepted entity type in ops; ops not searched"
        in scope.explain()
    )


def test_the_scope_clauses_follow_the_search_identity() -> None:
    def clauses(**fields: Any) -> list[str]:
        return entity_type_rows.scope_where(SimpleNamespace(**fields))[0]

    assert clauses(agent="*", user_id=None, session_id=None) == []
    assert clauses(agent="-", user_id=None, session_id=None) == []
    assert clauses(agent="bot", user_id="u", session_id=None, session_ids=["s1", "s2"]) == [
        "agent = {ts_agent:String}",
        "user_id = {ts_user_id:String}",
        "session_id IN {ts_session_ids:Array(String)}",
    ]


ETYPE = TypeNames(("acme", "globex"))


def _arm_input(**more: Any) -> SimpleNamespace:
    return SimpleNamespace(
        **{
            "org": "o",
            "namespace": HOME,
            "agent": "a",
            "run_id": "",
            "tags": [],
            "tags_soft": False,
            "include_duplicates": None,
            **more,
        }
    )


@pytest.mark.parametrize(
    ("build", "column"),
    [
        ("_key_match_where", "e.entities"),
        ("_anchor_pool_where", "e.entities"),
        ("_digest_descent_where", "entities"),
    ],
)
def test_each_arm_reads_only_the_types_entities_and_only_under_a_type(
    build: str, column: str
) -> None:
    """Fails when an arm that builds its own WHERE reads past the type's names, or adds
    the term to a search without a type."""
    from server.core.label_scope import LabelScope
    from server.memory.app.search import sql

    where = getattr(sql, build)
    label = LabelScope(targets=(HOME,))
    params: dict[str, Any] = {}
    assert f"hasAny({column}, {{etype:Array(String)}})" in where(_arm_input(), params, label, ETYPE)
    assert params["etype"] == ["acme", "globex"]
    params = {}
    assert not any("etype" in part for part in where(_arm_input(), params, label, None))
    assert "etype" not in params


def _selected_names(select_list: str) -> set[str]:
    """The name each top-level item of `select_list` gives its column: its alias, or the
    bare column. A `--` comment names nothing."""
    body = re.sub(r"--[^\n]*", "", select_list)
    items, depth, start = [], 0, 0
    for i, c in enumerate(body):
        depth += {"(": 1, "[": 1, ")": -1, "]": -1}.get(c, 0)
        if c == "," and depth == 0:
            items.append(body[start:i])
            start = i + 1
    return {item.split()[-1] for item in [*items, body[start:]] if item.strip()}


@pytest.mark.parametrize("hiding", [False, True], ids=["plain", "hiding"])
def test_the_key_match_component_reads_the_entities_its_filter_tests(hiding: bool) -> None:
    """Fails when the component's inner read, filled as the search fills it, leaves out a
    column its outer filter reads (the type term's `entities`, or the label columns of a
    scope that leaves rows out), which ClickHouse refuses as an unknown identifier."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.memory.app.search.sql import _key_match_where, key_match_component_sql

    label = LabelScope(targets=(HOME,), unheld={HOME: ("r#1:public",)} if hiding else {})
    params: dict[str, Any] = {}
    where = _key_match_where(_arm_input(), params, label, ETYPE)
    statement = key_match_component_sql(" AND ".join(where), "namespace = {ns:String}")
    sql = label_scope.fill(statement, label, params)
    inner, outer = sql.split("FROM (", 1)[1].split(") AS e", 1)
    selected = _selected_names(inner.split("SELECT", 1)[1].split("FROM loom.", 1)[0])
    read = set(re.findall(r"\be\.(\w+)", outer))
    assert "hasAny(e.entities, {etype:Array(String)})" in outer
    assert "entities" in read and ("reach_removed" in read) is hiding
    assert read <= selected, read - selected


async def test_a_pools_entities_at_the_bound_list_cap_are_read_in_slices() -> None:
    """Fails when the point read of a search's pool binds its keys in one parameter past
    `FIELD_BYTES`, which ClickHouse refuses, or loses a key between the statements."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.entities import row_entities

    keys = [f"{i:05d}".ljust(1_024, "k") for i in range(33 * 150)]
    seen: list[list[str]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            seen.append(list((params or {})["keys"]))
            return []

    await row_entities(_CH(), org="o", namespaces=[HOME], keys=keys, scope=WHOLE_NAMESPACE)  # type: ignore[arg-type]
    assert len(seen) > 1
    assert all(len(format_bind_value(part)) <= FIELD_BYTES for part in seen)
    assert sorted(k for part in seen for k in part) == keys


async def test_a_typed_search_runs_no_stage_that_serves_no_memory_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a typed search plans the record plane or a chunk share, or starts the
    computed answers, the term leg, the entity summaries or the observations: none serves a
    memory row the check could judge."""
    from server.memory.app import retrieval
    from server.memory.app.search import computed, side_legs, term_leg

    read: list[str] = []

    async def summaries_present(*_: Any) -> set[str]:
        read.append("entity summaries")
        return set()

    monkeypatch.setattr(retrieval, "summary_entities_present", summaries_present)
    typed = MemorySearchInput(org="o", namespace=HOME, query="q", entity_type="account")
    plain = typed.model_copy(update={"entity_type": None})
    assert not computed._computes(typed) and computed._computes(plain)
    assert not term_leg.leg_on(typed) and term_leg.leg_on(plain)
    ctx = SimpleNamespace(input=typed, embedder=None, namespaces=[HOME], effective_entity_filter=[])
    assert await side_legs._launch_entity_summary_leg(ctx) is None  # type: ignore[arg-type]
    assert read == []
    await side_legs._launch_entity_summary_leg(SimpleNamespace(**{**vars(ctx), "input": plain}))  # type: ignore[arg-type]
    assert read == ["entity summaries"]
    assert (
        side_legs._launch_observation_leg(
            SimpleNamespace(**{**vars(ctx), "stated_value_update": True})
        )
        is None
    )  # type: ignore[arg-type]

    await _search(entity_type="account")
    assert world.env.search_queries
    for q in world.env.search_queries:
        assert "record" not in q.execution_planes and q.chunk_max_share == 0.0


async def test_a_taken_up_namespace_without_the_type_is_named_and_not_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a taken-up namespace whose tree names no such type is searched, or is
    left out of `type_check.skipped`, or when a taken-up hit is served unchecked."""
    world.trees["ops"] = type_tree.build([TypeEntry("ticket", "accepted")])
    world.trees["billing"] = TYPES
    world.row("ops-acme", 0.95, ["acme"], ns="ops")
    world.row("billing-acme", 0.9, ["acme"], ns="billing")
    world.row("billing-checkout", 0.85, ["checkout"], ns="billing")

    async def taken(org: str, home: str) -> list[str]:
        return ["ops", "billing"]

    monkeypatch.setattr(
        "server.identity.app.namespace_membership.taken_up_memory_namespaces", taken
    )
    out = await _search(entity_type="account", namespace_scope="taken_up")
    assert out.type_check is not None and out.type_check.skipped == ["ops"]
    assert [h.memory_key for h in out.taken_up_results] == ["billing-acme"]
    assert not [q for q in world.env.search_queries if q.namespace == "ops"]


async def test_a_taken_up_namespace_checked_on_its_ranked_hits_is_named(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a taken-up namespace whose legs read every type, as its set passes the
    bound, is left out of `type_check.ranked_only`, where its answer may be short."""
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    world.trees["billing"] = TYPES
    world.row("billing-acme", 0.9, ["acme"], ns="billing")
    world.row("billing-checkout", 0.85, ["checkout"], ns="billing")

    async def taken(org: str, home: str) -> list[str]:
        return ["billing"]

    monkeypatch.setattr(
        "server.identity.app.namespace_membership.taken_up_memory_namespaces", taken
    )
    out = await _search(entity_type="account", namespace_scope="taken_up")
    assert out.type_check == TypeCheck(ranked_only=[HOME, "billing"], skipped=[], partial=False)
    assert [h.memory_key for h in out.taken_up_results] == ["billing-acme"]


def _reader_reads(monkeypatch: pytest.MonkeyPatch, *namespaces: str) -> None:
    """The fan-out a later page's reader holds: the addressed namespace and `namespaces`."""
    from server.auth.fanout import Fanout

    async def fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=(HOME, *namespaces), cap=32)

    monkeypatch.setattr("server.auth.fanout.resolve_fanout", fanout)


def _billing_taken_up(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A taken-up namespace, `billing`, of the same types, with a row of each."""
    world.trees["billing"] = TYPES
    world.row("billing-acme", 0.9, ["acme"], ns="billing")
    world.row("billing-checkout", 0.85, ["checkout"], ns="billing")

    async def taken(org: str, home: str) -> list[str]:
        return ["billing"]

    monkeypatch.setattr(
        "server.identity.app.namespace_membership.taken_up_memory_namespaces", taken
    )


async def test_a_taken_up_namespace_whose_type_set_is_unread_is_dropped_and_named(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed read of a taken-up namespace's type set fails the search, serves
    one of its hits unchecked, or drops it without naming it in `degraded`."""
    _billing_taken_up(world, monkeypatch)
    world.ch.fail["set:billing"] = RuntimeError("the read did not answer")
    out = await _search(entity_type="account", namespace_scope="taken_up")
    assert _keys(out) == ["acme-renewal", "globex-contract"]
    assert out.taken_up_results == []
    assert "memory.search: taken_up_namespace_dropped (billing)" in degradations.current()
    assert out.type_check == TypeCheck(ranked_only=[], skipped=[], partial=False)
    assert not [q for q in world.env.search_queries if q.namespace == "billing"]


async def test_a_taken_up_type_set_read_past_its_row_cap_checks_the_ranked_hits(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a taken-up namespace whose type-set read passed its row cap is left out
    of `type_check.ranked_only`, or its hits are served unchecked."""
    _billing_taken_up(world, monkeypatch)
    world.ch.fail["set:billing"] = CAPPED
    out = await _search(entity_type="account", namespace_scope="taken_up")
    assert out.type_check == TypeCheck(ranked_only=["billing"], skipped=[], partial=False)
    assert [h.memory_key for h in out.taken_up_results] == ["billing-acme"]


async def test_a_later_page_of_a_taken_up_search_names_no_taken_up_namespace(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a later page names a taken-up namespace in `type_check`, as it would were
    the check parked after the taken-up read adds to it (`finish_beside`): none of that
    read's rows is on a later page."""
    _reader_reads(monkeypatch, "billing")
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    _billing_taken_up(world, monkeypatch)
    for i in range(3):
        world.row(f"acme-{i}", 0.5 - i / 100, ["acme"])
    first = await _search(top_k=2, paging=True, entity_type="account", namespace_scope="taken_up")
    assert first.type_check == TypeCheck(ranked_only=[HOME, "billing"], skipped=[], partial=False)
    assert first.next_page
    again = await _search(top_k=2, page=first.next_page)
    assert _keys(again) == ["acme-0", "acme-1"]
    assert again.type_check == TypeCheck(ranked_only=[HOME], skipped=[], partial=False)


async def test_a_page_a_reply_cut_parks_from_a_taken_up_search_answers_the_passs_check(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page of the hits a reply budget cut from a typed `taken_up` search names
    a taken-up namespace, or carries the `partial` of a taken-up vote, in `type_check`: none
    of its rows was searched there, and a page of the same search's ranked tail answers the
    check of its own pass alone."""
    from server.memory.app import search_pages

    _reader_reads(monkeypatch, "billing")
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    monkeypatch.setattr(search_pages, "get_client", lambda: world.ch)
    _billing_taken_up(world, monkeypatch)
    world.ch.fail["vote:billing"] = CAPPED
    first = await _search(entity_type="account", namespace_scope="taken_up")
    assert first.type_check == TypeCheck(ranked_only=[HOME, "billing"], skipped=[], partial=True)
    assert (_keys(first), first.taken_up_results) == (["acme-renewal", "globex-contract"], [])
    asked = MemorySearchInput(
        org="o",
        namespace=HOME,
        agent="a",
        query="q",
        auto_touch=False,
        entity_type="account",
        namespace_scope="taken_up",
    )
    park = search_pages.memory_search_parker(first, None, asked)
    parked = await park([first.results[1].model_dump()], 1)
    assert parked is not None
    later = await _search(page=parked.arguments["page"])
    assert _keys(later) == ["globex-contract"]
    assert later.type_check == TypeCheck(ranked_only=[HOME], skipped=[], partial=False)


@pytest.mark.parametrize("reads", [True, False])
async def test_a_page_names_a_dropped_taken_up_namespace_only_to_its_reader(
    world: _World, monkeypatch: pytest.MonkeyPatch, reads: bool
) -> None:
    """A page a reply budget cut from a `taken_up` search whose read of `billing` did not
    answer. Fails when the page drops the note that names `billing` while its reader reads
    it, or restores it once they no longer do: the note would name a namespace to a reader
    outside it."""
    from server.memory.app import search_pages

    _reader_reads(monkeypatch, *(["billing"] if reads else []))
    monkeypatch.setattr(search_pages, "get_client", lambda: world.ch)
    _billing_taken_up(world, monkeypatch)
    world.ch.fail["set:billing"] = RuntimeError("the read did not answer")
    first = await _search(entity_type="account", namespace_scope="taken_up")
    dropped = "memory.search: taken_up_namespace_dropped (billing)"
    assert dropped in degradations.current()
    asked = MemorySearchInput(
        org="o",
        namespace=HOME,
        agent="a",
        query="q",
        auto_touch=False,
        entity_type="account",
        namespace_scope="taken_up",
    )
    park = search_pages.memory_search_parker(first, None, asked)
    parked = await park([first.results[1].model_dump()], 1)
    assert parked is not None
    later = await _search(page=parked.arguments["page"])
    assert _keys(later) == ["globex-contract"]
    assert (dropped in later.degraded) is reads


@pytest.mark.parametrize("scope", ["all_mine", "taken_up"])
async def test_a_page_whose_readers_fan_out_is_unread_names_the_addressed_namespace_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """A page a reply budget cut from a typed search, read while the reader's fan-out cannot
    be read: an `all_mine` search whose `type_check` names `ops`, which the type is not one
    of, and a `taken_up` search whose read of `billing` did not answer. Fails when the page
    names any namespace but the addressed one in `type_check`, or restores the note that
    names `billing`, instead of narrowing to the addressed namespace and saying so."""
    from server.auth.fanout import Fanout
    from server.memory.app import search_pages

    async def fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=(HOME, "ops"), cap=32)

    async def unread(org: str, *_: object) -> Fanout:
        raise RuntimeError("the directory did not answer")

    monkeypatch.setattr("server.memory.app.search.scope.resolve_fanout", fanout)
    monkeypatch.setattr(search_pages, "get_client", lambda: world.ch)
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    world.trees["ops"] = type_tree.build([TypeEntry("ticket", "accepted")])
    _billing_taken_up(world, monkeypatch)
    world.ch.fail["set:billing"] = RuntimeError("the read did not answer")
    first = await _search(entity_type="account", namespace_scope=scope)
    dropped = "memory.search: taken_up_namespace_dropped (billing)"
    assert first.type_check is not None
    if scope == "all_mine":
        assert first.type_check.skipped == ["ops"]
    else:
        assert dropped in degradations.current()
    asked = MemorySearchInput(
        org="o",
        namespace=HOME,
        agent="a",
        query="q",
        auto_touch=False,
        entity_type="account",
        namespace_scope=scope,
    )
    park = search_pages.memory_search_parker(first, None, asked)
    parked = await park([first.results[1].model_dump()], 1)
    assert parked is not None
    monkeypatch.setattr("server.auth.fanout.resolve_fanout", unread)
    later = await _search(page=parked.arguments["page"])
    assert _keys(later) == ["globex-contract"]
    assert later.type_check == TypeCheck(ranked_only=[HOME], skipped=[], partial=False)
    assert dropped not in later.degraded
    assert [n for n in later.degraded if n.startswith("memory.search: page_narrowed")]


async def _with_private_notes(world: _World, monkeypatch: pytest.MonkeyPatch, **more: Any) -> Any:
    """A search whose caller keeps private notes about the namespace in `~ada`."""
    from server.memory.app import private_notes

    async def held(org: str, team: str) -> Any:
        return private_notes.PrivateReach(home="~ada", team=team, person="ada", org=org)

    monkeypatch.setattr(private_notes, "held", held)
    base: dict[str, Any] = {
        "org": "o",
        "namespace": HOME,
        "agent": "a",
        "query": "what did we agree with the customer",
        "top_k": 5,
        "auto_touch": False,
        "entity_type": "account",
    }
    asked = MemorySearchInput(**{**base, **more})
    asked._private_notes = True
    degradations.begin()
    return await handler.handle_memory_search(asked)


async def test_a_home_without_the_type_is_named_to_the_caller_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the caller's home, whose tree names no such type, is read, or is left
    out of their `type_check.skipped`, or is named in what the team's ledger row counts."""
    from server.memory.app.search.handler import _without_notes

    world.trees["~ada"] = type_tree.build([TypeEntry("ticket", "accepted")])
    world.row("note-acme", 0.95, ["acme"], ns="~ada")
    out = await _with_private_notes(world, monkeypatch)
    assert out.private_results == []
    assert out.type_check is not None and out.type_check.skipped == ["~ada"]
    assert not [q for q in world.env.search_queries if q.namespace == "~ada"]
    assert (out._looked.notes, out._looked.home) == ("untyped", "~ada")
    team = _without_notes(out, HOME, out.searched)
    assert team is not None and team.type_check is not None and team.type_check.skipped == []
    assert out.type_check.skipped == ["~ada"]


async def test_a_home_checked_on_its_ranked_hits_is_named_to_the_caller_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the caller's home, whose notes were checked on their ranked hits alone as
    its set passes the bound, is left out of their `type_check.ranked_only`, or is named in
    what the team's ledger row counts."""
    from server.memory.app.search.handler import _without_notes

    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    world.trees["~ada"] = TYPES
    world.row("note-acme", 0.95, ["acme"], ns="~ada")
    world.row("note-checkout", 0.9, ["checkout"], ns="~ada")
    out = await _with_private_notes(world, monkeypatch)
    assert [h.memory_key for h in out.private_results] == ["note-acme"]
    assert out.type_check is not None and out.type_check.ranked_only == [HOME, "~ada"]
    assert (out._looked.notes, out._looked.home) == ("read", "~ada")
    team = _without_notes(out, HOME, out.searched)
    assert team is not None and team.type_check is not None
    assert team.type_check.ranked_only == [HOME]


async def test_a_page_a_reply_cut_parks_answers_the_type_check_less_the_callers_home(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page of the hits a reply budget cut from a typed answer leaves its
    `type_check` out, or names the caller's home, which the answer named to them alone:
    a page's answer is counted whole in the team's ledger row, though its caller reads
    the home."""
    from server.memory.app import search_pages

    _reader_reads(monkeypatch, "~ada")
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    monkeypatch.setattr(search_pages, "get_client", lambda: world.ch)
    world.trees["~ada"] = TYPES
    world.row("note-acme", 0.95, ["acme"], ns="~ada")
    out = await _with_private_notes(world, monkeypatch)
    assert out.type_check is not None and out.type_check.ranked_only == [HOME, "~ada"]
    assert _keys(out) == ["acme-renewal", "globex-contract"]
    asked = MemorySearchInput(
        org="o", namespace=HOME, agent="a", query="q", auto_touch=False, entity_type="account"
    )
    park = search_pages.memory_search_parker(out, None, asked)
    parked = await park([out.results[1].model_dump()], 1)
    assert parked is not None
    later = await _search(page=parked.arguments["page"])
    assert _keys(later) == ["globex-contract"]
    assert later.type_check == TypeCheck(ranked_only=[HOME], skipped=[], partial=False)


async def test_a_later_page_does_not_name_the_callers_home(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search whose caller's notes were checked on their ranked hits alone names their
    home to them in `type_check`. Fails when a later page names it, as it would were the
    check parked after the read of the notes adds it (`finish_beside`): no note is on a
    later page, though its reader reads the home."""
    _reader_reads(monkeypatch, "~ada")
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    world.trees["~ada"] = TYPES
    world.row("note-acme", 0.95, ["acme"], ns="~ada")
    for i in range(3):
        world.row(f"acme-{i}", 0.5 - i / 100, ["acme"])
    first = await _with_private_notes(world, monkeypatch, paging=True, top_k=2)
    assert first.type_check is not None and first.type_check.ranked_only == [HOME, "~ada"]
    assert first.next_page
    again = await _search(top_k=2, page=first.next_page)
    assert _keys(again) == ["acme-0", "acme-1"]
    assert again.type_check == TypeCheck(ranked_only=[HOME], skipped=[], partial=False)


async def test_a_home_the_fan_out_left_unread_is_named_once_and_to_the_team(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An `all_mine` search whose fan-out holds the caller's home, whose tree names no such
    type. Fails when the home is named twice, or is left out of what the team's ledger row
    counts, where the fan-out the team's row records named it."""
    from server.auth.fanout import Fanout
    from server.memory.app.search.handler import _without_notes

    async def fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=(HOME, "~ada"), cap=32)

    monkeypatch.setattr("server.memory.app.search.scope.resolve_fanout", fanout)
    world.trees["~ada"] = type_tree.build([TypeEntry("ticket", "accepted")])
    world.row("note-acme", 0.95, ["acme"], ns="~ada")
    out = await _with_private_notes(world, monkeypatch, namespace_scope="all_mine")
    assert out.type_check is not None and out.type_check.skipped == ["~ada"]
    assert not [q for q in world.env.search_queries if q.namespace == "~ada"]
    assert (out._looked.notes, out._looked.home) == ("untyped", "")
    team = _without_notes(out, HOME, out.searched)
    assert team is None or (team.type_check is not None and team.type_check.skipped == ["~ada"])


async def test_a_private_note_is_typed_by_the_persons_rows_of_every_agent(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a private note's type check counts only the type rows of the searching
    agent, where the read found the person's notes of every agent."""
    world.trees["~ada"] = TYPES
    world.row("note-acme", 0.95, ["acme"], ns="~ada")
    out = await _with_private_notes(world, monkeypatch)
    assert [h.memory_key for h in out.private_results] == ["note-acme"]
    votes = {p["ns"]: p for _, p in world.ch.reads("WITH voting")}
    assert "ts_agent" not in votes["~ada"] and votes[HOME]["ts_agent"] == "a"


async def test_a_home_in_the_fan_out_binds_its_notes_by_the_persons_rows_of_every_agent(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An `all_mine` search by agent `a` whose fan-out holds the caller's home, where only
    agent `b`'s type rows type `initech`. Fails when the notes' legs bind, or their check
    votes within, the fan-out's set, read for agent `a` alone."""
    from server.auth.fanout import Fanout

    async def fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=(HOME, "~ada"), cap=32)

    monkeypatch.setattr("server.memory.app.search.scope.resolve_fanout", fanout)
    world.trees["~ada"] = TYPES
    world.ch.labels["initech"] = "customer"
    world.ch.agent_of["initech"] = "b"
    world.row("note-initech", 0.95, ["initech"], ns="~ada")
    out = await _with_private_notes(world, monkeypatch, namespace_scope="all_mine")
    legs = [q for q in world.env.search_queries if q.namespace == "~ada"]
    team = {q.entity_names.names for q in legs if q.agent == "a" and q.entity_names}
    notes = {q.entity_names.names for q in legs if q.agent == "*" and q.entity_names}
    assert team == {("acme", "globex")} and notes == {("acme", "globex", "initech")}
    assert "note-initech" not in _keys(out)
    assert [h.memory_key for h in out.private_results] == ["note-initech"]


async def test_each_namespace_is_counted_by_how_its_type_is_applied(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search's type filter leaves no trace in the metric: a namespace whose
    legs bind the set, one checked on its ranked hits alone, and a capped vote."""
    from server.observability import metrics

    kinds: list[str] = []
    monkeypatch.setattr(metrics, "record_type_filter", lambda *, kind: kinds.append(kind))
    await _search(entity_type="account")
    assert kinds == ["set"]
    kinds.clear()
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    await _search(entity_type="account")
    assert kinds == ["ranked"]
    kinds.clear()
    world.ch.fail["vote"] = CAPPED
    await _search(entity_type="account")
    # A pass that serves nothing searches once more, and that pass is counted too.
    assert set(kinds) == {"ranked", "capped"} and kinds.count("ranked") == kinds.count("capped")
    kinds.clear()
    await _search()
    assert kinds == []


async def test_a_search_query_page_answers_the_passs_check_less_the_callers_home(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `search.query` page of a typed `all_mine` search's memory tail, whose first page
    named `ops`, which the type is not one of, and the caller's home, whose notes were
    checked on their ranked hits alone. Fails when the page leaves out the check of the
    search's own pass, names `ops` once its reader no longer reads it, or names the home,
    in its answer or in what the team's ledger row counts; or when the next page call it
    names leaves out the type, which the agent reads the check against."""
    from server.auth.fanout import Fanout
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app.loom_search import handler as search_query
    from server.memory.app.loom_search import parked

    async def fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=(HOME, "ops"), cap=32)

    monkeypatch.setattr("server.memory.app.search.scope.resolve_fanout", fanout)
    monkeypatch.setattr(parked, "get_client", lambda: world.ch)
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    world.trees["ops"] = type_tree.build([TypeEntry("ticket", "accepted")])
    world.trees["~ada"] = TYPES
    world.row("note-acme", 0.95, ["acme"], ns="~ada")
    for i in range(3):
        world.row(f"acme-{i}", 0.5 - i / 100, ["acme"])
    first = await _with_private_notes(
        world, monkeypatch, paging=True, top_k=2, namespace_scope="all_mine"
    )
    assert first.type_check == TypeCheck(ranked_only=[HOME, "~ada"], skipped=["ops"])
    asked = SearchInput(
        org="o",
        namespace=HOME,
        query="what did we agree with the customer",
        page=first.next_page,
        sections=["memory"],
        entity_type="account",
        top_k=1,
    )
    for reads, skipped in ((("~ada", "ops"), ["ops"]), (("~ada",), [])):
        _reader_reads(monkeypatch, *reads)
        out = await search_query.handle_search(asked)
        memory = out.memory
        assert [h["memory_key"] for h in memory["results"]] == ["acme-0"]
        checked = TypeCheck(ranked_only=[HOME], skipped=skipped).model_dump()
        assert memory["type_check"] == checked
        assert (out._team_part or out).memory["type_check"] == checked
        assert memory["cut"].next.arguments["entity_type"] == "account"


async def test_a_page_a_reply_cut_parks_from_either_op_answers_the_passs_check(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A typed `all_mine` search whose fan-out holds `ops`, which the type is not one of,
    and whose rows were checked on their ranked hits alone, cut by a reply budget after its
    first hit: a `search.query` answer, whose cut parks its rows as refs, and a
    `memory.search` answer. Fails when the `search.query` page leaves out the check of the
    memory search's own pass, names `ops` once its reader no longer reads it, or answers
    another check than the `memory.search` page."""
    from server.auth.fanout import Fanout
    from server.memory.api.models_loom_search import SearchInput
    from server.memory.app import search_pages
    from server.memory.app.loom_search import handler as search_query
    from server.memory.app.loom_search import parked

    async def fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=(HOME, "ops"), cap=32)

    monkeypatch.setattr("server.memory.app.search.scope.resolve_fanout", fanout)
    monkeypatch.setattr(parked, "get_client", lambda: world.ch)
    monkeypatch.setattr(search_pages, "get_client", lambda: world.ch)
    monkeypatch.setattr(type_check, "TYPE_SET_MAX", 1)
    world.trees["ops"] = type_tree.build([TypeEntry("ticket", "accepted")])
    readers = ((("ops",), ["ops"]), ((), []))
    query = "what did we agree with the customer"
    asked = SearchInput(
        org="o",
        namespace=HOME,
        query=query,
        sections=["memory"],
        entity_type="account",
        namespace_scope="all_mine",
        # No lead holds a row back.
        explain=True,
    )
    _reader_reads(monkeypatch, "ops")
    first = await search_query.handle_search(asked)
    rows = first.memory["results"]
    assert [h["memory_key"] for h in rows] == ["acme-renewal", "globex-contract"]
    call = await parked.parker("search.query")(first, None, asked)(rows[1:], 1)
    assert call is not None
    refs_checks = []
    for reads, _ in readers:
        _reader_reads(monkeypatch, *reads)
        page = await search_query.handle_search(SearchInput.model_validate(call.arguments))
        assert [h["memory_key"] for h in page.memory["results"]] == ["globex-contract"]
        refs_checks.append(page.memory.get("type_check"))
    # One fake blob store: the `memory.search` answer is cut once the refs are read.
    _reader_reads(monkeypatch, "ops")
    answer = await _search(entity_type="account", namespace_scope="all_mine")
    assert _keys(answer) == ["acme-renewal", "globex-contract"]
    memory_asked = MemorySearchInput(
        org="o",
        namespace=HOME,
        agent="a",
        query=query,
        auto_touch=False,
        entity_type="account",
        namespace_scope="all_mine",
    )
    park = search_pages.memory_search_parker(answer, None, memory_asked)
    cut = await park([answer.results[1].model_dump()], 1)
    assert cut is not None
    for (reads, skipped), refs_check in zip(readers, refs_checks, strict=True):
        _reader_reads(monkeypatch, *reads)
        later = await _search(page=cut.arguments["page"])
        assert _keys(later) == ["globex-contract"]
        checked = TypeCheck(ranked_only=[HOME], skipped=skipped)
        assert later.type_check == checked and refs_check == checked.model_dump()


async def test_a_type_that_names_no_accepted_one_is_refused_before_the_embedding(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a type that resolves nowhere is refused only after the query's embedding:
    a typo would pay for a provider call and wait for it before its 422."""
    embedded: list[str] = []

    class _Embedder(_FakeEmbedder):
        async def embed(self, text: str) -> list[float]:
            embedded.append(text)
            return await super().embed(text)

    patch_handler_name(monkeypatch, "get_embedder", lambda: _Embedder())
    with pytest.raises(ValidationError) as e:
        await _search(entity_type="supplier")
    assert e.value.extra["reason"] == "entity_type_unknown"
    assert embedded == []


async def test_a_namespace_the_type_names_none_in_is_neither_counted_nor_read_for_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An `all_mine` search whose fan-out holds `ops`, whose tree names no such type. Fails
    when the identity read of the asked names covers `ops`, which is not searched, or the
    namespace count names it."""
    from server.auth.fanout import Fanout
    from server.identity.app import namespace_ontology
    from server.memory.app.search import scope

    trees = {HOME: TYPES, "ops": type_tree.build([TypeEntry("ticket", "accepted")])}

    async def snapshot(org: str, namespace: str) -> Any:
        return SimpleNamespace(types=trees[namespace])

    async def fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=(HOME, "ops"), cap=32)

    read: list[list[str]] = []

    async def names(org: str, namespaces: list[str], *_: Any, **__: Any) -> Any:
        read.append(list(namespaces))
        return {}, {}

    async def no_sets(input: Any, resolved: Any) -> Any:
        return None

    monkeypatch.setattr(namespace_ontology, "load_snapshot", snapshot)
    monkeypatch.setattr(scope, "resolve_fanout", fanout)
    monkeypatch.setattr(scope.identity_app, "search_names", names)
    monkeypatch.setattr(type_check, "settle", no_sets)
    input = MemorySearchInput(
        org="o",
        namespace=HOME,
        agent="a",
        query="acme",
        entity_type="account",
        entity_filter=["acme"],
        namespace_scope="all_mine",
    )
    run, work = scope._launch_scope_reads(input), dict[str, Any]()
    async with run:
        await scope._prelaunch_canonical_lookup(input, run, [], work)
        await scope._resolve_entity_scope(input, run, [], work)
    assert run.namespaces == [HOME] and work["namespace_count"] == 1
    assert read == [[HOME]]


async def test_the_retry_passs_type_check_reaches_the_answer() -> None:
    """Fails when the iterative judge's retry merges hits whose type check was capped, or
    whose namespace was checked on its ranked hits alone, while the answer still reports a
    whole check."""
    import server.memory.app.search as search_pkg
    from server.memory.app import search_llm
    from server.memory.app.search import fallbacks

    resolved = type_filter.SearchTypeFilter(
        {HOME: type_filter.resolve(TYPES, HOME, "account")}, {}, ()
    )
    scope = type_check.TypeScope("account", resolved, {HOME: TypeNames(("acme",))}, ([], {}))
    hit = _MemorySearchHit(
        memory_key="acme-renewal",
        memory_type="semantic",
        content_excerpt="we renewed acme",
        distance=0.5,
        similarity=0.5,
        rank_score=0.5,
        source="fact",
        namespace=HOME,
    )

    async def judge(query: str, excerpts: list[str]) -> tuple[bool, str]:
        return False, "when did acme renew"

    async def retry(_input: Any) -> Any:
        checked = TypeCheck(ranked_only=[HOME], partial=True)
        return SimpleNamespace(results=[], type_check=checked)

    budget = SimpleNamespace(
        fallback_affordable=lambda **_k: True,
        try_spend_llm=lambda _n: True,
        note_llm_call=lambda _n: None,
        try_spend_fallback=lambda **_k: True,
        remaining_wall_s=lambda: 5.0,
    )
    ctx = SimpleNamespace(
        input=MemorySearchInput(
            org="o", namespace=HOME, query="q", recipe="quality", top_k=5, entity_type="account"
        ),
        final_hits=[hit],
        chronological_intent=None,
        llm_free=False,
        search_budget=budget,
        namespaces=[HOME],
        actual_work={},
        type_scope=scope,
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(search_llm, "judge_results_iteratively", judge)
        mp.setattr(search_pkg, "handle_memory_search", retry)
        await fallbacks._maybe_iterative_retry(ctx)  # type: ignore[arg-type]
    assert scope.answer() == TypeCheck(ranked_only=[HOME], skipped=[], partial=True)
