"""A file preview should not replace a matching declaration with a busy helper."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.code.app.search import search
from server.settings import settings

pytestmark = pytest.mark.asyncio


@pytest.fixture
def preview(monkeypatch):
    monkeypatch.setattr(settings, "code_fan_in_prior_cap", 0.25)
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    monkeypatch.setattr("server.code.app.search.preview._verify", AsyncMock(return_value=False))

    async def run(
        paths=("src/a.py", "src/b.py"),
        *,
        vector=(0, 1),
        kinds=(),
        popular=1,
        query="message dispatch",
        bodies="preview",
        rerank="none",
        top_k=8,
        **kwargs,
    ):
        rows = [
            dict(
                chunk_id=f"c{i}",
                symbol_ids=[f"s{i}"],
                path=path,
                scope=f"mod::process{i}",
                kind=kinds[i] if kinds else "function",
                start_line=10 * i + 1,
                end_line=10 * i + 2,
            )
            for i, path in enumerate(paths)
        ]
        stats = AsyncMock(return_value={f"s{popular}": {"fan_in_nontest": 1000}})
        repo = SimpleNamespace(
            code_corpus_stats=AsyncMock(return_value=({}, 100, 50.0)),
            lexical_search_chunks=AsyncMock(
                return_value=[dict(row, lex_score=10.0 - i) for i, row in enumerate(rows)]
            ),
            vector_search_chunks=AsyncMock(
                return_value=[dict(rows[j], distance=0.1 + 0.01 * i) for i, j in enumerate(vector)]
            ),
            symbols_fuzzy=AsyncMock(return_value=[]),
            symbols_named=AsyncMock(return_value=[]),
            definition_chunks=AsyncMock(return_value=[]),
            symbol_stats=stats,
            pr_corpus_stats=AsyncMock(return_value=([], 0)),
            unit_signals=AsyncMock(return_value={}),
        )
        embedder = SimpleNamespace(model="local", embed=AsyncMock(return_value=[1.0, 0.0]))
        result = await search(
            repo,
            "o",
            "n",
            query=query,
            bodies=bodies,
            top_k=top_k,
            rerank_endpoint=rerank,
            embedder=embedder,
            legs="hybrid",
            llm_legs="none",
            **kwargs,
        )
        return result, stats

    return run


@pytest.mark.parametrize("rerank", ["", "none"])
async def test_popularity_cannot_change_the_opening_of_a_file(preview, rerank, monkeypatch):
    monkeypatch.setattr(settings, "code_search_rerank_default", "")
    result, stats = await preview(("src/a.py", "src/a.py"), rerank=rerank)
    assert [(u.unit_id, u.start_line) for u in result.units] == [("c0", 1)]
    stats.assert_not_awaited()


async def test_both_searches_must_place_the_function_inside_the_requested_depth(preview):
    result, stats = await preview(("src/a.py", "src/b.py", "src/c.py"), vector=(0, 2, 1), top_k=2)
    assert result.units[0].unit_id == "c0"
    stats.assert_not_awaited()


async def test_only_corroborated_file_leaders_compete_on_caller_count(preview):
    result, stats = await preview(
        ("src/a.py", "src/b.py", "src/a.py", "src/c.py"), vector=(0, 1, 2)
    )
    assert [u.unit_id for u in result.units][:2] == ["c1", "c0"]
    stats.assert_awaited_once_with("o", "n", ["s0", "s1"])
    assert result.units[0].lexical_rank == result.units[0].vector_rank == 2
    assert "prior_cap=0.25" in result.score_explanation


@pytest.mark.parametrize(
    "kwargs",
    [
        {"query": "where are message dispatch tests"},
        {"vector": (0,)},
        {"paths": ("src/a.py", "src/conftest.py")},
        {"paths": ("src/a.py", "src/client_tests.py")},
        {"paths": ("src/a.py", "e2e/check.mts")},
        {"paths": ("src/a.py", "src/records.pb.go")},
        {"paths": ("src/a.py", "src/b_test.go")},
        {"paths": ("src/a.py", "src/b.spec.ts")},
    ],
)
async def test_no_stats_for_unconfirmed_or_test_results(preview, kwargs):
    result, stats = await preview(**kwargs)
    assert result.units[0].unit_id == "c0"
    stats.assert_not_awaited()


@pytest.mark.parametrize("setting", ["code_fusion_signals", "code_fan_in_prior_cap"])
async def test_disabled_prior_does_not_read_unused_counts(preview, monkeypatch, setting):
    monkeypatch.setattr(settings, setting, False if setting == "code_fusion_signals" else 0.0)
    result, stats = await preview()
    assert result.units[0].unit_id == "c0"
    stats.assert_not_awaited()


@pytest.mark.parametrize(
    "options",
    [
        {"bodies": "auto"},
        {"bodies": "paths"},
        {"min_fan_in": 1},
        {"sort_by": "fan_in"},
        {"track_path": "src/a.py"},
        {"rerank": "scorer"},
    ],
)
async def test_full_rank_and_explicit_caller_requests_keep_their_counts(
    preview, options, monkeypatch
):
    async def rerank(plan, query, ranked, *args, **kwargs):
        assert plan[0] == options.get("rerank", "")
        return ranked, frozenset()

    monkeypatch.setattr("server.code.app.search.rank._rerank_stage", rerank)
    result, stats = await preview(("src/a.py", "src/a.py"), **options)
    stats.assert_awaited_once_with("o", "n", ["s0", "s1"])
    assert result.units[0].unit_id == "c1"


@pytest.mark.parametrize("override", [None, "functions_first"])
async def test_caller_count_cannot_undo_functions_first_on_a_report(preview, monkeypatch, override):
    monkeypatch.setattr(settings, "code_search_query_max_tokens", 5)
    monkeypatch.setattr(
        settings, "code_search_kind_prior", "flat" if override else "functions_first"
    )
    result, stats = await preview(
        kinds=("class_skeleton", "function"),
        popular=0,
        query="The query cache returns stale results after a column changes its type",
        kind_prior=override,
    )
    assert "kind_prior=functions_first:moved" in result.score_explanation
    assert [u.unit_id for u in result.units] == ["c1", "c0"]
    stats.assert_not_awaited()


async def test_short_question_uses_the_regular_prior_under_functions_first(preview):
    result, stats = await preview(kind_prior="functions_first")
    assert result.units[0].unit_id == "c1"
    stats.assert_awaited_once_with("o", "n", ["s0", "s1"])
