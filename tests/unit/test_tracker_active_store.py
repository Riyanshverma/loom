"""The store a tracker binding reads is the one its registry row names now: read by the
binding's key at most a second old, so a switch made on any replica is served from the
next request, whatever store this process's snapshot of the registry names. A read never
falls back to the store the snapshot names when the row cannot be read or the two still
disagree after both are read again."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

import tests.unit._tracker_loom as tl
from server.core import ttl_cache
from server.settings import settings
from server.tracker.app import loom_gate, registry_sources
from server.tracker.app import source as app_source
from server.tracker.domain import sources, store_loom
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.namespaces import tracker_namespace
from server.tracker.domain.sources import DbSource
from server.tracker.store.source import TrackerSource, base, qa_intel
from tests.unit._tracker_config import tracker_credentials_json, tracker_sources_json

SPEC = store_loom.default_spec(tl.READ)


def _external() -> DbSource:
    """The binding's row on an external database."""
    return dataclasses.replace(
        tl.loom_row(),
        host="db.example.com",
        port=8443,
        database="team_db",
        user="ro",
        store="external",
        store_spec_json="",
    )


def _switched() -> DbSource:
    """The same binding switched to Loom's store, keeping its external database."""
    return dataclasses.replace(_external(), store="loom", store_spec_json=SPEC.stored)


def _with_repos(s: DbSource, repo: str) -> DbSource:
    """`s` whose one tracker namespace lists `repo`."""
    entry = {"repos": [repo], "restricted": False, "join_policy": ""}
    return dataclasses.replace(s, namespaces={tl.NAMESPACE: entry})


def _stored(s: DbSource) -> dict[str, Any]:
    """`s` as the registry's read of active rows returns it."""
    return {
        "org": s.org,
        "name": s.name,
        "host": s.host,
        "port": s.port,
        "secure": s.secure,
        "database": s.database,
        "user": s.user,
        "password_enc": "",
        "namespaces_json": json.dumps(s.namespaces),
        "created_by": "",
        "mapping_json": s.mapping_json,
        "created_at": None,
        "store": s.store,
        "store_spec": s.store_spec_json,
    }


@dataclasses.dataclass
class Registry:
    """The registry table: `row` is what a read by the binding's key finds now, `listed`
    what a read of every active row returns (a replica that lags may list an older row)."""

    row: DbSource | None
    active: bool = True
    listed: list[DbSource] | None = None
    fail_point: bool = False
    fail_list: bool = False
    point_reads: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    refreshes: list[bool] = dataclasses.field(default_factory=list)
    external: list[str] = dataclasses.field(default_factory=list)
    loom: list[str] = dataclasses.field(default_factory=list)
    params: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        assert "FROM loom.qa_sources FINAL" in sql and params is not None
        self.point_reads.append(params)
        if self.fail_point:
            raise ConnectionError("unreachable")
        row = self.row
        if row is None or (params["org"], params["name"]) != (row.org, row.name):
            return None
        return {"store": row.store, "store_spec": row.store_spec_json, "active": self.active}


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Registry:
    """The app's gate over a registry whose snapshot holds the binding on an external
    database; `registry.row` is its row now. External reads, Loom's store reads, the
    parameters of both and the snapshot's reads are recorded."""
    reg = Registry(row=_external())
    tl.bind(monkeypatch, _external())
    tl.reach(monkeypatch, {"team": True})
    monkeypatch.setattr(base, "_gate", app_source._AppGate())
    monkeypatch.setattr("server.core.ch.get_client", lambda: reg)

    real_refresh = registry_sources.refresh_db_sources

    async def refresh(*, force: bool = False, ch: Any | None = None) -> Any:
        reg.refreshes.append(force)
        return await real_refresh(force=force, ch=ch)

    async def read_rows(client: Any) -> list[dict[str, Any]]:
        if reg.fail_list:
            raise ConnectionError("unreachable")
        listed = reg.listed if reg.listed is not None else [reg.row] if reg.row else []
        return [_stored(s) for s in listed]

    async def external_rows(sql: str, params: Any, **kw: Any) -> list[dict[str, Any]]:
        reg.external.append(sql)
        reg.params.append(params)
        return [{"n": 1, "newest": ""}]

    async def loom_rows(sql: str, params: Any, **kw: Any) -> list[dict[str, Any]]:
        reg.loom.append(sql)
        reg.params.append(params)
        return [{"n": 2, "newest": ""}]

    async def no_contract(cfg: Any) -> None:
        return None

    monkeypatch.setattr(registry_sources, "refresh_db_sources", refresh)
    monkeypatch.setattr(registry_sources, "_read_rows", read_rows)
    monkeypatch.setattr(qa_intel, "query_rows", external_rows)
    monkeypatch.setattr(loom_gate, "query_rows", loom_rows)
    monkeypatch.setattr("server.tracker.app.contract.ensure", no_contract)
    yield reg
    registry_sources.reset_for_tests()
    sources.reset_for_tests()


def _source() -> TrackerSource:
    return TrackerSource(tl.ORG, tl.NAMESPACE)


async def test_the_store_is_read_once_a_second_and_again_once_forgotten(registry) -> None:
    first = await registry_sources.active_store(tl.ORG, tl.NAME)
    assert await registry_sources.active_store(tl.ORG, tl.NAME) == first
    assert first == registry_sources.ActiveStore("external", "", True)
    assert len(registry.point_reads) == 1
    registry.row = _switched()
    registry_sources.forget_active(tl.ORG, tl.NAME)
    again = await registry_sources.active_store(tl.ORG, tl.NAME)
    assert again is not None and again.store == "loom" and len(registry.point_reads) == 2


async def test_a_forget_during_the_read_keeps_nothing(registry, monkeypatch) -> None:
    answer = registry.query_one

    async def forgotten_meanwhile(sql: str, params: dict[str, Any] | None = None) -> Any:
        registry_sources.forget_active(tl.ORG, tl.NAME)  # a write of the row landed
        return await answer(sql, params)

    monkeypatch.setattr(registry, "query_one", forgotten_meanwhile)
    await registry_sources.active_store(tl.ORG, tl.NAME)
    await registry_sources.active_store(tl.ORG, tl.NAME)
    assert len(registry.point_reads) == 2


async def test_the_second_a_row_is_kept_counts_from_when_its_read_began(
    registry, monkeypatch
) -> None:
    """A read that answers 0.6 s after it began is kept 0.4 s more, and one slower than a
    second not at all: no store is served more than a second after it was read."""
    clock = [100.0]
    monkeypatch.setattr(registry_sources, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(ttl_cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    answer = registry.query_one
    took = [0.6]

    async def slow(sql: str, params: dict[str, Any] | None = None) -> Any:
        clock[0] += took[0]
        return await answer(sql, params)

    monkeypatch.setattr(registry, "query_one", slow)
    await registry_sources.active_store(tl.ORG, tl.NAME)
    clock[0] += 0.3
    await registry_sources.active_store(tl.ORG, tl.NAME)
    assert len(registry.point_reads) == 1
    clock[0] += 0.2  # 1.1 s after the read began
    took[0] = 1.2
    await registry_sources.active_store(tl.ORG, tl.NAME)
    await registry_sources.active_store(tl.ORG, tl.NAME)
    assert len(registry.point_reads) == 3


async def test_requests_that_miss_together_share_one_read(registry, monkeypatch) -> None:
    """A burst of requests while the kept store is expired sends one read; a request after
    a write of the row (`forget_active`) sends its own rather than join one from before."""
    answer = registry.query_one
    held = asyncio.Event()

    async def answered_later(sql: str, params: dict[str, Any] | None = None) -> Any:
        await held.wait()
        return await answer(sql, params)

    monkeypatch.setattr(registry, "query_one", answered_later)
    burst = [asyncio.create_task(registry_sources.active_store(tl.ORG, tl.NAME)) for _ in range(3)]
    await asyncio.sleep(0)
    registry_sources.forget_active(tl.ORG, tl.NAME)
    after_write = asyncio.create_task(registry_sources.active_store(tl.ORG, tl.NAME))
    await asyncio.sleep(0)
    held.set()
    got = await asyncio.gather(*burst, after_write)
    assert set(got) == {registry_sources.ActiveStore("external", "", True)}
    assert len(registry.point_reads) == 2


async def test_requests_that_see_one_switch_together_share_one_refresh(
    registry, monkeypatch
) -> None:
    """A burst of requests on a replica whose snapshot predates a switch reads the row again
    once and the registry once, not once per request; a request after a write of the row
    reconciles on its own rather than join one from before."""
    registry.row = _switched()
    recorded = registry_sources.refresh_db_sources
    reached, held = asyncio.Event(), asyncio.Event()

    async def refresh_held(*, force: bool = False, ch: Any | None = None) -> Any:
        reached.set()
        await held.wait()
        return await recorded(force=force, ch=ch)

    monkeypatch.setattr(registry_sources, "refresh_db_sources", refresh_held)

    def reconcile() -> asyncio.Task[Any]:
        return asyncio.create_task(
            registry_sources.reconciled_store(tl.ORG, tl.NAME, "external", None)
        )

    burst = [reconcile() for _ in range(3)]
    await asyncio.wait_for(reached.wait(), 1)
    assert len(registry.point_reads) == 2  # the burst's first read, then one past it
    reached.clear()
    registry_sources.forget_active(tl.ORG, tl.NAME)
    after_write = reconcile()
    await asyncio.wait_for(reached.wait(), 1)
    held.set()
    got = await asyncio.gather(*burst, after_write)
    assert {row for row, _ in got} == {
        registry_sources.ActiveStore("loom", _switched().store_spec_json, True)
    }
    assert all(refreshed for _, refreshed in got)
    assert len(registry.point_reads) == 4 and registry.refreshes == [True, True]


def test_the_snapshot_by_name_holds_the_row_find_finds(registry, monkeypatch) -> None:
    first = _external()
    other_org = dataclasses.replace(first, org="org-b")
    registry_sources.reset_for_tests([other_org, first, _switched()])
    held = registry_sources.by_name()
    assert held == {(tl.ORG, tl.NAME): first, ("org-b", tl.NAME): other_org}
    assert held[(tl.ORG, tl.NAME)] is registry_sources.find(tl.ORG, tl.NAME)
    monkeypatch.setattr(settings, "tracker_self_service_enabled", False)
    assert registry_sources.by_name() == {}


async def test_a_binding_is_read_by_the_name_its_org_knows_it_by(registry) -> None:
    assert sources.key_name(sources.registry_key("org-a", "tracker-x")) == "tracker-x"
    await _source().item_counts(tl.ORG, tl.NAMESPACE)
    assert registry.point_reads == [{"org": tl.ORG, "name": tl.NAME}]


async def test_a_failed_read_of_the_row_refuses_and_is_read_again_next_time(registry) -> None:
    registry.fail_point = True
    with pytest.raises(TrackerUnavailable, match="could not be read"):
        await _source().item_counts(tl.ORG, tl.NAMESPACE)
    assert registry.external == [] and registry.loom == [] and registry.refreshes == []
    registry.fail_point = False
    await _source().item_counts(tl.ORG, tl.NAMESPACE)
    assert len(registry.point_reads) == 2 and len(registry.external) == 2


@pytest.mark.parametrize("row", ["retired", "missing"])
async def test_a_retired_or_missing_row_is_no_configured_namespace(registry, row: str) -> None:
    if row == "retired":
        registry.active = False
    else:
        registry.row = None
    with pytest.raises(TrackerUnavailable, match="is not a configured tracker namespace"):
        await _source().item_counts(tl.ORG, tl.NAMESPACE)
    assert registry.external == [] and registry.refreshes == []


async def test_a_binding_the_snapshot_no_longer_holds_reads_its_row(registry) -> None:
    """A request whose namespace came from a snapshot that held the binding reads its row
    after a later snapshot dropped it: a binding retired on another replica serves nothing,
    whatever store it read."""
    registry_sources.reset_for_tests([_switched()])
    registry.row = _switched()
    s = _source()
    registry_sources.reset_for_tests([])  # a refresh dropped the retired binding
    registry.active = False
    assert s.cfg is not None and sources.source_origin(s.cfg.source) == ""
    with pytest.raises(TrackerUnavailable, match="is not a configured tracker namespace"):
        await s.item_counts(tl.ORG, tl.NAMESPACE)
    assert registry.point_reads == [{"org": tl.ORG, "name": tl.NAME}]
    assert registry.external == [] and registry.loom == []


async def test_an_operator_source_reads_no_row(registry, monkeypatch) -> None:
    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        tracker_sources_json({tl.REPO: "operator-ns"}, org=tl.ORG),
    )
    monkeypatch.setattr(settings, "tracker_credentials_json", tracker_credentials_json())
    sources.reset_for_tests()
    cfg = tracker_namespace(tl.ORG, "operator-ns")
    assert cfg is not None and sources.source_origin(cfg.source) == "config"
    assert await app_source._AppGate().active_binding(cfg) is cfg
    assert registry.point_reads == []


async def test_an_operator_entry_on_the_unconfigured_default_source_reads_no_row(
    registry, monkeypatch
) -> None:
    """An operator namespace entry that names the default source, with no such source
    configured, keeps its own refusal: no registry row of that name binds it, even one on
    Loom's store that this snapshot does not hold."""
    default = sources.DEFAULT_SOURCE
    entry = {"org": tl.ORG, "source": default, "repos": [tl.REPO]}
    monkeypatch.setattr(
        settings, "tracker_sources_json", json.dumps({"namespaces": {"operator-ns": entry}})
    )
    sources.reset_for_tests()
    registry.row = dataclasses.replace(_switched(), name=default)
    cfg = tracker_namespace(tl.ORG, "operator-ns")
    assert cfg is not None and cfg.source == default and sources.source_origin(default) == ""
    assert await app_source._AppGate().active_binding(cfg) is cfg
    with pytest.raises(TrackerUnavailable, match=f"tracker credential '{default}' is not"):
        await TrackerSource(tl.ORG, "operator-ns").item_counts(tl.ORG, "operator-ns")
    assert registry.point_reads == [] and registry.loom == [] and registry.refreshes == []


async def test_a_switch_to_loom_is_served_on_the_next_request(registry) -> None:
    registry.row = _switched()
    first = _source()
    assert first.db == "team_db" and not first.on_loom  # the snapshot's word
    await first.item_counts(tl.ORG, tl.NAMESPACE)
    assert registry.refreshes == [True]
    assert first.on_loom and first.db == store_loom.LOOM_STORE_DB
    assert first.cfg is not None and first.cfg.store_spec == SPEC
    # each statement named the external database when formatted, and read Loom's store
    assert registry.external == [] and len(registry.loom) == 2
    assert not any("team_db" in sql for sql in registry.loom)
    await _source().item_counts(tl.ORG, tl.NAMESPACE)
    assert registry.refreshes == [True] and len(registry.point_reads) == 2


async def test_a_switch_back_is_served_on_the_next_request(registry) -> None:
    registry_sources.reset_for_tests([_switched()])
    registry.row = _external()
    s = _source()
    assert s.on_loom
    assert not await s.reads_loom()
    assert registry.refreshes == [True] and s.db == "team_db"
    await s.item_counts(tl.ORG, tl.NAMESPACE)
    assert registry.loom == [] and len(registry.external) == 2
    assert all("team_db.github_" in sql for sql in registry.external)
    assert not any(store_loom.LOOM_STORE_DB in sql for sql in registry.external)
    await _source().item_counts(tl.ORG, tl.NAMESPACE)
    assert registry.refreshes == [True]


async def test_a_snapshot_that_cannot_be_read_again_reaches_no_external_database(
    registry,
) -> None:
    registry_sources.reset_for_tests([_switched()])
    registry.row, registry.fail_list = _external(), True
    with pytest.raises(TrackerUnavailable, match="could not be read"):
        await _source().item_counts(tl.ORG, tl.NAMESPACE)
    assert registry.refreshes == [True]
    assert registry.external == [] and registry.loom == []


_SKIPPED_ON_LOOM = {
    "open_issues_naming": lambda s: s.open_issues_naming(tl.ORG, tl.NAMESPACE, ["parse"]),
    "cause_statements": lambda s: s.cause_statements(tl.ORG, tl.NAMESPACE, [7], since="2026"),
    "error_name_codes": lambda s: s.error_name_codes(tl.ORG, tl.NAMESPACE),
    "token_stats": lambda s: s.token_stats(tl.ORG, tl.NAMESPACE),
    "similar_lexical": lambda s: s.similar_lexical(
        tl.ORG,
        tl.NAMESPACE,
        kind="issue",
        terms=["parse"],
        idf=[1.0],
        avg_title_len=8.0,
        avg_body_len=80.0,
        before=None,
    ),
    "similar_frames": lambda s: s.similar_frames(
        tl.ORG, tl.NAMESPACE, kind="issue", frame_tokens=["parse"], paths=[], before=None
    ),
}


@pytest.mark.parametrize("reader", sorted(_SKIPPED_ON_LOOM))
async def test_a_reader_that_skips_loom_s_store_decides_by_the_binding(
    registry, reader: str
) -> None:
    """A reader that answers nothing over Loom's store, where it would scan every body,
    decides by the store the binding reads now, not by a snapshot that predates a switch."""
    registry.row = _switched()
    assert not await _SKIPPED_ON_LOOM[reader](_source())
    assert registry.refreshes == [True]
    assert registry.external == [] and registry.loom == []


@pytest.mark.parametrize("refusal", ["retired", "unread"])
@pytest.mark.parametrize("reader", sorted(_SKIPPED_ON_LOOM))
async def test_a_reader_that_skips_loom_s_store_refuses_a_binding_that_refuses(
    registry, reader: str, refusal: str
) -> None:
    """A binding retired on another replica, or whose row cannot be read, refuses such a
    reader as it refuses any read, even while the snapshot names Loom's store: never an
    empty answer that looks like one of Loom's store."""
    registry_sources.reset_for_tests([_switched()])
    registry.row = _switched()
    registry.active, registry.fail_point = refusal == "unread", refusal == "unread"
    match = "could not be read" if refusal == "unread" else "not a configured tracker namespace"
    with pytest.raises(TrackerUnavailable, match=match):
        await _SKIPPED_ON_LOOM[reader](_source())
    assert registry.external == [] and registry.loom == []


_NOTHING_ASKED = {
    "items_by_number": lambda s: s.items_by_number(tl.ORG, tl.NAMESPACE, []),
    "issue_text": lambda s: s.issue_text(tl.ORG, tl.NAMESPACE, 0),
    "pr_files": lambda s: s.pr_files(tl.ORG, tl.NAMESPACE, [0]),
    "prs_touching_paths": lambda s: s.prs_touching_paths(tl.ORG, tl.NAMESPACE, [" "]),
    "embed_window_keys": lambda s: s.embed_window_keys(
        tl.ORG, tl.NAMESPACE, kind="commit", closed_days=30
    ),
    "similar_lexical": lambda s: s.similar_lexical(
        tl.ORG,
        tl.NAMESPACE,
        kind="issue",
        terms=[],
        idf=[],
        avg_title_len=8.0,
        avg_body_len=80.0,
        before=None,
    ),
}


@pytest.mark.parametrize("reader", sorted(_NOTHING_ASKED))
async def test_a_reader_asked_for_nothing_reads_no_binding(registry, reader: str) -> None:
    """A reader whose input names nothing to read answers empty before it binds the store."""
    registry.row = _switched()
    assert not await _NOTHING_ASKED[reader](_source())
    assert registry.point_reads == [] and registry.refreshes == []


async def test_a_reader_names_refs_by_the_repositories_of_the_binding_it_bound(
    registry, monkeypatch
) -> None:
    """A reader that names refs before its first read names them as the binding it bound
    spells its repositories: after a switch to Loom's store, as Loom's addresses do, not as
    the external row of a snapshot that predates the switch."""
    registry_sources.reset_for_tests([_with_repos(_external(), "Acme/Widgets")])
    registry.row = _with_repos(_switched(), "acme/widgets")
    named: list[list[str]] = []

    async def loom_duplicates(refs: list[str], limit: int) -> list[dict[str, Any]]:
        named.append(refs)
        return []

    s = _source()
    monkeypatch.setattr(s, "_loom_duplicates", loom_duplicates)
    assert s.cfg is not None and s.cfg.repos == ("Acme/Widgets",)  # the snapshot's word
    assert await s.duplicates_of(tl.ORG, tl.NAMESPACE, number=7) == []
    assert named == [["acme/widgets#7"]] and registry.refreshes == [True]


_NAMING = {
    "items_by_number": (
        lambda s: s.items_by_number(tl.ORG, tl.NAMESPACE, [7]),
        "refs",
        "{repo}#7",
    ),
    "release_items": (lambda s: s.release_items(tl.ORG, tl.NAMESPACE, "26.1"), "repos", "{repo}"),
}


@pytest.mark.parametrize("reader", sorted(_NAMING))
@pytest.mark.parametrize("to_loom", [True, False], ids=["to-loom", "back"])
async def test_a_reader_binds_before_it_names_the_namespace_s_repositories(
    registry, reader: str, to_loom: bool
) -> None:
    """A reader that names the namespace's repositories in its statement names them as the
    store a switch bound spells them, both ways, on a replica whose snapshot predates the
    switch: the spelling the store left behind matches no item of the one it reads now."""
    on_database = _with_repos(_external(), "Acme/Widgets")
    on_loom = _with_repos(_switched(), "acme/widgets")
    snapshot, now = (on_database, on_loom) if to_loom else (on_loom, on_database)
    registry_sources.reset_for_tests([snapshot])
    registry.row = now
    read, param, spelled = _NAMING[reader]
    await read(_source())
    repo = now.namespaces[tl.NAMESPACE]["repos"][0]
    want = spelled.format(repo=repo)
    assert registry.params and all(p[param] == [want] for p in registry.params)
    assert registry.refreshes == [True]
    served, left = (
        (registry.loom, registry.external) if to_loom else (registry.external, registry.loom)
    )
    assert served and left == []


_CHECKS_FROM = "remoteSecure('ci.example.com', 'default', 'checks', 'ro', 'pw')"


@pytest.mark.parametrize("to_loom", [True, False], ids=["to-loom", "back"])
async def test_a_test_s_ci_history_is_that_of_the_store_the_binding_reads_now(
    registry, monkeypatch, to_loom: bool
) -> None:
    """The CI history a test's signal reads is chosen after binding the store, on a replica
    whose snapshot predates a switch: Loom's store, whose spec derives no `checks` table,
    has none and never runs the operator's FROM clause; the external database switched
    back to reads the operator's."""
    monkeypatch.setattr(settings, "tracker_checks_from", _CHECKS_FROM)
    monkeypatch.setattr(settings, "tracker_checks_repo", "")
    snapshot, now = (_external(), _switched()) if to_loom else (_switched(), _external())
    registry_sources.reset_for_tests([snapshot])
    registry.row = now
    s = _source()
    read = s.test_history(tl.ORG, tl.NAMESPACE, "00001_switch", since=datetime(2026, 9, 1))
    if to_loom:
        with pytest.raises(TrackerUnavailable, match="no CI checks history configured"):
            await read
        assert registry.external == [] and await s.checks_source() == ""
    else:
        assert await read is None  # the database's row holds no run
        assert len(registry.external) == 1 and f"FROM {_CHECKS_FROM}" in registry.external[0]
        label = "remoteSecure('ci.example.com', 'default', 'checks', ...)"
        assert await s.checks_source() == label
    assert registry.loom == [] and registry.refreshes == [True]


async def test_a_stale_kept_store_is_read_again_before_the_snapshot(registry) -> None:
    registry_sources.reset_for_tests([_switched()])
    registry.row = _external()
    await registry_sources.active_store(tl.ORG, tl.NAME)  # kept: external
    registry.row = _switched()  # switched back on another replica within the second
    await _source().item_counts(tl.ORG, tl.NAMESPACE)
    assert len(registry.point_reads) == 2 and registry.refreshes == []
    assert len(registry.loom) == 2 and registry.external == []


async def test_a_spec_change_on_another_replica_is_served_with_its_spelling(
    registry, monkeypatch
) -> None:
    """A spec change made on another replica, to kinds that keep containers as given, is a
    disagreement as a switch is: the snapshot's repositories are spelled for the spec the
    binding left, so the registry is read again once, and the read names them as the row
    now spells them, under its spec."""
    tl.tickets_keep_case(monkeypatch)
    kept_case = store_loom.filled(store_loom.StoreSpec.model_validate(tl.TICKETS_SPEC))
    registry_sources.reset_for_tests([_with_repos(_switched(), "acme/widgets")])
    registry.row = dataclasses.replace(
        _with_repos(_switched(), "Acme/Widgets"), store_spec_json=kept_case.stored
    )
    s = _source()
    await s.items_by_number(tl.ORG, tl.NAMESPACE, [7])
    assert registry.refreshes == [True]
    assert s.cfg is not None and s.cfg.store_spec == kept_case
    assert registry.params and all(p["refs"] == ["Acme/Widgets#7"] for p in registry.params)
    await _source().items_by_number(tl.ORG, tl.NAMESPACE, [7])
    assert registry.refreshes == [True]  # the snapshot agrees with the row now


async def test_a_row_and_a_snapshot_that_still_disagree_refuse(registry) -> None:
    # the row names Loom's store; the registry's listing lags on the external row
    registry.row, registry.listed = _switched(), [_external()]
    with pytest.raises(TrackerUnavailable, match="could not be read"):
        await _source().item_counts(tl.ORG, tl.NAMESPACE)
    assert len(registry.point_reads) == 2 and registry.refreshes == [True]
    assert registry.external == [] and registry.loom == []


def test_a_statement_is_moved_to_the_bound_database_by_its_qualified_names() -> None:
    sql = (
        "SELECT * FROM loom_store.github_issues FINAL"
        " JOIN x_loom_store.edges ON 1 JOIN other.loom_store.t ON 1"
        " WHERE id IN (SELECT id FROM loom_store.github_prs)"
    )
    assert base._in_database(sql, "loom_store", "team_db") == (
        "SELECT * FROM team_db.github_issues FINAL"
        " JOIN x_loom_store.edges ON 1 JOIN other.loom_store.t ON 1"
        " WHERE id IN (SELECT id FROM team_db.github_prs)"
    )


def test_a_database_named_as_an_alias_moves_its_tables_and_leaves_the_aliased_columns() -> None:
    sql = (
        "SELECT e.to_id, p.source_id FROM e.edges AS e"
        " INNER JOIN (SELECT * FROM e.github_prs FINAL) AS p ON p.id = e.from_id"
    )
    assert base._in_database(sql, "e", store_loom.LOOM_STORE_DB) == (
        "SELECT e.to_id, p.source_id FROM loom_store.edges AS e"
        " INNER JOIN (SELECT * FROM loom_store.github_prs FINAL) AS p ON p.id = e.from_id"
    )


async def test_a_reader_picks_its_path_from_the_binding_without_reading_the_store(
    registry, monkeypatch
) -> None:
    """Which store the binding reads is the point read of its row alone: no contract check
    reaches the external database before the reader's own first read."""
    checked: list[Any] = []

    async def contract(cfg: Any) -> None:
        checked.append(cfg)

    monkeypatch.setattr("server.tracker.app.contract.ensure", contract)
    s = _source()
    assert not await s.reads_loom()
    assert len(registry.point_reads) == 1
    assert checked == [] and registry.external == []
    await s.item_counts(tl.ORG, tl.NAMESPACE)
    assert checked and len(registry.point_reads) == 1  # the read checks; one point read


async def test_the_admission_check_of_a_leg_does_not_admit_an_external_binding(
    registry, monkeypatch
) -> None:
    """Fails when `admitted_on_loom` admits a binding on an external database, which its
    own first read admits: it answers False, and the gate is asked for neither the contract
    check nor the classification of the binding's restricted namespace."""
    asked: list[str] = []

    class _Asked(app_source._AppGate):
        async def ensure_contract(self, cfg: Any) -> None:
            asked.append("contract")

        async def is_restricted(self, org: str, namespace: str) -> bool:
            asked.append("classification")
            return True

    monkeypatch.setattr(base, "_gate", _Asked())
    # restricted, so an admission would ask for the namespace's classification too
    row = dataclasses.replace(_external(), namespaces=tl.loom_row(restricted=True).namespaces)
    registry.row = row
    registry_sources.reset_for_tests([row])
    s = _source()
    assert s.cfg is not None and s.cfg.restricted and not s.on_loom
    assert not await s.admitted_on_loom()
    assert asked == [] and registry.external == [] and registry.loom == []


async def test_a_statement_formatted_before_the_binding_compares_both_id_forms(registry) -> None:
    """Before `_bind` the snapshot's contract report may belong to the store a switch left,
    so an edge end is compared under both of its forms; once bound, under the report's."""
    from server.tracker.domain import contract as rc
    from server.tracker.store.source import contract_reports

    contract_reports.mark_for_tests(
        sources.registry_key(tl.ORG, tl.NAME),
        rc.ContractReport(
            source=tl.NAME, database="team_db", missing_columns={"github_issues": ["upstream_id"]}
        ),
    )
    s = _source()
    assert s._end_forms("github_issues").startswith("arrayDistinct(")
    await s.reads_loom()
    assert s._end_forms("github_issues") == "[id]"
