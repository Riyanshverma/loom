"""The embedded preview index takes a snapshot of candidate inputs, never answers."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from server.code.app.search import preview_index as cache
from server.code.domain.search_scope import build_scope
from server.code.store.index import CodeRepo
from server.code.store.index import preview_parts as parts
from server.code.store.index import preview_rows as rows
from server.code.store.index.preview_reads import PreviewRepo

_KEY = ("org", "code-a", "local")


def _inventory():
    tables = [
        {
            "node": "node",
            "source": name,
            "id": name,
            "part": "",
            "digest": "",
            "masked": False,
            "pending": False,
            "bytes": 0,
        }
        for name in parts._TABLES
    ]
    chunk = dict(tables[0], id=None, part="all_1_4_1", digest="a" * 32, bytes=120)
    return [chunk, *tables]


@pytest.mark.parametrize(
    "change",
    [
        {"node": None},
        {"node": parts._NIL},
        {"node": "other"},
        {"source": "unknown"},
        {"masked": True},
        {"pending": True},
        {"digest": ""},
        {"digest": "0" * 32},
        {"part": "patch-7-all_1_4_1"},
        {"bytes": parts._MAX_BYTES + 1},
    ],
)
def test_incomplete_or_mutating_inventory_cannot_answer(change):
    records = _inventory()
    records[0].update(change)
    assert parts._checked(records) is None


def test_each_source_affects_the_inventory():
    records = _inventory()
    state = parts._checked(records)
    assert state is not None
    assert parts._checked([]) is None
    assert parts._checked(records[:-1]) is None
    assert parts._checked(records * parts._MAX_PARTS) is None
    assert parts._checked([dict(r, node="different") for r in records]) != state
    assert parts._checked(records[1:]) is None
    for i, table in enumerate(records[1:], start=1):
        changed = records.copy()
        changed[i] = dict(table, id=parts._NIL)
        assert parts._checked(changed) is None
        changed[i] = dict(table, pending=True)
        assert parts._checked(changed) is None
        changed[i] = dict(table, id="replacement")
        replaced = parts._checked(changed)
        assert replaced and replaced != state
        added = dict(records[0], source=table["source"], part="all_2_5_0", digest="b" * 32)
        updated = parts._checked([*records, added])
        assert updated and updated != state and table["source"] in updated.populated


def test_inventory_tracks_each_digest_and_counts_bytes_across_sources():
    records = _inventory()
    other = dict(records[0], source="code_symbols", bytes=parts._MAX_BYTES - records[0]["bytes"])
    state = parts._checked([*records, other])
    assert state is not None
    changed = parts._checked([*records, dict(other, digest="b" * 32)])
    assert changed and changed != state
    assert parts._checked([*records, dict(other, bytes=other["bytes"] + 1)]) is None


@pytest.mark.parametrize("count", [1, len(parts._TABLES)])
def test_inventory_counts_an_empty_table_once_and_orders_parts_across_sources(count):
    part, *tables = _inventory()
    names = parts._TABLES[:count]
    limit = parts._MAX_PARTS - (len(tables) - count)
    active = [dict(part, source=names[i % count], part=f"all_{i}_{i}_0") for i in range(limit)]
    records = [*tables, *active]
    state = parts._checked(records)
    assert state and len(state.parts) == parts._MAX_PARTS
    assert state == parts._checked(records[::-1])
    assert state.populated == frozenset(names)
    assert state.parts == tuple(
        sorted(
            [(r["source"], r["source"], r["part"], r["digest"]) for r in active]
            + [(name, name, "", "") for name in parts._TABLES[count:]]
        )
    )
    assert parts._checked([*records, part]) is None
    assert parts._checked([*records, tables[0]]) is None


def _row(name, words):
    return {
        "chunk_id": name,
        "path": name + ".py",
        "start_line": 1,
        "scope": "",
        "kind": "function",
        "content": name,
        "context_description": "",
        "symbol_ids": [name],
        "lexemes": words,
    }


def _candidates():
    data = rows._compile(
        [
            _row("a", "write write"),
            _row("b", "writes"),
            _row("c", "read write"),
            _row("d", "write"),
        ],
        rows.Corpus({"write": 3}, 4, 1.5),
        [{"name": "ReadMany"}],
    )
    assert data is not None
    return data


def test_postings_are_whole_words_and_ties_keep_source_order():
    data = _candidates()
    lexical = data.lexical(["write", "read"], [1, 2], 4, False)
    assert [(r["content"], r["lex_score"]) for r in lexical] == [("c", 3), ("a", 1), ("d", 1)]
    assert data.lexical(["writ"], [1], 5, True) == []
    assert "content" not in data.lexical(["write"], [1], 1, True)[0]
    lexical[0]["content"] = "changed"
    lexical[0]["symbol_ids"].clear()
    assert data.lexical(["read"], [1], 1, True)[0]["symbol_ids"] == ["c"]
    assert data.lexical(["read"], [1], 1, False)[0]["content"] == "c"


def test_oversized_indexes_stay_on_the_live_path(monkeypatch):
    corpus = rows.Corpus({}, 1, 1)
    monkeypatch.setattr(rows, "_MAX_POSTINGS", 1)
    assert rows._compile([_row("a", "a b")], corpus, []) is None


@pytest.fixture
def prepared(monkeypatch):
    base = CodeRepo(AsyncMock())
    state = parts._checked(_inventory())
    assert state
    monkeypatch.setattr(cache, "inventory", AsyncMock(return_value=state))
    monkeypatch.setattr(cache.erasing, "being_erased", AsyncMock(return_value=False))
    monkeypatch.setattr(cache, "candidates", AsyncMock(return_value=_candidates()))
    entries = cache.TtlCache(120, name="code.preview_index", maxsize=3)
    return base, cache.PreviewCache(entries), state


async def test_every_reuse_checks_the_inventory_and_erasure(prepared):
    base, local, state = prepared
    first = await local.for_request(base, _KEY)
    assert isinstance(first, PreviewRepo)
    assert isinstance(await local.for_request(base, _KEY), PreviewRepo)
    assert cache.candidates.await_count == 1
    assert cache.inventory.await_count == cache.erasing.being_erased.await_count == 3
    changed = parts.Inventory("another", state.parts, state.populated)
    cache.inventory.return_value = changed
    await local.for_request(base, _KEY)
    assert cache.candidates.await_count == 2
    cache.erasing.being_erased.return_value = True
    assert await local.for_request(base, _KEY) is base
    assert _KEY not in local.entries


async def test_a_fill_cannot_cross_a_mutation_or_erasure(prepared):
    base, local, state = prepared
    cache.inventory.side_effect = [state, None, state, state]
    assert await local.for_request(base, _KEY) is base
    assert not local.entries
    cache.erasing.being_erased.side_effect = [False, True]
    assert await local.for_request(base, _KEY) is base
    assert not local.entries


async def test_one_fill_does_not_queue_other_callers_or_hold_a_cancelled_lease(prepared):
    base, local, _ = prepared
    entered = asyncio.Event()

    async def wait(*_):
        entered.set()
        await asyncio.Event().wait()

    cache.candidates.side_effect = wait
    task = asyncio.create_task(local.for_request(base, _KEY))
    await entered.wait()
    assert await local.for_request(base, _KEY) is base
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not local.building and not local.entries


async def test_cross_scope_and_constrained_reads_use_the_live_store(prepared):
    base, local, _ = prepared
    repo = await local.for_request(base, _KEY)
    base._ch.query_all.return_value = []
    assert await repo.symbols_fuzzy(*_KEY[:2], "read", vote_only=True) == [{"hit": 1}]
    assert await repo.symbols_fuzzy(*_KEY[:2], "absent", vote_only=True) == []
    assert await repo.code_corpus_stats(*_KEY[:2], ["write", "read"]) == ({"write": 3}, 4, 1.5)
    assert await repo.unit_signals(*_KEY[:2], ["a"]) == {}
    assert await repo.symbol_stats(*_KEY[:2], ["a"]) == {}
    assert await repo.pr_corpus_stats(*_KEY[:2], ["word"]) == ([0], 0)
    base._ch.query_all.assert_not_called()
    assert not await repo.symbols_fuzzy("other", "code-a", "read", vote_only=True)
    assert not await repo.symbols_fuzzy(*_KEY[:2], "read", tests_only=True, vote_only=True)
    assert not await repo.lexical_search_chunks("org", "code-b", "local", ["read"], [1])
    assert not await repo.lexical_search_chunks(*_KEY, ["read"], [1], path_prefix="b")
    scope = build_scope(langs=["python"])
    assert not await repo.vector_search_chunks(*_KEY, [1, 0], locations_only=True, scope=scope)
    assert not await repo.vector_search_chunks(
        "other", "code-a", "local", [1, 0], locations_only=True
    )
    assert base._ch.query_all.await_count == 6


async def test_feedback_and_history_are_read_as_soon_as_present(prepared):
    base, local, state = prepared
    cache.inventory.return_value = parts.Inventory(
        state.node, state.parts, frozenset(parts._TABLES)
    )
    repo = await local.for_request(base, _KEY)
    base._ch.query_all.return_value = [{"unit_id": "u", "pos": 1, "neg": 0, "last_pos": None}]
    assert (await repo.unit_signals(*_KEY[:2], ["u"]))["u"][:2] == (1, 0)
    base._ch.query_all.return_value = [{"symbol_id": "f", "fan_in_calls": 3}]
    assert (await repo.symbol_stats(*_KEY[:2], ["f"]))["f"]["fan_in_calls"] == 3
    base._ch.query_one.return_value = {"n": 2, "dfs": [1]}
    assert await repo.pr_corpus_stats(*_KEY[:2], ["word"]) == ([1], 2)


async def test_new_sources_and_invalidated_fills_do_not_leak(prepared):
    base, local, _ = prepared
    await local.for_request(base, _KEY)
    await local.for_request(base, ("org", "code-b", "local"))
    await local.for_request(base, ("other", "code-a", "local"))
    assert cache.candidates.await_count == 3
    other = ("other", "code-b", "local")

    async def invalidate(*_):
        local.entries.clear()
        return _candidates()

    cache.candidates.side_effect = invalidate
    assert await local.for_request(base, other) is base
    assert not local.entries


async def test_a_nonlocal_engine_or_a_mapped_model_uses_normal_search(prepared, monkeypatch):
    base, local, _ = prepared
    monkeypatch.setattr(cache, "_cache", local)
    monkeypatch.setattr(cache.settings, "storage", "clickhouse")
    assert await cache.prepare(base, *_KEY) is base
    monkeypatch.setattr(cache.settings, "storage", "chdb")
    assert await cache.prepare(base, "org", "code-a", "remote") is base
    monkeypatch.setattr(cache, "code_vector_table", lambda label: "loom.code_chunks_prefix")
    assert await cache.prepare(base, *_KEY) is base
    cache.inventory.assert_not_called()


async def test_no_reuse_after_read_failure(prepared, monkeypatch):
    base, local, _ = prepared
    monkeypatch.setattr(cache, "_cache", local)
    monkeypatch.setattr(cache.settings, "storage", "chdb")
    monkeypatch.setattr(cache, "code_vector_table", lambda label: cache.DEFAULT_TABLE)
    assert isinstance(await cache.prepare(base, *_KEY), PreviewRepo)
    cache.inventory.side_effect = TimeoutError
    assert await cache.prepare(base, *_KEY) is base


async def test_load_respects_scope_limits_and_excludes_embeddings():
    ch = AsyncMock()
    state = parts.Inventory("node", (), frozenset({"code_term_df"}))
    ch.query_all.side_effect = [
        [{"term": "", "df": 1, "avgdl": 3.0}, {"term": "read", "df": 1}],
        [_row("a", "read")],
        [{"name": "Reader"}],
    ]
    prepared = await rows.candidates(ch, *_KEY, state)
    assert prepared is not None
    assert prepared.corpus.df == {"read": 1}
    for call in ch.query_all.call_args_list:
        sql, params = call.args
        assert "org = {org:String}" in sql and params["org"] == _KEY[0]
        assert "namespace = {ns:String}" in sql and params["ns"] == _KEY[1]
        assert "LIMIT" in sql
        if "code_chunks" in sql:
            assert "FINAL" in sql and "tombstoned_at IS NULL" in sql
            assert "embedding" not in sql.partition("FROM")[0]
            assert params["model"] == _KEY[2]

    ch.query_all.side_effect = [[{"term": "", "df": rows._MAX_CHUNKS + 1}]]
    assert await rows.candidates(ch, *_KEY, state) is None


@pytest.mark.parametrize("mode", ["symbol", "vector", "scoped", "prefix", "deadline", "hybrid"])
async def test_only_unrestricted_lexical_previews_prepare(monkeypatch, mode):
    from types import SimpleNamespace

    from server.code.app.search import pipeline

    monkeypatch.setattr(cache.settings, "storage", "chdb")
    monkeypatch.setattr(cache.settings, "embedding_model", "local")
    monkeypatch.setattr(pipeline, "resolve_deadline_ms", lambda ms: ms)
    state = SimpleNamespace(
        run_lexical=mode != "vector", run_vector=True, constrained=mode == "scoped"
    )

    async def route(*args, **kwargs):
        state.result = kwargs["result"]
        state.model = kwargs["model"]
        return None if mode == "symbol" else state

    monkeypatch.setattr(pipeline, "_route_before_legs", route)
    prepare = AsyncMock()
    monkeypatch.setattr(cache, "prepare", prepare)
    gather = AsyncMock(side_effect=StopAsyncIteration)
    monkeypatch.setattr(pipeline, "_gather_legs", gather)
    repo = CodeRepo(AsyncMock())
    task = pipeline.search(
        repo,
        *_KEY[:2],
        query="request credentials",
        embedding_model="local",
        path_prefix="src/" if mode == "prefix" else "",
        deadline_ms=500 if mode == "deadline" else None,
        bodies="preview",
    )
    if mode == "symbol":
        await task
        gather.assert_not_called()
    else:
        with pytest.raises(StopAsyncIteration):
            await task
        expected = prepare.return_value if mode == "hybrid" else repo
        assert gather.await_args.args[0] is expected
    if mode == "hybrid":
        prepare.assert_awaited_once_with(repo, *_KEY)
    else:
        prepare.assert_not_called()


def test_source_limit_counts_bytes(monkeypatch):
    monkeypatch.setattr(rows, "_MAX_SOURCE", 4)
    assert rows._compile([_row("中文", "go")], rows.Corpus({}, 1, 1), []) is None
