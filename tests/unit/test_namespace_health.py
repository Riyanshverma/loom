"""A namespace's critical usage findings reach the agent at
session start (`context.pack` section `namespace_health`) and end (the
plugin's Stop hook) without being asked for.

The service runs only the four cheap, decisive audit checks over the two
summary reads they need, caches per (org, namespace) by TTL, returns None on
a failure and never raises; the pack renders a capped block for an unhealthy
namespace, nothing for a healthy one, and survives the service failing. A pack
narrowed to one user or session has no block and starts no audit, from the handler
and as each transport serves it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Iterator
from typing import Any

import pytest

import tests.unit.test_mentor_narrowed_caller as callers
import tests.unit.test_op_transport_contract as contract
from server.core import ttl_cache
from server.identity.app import namespace_audit as na
from server.identity.domain.read_scope import read_filters_bound, resolve_read_filters
from server.memory.api.models_context import ContextPackInput
from server.memory.app import context_pack, stored_advice
from server.memory.app import namespace_health as nh
from server.observability import degradations
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.clock_fake import ManualClock
from tests.unit.principals import acting_as, principal
from tests.unit.stored_advice_fake import StoredAdvice


class _CH:
    """Answers `query_all` / `query_one` by the first marker found in the SQL."""

    def __init__(self, by_marker: dict[str, Any] | None = None):
        self.by_marker = by_marker or {}
        self.sqls: list[str] = []
        self.params: list[dict[str, Any]] = []

    def _answer(self, sql: str) -> Any:
        for marker, rows in self.by_marker.items():
            if marker in sql:
                if isinstance(rows, Exception):
                    raise rows
                return rows
        return None

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.sqls.append(sql)
        self.params.append(params or {})
        rows = self._answer(sql)
        return list(rows) if rows else []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        self.sqls.append(sql)
        self.params.append(params or {})
        rows = self._answer(sql)
        if isinstance(rows, list):
            return rows[0] if rows else None
        return rows


M_LIVE = "countIf(memory_type = 'episodic') AS episodic_rows"
M_EMB = "AS excerpt_bytes"
M_LEDGER = "AS sets"
M_HOT = "HAVING reads >="
M_TRACE = "FROM loom.search_trace_log"
M_INDEX = "substring(value, 1, {index_clip:UInt32})"
M_DOUBLE = "AND JSONType(value) = 'String' AND JSONType(JSONExtractString(value))"
M_UNEMB = "AS error_class"
M_HASHKEY = "match(memory_key, {hash_key_re:String})"
M_COORD = "{coord_segs:Array(String)}"
M_VER = "FROM loom.memory_versions FINAL"
M_PREFIX = "length(value) > {clip:UInt32}"
M_OVER = "value_len > {advisory:UInt32}"
M_EPI = "value_len > {episodic_chars:UInt32}"

# An unhealthy namespace: an object store.
# The coordination read embeds the hot-key subquery, so its marker goes first.
_SICK: dict[str, Any] = {
    M_COORD: [
        {"total": 1, "total_bytes": 59, "memory_key": "sre/lease", "value_chars": 59, "reads": 116}
    ],
    M_LIVE: [
        {"live_rows": 786, "live_bytes": 21_500_000, "searchable_rows": 786, "episodic_rows": 0}
    ],
    M_LEDGER: [{"gets": 6606, "searches": 52, "sets": 900}],
    M_HOT: [{"memory_key": "sre/lease", "reads": 116}],
    M_TRACE: [{"query": f"sha256:{'ab' * 32}/3", "src": 1} for _ in range(52)],
    M_DOUBLE: [{"total": 760, "total_bytes": 20_000_000, "memory_key": "k", "value_chars": 9}],
    M_UNEMB: [{"total": 179, "memory_key": "k2", "error_class": "BadRequest"}],
}
_WELL: dict[str, Any] = {
    M_LIVE: [
        {"live_rows": 1000, "live_bytes": 500_000, "searchable_rows": 1000, "episodic_rows": 0}
    ],
    M_LEDGER: [{"gets": 40, "searches": 400, "sets": 90}],
}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch):
    nh.reset_cache()
    monkeypatch.setattr(settings, "namespace_health_ttl_seconds", 3600)
    yield
    nh.reset_cache()


def _wire(monkeypatch: pytest.MonkeyPatch, by_marker: dict[str, Any]) -> _CH:
    ch = _CH(by_marker)
    monkeypatch.setattr(na, "get_client", lambda: ch)
    return ch


async def _audits_done() -> None:
    await asyncio.gather(*nh._computing._running.values())


# --- the service -------------------------------------------------------------


def test_service_runs_only_the_four_checks_and_their_two_summary_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _wire(monkeypatch, _SICK)
    health = asyncio.run(nh.namespace_health("o", "ns"))
    assert health is not None
    assert {f.code for f in health.findings} <= set(nh.HEALTH_CHECKS)
    assert health.criticals == 2 and health.warnings == 2
    assert {f.code for f in health.findings if f.severity == "critical"} == {
        "exact_key_store",
        "double_encoded_values",
    }
    # Two summary reads + four checks, and none of the reads the full op adds
    # — the trace-log union of `hash_shaped_queries` among them: the ledger's
    # query arg is a redaction, so that check reads 100 % everywhere.
    joined = "\n".join(ch.sqls)
    assert len(ch.sqls) == 6
    for absent in (M_EMB, M_TRACE, M_INDEX, M_HASHKEY, M_VER, M_PREFIX, M_OVER, M_EPI):
        assert absent not in joined
    # No samples ride the summary; a finding carries only the compact fields.
    assert all(
        set(vars(f)) == {"code", "severity", "count", "share", "remedy"} for f in health.findings
    )
    # sample_limit=0 still reads one row so `count() OVER ()` totals survive.
    assert all(p.get("lim") == 1 for p in ch.params if "lim" in p)


def test_full_audit_with_sample_limit_zero_keeps_totals_and_drops_samples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.api.models_namespace_catalog import NamespaceAuditInput

    _wire(monkeypatch, _SICK)
    out = asyncio.run(
        na.handle_namespace_audit(NamespaceAuditInput(org="o", namespace="ns", sample_limit=0))
    )
    dbl = next(f for f in out.findings if f.code == "double_encoded_values")
    assert dbl.count == 760 and dbl.samples == []
    assert out.criticals >= 2 and not out.healthy


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    c = ManualClock(t=1000.0)
    for mod in (ttl_cache, nh):
        monkeypatch.setattr(mod, "time", c)
    return c


def test_service_caches_by_ttl(monkeypatch: pytest.MonkeyPatch, clock: ManualClock) -> None:
    ch = _wire(monkeypatch, _SICK)

    async def packs() -> None:
        first = await nh.namespace_health("o", "ns")
        n = len(ch.sqls)
        clock.advance(3599.0)
        again = await nh.namespace_health("o", "ns")
        assert again is first and len(ch.sqls) == n  # served from the cache
        clock.advance(2.0)
        # TTL passed: no pack waits for the audit; the old answer serves while one
        # recompute replaces it.
        assert await nh.namespace_health("o", "ns") is first
        assert await nh.namespace_health("o", "ns") is first
        await _audits_done()
        assert len(ch.sqls) == 2 * n
        assert await nh.namespace_health("o", "ns") is not first
        # Another namespace is its own entry.
        await nh.namespace_health("o", "other")
        assert len(ch.sqls) == 3 * n

    asyncio.run(packs())


def test_an_answer_two_ttls_old_is_not_served(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """A namespace whose lookups are hours apart waits for a new audit rather than open
    with an advisory the user may have acted on since."""
    ch = _wire(monkeypatch, _SICK)

    async def packs() -> None:
        first = await nh.namespace_health("o", "ns")
        n = len(ch.sqls)
        clock.advance(2 * 3600 + 1)
        assert await nh.namespace_health("o", "ns") is not first
        assert len(ch.sqls) == 2 * n

    asyncio.run(packs())


def test_a_failed_refresh_keeps_the_health_it_was_to_replace(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """The past-due answer was good enough to serve while the audit ran, so a refused audit
    keeps it, without a note, and tries again after the failure's TTL; the kept answer still
    ends at twice its life, and the next lookup then waits for the audit and hears of the
    failure."""
    ch = _wire(monkeypatch, _SICK)
    retry = 300
    monkeypatch.setattr(settings, "memory_namespace_health_failure_ttl_s", retry)

    async def packs() -> None:
        first = await nh.namespace_health("o", "ns")
        computed_at = clock.t
        ch.by_marker = {**ch.by_marker, M_LIVE: RuntimeError("ch down")}
        clock.advance(3601)
        assert await nh.namespace_health("o", "ns") is first
        await _audits_done()
        degradations.begin()
        assert await nh.namespace_health("o", "ns") is first
        assert degradations.current() == []
        n = len(ch.sqls)
        clock.advance(retry + 1)
        assert await nh.namespace_health("o", "ns") is first
        await _audits_done()
        assert len(ch.sqls) > n  # retried after the failure's TTL
        while clock.t < computed_at + 2 * 3600 + retry:
            clock.advance(retry - 1)
            got = await nh.namespace_health("o", "ns")
            assert got is (first if clock.t < computed_at + 2 * 3600 else None), clock.t
            await _audits_done()
        assert "context.pack: namespace_health_dropped" in str(degradations.current())

    asyncio.run(packs())


def test_a_cut_pack_leaves_the_shared_audit_to_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    gate: dict[str, asyncio.Event] = {}

    class _Blocked(_CH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            gate["auditing"].set()
            await gate["released"].wait()
            return await super().query_all(sql, params)

    ch = _Blocked(_SICK)
    monkeypatch.setattr(na, "get_client", lambda: ch)

    async def packs() -> None:
        gate.update(auditing=asyncio.Event(), released=asyncio.Event())
        first = asyncio.create_task(nh.namespace_health("o", "ns"))
        second = asyncio.create_task(nh.namespace_health("o", "ns"))
        await gate["auditing"].wait()
        first.cancel()
        await asyncio.sleep(0)
        gate["released"].set()
        assert await second is not None
        assert first.cancelled() and ("o", "ns") in nh._cache

    asyncio.run(packs())


def test_the_audit_runs_outside_the_packs_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every pack of the namespace reads the audit's answer: it carries its own tag, the
    org's quota key and no pack's deadline."""
    from server.core import ch as ch_mod

    seen: dict[str, Any] = {}

    class _Seen(_CH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            seen.update(
                quota=ch_mod.quota_key_var.get(),
                tag=ch_mod.current_query_tag(),
                timeout=ch_mod.statement_timeout_var.get(),
            )
            return await super().query_all(sql, params)

    ch = _Seen(_SICK)
    monkeypatch.setattr(na, "get_client", lambda: ch)

    async def pack() -> str:
        ch_mod.set_quota_key("o:alice")
        ch_mod.set_query_tag("context.pack req-1")
        with ch_mod.statement_timeout(0.5):
            await nh.namespace_health("o", "ns")
        return ch_mod.current_query_tag()

    assert asyncio.run(pack()) == "context.pack req-1"
    assert seen == {"quota": "o:", "tag": "memory.namespace_health", "timeout": 0.0}


def test_first_packs_at_once_share_one_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Slow(_CH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            await asyncio.sleep(0)
            return await super().query_all(sql, params)

        async def query_one(self, sql: str, params: dict[str, Any] | None = None):
            await asyncio.sleep(0)
            return await super().query_one(sql, params)

    ch = _Slow(_SICK)
    monkeypatch.setattr(na, "get_client", lambda: ch)

    async def packs() -> list[Any]:
        return await asyncio.gather(*(nh.namespace_health("o", "ns") for _ in range(3)))

    first, second, third = asyncio.run(packs())
    assert first is not None and first is second is third
    assert len(ch.sqls) == 6


def test_zero_ttl_disables_without_touching_the_store(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _wire(monkeypatch, _SICK)
    monkeypatch.setattr(settings, "namespace_health_ttl_seconds", 0)
    assert asyncio.run(nh.namespace_health("o", "ns")) is None
    assert ch.sqls == []


def test_lookup_failure_returns_none_never_raises_and_is_held_briefly(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    ch = _wire(monkeypatch, {M_LIVE: RuntimeError("ch down")})
    assert asyncio.run(nh.namespace_health("o", "ns")) is None
    n = len(ch.sqls)
    clock.advance(settings.memory_namespace_health_failure_ttl_s - 1)
    degradations.begin()
    assert asyncio.run(nh.namespace_health("o", "ns")) is None
    assert len(ch.sqls) == n  # the failure is remembered, not retried on every pack
    # and every pack it answers says so
    assert [d.split(" (")[0] for d in degradations.current()] == [
        "context.pack: namespace_health_dropped"
    ]
    clock.advance(2)

    async def retried() -> None:
        await nh.namespace_health("o", "ns")
        await _audits_done()

    asyncio.run(retried())
    assert len(ch.sqls) > n

    # A client that cannot even be built is the same answer.
    def _boom() -> Any:
        raise RuntimeError("no client")

    nh.reset_cache()
    monkeypatch.setattr(na, "get_client", _boom)
    assert asyncio.run(nh.namespace_health("o", "ns")) is None


def test_cache_is_size_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, _WELL)
    monkeypatch.setattr(nh._cache, "_maxsize", 3)
    for i in range(5):
        asyncio.run(nh.namespace_health("o", f"ns{i}"))
    assert len(nh._cache) == 3 and ("o", "ns0") not in nh._cache


# --- the deployment's stored health ------------------------------------------


_ADVICE = stored_advice.AdviceKey("o", "ns", nh.KIND, "", 7 * 86400)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch, clock: ManualClock) -> StoredAdvice:
    return StoredAdvice(clock).install(monkeypatch)


def _store_health(stored: StoredAdvice, age_s: float, *codes: str) -> None:
    findings = [
        {"code": c, "severity": "critical", "count": 7, "share": 0.5, "remedy": "r"} for c in codes
    ]
    stored.put(_ADVICE, age_s, {"findings": findings})


def _codes(health: nh.NamespaceHealth | None) -> list[str]:
    assert health is not None
    return [f.code for f in health.findings]


def test_an_audit_is_stored_for_every_process(
    monkeypatch: pytest.MonkeyPatch, stored: StoredAdvice
) -> None:
    ch = _wire(monkeypatch, _SICK)
    first = asyncio.run(nh.namespace_health("o", "ns"))
    assert first is not None and len(ch.sqls) == 6
    assert stored.rows[_ADVICE][1] == {"findings": [dataclasses.asdict(f) for f in first.findings]}
    nh.reset_cache()  # another process
    again = asyncio.run(nh.namespace_health("o", "ns"))
    assert again is not None and again.findings == first.findings
    assert len(ch.sqls) == 6


def test_a_stored_health_serves_until_the_ttl_from_its_audit(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, stored: StoredAdvice
) -> None:
    ch = _wire(monkeypatch, _SICK)
    _store_health(stored, 600, "exact_key_store")

    async def packs() -> None:
        health = await nh.namespace_health("o", "ns")
        assert _codes(health) == ["exact_key_store"]
        clock.advance(2999)
        assert await nh.namespace_health("o", "ns") is health
        assert ch.sqls == []
        clock.advance(2)  # the stored audit is past the TTL: this process audits
        assert await nh.namespace_health("o", "ns") is health
        await _audits_done()
        assert len(ch.sqls) == 6 and stored.rows[_ADVICE][0] == stored.at(0)
        assert _codes(await nh.namespace_health("o", "ns")) != ["exact_key_store"]

    asyncio.run(packs())


@pytest.mark.parametrize(
    ("age", "held"),
    [(3600 + 400, False), (None, True), (2 * 3600, True)],
    ids=["stored_past_the_ttl", "none_stored", "stored_too_old_to_serve"],
)
def test_a_process_audits_and_stores_when_it_takes_the_lease_or_has_no_answer_to_serve(
    monkeypatch: pytest.MonkeyPatch, stored: StoredAdvice, age: int | None, held: bool
) -> None:
    """A stored health past the TTL is audited by the process that takes its lease. With
    none young enough to serve, a process audits even while another holds the lease: the
    pack waits on no other process."""
    ch = _wire(monkeypatch, _SICK)
    if age is not None:
        _store_health(stored, age, "exact_key_store")
    stored.held = held

    async def packs() -> None:
        degradations.begin()
        health = await nh.namespace_health("o", "ns")
        assert _codes(health) != ["exact_key_store"] and degradations.current() == []
        assert len(ch.sqls) == 6 and stored.rows[_ADVICE][0] == stored.at(0)

    asyncio.run(packs())


def test_while_another_process_audits_the_stored_health_serves_and_is_read_again(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, stored: StoredAdvice
) -> None:
    ch = _wire(monkeypatch, _SICK)
    _store_health(stored, 3600 + 400, "exact_key_store")
    stored.held = True

    async def packs() -> None:
        assert _codes(await nh.namespace_health("o", "ns")) == ["exact_key_store"]
        _store_health(stored, 0, "double_encoded_values")  # the other process stored its audit
        clock.advance(stored_advice.RECHECK_S - 1)
        assert _codes(await nh.namespace_health("o", "ns")) == ["exact_key_store"]
        await _audits_done()
        assert stored.reads == 1
        clock.advance(2)
        assert _codes(await nh.namespace_health("o", "ns")) == ["exact_key_store"]
        await _audits_done()
        assert stored.reads == 2
        assert _codes(await nh.namespace_health("o", "ns")) == ["double_encoded_values"]
        assert ch.sqls == []

    asyncio.run(packs())


def test_a_failed_audit_keeps_the_stored_health_until_twice_the_ttl_from_its_audit(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, stored: StoredAdvice
) -> None:
    ch = _wire(monkeypatch, {M_LIVE: RuntimeError("ch down")})
    monkeypatch.setattr(settings, "memory_namespace_health_failure_ttl_s", 3600)
    _store_health(stored, 600, "exact_key_store")

    async def packs() -> None:
        degradations.begin()
        assert _codes(await nh.namespace_health("o", "ns")) == ["exact_key_store"]
        clock.advance(3000 + 1)  # the stored audit is past the TTL
        assert _codes(await nh.namespace_health("o", "ns")) == ["exact_key_store"]
        await _audits_done()
        assert ch.sqls and degradations.current() == []
        clock.advance(3600 - 2)  # a second short of twice the TTL from that audit
        assert _codes(await nh.namespace_health("o", "ns")) == ["exact_key_store"]
        clock.advance(2)
        assert await nh.namespace_health("o", "ns") is None
        assert "context.pack: namespace_health_dropped" in str(degradations.current())

    asyncio.run(packs())


def test_a_process_whose_audit_fails_serves_the_stored_health_it_was_to_replace(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, stored: StoredAdvice
) -> None:
    """Even with nothing cached: a process that just started, or dropped the namespace. It
    audits again after the failure TTL."""
    ch = _wire(monkeypatch, {M_LIVE: RuntimeError("ch down")})
    _store_health(stored, 3600 + 400, "exact_key_store")

    async def packs() -> None:
        degradations.begin()
        assert _codes(await nh.namespace_health("o", "ns")) == ["exact_key_store"]
        tried = len(ch.sqls)
        assert tried and degradations.current() == []
        clock.advance(settings.memory_namespace_health_failure_ttl_s - 1)
        assert _codes(await nh.namespace_health("o", "ns")) == ["exact_key_store"]
        await _audits_done()
        assert len(ch.sqls) == tried
        clock.advance(2)
        assert _codes(await nh.namespace_health("o", "ns")) == ["exact_key_store"]
        await _audits_done()
        assert len(ch.sqls) > tried

    asyncio.run(packs())


def test_the_stored_health_shape_is_pinned_to_its_kind() -> None:
    """A check, a step, a finding field or a severity the summary gains or loses changes what
    a stored body holds, and a check's new rule version changes what it finds: raise the
    number in `nh.KIND` with either, so no build reads a body of another shape or serves the
    findings of another build's rules."""
    shape = (
        nh.KIND,
        tuple(f.name for f in dataclasses.fields(nh.HealthFinding)),
        nh.HEALTH_CHECKS,
        tuple(na._CONTRACT[check].version for check in nh.HEALTH_CHECKS),
        nh.HEALTH_SUMMARY_STEPS,
        nh.HEALTH_SEVERITIES,
    )
    assert shape == (
        "namespace_health/1",
        ("code", "severity", "count", "share", "remedy"),
        ("exact_key_store", "double_encoded_values", "unembedded_rows", "coordination_as_memory"),
        (5, 1, 2, 2),
        ("summary_live", "summary_ledger"),
        ("critical", "warning"),
    )


def test_healthy_namespace_renders_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, _WELL)
    health = asyncio.run(nh.namespace_health("o", "ns"))
    assert health is not None and health.criticals == 0 and health.warnings == 0
    assert not health.unhealthy
    assert nh.render_health("ns", health) == ""


def test_render_is_capped_and_names_the_op_and_the_skill() -> None:
    remedy = "Write readable keys and recall with `memory.search` (tags carry the facets); rest."
    findings = tuple(
        nh.HealthFinding(code=c, severity="critical", count=6606, share=0.99, remedy=remedy)
        for c in ("exact_key_store", "double_encoded_values")
    ) + tuple(
        nh.HealthFinding(code=c, severity="warning", count=179, share=0.23, remedy=remedy)
        for c in ("unembedded_rows", "coordination_as_memory")
    )
    health = nh.NamespaceHealth(criticals=2, warnings=2, findings=findings)
    text = nh.render_health("clickhouse/ops-alerts", health)
    assert len(text) <= nh.RENDER_CHARS
    assert text.startswith("Namespace clickhouse/ops-alerts: 2 critical, 2 warning — ")
    assert (
        "exact_key_store: 6606 (99%) → Write readable keys and recall with `memory.search`" in text
    )
    assert text.endswith(nh._TAIL)
    # Room for everything: nothing dropped.
    assert nh.render_health("ns", health, cap=5000).count("→") == 4
    # One warning alone is silence; two are a line.
    one = nh.NamespaceHealth(criticals=0, warnings=1, findings=findings[2:3])
    assert nh.render_health("ns", one) == ""
    two = nh.NamespaceHealth(criticals=0, warnings=2, findings=findings[2:])
    assert nh.render_health("ns", two).startswith("Namespace ns: 0 critical, 2 warning")


# --- the pack section ---------------------------------------------------------


def _other_sections_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every other section is empty: the pack is the health block or nothing."""

    async def _none(*a: Any, **k: Any) -> Any:
        raise RuntimeError("section off in this test")

    for target in (
        "server.memory.app.working_memory.handle_working_memory_render",
        "server.memory.app.stack.handle_memory_stack",
        "server.memory.app.profile.handle_profile_render",
        "server.memory.store.list_by_namespace",
    ):
        monkeypatch.setattr(target, _none)


def _pack(monkeypatch: pytest.MonkeyPatch, **kw: Any) -> Any:
    _other_sections_off(monkeypatch)
    inp = ContextPackInput(org="o", namespace="ns", agent="a", mode="startup", **kw)
    return asyncio.run(context_pack.handle_context_pack(inp))


def test_pack_renders_the_section_for_a_critical_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, _SICK)
    asyncio.run(nh.namespace_health("o", "ns"))  # warm the cache, as a first pack's audit does
    out = _pack(monkeypatch)
    body = out.sections["namespace_health"]
    assert body.startswith("Namespace ns: 2 critical, 2 warning")
    assert len(body) <= nh.RENDER_CHARS
    assert out.section_meta["namespace_health"]["criticals"] == 2
    assert "exact_key_store" in out.section_meta["namespace_health"]["codes"]
    assert out.rendered.split("\n\n", 1)[1].startswith("<namespace_health>\n")
    assert [b.section for b in out.blocks] == ["namespace_health"]
    assert out.blocks[0].label == "core.namespace_health"
    # Query-independent: part of the stable prefix like the profile.
    assert out.stable_sections == ["namespace_health"]
    # A caller may pin it or leave it out like any section.
    only = _pack(monkeypatch, only_sections=["namespace_health"])
    assert "namespace_health" in only.sections
    without = _pack(monkeypatch, only_sections=["memories"])
    assert "namespace_health" not in without.sections


def _legs(out: Any) -> dict[str, tuple[str, str | None]]:
    return {leg.leg: (leg.state, leg.reason) for leg in out.coverage.legs}


async def test_a_pack_is_answered_without_the_audit_it_starts_and_the_next_one_is_served_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first pack of a namespace, whose other sections run, does not wait for its audit:
    the leg says the summary is not ready, the pack is not partial, and the audit goes on
    for the packs after it."""
    ch = _wire(monkeypatch, _SICK)
    _other_sections_off(monkeypatch)
    release = asyncio.Event()
    compute = nh._compute
    audits: list[tuple[Any, ...]] = []

    async def held(*args: Any) -> Any:
        audits.append(args)
        await release.wait()
        return await compute(*args)

    monkeypatch.setattr(nh, "_compute", held)
    inp = ContextPackInput(org="o", namespace="ns", agent="a", mode="startup")

    first = await asyncio.wait_for(context_pack.handle_context_pack(inp), 10)
    assert "namespace_health" not in first.sections
    assert _legs(first)["namespace_health"] == ("cut_off", "not_ready")
    assert (first.partial, first.partial_reason) == (False, "")

    release.set()
    await asyncio.wait_for(nh.namespace_health("o", "ns"), 10)  # joins the pack's audit
    second = await asyncio.wait_for(context_pack.handle_context_pack(inp), 10)
    assert second.sections["namespace_health"].startswith("Namespace ns: 2 critical")
    assert _legs(second)["namespace_health"] == ("searched", None)
    assert len(audits) == 1 and len(ch.sqls) == 6


async def test_a_pack_serves_the_audit_that_finishes_while_its_other_sections_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire(monkeypatch, _SICK)
    _other_sections_off(monkeypatch)
    audit_started, audit, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    compute = nh._compute

    async def held(*args: Any) -> Any:
        audit_started.set()
        await audit.wait()
        return await compute(*args)

    async def working_memory(st: Any) -> None:
        await release.wait()  # a section that runs until the audit has ended

    monkeypatch.setattr(nh, "_compute", held)
    monkeypatch.setattr(context_pack, "_pack_working_memory", working_memory)
    pack = asyncio.create_task(
        context_pack.handle_context_pack(
            ContextPackInput(org="o", namespace="ns", agent="a", mode="startup")
        )
    )
    await asyncio.wait_for(audit_started.wait(), 10)  # the pack's own audit
    audit.set()
    await nh.namespace_health("o", "ns")  # joins it, to its end
    release.set()
    out = await pack
    assert out.sections["namespace_health"].startswith("Namespace ns: 2 critical")
    assert _legs(out)["namespace_health"] == ("searched", None)


def test_pack_stays_silent_for_a_healthy_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, _WELL)
    assert asyncio.run(nh.namespace_health("o", "ns")) is not None
    out = _pack(monkeypatch)
    assert "namespace_health" not in out.sections
    assert out.section_count == 0
    assert _legs(out)["namespace_health"] == ("searched", None)


def test_pack_drops_the_section_when_the_service_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("service down")

    monkeypatch.setattr(nh, "namespace_health", _boom)
    out = _pack(monkeypatch)
    assert "namespace_health" not in out.sections
    assert out.rendered == ""
    assert _legs(out)["namespace_health"][0] == "unavailable"


def test_pack_respects_the_character_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    long = "x" * 600
    health = nh.NamespaceHealth(
        criticals=1,
        warnings=0,
        findings=(nh.HealthFinding("double_encoded_values", "critical", 760, 0.97, long),),
    )

    async def _health(*a: Any, **k: Any) -> Any:
        return health

    monkeypatch.setattr(nh, "namespace_health", _health)
    out = _pack(monkeypatch)
    body = out.sections["namespace_health"]
    assert len(body) <= nh.RENDER_CHARS
    assert body.endswith(nh._TAIL)  # the finding was dropped, the pointer kept
    assert out.section_meta["namespace_health"]["truncated"] is False


def test_pack_ttl_zero_means_no_section(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _wire(monkeypatch, _SICK)
    monkeypatch.setattr(settings, "namespace_health_ttl_seconds", 0)
    out = _pack(monkeypatch)
    assert "namespace_health" not in out.sections
    assert _legs(out)["namespace_health"] == ("searched", None)
    assert ch.sqls == []


# --- the pack section under a read scope -------------------------------------------
#
# The audit counts every user's rows and calls in the namespace, so its section reaches
# only a pack that reads the whole namespace. The callers are those of
# `tests.unit.test_mentor_narrowed_caller`.

_narrowed = pytest.mark.parametrize("caller", callers._NARROWED)
_whole_namespace = pytest.mark.parametrize("caller", callers._WHOLE_NAMESPACE)


def _health_section(caller: str) -> dict[str, tuple[str, dict[str, Any]]]:
    """What the pack's health producer puts for `caller`: section name to body and meta."""
    put: dict[str, tuple[str, dict[str, Any]]] = {}

    def _put(name: str, body: str, **meta: Any) -> None:
        put[name] = (body, meta)

    with callers._caller(caller):
        asyncio.run(
            context_pack._advisory_health(
                ContextPackInput(org="o", namespace="ns", agent="a"), lambda _name: True, _put
            )
        )
    return put


@_narrowed
def test_a_narrowed_packs_producer_puts_no_health_section_and_sends_no_statement(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    ch = _wire(monkeypatch, _SICK)
    assert _health_section(caller) == {}
    assert ch.sqls == [] and ("o", "ns") not in nh._cache


@_whole_namespace
def test_the_producer_of_a_pack_that_reads_the_whole_namespace_puts_the_health_section(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    ch = _wire(monkeypatch, _SICK)
    body, meta = _health_section(caller)["namespace_health"]
    assert body.startswith("Namespace ns: 2 critical, 2 warning")
    assert meta["extra_meta"]["criticals"] == 2
    assert len(ch.sqls) == 6


@_narrowed
def test_a_narrowed_pack_is_not_served_the_summary_kept_for_the_namespace(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    ch = _wire(monkeypatch, _SICK)
    assert asyncio.run(nh.namespace_health("o", "ns")) is not None
    kept = len(ch.sqls)
    assert _health_section(caller) == {}
    assert len(ch.sqls) == kept


# token claims, and what the body adds
_NARROWED_PACKS: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    "pinned_token": ({"read_user_id": "user-a"}, {}),
    "own_user_token_naming_its_user": ({"read_scope": "own_user"}, {"user_id": "user-a"}),
    "request_that_narrows_itself": ({}, {"read_scope": "own_user", "user_id": "user-a"}),
    "request_that_narrows_itself_to_one_session": (
        {},
        {"read_scope": "own_session", "user_id": "user-a", "session_id": "s1"},
    ),
}


def _served_pack(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, str], body: dict[str, str]
) -> Any:
    """The pack a token holding `claims` is served for `body`, under the read scope the
    gate binds for the two."""
    auth = principal(org="o", namespaces=("ns",), **claims)
    scope = resolve_read_filters(
        requested=body.get("read_scope"),
        user_id=body.get("user_id"),
        session_id=body.get("session_id"),
        auth=auth,
    )
    with acting_as(auth), read_filters_bound(auth, scope):
        return _pack(monkeypatch, **body)


@pytest.mark.parametrize("case", sorted(_NARROWED_PACKS))
def test_a_pack_narrowed_to_one_user_or_session_has_no_health_section(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    ch = _wire(monkeypatch, _SICK)
    out = _served_pack(monkeypatch, *_NARROWED_PACKS[case])
    assert "namespace_health" not in out.sections
    assert "namespace_health" not in out.section_meta
    assert "namespace_health" not in [b.section for b in out.blocks]
    assert "namespace_health" not in out.stable_sections
    assert "exact_key_store" not in out.rendered and "namespace.audit" not in out.rendered
    assert "namespace_health" not in _legs(out)
    assert ch.sqls == []


def test_a_namespace_wide_tokens_pack_that_names_a_user_has_the_health_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `user_id` in the body of a namespace-wide token names the user the pack is for;
    it does not narrow the read."""
    ch = _wire(monkeypatch, _SICK)
    asyncio.run(nh.namespace_health("o", "ns"))  # warm the cache, as a first pack's audit does
    out = _served_pack(monkeypatch, {}, {"user_id": "user-a"})
    assert out.sections["namespace_health"].startswith("Namespace ns: 2 critical, 2 warning")
    assert out.section_meta["namespace_health"]["criticals"] == 2
    assert len(ch.sqls) == 6


@pytest.mark.parametrize(
    ("caller", "noted"), [("pinned_token", False), ("namespace_wide_token", True)]
)
def test_a_failed_audit_is_noted_only_on_a_pack_that_reads_the_whole_namespace(
    monkeypatch: pytest.MonkeyPatch, caller: str, noted: bool
) -> None:
    _wire(monkeypatch, {M_LIVE: RuntimeError("ch down")})
    degradations.begin()
    assert _health_section(caller) == {}
    assert ("context.pack: namespace_health_dropped" in str(degradations.current())) is noted


# --- the pack as each transport serves it ------------------------------------------
#
# The real router, MCP dispatch, role gate and read-scope gate
# (`tests.unit.test_op_transport_contract`) run the real pack handler over the fake audit
# client.

_PACK = OPERATIONS_BY_NAME["context.pack"]
_WHOLE_PACK = "namespace_wide_token_naming_a_user"
_SERVED_PACKS = {**_NARROWED_PACKS, _WHOLE_PACK: ({}, {"user_id": "user-a"})}
_PACK_TOKENS = {
    f"tok-{case}": principal("viewer", org="o", namespaces=("ns",), **claims)
    for case, (claims, _body) in _SERVED_PACKS.items()
}


@pytest.fixture(scope="module")
def _served() -> Iterator[contract._Env]:
    """One router and MCP dispatch for the module, in which context.pack keeps its
    handler."""
    with pytest.MonkeyPatch.context() as mp:
        served = contract._patched_app(mp, real={_PACK.name})
        app_env = next(served)
        for token, auth in _PACK_TOKENS.items():
            mp.setitem(contract._TOKENS, token, auth)
        yield app_env
        served.close()


def _sent(
    app_env: contract._Env, monkeypatch: pytest.MonkeyPatch, transport: str, case: str
) -> str:
    """Everything `transport` sends the caller of `case` for a session-start pack: the
    HTTP headers and body, or the MCP result."""
    _other_sections_off(monkeypatch)
    token = f"tok-{case}"
    start = {"org": "o", "namespace": "ns", "agent": "a", "mode": "startup"}
    body = {**start, **_SERVED_PACKS[case][1]}
    if transport == "http":
        answer = contract._post(app_env, _PACK, body, f"Bearer {token}")
        assert answer.status_code == 200, answer.text
        return json.dumps(dict(answer.headers)) + answer.text
    out = contract._mcp(_PACK, body, _PACK_TOKENS[token])
    assert out["result"]["isError"] is False, out
    return json.dumps(out)


@callers._transports
@pytest.mark.parametrize("case", sorted(_NARROWED_PACKS))
def test_a_served_pack_narrowed_to_one_user_or_session_has_no_health_section(
    _served: contract._Env, monkeypatch: pytest.MonkeyPatch, transport: str, case: str
) -> None:
    ch = _wire(monkeypatch, _SICK)
    sent = _sent(_served, monkeypatch, transport, case)
    for absent in ("namespace_health", "exact_key_store", "namespace.audit"):
        assert absent not in sent, sent
    assert ch.sqls == []


@callers._transports
def test_a_served_pack_that_reads_the_whole_namespace_has_the_health_section(
    _served: contract._Env, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    ch = _wire(monkeypatch, _SICK)
    asyncio.run(nh.namespace_health("o", "ns"))  # warm the cache, as a first pack's audit does
    sent = _sent(_served, monkeypatch, transport, _WHOLE_PACK)
    assert "namespace_health" in sent and "Namespace ns: 2 critical, 2 warning" in sent, sent
    assert len(ch.sqls) == 6
