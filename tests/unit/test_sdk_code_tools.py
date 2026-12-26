"""Opt-in model code tools keep application scope and whole evidence under a budget."""

from __future__ import annotations

import json

import httpx
import pytest
from loom import Agent
from loom.code_tools import fit_code_result
from loom.errors import LoomError
from loom.tools import tool_definitions


def harness(data: dict, *, status: int = 200) -> tuple[Agent, list]:
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(status, json=data, headers={"X-Request-Id": "code-result-123"})

    agent = Agent("acme", "memory-home", "coder", api_key="secret", mentor_brief=False)
    agent.transport._client = httpx.AsyncClient(
        base_url="http://example.invalid", transport=httpx.MockTransport(handle)
    )
    return agent, calls


async def test_code_tool_is_opt_in_and_formats_without_changing_default_memory_tools():
    agent, calls = harness({})
    assert len(agent.tools().definitions()) == len(tool_definitions()) == 6
    with pytest.raises(LoomError, match="requires code_namespace"):
        agent.tools(only=["loom_code_lookup"])
    enabled = agent.tools(code_namespace="code-repo", only=["loom_code_lookup"])
    for fmt, schema_key in (("generic", "parameters"), ("anthropic", "input_schema")):
        (spec,) = enabled.definitions(fmt)
        assert spec["name"] == "loom_code_lookup"
        assert spec[schema_key]["required"] == ["kind", "target"]
        assert spec[schema_key]["additionalProperties"] is False
    (spec,) = enabled.definitions("openai")
    assert spec["function"]["name"] == "loom_code_lookup"
    assert len(agent.tools(code_namespace="code-repo").definitions()) == 7
    assert agent.tools(code_namespace="code-repo").definitions()[0]["name"] == "loom_code_lookup"
    for options in (
        {"code_namespace": " "},
        {"code_namespace": "code-repo", "max_result_chars": 255},
    ):
        with pytest.raises(LoomError):
            agent.tools(**options)
    assert calls == []
    await agent.close()


@pytest.mark.parametrize("target", ["Foo::~Foo", "Foo::operator()", "src/Foo.cpp:123"])
async def test_code_callers_accepts_cpp_names_and_path_line_at_three_hops(target):
    agent, calls = harness({"edges": [], "epistemic": "lower_bound"})
    await agent.tools(code_namespace="code-repo").execute(
        "loom_code_lookup", {"kind": "callers", "target": target, "depth": 3}
    )
    assert calls[0][1]["name"] == target and calls[0][1]["depth"] == 3
    await agent.close()


async def test_code_lookup_preserves_scope_on_authorization_refusal_without_fallback():
    agent, calls = harness({"detail": {"code": "FORBIDDEN", "message": "denied"}}, status=403)
    with pytest.raises(LoomError):
        await agent.tools(code_namespace="code-repo").execute(
            "loom_code_lookup", {"kind": "symbol", "target": "pkg.fn"}
        )
    assert len(calls) == 1 and calls[0][1]["namespace"] == "code-repo"
    assert agent.namespace == "memory-home"
    await agent.close()


@pytest.mark.parametrize(
    ("kind", "target", "depth", "fields"),
    [
        (
            "symbol",
            "src.flask.blueprints::Blueprint::__init__",
            None,
            {"name": "src.flask.blueprints::Blueprint::__init__"},
        ),
        (
            "search",
            "How are nested blueprints registered?",
            None,
            {"query": "How are nested blueprints registered?", "top_k": 3},
        ),
        (
            "callers",
            "DB::Context::getSettingsRef",
            2,
            {"name": "DB::Context::getSettingsRef", "depth": 2, "max_nodes": 20},
        ),
        (
            "impact",
            "std::vector<int>::push_back",
            2,
            {"name": "std::vector<int>::push_back", "depth": 2, "per_hop_limit": 20},
        ),
    ],
)
async def test_code_lookup_uses_real_metadata_transport_and_fixed_scope(
    kind, target, depth, fields
):
    data = {
        "ambiguous": True,
        "candidates": ["pkg.Other"],
        "epistemic": "lower_bound",
        "causes": ["treesitter_only_files"],
        "as_of": {"git_head": "abc123"},
    }
    agent, calls = harness(data)
    tools = agent.tools(code_namespace="code-repo", user_id="u", session_id="s")
    args = {"kind": kind, "target": target, **({"depth": depth} if depth else {})}
    result = json.loads(await tools.execute("loom_code_lookup", args))
    assert result == {
        "op": "code." + kind,
        "request_id": "code-result-123",
        "scope": {"org": "acme", "namespace": "code-repo"},
        "data": data,
    }
    path, sent = calls[0]
    assert path == "/v1/code." + kind
    assert sent.items() >= fields.items()
    assert (sent["org"], sent["namespace"], sent["agent"], sent["user_id"]) == (
        "acme",
        "code-repo",
        "coder",
        "u",
    )
    assert sent["include_lessons"] is False
    if kind == "symbol":
        assert (
            sent["include_history"]
            is sent["include_examples"]
            is sent["uses"]
            is sent["uses_brief"]
            is False
        )
    assert agent.namespace == "memory-home"
    await tools.execute("loom_note", {"addition": "keep this in memory"})
    assert calls[-1][1]["namespace"] == "memory-home"
    await agent.close()


@pytest.mark.parametrize(
    "extra",
    [
        {"org": "other"},
        {"namespace": "other"},
        {"op": "memory.set"},
        {"token_budget": 9999},
        {"lesson_namespaces": ["private"]},
    ],
)
async def test_code_lookup_rejects_model_scope_and_operation_injection_before_network(extra):
    agent, calls = harness({})
    with pytest.raises(LoomError, match="unexpected"):
        await agent.tools(code_namespace="code-repo").execute(
            "loom_code_lookup", {"kind": "symbol", "target": "pkg.fn", **extra}
        )
    assert calls == []
    await agent.close()


@pytest.mark.parametrize(
    "args",
    [
        {"kind": "callers", "target": "who calls this function"},
        {"kind": "symbol", "target": "where is this function"},
        {"kind": "impact", "target": "what might break"},
        {"kind": "impact", "target": "pkg.fn", "depth": 3},
        {"kind": "symbol", "target": "pkg.fn", "depth": 2},
        {"kind": "callers", "target": "pkg.fn", "depth": 4},
    ],
)
async def test_code_lookup_rejects_invalid_reference_or_depth_before_network(args):
    agent, calls = harness({})
    with pytest.raises(LoomError):
        await agent.tools(code_namespace="code-repo").execute("loom_code_lookup", args)
    assert calls == []
    await agent.close()


async def test_code_result_budget_preserves_whole_evidence_and_discloses_client_elision():
    unit = {
        "path": "src/code.py",
        "start_line": 5,
        "end_line": 90,
        "body": "def work():\n" + "    pass\n" * 300,
        "elided": False,
        "tier": "treesitter",
    }
    data = {
        "definitions": [unit],
        "ambiguous": False,
        "as_of": {"git_head": "abc123"},
        "epistemic": "lower_bound",
        "causes": ["treesitter_only_files"],
    }
    agent, calls = harness(data)
    tools = agent.tools(code_namespace="code-repo", max_result_chars=900)
    text = await tools.execute("loom_code_lookup", {"kind": "symbol", "target": "pkg.fn"})
    result = json.loads(text)
    assert len(text) <= 900
    assert result["data"]["definitions"][0] == {**unit, "body": "", "elided": True}
    assert result["data"]["causes"] == data["causes"]
    assert result["data"]["as_of"] == data["as_of"]
    assert result["request_id"] == "code-result-123"
    assert result["client_truncation"]["omitted_bodies"] == 1
    assert result["client_truncation"]["insufficient"] is True
    full = json.loads(
        await agent.tools(code_namespace="code-repo", max_result_chars=12000).execute(
            "loom_code_lookup", {"kind": "symbol", "target": "pkg.fn"}
        )
    )
    assert full["data"] == data and "client_truncation" not in full
    assert len(calls) == 2
    await agent.close()


async def test_code_result_budget_drops_whole_rows_or_explicitly_refuses_metadata():
    edge = {
        "path": "src/code.py",
        "line": 9,
        "tier": "treesitter",
        "confidence": 0.8,
        "from_symbol": "p" * 180,
    }
    data = {
        "edges": [edge] * 20,
        "counts_floor": True,
        "epistemic": "lower_bound",
        "causes": ["truncated"],
        "truncated": True,
    }
    agent, _ = harness(data)
    tools = agent.tools(code_namespace="code-repo", max_result_chars=900)
    text = await tools.execute("loom_code_lookup", {"kind": "callers", "target": "pkg.fn"})
    result = json.loads(text)
    assert len(text) <= 900
    assert result["data"]["counts_floor"] is True
    assert all(row == edge for row in result["data"]["edges"])
    assert len(result["data"]["edges"]) + result["client_truncation"]["omitted_rows"]["edges"] == 20
    await agent.close()
    agent, _ = harness({"note": "long uncertainty " * 1000})
    text = await agent.tools(code_namespace="code-repo", max_result_chars=256).execute(
        "loom_code_lookup", {"kind": "symbol", "target": "pkg.fn"}
    )
    result = json.loads(text)
    assert len(text) <= 256 and result["client_truncation"]["insufficient"] is True
    assert result["client_truncation"]["metadata_omitted"] is True
    assert "data" not in result
    await agent.close()


def test_code_budget_keeps_the_transport_reply_intact_for_reuse():
    results = [
        {"path": "a.py", "body": "α", "elided": False},
        {"path": "b.py", "body": "😀" * 400},
    ]
    data = {
        "results": results,
        "has_more": True,
        "next_cursor": "p" * 99,
        "retrieval_work": {"stage_ms_vector": 16, "vector_leg_failed": 1},
    }
    reply = {"op": "code.search", "data": data}
    wire = json.dumps(reply, ensure_ascii=False, separators=(",", ":"))
    cut = json.loads(fit_code_result(reply, 640))
    assert cut["data"] == {**data, "results": [results[0], dict(results[1], body="", elided=True)]}
    assert cut["client_truncation"]["omitted_bodies"] == 1
    narrow = json.loads(fit_code_result(reply, 360))
    assert narrow["client_truncation"]["omitted_rows"]["results"] > 0
    assert (
        fit_code_result(reply, 8000)
        == wire
        == json.dumps(reply, ensure_ascii=False, separators=(",", ":"))
    )


def _file_preview(**changes):
    return {
        "results": [
            {
                "path": "src/" + file,
                "symbol": name,
                "kind": "function",
                "via": "both",
                "start_line": 2,
                "end_line": 5,
                "body": "2\tdef " + name + "():\n",
                "granularity": "preview",
                "elided": False,
                "next": "code.read expected_commit=" + "a" * 40,
            }
            for file, name in (("messages.py", "put"), ("cli.py", "main"), ("store.py", "put"))
        ],
        "as_of": {"status": "fresh", "commit": "a" * 40},
        "retrieval_risk": "low",
        "trace_run_id": "preview",
        "note": 'Preview omits results. Use bodies="auto" to page the ranking.',
        **changes,
    }


@pytest.mark.parametrize(
    ("target", "query", "indexes"),
    [
        ("Which file implements message dispatch?", "Which file implements message dispatch?", [0]),
        ("What source files define `put`?", "put", [0, 2]),
    ],
)
async def test_file_question_keeps_all_preview_rows_in_one_scoped_request(target, query, indexes):
    data = _file_preview()
    agent, calls = harness(data)
    tools = agent.tools(code_namespace="code-repo", user_id="u", session_id="s")
    reply = json.loads(
        await tools.execute("loom_code_lookup", {"kind": "search", "target": target})
    )
    assert reply == {
        "op": "code.search",
        "request_id": "code-result-123",
        "scope": {"org": "acme", "namespace": "code-repo"},
        "data": data,
        "candidate_result_indexes": indexes,
    }
    (call,) = calls
    path, sent = call
    assert path == "/v1/code.search"
    assert (
        sent.items()
        >= {
            "org": "acme",
            "namespace": "code-repo",
            "user_id": "u",
            "session_id": "s",
            "query": query,
            "top_k": 8,
            "bodies": "preview",
            "include_lessons": False,
            "annotate": False,
            "llm_legs": "none",
            "rerank": "none",
        }.items()
    )
    await agent.close()


@pytest.mark.parametrize(
    "target",
    [
        "What does message dispatch do?",
        "Which files implement message dispatch and why?",
        "Which files implement message dispatch including callers?",
        "Which files implement message dispatch plus its documentation?",
        "Which files implement asynchronous message dispatch?",
        "Which file defines put? Explain the body.",
        "Which file defines put. Explain the body",
        "Which tests define put?",
        "Which file defines put in this diff?",
        "Which files implement message dispatch, including tests?",
        "Which files use put?",
    ],
)
async def test_other_questions_keep_the_ordinary_search_and_result(target):
    data = _file_preview()
    agent, calls = harness(data)
    text = await agent.tools(code_namespace="code-repo").execute(
        "loom_code_lookup", {"kind": "search", "target": target}
    )
    ((_, sent),) = calls
    assert sent["query"] == target and sent["top_k"] == 3 and "bodies" not in sent
    assert json.loads(text)["data"] == data
    assert "candidate_result_indexes" not in text
    await agent.close()


@pytest.mark.parametrize(
    "change",
    [
        {"retrieval_risk": "high"},
        {"partial": True},
        {"degraded": {"code_index": "partial"}},
        {
            "note": 'Preview omits results. Use bodies="auto" to page the ranking. Vector indexing is incomplete.'
        },
        {"abstain": True},
        {"as_of": {"status": "stale", "commit": "a" * 40}},
        {"coverage": {"complete": False}},
    ],
)
async def test_uncertain_file_preview_keeps_warnings_without_suggestions(change):
    data = _file_preview(**change)
    agent, calls = harness(data)
    text = await agent.tools(code_namespace="code-repo").execute(
        "loom_code_lookup", {"kind": "search", "target": "Which files define put?"}
    )
    assert len(calls) == 1 and calls[0][1]["bodies"] == "preview"
    assert json.loads(text)["data"] == data
    assert "candidate_result_indexes" not in text
    await agent.close()


async def test_file_preview_requires_an_explicit_code_namespace():
    agent, calls = harness({})
    target = "Which file defines Reader?"
    await agent.tools(code_namespace="-").execute(
        "loom_code_lookup", {"kind": "search", "target": target}
    )
    ((_, sent),) = calls
    assert sent["query"] == target and "bodies" not in sent
    await agent.close()


async def test_file_candidates_never_displace_evidence_or_outlive_it():
    data = _file_preview()
    data["results"][1]["body"] = "2\t# 😀\n"
    agent, calls = harness(data)
    plain = fit_code_result(
        {
            "op": "code.search",
            "request_id": "code-result-123",
            "scope": {"org": "acme", "namespace": "code-repo"},
            "data": data,
        },
        8000,
    )
    units = len(plain.encode("utf-16-le")) // 2
    args = {"kind": "search", "target": "Which files define put?"}
    for limit in (units, units - 1, 256):
        tools = agent.tools(code_namespace="code-repo", max_result_chars=limit)
        text = await tools.execute("loom_code_lookup", args)
        assert "candidate_result_indexes" not in text
        if limit == units:
            assert text == plain
        else:
            assert json.loads(text)["client_truncation"]["insufficient"] is True
    assert len(calls) == 3
    await agent.close()


def _tool_preview(data, query):
    wire = {"data": data, "scope": {"namespace": "code-repo"}}
    return json.loads(fit_code_result(wire, 8000, preview_query=query))


def test_file_preview_shows_a_verified_module_function_before_a_method():
    data = _file_preview()
    method, other, function = data["results"]
    method.update(symbol="pkg.msg::Message::put", body="2\t    def put(self):\n")
    function.update(symbol="pkg.store::put", body="2\tasync def put(value):\n")
    reply = _tool_preview(data, "put")
    assert reply["data"] == {**data, "results": [function, method, other]}
    assert reply["candidate_result_indexes"] == [0, 1]
    assert data["results"] == [method, other, function]


@pytest.mark.parametrize(
    "change",
    [
        {"partial": True},
        {"retrieval_risk": "high"},
        {"note": "Incomplete evidence"},
        {"degraded": {"code_index": "partial"}},
        {"as_of": {"status": "stale", "commit": "a" * 40}},
    ],
)
def test_file_preview_keeps_uncertain_declarations_in_server_order(change):
    data = _file_preview(**change)
    data["results"][0]["body"] = "2\t    def put(self):\n"
    assert _tool_preview(data, "put")["data"] == data


def test_file_preview_requires_a_single_matching_declaration_on_the_same_commit():
    data = _file_preview()
    a, _, b = data["results"]
    assert _tool_preview(data, "put")["data"] == data
    a["body"] = "2\t    def put(self):\n"
    for body in ("2\tdef put_more():\n", "2\t# def put():\n", "2\t def put():\n"):
        b["body"] = body
        assert _tool_preview(data, "put")["data"] == data
    b.update(body="2\tdef put():\n", next="code.read expected_commit=" + "c" * 40)
    assert _tool_preview(data, "put")["data"] == data


def test_anonymous_file_preview_prefers_one_corroborated_location():
    data = _file_preview()
    a, b, c = data["results"]
    for row in data["results"]:
        row.update(kind="other", symbol="", body="2\t\n", via="vector")
    c.update(via="both")
    reply = _tool_preview(data, "Reader")
    assert reply["data"]["results"] == [c, a, b]
    assert "candidate_result_indexes" not in reply
    b["via"] = "both"
    assert _tool_preview(data, "Reader")["data"] == data
    b["via"] = "vector"
    a["symbol"] = "pkg::Reader"
    assert _tool_preview(data, "Reader")["data"] == data


@pytest.mark.parametrize("kind", ["class", "class_skeleton"])
def test_file_preview_matches_a_module_class_before_a_property_or_subclass(kind):
    data = _file_preview()
    prop, child, cls = data["results"]
    prop.update(symbol="pkg.store::Store::reader", body="2\t    @property\n")
    child.update(kind=kind, symbol="pkg::FileReader", body="2\tclass FileReader(Reader):\n")
    cls.update(kind=kind, symbol="pkg::Reader", body="2\tclass Reader:\n")
    assert _tool_preview(data, "Reader")["data"]["results"] == [cls, prop, child]
    assert _tool_preview(data, "reader")["data"] == data
    cls.update(body="2\tclass ReaderMixin:\n")
    assert _tool_preview(data, "Reader")["data"] == data


def test_anonymous_preview_with_source_keeps_its_rank():
    data = _file_preview()
    a, b, c = data["results"]
    for row in data["results"]:
        row.update(kind="other", symbol="", body="2\t\n", via="vector")
    a["body"] = "2\t\n3\tclass Reader:\n"
    c["via"] = "both"
    assert _tool_preview(data, "Reader")["data"]["results"] == [a, b, c]


def test_module_declaration_suppresses_a_conflicting_filename_hint():
    data = _file_preview()
    prop, other, cls = data["results"]
    prop.update(path="src/reader.py", symbol="pkg::Store::reader", body="2\t    @property\n")
    cls.update(kind="class", symbol="pkg::Reader", body="2\tclass Reader:\n")
    reply = _tool_preview(data, "Reader")
    assert reply["data"]["results"] == [cls, prop, other]
    assert "candidate_result_indexes" not in reply


async def test_files_requests_declarations_only_when_enabled():
    agent, calls = harness({"files": [{"path": "file.py", "declarations": []}]})
    try:
        await agent.code.files(glob="**")
        reply = await agent.code.files(glob="**", include_declarations=True)
        await agent.code.files(glob="**", include_declarations=True, include_links=True)
        assert "include_declarations" not in calls[0][1]
        assert "include_links" not in calls[0][1]
        assert calls[2] == ("/v1/code.files", {**calls[1][1], "include_links": True})
        assert calls[1] == ("/v1/code.files", {**calls[0][1], "include_declarations": True})
        assert reply["files"][0]["declarations"] == []
    finally:
        await agent.close()
