"""Location searches can leave unused indexed source out of the scan."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.code.api.models_read import CodeReadWindow
from server.code.app.search import search
from server.code.store.index.search import SearchMixin

pytestmark = pytest.mark.asyncio


@pytest.fixture
def scans(monkeypatch):
    row = dict(
        chunk_id="a",
        path="src/app.py",
        scope="app::write",
        kind="function",
        start_line=1,
        end_line=2,
        symbol_ids=[],
    )

    def lexical(*args, locations_only, **kwargs):
        extra = {} if locations_only else {"content": "def write(): pass"}
        return [dict(row, lex_score=4.0, **extra)]

    lex = AsyncMock(side_effect=lexical)
    vec = AsyncMock(return_value=[dict(row, distance=0.1)])
    repo = SimpleNamespace(
        code_corpus_stats=AsyncMock(return_value=({}, 100, 50.0)),
        lexical_search_chunks=lex,
        vector_search_chunks=vec,
        symbols_fuzzy=AsyncMock(return_value=[]),
        symbols_named=AsyncMock(return_value=[]),
        definition_chunks=AsyncMock(return_value=[]),
        symbol_stats=AsyncMock(return_value={}),
        pr_corpus_stats=AsyncMock(return_value=([], 0)),
        paths_under_prefix=AsyncMock(return_value=[]),
        unit_signals=AsyncMock(return_value={}),
    )
    monkeypatch.setattr("server.code.app.search.preview._verify", AsyncMock(return_value=False))
    embedder = SimpleNamespace(model="local", embed=AsyncMock(return_value=[1.0, 0.0]))

    async def run(query="message dispatch", bodies="preview", rerank="none", **kwargs):
        lex.reset_mock()
        vec.reset_mock()
        res = await search(
            repo,
            "o",
            "n",
            query=query,
            bodies=bodies,
            rerank_endpoint=rerank,
            embedder=embedder,
            legs="hybrid",
            llm_legs="none",
            **kwargs,
        )
        assert lex.await_count == vec.await_count == 1
        return res, lex.await_args.kwargs["locations_only"], vec.await_args.kwargs["locations_only"]

    return run


@pytest.mark.parametrize(
    ("mode", "rerank", "compact_lexical", "compact_vector"),
    [
        ("preview", "none", True, True),
        ("paths", "none", True, True),
        ("preview", "", False, False),
        ("auto", "none", False, False),
    ],
)
async def test_location_scans_keep_the_inputs_of_every_active_ranker(
    mode, rerank, compact_lexical, compact_vector, scans
):
    res, lexical, vector = await scans(bodies=mode, rerank=rerank)
    assert lexical is compact_lexical
    assert vector is compact_vector
    assert res.units[0].via == "both"
    if mode == "auto":
        assert res.units[0].body == "def write(): pass"
    else:
        assert res.units[0].body == ""


@pytest.mark.parametrize(
    "request_fields",
    [
        {"query": "message dispatch error"},
        {"query": "fix message dispatch"},
        {"query": "how does MessageQueue.dispatch() work"},
        {"query": "message dispatch API"},
        {"query": "where are message dispatch tests"},
        {"query": "where is message dispatch documented"},
        {"report": "verify message dispatch"},
        {"top_k": 3},
        {"path_prefix": "src/"},
        {"focus_paths": ["src/app.py"]},
        {"exclude_unit_ids": ["other"]},
        {"user_recent_dirs": ["src"]},
        {"sort_by": "fan_in"},
    ],
)
async def test_preview_skips_indexed_source_when_no_wrapper_can_move(scans, request_fields):
    res, lexical, vector = await scans(**request_fields)
    assert lexical and vector
    assert not res.partial
    assert res.units[0].via == "both"
    assert res.units[0].body == ""


@pytest.mark.parametrize("fields", [{"track_path": "src/app.py"}, {"rerank": ""}])
async def test_other_body_consumers_keep_both_sources_even_for_a_preview(scans, fields):
    _, lexical, vector = await scans(query="message dispatch API", **fields)
    assert not lexical and not vector


async def test_preview_checks_the_original_question_when_search_uses_report_prose(
    scans, monkeypatch
):
    monkeypatch.setattr("server.code.app.search.pipeline._search_text", lambda *_: "public API")
    _, lexical, vector = await scans(
        query="message dispatch", report="how queues work", deadline_ms=60_000
    )
    assert not lexical and vector


async def test_preview_evidence_is_the_same_with_and_without_indexed_source(scans, monkeypatch):
    async def verify(repo, org, ns, spans, extents, budget, reader):
        (span,) = spans
        assert extents == {"src/app.py": (2, None)}
        span.status = "complete"
        span.indexed_commit = "a" * 40
        span.windows = [CodeReadWindow(start_line=1, end_line=2, text="def write():\n    send()\n")]
        return True

    monkeypatch.setattr("server.code.app.search.preview._verify", verify)
    monkeypatch.setattr("server.settings.settings.code_search_rerank_default", "")
    full, lexical, vector = await scans(query="message dispatch API", rerank="")
    assert not lexical and not vector
    lean, lexical, vector = await scans(query="message dispatch API")
    assert lexical and vector
    assert full.units == lean.units
    assert lean.units[0].body == "1\tdef write():\n2\t    send()\n"
    assert full.tokens_returned == lean.tokens_returned
    assert full.score_explanation == lean.score_explanation
    assert full.calibration_explanation == lean.calibration_explanation


@pytest.mark.parametrize("leg", ["lexical", "vector"])
async def test_location_projection_changes_only_the_selected_columns(leg):
    client = SimpleNamespace(query_all=AsyncMock(return_value=[]))
    repo = SimpleNamespace(_ch=client)
    for compact in (False, True):
        if leg == "lexical":
            await SearchMixin.lexical_search_chunks(
                repo, "o", "n", "local", ["file"], [0.9], path_prefix="lib/", locations_only=compact
            )
        else:
            await SearchMixin.vector_search_chunks(
                repo, "o", "n", "local", [1.0, 0.0], path_prefix="lib/", locations_only=compact
            )
    full, lean = client.query_all.await_args_list
    assert full.args[1:] == lean.args[1:]
    assert full.kwargs == lean.kwargs
    assert "content" in full.args[0] and "content" not in lean.args[0]
    assert "symbol_ids" in lean.args[0] and "context_description" not in lean.args[0]
    assert full.args[0].split("FROM", 1)[1] == lean.args[0].split("FROM", 1)[1]


async def test_deadline_keeps_a_single_source_read_for_a_possible_wrapper(scans):
    _, lexical, vector = await scans(deadline_ms=60_000)
    assert not lexical and vector


async def test_a_plain_preview_can_choose_a_wrapper_without_transferring_the_whole_pool(scans):
    res, lexical, vector = await scans(top_k=4, query="how does queued message delivery work")
    assert lexical and vector
    assert [unit.unit_id for unit in res.units] == ["a"]
