"""An implementation preview can replace a documented forwarding function."""

from __future__ import annotations

from textwrap import indent
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.code.app.search import pipeline, preview
from server.code.domain.extract.lang_python import parse_python
from server.code.domain.extract.py_decorated_chunks import python_chunks
from server.code.domain.index.question_kind import question_kind
from server.code.domain.units import CodeUnit
from server.core.errors import BACKEND_NOT_NOW

_QUERY = "how does queued message delivery work"
_DOC = (
    "Deliver a message to the selected queue and return a receipt for tracking its progress.\n"
    "Delivery waits for space before accepting a new message."
)
_FORWARD = """with Sender(channel) as sender:
    with sender.send(message) as receipt:
        yield receipt"""


def _function(path, source):
    parsed = parse_python("src/" + path + ".py", source.encode())
    single = next(c for c in python_chunks(parsed, max_chars=6000) if c.kind == "function")
    return CodeUnit(
        unit_id=path,
        path=single.path,
        symbol=single.scope,
        kind=single.kind,
        start_line=single.start_line,
        end_line=single.end_line,
        body=single.content,
        via="both",
        score=0.02,
    )


@pytest.fixture
def page(monkeypatch):
    send = f'''def send(self, message):
    """
{indent(_DOC, "    ")}
    """
    return self.channel.push(message)
'''
    wrapper = f'''@contextmanager
def send(channel, message):
    """
{indent(_DOC, "    ")}
    """
{indent(_FORWARD, "    ")}
'''
    units = [
        _function("sender", "class Sender:\n" + indent(send, "    ")),
        _function("public", wrapper),
        _function("queue", "def enqueue(message):\n    return write(message)\n"),
        _function("payload", "class Message:\n    def encode(self):\n        return self.data\n"),
    ]
    reads = []

    async def gather(repo, org, ns, state, *, query, **kwargs):
        state.work["question_kind"] = question_kind(query)

    async def verify(repo, org, ns, spans, extents, budget, reader):
        reads.append([r.path for r in spans])
        return False

    monkeypatch.setattr(preview, "_verify", verify)
    monkeypatch.setattr(
        preview, "repo_for_namespace", lambda *_: SimpleNamespace(path_prefixes=("src/",))
    )
    monkeypatch.setattr(pipeline, "_gather_legs", gather)
    monkeypatch.setattr(pipeline, "_fuse", lambda *_: (units, "rrf"))
    monkeypatch.setattr(pipeline, "_calibrate", lambda *_, **__: True)
    monkeypatch.setattr(pipeline, "_rank_units", AsyncMock(return_value=units))

    async def run(*, query=_QUERY, bodies="preview", **kwargs):
        result = await pipeline.search(None, "org", "ns", query=query, bodies=bodies, **kwargs)
        if bodies == "preview":
            assert reads.pop() == [u.path for u in result.units]
            assert not reads and len(result.units) <= 3
        return result

    return units, run


async def test_preview_keeps_the_method_and_shows_the_queried_owner(page):
    units, run = page
    result = await run(top_k=4)
    assert [u.unit_id for u in result.units] == ["sender", "queue", "payload"]
    assert [u.score for u in result.units] == [units[i].score for i in (0, 2, 3)]
    assert result.retrieval_work["preview_delegates"] == 1


@pytest.mark.parametrize(
    "case",
    [
        "name",
        "docs",
        "receiver",
        "target",
        "package",
        "short",
        "missing",
        "wrapped",
        "comment",
        "owner",
        "via",
        "outside",
        "test",
        "large",
    ],
)
async def test_preview_keeps_unproven_wrappers_and_rejects_unsafe_replacements(page, case):
    units, run = page
    wrapper, candidate = units[1], units[3]
    if case == "name":
        wrapper.symbol = "src.public::deliver"
    elif case == "docs":
        wrapper.body = wrapper.body.replace("progress", "status")
    elif case == "receiver":
        wrapper.body = wrapper.body.replace("sender.send", "other.send")
    elif case == "target":
        wrapper.body = wrapper.body.replace("Sender(channel)", "Source(channel)")
    elif case == "package":
        units[0].symbol = "other.sender::Sender::send"
    elif case == "short":
        for unit in units[:2]:
            for line in _DOC.splitlines():
                unit.body = unit.body.replace(line, "A brief description")
    elif case == "missing":
        candidate.body = ""
    elif case == "wrapped":
        wrapper.body = wrapper.body.replace("yield receipt", "yield transform(receipt)")
    elif case == "comment":
        wrapper.body = wrapper.body.replace("with sender.send", "# with sender.send")
    elif case == "owner":
        candidate.symbol = "src.payload::Header::encode"
    elif case == "via":
        candidate.via = "vector"
    elif case == "outside":
        candidate.path = "private/payload.py"
    elif case == "test":
        candidate.path = "src/tests/test_payload.py"
    else:
        wrapper.body = " " * 10_000 + wrapper.body
    result = await run()
    assert [u.unit_id for u in result.units] == ["sender", "public", "queue"]


@pytest.mark.parametrize(
    "args",
    [
        {"query": "where is the public API for queued message delivery"},
        {"query": "where is the send method for queued message delivery"},
        {"query": "verify queued message delivery"},
        {"query": "how does Sender.send() deliver a message"},
        {"query": "where are the tests for queued message delivery"},
        {"top_k": 3},
        {"path_prefix": "src/"},
        {"legs": "vector"},
        {"bodies": "none"},
        {"bodies": "paths"},
        {"query": "where is queued message delivery documented"},
        {"user_recent_dirs": ["src"]},
        {"exclude_unit_ids": ["other"]},
        {"bodies": "auto"},
    ],
)
async def test_preview_preserves_other_search_intents_and_the_page_boundary(page, args):
    _, run = page
    result = await run(**args)
    assert [u.unit_id for u in result.units[:3]] == ["sender", "public", "queue"]


async def test_preview_keeps_the_original_three_when_the_new_card_cannot_fit(page):
    units, run = page
    budget = (await run(top_k=3)).tokens_returned
    units[3].path = "src/" + "x" * 150 + ".py"
    result = await run(top_k=4, token_budget=budget)
    assert [u.unit_id for u in result.units] == ["sender", "public", "queue"]
    assert result.tokens_returned == budget


async def test_direct_return_can_free_the_last_slot_for_a_different_owner(page):
    units, run = page
    doc = "Open the requested record from the archive, using its stored key to look up the current version."
    units[0] = _function(
        "storage",
        f'''class Archive:
    def fetch(self, key):
        """{doc}"""
        return self.backend.lookup(key)
''',
    )
    units[1], units[2] = (
        units[2],
        _function(
            "access",
            f'''def fetch(path, key):
    """{doc}"""
    with Archive(path) as storage:
        return storage.fetch(key)
''',
        ),
    )
    units[3] = _function(
        "records", "class Record:\n    def decode(self):\n        return self.value\n"
    )
    result = await run(query="how does record decoding work", top_k=4)
    assert [u.unit_id for u in result.units] == ["storage", "queue", "records"]
    assert not result.preview_terms


@pytest.mark.parametrize("protected", ["reranked", "history", "votes", "definitions", "partial"])
async def test_preview_respects_protected_rankings(page, monkeypatch, protected):
    units, run = page

    async def rank(repo, org, ns, state, *args, **kwargs):
        if protected == "reranked":
            state.reranked = frozenset({"public"})
        elif protected == "history":
            state.history_units = [units[1]]
        elif protected == "votes":
            state.history_rows = [{"chunk_id": "public"}]
            state.history_stats = {"skipped": "", "prs": 1, "files": 1}
            state.use_history = True
        elif protected == "definitions":
            state.definition_rows = [{"chunk_id": "public"}]
        else:
            state.result.legs_timed_out = ["vector"]
        return units

    monkeypatch.setattr(pipeline, "_rank_units", rank)
    result = await run()
    if protected == "votes":
        assert result.route == "hybrid+history"
    assert [u.unit_id for u in result.units] == ["sender", "public", "queue"]


_QUEUE_QUESTION = "A job arrives while all workers are busy. Where is it put on the queue?"
_TWO_PLACES = (
    "Trace a queued job through the scheduler. "
    "Where does it enter the queue, and where is it dispatched?"
)


@pytest.fixture
def queue_page(page):
    units, run = page
    units[:] = [
        CodeUnit(
            unit_id=path,
            path=f"src/{path}",
            start_line=rank,
            end_line=rank + 2,
            via="both",
            score=1 / rank,
            kind="function",
        )
        for rank, path in enumerate(
            ("enqueue_test.go", "dispatch_test.go", "queue_test.go", "enqueue.go", "queue.go"),
            start=1,
        )
    ]
    return units, run


@pytest.mark.parametrize("name", ["queue.c", "`queue.c`", "queue.h", "queue.m", "queue.jsx"])
async def test_preview_preserves_an_explicit_file_with_any_extension(queue_page, name):
    units, run = queue_page
    units[2].path = "src/tests/" + name.strip("`")
    result = await run(query=f"Where is {name}?")
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize("other", [True, False])
async def test_preview_makes_room_for_functions_when_every_file_is_a_test(queue_page, other):
    units, run = queue_page
    if other:
        units[3].kind = "other"
    result = await run(query=_QUEUE_QUESTION)
    kept = (0, 1, 4) if other else (0, 3, 4)
    assert [u.unit_id for u in result.units] == [units[i].unit_id for i in kept]
    assert [u.score for u in result.units] == [units[i].score for i in kept]
    assert [u.pointer for u in result.units] == [units[i].pointer for i in kept]
    assert "preview_delegates" not in result.retrieval_work


async def test_preview_keeps_two_source_files_for_two_location_questions(queue_page):
    units, run = queue_page
    units[0].path = "src/queue.ts"
    units[1].path = "src/__tests__/jobs.js"
    units[2].path = "src/jobs.spec.ts"
    units[3].path = "src/dispatch.ts"
    result = await run(query=_TWO_PLACES)
    assert [u.path for u in result.units] == [units[i].path for i in (0, 1, 3)]
    single = await run(query=_QUEUE_QUESTION)
    assert [u.path for u in single.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize(
    "args",
    [
        {"query": "Where is queue behavior tested?"},
        {"query": "Where are the queue specs?"},
        {"query": "Where are the Jest cases for queue dispatch?"},
        {"query": "Where does Jest exercise queue dispatch?"},
        {"query": "Where does Cypress exercise queue dispatch?"},
        {"query": "Where are the e2e checks for the queue?"},
        {"query": "Where is end-to-end queue behavior verified?"},
        {"query": "Where does Playwright run the queue workflow?"},
        {"query": "Where are the queue dispatch assertions?"},
        {"query": "Where are the queue guides?"},
        {"query": "Where are the queue tutorials?"},
        {"query": "Where are the queue manuals?"},
        {"query": "Where is queue behavior documented?"},
        {"query": "Where is queue_test.go?"},
        {"query": "Where does TestQueue put a job?"},
        {"query": "queued jobs"},
        {"query": "Where is the job queued?\nSteps to reproduce the issue follow."},
        {"query": "Where is the job queued? Where is it sent? Where is it received?"},
        {"query": "Where is the queue or where is the stack?"},
        {"report": "The setup uses a test queue."},
        {"path_prefix": "src/"},
        {"top_k": 3},
        {"legs": "lexical"},
        {"kind_prior": "structural"},
        {"connectivity": "support"},
        {"focus_paths": ["src/"]},
        {"bodies": "paths"},
    ],
)
async def test_preview_keeps_rank_for_other_requests(queue_page, args):
    units, run = queue_page
    result = await run(**{"query": _QUEUE_QUESTION, **args})
    assert [u.path for u in result.units[:3]] == [u.path for u in units[:3]]


async def test_preview_keeps_an_explicit_path_in_a_test_directory(queue_page):
    units, run = queue_page
    files = ("__tests__/enqueue", "__tests__/dispatch", "__tests__/queue", "enqueue", "queue")
    for unit, name in zip(units, files, strict=True):
        unit.path = f"src/{name}.jsx"
    result = await run(query="Where does src/__tests__/queue.jsx mount the component?")
    assert [u.path for u in result.units] == [u.path for u in units[:3]]
    plain = await run(query="Where does the queue mount the component?")
    assert [u.path for u in plain.units] == [units[i].path for i in (0, 3, 4)]


async def test_preview_needs_distinct_scoped_functions_in_the_page_and_budget(queue_page):
    units, run = queue_page
    units[3].path = "private/queue.go"
    units[4].via = "vector"
    original = [u.path for u in units[:3]]
    result = await run(query=_QUEUE_QUESTION)
    assert [u.path for u in result.units] == original
    units[3].path = units[4].path = "src/" + "x" * 200 + ".go"
    units[4].via = "both"
    same = await run(query=_QUEUE_QUESTION, token_budget=result.tokens_returned)
    assert [u.path for u in same.units] == original
    assert same.tokens_returned == result.tokens_returned
    distinct = await run(query=_QUEUE_QUESTION)
    assert [u.unit_id for u in distinct.units] == [units[i].unit_id for i in (0, 1, 3)]


@pytest.mark.parametrize(
    "path",
    [
        "vendor/job.go",
        "generated/job.go",
        "examples/job.go",
        "queue.pb.go",
        "queue.pyi",
        "queue.d.ts",
        "queue.d.mts",
        "queue.md",
        "jobs.spec.ts",
        "jobs/__mocks__/run.ts",
        "conftest.py",
        "e2e/submit.ts",
        "e2e/submit.mts",
        "cypress/submit.cts",
        "queue/tests.py",
        "queue_tests.py",
        "queue/test.py",
        "tests.py",
        "integration_tests/queue.py",
        "queue_test.rs",
        "TestQueue.java",
        "queue_unittest.cc",
        "jobs.spec.mts",
        "jobs.test.cts",
        "fixtures/job.go",
        "testdata/job.go",
    ],
)
async def test_preview_only_considers_source_functions_in_the_next_two_files(queue_page, path):
    units, run = queue_page
    units[3].path = f"src/{path}"
    units[4].kind = "file_header"
    units.append(
        units[3].model_copy(update={"unit_id": "last", "path": "src/send.go", "score": 0.1})
    )
    result = await run(query=_QUEUE_QUESTION, top_k=6)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


@pytest.mark.parametrize("path", ["conftest.py", "jobs.spec.mts", "testdata/job.go"])
async def test_preview_needs_an_implementation_beside_two_tests(queue_page, path):
    units, run = queue_page
    units[0].path = f"src/{path}"
    result = await run(query=_TWO_PLACES)
    assert [u.path for u in result.units] == [u.path for u in units[:3]]


async def test_preview_keeps_the_first_replacement_when_only_one_fits(queue_page):
    units, run = queue_page
    budget = (await run(query=_QUEUE_QUESTION, top_k=3)).tokens_returned
    first = await run(query=_QUEUE_QUESTION, top_k=4)
    units[4].path = "src/" + "x" * 150 + ".go"
    result = await run(query=_QUEUE_QUESTION, token_budget=budget)
    assert [u.path for u in result.units] == [units[i].path for i in (0, 1, 3)]
    assert result.tokens_returned == first.tokens_returned <= budget


def _indexed(unit):
    return {
        "chunk_id": unit.unit_id,
        "path": unit.path,
        "scope": unit.symbol,
        "kind": unit.kind,
        "start_line": unit.start_line,
        "end_line": unit.end_line,
        "content": unit.body,
    }


async def _projected(units, lookup, *, budget=0):
    from server.code.app.search.state import CodeSearchResult

    repo = SimpleNamespace(chunks_by_keys=lookup)
    projected = [u.model_copy(update={"body": ""}) for u in units]
    result = CodeSearchResult(preview_terms=frozenset({"message"}))
    result.preview_model = "local"
    await preview.serve_preview(repo, "org", "ns", result, projected, budget, paths_only=False)
    assert all(not u.body for u in projected + result.units)
    return result


async def test_projected_wrapper_checks_only_the_matching_pair_and_owner(page):
    units, _ = page
    needed = [units[i] for i in (0, 1, 3)]
    lookup = AsyncMock(return_value=[_indexed(u) for u in reversed(needed)])
    result = await _projected(units, lookup)
    assert [u.unit_id for u in result.units] == ["sender", "queue", "payload"]
    assert result.retrieval_work["preview_delegates"] == 1
    lookup.assert_awaited_once()
    org, ns, model, keys = lookup.await_args.args
    assert (org, ns, model) == ("org", "ns", "local")
    assert sorted(keys) == sorted((u.path, u.unit_id) for u in needed)


@pytest.mark.parametrize("case", ["no_pair", "package", "owner", "vector", "tests", "budget"])
async def test_no_lookup_without_a_viable_wrapper_and_another_owner(page, case):
    units, _ = page
    if case == "no_pair":
        units[1].symbol = "src.public::receive"
    elif case == "package":
        units[1].symbol = "external.client::send"
    elif case == "owner":
        units[3].symbol = "src.other::Unrelated::run"
    elif case == "vector":
        units[0].via = "vector"
    elif case == "tests":
        units[1].path = "src/tests/client.py"
    lookup = AsyncMock(return_value=[])
    result = await _projected(units, lookup, budget=1 if case == "budget" else 0)
    assert [u.unit_id for u in result.units] == (
        [] if case == "budget" else ["sender", "public", "queue"]
    )
    lookup.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        {"chunk_id": "old"},
        {"path": "other.py"},
        {"scope": "moved::send"},
        {"kind": "other"},
        {"start_line": 9},
        {"end_line": 91},
        {"content": ""},
        {"content": "def send(): pass"},
        "missing",
        "duplicate",
        "no_owner",
    ],
)
async def test_changed_indexed_evidence_cannot_move_a_wrapper(page, change):
    units, _ = page
    rows = [_indexed(units[i]) for i in (0, 1, 3)]
    if change == "missing":
        del rows[1]
    elif change == "duplicate":
        rows.append(dict(rows[0]))
    elif change == "no_owner":
        del rows[2]
    else:
        rows[1].update(change)
    lookup = AsyncMock(return_value=rows)
    result = await _projected(units, lookup)
    lookup.assert_awaited_once()
    assert [u.unit_id for u in result.units] == ["sender", "public", "queue"]
    assert "preview_delegates" not in result.retrieval_work


async def test_loaded_chunk_ids_are_compared_as_the_same_strings_used_for_ranking(page):
    from uuid import UUID

    units, _ = page
    for i, unit in enumerate(units):
        unit.unit_id = str(UUID(int=i + 1))
    rows = [_indexed(units[i]) for i in (0, 1, 3)]
    for row in rows:
        row["chunk_id"] = UUID(row["chunk_id"])
    lookup = AsyncMock(return_value=rows)
    result = await _projected(units, lookup)
    assert [u.unit_id for u in result.units] == [units[i].unit_id for i in (0, 2, 3)]
    assert result.retrieval_work["preview_delegates"] == 1


async def test_indexed_wrapper_lookup_cannot_hide_a_refusal(page):
    units, _ = page
    lookup = AsyncMock(side_effect=PermissionError("missing grant"))
    with pytest.raises(PermissionError, match="missing grant"):
        await _projected(units, lookup)


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("transient read failure"),
        ConnectionError("no answer"),
        *(kind("busy") for kind in BACKEND_NOT_NOW),
        DatabaseError("Code: 202. DB::Exception: Too many simultaneous queries."),
    ],
)
async def test_a_failed_optional_read_keeps_the_ranking(page, error, monkeypatch):
    from unittest.mock import Mock

    from server.code.app.search import preview_delegation

    units, _ = page
    partial = Mock()
    monkeypatch.setattr(preview_delegation.degradations, "partial", partial)
    result = await _projected(units, AsyncMock(side_effect=error))
    assert [u.unit_id for u in result.units] == ["sender", "public", "queue"]
    assert "preview_delegates" not in result.retrieval_work
    partial.assert_called_once_with("code_index", "preview_delegation_unavailable", error)


@pytest.mark.parametrize("code", [62, 497])
async def test_a_refused_statement_is_not_an_unavailable_backend(page, code):
    units, _ = page
    error = DatabaseError(f"Code: {code}. DB::Exception: Refused.")
    with pytest.raises(DatabaseError, match="Refused"):
        await _projected(units, AsyncMock(side_effect=error))
