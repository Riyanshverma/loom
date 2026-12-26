"""memory.definitions.disputes through the server: two definitions of one name that say
different things are listed with both texts, a viewer reads them and another namespace
reads none, the read changes no row, the names the locate reads in SQL are the names
the rule reads from a head, and declaring the team a definition applies to is an edit of
it that turns the dispute into alternatives once both sides declare one. Each claim
carries its writer, its source and the open correction requests the caller may read."""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.core import pg  # noqa: E402
from tests.integration import _knowledge_reports  # noqa: E402

THIRTY = {"term": "Active user", "body": "Signed in during the last 30 days."}
NINETY = {"term": "active  USER", "aliases": ["AU"], "body": "Signed in during the last 90 days."}


def _space(label: str) -> tuple[str, str]:
    from tests.integration._resources import unique_org

    return unique_org(label), f"def-{uuid.uuid4().hex[:8]}"


async def _define(agent: Any, key: str, value: Any, **more: Any) -> None:
    """A definition saved for the whole namespace: agent, user and session `-`."""
    body = {"memory_key": key, "value": value, "memory_type": "definition", **more}
    await agent.call("memory.set", body, agent_id="-")


def _shape(out: dict[str, Any]) -> list[tuple[list[str], list[str]]]:
    return [(d["names"], [c["memory_key"] for c in d["claims"]]) for d in out["disputes"]]


@pytest.mark.asyncio
async def test_two_definitions_of_one_metric_are_listed_with_both_texts(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent

    org, ns = _space("dispute-texts")
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    async with Agent(
        org=org, namespace=ns, agent="analyst", base_url=control_plane_url, api_key=tok
    ) as a:
        read = a.client.memory.definitions_disputes
        await _define(a, "definition/active-user", THIRTY)
        assert (await read())["disputes"] == [], "one definition disagrees with none"
        await _define(a, "definition/active-user-finance", NINETY)
        await _define(a, "definition/churn", {"term": "Churn", "body": "Cancelled."})

        out = await read()
        assert _shape(out) == [
            (["active user"], ["definition/active-user", "definition/active-user-finance"])
        ]
        assert (out["compared"], out["skipped"], out["capped"], out["unread_names"]) == (
            3,
            0,
            False,
            [],
        )
        first, second = out["disputes"][0]["claims"]
        assert (first["term"], first["aliases"], first["body"]) == (
            "Active user",
            [],
            THIRTY["body"],
        )
        assert (second["term"], second["aliases"], second["body"]) == (
            "active  USER",
            ["AU"],
            NINETY["body"],
        )
        # Each claim carries the row memory.get serves: its id, version and content hash.
        for claim in (first, second):
            got = await a.memory.get(claim["memory_key"], agent_id="-")
            assert (claim["memory_id"], claim["version"], claim["content_sha256"]) == (
                got["memory_id"],
                got["version"],
                got["content_sha256"],
            )

        # The same source written again is the same claim: one dispute, its new text.
        again = {**NINETY, "body": "Signed in during the last 60 days."}
        await _define(a, "definition/active-user-finance", again)
        out = await read()
        assert len(out["disputes"]) == 1
        assert out["disputes"][0]["claims"][1]["body"] == again["body"]
        # A third key that says what the first says joins the dispute and adds none.
        await _define(a, "definition/active-user-copy", {**THIRTY, "term": "ACTIVE USER"})
        out = await read()
        assert _shape(out) == [
            (
                ["active user"],
                [
                    "definition/active-user",
                    "definition/active-user-copy",
                    "definition/active-user-finance",
                ],
            ),
        ]
        # A name narrows the answer, folded as names are.
        assert _shape(await read(term=" ACTIVE user ")) == _shape(out)
        assert (await read(term="churn"))["disputes"] == []

        # The name leaves the list when its definitions say the same.
        await _define(a, "definition/active-user-finance", {**NINETY, "body": THIRTY["body"]})
        assert (await read())["disputes"] == []


@pytest.mark.asyncio
async def test_a_viewer_reads_disputes_and_another_namespace_reads_none(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent
    from loom.errors import AuthInsufficient

    org, ns = _space("dispute-reach")
    other = f"def-{uuid.uuid4().hex[:8]}"
    writer = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="bot")
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader")
    elsewhere = mint_test_token(org=org, namespaces=[other], roles=["viewer"], subject="guest")
    narrowed = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject="one-user", read_user_id="u1"
    )
    secret = {"term": "Active user", "body": "The door code is quartz-heron."}

    async with Agent(
        org=org, namespace=ns, agent="analyst", base_url=control_plane_url, api_key=writer
    ) as w:
        await _define(w, "definition/active-user", THIRTY)
        await _define(w, "definition/active-user-finance", NINETY)
        await _define(w, "definition/active-user-vault", secret, sensitivity="high")
        # A definition an agent saved under its own name is not compared.
        await w.memory.set("definition/active-user-mine", NINETY, "definition")

    async with Agent(
        org=org, namespace=ns, agent="reader", base_url=control_plane_url, api_key=viewer
    ) as v:
        out = await v.client.memory.definitions_disputes()
    assert _shape(out) == [
        (["active user"], ["definition/active-user", "definition/active-user-finance"])
    ]
    # The row labelled high is counted as skipped, and nothing of it is served.
    assert (out["compared"], out["skipped"]) == (2, 1)
    # Words no id or hash can spell, so a match is the row's text or key.
    assert "quartz-heron" not in str(out) and "vault" not in str(out)

    # Another namespace of the org holds none of them.
    async with Agent(
        org=org, namespace=other, agent="reader", base_url=control_plane_url, api_key=elsewhere
    ) as e:
        out = await e.client.memory.definitions_disputes()
    assert (out["disputes"], out["compared"], out["skipped"]) == ([], 0, 0)

    # A token for another namespace, and one bounded to one user, are refused.
    for token in (elsewhere, narrowed):
        async with Agent(
            org=org, namespace=ns, agent="reader", base_url=control_plane_url, api_key=token
        ) as refused:
            with pytest.raises(AuthInsufficient):
                await refused.client.memory.definitions_disputes()


@pytest.mark.asyncio
async def test_no_row_changes_and_a_governed_definition_stays_governed(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    from loom import Agent

    from tests.integration._eventually import eventually

    org, ns = _space("dispute-read")
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    key = "definition/active-user"

    def rows() -> list[tuple[int, int]]:
        # No FINAL: a version written and not merged yet counts.
        return [
            ch_client.query(
                f"SELECT count(), max(version) FROM loom.{table}"
                " WHERE org = {org:String} AND namespace = {ns:String}",
                parameters={"org": org, "ns": ns},
            ).result_rows[0]
            for table in ("memory", "shared")
        ]

    async def written() -> list[tuple[int, int]] | None:
        # The two definitions and the shared copy have landed: a write the read made
        # would show against them.
        found = rows()
        return found if (found[0][0], found[1][0]) == (2, 1) else None

    async with Agent(
        org=org, namespace=ns, agent="analyst", base_url=control_plane_url, api_key=tok
    ) as a:
        await _define(a, key, THIRTY)
        got = await a.memory.get(key, agent_id="-")
        await a.memory.promote(key, agent_id="-", approved_sha256=got["content_sha256"])
        await _define(a, "definition/active-user-finance", NINETY)
        before = await eventually(written, description="the definitions' rows in ClickHouse")

        out = await a.client.memory.definitions_disputes()
        assert _shape(out) == [(["active user"], [key, "definition/active-user-finance"])]
        assert rows() == before

        # Neither claim is marked: both stay active, and the shared one stays governed.
        for claim in out["disputes"][0]["claims"]:
            head = await a.memory.get(claim["memory_key"], agent_id="-")
            assert (head["status"], head["version"]) == ("active", claim["version"])
        (entry,) = (await a.client.memory.definitions_list())["definitions"]
        assert (entry["memory_key"], entry["verdict"]) == (key, "governed")


@pytest.mark.asyncio
async def test_declaring_a_scope_lapses_the_governed_copy_as_changed(
    control_plane_url: str, mint_test_token
) -> None:
    """Declaring a scope is a `memory.set` of the definition under its claim's hash: the
    governed copy lapses as changed until the edited text is promoted, a dispute reads as
    alternatives once both definitions declare another team, and the name stays with the
    one shared definition."""
    from loom import Agent
    from loom.errors import LoomError

    org, ns = _space("dispute-scope")
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    key, other = "definition/active-user", "definition/active-user-finance"
    async with Agent(
        org=org, namespace=ns, agent="analyst", base_url=control_plane_url, api_key=tok
    ) as a:
        read = a.client.memory.definitions_disputes

        async def governed() -> tuple[str, str | None]:
            (entry,) = (await a.client.memory.definitions_list())["definitions"]
            assert entry["memory_key"] == key
            return entry["verdict"], entry["lapse_reason"]

        await _define(a, key, THIRTY)
        got = await a.memory.get(key, agent_id="-")
        await a.memory.promote(key, agent_id="-", approved_sha256=got["content_sha256"])
        await _define(a, other, NINETY)
        (dispute,) = (await read())["disputes"]
        assert dispute["state"] == "suspected"
        assert [c["applies_to"] for c in dispute["claims"]] == [{}, {}]
        assert await governed() == ("governed", None)

        # The scope is written into the stored value, under the hash the claim carries.
        first, second = dispute["claims"]
        growth = {**THIRTY, "applies_to": {"team": "Growth"}}
        await _define(a, key, growth, if_match_sha256=first["content_sha256"])
        edited = await a.memory.get(key, agent_id="-")
        assert edited["value"] == growth and edited["version"] > first["version"]
        assert await governed() == ("lapsed", "changed")
        # The hash of the text before the edit no longer admits a write.
        with pytest.raises(LoomError) as stale:
            await _define(a, key, THIRTY, if_match_sha256=first["content_sha256"])
        assert stale.value.code == "PRECONDITION_FAILED"
        assert (await a.memory.get(key, agent_id="-"))["version"] == edited["version"]

        # One side declares a team: the definitions may still contradict each other.
        (dispute,) = (await read())["disputes"]
        assert dispute["state"] == "suspected"
        assert [c["applies_to"] for c in dispute["claims"]] == [{"team": "Growth"}, {}]

        finance = {**NINETY, "applies_to": {"team": "Finance", "product": "Cloud"}}
        await _define(a, other, finance, if_match_sha256=second["content_sha256"])
        (dispute,) = (await read())["disputes"]
        assert dispute["state"] == "alternatives"
        assert [c["applies_to"] for c in dispute["claims"]] == [
            {"team": "Growth"},
            {"team": "Finance", "product": "Cloud"},
        ]
        assert dispute["claims"][0]["version"] == edited["version"]
        assert dispute["claims"][1]["version"] > second["version"]

        # The name has one governed definition: the second stays an ordinary row.
        with pytest.raises(LoomError) as taken:
            await a.memory.promote(
                other, agent_id="-", approved_sha256=dispute["claims"][1]["content_sha256"]
            )
        assert taken.value.code == "DEFINITION_NAME_TAKEN"
        assert taken.value.detail["conflicting_keys"] == [key]
        # Sharing the edited text governs it again.
        await a.memory.promote(key, agent_id="-", approved_sha256=edited["content_sha256"])
        assert await governed() == ("governed", None)
        assert (await read())["disputes"][0]["state"] == "alternatives"


@pytest.mark.asyncio
async def test_a_period_declared_on_both_sides_turns_a_dispute_into_alternatives(
    control_plane_url: str, mint_test_token
) -> None:
    """A period and a reason are written like a team is, with `memory.set` under the
    claim's hash. A period on one side leaves the dispute suspected, periods on both
    sides that share no day make it alternatives, each claim serves the dates and the
    reason as written, and a scope the read does not accept is stored and reported."""
    from loom import Agent

    org, ns = _space("dispute-period")
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    key, other = "definition/active-user", "definition/active-user-2025"
    async with Agent(
        org=org, namespace=ns, agent="analyst", base_url=control_plane_url, api_key=tok
    ) as a:
        read = a.client.memory.definitions_disputes

        async def claims() -> tuple[str, dict[str, Any], dict[str, Any]]:
            (dispute,) = (await read())["disputes"]
            first, second = dispute["claims"]
            assert (first["memory_key"], second["memory_key"]) == (key, other)
            return dispute["state"], first, second

        await _define(a, key, THIRTY)
        await _define(a, other, NINETY)
        state, first, second = await claims()
        assert state == "suspected"
        assert [(c["applies_to"], c["applies_to_invalid"]) for c in (first, second)] == [
            ({}, False),
            ({}, False),
        ]

        # One side declares the period it held in, with the reason.
        ended = {"effective_to": "2024-12-31", "note": " Replaced by the 90-day window. "}
        await _define(
            a, key, {**THIRTY, "applies_to": ended}, if_match_sha256=first["content_sha256"]
        )
        stored = await a.memory.get(key, agent_id="-")
        assert stored["value"]["applies_to"] == ended, "the value is stored as written"
        state, one_sided, _ = await claims()
        assert state == "suspected"
        assert one_sided["applies_to"] == {
            "effective_to": "2024-12-31",
            "note": "Replaced by the 90-day window.",
        }
        assert one_sided["version"] > first["version"]

        # The other side starts on the same day: the day is in both periods.
        same_day = {**NINETY, "applies_to": {"effective_from": "2024-12-31"}}
        await _define(a, other, same_day, if_match_sha256=second["content_sha256"])
        state, _, overlapping = await claims()
        assert state == "suspected"
        assert overlapping["version"] > second["version"]

        # It starts the day after: the periods share no day.
        since = {"effective_from": "2025-01-01", "effective_to": ""}
        next_day = {**NINETY, "applies_to": since}
        await _define(a, other, next_day, if_match_sha256=overlapping["content_sha256"])
        state, first, second = await claims()
        assert state == "alternatives"
        assert [(c["applies_to"], c["applies_to_invalid"]) for c in (first, second)] == [
            ({"effective_to": "2024-12-31", "note": "Replaced by the 90-day window."}, False),
            ({"effective_from": "2025-01-01"}, False),
        ]
        assert first["version"] == one_sided["version"]
        assert second["version"] > overlapping["version"]

        # A period that ends before it starts is stored, declares nothing, and the read
        # says so.
        backwards = {"effective_from": "2025-06-01", "effective_to": "2025-01-01"}
        no_period = {**NINETY, "applies_to": backwards}
        await _define(a, other, no_period, if_match_sha256=second["content_sha256"])
        assert (await a.memory.get(other, agent_id="-"))["value"] == no_period
        state, first, second = await claims()
        assert state == "suspected"
        assert (second["applies_to"], second["applies_to_invalid"]) == ({}, True)
        assert first["applies_to_invalid"] is False

        # A date that is no calendar day, and one not written as ten characters, are
        # served as written and declare nothing: neither is read as another day.
        for day in ("2025-02-30", "2025-1-1"):
            no_day = {**NINETY, "applies_to": {"effective_from": day}}
            await _define(a, other, no_day, if_match_sha256=second["content_sha256"])
            assert (await a.memory.get(other, agent_id="-"))["value"] == no_day
            state, first, second = await claims()
            assert state == "suspected"
            assert (second["applies_to"], second["applies_to_invalid"]) == ({}, True)


@pytest.mark.asyncio
async def test_the_locate_and_the_rule_agree_on_odd_name_values(
    control_plane_url: str, mint_test_token
) -> None:
    """Each value is written once; the read counts it as compared exactly when
    `definition_names` finds names in it, and finds a shared name however it is escaped."""
    from loom import Agent

    from server.memory.domain.definitions import definition_names, fold_name

    org, ns = _space("dispute-names")
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    values: dict[str, Any] = {
        "plain": {"term": "Net revenue", "body": "a"},
        "quoted": {"term": 'Net "revenue" \\ gross', "aliases": ["a\tb", "ǘ"], "body": "b"},
        "astral": {"term": "\U0001f4c8 growth", "aliases": ["Größe"], "body": "c"},
        "astral-twin": {"term": "\U0001f4c8  GROWTH", "aliases": ["GRÖSSE"], "body": "d"},
        "null-aliases": {"term": "Bookings", "aliases": None, "body": "e"},
        "no-aliases-key": {"term": "bookings", "body": "f"},
        "nested": {"term": "Pipeline", "aliases": [["Funnel"]], "body": "g"},
        "alias-number": {"term": "Pipeline", "aliases": ["Funnel", 7], "body": "h"},
        "alias-text": {"term": "Pipeline", "aliases": "Funnel", "body": "i"},
        "term-number": {"term": 30, "body": "j"},
        "term-null": {"term": None, "aliases": ["Funnel"], "body": "k"},
        "term-blank": {"term": " ​ ", "body": "l"},
        "term-object": {"term": {"en": "Pipeline"}, "body": "m"},
        "no-term": {"aliases": ["Pipeline"], "body": "n"},
        "empty-alias": {"term": "Margin", "aliases": ["", "  "], "body": "o"},
        "text": "Pipeline: every open deal",
        "list": ["Pipeline"],
    }
    async with Agent(
        org=org, namespace=ns, agent="analyst", base_url=control_plane_url, api_key=tok
    ) as a:
        for name, value in values.items():
            await _define(a, f"definition/{name}", value)
        out = await a.client.memory.definitions_disputes()

    valid = {name for name, value in values.items() if definition_names(value) is not None}
    assert valid == {
        "plain",
        "quoted",
        "astral",
        "astral-twin",
        "null-aliases",
        "no-aliases-key",
        "empty-alias",
    }
    assert (out["compared"], out["skipped"]) == (len(valid), len(values) - len(valid))
    assert _shape(out) == [
        (["bookings"], ["definition/no-aliases-key", "definition/null-aliases"]),
        (
            sorted([fold_name("Größe"), fold_name("\U0001f4c8 growth")]),
            ["definition/astral", "definition/astral-twin"],
        ),
    ]
    assert (out["capped"], out["unread_names"]) == (False, [])


# ---- a confirmed disagreement (`conflicts.resolve` with `confirm`)

PLAIN_KEY, FINANCE_KEY = "definition/zz-active-user", "definition/active-user-finance"
# The reads of the dispute a load test times, with and without requests.
READS = 20


class _Calls:
    """The calls of one caller on one namespace, each sent again after the namespace's
    rate limit refuses it."""

    def __init__(self, client: Any, org: str, ns: str, token: str) -> None:
        self.client, self.org, self.ns = client, org, ns
        self.headers = {"Authorization": f"Bearer {token}"}

    async def post(self, op: str, body: dict[str, Any]) -> Any:
        from tests.integration._resources import past_rate_limit

        sent = {"org": self.org, "namespace": self.ns, **body}
        return await past_rate_limit(
            lambda: self.client.post(f"/v1/{op}", json=sent, headers=self.headers)
        )

    async def define(self, key: str, value: Any) -> None:
        body = {"agent": "-", "memory_key": key, "value": value, "memory_type": "definition"}
        r = await self.post("memory.set", body)
        assert r.status_code == 200, r.text

    async def dispute(self) -> dict[str, Any]:
        """The namespace's one dispute, with its claims by key."""
        r = await self.post("memory.definitions.disputes", {})
        assert r.status_code == 200, r.text
        (dispute,) = r.json()["disputes"]
        return {**dispute, "by_key": {c["memory_key"]: c for c in dispute["claims"]}}

    async def request(self, claim: dict[str, Any], problem: str) -> str:
        """`knowledge.reports.submit`: a correction request on the claim's text as read."""
        body = {
            "agent": "-",
            "kind": "incorrect",
            "target_kind": "memory",
            "target_key": claim["memory_key"],
            "target_version": str(claim["version"]),
            "target_sha256": claim["content_sha256"],
            "problem": problem,
        }
        r = await self.post("knowledge.reports.submit", body)
        assert r.status_code == 200, r.text
        return str(r.json()["report_id"])

    async def confirm(self, first: dict[str, Any], second: dict[str, Any], **more: Any) -> Any:
        """`conflicts.resolve` confirming that the two claims disagree, on the hashes read."""
        body = {
            "memory_id": first["memory_id"],
            "peer_id": second["memory_id"],
            "decision": "confirm",
            "reason": "two teams count different windows",
            "approved_sha256": first["content_sha256"],
            "peer_approved_sha256": second["content_sha256"],
        }
        return await self.post("conflicts.resolve", {**body, **more})


async def _pair_rows(ch_client: Any, org: str, ns: str, *, final: bool) -> list[tuple[Any, ...]]:
    """The namespace's pair rows where the server keeps them: under the Postgres authority
    each pair's one row there, else ClickHouse's, as stored or its live ones as a read
    merges them."""
    columns = (
        "memory_key_a, memory_key_b, content_sha256_a, content_sha256_b,"
        " confirmed_sha256_a, confirmed_sha256_b, reason"
    )
    if pg.enabled():
        sql = f"SELECT {columns} FROM loom.conflict_allowlist WHERE org = $1 AND namespace = $2"
        return [tuple(row) for row in await pg.fetch(sql, org, ns)]
    live = "FINAL WHERE tombstoned_at IS NULL AND" if final else "WHERE"
    found = ch_client.query(
        f"SELECT {columns} FROM loom.conflict_allowlist {live}"
        " org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": ns},
    )
    return [tuple(row) for row in found.result_rows]


@pytest.mark.asyncio
async def test_confirm_then_edit_reopens_the_dispute(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Fails when a confirm changes a memory, is recorded under the body's name, is served
    or listed as an exception, leaves the dispute suspected, or still counts after either
    text changed; and when `conflicts.allowlist_remove` leaves it."""
    import httpx

    org, ns = _space("dispute-confirm")
    tok = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="lead")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        a = _Calls(c, org, ns, tok)
        await a.define(PLAIN_KEY, THIRTY)
        await a.define(FINANCE_KEY, NINETY)
        before = await a.dispute()
        assert (before["state"], before["confirmations"]) == ("suspected", [])
        plain, finance = before["by_key"][PLAIN_KEY], before["by_key"][FINANCE_KEY]

        # Refused by name, with nothing written: no peer, no reason, a stale hash.
        no_peer = {"memory_id": plain["memory_id"], "decision": "confirm", "reason": "why"}
        assert (await a.post("conflicts.resolve", no_peer)).status_code == 422
        assert (await a.confirm(plain, finance, reason="  ")).status_code == 422
        stale = await a.confirm(plain, finance, peer_approved_sha256="0" * 64)
        assert stale.status_code == 409, stale.text
        detail = stale.json()["detail"]
        assert (detail["current_sha256"], detail["peer_current_sha256"]) == (
            plain["content_sha256"],
            finance["content_sha256"],
        )
        assert await _pair_rows(ch_client, org, ns, final=False) == []

        r = await a.confirm(plain, finance, resolved_by="somebody else")
        assert r.status_code == 200, r.text
        out = r.json()
        assert (out["resolved"], out["decision"]) == (True, "confirm")
        assert (out["affected_memory_ids"], out["total"]) == ([], None)
        assert out["resolved_at"] and out["ignored_args"] == ["resolved_by"]
        # The stored row, every field: both confirmed hashes in key order, no content hash.
        assert await _pair_rows(ch_client, org, ns, final=True) == [
            (
                FINANCE_KEY,
                PLAIN_KEY,
                "",
                "",
                finance["content_sha256"],
                plain["content_sha256"],
                "two teams count different windows",
            )
        ]

        confirmed = await a.dispute()
        assert (confirmed["state"], confirmed["exceptions"]) == ("confirmed", [])
        (record,) = confirmed["confirmations"]
        assert record["confirmed_at"]
        assert {k: v for k, v in record.items() if k != "confirmed_at"} == {
            "memory_key_a": FINANCE_KEY,
            "memory_key_b": PLAIN_KEY,
            # The actor of the token that confirmed, whatever name the body carried.
            "confirmed_by": "process:lead",
            "reason": "two teams count different windows",
            "current": True,
        }
        # No memory changed, and the pair is listed as no exception.
        assert confirmed["claims"] == before["claims"]
        listed = await a.post("conflicts.allowlist_list", {})
        assert listed.status_code == 200 and listed.json()["rows"] == []

        # An edit of one definition returns the dispute to suspected; the record stays,
        # served as not current.
        await a.define(FINANCE_KEY, {**NINETY, "body": "Signed in during the last 60 days."})
        reopened = await a.dispute()
        assert reopened["state"] == "suspected"
        assert [c["current"] for c in reopened["confirmations"]] == [False]
        edited = reopened["by_key"][FINANCE_KEY]
        assert edited["content_sha256"] != finance["content_sha256"]
        # A confirm on the text as it was is refused; one on the edited text counts again.
        assert (await a.confirm(plain, finance)).status_code == 409
        assert (await a.confirm(edited, plain)).status_code == 200
        again = await a.dispute()
        assert (again["state"], [c["current"] for c in again["confirmations"]]) == (
            "confirmed",
            [True],
        )

        # Withdrawn with the two keys, in either order: no record is left.
        keys = {"memory_key_a": PLAIN_KEY, "memory_key_b": FINANCE_KEY, "reason": "rethink"}
        removed = await a.post("conflicts.allowlist_remove", keys)
        assert removed.status_code == 200 and removed.json()["removed"] is True
        gone = await a.dispute()
        assert (gone["state"], gone["confirmations"], gone["exceptions"]) == ("suspected", [], [])


@pytest.mark.asyncio
async def test_twenty_rounds_of_a_confirm_racing_an_edit_never_confirm_text_the_caller_did_not_see(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Twenty rounds of a confirm sent together with an edit of one of its two
    definitions, the edit first in every other round. Each round ends in a 409 that
    carries the edited hash, or in a row that holds the two hashes the confirm sent; and
    the dispute reads suspected once the edit has landed, whichever came first."""
    import asyncio

    import httpx

    org, ns = _space("dispute-confirm-race")
    tok = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="lead")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        a = _Calls(c, org, ns, tok)
        await a.define(PLAIN_KEY, THIRTY)
        await a.define(FINANCE_KEY, NINETY)
        for n in range(20):
            by_key = (await a.dispute())["by_key"]
            plain, finance = by_key[PLAIN_KEY], by_key[FINANCE_KEY]
            edit = a.define(FINANCE_KEY, {**NINETY, "body": f"Signed in during round {n}."})
            confirm = a.confirm(plain, finance, reason=f"round {n}")
            if n % 2:
                _, r = await asyncio.gather(edit, confirm)
            else:
                r, _ = await asyncio.gather(confirm, edit)
            after = await a.dispute()
            now = after["by_key"][FINANCE_KEY]["content_sha256"]
            assert now != finance["content_sha256"], f"round {n}: the edit landed"
            if r.status_code == 409:
                detail = r.json()["detail"]
                assert (detail["current_sha256"], detail["peer_current_sha256"]) == (
                    plain["content_sha256"],
                    now,
                ), f"round {n}"
            else:
                assert r.status_code == 200 and r.json()["resolved"] is True, f"round {n}: {r.text}"
                (row,) = await _pair_rows(ch_client, org, ns, final=True)
                assert row[2:] == (
                    "",
                    "",
                    finance["content_sha256"],
                    plain["content_sha256"],
                    f"round {n}",
                ), f"round {n}"
            # Either way no record covers the edited text.
            assert after["state"] == "suspected", f"round {n}"
            assert not any(c["current"] for c in after["confirmations"]), f"round {n}"

        # The one order made on purpose: the edit has landed, and the confirm still
        # names the text before it.
        by_key = (await a.dispute())["by_key"]
        await a.define(FINANCE_KEY, {**NINETY, "body": "Signed in after the last round."})
        late = await a.confirm(by_key[PLAIN_KEY], by_key[FINANCE_KEY], reason="late")
        assert late.status_code == 409, late.text
        assert all(row[6] != "late" for row in await _pair_rows(ch_client, org, ns, final=False))


@pytest.mark.asyncio
async def test_fifty_parallel_confirms_of_one_pair_leave_one_live_row(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Fifty confirms of one pair sent at once, half naming the definitions in the other
    order. Fails when two rows are live for the pair, or when a stored row holds a hash
    under the key of the other definition or a content hash."""
    import asyncio

    import httpx

    org, ns = _space("dispute-confirm-fifty")
    tok = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="lead")
    limits = httpx.Limits(max_connections=50)
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120.0, limits=limits) as c:
        a = _Calls(c, org, ns, tok)
        await a.define(PLAIN_KEY, THIRTY)
        await a.define(FINANCE_KEY, NINETY)
        by_key = (await a.dispute())["by_key"]
        plain, finance = by_key[PLAIN_KEY], by_key[FINANCE_KEY]
        reasons = [f"confirmation {i}" for i in range(50)]
        answers = await asyncio.gather(
            *(
                a.confirm(*((plain, finance) if i % 2 else (finance, plain)), reason=reason)
                for i, reason in enumerate(reasons)
            )
        )
        assert [r.status_code for r in answers] == [200] * 50, {r.text for r in answers}
        assert all(r.json()["resolved"] is True for r in answers)

        # Every row a call wrote, merged or not, holds each hash under its own key.
        stored = await _pair_rows(ch_client, org, ns, final=False)
        assert stored and {row[6] for row in stored} <= set(reasons)
        hashes = ("", "", finance["content_sha256"], plain["content_sha256"])
        assert {row[:6] for row in stored} == {(FINANCE_KEY, PLAIN_KEY, *hashes)}
        assert len(await _pair_rows(ch_client, org, ns, final=True)) == 1
        dispute = await a.dispute()
        assert (dispute["state"], [c["current"] for c in dispute["confirmations"]]) == (
            "confirmed",
            [True],
        )
        assert dispute["exceptions"] == []


async def _stored_requests(
    ch_client: Any, org: str, ns: str, claims: list[dict[str, Any]], prefix: str
) -> list[str]:
    """One open correction request per entry of `claims`, written as a submit stores it:
    on the namespace-wide row, at the claim's version and hash, each changed a second
    after the one before. Their ids, in that order."""
    start = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(hours=1)
    ids = [f"{prefix}-{n:03d}" for n in range(len(claims))]
    rows = [
        {
            "org": org,
            "namespace": ns,
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "report_id": report_id,
            "version": 1,
            "kind": "incorrect",
            "state": "open",
            "target_kind": "memory",
            "target_key": claim["memory_key"],
            "target_version": claim["version"],
            "target_sha256": claim["content_sha256"],
            "problem": "The window is wrong.",
            "reporter": f"reporter-{n % 7}",
            "created_at": start + timedelta(seconds=n),
            "updated_at": start + timedelta(seconds=n),
        }
        for n, (report_id, claim) in enumerate(zip(ids, claims, strict=True))
    ]
    await _knowledge_reports.insert(ch_client, *rows)
    return ids


def _report_reads(ch_client: Any, request_id: str) -> list[tuple[str, int]]:
    """The statements over the report table that the requests whose id starts with
    `request_id` ran: how each ended and the rows it returned."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT toString(type), result_rows FROM system.query_log"
        " WHERE event_time > now() - INTERVAL 30 MINUTE AND type != 'QueryStart'"
        " AND position(log_comment, {rid:String}) > 0"
        " AND has(tables, 'loom.knowledge_reports')",
        parameters={"rid": request_id},
    ).result_rows
    return [(str(kind), int(returned)) for kind, returned in rows]


@pytest.mark.asyncio
async def test_two_requests_and_a_second_ingest_leave_one_dispute(
    control_plane_url: str, mint_test_token
) -> None:
    """Fails when filing a request or writing a definition again makes a second dispute
    or renames the first, when a claim's writer or source is not its head's, when a
    request filed on the text a claim still holds is not listed for an administrator, or
    when one filed on a text the claim no longer holds is."""
    import httpx

    org, ns = _space("dispute-requests")
    tok = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="lead")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        a = _Calls(c, org, ns, tok)
        await a.define(PLAIN_KEY, THIRTY)
        await a.define(FINANCE_KEY, NINETY)
        before = await a.dispute()
        finance = before["by_key"][FINANCE_KEY]
        # The writer and the source are the head's, as memory.get serves them.
        for claim in before["claims"]:
            got = await a.post("memory.get", {"agent": "-", "memory_key": claim["memory_key"]})
            assert got.status_code == 200, got.text
            head = got.json()
            assert (claim["actor"], claim["source_class"], claim["source_resource_id"]) == (
                head["actor"],
                head["source_class"],
                head.get("source_resource_id") or "",
            )
            assert claim["actor"] == "process:lead" and claim["source_class"]
            assert (claim["reports"], claim["reports_incomplete"]) == ([], False)

        filed = {
            await a.request(finance, "The finance window is 60 days."),
            await a.request(finance, "The alias AU is taken by another metric."),
        }
        assert len(filed) == 2
        # The same words about the same text file no second request.
        assert await a.request(finance, "The finance window is 60 days.") in filed

        # Both definitions written again with the text they hold.
        await a.define(PLAIN_KEY, THIRTY)
        await a.define(FINANCE_KEY, NINETY)
        r = await a.post("memory.definitions.disputes", {})
        assert r.status_code == 200 and r.json()["reports_unread"] is False, r.text
        after = await a.dispute()
        assert (after["names"], after["state"]) == (before["names"], before["state"])
        assert sorted(after["by_key"]) == sorted(before["by_key"])
        listed = after["by_key"][FINANCE_KEY]["reports"]
        assert {q["report_id"] for q in listed} == filed
        for request in listed:
            assert sorted(request) == ["kind", "report_id", "state", "updated_at"]
            assert (request["kind"], request["state"]) == ("incorrect", "open")
        assert after["by_key"][FINANCE_KEY]["reports_incomplete"] is False
        assert after["by_key"][PLAIN_KEY]["reports"] == []

        # An edit of the definition is another text: its requests are on the old one.
        await a.define(FINANCE_KEY, {**NINETY, "body": "Signed in during the last 60 days."})
        edited = await a.dispute()
        assert edited["names"] == before["names"]
        assert edited["by_key"][FINANCE_KEY]["reports"] == []


@pytest.mark.asyncio
async def test_two_hundred_requests_on_one_claim_do_not_hide_another_claims(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Fails when the requests on one claim take the places of another claim's, when a
    claim lists more than twenty or other than its newest, or when a cut list is not
    marked."""
    import httpx

    org, ns = _space("dispute-request-limit")
    tok = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="lead")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        a = _Calls(c, org, ns, tok)
        await a.define(PLAIN_KEY, THIRTY)
        await a.define(FINANCE_KEY, NINETY)
        by_key = (await a.dispute())["by_key"]
        many = await _stored_requests(ch_client, org, ns, [by_key[FINANCE_KEY]] * 200, "many")
        one = await a.request(by_key[PLAIN_KEY], "The window is 28 days.")

        by_key = (await a.dispute())["by_key"]
        finance, plain = by_key[FINANCE_KEY], by_key[PLAIN_KEY]
        assert [q["report_id"] for q in finance["reports"]] == many[:-21:-1]
        assert finance["reports_incomplete"] is True
        assert [q["report_id"] for q in plain["reports"]] == [one]
        assert plain["reports_incomplete"] is False


@pytest.mark.asyncio
async def test_a_request_resolved_during_the_read_is_listed_or_not_never_half(
    control_plane_url: str, mint_test_token
) -> None:
    """Six requests on one claim are closed one after another while the dispute is read
    until the last is closed. Fails when an answer lists a request in a closed state,
    twice or without one of its fields, when a read sent after a request was closed
    still lists it, or when a request is listed that was never filed."""
    import asyncio

    import httpx

    org, ns = _space("dispute-request-close")
    tok = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="lead")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:
        a = _Calls(c, org, ns, tok)
        await a.define(PLAIN_KEY, THIRTY)
        await a.define(FINANCE_KEY, NINETY)
        finance = (await a.dispute())["by_key"][FINANCE_KEY]
        filed = [await a.request(finance, f"Problem {n} with the window.") for n in range(6)]
        assert len(set(filed)) == 6
        closed: list[str] = []

        async def close() -> None:
            for report_id in filed:
                body = {"report_id": report_id, "action": "dismiss", "reason": "The text is right."}
                r = await a.post("knowledge.reports.update", body)
                assert r.status_code == 200, r.text
                closed.append(report_id)

        async def read() -> list[tuple[set[str], list[dict[str, Any]]]]:
            answers = []
            while len(closed) < len(filed):
                gone = set(closed)  # closed before this read was sent
                claim = (await a.dispute())["by_key"][FINANCE_KEY]
                answers.append((gone, claim["reports"]))
            return answers

        _, answers = await asyncio.gather(close(), read())
        assert answers, "the dispute was read while the requests were closed"
        for gone, listed in answers:
            ids = [q["report_id"] for q in listed]
            assert len(ids) == len(set(ids)) and set(ids) <= set(filed) - gone, (gone, listed)
            for request in listed:
                assert sorted(request) == ["kind", "report_id", "state", "updated_at"]
                assert request["state"] in ("open", "taken", "needs_evidence"), request
        assert (await a.dispute())["by_key"][FINANCE_KEY]["reports"] == []


@pytest.mark.slow
@pytest.mark.asyncio
async def test_five_hundred_definitions_and_two_hundred_open_requests_cost_one_report_statement(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A namespace at the ceiling of the definitions one read compares, two of every
    name, with two hundred open requests spread over their claims. Fails when the claims
    do not list the two hundred requests or a request changes a dispute, and under
    ClickHouse-only when a read runs more or fewer than one statement over the report
    table or that statement returns more rows than the requests the claims hold. With
    `-s` the run prints the read's time with and without the requests."""
    import time

    import httpx

    from server.settings import settings
    from tests.integration._resources import past_rate_limit

    org, ns = _space("dispute-request-load")
    tok = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="lead")
    names = settings.memory_shared_definitions_max // 2
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120.0) as c:
        a = _Calls(c, org, ns, tok)
        for start in range(0, names, 50):
            entries = [
                {
                    "memory_key": f"definition/metric-{n:03d}-{side}",
                    "memory_type": "definition",
                    "value": {"term": f"Metric {n:03d}", "body": f"Counted over {days} days."},
                }
                for n in range(start, min(start + 50, names))
                for side, days in (("a", 30), ("b", 90))
            ]
            r = await a.post("memory.bulk_set", {"agent": "-", "entries": entries})
            assert r.status_code == 200 and len(r.json()["written"]) == len(entries), r.text

        async def read(request_id: str) -> tuple[float, dict[str, Any]]:
            sent = {"org": org, "namespace": ns}
            headers = {**a.headers, "X-Request-Id": request_id}
            started = time.monotonic()
            r = await past_rate_limit(
                lambda: c.post("/v1/memory.definitions.disputes", json=sent, headers=headers)
            )
            took = time.monotonic() - started
            assert r.status_code == 200, r.text
            return took, r.json()

        tag = f"request-load-{uuid.uuid4().hex[:8]}"
        bare = [await read(f"{tag}-bare-{n:02d}") for n in range(READS)]
        before = bare[-1][1]
        assert len(before["disputes"]) == names and not before["unread_names"]
        claims = [claim for dispute in before["disputes"] for claim in dispute["claims"]]
        assert len(claims) == 2 * names
        # Two hundred requests: one on every fifth claim and two more on every tenth.
        asked = claims[::5] + 2 * claims[::10]
        assert len(asked) == 200
        await _stored_requests(ch_client, org, ns, asked, "load")

        loaded = [await read(f"{tag}-full-{n:02d}") for n in range(READS)]
        after = loaded[-1][1]
        served = [claim for dispute in after["disputes"] for claim in dispute["claims"]]
        listed = [len(claim["reports"]) for claim in served]
        assert sum(listed) == 200 and max(listed) == 3
        assert after["reports_unread"] is False
        assert not any(claim["reports_incomplete"] for claim in served)
        for claim in served:
            claim["reports"] = []
        assert after == before, "a request changes no dispute, state, order or count"

        # One statement over the ClickHouse report table for each read, inside its limits.
        if not pg.enabled():
            assert _report_reads(ch_client, f"{tag}-bare-") == [("QueryFinish", 0)] * READS
            assert _report_reads(ch_client, f"{tag}-full-") == [("QueryFinish", 200)] * READS

        def p95(runs: list[tuple[float, dict[str, Any]]]) -> float:
            return sorted(took for took, _ in runs)[int(0.95 * READS) - 1] * 1000

        print(
            f"\n{2 * names} definitions: the read's p95 is {p95(bare):.0f} ms with no"
            f" request and {p95(loaded):.0f} ms with 200 open requests"
        )
