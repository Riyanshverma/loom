"""Every code.* answer that carries freshness takes it from the state reads of an entry
another Loom instance indexes, and every code table is classified by what keeps its rows
current for such an entry.

The op census walks the registered output models of the code.* ops for the fields that
carry freshness. Each op it matches is either called with a sample input over a fake store
whose state names a half-applied shipment, and must label its answer (a block stale with
`stale_reason: shipment_unfinished`, a verdict unknown for that reason, a commit waiting on
it, or a refusal naming it) where the same call over a settled state answers without it; or
it names why it reads no index row of such an entry. A new op or field fails until it is in
the table.
"""

from __future__ import annotations

import re
import typing
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from server.core import request_work
from tests.unit.ch_fake import RecordingCH
from tests.unit.code_paths_kit import COMMIT, NS, ORG, entry, serve_state

FRESHNESS_FIELDS = frozenset({"as_of", "presence", "ready", "searchable", "stale", "index_status"})
SETTLED = {"git_head": COMMIT, "index_shipment": "s1", "table_counts": '{"code_chunks": 4}'}
HALF = {**SETTLED, "index_shipment_unfinished": "s2"}
UNFINISHED = "shipment_unfinished"
# a second entry of the org, settled, for an answer across two namespaces
OTHER = "code-y"


@dataclass(frozen=True)
class Sample:
    """An input the op is called with, beside `org` and `namespace`, and what each case
    patches first (an inbox, a rollout gate) so the call reaches its index reads."""

    body: dict[str, Any] = field(default_factory=dict)
    prepare: Callable[[pytest.MonkeyPatch], None] | None = None
    # the index rows the store answers, by a fragment of the statement that reads them,
    # so the call over a settled state answers instead of refusing a missing path or name
    rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # an answer that labels the entry another way than the shared shapes below
    labelled: Callable[[dict[str, Any]], bool] | None = None


def _draftable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The draft gate open and the repository readable: what code.draft_doc checks before
    its index reads."""
    from server.code.app import draft_doc, repo_scope

    async def gate() -> None:
        return None

    async def readable(org: str, *, repo: str, namespace: str) -> Any:
        return repo_scope.ReadableRepository(repo_scope.Repository("r1", repo, NS), NS, entry())

    async def check(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(draft_doc, "_require_gate", gate)
    monkeypatch.setattr(repo_scope, "readable_repository", readable)
    monkeypatch.setattr(draft_doc.authz, "check_authorized", check)
    monkeypatch.setattr(draft_doc, "current_auth", lambda: None)


def _registered_inbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller may watch the inbox, the commit is known, and a ready watch is delivered
    (as `watches.deliver` posts its event)."""
    from server.code.app import coverage_watch, watches

    async def nothing(*_a: Any) -> None:
        return None

    async def full_sha(_cfg: Any, _commit: str) -> str:
        return COMMIT

    async def watch(org: str, ns: str, sha: str, inbox: str, _subject: str) -> Any:
        return SimpleNamespace(
            org=org, namespace=ns, commit_sha=sha, inbox=inbox, delivered_at=None
        )

    async def deliver(watch: Any, _coverage: dict[str, Any]) -> tuple[bool, Any]:
        return True, SimpleNamespace(**{**vars(watch), "delivered_at": datetime(2026, 12, 1)})

    monkeypatch.setattr(coverage_watch, "_authorize", nothing)
    monkeypatch.setattr(coverage_watch, "_full_sha", full_sha)
    monkeypatch.setattr(watches, "watch", watch)
    monkeypatch.setattr(watches, "deliver", deliver)


# A file `src/a.py` under `src/`, and its function `retry`.
FILE_ROWS = {
    "SELECT path, lang, module, blob_sha, loc": [
        {"path": "src/a.py", "lang": "python", "module": "src", "blob_sha": "7" * 40, "loc": 3}
    ]
}
DIRECTORY_ROWS = {
    "sum(files) OVER () AS scope_files": [
        {"key": "src", "files": 1, "scope_files": 1, "keys_total": 1}
    ]
}
_RETRY = {"tier": "treesitter", "qualified_name": "retry", "symbol_id": "s:retry"}
SYMBOL_ROWS = {
    "SELECT * FROM loom.code_symbols FINAL": [
        {
            **_RETRY,
            "name": "retry",
            "kind": "function",
            "path": "src/a.py",
            "start_line": 1,
            "end_line": 2,
        }
    ],
}


def _unsearchable(out: dict[str, Any]) -> bool:
    return [r["searchable"] for r in out["repos"] if r["namespace"] == NS] == [False]


def _group(monkeypatch: pytest.MonkeyPatch) -> None:
    """A repository group of both entries, readable by the caller."""
    from server.code.app import groups

    async def authorize(*_a: Any, **_k: Any) -> list[str]:
        return [NS, OTHER]

    monkeypatch.setattr(groups, "authorize", authorize)
    monkeypatch.setattr(groups, "lead_of", lambda *_a, **_k: NS)


SAMPLES: dict[str, Sample | tuple[Sample, ...] | str] = {
    "code.search": Sample({"query": "retry"}),
    "code.ask": Sample({"question": "how does retry work"}),
    "code.symbol": Sample({"name": "retry", "presence": True, "namespaces": [NS]}),
    "code.grep": Sample({"pattern": "retry"}),
    "code.read": Sample({"path": "src/a.py", "start_line": 1}),
    "code.tests_for": Sample({"facets": [{"kind": "env_var", "name": "RETRIES"}]}),
    "code.files": Sample({"glob": "*.py"}),
    "code.enclosing": Sample({"locations": ["src/a.py:3"]}),
    "code.outline": Sample({"path": "src/a.py"}),
    "code.verify_citations": Sample({"text": "see src/a.py:3"}),
    "code.index_status": Sample({"commit": COMMIT}),
    "code.coverage.watch": Sample({"commit": COMMIT, "inbox": "x"}, _registered_inbox),
    "code.repos": Sample(labelled=_unsearchable),
    "code.branch.diff": Sample({"against": OTHER}),
    "code.diagram": (
        Sample({"kind": "module"}, rows=DIRECTORY_ROWS),
        Sample({"kind": "service", "repo_group": "g"}, _group),
    ),
    "code.rename_plan": Sample({"name": "retry", "new_name": "retry2"}, rows=SYMBOL_ROWS),
    "code.draft_doc": Sample({"repo": "acme/x", "path": "src"}, _draftable, rows=FILE_ROWS),
    "code.edit_context": (
        "its output model is code.symbol's, whose `presence` only code.symbol's presence "
        "mode fills; code.edit_context never does"
    ),
    "code.backport_gaps": (
        "`stale` says the backport sweep of this deployment has not written the trunk's "
        "gap rows lately; it reads code_backport_gaps, no index row"
    ),
    "code.changed_paths": (
        "`as_of` is the commit the paths are listed up to, from git history; no index row "
        "is read, and the head it defaults to is the published one, which a shipment moves "
        "only at its end"
    ),
}


def _models(tp: Any, seen: set[type]) -> Iterator[type[BaseModel]]:
    for arg in typing.get_args(tp):
        yield from _models(arg, seen)
    if isinstance(tp, type) and issubclass(tp, BaseModel) and tp not in seen:
        seen.add(tp)
        yield tp
        for f in tp.model_fields.values():
            yield from _models(f.annotation, seen)


def _freshness_ops(operations: Any) -> list[str]:
    return sorted(
        op.name
        for op in operations
        if op.name.startswith("code.")
        and any(FRESHNESS_FIELDS & set(m.model_fields) for m in _models(op.output_model, set()))
    )


def test_every_freshness_op_is_in_the_census() -> None:
    from server.operations.registry import ALL_OPERATIONS

    assert _freshness_ops(ALL_OPERATIONS) == sorted(SAMPLES)


def _samples() -> list[tuple[str, Sample]]:
    out = []
    for name, sample in sorted(SAMPLES.items()):
        if isinstance(sample, Sample):
            out.append((name, sample))
        elif isinstance(sample, tuple):
            out += [(name, s) for s in sample]
    return out


def _labels(value: Any) -> bool:
    """Whether an answer, walked whole, labels a half-applied shipment."""
    from server.code.app.index.commit_coverage import SHIPMENT_UNFINISHED

    if isinstance(value, dict):
        if value.get("stale_reason") == UNFINISHED:
            return True
        if value.get("verdict") == "unknown" and value.get("reason") == UNFINISHED:
            return True
        if SHIPMENT_UNFINISHED in (value.get("waiting_on") or []):
            return True
        return any(_labels(v) for v in value.values())
    if isinstance(value, list):
        return any(_labels(v) for v in value)
    return False


async def _answer(
    name: str, sample: Sample, state: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> Any:
    """The op's answer, as a dict, or the error it raised."""
    from server.operations.registry import OPERATIONS_BY_NAME

    ch = serve_state(RecordingCH(strict=False), {NS: state, OTHER: SETTLED})
    for needle, rows in sample.rows.items():
        ch.on(needle, lambda _sql, _params, rows=rows: [dict(r) for r in rows])
    ch.install(monkeypatch)
    request_work.begin()
    op = OPERATIONS_BY_NAME[name]
    body = {"org": ORG, "namespace": NS, **sample.body}
    fields = op.input_model.model_fields
    try:
        out = await op.handler(op.input_model(**{k: v for k, v in body.items() if k in fields}))
    except Exception as err:  # noqa: BLE001 — a refusal is an answer here
        return err
    return out.model_dump()


def _labelled(sample: Sample, answer: Any) -> bool:
    if isinstance(answer, Exception):
        return getattr(answer, "extra", {}).get("reason") == UNFINISHED
    return _labels(answer) or (sample.labelled is not None and sample.labelled(answer))


def _two_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.domain.index import repos as index_repos
    from server.settings import settings

    entries = [entry(), entry(namespace=OTHER, repo="acme/y")]
    monkeypatch.setattr(index_repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(settings, "code_org", ORG)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "sample"), _samples())
async def test_freshness_comes_from_the_state_reads(
    name: str, sample: Sample, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_entries(monkeypatch)
    if sample.prepare is not None:
        sample.prepare(monkeypatch)
    half = await _answer(name, sample, HALF, monkeypatch)
    assert _labelled(sample, half), half
    settled = await _answer(name, sample, SETTLED, monkeypatch)
    # an answer, not a refusal: a sample that needs index rows names them (`Sample.rows`)
    assert not isinstance(settled, Exception), settled
    assert not _labelled(sample, settled), settled


# The census's own cases


class _PlantedIn(BaseModel):
    pass


class _PlantedOut(BaseModel):
    as_of: dict[str, Any] = {}


@dataclass
class _Planted:
    """An op that answers a block that never says stale."""

    name: str = "code.planted"
    output_model: type[BaseModel] = _PlantedOut
    input_model: type[BaseModel] = _PlantedIn

    async def handler(self, _inp: Any) -> _PlantedOut:
        return _PlantedOut(as_of={"commit": COMMIT, "stale": False, "status": "fresh"})


def test_the_census_sees_a_freshness_op_it_lacks() -> None:
    assert _freshness_ops([_Planted()]) == ["code.planted"]
    assert "code.planted" not in SAMPLES


@pytest.mark.asyncio
async def test_the_census_sees_an_answer_fresh_while_a_shipment_is_half_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    _two_entries(monkeypatch)
    monkeypatch.setitem(OPERATIONS_BY_NAME, "code.planted", _Planted())
    answer = await _answer("code.planted", Sample(), HALF, monkeypatch)
    assert answer["as_of"]["commit"] == COMMIT
    assert not _labelled(Sample(), answer)


# The tables: each `CREATE TABLE loom.code_*` of the schema, by what keeps its rows current
# for an entry another Loom instance indexes. A view writes a table already listed.

# the tables a shipment's apply writes
INDEX = {
    "code_files",
    "code_chunks",
    "code_symbols",
    "code_edges",
    "code_call_sites_unresolved",
    "code_caller_guards",
    "code_test_facets",
    "code_contract_facets",
}
# where a shipment's parts wait to be applied
STAGING = {"code_paths_batches", "code_paths_parts", "code_scip_batches", "code_scip_parts"}
# derived from index rows or cached: the identity a row is keyed by, or what rebuilds it
DERIVED = {
    "code_search_memo": "keyed by the head and the shipment applied last (`AsOfAcross.applied`)",
    "code_commit_cache": "keyed by the head and the shipment applied last (`kept_under`)",
    "code_answers": "checked against the hashes of the chunks it cites on every hit; an "
    "abstention is keyed by the head and the shipment applied last",
    "code_context_packs": "keyed by the PR and its inputs' hash",
    "code_review_briefs": "keyed by the PR and its merge commit",
    "code_summaries": "keyed by the scope and its inputs' hash",
    "code_term_df": "rebuilt hourly by `code_term_df_refresh`; a ranking weight",
    "code_term_freq": "filled by a materialized view from each chunk insert, an apply's too",
    "code_doc_stats": "filled by a materialized view from each chunk insert, an apply's too",
    "code_symbol_ids": "filled by a materialized view from each symbol insert, an apply's too",
    "code_symbol_names": "filled by a materialized view from each symbol insert, an apply's too",
    "code_chunks_prefix": "the vector twin of code_chunks, keyed by chunk id",
    "code_test_map": "the graph-stats pass's rollup over index rows; a ranking weight",
    "code_symbol_stats": "the graph-stats pass's rollup over index rows; a ranking weight",
    "code_unit_risk": "the graph-stats pass's rollup over index rows; a ranking weight",
    "code_coverage_files": "per-test coverage runs a CI import writes, keyed by path",
    "code_backport_gaps": "the backport sweep's verdicts; code.backport_gaps' `stale` is its age",
    "code_repair_done": "the tombstones a repair of an entry indexed here wrote, by head",
    "code_registrations": "read from the source by a pass of an entry indexed here; an entry "
    "indexed elsewhere has no rows",
    "code_hnsw": "`code_vector_index`'s copies of the vectors of code_chunks and of "
    "code_summaries' file cards; the graph only proposes keys, and the base table's read "
    "serves the rows",
    "code_hnsw_staging": "a build's partitions before they replace `code_hnsw`'s",
}
# no freshness-bearing answer reads them as index rows
UNREAD = {
    "code_index_state": "the state itself, read before and after (`shipments.Round`)",
    "code_repos": "the registry of entries",
    "code_repo_groups": "the registry of repository groups",
    "code_repo_audience": "the audiences each repository is served to, an access setting",
    "code_coverage_watches": "watch registrations; readiness is the state read's",
    "code_gh_items": "issues and PRs mirrored from the forge",
    "code_pr_history": "merged PRs mirrored from the forge",
    "code_pr_reviews": "review comments of merged PRs, from the forge",
    "code_pr_decision_reads": "merged PR descriptions queued for read-back",
    "code_hook_events": "coding-agent hook events",
    "code_run_links": "links from agent runs to answers given",
    "code_search_outcome": "the outcomes callers report for answers given",
    "code_search_trace": "the trace of answers given",
    "code_unit_signal": "outcome counters per unit, from code.outcome",
    "code_vector_state": "the code class's index state per namespace: its search method, "
    "reset requests and graph build",
}


def _code_tables() -> set[str]:
    schema = Path(__file__).resolve().parents[2] / "schemas" / "schema.sql"
    return set(re.findall(r"CREATE TABLE IF NOT EXISTS loom\.(code_\w+)", schema.read_text()))


def test_every_code_table_is_classified() -> None:
    groups = [INDEX, STAGING, set(DERIVED), set(UNREAD)]
    classified = set().union(*groups)
    assert sum(len(g) for g in groups) == len(classified)  # each in one group
    assert sorted(_code_tables() - classified) == []
    assert sorted(classified - _code_tables()) == []
