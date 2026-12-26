"""The MCP shape of a code.* result keeps what an agent acts
on (path, line, symbol, signature, body, next, every correctness signal)
and drops the bookkeeping of how it was found."""

from __future__ import annotations

import json
from typing import Any

import pytest

import server.transport.lean_results as lr
from server.code.api.models_read import CodeReadInput
from server.code.app.read import _request_ranges
from server.code.domain.scope import reset_code_scope, set_code_scope
from server.memory.domain import prompt_fence
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import mcp_tools
from server.transport.code_lean import lean_code

_READ = "For the full source, call loom_code_read"
_READ_CUT = (
    "The excerpts leave out signature or docstring lines of the definitions they sit in. "
    "Read a definition in full before editing it: call loom_code_read"
)


def test_symbol_drops_only_descriptions_repeated_in_the_returned_body() -> None:
    body = 'def f():\n    """Compute the total."""\n    return 1\n'
    out = lean_code(
        "code.symbol",
        {
            "definitions": [
                {"symbol": "f", "body": body, "description": "Compute the total."},
                {"symbol": "g", "body": body, "description": "Additional context."},
                {"symbol": "h", "description": "Compute the total."},
            ]
        },
    )
    f, g, h = out["definitions"]
    assert f["body"] == body and "description" not in f
    assert g["description"] == "Additional context."
    assert h["description"] == "Compute the total."


def test_scip_symbol_drops_rendered_description_already_in_source() -> None:
    body = '''class Group(Base):
    """Extend :class:`Base`.

    :param load_defaults: Load the high priority
        options on startup.
    """
'''
    rendered = (
        "```python\nclass Group(Base):\n```\nExtend `Base`.\n\n"
        r":param load\_defaults: Load the high priority"
        "  \n&nbsp;&nbsp;&nbsp;&nbsp;options on startup."
    )
    source = {"symbol": "Group", "tier": "scip", "body": body, "description": rendered}
    out = lean_code(
        "code.symbol",
        {
            "definitions": [
                source,
                {**source, "description": rendered + " Bypass startup on empty input."},
                {**source, "description": rendered.replace("class Group", "class Other")},
                {**source, "elided": True},
            ]
        },
    )
    repeated, extra, other, elided = out["definitions"]
    assert repeated["body"] == body and "description" not in repeated
    assert extra["description"] == rendered + " Bypass startup on empty input."
    assert other["description"] == rendered.replace("class Group", "class Other")
    assert elided["description"] == rendered


def test_scip_edit_context_drops_only_repeated_wrapped_function_documentation() -> None:
    body = '''    def register(self, app: "Flask", name: str = "a  b") -> None:
        """Register with :meth:`Flask.register_blueprint`.

        Example:

            register(app, "a  b")
        """
        pass
'''
    rendered = (
        '```python\ndef register(\n  self,\n  app: Flask,\n  name: str = "a  b"\n) -> None:\n```\n'
        "Register with :meth:`Flask.register_blueprint`.\n\n        Example:\n\n"
        '            register(app, "a  b")'
    )
    distinct = [
        rendered.replace("def register", "@setupmethod\ndef register"),
        rendered.replace("app: Flask", "app: Other"),
        rendered.replace('= "a  b"', '= "a b"'),
        rendered.replace('app, "a  b"', 'app, "a b"'),
        rendered.replace("            register(app", "        register(app"),
        rendered.replace("  self,", "  self,  # Flag for setup"),
        rendered.replace("-> None:\n```", "-> None:\n    side_effect()\n```"),
        rendered + "\nExtra documentation.",
    ]
    source = {"symbol": "register", "tier": "scip", "body": body, "description": rendered}
    large_source = {**source, "body": body + "        pass\n" * 2048}
    out = lean_code(
        "code.edit_context",
        {
            "definitions": [
                source,
                *[{**source, "description": item} for item in distinct],
                large_source,
            ]
        },
    )
    repeated, *kept, large = out["definitions"]
    assert repeated["body"] == body
    assert "description" not in repeated
    assert [definition["description"] for definition in kept] == distinct
    assert large["body"] == large_source["body"] and large["description"] == rendered


def test_scip_symbol_keeps_distinct_code_literals_in_docs() -> None:
    descriptions = (
        ('Send marker `"a  b"`.', 'Send marker `"a b"`.'),
        ('Send marker `"a\\tb"`.', 'Send marker `"a b"`.'),
        ('Send marker ``"a  b`x"``.', 'Send marker ``"a b`x"``.'),
        ('Example:\n\n        print("a  b")', 'Example:\n\n    print("a b")'),
    )
    for doc, different_doc in descriptions:
        body = f'def send():\n    """{doc}"""\n    pass\n'
        rendered = f"```python\ndef send():\n```\n{different_doc}"
        row = {"symbol": "send", "tier": "scip", "body": body, "description": rendered}
        out = lean_code("code.symbol", {"definitions": [row]})
        assert out["definitions"][0]["description"] == rendered


def test_scip_symbol_keeps_short_or_nested_descriptions() -> None:
    body = 'def send():\n    """Returns success=False after persisting."""\n    def resolve():\n        pass\n'
    excerpt = "```python\ndef send():\n```\nReturns success"
    nested = "```python\ndef resolve():\n```\nReturns success=False after persisting."
    row = {"symbol": "send", "tier": "scip", "body": body}
    for description in (excerpt, nested):
        out = lean_code("code.symbol", {"definitions": [{**row, "description": description}]})
        assert out["definitions"][0]["description"] == description


FRESH = {
    "branch": "main",
    "commit": "c15ee82f1020ed8261a2add694a46519457e2d2a",
    "indexed_at": "2026-09-24T23:19:56",
    "lag_commits": 0,
    "stale": False,
    "status": "fresh",
}


def _edge(frm: str, line: int, **kw: Any) -> dict[str, Any]:
    return {
        "edge_kind": "calls",
        "from_symbol": frm,
        "to_symbol": "m::seed",
        "from_symbol_id": f"{line:032x}",
        "to_symbol_id": "f" * 32,
        "path": f"{frm}.py",
        "line": line,
        "tier": "scip",
        "confidence": 1.0,
        **kw,
    }


def test_callers_name_the_seed_once_and_keep_what_locates_a_call_site() -> None:
    out = lean_code(
        "code.callers",
        {
            "edges": [
                _edge("a", 1),
                _edge("b", 2, via="registration"),
                _edge("c", 3, tier="treesitter", confidence=0.6),
            ],
            "seed_symbols": ["m::seed"],
            "epistemic": "lower_bound",
            "causes": ["dynamic_dispatch"],
            "unresolved_calls": 0,
            "ambiguous_calls": 2,
            "counts_floor": True,
            "candidate_sites": {"epistemic": "lower_bound", "total": 0, "groups": []},
            "by_hop_counts": {"1": 3},
            "truncated": False,
            "trace_run_id": "t1",
        },
    )
    assert out["seed"] == "m::seed" and "seed_symbols" not in out
    assert all(
        "to_symbol" not in e and "to_symbol_id" not in e and "from_symbol_id" not in e
        for e in out["edges"]
    )
    assert [e["path"] for e in out["edges"]] == ["a.py", "b.py", "c.py"]  # the plugin reads these
    assert out["edges"][1]["via"] == "registration"  # a real edge kind stays
    assert out["edges"][2]["confidence"] == 0.6 and out["edges"][2]["tier"] == "treesitter"
    assert out["defaults"]["tier"] == "scip" and "tier" not in out["edges"][0]
    # correctness signals survive; zero / false defaults do not
    assert out["epistemic"] == "lower_bound" and out["causes"] == ["dynamic_dispatch"]
    assert out["ambiguous_calls"] == 2 and out["counts_floor"] is True
    assert "unresolved_calls" not in out and "candidate_sites" not in out
    assert "by_hop_counts" not in out and out["trace_run_id"] == "t1"


def test_callers_keep_ids_when_a_caller_name_is_ambiguous_and_hop_totals_when_truncated() -> None:
    out = lean_code(
        "code.callers",
        {
            "edges": [_edge("dup", 1), _edge("dup", 2), _edge("x", 3)],
            "truncated": True,
            "by_hop_counts": {"1": 40},
            "candidate_sites": {"total": 4, "groups": [{"scope": "s"}]},
        },
    )
    ids = [e.get("from_symbol_id") for e in out["edges"]]
    assert ids[0] and ids[1] and ids[2] is None
    assert out["by_hop_counts"] == {"1": 40} and out["candidate_sites"]["total"] == 4


def test_outline_says_the_module_once_and_rewrites_anonymous_namespaces() -> None:
    path = "src/X.cpp"
    out = lean_code(
        "code.outline",
        {
            "path": path,
            "indexed": True,
            "as_of": FRESH,
            "entries": [
                {
                    "kind": "class",
                    "qualified_name": "DB::X",
                    "start_line": 1,
                    "end_line": 9,
                    "tier": "scip",
                },
                {
                    "kind": "function",
                    "qualified_name": "DB::X::add",
                    "signature": "(int)",
                    "start_line": 2,
                    "end_line": 3,
                    "tier": "scip",
                },
                {
                    "kind": "function",
                    "qualified_name": f"DB::$anonymous_namespace_{path}::helper",
                    "start_line": 5,
                    "end_line": 6,
                    "tier": "treesitter",
                },
                {
                    "kind": "function",
                    "qualified_name": "DB::X::remove",
                    "start_line": 7,
                    "end_line": 8,
                    "tier": "scip",
                },
            ],
        },
    )
    assert out["module"] == "DB"
    names = [e["name"] for e in out["entries"]]
    assert names == ["X", "X::add", "(anonymous namespace)::helper", "X::remove"]
    assert out["entries"][1]["signature"] == "(int)" and out["entries"][1]["start_line"] == 2
    assert out["defaults"] == {"tier": "scip", "kind": "function"}
    assert out["entries"][0]["kind"] == "class" and out["entries"][2]["tier"] == "treesitter"
    assert "indexed" not in out
    assert out["as_of"] == {"branch": "main", "status": "fresh", "commit": "c15ee82f1"}


def test_an_unindexed_outline_still_says_so() -> None:
    out = lean_code("code.outline", {"path": "a.py", "indexed": False, "entries": []})
    assert out["indexed"] is False


def test_a_stale_index_keeps_every_staleness_field() -> None:
    stale = {
        **FRESH,
        "stale": True,
        "status": "stale",
        "lag_commits": 23,
        "stale_reason": "mirror_not_fetched",
        "fetched_at": "2026-09-24T13:17:00",
    }
    out = lean_code("code.grep", {"matches": [], "as_of": stale})
    assert out["as_of"]["stale"] is True and out["as_of"]["lag_commits"] == 23
    assert out["as_of"]["stale_reason"] == "mirror_not_fetched" and out["as_of"]["fetched_at"]


@pytest.mark.parametrize(
    ("args", "warning"),
    [
        ({}, {"memo_stale": True, "memo_commit": "a" * 40, "memo_age_s": 30}),
        ({"cursor": "page"}, {"page_stale": True, "page_commit": "b" * 40}),
        ({"cursor": "page", "bodies": "auto"}, {"page_fallback": "pool_not_found"}),
        ({"bodies": "preview"}, {"failing_tiers": [{"tier": "scip", "lag_commits": 5}]}),
        ({"bodies": "paths"}, {"failing_tiers": [{"tier": "scip", "lag_commits": 5}]}),
    ],
)
def test_a_fresh_head_keeps_warnings_about_the_search_results(
    args: dict[str, Any], warning: dict[str, Any]
) -> None:
    source = {"results": [{"path": "a.py"}], "as_of": {**FRESH, **warning}, "trace_run_id": "run"}
    out = lr.mcp_op_result("code.search", source, args, None)
    assert out["as_of"]["commit"] == FRESH["commit"][:9]
    for key, value in warning.items():
        assert out["as_of"][key] == value
    assert out["trace_run_id"] == "run" and out["results"][0]["path"] == "a.py"


def test_a_current_memo_still_names_only_the_commit() -> None:
    current = {**FRESH, "memo_stale": False, "memo_commit": FRESH["commit"], "memo_age_s": 30}
    out = lr.mcp_op_result("code.search", {"results": [], "as_of": current}, {}, None)
    assert out["as_of"] == {"commit": FRESH["commit"][:9]}


def test_a_stale_grep_page_can_have_no_page_commit() -> None:
    source = {"matches": [], "as_of": {**FRESH, "page_stale": True}}
    out = lr.mcp_op_result("code.grep", source, {"cursor": "page"}, None)
    assert out["as_of"]["page_stale"] is True


def test_search_hits_drop_ranking_internals_and_keep_the_answer() -> None:
    out = lean_code(
        "code.search",
        {
            "results": [
                {
                    "unit_id": "u",
                    "path": "p.py",
                    "start_line": 1,
                    "end_line": 4,
                    "kind": "function",
                    "body": "def f(): ...",
                    "score": 0.04,
                    "lexical_rank": 3,
                    "vector_rank": 1,
                    "via": "both",
                    "elided": False,
                    "next": "code.symbol name=f",
                }
            ],
            "abstain": False,
            "retrieval_risk": "high",
            "next_cursor": "c",
            "has_more": True,
            "route": "hybrid",
            "tokens_returned": 12,
            "as_of": FRESH,
            "trace_run_id": "t",
        },
        {"bodies": "auto"},
    )
    hit = out["results"][0]
    assert set(hit) == {"path", "start_line", "end_line", "kind", "body", "next"}
    assert out["retrieval_risk"] == "high" and out["next_cursor"] == "c" and out["has_more"] is True
    assert "route" not in out and "tokens_returned" not in out and out["trace_run_id"] == "t"


def test_grep_scope_drops_its_own_path_and_enclosing_drops_the_repeated_name() -> None:
    g = lean_code(
        "code.grep",
        {
            "matches": [
                {
                    "path": "server/a/b.py",
                    "line": 3,
                    "text": "x",
                    "scope": "server.a.b::Cls::fn",
                    "scope_start_line": 1,
                    "scope_end_line": 9,
                }
            ]
        },
    )
    assert g["matches"][0]["scope"] == "Cls::fn" and g["matches"][0]["scope_start_line"] == 1
    e = lean_code(
        "code.enclosing",
        {
            "results": [
                {
                    "path": "a.py",
                    "line": 3,
                    "symbol": "fn",
                    "symbol_id": "i" * 32,
                    "qualified_name": "a::fn",
                    "start_line": 1,
                    "end_line": 5,
                },
                {"path": "doc.md", "line": 11, "start_line": 0, "end_line": 0},
            ],
            "resolved": 1,
            "took_ms": 80,
            "bodies_returned": 0,
        },
    )
    assert e["results"][0] == {
        "path": "a.py",
        "line": 3,
        "qualified_name": "a::fn",
        "start_line": 1,
        "end_line": 5,
    }
    assert e["results"][1] == {"path": "doc.md", "line": 11}
    assert e["resolved"] == 1 and "took_ms" not in e


def test_edit_context_shares_identical_test_source_and_preserves_evidence() -> None:
    context = {
        "commit": "a" * 40,
        "start_line": 1,
        "end_line": 1,
        "text": "test source " * 32,
    }
    verified = {
        "path": "tests/test_use.py",
        "line": 1,
        "caller": "test_use",
        "context": context,
        "tier": "scip",
    }
    duplicate = {**verified, "evidence": "indirect_call"}
    earlier = {**verified, "context": {**context, "commit": "b" * 40}}
    short = {**verified, "context": {**context, "text": "ok"}}
    payload = {
        "definitions": [
            {"symbol": "entry", "path": "src/entry.py", "examples": [verified, short]},
            {"symbol": "impl", "path": "src/impl.py", "examples": [duplicate, earlier, short]},
        ],
        "edit_targets": [{"name": "entry"}, {"name": "impl"}],
    }

    result = lr.mcp_op_result("code.edit_context", payload, {}, None)
    original, repeated = result["definitions"]
    first, previous, small = repeated["examples"]
    assert next(iter(result)) == "test_sources"
    assert result["test_sources"] == [
        {
            "excerpts": [
                {
                    "path": "tests/test_use.py",
                    "callers": ["test_use"],
                    "definitions": [
                        {"symbol": "entry", "path": "src/entry.py"},
                        {"symbol": "impl", "path": "src/impl.py"},
                    ],
                    "text": context["text"],
                }
            ]
        }
    ]
    assert first["evidence"] == "indirect_call"
    assert first["context"] == {
        "commit": context["commit"],
        "start_line": 1,
        "end_line": 1,
        "text_ref": "#/test_sources/0/excerpts/0/text",
    }
    assert original["examples"][0] == {**verified, "context": first["context"]}
    assert previous == earlier and small == short
    assert payload["definitions"][1]["examples"][0] == duplicate
    assert (
        "text_ref"
        not in lr.mcp_op_result("code.symbol", payload, {}, None)["definitions"][1]["examples"][0][
            "context"
        ]
    )


def test_edit_context_keeps_source_when_shared_row_would_exceed_an_original_row() -> None:
    context = {"commit": "a" * 40, "start_line": 1, "end_line": 1}
    short = {"path": "tests/test_short.py", "context": {**context, "text": "alpha " * 45}}
    long = {"path": "tests/test_long.py", "context": {**context, "text": "feature " * 100}}
    payload = {
        "definitions": [
            {"symbol": "first", "examples": [short, long]},
            {"symbol": "second", "examples": [short]},
            {"symbol": "third", "examples": [long]},
        ],
        "edit_targets": [{"name": name} for name in ("first", "second", "third")],
    }

    result = lr.mcp_op_result("code.edit_context", payload, {}, None)
    assert "test_sources" not in result
    assert result["definitions"][1]["examples"] == [short]


@pytest.mark.parametrize(("repeats", "shared"), [(6, False), (48, True)])
def test_edit_context_shares_non_ascii_source_only_when_the_text_block_shrinks(
    repeats: int, shared: bool
) -> None:
    # The text block writes these characters as themselves: escaped, two copies of the
    # short source would outweigh one shared row, which written as itself is longer.
    context = {
        "commit": "a" * 40,
        "start_line": 1,
        "end_line": 1,
        "text": "配送の遅延を確認する" * repeats,
    }
    example = {"path": "tests/test_use.py", "line": 1, "caller": "test_use", "context": context}
    payload = {
        "definitions": [
            {"symbol": "entry", "path": "src/entry.py", "examples": [example]},
            {"symbol": "impl", "path": "src/impl.py", "examples": [example]},
        ],
        "edit_targets": [{"name": "entry"}, {"name": "impl"}],
    }

    result = lr.mcp_op_result("code.edit_context", payload, {}, None)
    unshared = lr.mcp_op_result("code.symbol", payload, {}, None)

    assert ("test_sources" in result) is shared
    text, unshared_text = lr.tool_text(None, result), lr.tool_text(None, unshared)
    assert len(text) < len(unshared_text) if shared else text == unshared_text


def test_grep_excerpts_offer_a_batch_for_unread_declarations(monkeypatch) -> None:
    long = {
        "path": "src/a.py",
        "line": 5,
        "text": "def first(value):",
        "scope": "first",
        "scope_start_line": 5,
        "scope_end_line": 16,
    }
    short = {
        "path": "src/b.py",
        "line": 2,
        "scope": "quick",
        "scope_start_line": 2,
        "scope_end_line": 3,
    }
    long_path = "src/" + "a" * 1016 + ".py"
    unusual = ["src/plugins v2/routes.py", "scripts/bootstrap", "src/sub:routes.py", long_path]
    more = [{**long, "path": path} for path in (*unusual, "examples/demo.IPYNB", "a" * 1025)]
    async_def = {**long, "path": "src/support.py", "text": "async def first(value):"}
    payload = {
        "matches": [long, {**long, "line": 7}, long, short, async_def, *more],
        "contexts": [
            {"path": "src/a.py", "start_line": 4, "end_line": 8, "text": "partial"},
            {"path": "src/b.py", "start_line": 1, "end_line": 4, "text": "complete"},
        ],
    }
    options = {
        "org": "secondary",
        "namespace": "repo",
        "include_lessons": False,
        "lesson_namespaces": ["history"],
    }
    arguments = {"include_body": False, **options}
    edit_payload = {
        **payload,
        "matches": [hit for hit in payload["matches"] if hit["path"] not in unusual],
    }
    result = lr.mcp_op_result("code.grep", edit_payload, arguments, None, toolset="coding")
    edit_step = result.pop("edit_context_next")
    assert edit_step == {
        "tool": "loom_code_edit_context",
        "arguments": {"names": ["src/a.py:5", "src/support.py:5"], **options},
    }
    suggestion = result.pop("next")
    label, _, params = suggestion.partition(" with ")
    assert label == _READ_CUT  # no excerpt shows src/support.py
    assert json.loads(params) == {
        "ranges": ["src/a.py:5-16", "src/support.py:5-16"],
        **options,
    }
    with_read = lr.mcp_op_result("code.grep", payload, arguments, None, toolset="coding")
    assert "edit_context_next" not in with_read
    label, _, params = with_read.pop("next").partition(" with ")
    assert label == _READ_CUT
    arguments_from_hint = json.loads(params)
    assert arguments_from_hint == {
        "ranges": [
            "src/a.py:5-16",
            "src/support.py:5-16",
            "src/plugins v2/routes.py:5-16",
            "scripts/bootstrap:5-16",
            "src/sub:routes.py:5-16",
            {"path": long_path, "start_line": 5, "end_line": 16},
        ],
        **options,
    }
    assert _request_ranges(CodeReadInput.model_validate(arguments_from_hint)) == [
        (path, 5, 16) for path in ("src/a.py", "src/support.py", *unusual)
    ]
    assert with_read == lr.mcp_op_result("code.grep", payload, arguments, None, toolset="all")
    assert result == lr.mcp_op_result("code.grep", edit_payload, {"include_body": True}, None)
    assert "next" not in lr.mcp_op_result(
        "code.grep", {**payload, "contexts": []}, arguments, None, toolset="coding"
    )
    assert "next" not in lr.mcp_op_result("code.grep", payload, arguments, None, toolset="core")
    monkeypatch.setattr(settings, "mcp_toolset", "coding")
    for toolset in (None, "Coding", "coding+tracker"):
        assert lr.mcp_op_result("code.grep", edit_payload, arguments, None, toolset=toolset) == {
            **result,
            "edit_context_next": edit_step,
            "next": suggestion,
        }
    # a bound connection gets the same reply, and the listing of code tools alone
    # carries both tools the reply names
    scope = set_code_scope("acme/code-repo")
    try:
        bound = lr.mcp_op_result("code.grep", edit_payload, arguments, None, toolset="coding")
        assert bound == {**result, "edit_context_next": edit_step, "next": suggestion}
        assert {"loom_code_read", edit_step["tool"]} <= mcp_tools.listed_tool_names(
            "coding", "compact"
        )
    finally:
        reset_code_scope(scope)


def test_grep_keeps_exact_ranges_for_decorators_and_batches_that_exceed_named_lookup() -> None:
    declaration = {
        "path": "src/a.py",
        "line": 1,
        "text": "def worker():",
        "scope": "worker",
        "scope_start_line": 1,
        "scope_end_line": 12,
    }
    for matches in (
        [{**declaration, "text": "@marker"}],
        [{**declaration, "line": 2, "text": "@marker", "scope": "src.a::worker"}],
        [{**declaration, "path": f"src/module{index}.py"} for index in range(9)],
    ):
        payload = {
            "matches": matches,
            "contexts": [{"path": "src/a.py", "start_line": 1, "end_line": 2, "text": "partial"}],
        }
        result = lr.mcp_op_result(
            "code.grep", payload, {"include_body": False}, None, toolset="coding"
        )
        assert "edit_context_next" not in result
        label, _, params = result["next"].partition(" with ")
        # the one excerpt shows the first line of src/a.py and of no other module
        assert label == (_READ if len(matches) == 1 else _READ_CUT)
        assert json.loads(params) == {"ranges": [f"{hit['path']}:1-12" for hit in matches]}


def test_grep_next_step_says_when_excerpts_omit_a_definitions_contract() -> None:
    hit = {
        "path": "src/flask/blueprints.py",
        "line": 236,
        "scope": "src.flask.blueprints::Blueprint::record_once",
        "scope_start_line": 228,
        "scope_end_line": 239,
    }
    arguments = {"include_body": False, "context_lines": 3}

    def lead(contexts: list[dict[str, object]]) -> str:
        windows = [{"path": hit["path"], "text": "source\n", **window} for window in contexts]
        payload = {"matches": [hit], "contexts": windows}
        result = lr.mcp_op_result("code.grep", payload, arguments, None, toolset="coding")
        label, _, params = result["next"].partition(" with ")
        assert json.loads(params) == {"ranges": ["src/flask/blueprints.py:228-239"]}
        return label

    # centred on the hit: the signature and the once-only docstring are not shown
    assert lead([{"start_line": 233, "end_line": 239}]) == _READ_CUT
    # the header is in the excerpt
    assert lead([{"start_line": 228, "end_line": 233}, {"start_line": 235, "end_line": 239}]) == (
        _READ
    )
    # the header is there, with docstring lines left out
    cut = {"start_line": 228, "end_line": 230, "docstring_elided": {"start_line": 231}}
    assert lead([cut, {"start_line": 235, "end_line": 239}]) == _READ_CUT
    # an omission in another definition says nothing about this one
    other = {"start_line": 100, "end_line": 110, "docstring_elided": {"start_line": 111}}
    assert lead([other, {"start_line": 228, "end_line": 233}]) == _READ
    assert _READ_CUT.count(" with") == 0, "the arguments follow the first ' with '"


def test_grep_offers_scoped_reads_for_related_only_evidence() -> None:
    related = {
        "pattern": "request.context",
        "matches": [
            {
                "path": "src/app.py",
                "line": 7,
                "scope": "src.app::handle",
                "scope_start_line": 5,
                "scope_end_line": 12,
            }
        ],
        "contexts": [{"path": "src/app.py", "start_line": 6, "end_line": 8, "text": "excerpt"}],
    }
    payload = {"matches": [], "related": related, "note": "No exact match in the indexed scope."}
    arguments = {"include_body": False, "org": "secondary", "namespace": "repo"}

    result = lr.mcp_op_result("code.grep", payload, arguments, None, toolset="coding")

    assert not result["matches"] and "next" not in result
    assert result["related"]["pattern"] == related["pattern"]
    assert result["note"] == payload["note"]
    assert "next" not in related
    hint = result["related"]["next"]
    assert _request_ranges(CodeReadInput.model_validate_json(hint.partition(" with ")[2])) == [
        ("src/app.py", 5, 12)
    ]
    assert json.loads(hint.partition(" with ")[2]) == {
        "ranges": ["src/app.py:5-12"],
        "org": "secondary",
        "namespace": "repo",
    }

    exact = {**payload, "matches": [{"path": "src/other.py", "line": 2}]}
    assert (
        "next"
        not in lr.mcp_op_result("code.grep", exact, arguments, None, toolset="coding")["related"]
    )


def test_grep_offers_one_read_for_exact_and_related_source() -> None:
    test_hit = {
        "path": "tests/test_app.py",
        "line": 20,
        "text": "def test_handle():",
        "scope": "test_handle",
        "scope_start_line": 20,
        "scope_end_line": 28,
    }
    related_hit = {
        "path": "src/app.py",
        "line": 7,
        "scope": "src.app::handle",
        "scope_start_line": 5,
        "scope_end_line": 12,
    }
    payload = {
        "matches": [test_hit],
        "related": {
            "pattern": "request.context",
            "matches": [related_hit, test_hit],
            "contexts": [{"path": "src/app.py", "start_line": 6, "end_line": 8, "text": "excerpt"}],
        },
    }
    scope = {"org": "secondary", "namespace": "repo", "include_lessons": False}

    result = lr.mcp_op_result(
        "code.grep", payload, {"include_body": False, **scope}, None, toolset="coding"
    )

    hint = json.loads(result["next"].partition(" with ")[2])
    assert hint == {"ranges": ["tests/test_app.py:20-28", "src/app.py:5-12"], **scope}
    assert result["matches"] == [test_hit]
    assert result["related"]["pattern"] == "request.context"
    assert len(result["related"]["matches"]) == 2
    assert "next" not in result["related"]


def test_grep_writes_non_ascii_paths_in_its_read_call_as_themselves() -> None:
    hit = {
        "path": "src/über.py",
        "line": 6,
        "scope": "handler",
        "scope_start_line": 3,
        "scope_end_line": 11,
    }
    hidden = {**hit, "path": "src/a\u202e.py"}
    result = lr.mcp_op_result(
        "code.grep",
        {"matches": [hit], "related": {"pattern": "handler", "matches": [hidden]}},
        {"include_body": False, "context_lines": 0},
        None,
        toolset="coding",
    )

    call = result["next"].partition(" with ")[2]
    assert call == '{"ranges":["src/über.py:3-11","src/a\\u202e.py:3-11"]}'
    assert json.loads(call) == {"ranges": ["src/über.py:3-11", "src/a\u202e.py:3-11"]}


def test_grep_offers_a_read_for_mixed_locations_without_excerpts() -> None:
    implementations = [
        ("src/main.ts", 6, 3, 11, "main::handler"),
        ("src/helper.ts", 8, 4, 13, "helper::resolve"),
    ]
    exact, related = [
        {
            "path": path,
            "line": line,
            "scope": scope,
            "scope_start_line": start,
            "scope_end_line": end,
        }
        for path, line, start, end, scope in implementations
    ]
    result = lr.mcp_op_result(
        "code.grep",
        {"matches": [exact], "related": {"pattern": "req.context", "matches": [related]}},
        {"include_body": False, "context_lines": 0},
        None,
        toolset="coding",
    )

    assert json.loads(result["next"].partition(" with ")[2]) == {
        "ranges": ["src/main.ts:3-11", "src/helper.ts:4-13"]
    }
    assert "edit_context_next" not in result


def test_grep_offers_edit_context_for_declarations_without_context_windows(monkeypatch) -> None:
    declaration = {
        "path": "src/a.py",
        "line": 5,
        "text": "def worker():",
        "scope": "worker",
        "scope_start_line": 5,
        "scope_end_line": 12,
    }
    payload = {"matches": [declaration, {**declaration, "line": 8, "text": "    worker()"}]}
    result = lr.mcp_op_result("code.grep", payload, {"include_body": False}, None, toolset="coding")
    assert result["matches"] == payload["matches"]
    assert result["edit_context_next"] == {
        "tool": "loom_code_edit_context",
        "arguments": {"names": ["src/a.py:5"]},
    }
    assert json.loads(result["next"].partition(" with ")[2]) == {
        "ranges": ["src/a.py:5-12"],
    }
    token = set_code_scope("attached/repo")
    try:
        arguments = {"include_body": False, "org": "attached", "namespace": "repo"}
        monkeypatch.setattr(settings, "cell", "")
        assert lr.mcp_op_result("code.grep", payload, arguments, None, toolset="coding") == result
        override = lr.mcp_op_result(
            "code.grep", payload, {**arguments, "namespace": "other"}, None, toolset="coding"
        )
        assert override["edit_context_next"]["arguments"] == {
            "names": ["src/a.py:5"],
            "org": "attached",
            "namespace": "other",
        }
        assert json.loads(override["next"].partition(" with ")[2])["namespace"] == "other"
        monkeypatch.setattr(settings, "cell", "local-cell")
        on_cell = lr.mcp_op_result("code.grep", payload, arguments, None, toolset="coding")
        assert on_cell["edit_context_next"]["arguments"] == {
            "names": ["src/a.py:5"],
            "org": "attached",
            "namespace": "repo",
        }
        assert json.loads(on_cell["next"].partition(" with ")[2])["org"] == "attached"
    finally:
        reset_code_scope(token)


def test_grep_follows_matches_inside_an_indexed_scope() -> None:
    path = "src/config.py"
    inside = {
        "path": path,
        "line": 13,
        "text": "value = read_config()",
        "scope": "src.config::Config::load",
        "scope_start_line": 9,
        "scope_end_line": 16,
    }
    declaration = {
        "path": path,
        "line": 22,
        "text": "def validate():",
        "scope": "src.config::validate",
        "scope_start_line": 22,
        "scope_end_line": 26,
    }
    payload = {
        "matches": [inside, {**inside, "line": 14}, declaration],
        "contexts": [{"path": path, "start_line": 12, "end_line": 15, "text": "excerpt"}],
    }
    result = lr.mcp_op_result("code.grep", payload, {"include_body": False}, None, toolset="coding")
    assert [hit["scope"] for hit in result["matches"]] == [
        "Config::load",
        "Config::load",
        "validate",
    ]
    assert result["edit_context_next"]["arguments"] == {
        "names": [f"{path}:22", f"{path}:src.config::Config::load"],
    }
    assert json.loads(result["next"].partition(" with ")[2]) == {
        "ranges": [f"{path}:22-26", f"{path}:9-16"],
    }
    body_hits = [
        {**inside, "path": f"src/file{i}.py", "scope": f"src.file{i}::Config::load"}
        for i in range(9)
    ]
    wide = {"matches": [declaration, *body_hits]}
    result = lr.mcp_op_result("code.grep", wide, {"include_body": False}, None, toolset="coding")
    assert result["edit_context_next"]["arguments"] == {"names": [f"{path}:22"]}
    assert json.loads(result["next"].partition(" with ")[2]) == {
        "ranges": [f"{path}:22-26"],
    }


def test_grep_edit_followup_keeps_the_indexed_python_module() -> None:
    for path, scope, display in (
        ("src/demo.py", "src.demo::run", "run"),
        ("src/demo.pyi", "src.demo.__stub__::run", "src.demo.__stub__::run"),
        ("src/build-doc.py", "src.build-doc::run", "run"),
    ):
        payload = {
            "matches": [
                {
                    "path": path,
                    "line": 7,
                    "text": "return value",
                    "scope": scope,
                    "scope_start_line": 5,
                    "scope_end_line": 8,
                },
            ],
        }
        result = lr.mcp_op_result(
            "code.grep", payload, {"include_body": False}, None, toolset="coding"
        )
        assert result["matches"][0]["scope"] == display
        assert result["edit_context_next"]["arguments"] == {"names": [f"{path}:{scope}"]}


def test_grep_offers_the_exact_range_when_the_scope_cannot_be_named() -> None:
    for path, scope, text in (
        ("demo.py", "demo::run", "return value"),
        ("src/demo.py", "src.demo::run", "@marker"),
    ):
        payload = {
            "matches": [
                {
                    "path": path,
                    "line": 7,
                    "text": text,
                    "scope": scope,
                    "scope_start_line": 5,
                    "scope_end_line": 8,
                },
            ],
        }
        result = lr.mcp_op_result(
            "code.grep", payload, {"include_body": False}, None, toolset="coding"
        )
        assert "edit_context_next" not in result
        assert json.loads(result["next"].partition(" with ")[2]) == {
            "ranges": [f"{path}:5-8"],
        }


def test_related_grep_keeps_source_and_compacts_it_like_exact_hits() -> None:
    match = {
        "path": "server/a.py",
        "line": 3,
        "text": "item.value",
        "scope": "server.a::inspect",
        "scope_start_line": 2,
        "scope_end_line": 4,
    }
    related = {
        "pattern": "item.value",
        "matches": [match],
        "contexts": [{"path": "server/a.py", "start_line": 3, "text": "item.value"}],
        "definitions": [
            {"path": "server/a.py", "symbol_id": name, "kind": "function", "body": name}
            for name in ("inspect", "count", "update")
        ],
        "definitions_partial": True,
        "truncated": True,
    }
    out = lean_code("code.grep", {"matches": [], "related": related, "trace_run_id": "trace"})
    assert out["matches"] == [] and out["trace_run_id"] == "trace"
    assert out["related"] == lean_code("code.grep", related)
    assert out["related"]["matches"][0]["scope"] == "inspect"
    assert match["scope"] == "server.a::inspect"
    assert out["related"]["contexts"] == related["contexts"]
    assert out["related"]["definitions_partial"] is True and out["related"]["truncated"] is True
    assert out["related"]["defaults"] == {"kind": "function"}
    assert [row["body"] for row in out["related"]["definitions"]] == ["inspect", "count", "update"]
    assert [row["symbol_id"] for row in out["related"]["definitions"]] == [
        "inspect",
        "count",
        "update",
    ]


def test_grep_reuses_exact_match_text_in_the_same_path_and_line() -> None:
    source = "return submit_job_with_priority(job, priority=DEFAULT_PRIORITY)"
    match = {"path": "worker.py", "line": 8, "text": source}
    different_path = {**match, "path": "other.py"}
    different_text = {**match, "text": "return ..."}
    context = {
        "path": "worker.py",
        "start_line": 7,
        "end_line": 8,
        "text": f"def run(job):\r\n    {source}\r\n",
    }
    payload = {"matches": [match, different_path, different_text], "contexts": [context]}

    projected = lr.mcp_op_result("code.grep", {**payload, "related": payload}, {}, None)
    for result in (projected, projected["related"]):
        assert result["match_text_in_context"] is True
        assert result["matches"] == [
            {"path": "worker.py", "line": 8},
            different_path,
            different_text,
        ]
        assert result["contexts"] == [context]
    raw = lr.mcp_op_result("code.grep", payload, {"explain": True}, None)
    assert raw["matches"] == [match, different_path, different_text]
    assert "match_text_in_context" not in raw


def test_grep_keeps_match_text_when_excerpt_coordinates_are_uncertain() -> None:
    text = "return submit_job_with_priority(job, priority=DEFAULT_PRIORITY)"
    match = {"path": "worker.py", "line": 8, "text": text}
    context = {"path": "worker.py", "start_line": 8, "end_line": 8, "text": f"    {text}"}
    for contexts in (
        [{**context, "end_line": 9}],
        [context, {**context, "text": "    return job"}],
    ):
        result = lean_code("code.grep", {"matches": [match], "contexts": contexts})
        assert result["matches"] == [match]
        assert "match_text_in_context" not in result


def test_lean_grep_omits_redundant_metadata_only_with_complete_source() -> None:
    body = "    def inspect(self, value: str):\n        return value"
    definition = {
        "path": "worker.py",
        "symbol": "inspect",
        "symbol_id": "i1",
        "qualified_name": "worker::Task::inspect",
        "signature": "(self, value: str)",
        "body": body,
        "body_elided": False,
        "lines": [7],
    }
    elided = {**definition, "body": "", "body_elided": True}
    different_signature = {**definition, "signature": "(self, value: str) -> str"}
    unrelated_short_name = {**definition, "symbol": "Task.inspect"}
    payload = {
        "definitions": [definition, elided, different_signature, unrelated_short_name],
        "related": {"definitions": [definition]},
    }
    lean = lean_code("code.grep", payload)
    expected = {
        "path": "worker.py",
        "symbol_id": "i1",
        "qualified_name": "worker::Task::inspect",
        "body": body,
        "lines": [7],
    }
    assert lean["definitions"] == [
        expected,
        elided,
        {**expected, "signature": "(self, value: str) -> str"},
        {**expected, "symbol": "Task.inspect"},
    ]
    assert lean["related"]["definitions"] == [expected]
    assert definition["signature"] == "(self, value: str)"
    assert definition["body_elided"] is False


def test_lean_grep_omits_verbatim_multiline_signatures_at_the_declaration() -> None:
    signature = "(\n        self,\n        value: str,\n    )"
    body = f"    def inspect{signature}:\n        return value"
    declaration = {"signature": signature, "body": body}
    inside_body = {
        "signature": signature,
        "body": f"    def inspect(self):\n        call{signature}",
    }
    elided = {**declaration, "body_elided": True}
    result = lean_code("code.grep", {"definitions": [declaration, inside_body, elided]})
    assert result["definitions"] == [{"body": body}, inside_body, elided]


def test_lean_grep_refs_exact_nested_source_without_losing_a_body() -> None:
    method = {
        "path": "a.py",
        "symbol_id": "method",
        "start_line": 3,
        "end_line": 4,
        "body": "        def read(self):\r\n            return 'source\u2028data'\r\n",
    }
    inner = {
        "path": "a.py",
        "symbol_id": "inner",
        "start_line": 2,
        "end_line": 4,
        "body": "    class Inner:\r\n" + method["body"],
    }
    outer = {
        "path": "a.py",
        "symbol_id": "outer",
        "start_line": 1,
        "end_line": 4,
        "body": "class Outer:\r\n" + inner["body"],
    }
    other_file = {**method, "symbol_id": "other", "path": "b.py"}
    altered = {**method, "symbol_id": "changed", "body": method["body"].replace("data", "code")}
    elided = {**method, "symbol_id": "elided", "body_elided": True}
    payload = {
        "definitions": [method, inner, outer, other_file, altered, elided],
        "definitions_note": "One definition was elided.",
    }

    result = lean_code("code.grep", payload)

    rows = {row["symbol_id"]: row for row in result["definitions"]}
    assert rows["method"]["body_in_symbol_id"] == rows["inner"]["body_in_symbol_id"] == "outer"
    assert "body" not in rows["method"] and "body" not in rows["inner"]
    assert [rows[r["symbol_id"]]["body"] for r in (outer, other_file, altered, elided)] == [
        r["body"] for r in (outer, other_file, altered, elided)
    ]
    assert result["definitions_note"] == payload["definitions_note"]
    assert method["body"] and inner["body"]


def test_lean_grep_near_output_boundary_only_shrinks_the_page() -> None:
    cases = (
        ("    def nested(self):\n        return ''\n", 3, False),
        ("    def nested(self):\n        return 'é'\n", 3, False),
        ('    def f(): return "界界界界界界界界"\n', 2, False),
        (f"    def nested(self):\n        return '{'x' * 21}'\n", 3, True),
    )
    for body, end_line, smaller in cases:
        child = {
            "path": "sample.py",
            "symbol_id": "a" * 32,
            "start_line": 2,
            "end_line": end_line,
            "body": body,
        }
        parent = {
            **child,
            "symbol_id": "b" * 32,
            "start_line": 1,
            "body": "class Outer:\n" + body,
        }
        payload = {"definitions": [parent, child], "definitions_note": ""}
        payload["definitions_note"] = "x" * (49_970 - len(json.dumps(payload)))

        result = lean_code("code.grep", payload)

        for ascii_only, encoding in ((True, "utf-8"), (False, "utf-8"), (False, "utf-16-le")):
            before = json.dumps(payload, ensure_ascii=ascii_only).encode(encoding)
            after = json.dumps(result, ensure_ascii=ascii_only).encode(encoding)
            assert len(after) <= len(before)
        assert result["definitions_note"] == payload["definitions_note"]
        if smaller:
            assert result["definitions"][1]["body_in_symbol_id"] == parent["symbol_id"]
        else:
            assert result["definitions"][1] == child


def test_symbol_keeps_ids_only_when_several_definitions_answer() -> None:
    one = lean_code(
        "code.symbol",
        {
            "definitions": [
                {
                    "unit_id": "u1",
                    "path": "a.py",
                    "symbol": "a::f",
                    "score": 0,
                    "elided": False,
                    "recent_prs": [
                        {
                            "pr_number": 7,
                            "title": "t",
                            "merged_at": "2026-09-24 17:21:15",
                            "is_revert": False,
                        }
                    ],
                }
            ],
            "candidates": [],
            "ambiguous": False,
        },
    )
    d = one["definitions"][0]
    assert "symbol_id" not in d and "unit_id" not in d and "score" not in d
    assert d["recent_prs"] == [{"pr_number": 7, "title": "t", "merged_at": "2026-09-24"}]
    assert "candidates" not in one and "ambiguous" not in one
    many = lean_code(
        "code.symbol",
        {
            "definitions": [{"unit_id": "u1", "path": "a.py"}, {"unit_id": "u2", "path": "b.py"}],
            "ambiguous": True,
        },
    )
    assert [x["symbol_id"] for x in many["definitions"]] == ["u1", "u2"] and many["ambiguous"]


def test_other_code_ops_are_not_reshaped() -> None:
    payload = {
        "items": [{"pr_number": 1, "score": 0.47, "relation": "related"}],
        "verdict": "related",
    }
    assert lean_code("code.pr_check", payload) is payload


def test_mcp_op_result_applies_it_and_explain_skips_it() -> None:
    payload = {"edges": [_edge("a", 1), _edge("b", 2)], "trace_run_id": "t"}
    lean = lr.mcp_op_result("code.callers", payload, {"name": "seed"}, None)
    assert lean["seed"] == "m::seed" and "from_symbol_id" not in lean["edges"][0]
    full = lr.mcp_op_result("code.callers", payload, {"name": "seed", "explain": True}, None)
    assert full["edges"][0]["from_symbol_id"] and full["edges"][0]["to_symbol"] == "m::seed"


def test_a_search_hit_keeps_what_it_does_and_the_repositorys_own_callees() -> None:
    from server.transport.code_lean import lean_code

    out = lean_code(
        "code.search",
        {
            "results": [
                {
                    "path": "src/Access/EnabledQuota.cpp",
                    "description": "Tracks quota usage per query. Answers: How is usage tracked?",
                    "callees": [
                        {"name": "std::chrono::system_clock::now", "path": "x", "line": 1},
                        {"name": "DB::EnabledQuota::Impl::used", "path": "x", "line": 2},
                    ],
                },
                {"path": "b.cpp", "callees": [{"name": "boost::shared_ptr::operator*"}]},
            ]
        },
        {"bodies": "auto"},
    )
    first, second = out["results"]
    assert first["description"] == "Tracks quota usage per query."
    assert first["callees"] == ["DB::EnabledQuota::Impl::used"]
    assert "callees" not in second


def test_a_class_answer_carries_its_skeleton_once_and_points_at_its_members() -> None:
    from server.transport.code_lean import lean_code

    out = lean_code(
        "code.symbol",
        {
            "definitions": [
                {
                    "path": "src/Coordination/Changelog.h",
                    "symbol": "DB::Changelog",
                    "granularity": "skeleton",
                    "body": "class Changelog { ... };",
                    "outline": [{"qualified_name": "DB::Changelog::flush"}],
                },
                {
                    "path": "src/Coordination/Changelog.cpp",
                    "symbol": "DB::Changelog::Changelog",
                    "body": "Changelog::Changelog(...) { ... }",
                },
                {
                    "path": "src/Other.h",
                    "symbol": "DB::Other::Changelog",
                    "body": "struct Changelog {};",
                },
            ]
        },
    )
    cls, ctor, other = out["definitions"]
    assert cls["body"] and "outline" not in cls
    assert "body" not in ctor and ctor["next"] == "code.symbol name=DB::Changelog::Changelog"
    assert other["body"] == "struct Changelog {};"  # another class's definition keeps its body


def test_edit_context_batch_keeps_an_explicit_member_body() -> None:
    from server.transport.code_lean import lean_code

    member = {"symbol": "DB::Log::flush", "body": "void Log::flush() {}"}
    result = lean_code(
        "code.edit_context",
        {
            "definitions": [
                {"symbol": "DB::Log", "granularity": "skeleton", "body": "class Log {};"},
                member,
            ],
            "edit_targets": [
                {"name": "DB::Log", "definition_indices": [0]},
                {"name": "DB::Log::flush", "definition_indices": [1]},
            ],
        },
    )
    assert result["definitions"][1] == member


def test_overloads_of_a_function_keep_every_body() -> None:
    from server.transport.code_lean import lean_code

    defs = [
        {"path": "a.cpp", "symbol": "DB::f", "body": "void f(int) {}"},
        {"path": "a.cpp", "symbol": "DB::f", "body": "void f(char) {}"},
    ]
    out = lean_code("code.symbol", {"definitions": defs})
    assert [d["body"] for d in out["definitions"]] == ["void f(int) {}", "void f(char) {}"]


def test_a_long_body_is_preserved_and_late_hits_keep_only_where_they_are() -> None:
    from server.transport.code_lean import lean_code

    long_body = "x" * 12000
    out = lean_code(
        "code.symbol",
        {
            "definitions": [
                {
                    "path": "a.cpp",
                    "symbol": "DB::f",
                    "start_line": 10,
                    "end_line": 59,
                    "body": long_body,
                },
                {
                    "path": "b.cpp",
                    "symbol": "DB::g",
                    "start_line": 3,
                    "end_line": 4,
                    "body": "int g();",
                    "description": "No documentation available.",
                },
            ]
        },
    )
    f, g = out["definitions"]
    assert f["body"] == long_body
    assert not f.get("elided") and not f.get("next")
    assert g["body"] == "int g();" and "description" not in g
    hits = [{"path": f"p{i}.cpp", "description": f"d{i}"} for i in range(5)]
    got = lean_code("code.search", {"results": hits})["results"]
    assert [h.get("description") for h in got] == ["d0", "d1", "d2", None, None]


@pytest.mark.parametrize("complete", [True, False])
def test_the_review_brief_keeps_complete_over_mcp(complete: bool) -> None:
    from server.code.api.models_review import CodeReviewBriefOutput

    brief = CodeReviewBriefOutput(source="precomputed", complete=complete).model_dump()
    assert lr.mcp_op_result("code.review_brief", brief, {}, None)["complete"] is complete


def _preview_page(*pins: str, **fields: Any) -> dict[str, Any]:
    rows = [
        {
            "path": f"{i}.py",
            "start_line": 3,
            "end_line": 9,
            "body": "3\t    return value\n" if pin else "",
            "next": f"code.read expected_commit={pin}" if pin else "code.read",
            "elided": not pin,
        }
        for i, pin in enumerate(pins)
    ]
    return {"results": rows, "trace_run_id": "run", "matched_files": 0, "abstain": False, **fields}


@pytest.mark.parametrize("count", [2, 3])
def test_preview_shares_one_read_hint_only_for_identical_verified_revisions(count):
    source = _preview_page(*(["a" * 40] * count), as_of=FRESH)
    saved = json.dumps(source)
    args = {"bodies": "preview"}
    out = lr.mcp_op_result("code.search", source, args, None, toolset="coding")
    assert out["defaults"]["next"] == "code.read expected_commit=" + "a" * 40
    assert out["as_of"] == {"commit": FRESH["commit"][:9]}
    assert out["trace_run_id"] == "run" and "abstain" not in out and "matched_files" not in out
    for i, row in enumerate(out["results"]):
        assert row == {
            "path": f"{i}.py",
            "start_line": 3,
            "end_line": 9,
            "body": "3\t    return value\n",
        }
    assert json.dumps(source) == saved
    assert lr.mcp_op_result("code.search", source, {**args, "explain": True}, None) == source


@pytest.mark.parametrize("pins", [(), ("a" * 40,), ("a" * 40, "b" * 40), ("a" * 40, ""), ("", "")])
def test_preview_keeps_distinct_read_hints_and_nondefault_coverage(pins):
    source = _preview_page(*pins, as_of={"commit": "e" * 40, "status": "stale"})
    source.update(matched_files=8, abstain=True, partial=True, partial_reason="deadline")
    out = lean_code("code.search", source, {"bodies": "preview"})
    assert "defaults" not in out
    assert [r["next"] for r in out["results"]] == [r["next"] for r in source["results"]]
    assert out["matched_files"] == 8 and out["abstain"] and out["partial"]
    assert out["partial_reason"] == "deadline" and out["as_of"]["status"] == "stale"


@pytest.mark.parametrize(
    "args", [{}, {"bodies": "preview"}, {"bodies": "none"}, {"bodies": "auto"}, {"explain": True}]
)
def test_search_text_is_compact_json_of_the_structured_result(args):
    op = OPERATIONS_BY_NAME["code.search"]
    source = _preview_page("a" * 40, "a" * 40, partial=True, partial_reason="deadline")
    source["results"][0].update(path="café.py", body='3\t    return "x: y, z"\r\n')
    structured = lr.mcp_op_result(op.name, source, args, None, toolset="coding")
    saved = json.dumps(structured, ensure_ascii=False, separators=(",", ":"))
    text = lr.tool_text(op.output_model, structured)
    assert text == saved and json.loads(text) == structured
    assert structured["trace_run_id"] == "run" and structured["partial_reason"] == "deadline"
    assert len(text) < len(json.dumps(structured, ensure_ascii=False))


def test_search_text_keeps_the_fence_note_and_escapes_line_separators():
    body = prompt_fence.fenced_line("source", "x: y, z") + "\u2028"
    structured = {"results": [{"body": body}]}
    text = lr.tool_text(OPERATIONS_BY_NAME["code.search"].output_model, structured)
    note, rendered = text.split("\n")
    assert note == prompt_fence.UNTRUSTED_NOTE and r"\u2028" in rendered
    assert json.loads(rendered) == structured


def test_code_read_text_keeps_its_json_spacing():
    structured = {"path": "café.py", "body": "x: y, z"}
    text = lr.tool_text(OPERATIONS_BY_NAME["code.read"].output_model, structured)
    assert text == json.dumps(structured, ensure_ascii=False)
