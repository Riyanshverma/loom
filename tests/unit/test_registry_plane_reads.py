"""The knowledge, code, tracker, password-link, namespace.get and cost-cap reads of the
namespace registry: under the Postgres authority each reads the registry's Postgres head and
sends no ClickHouse statement on its mirror; under ClickHouse-only each sends main's
ClickHouse statement and opens no Postgres connection. The SQL itself runs in
tests/integration/test_registry_plane_reads_pg.py, and the cost caps' two arms on
clickhouse-local in test_the_cost_caps_read_the_same_in_both_modes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import repos
from server.code.app.index import ingest_pass
from server.code.domain.index import repos as configured
from server.core import ch, pg, pg_registry
from server.core.event_source import ALL_EVENTS
from server.identity.app import namespace, password_link
from server.knowledge.store import conversations, legal_holds, sources
from server.observability import budget
from server.settings import settings
from server.tracker.app import sources as tracker_sources
from tests.unit._registry_seams import Seams, flat, install
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ORG = "acme"


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Iterator[Seams]:
    monkeypatch.setattr(
        configured, "configured_repos", lambda: [SimpleNamespace(org=ORG, namespace="repo")]
    )
    return install(monkeypatch)


def _reads() -> dict[str, Callable[[], Awaitable[Any]]]:
    return {
        "conversations.namespace_logging_enabled": lambda: conversations.namespace_logging_enabled(
            ORG, "ns"
        ),
        "conversations.session_reach_rows": lambda: conversations.session_reach_rows(ORG, ["ns"]),
        "legal_holds.namespace_retention_days": lambda: legal_holds.namespace_retention_days(
            ORG, "ns"
        ),
        "sources.directory_row": lambda: sources.directory_row(ORG, "ns"),
        "sources.inactive_namespaces": lambda: sources.inactive_namespaces([(ORG, "ns")]),
        "sources.is_agent_home": lambda: sources.is_agent_home(ORG, "ns", tag="t", agent="a"),
        "sources.trust_made": lambda: sources.trust_made(ORG, "ns", prefix="p", claim_tag="c"),
        "ingest_pass._inactive_namespaces": ingest_pass._inactive_namespaces,
        "repos._policy_rows": lambda: repos._policy_rows(ch.get_client(), [(ORG, "repo")]),
        "tracker.sources._directory_rows": lambda: tracker_sources._directory_rows(ORG, ["ns"]),
        "password_link.sso_accounts": lambda: password_link.sso_accounts("a@example.com", ORG),
        "namespace._registry_row": lambda: namespace._registry_row(ORG, "ns"),
        "budget._read": lambda: budget._read([(ORG, "ns")], users="capped"),
    }


# Whose named users main's cost-cap statement reads.
_USERS_READ = """({users:Bool} OR (org, namespace) IN (SELECT org, namespace
    FROM loom.namespaces FINAL WHERE (org, namespace) IN {pairs:Array(Tuple(String, String))}
      AND daily_user_cost_cap_usd > 0))"""
# Each read's ClickHouse statement as main sends it.
_MAIN = {
    "conversations.namespace_logging_enabled": """
        SELECT conversation_logging_enabled AS e
        FROM loom.namespaces FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
        LIMIT 1
    """,
    "conversations.session_reach_rows": """
        SELECT namespace, owner_email, conversation_logging_enabled, retention_days,
               (SELECT any(retention_days) FROM loom.org_retention FINAL
                WHERE org = {org:String}) AS org_retention_days
        FROM loom.namespaces FINAL
        WHERE org = {org:String} AND namespace IN {nss:Array(String)}
        LIMIT {n:UInt32}
    """,
    "legal_holds.namespace_retention_days": (
        "SELECT retention_days FROM loom.namespaces FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} LIMIT 1"
    ),
    "sources.directory_row": (
        "SELECT active, owner_email = namespace AS claimed FROM loom.namespaces FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} LIMIT 1"
    ),
    "sources.inactive_namespaces": (
        "SELECT org, namespace FROM loom.namespaces FINAL "
        "WHERE (org, namespace) IN {keys:Array(Tuple(String, String))} AND active = false"
    ),
    "sources.is_agent_home": (
        "SELECT 1 AS x FROM loom.namespaces FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND active "
        "AND has(tags, {tag:String}) AND owner_email = {agent:String} LIMIT 1"
    ),
    "sources.trust_made": (
        "SELECT 1 AS x FROM loom.namespaces FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND arrayExists(t -> startsWith(t, {prefix:String}) AND t != {claim:String}, tags) "
        "LIMIT 1"
    ),
    "ingest_pass._inactive_namespaces": """
        SELECT org, namespace FROM loom.namespaces FINAL
        WHERE (org, namespace) IN {keys:Array(Tuple(String, String))} AND active = false
    """,
    "repos._policy_rows": """
        SELECT org, namespace, toString(visibility) AS visibility, requires_approval,
               ifNull(kind, 'memory') AS kind, toString(join_policy) AS join_policy,
               toString(classification) AS classification
        FROM loom.namespaces FINAL
        WHERE (org, namespace) IN {keys:Array(Tuple(String, String))} AND active
    """,
    "tracker.sources._directory_rows": """
        SELECT namespace, toString(visibility) AS visibility, toString(join_policy) AS join_policy,
               requires_approval, toString(classification) AS classification,
               toString(kind) AS kind, active
        FROM loom.namespaces FINAL
        WHERE org = {org:String} AND namespace IN {names:Array(String)}
    """,
    "password_link.sso_accounts": """
        SELECT org, namespace FROM loom.namespaces FINAL
        WHERE contact_email = {email:String} AND active = 1 AND password_hash = ''
          AND ({org:String} = '' OR org = {org:String})
        ORDER BY org, namespace
    """,
    "namespace._registry_row": """
        SELECT namespace, kind, owner_email, description, tags, active,
               conversation_logging_enabled, conversation_logging_set_at,
               capture_generation_io,
               coverage_sweep,
               consolidation_enabled,
               daily_cost_cap_usd, daily_user_cost_cap_usd, budget_alert_inbox,
               reminder_inbox,
               conflict_threshold,
               retention_days, warm_days,
               toString(visibility) AS visibility,
               requires_approval,
               toString(join_policy) AS join_policy,
               retrieval_defaults,
               ifNull(rerank_endpoint, '') AS rerank_endpoint,
               ifNull(classify_endpoint, '') AS classify_endpoint,
               ifNull(default_conflict_policy, '') AS default_conflict_policy,
               ifNull(captured_conflict_policy, 'manual_review') AS captured_conflict_policy,
               ifNull(captured_conflict_confidence, 0.98) AS captured_conflict_confidence,
               proposal_policy,
               code_change_policy,
               curator_mode,
               review_policy,
               writer_proposals,
               memory_protection,
               clean_up_auto,
               user_corrections,
               link_suggestions,
               toString(classification) AS classification,
               archived_on, preferred_namespaces, archived_down_rank_factor,
               attribution_opt_out,
               facet_person_grouping,
               assistant_default_namespaces,
               decision_categories,
               created_at, updated_at,
               (SELECT any(retention_days) FROM loom.org_retention FINAL
                WHERE org = {org:String}) AS org_retention_days
        FROM loom.namespaces FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
        LIMIT 1
    """,
    "budget._read": f"""
        WITH ({budget.SPEND_MARK_SQL}) AS mark,
             toStartOfHour(now() - INTERVAL 1 DAY) AS since
        SELECT org, namespace, scope, operation, user_id, toFloat64(sum(cost)) AS spent,
               any(cap) AS cap, any(user_cap) AS user_cap, any(inbox) AS inbox,
               any(users_read) AS users_read
        FROM (
            SELECT org, namespace, 'p' AS scope, '' AS operation, '' AS user_id,
                   toDecimal128(0, 6) AS cost, toFloat64(daily_cost_cap_usd) AS cap,
                   daily_user_cost_cap_usd AS user_cap, budget_alert_inbox AS inbox,
                   {_USERS_READ} AS users_read
            FROM loom.namespaces FINAL
            WHERE (org, namespace) IN {{pairs:Array(Tuple(String, String))}}
            UNION ALL
            SELECT org, namespace, scope, operation, user_id, cost_usd, 0, 0, '', 0
            FROM loom.agent_spend_hourly
            WHERE (org, namespace) IN {{pairs:Array(Tuple(String, String))}} AND hour >= since
              AND (scope = 'n' OR (scope = 'u' AND {_USERS_READ}))
            UNION ALL
            SELECT org, namespace, 't', operation,
                   if({_USERS_READ} AND user_id NOT IN ('', '-'), user_id, ''),
                   upstream_cost_usd, 0, 0, '', 0
            FROM {ALL_EVENTS}
            WHERE (org, namespace) IN {{pairs:Array(Tuple(String, String))}}
              AND ingested_at > mark AND upstream_cost_usd > 0 AND ts >= since
        )
        GROUP BY org, namespace, scope, operation, user_id
    """,
}


def test_every_read_has_main_statement() -> None:
    assert sorted(_MAIN) == sorted(_reads())


@pytest.mark.parametrize("name", sorted(_reads()))
async def test_under_postgres_each_read_asks_the_head(
    name: str, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    await _reads()[name]()
    assert seams.registry_reads() == []
    assert any("FROM loom.namespaces" in sql for sql in seams.pg), seams.pg


@pytest.mark.parametrize("name", sorted(_reads()))
async def test_under_clickhouse_only_each_read_sends_main_statement(
    name: str, seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    await _reads()[name]()
    assert seams.pg == []
    assert [flat(sql) for sql in seams.ch] == [flat(_MAIN[name])]


async def test_the_directory_reads_answer_from_the_head_rows(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seams.rows = [{"active": True, "owner_email": "ns", "conversation_logging_enabled": True}]
    assert await sources.directory_row(ORG, "ns") == sources.DirectoryRow(False, True)
    assert await conversations.namespace_logging_enabled(ORG, "ns") is True
    seams.rows = [{"active": False, "owner_email": "ns"}]
    assert await sources.directory_row(ORG, "ns") == sources.DirectoryRow(True, False)
    seams.rows = [{"org": ORG, "namespace": "repo"}]
    assert await ingest_pass._inactive_namespaces() == {(ORG, "repo")}
    assert await sources.inactive_namespaces([(ORG, "repo")]) == {(ORG, "repo")}
    seams.rows = []
    assert await sources.directory_row(ORG, "ns") == sources.DirectoryRow(False, False)
    assert await conversations.namespace_logging_enabled(ORG, "ns") is False
    assert await legal_holds.namespace_retention_days(ORG, "ns") == 0
    assert not await sources.is_agent_home(ORG, "ns", tag="t", agent="a")
    assert seams.registry_reads() == []


async def test_the_reads_beside_org_retention_join_it_in_the_heads_statement(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    seams.rows = [
        {"namespace": "ns", "owner_email": "a", "retention_days": 7, "org_retention_days": 90}
    ]
    rows = await conversations.session_reach_rows(ORG, ["ns", "other"])
    assert rows == seams.rows
    assert (await namespace._registry_row(ORG, "ns") or {})["org_retention_days"] == 90
    # One Postgres statement each reads the head's row and the org's default.
    assert seams.ch == [] and len(seams.pg) == 2
    for sql in seams.pg:
        assert "FROM loom.namespaces" in sql and "FROM loom.org_retention AS o" in sql
    seams.rows = []
    assert await conversations.session_reach_rows(ORG, ["ns"]) == []
    assert await namespace._registry_row(ORG, "ns") is None


async def test_a_key_postgres_cannot_store_reads_no_row(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await sources.inactive_namespaces([(ORG, "bad\x00")]) == set()
    assert seams.pg == []


async def test_the_caps_are_the_heads_and_the_spend_is_read_apart(
    seams: Seams, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "default_daily_user_cost_cap_usd", 0.0)
    capped, plain, unknown = (ORG, "capped"), (ORG, "plain"), (ORG, "unknown")
    caps = {"daily_cost_cap_usd": 5.0, "daily_user_cost_cap_usd": 2.0, "budget_alert_inbox": "ops"}
    seams.rows = [
        {"org": ORG, "namespace": "capped", **caps},
        {"org": ORG, "namespace": "plain", **caps, "daily_user_cost_cap_usd": 0.0},
    ]
    seams.answers = {"loom.agent_spend_hourly": [
        {"org": ORG, "namespace": "capped", "scope": "n", "operation": "op", "user_id": "",
         "spent": 1.5},
        {"org": ORG, "namespace": "capped", "scope": "u", "operation": "op", "user_id": "bob",
         "spent": 0.5},
        {"org": ORG, "namespace": "plain", "scope": "t", "operation": "op", "user_id": "",
         "spent": 0.25},
    ]}  # fmt: skip
    read = await budget._read([capped, plain, unknown], users="capped")
    assert seams.ch == [budget._SPEND_SQL]
    assert seams.params == [{"pairs": [capped, plain, unknown], "read": [capped]}]
    assert read[capped].policy == caps
    assert read[capped].ops == {"op": 1.5} and read[capped].users == {"bob": 0.5}
    assert read[plain].ops == {"op": 0.25} and read[plain].users is None
    assert read[unknown].policy == {} and read[unknown].users is None

    seams.params.clear()
    await budget._read([capped, plain], users="none")
    assert seams.params[0]["read"] == []


# A seeded org: each registry row's caps, and its spend in the rollup and the ledger tail.
_CAPS = {
    "user-capped": (5.0, 2.0, "ops"),
    "plain": (3.0, 0.0, ""),
    "zero": (0.0, 0.0, "team"),
}


def _seeded() -> list[str]:
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    hour, mark = now - timedelta(hours=2), now - timedelta(minutes=30)
    events = ", ".join(f"`{c}`" for c in ("ts", "ingested_at", "org", "namespace", "user_id"))
    rows = [
        f"('{ORG}', '{ns}', {cap}, {user_cap}, '{inbox}')"
        for ns, (cap, user_cap, inbox) in _CAPS.items()
    ]
    spend = [
        f"('{ORG}', '{ns}', '{scope}', '{user}', '{op}', '{hour}', {cost}, '{mark}')"
        for ns in (*_CAPS, "unregistered")
        for scope, user, op, cost in (
            ("n", "", "memory.ask", 1.5),
            ("n", "", "code.ask", 0.25),
            ("u", "ann", "", 1.0),
            ("u", "bob", "", 0.75),
        )
    ]
    tail = [
        f"('{now}', '{now}', '{ORG}', '{ns}', '{user}', 'memory.ask', {cost})"
        for ns in (*_CAPS, "unregistered")
        for user, cost in (("ann", 0.5), ("-", 0.125), ("cat", 0.0625))
    ]
    return [
        ddl("namespaces"),
        ddl("agent_spend_hourly"),
        ddl("agent_events"),
        ddl("agent_events_private"),
        "INSERT INTO loom.namespaces (org, namespace, daily_cost_cap_usd, "
        f"daily_user_cost_cap_usd, budget_alert_inbox) VALUES {', '.join(rows)}",
        "INSERT INTO loom.agent_spend_hourly (org, namespace, scope, user_id, operation, hour, "
        f"cost_usd, ingested_hwm) VALUES {', '.join(spend)}, "
        f"('', '', 'w', '', '', '{hour}', 0, '{mark}')",
        f"INSERT INTO loom.agent_events ({events}, `operation`, `upstream_cost_usd`) "
        f"VALUES {', '.join(tail)}",
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
@pytest.mark.parametrize("default_user_cap", [0.0, 1.0])
@pytest.mark.parametrize("users", ["none", "capped", "all"])
async def test_the_cost_caps_read_the_same_in_both_modes(
    users: budget._Users, default_user_cap: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caps, the spend and whose users were read, from main's one statement and from the
    Postgres authority's head and spend reads, over the same seeded rows."""
    monkeypatch.setattr(settings, "default_daily_user_cost_cap_usd", default_user_cap)
    local = LocalCH(*_seeded())
    names = (*_CAPS, "unregistered")
    pairs = [(ORG, ns) for ns in names]

    async def head(columns: Any, keys: Any, where: str = "true") -> list[dict[str, Any]]:
        return [
            {"org": org, "namespace": ns, **dict(zip(budget._POLICY, _CAPS[ns], strict=True))}
            for org, ns in keys
            if ns in _CAPS
        ]

    def entries(read: dict[Any, Any]) -> dict[Any, Any]:
        return {pair: (e.policy, e.ops, e.users) for pair, e in read.items()}

    monkeypatch.setattr(pg, "enabled", lambda: False)
    main = entries(await budget._read(pairs, users=users, ch=local))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_registry, "keyed", head)
    assert entries(await budget._read(pairs, users=users, ch=local)) == main

    # The seeded rows reach each case: caps or none, and users read or not.
    every = users == "all" or default_user_cap > 0
    assert {ns: main[ORG, ns][2] is not None for ns in names} == {
        "user-capped": users != "none",
        "plain": users != "none" and every,
        "zero": users != "none" and every,
        "unregistered": users != "none" and every,
    }
    assert main[ORG, "unregistered"][0] == {}
    assert main[ORG, "user-capped"][0] == dict(
        zip(budget._POLICY, _CAPS["user-capped"], strict=True)
    )
    assert main[ORG, "plain"][1] == {"memory.ask": 2.1875, "code.ask": 0.25}
    if users != "none":
        assert main[ORG, "user-capped"][2] == {"ann": 1.5, "bob": 0.75, "cat": 0.0625}
