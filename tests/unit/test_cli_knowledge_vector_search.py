"""`loom knowledge vector-search status|set`: the op body each command sends and what
it prints.

A defect these fail on: a `set` without `--apply` that changes the method, an apply sent
before its dry run or to a server that ignored the class or the scope, an apply whose
answer ignored either reported as a success, a body that names the class and scope at
their defaults (which a server a release behind ignores), a method outside the closed
set sent to the server, a `--json` that prints two documents or words the answer, a
status that prints a class with no scope, drops a class default, a scope's warning or
the org's budget line, a progress or cluster count printed where the answer holds none,
a phase printed for a scope no build waits for, an older server's status read as a
namespace with no vectors, and a dry run that drops a figure or a warning's setting.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from server.cli import knowledge_source
from server.cli import knowledge_vector_search as cli
from server.knowledge.domain.vector_search_option import duration_text, size
from tests.unit.cli_notes import NOTED, NOTES

Call = tuple[str, dict[str, Any]]
ROOT = Path(__file__).resolve().parents[2]
SET = "knowledge.vector_search_set"
STATUS = "knowledge.vector_search_status"
GIB = 1 << 30
LOADED = int(1.4 * GIB)


def _scope(**over: Any) -> dict[str, Any]:
    scope: dict[str, Any] = {
        "scope": "",
        "label": "",
        "configured": "codes_first",
        "serving": "codes_first",
        "phase": "ready",
        "source": "default",
        "reason": "",
        "detail": "",
        "progress": None,
        "recall": None,
        "clusters": None,
        "rows": None,
        "indexed_rows": None,
        "memory_bytes": None,
        "memory_counted_by": None,
        "parts": None,
        "warnings": [],
    }
    return scope | over


def _class(cls: str, default: str = "codes_first", **over: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "vector_class": cls,
        "default": default,
        "exact_tables": [],
        "embedding_model": "m",
        "embedding_dim": 3072,
        "vector_copy": None,
        "scopes": [],
    }
    return block | over


BUILDING = "The graph is being built; compressed scan serves until it passes its recall check."


def _status(**over: Any) -> dict[str, Any]:
    """An admin's status of a namespace holding documents and memory vectors."""
    documents = _class(
        "documents",
        "hnsw",
        vector_copy={
            "state": "backfilling",
            "copied": 1_234_567,
            "total": 2_939_445,
            "progress": 42,
            "started_at": "2026-12-01T10:00Z",
            "ready_at": None,
            "reason": "",
        },
        scopes=[
            _scope(
                configured="hnsw",
                phase="building",
                source="default",
                detail=BUILDING,
                progress=61,
                rows=2_939_445,
                indexed_rows=1_790_210,
                memory_bytes=LOADED,
                memory_counted_by="block_capacity",
                parts=14,
            )
        ],
    )
    memory = _class("memory", scopes=[_scope()])
    others = [_class(c) for c in ("code", "conversations", "entities", "tracker", "other")]
    status: dict[str, Any] = {
        "classes": [documents, memory, *others],
        "can_change_defaults": False,
        "org_budget": {"memory_share": 0.42, "parts_share": None},
    }
    return status | over


LAYOUT = [
    "documents (default hnsw)",
    "  Vector copy: backfilling 42% (1,234,567 of 2,939,445 rows) since 2026-12-01T10:00Z",
    "  whole namespace: configured hnsw; serving codes_first; building 61%",
    f"    {BUILDING}",
    f"    2,939,445 rows; 1,790,210 indexed; loaded {size(LOADED)} (block model); 14 parts",
    "memory (default codes_first)",
    "  whole namespace: configured codes_first; serving codes_first; ready",
    "Other class defaults: code codes_first, conversations codes_first, entities "
    "codes_first, tracker codes_first, other codes_first.",
    "Organization budget use: memory 42%",
]


def _dry(method: str = "hnsw", **over: Any) -> dict[str, Any]:
    dry: dict[str, Any] = {
        "method": method,
        "partitions": 1,
        "parts": 1,
        "table_parts": 1840,
        "part_budget": 2500,
        "memory_bytes": LOADED,
        "storage_bytes": 20 * GIB,
        "build_seconds": 4200,
        "rebuild_seconds": 4200,
        "cold_load_seconds": 8,
        "dead_row_rebuild_seconds": 7 * 86400,
        "p95_ms": None,
        "cpu_ms_per_search": None,
        "org_share": 0.42,
        "deployment_share": None,
        "clusters": None,
        "warnings": [
            {
                "code": "part_budget",
                "setting": "vector_index_part_budget",
                "text": "The table would hold 1,840 of its 2,500 active parts.",
            },
            {"code": "no_reference", "setting": None, "text": "No benchmark row."},
        ],
    }
    return dry | over


def _set_answer(dry: bool, **over: Any) -> dict[str, Any]:
    status = _status()
    answer = {**status, "dry_run": _dry() if dry else None, "changed": not dry}
    return answer | over


class _Server(list[Call]):
    """Each op and body the shared caller sent, and the answers it gets in turn."""

    answers: list[tuple[int, dict[str, Any]]]


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    """The shared caller runs against a server that answers each call with the next of
    `server.answers` (the last one again once they run out)."""
    sent = _Server()
    sent.answers = []

    def post_op(url: str, op: str, body: dict[str, Any], token: str) -> tuple[int, dict[str, Any]]:
        sent.append((op, body))
        return sent.answers[min(len(sent), len(sent.answers)) - 1]

    monkeypatch.setattr(knowledge_source, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(knowledge_source, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(knowledge_source, "post_op", post_op)
    return sent


def _parse(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_vector_search_cli(parser.add_subparsers(required=True))
    return parser.parse_args(["vector-search", *argv, "--namespace", "docs", "--org", "acme"])


def _run(*argv: str) -> int:
    args = _parse(*argv)
    func: Callable[[argparse.Namespace], int] = args.func
    return func(args)


def _body(**fields: Any) -> dict[str, Any]:
    return {"org": "acme", "namespace": "docs", **fields}


# --- Flags and bodies ---


def test_the_command_refuses_a_method_or_class_outside_the_set() -> None:
    for argv in (
        ("set", "brute"),
        ("set", "hnsw", "--class", "chunks"),
        ("status", "--class", "x"),
    ):
        with pytest.raises(SystemExit):
            _parse(*argv)
    assert _parse("set", "brute_force").method == "brute_force"
    assert _parse("set", "default").method == "default"


def test_the_body_leaves_the_class_and_scope_out_at_their_defaults(server: _Server) -> None:
    server.answers = [(200, _set_answer(True))]
    assert _run("set", "hnsw") == 0
    assert server == [(SET, _body(method="hnsw", dry_run=True))]

    server.clear()
    assert _run("set", "codes_first", "--class", "memory", "--scope", "shared") == 0
    sent = _body(method="codes_first", vector_class="memory", scope="shared", dry_run=True)
    assert server == [(SET, sent)]

    server.clear()
    assert _run("set", "default", "--class", "conversations", "--scope", "agent:bot") == 0
    sent = _body(method="default", vector_class="conversations", scope="agent:bot", dry_run=True)
    assert server == [(SET, sent)]


def test_apply_sends_the_write_only_after_its_dry_run(server: _Server) -> None:
    server.answers = [(200, _set_answer(True)), (200, _set_answer(False))]
    assert _run("set", "hnsw", "--apply") == 0
    assert server == [
        (SET, _body(method="hnsw", dry_run=True)),
        (SET, _body(method="hnsw", dry_run=False)),
    ]


def test_a_refused_dry_run_sends_no_write(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = "This namespace's graph would pass the index memory budget."
    server.answers = [(422, {"detail": {"code": "VALIDATION_ERROR", "message": refusal}})]
    assert _run("set", "hnsw", "--apply", "--json") == 1
    assert server == [(SET, _body(method="hnsw", dry_run=True))]
    printed = capsys.readouterr()
    assert printed.out == "" and f"HTTP 422 VALIDATION_ERROR: {refusal}" in printed.err


@pytest.mark.parametrize("json_flag", [(), ("--json",)], ids=["text", "json"])
def test_a_server_that_ignores_the_class_gets_no_apply(
    server: _Server, capsys: pytest.CaptureFixture[str], json_flag: tuple[str, ...]
) -> None:
    """A server a release behind ignores `vector_class` and would set the documents
    method: the command stops after the dry run, with one sentence and no note."""
    dry = _set_answer(True, ignored_args=["vector_class", "zz_field"])
    server.answers = [(200, dry), (200, _set_answer(False))]
    assert _run("set", "hnsw", "--class", "memory", "--apply", *json_flag) == 2
    assert server == [(SET, _body(method="hnsw", vector_class="memory", dry_run=True))]
    printed = capsys.readouterr()
    assert printed.err == "The server does not take vector_class yet; nothing was changed.\n"
    if json_flag:
        assert json.loads(printed.out) == dry
    else:
        assert printed.out == ""


@pytest.mark.parametrize("json_flag", [(), ("--json",)], ids=["text", "json"])
def test_an_apply_a_server_ignored_the_class_of_is_no_success(
    server: _Server, capsys: pytest.CaptureFixture[str], json_flag: tuple[str, ...]
) -> None:
    """Behind one load balancer the dry run can reach this release and the apply one a
    release behind, which sets the documents method: the command says so and fails."""
    applied = _set_answer(False, ignored_args=["vector_class", "scope"])
    server.answers = [(200, _set_answer(True)), (200, applied)]
    argv = ("set", "brute_force", "--class", "conversations", "--scope", "agent:bot", "--apply")
    assert _run(*argv, *json_flag) == 1
    assert [body["dry_run"] for _, body in server] == [True, False]
    printed = capsys.readouterr()
    assert printed.err == (
        "not applied by this server: vector_class, scope; the server applied the method to "
        "the documents class's whole namespace instead\n"
    )
    if json_flag:
        assert json.loads(printed.out) == applied
    else:
        assert printed.out.startswith("Dry run: nothing changed. conversations agent:bot: ")
        assert "Applied" not in printed.out and "Unchanged" not in printed.out
    # A server that took the class and ignored the scope set that class's whole namespace.
    server.clear()
    server.answers = [(200, _set_answer(True)), (200, _set_answer(False, ignored_args=["scope"]))]
    assert _run(*argv, *json_flag) == 1
    assert capsys.readouterr().err.endswith("the conversations class's whole namespace instead\n")


def test_a_documents_call_goes_through_whatever_the_server_ignores(server: _Server) -> None:
    server.answers = [(200, _set_answer(True, ignored_args=["zz_field"]))]
    assert _run("set", "hnsw", "--apply") == 0
    assert [body["dry_run"] for _, body in server] == [True, False]


# --- JSON ---


def test_status_json_prints_the_answer(server: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    server.answers = [(200, _status())]
    assert _run("status", "--json") == 0
    assert server == [(STATUS, _body())]
    assert json.loads(capsys.readouterr().out) == _status()
    assert _run("status", "--class", "code", "--json") == 0
    assert server[1] == (STATUS, _body(vector_class="code"))


@pytest.mark.parametrize("apply", [(), ("--apply",)], ids=["dry-run", "apply"])
def test_set_json_prints_one_document(
    server: _Server, capsys: pytest.CaptureFixture[str], apply: tuple[str, ...]
) -> None:
    """The dry run's answer without `--apply`, the write's with it; never both."""
    server.answers = [(200, _set_answer(True)), (200, _set_answer(False))]
    assert _run("set", "hnsw", "--json", *apply) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == _set_answer(not apply) and printed.err == ""


# --- The status layout ---


def test_status_prints_one_block_per_class_that_holds_a_scope(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answers = [(200, _status())]
    assert _run("status") == 0
    assert capsys.readouterr().out.splitlines() == LAYOUT


def test_a_scope_line_leaves_out_what_the_answer_does_not_hold() -> None:
    assert cli.scope_line(_scope(progress=None)) == (
        "whole namespace: configured codes_first; serving codes_first; ready"
    )
    clustered = _scope(scope="shared", configured="ivf", serving="ivf", clusters=1000)
    assert cli.scope_line(clustered) == "shared: configured ivf; serving ivf, 1,000 clusters; ready"
    for none in (None, 0):
        line = cli.scope_line(clustered | {"clusters": none, "phase": "clustering", "progress": 0})
        assert line == "shared: configured ivf; serving ivf; clustering 0%"
    assert cli.scope_line(_scope(scope="agent:bot", label="One agent")).startswith("One agent:")
    assert cli.scope_line(_scope(phase="below_minimum")).endswith("; below minimum")


def _ivf_scope(**over: Any) -> dict[str, Any]:
    """The documents whole-namespace scope read through its third generation's clusters."""
    block = {
        "clusters_capped_by": "",
        "probes": 64,
        "codes_multiplier": 50,
        "checked_recall_strict": 0.975,
        "band": 0,
        "band_held_by": "",
    }
    return (
        _scope(
            configured="ivf",
            serving="ivf",
            source="override",
            recall=0.981,
            clusters=240,
            generation=3,
            fresh_rows=1_200,
            recentre_due=False,
            ivf=block,
        )
        | over
    )


def test_the_ivf_line_names_what_the_clusters_hold() -> None:
    # the lines the feature page shows, as a ready scope's status gives them
    page = (ROOT / "docs/features/document-vector-search.md").read_text()
    scope = _ivf_scope()
    [line] = cli.ivf_line(scope)
    assert line == (
        "ivf: generation 3, 240 clusters, probes 64, multiplier 50, recall 0.981 "
        "(strict 0.975), fresh tier 1,200 rows"
    )
    assert f"\n  {cli.scope_line(scope)}\n    {line}\n" in page
    # a generation whose detail records no cluster count names none, and a cap follows it
    capped = scope["ivf"] | {"clusters_capped_by": "router"}
    assert cli.ivf_line(_ivf_scope(clusters=None, recall=None, ivf=capped)) == [
        "ivf: generation 3 (capped by router), probes 64, multiplier 50, fresh tier 1,200 rows"
    ]
    # every count takes thousands separators, as the dashboard prints it
    wide = _ivf_scope(generation=1_024, ivf=scope["ivf"] | {"probes": 4_096})
    assert cli.ivf_line(wide)[0].startswith("ivf: generation 1,024, 240 clusters, probes 4,096,")
    whole = _ivf_scope(generation=0, clusters=None, recall=None, recentre_due=True)
    assert cli.ivf_line(whole) == [
        "ivf: read as one cluster, probes 64, multiplier 50, fresh tier 1,200 rows, upkeep due"
    ]
    # a viewer's answer holds no generation, fresh tier or upkeep
    viewer = _ivf_scope(generation=None, fresh_rows=None)
    assert cli.ivf_line(viewer) == [
        "ivf: 240 clusters, probes 64, multiplier 50, recall 0.981 (strict 0.975)"
    ]
    assert cli.ivf_line(_scope()) == [] and cli.ivf_line(_scope(ivf=None)) == []


def test_an_ivf_scope_prints_its_clusters_under_its_sentence(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    status = _status()
    status["classes"][0]["scopes"] = [_ivf_scope(detail="A sentence on the build.")]
    server.answers = [(200, status)]
    assert _run("status") == 0
    lines = capsys.readouterr().out.splitlines()
    at = lines.index("  whole namespace: configured ivf; serving ivf, 240 clusters; ready")
    assert lines[at + 1 : at + 3] == [
        "    A sentence on the build.",
        f"    {cli.ivf_line(_ivf_scope())[0]}",
    ]


def test_a_graph_scope_prints_one_line_a_replica(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A cold replica says searches read the scan; a restart's load time is printed."""
    replicas = [
        {
            "replica": "1",
            "warm": True,
            "warmed_at": "2026-01-02T03:04:05Z",
            "warmup_seconds": 12.5,
        },
        {"replica": "2", "warm": True, "warmed_at": "2026-01-02T03:04:06Z", "warmup_seconds": None},
        {"replica": "3", "warm": False, "warmed_at": None, "warmup_seconds": None},
    ]
    status = _status()
    status["classes"][0]["scopes"][0].update(
        phase="warming", reason="warming", detail="Why.", progress=None, replicas=replicas
    )
    server.answers = [(200, status)]
    assert _run("status") == 0
    lines = capsys.readouterr().out.splitlines()
    at = lines.index("  whole namespace: configured hnsw; serving codes_first; warming")
    assert lines[at + 1] == "    Why."
    at = lines.index(
        "    Replica 1: warm since 2026-01-02T03:04:05Z, loaded in 12.5 s after a restart."
    )
    assert lines[at + 1 : at + 3] == [
        "    Replica 2: warm since 2026-01-02T03:04:06Z.",
        "    Replica 3: cold, searches read the scan.",
    ]


def test_a_scope_prints_its_warnings_and_a_viewer_reads_no_figures(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    warned = _scope(
        scope="agent#1",
        warnings=[{"code": "cold_load", "text": "A sentence on this scope."}],
    )
    status = _status(org_budget=None)
    status["classes"][1]["scopes"].append(warned)
    status["classes"][0]["scopes"][0].update(parts=None, memory_bytes=None)
    server.answers = [(200, status)]
    assert _run("status") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[
        lines.index("  agent#1: configured codes_first; serving codes_first; ready") + 1
    ] == ("    A sentence on this scope.")
    assert "    2,939,445 rows; 1,790,210 indexed" in lines
    assert not any(line.startswith("Organization budget use") for line in lines)


def test_a_scope_that_follows_an_unbuilt_default_names_no_phase(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """No build begins for it, so `queued` would promise one: the server's sentence
    below the line says what serves."""
    unbuilt = _scope(
        configured="hnsw",
        serving="brute_force",
        phase="queued",
        reason="default_not_built",
        detail="No build begins for a scope that follows the class default.",
    )
    status = _status()
    status["classes"][1]["scopes"] = [unbuilt]
    server.answers = [(200, status)]
    assert _run("status") == 0
    lines = capsys.readouterr().out.splitlines()
    at = lines.index("  whole namespace: configured hnsw; serving brute_force")
    assert lines[at + 1] == "    No build begins for a scope that follows the class default."


def test_a_namespace_with_no_vectors_says_so(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    status = _status(org_budget={"memory_share": None, "parts_share": None})
    for block in status["classes"]:
        block["scopes"] = []
    server.answers = [(200, status)]
    assert _run("status") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "This namespace holds no vectors yet."
    assert lines[1].startswith("Other class defaults: documents hnsw, memory codes_first, ")
    assert lines[2] == "Organization budget use: index memory budget switched off"


def test_an_older_servers_flat_status_is_named_not_read_as_empty(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server a release behind answers no `classes`: that is no namespace without
    vectors."""
    server.answers = [(200, {"method": "hnsw", "state": "ready", "chunks_live": 300_000})]
    assert _run("status") == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith("The server answers the status of an older release")


def test_one_class_prints_its_block_whatever_it_holds(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    status = _status()
    status["classes"] = [_class("code", exact_tables=["loom.code_chunks"])]
    server.answers = [(200, status)]
    assert _run("status", "--class", "code") == 0
    assert capsys.readouterr().out.splitlines() == [
        "code (default codes_first, exact: loom.code_chunks)",
        "Organization budget use: memory 42%",
    ]


def test_the_budget_line_adds_the_parts_share_once_it_is_set() -> None:
    held = {"org_budget": {"memory_share": 0.42, "parts_share": 0.18}}
    assert cli.budget_line(held) == ["Organization budget use: memory 42%, parts 18%"]
    assert cli.budget_line({"org_budget": None}) == []


# --- The dry run ---


def test_set_prints_the_dry_run_and_the_hint(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    dry = _set_answer(True, dry_run=_dry("ivf", clusters=1000, dead_row_rebuild_seconds=None))
    server.answers = [(200, dry)]
    assert _run("set", "ivf", "--class", "memory", "--scope", "shared") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "Dry run: nothing changed. memory shared: ivf.",
        "Partitions: 1; parts: 1; the index table will hold 1,840 of 2,500",
        f"Loaded memory: {size(LOADED)}; storage: {size(20 * GIB)}",
        f"Build: {duration_text(4200)}; rebuild: {duration_text(4200)}; cold load: 8 s",
        "Organization share of loaded memory: 42%",
        "Clusters: 1,000",
        "Warning: The table would hold 1,840 of its 2,500 active parts. (vector_index_part_budget)",
        "Warning: No benchmark row.",
        "Pass --apply to set it.",
    ]


def test_the_dry_run_prints_every_figure_the_answer_holds() -> None:
    lines = cli.dry_run_lines(
        _dry(p95_ms=41.0, cpu_ms_per_search=12.0, deployment_share=0.81, warnings=[])
    )
    assert "Rebuilt for dead rows about every 7 days" in lines
    assert "Search p95: 41 ms; CPU per search: 12 ms" in lines
    assert "Deployment share of loaded memory: 81%" in lines
    scan = cli.dry_run_lines(
        _dry("codes_first", partitions=0, parts=0, dead_row_rebuild_seconds=None, warnings=[])
    )
    assert not any("partitions" in line or "Rebuilt" in line for line in scan)
    assert scan[0].startswith("Loaded memory: ")


def test_set_default_names_the_method_it_resolves_to(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answers = [(200, _set_answer(True))]
    assert _run("set", "default") == 0
    assert server == [(SET, _body(method="default", dry_run=True))]
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "Dry run: nothing changed. documents whole namespace: default (hnsw)."


@pytest.mark.parametrize("changed", [True, False])
def test_apply_prints_the_scope_line_after_one_empty_line(
    server: _Server, capsys: pytest.CaptureFixture[str], changed: bool
) -> None:
    server.answers = [(200, _set_answer(True)), (200, _set_answer(False, changed=changed))]
    assert _run("set", "hnsw", "--apply") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Dry run: nothing changed. documents whole namespace: hnsw."
    verb = "Applied" if changed else "Unchanged"
    assert lines[-2:] == [
        "",
        f"{verb}: whole namespace: configured hnsw; serving codes_first; building 61%",
    ]
    assert "Pass --apply to set it." not in lines


@pytest.mark.parametrize(
    "argv",
    [("status",), ("set", "hnsw"), ("set", "hnsw", "--apply")],
    ids=["status", "set", "apply"],
)
def test_the_text_ends_with_the_notes_and_the_json_form_prints_none(
    server: _Server, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    """Fails when a command's text drops the field the server did not apply or the part
    the answer is missing, prints another standard output for an answer that carries
    them, or when `--json`, whose standard output is that answer, prints them as lines."""
    answer = _status() if argv[0] == "status" else _set_answer(True)
    server.answers = [(200, answer)]
    assert _run(*argv) == 0
    plain = capsys.readouterr()
    assert plain.out and plain.err == ""
    server.answers = [(200, answer | NOTED)]
    assert _run(*argv) == 0
    assert capsys.readouterr() == (plain.out, NOTES)
    assert _run(*argv, "--json") == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer | NOTED and printed.err == ""
