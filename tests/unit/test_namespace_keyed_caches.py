"""Process caches keyed by a namespace, a consumer or a caller's scope hold their entries
up to a cap and drop the least recently read one past it, so a process that serves many
namespaces neither grows without bound nor reads every live key again at once."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import grant_claims
from server.code.app.index import ingest_resolve
from server.core import ttl_cache
from server.core.ttl_cache import TtlCache
from server.memory.app import embedder_calibration, proposals, recall_credit
from server.memory.app.retrieval import key_axis, summaries
from server.settings import settings
from server.tracker.app import dupcheck, dupcheck_fit
from server.tracker.app import registry as tracker_registry
from server.tracker.store.source import qa_intel
from tests.unit.claims_fake import MemoryClaims
from tests.unit.code_fixtures import repo_config


class _CH:
    """Answers every read with nothing, and records the namespace (or consumer) it read."""

    def __init__(self) -> None:
        self.reads: list[str] = []

    def _note(self, params: dict[str, Any]) -> None:
        self.reads.append(params.get("ns") or params.get("ls_t0") or params["consumer"])

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._note(params)
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self._note(params)
        return None


Read = Callable[[str, _CH], Awaitable[Any]]
SITES: dict[str, tuple[TtlCache[Any, Any], Read]] = {
    "proposal policy": (
        proposals._POLICY_CACHE._cache,
        lambda ns, ch: proposals.policy_for("o", ns, ch=ch),
    ),
    "key reuse share": (
        key_axis._KEY_AXIS_AUTO,
        lambda ns, ch: key_axis.key_axis_auto("o", ns, ch=ch),
    ),
    "summary entities": (
        summaries._SUMMARY_ENTITY_CACHE,
        lambda ns, ch: summaries.summary_entities_present(ch, "o", [ns]),
    ),
    "consumer closer": (
        recall_credit._CLOSER_CACHE,
        lambda ns, ch: recall_credit.consumer_closed_loop("o", ns, ch=ch),
    ),
    "namespace calibration": (
        embedder_calibration._ns_calibrations,
        lambda ns, ch: embedder_calibration.get_namespace_calibration("o", ns),
    ),
}


@pytest.mark.parametrize("site", sorted(SITES))
async def test_past_its_cap_only_the_least_recently_read_key_reads_again(
    site: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache, read = SITES[site]
    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(cache, "_maxsize", 2)
    for ns in ("a", "b", "a", "c", "a", "c"):
        await read(ns, ch)
    assert ch.reads == ["a", "b", "c"]
    await read("b", ch)
    assert ch.reads == ["a", "b", "c", "b"]


async def test_past_its_cap_the_least_recently_read_fit_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []

    async def stored_fit(repo: Any, org: str, ns: str) -> dict[str, Any] | None:
        reads.append(ns)
        return {"weights": [1.0]}

    monkeypatch.setattr(dupcheck_fit, "stored_fit", stored_fit)
    monkeypatch.setattr(dupcheck_fit, "state_repo", lambda: None)
    monkeypatch.setattr(dupcheck._FIT_CACHE, "_maxsize", 2)
    for ns in ("a", "b", "a", "c", "a"):
        await dupcheck.cached_fit("o", ns)
    await dupcheck.cached_fit("o", "b")
    assert reads == ["a", "b", "c", "b"]


def _ask_as(monkeypatch: pytest.MonkeyPatch, subject: str) -> None:
    monkeypatch.setattr("server.auth.context.current_caller", lambda: (subject, "o"))


def test_recent_answers_are_kept_per_scope_and_the_cap_counts_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = "has over JSON dynamic subcolumns got slower"
    _ask_as(monkeypatch, "alice")
    dupcheck.remember_answer("o", "code-a", draft, "alice's answer")
    _ask_as(monkeypatch, "bob")
    dupcheck.remember_answer("o", "code-a", draft, "bob's answer")
    assert dupcheck.recent_answer("o", "code-a", draft, "") == "bob's answer"
    for n in range(dupcheck._RECENT_MAX + 10):  # one scope's answers past its own bound
        dupcheck.remember_answer("o", "code-a", f"draft{n} about slow merges", n)
    assert dupcheck.recent_answer("o", "code-a", "draft25 about slow merges", "") == 25
    assert dupcheck.recent_answer("o", "code-a", "draft10 about slow merges", "") == 10
    assert dupcheck.recent_answer("o", "code-a", "draft9 about slow merges", "") is None
    assert dupcheck.recent_answer("o", "code-a", draft, "") is None  # the scope's oldest
    _ask_as(monkeypatch, "alice")
    assert dupcheck.recent_answer("o", "code-a", draft, "") == "alice's answer"
    monkeypatch.setattr(dupcheck._RECENT, "_maxsize", 2)
    _ask_as(monkeypatch, "carol")
    dupcheck.remember_answer("o", "code-a", draft, "carol's answer")
    assert dupcheck.recent_answer("o", "code-a", draft, "") == "carol's answer"
    _ask_as(monkeypatch, "alice")
    assert dupcheck.recent_answer("o", "code-a", draft, "") == "alice's answer"
    _ask_as(monkeypatch, "bob")  # the least recently read scope
    assert dupcheck.recent_answer("o", "code-a", "draft25 about slow merges", "") is None


async def test_namespaces_ingested_side_by_side_keep_their_live_path_sets() -> None:
    """Two passes at once in one process, over repositories of 250,000 and 200,000 paths:
    each set is read once, and neither pass drops the other's."""
    reads: list[str] = []
    sizes = {"a": 250_000, "b": 200_000}

    class _Repo:
        async def live_path_set(self, org: str, ns: str) -> set[str]:
            reads.append(ns)
            return {f"{ns}/{i}.py" for i in range(sizes[ns])}

    for ns in ("a", "b", "a", "b"):
        await ingest_resolve._live_paths(_Repo(), "o", ns, SimpleNamespace(path=f"{ns}/new.py"))  # type: ignore[arg-type]
    assert reads == ["a", "b"]


async def test_a_reader_handed_the_live_set_needs_no_cache_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Python layout and the workspace registry come from the set their caller holds,
    so a set the cache has dropped costs a read again, never the file's roots or members."""
    texts = {
        "lib/setup.py": "from setuptools import setup\nsetup(name='lib')\n",
        "pnpm-workspace.yaml": "packages:\n  - packages/*\n",
        "packages/cli/package.json": '{"name": "cli"}',
    }

    async def text(_repo: Any, _org: str, _ns: str, path: str) -> str:
        return texts.get(path, "")

    monkeypatch.setattr(ingest_resolve, "_package_json_text", text)
    live = {*texts, "lib/pkg/mod.py"}
    assert ("o", "a") not in ingest_resolve._LIVE_PATHS_CACHE
    layout = await ingest_resolve._py_layout(None, "o", "a", live)  # type: ignore[arg-type]
    assert "lib" in layout.roots_for("lib/pkg/mod.py")
    registry = await ingest_resolve._workspace_registry(None, "o", "a", live)  # type: ignore[arg-type]
    assert registry == {"cli": "packages/cli"}
    assert await ingest_resolve._workspace_registry(None, "o", "b", None) == {}  # type: ignore[arg-type]


def _stub_listing_reads(
    monkeypatch: pytest.MonkeyPatch, entries: list[Any], states: dict[tuple[str, str], Any]
) -> list[str]:
    """Stubs the reads a listing of `entries` makes, with `states` as the batched state
    read; returns the list each computed status's namespace is appended to."""
    from server.code.api.models_status import CodeIndexStatusOutput
    from server.code.app import index_status
    from server.code.app import repos as listing
    from server.code.app.index import repo_registry
    from server.code.domain.index import repos
    from server.code.store import index as code_store

    keys = {(c.org, c.namespace): "open" for c in entries}
    computed: list[str] = []

    async def status(cfg: Any) -> CodeIndexStatusOutput:
        computed.append(cfg.namespace)
        return CodeIndexStatusOutput(
            org=cfg.org, namespace=cfg.namespace, repo=cfg.repo, branch=cfg.git_branch
        )

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return {}

    async def all_states(*_a: Any) -> dict[tuple[str, str], Any]:
        return states

    async def readable(*_a: Any) -> bool:
        return True

    async def directory(_auth: Any) -> Any:
        return listing._DirectoryState(keys, dict.fromkeys(keys, "code"), {}, {}, set())

    async def unbound() -> Any:
        return lambda _org, _ns: []

    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(repo_registry, "refresh_db_repos", nothing)
    monkeypatch.setattr(code_store.CodeRepo, "all_state_many", all_states)
    monkeypatch.setattr(listing, "_repo_directory_state", directory)
    monkeypatch.setattr(listing, "_listing_gate", readable)
    monkeypatch.setattr(listing, "_bound_trackers", unbound)
    monkeypatch.setattr(index_status, "_repo_status", status)
    monkeypatch.setattr(index_status, "_publish_status_snapshot", nothing)
    return computed


async def test_a_listing_of_more_repositories_than_the_status_cache_holds_computes_each_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the status cache's cap a listing computes each status once, not once for the
    warm-up and again for its row, and the next listing computes the two the cap dropped:
    its hits are read before a computation's put can drop them."""
    from server.code.api.models_repos import CodeReposInput
    from server.code.app import index_status
    from server.code.app import repos as listing

    entries = [repo_config(namespace=f"code-{i}", repo=f"acme/r{i}") for i in range(6)]
    names = [c.namespace for c in entries]
    computed = _stub_listing_reads(monkeypatch, entries, {})
    monkeypatch.setattr(index_status._status_cache, "_maxsize", 4)
    for dropped in (names, names[:2]):
        computed.clear()
        rows = await listing._code_repo_rows(CodeReposInput(org="o"), None)
        assert [r.namespace for r in rows] == names
        assert sorted(computed) == dropped


async def test_a_listing_row_shows_the_published_status_its_warm_up_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A status another process published within the TTL is the row's status: the
    listing computes none."""
    from server.code.api.models_repos import CodeReposInput
    from server.code.api.models_status import CodeIndexStatusOutput
    from server.code.app import index_status
    from server.code.app import repos as listing

    entries = [repo_config(namespace=f"code-{i}", repo=f"acme/r{i}") for i in range(3)]
    states = {
        (c.org, c.namespace): {
            index_status.STATUS_SNAPSHOT_KEY: {
                "value": CodeIndexStatusOutput(
                    org=c.org,
                    namespace=c.namespace,
                    repo=c.repo,
                    branch=c.git_branch,
                    git_head=f"head-{c.namespace}",
                    fast_tier_lag=7,
                    chunks_total=42,
                ).model_dump_json(),
                "updated_at": datetime.now(UTC),
            }
        }
        for c in entries
    }
    computed = _stub_listing_reads(monkeypatch, entries, states)
    rows = await listing._code_repo_rows(CodeReposInput(org="o"), None)
    assert computed == []
    assert [(r.namespace, r.git_head, r.fast_tier_lag, r.chunks_total) for r in rows] == [
        (c.namespace, f"head-{c.namespace}", 7, 42) for c in entries
    ]


async def test_the_ledger_reads_a_key_share_long_past_its_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"t": 1000.0}

    class _Share:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            return [{"reused_share": 0.5}]

    s = SimpleNamespace(
        memory_search_key_axis="auto",
        memory_search_key_axis_auto_reuse_share=0.08,
        memory_search_key_axis_auto_ttl_seconds=600,
    )
    monkeypatch.setattr(ttl_cache, "time", SimpleNamespace(monotonic=lambda: clock["t"]))
    assert await key_axis.key_axis_auto("o", "ns", ch=_Share(), settings_obj=s) is True
    clock["t"] += 86_400
    assert key_axis.key_axis_auto_cached("o", "ns", s) == (True, 0.5)


async def test_a_found_calibration_and_a_miss_keep_their_own_ttls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"t": 1000.0}
    reads: list[str] = []
    found = embedder_calibration.derive_thresholds(
        [0.7, 0.8, 0.9], [0.4, 0.5, 0.6], [0.1, 0.2], embedder_model="m"
    )

    class _Rows:
        async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
            reads.append(params["ns"])
            if params["ns"] != "found":
                return None
            return {**asdict(found), "embedder_model": embedder_calibration.shared_key("m")}

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Rows())
    monkeypatch.setattr(embedder_calibration, "_served_model", lambda: "m")
    for module in (ttl_cache, embedder_calibration):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock["t"]))
    monkeypatch.setattr(settings, "memory_calibration_namespace_ttl_s", 600.0)
    monkeypatch.setattr(settings, "memory_calibration_namespace_miss_ttl_s", 60.0)

    async def read_both() -> None:
        for ns in ("found", "missing"):
            await embedder_calibration.get_namespace_calibration("o", ns)

    await read_both()
    clock["t"] += 61
    await read_both()
    assert reads == ["found", "missing", "missing"]
    clock["t"] += 540  # 601 s after the first read
    await read_both()
    assert reads == ["found", "missing", "missing", "found", "missing"]


async def test_an_evicted_tracker_namespace_is_registered_again_from_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the cap a configured namespace leaves the registered set: the boot retry sees
    it pending, and registers it again with one directory read and no write."""
    reads: list[str] = []
    inserts: list[str] = []

    class _Directory:
        row: dict[str, Any] | None = None

        async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
            reads.append(params["ns"])
            return self.row

        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            inserts.extend(row["namespace"] for row in rows)

    monkeypatch.setattr(grant_claims, "take", MemoryClaims().take)
    monkeypatch.setattr(qa_intel, "configured", lambda: True)
    monkeypatch.setattr(
        "server.tracker.domain.namespaces.configured_namespaces",
        lambda: [SimpleNamespace(org="o", namespace="qa-p", restricted=False)],
    )
    monkeypatch.setattr(tracker_registry._DONE, "_maxsize", 2)
    directory = _Directory()
    assert await tracker_registry.ensure_configured_tracker_namespaces(ch=directory) == ["qa-p"]
    for ns in ("qa-x", "qa-y"):
        await tracker_registry.ensure_tracker_registered("o", ns, ch=directory)
    assert inserts == ["qa-p", "qa-x", "qa-y"]
    assert tracker_registry.configured_pending()
    directory.row = {"org": "o", "namespace": "qa-p", "classification": "standard"}
    reads.clear()
    assert await tracker_registry.ensure_configured_tracker_namespaces(ch=directory) == []
    assert reads == ["qa-p"]
    assert inserts == ["qa-p", "qa-x", "qa-y"]
    assert not tracker_registry.configured_pending()
