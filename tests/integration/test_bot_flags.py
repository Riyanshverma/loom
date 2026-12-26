"""A bot's flags against a real server. A bot is saved here with its flags through the
store the server reads (`machines.save`, under either storage authority) and gets its
token from `/oauth/token`, which copies the row's narrowing flags into the token's claim
(`server/auth/bot_flags.py`), or its token is signed with the secret this process and the
server both read, carrying the claim a bot's row gives it:

- a token carrying a flag this build does not enforce is refused 503 `bot_flags_pending`
  with a 30-second retry before anything is read or any ledger row written, on HTTP and
  on MCP, where a call needs a bearer and where it needs none;
- a grants-only bot's read of a restricted namespace it holds admin on is answered as one
  of a namespace that does not exist, its ledger row names the refusal, and it writes no
  read receipt; it grants and revokes for persons up to its maximum role, and every other
  call is refused 403 `grants_only`, which its ledger row names too;
- a strict bot acting for a person reads only what that person may read, within its own
  roles, a repository included;
- `public` holds no grant on a plain namespace and is no name self-signup gives, and a
  grant an older account of that handle holds stays its person's, through their verified
  email, until it is revoked.

The server counts each refusal in `loom.auth.refusals`, a counter of its own process:
tests/unit/test_request_metrics.py reads it."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import jwt as pyjwt
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from loom.machine import MachineLogin  # noqa: E402

from server.auth import bot_flags, machines  # noqa: E402
from server.auth.bot_flags import NO_FLAGS, BotFlags  # noqa: E402
from server.auth.jwt import mint_token  # noqa: E402
from server.identity.app.account_admin import bot_from  # noqa: E402
from tests.integration._consolidation import process_stores  # noqa: E402
from tests.integration._eventually import wait_until  # noqa: E402
from tests.integration._resources import (  # noqa: E402
    grant_rows,
    register_rows,
    stored_grants,
    unique_org,
)
from tests.integration._spawn import loom_server  # noqa: E402

_FACT = "the launch moved to friday"
Mint = Callable[..., str]  # the suite's `mint_test_token`
# This build enforces every flag it sets, so a flag it does not enforce is a word it
# cannot read, alone and beside a flag it enforces.
_PENDING = {
    "unread_word": BotFlags(acting_for="later"),  # type: ignore[arg-type]
    "read_only_beside_it": BotFlags(read_only=True, acting_for="later"),  # type: ignore[arg-type]
}


def _hex() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def signed_in() -> Iterator[str]:
    """A server a bot signs in to, on the suite's stores and signing secret: `/oauth/token`
    is mounted only where there is something to sign in to, which the suite's own server,
    with auth off, has not."""
    with loom_server("bot-flags", {"LOOM_AUTH_REQUIRED": "true"}) as url:
        yield url


def _stores[T](base: str, call: Callable[[Any], Awaitable[T]]) -> T:
    """`call(ch)` in the stores the server reads, on a loop of its own; skips where the
    server is of another storage authority than this process."""

    async def inside() -> T:
        async with process_stores(base) as ch:
            return await call(ch)

    return asyncio.run(inside())


def _namespace(
    org: str, namespace: str, *, owner: str = "ops@example.com", contact: str = "", **row: Any
) -> dict[str, Any]:
    """A registry row; with `contact`, an account a sign-in verified that address for."""
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    return {
        "org": org,
        "namespace": namespace,
        "owner_email": owner,
        "contact_email": contact,
        "active": True,
        "classification": "standard",
        "created_at": now,
        "updated_at": now,
        **row,
    }


def _grant(org: str, namespace: str, subject: str, role: str) -> dict[str, Any]:
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    return {
        "org": org,
        "namespace": namespace,
        "subject": subject,
        "role": role,
        "granted_at": now,
        "granted_by": "itest",
        "version": time.time_ns(),
    }


async def _saved_bot(org: str, ns_roles: dict[str, str], flags: BotFlags, keys: Path) -> str:
    """A bot with a key of its own, saved with `flags`; its name. Its key is kept in
    `keys`."""
    name = f"flags-{_hex()}"
    private, public = machines.generate_key()
    (keys / f"{name}.pem").write_bytes(private)
    roles = [f"{ns}={role}" for ns, role in ns_roles.items()]
    bot = bot_from(name=name, org=org, namespace_roles=roles, public_key_pem=public.decode())
    await machines.save({**bot, **bot_flags.to_row(flags)}, by="itest", active=True)
    return name


def _issued(base: str, name: str, keys: Path) -> str:
    """The token `/oauth/token` issues bot `name` for an assertion signed with its key."""
    return MachineLogin(base, name, key_file=str(keys / f"{name}.pem")).token()


def _claim(token: str) -> object:
    return pyjwt.decode(token, options={"verify_signature": False}).get(bot_flags.CLAIM)


def _post(
    base: str,
    token: str,
    op: str,
    body: dict[str, Any],
    *,
    request_id: str = "",
    acting_for: str = "",
) -> httpx.Response:
    """`op` called with `token`; `request_id`, the id its ledger row would carry;
    `acting_for`, the subject a trusted caller acts for."""
    headers = {"Authorization": f"Bearer {token}"}
    if request_id:
        headers["X-Request-Id"] = request_id
    if acting_for:
        headers["X-Loom-On-Behalf-Of"] = acting_for
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(f"/v1/{op}", json=body, headers=headers)


def _mcp(base: str, token: str, op: str, arguments: dict[str, Any]) -> httpx.Response:
    call = {"name": "loom_op", "arguments": {"op": op, "arguments": arguments}}
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={"Authorization": f"Bearer {token}"},
        )


def _whoami(base: str, token: str) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})


def _token(
    org: str,
    namespaces: list[str],
    *,
    role: str,
    flags: dict[str, Any] | None,
    subject: str = "",
    ns_roles: dict[str, str] | None = None,
) -> str:
    return mint_token(
        subject=subject or f"sa:flagged-{uuid.uuid4().hex[:6]}",
        org=org,
        namespaces=namespaces,
        roles=[] if ns_roles else [role],
        ns_roles=ns_roles,
        ttl_seconds=600,
        bot_flags=flags,
    )


def _forbidden(r: httpx.Response, reason: str = "grants_only") -> None:
    assert r.status_code == 403, r.text[:300]
    detail = r.json()["detail"]
    assert (detail["code"], detail.get("reason")) == ("AUTH_INSUFFICIENT", reason), detail


def _body(r: httpx.Response, *names: str) -> tuple[int, str]:
    """The answer with each of `names` and the request id written alike."""
    text = r.text
    for name in names:
        text = text.replace(name, "<name>")
    detail = r.json().get("detail") or {}
    if isinstance(detail, dict) and detail.get("request_id"):
        text = text.replace(str(detail["request_id"]), "<id>")
    return r.status_code, text


def _written(base: str, org: str, ns: str) -> None:
    """`ns` exists, holding one memory."""
    writer = _token(org, [ns], role="writer", flags=None, subject="sa:bot-flags-writer")
    body = {"org": org, "namespace": ns, "agent": "itest", "memory_key": "fact/1"}
    # `labels: []`: the writer, a bot, declares content from outside Loom.
    r = _post(base, writer, "memory.set", {**body, "value": _FACT, "labels": []})
    assert r.status_code == 200, r.text[:300]


def _ledger(
    ch_client: Any, subject: str, ops: tuple[str, ...], want: dict[tuple[str, bool, str], int]
) -> dict[tuple[str, bool, str], int]:
    """The ledger's HTTP rows of `subject` for `ops`, counted by (operation, success, the
    refusal's own label), once they read `want` or 30 s have passed: a row lands after its
    answer."""
    sql = (
        "SELECT operation, success, args['refusal'], count() FROM loom.agent_events"
        " WHERE subject = {subject:String} AND transport = 'http'"
        " AND operation IN {ops:Array(String)} GROUP BY 1, 2, 3"
    )
    deadline = time.monotonic() + 30
    while True:
        rows = ch_client.query(sql, parameters={"subject": subject, "ops": list(ops)})
        got = {(str(op), bool(ok), str(label)): int(n) for op, ok, label, n in rows.result_rows}
        if got == want or time.monotonic() > deadline:
            return got
        time.sleep(1)


def _audited(ch_client: Any, org: str, actor: str, op: str) -> list[dict[str, Any]]:
    """The subjects of `actor`'s audit rows of `op` in `org`, once one has landed or 30 s
    have passed: an op's audit row lands after its answer."""
    sql = (
        "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
        " AND actor = {actor:String} AND event_type = {op:String}"
    )
    deadline = time.monotonic() + 30
    while True:
        ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
        rows = ch_client.query(sql, parameters={"org": org, "actor": actor, "op": op})
        if rows.result_rows or time.monotonic() > deadline:
            return [json.loads(row[0]) for row in rows.result_rows]
        time.sleep(1)


@pytest.mark.parametrize("flags", list(_PENDING.values()), ids=list(_PENDING))
def test_a_flag_this_server_does_not_enforce_is_refused_before_any_read(
    control_plane_url: str,
    signed_in: str,
    mint_test_token: Mint,
    tmp_path: Path,
    ch_client: Any,
    flags: BotFlags,
) -> None:
    """Fails when a bot whose flag this build cannot enforce is served, wider than its
    flag allows, refused in a way a client drops its token for, or refused after a
    handler ran: a handler's call writes a ledger row."""
    base, org, ns = control_plane_url, unique_org("bot-flags"), f"team-{_hex()}"

    async def seed(ch: Any) -> str:
        await register_rows(ch, [_namespace(org, ns)])
        return await _saved_bot(org, {ns: "writer"}, flags, tmp_path)

    token = _issued(signed_in, _stores(base, seed), tmp_path)
    assert _claim(token) == bot_flags.to_claim(bot_flags.from_row(bot_flags.to_row(flags)))
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    at = {"org": org, "namespace": ns}
    # `labels: []`: the writer, a bot, declares content from outside Loom.
    fact = {**at, "agent": "itest", "memory_key": "fact/1", "value": _FACT, "labels": []}
    assert _post(base, writer, "memory.set", fact).status_code == 200
    refused: list[str] = []
    for op, body in (
        ("memory.search", {"query": "launch"}),
        ("search.query", {"query": "launch"}),
        ("assistant.ask", {"question": "when is the launch?"}),
    ):
        refused.append(f"flags-{uuid.uuid4().hex}")
        # The bot calls the server it signed in to, one process: the barrier below orders
        # that process's ledger rows.
        r = _post(signed_in, token, op, {**at, **body}, request_id=refused[-1])
        assert r.status_code == 503, r.text[:300]
        assert r.headers["Retry-After"] == "30"
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("AUTH_UNAVAILABLE", "bot_flags_pending")
        assert "launch moved" not in r.text
        # On MCP too: the server the bot signed in to, and the suite's, which may admit a call
        # without a bearer.
        for server in (signed_in, base):
            m = _mcp(server, token, op, {**at, **body})
            said = (server, m.text[:300])
            assert m.status_code == 503 and m.headers["Retry-After"] == "30", said
            data = m.json()["error"]["data"]
            assert (data["code"], data["reason"]) == ("AUTH_UNAVAILABLE", "bot_flags_pending"), said
    who = _whoami(signed_in, token)
    assert who.status_code == 503 and who.headers["Retry-After"] == "30"

    def ledgered(ids: list[str]) -> list[str]:
        rows = ch_client.query(
            "SELECT request_id FROM loom.agent_events WHERE request_id IN {ids:Array(String)}",
            parameters={"ids": ids},
        ).result_rows
        return [r[0] for r in rows]

    # A process writes ledger rows in the order its calls end, so once the row of a later
    # call to the same server is in, a row a refused call wrote would be too.
    later = f"flags-{uuid.uuid4().hex}"
    read = {**at, "agent": "itest", "memory_key": "fact/1"}
    assert _post(signed_in, writer, "memory.get", read, request_id=later).status_code == 200
    wait_until(lambda: ledgered([later]) or None, max_wait=30, description="a later row")
    assert ledgered(refused) == []


def test_a_grants_only_bot_reads_nothing_and_calls_no_other_op(
    control_plane_url: str, signed_in: str, mint_test_token: Mint, tmp_path: Path, ch_client: Any
) -> None:
    """Fails when a grants-only bot's read of a namespace it holds admin on is answered
    apart from one of a namespace that does not exist, when it is served any call but the
    grant ops,
    when its ledger row does not say why it was refused, or when it leaves a read receipt.
    Its twin, saved without the flag, writes and reads the namespace, so the refusal is the
    flag's."""
    base, org = control_plane_url, unique_org("bot-grants")
    held, missing = f"vault-{_hex()}", f"nope-{_hex()}"

    async def seed(ch: Any) -> list[str]:
        await register_rows(ch, [_namespace(org, held, classification="restricted")])
        names = [
            await _saved_bot(org, {held: "admin"}, flags, tmp_path)
            for flags in (BotFlags(grants_only=True), NO_FLAGS)
        ]
        # A restricted namespace admits a token that names it on a direct grant.
        await grant_rows(ch, [_grant(org, held, machines.subject(n), "admin") for n in names])
        return names

    names = _stores(base, seed)
    granter, twin = (_issued(signed_in, name, tmp_path) for name in names)
    assert _claim(granter) == {"grants_only": True, "grants_only_max_role": "viewer"}
    assert _claim(twin) is None
    fact = {"org": org, "namespace": held, "agent": "itest", "memory_key": "fact/1"}
    # `labels: []`: the twin, a bot, declares content from outside Loom.
    wrote = _post(base, twin, "memory.set", {**fact, "value": _FACT, "labels": []})
    assert wrote.status_code == 200, wrote.text[:300]

    def answer(token: str, op: str, namespace: str, body: dict[str, Any]) -> httpx.Response:
        return _post(base, token, op, {"org": org, "namespace": namespace, **body})

    def said(r: httpx.Response, namespace: str) -> tuple[int, str]:
        detail = json.dumps(r.json()["detail"], sort_keys=True)
        for name in names:
            detail = detail.replace(machines.subject(name), "<bot>")
        return r.status_code, detail.replace(namespace, "<ns>")

    refused: dict[str, str] = {}
    for op, body in (
        ("code.search", {"query": "launch"}),
        ("code.read", {"path": "README.md", "start_line": 1}),
        ("knowledge.search", {"query": "launch"}),
        ("memory.get", {"agent": "itest", "memory_key": "fact/1"}),
    ):
        r = answer(granter, op, held, body)
        assert r.status_code == 403 and "launch moved" not in r.text, r.text[:300]
        assert said(r, held) == said(answer(granter, op, missing, body), missing)
        assert said(r, held) == said(answer(twin, op, missing, body), missing), op
        assert "grants_only" not in r.text and "refused_instead" not in r.text
        refused[r.headers["X-Request-Id"]] = op
        on_held, on_missing = (
            _mcp(base, granter, op, {"org": org, "namespace": ns, **body}).json()["result"]
            for ns in (held, missing)
        )
        assert on_held["isError"] is True
        shown = json.dumps(on_held, sort_keys=True)
        assert shown.replace(held, "<ns>") == json.dumps(on_missing, sort_keys=True).replace(
            missing, "<ns>"
        )
        assert "launch moved" not in shown and "grants_only" not in shown

    def ledgered() -> dict[str, tuple[str, str]] | None:
        rows = ch_client.query(
            "SELECT request_id, operation, args['refusal'] FROM loom.agent_events"
            " WHERE org = {org:String} AND request_id IN {ids:Array(String)}",
            parameters={"org": org, "ids": list(refused)},
        ).result_rows
        return {r[0]: (r[1], r[2]) for r in rows} if len(rows) >= len(refused) else None

    rows = wait_until(ledgered, max_wait=30, description="the refused reads' ledger rows")
    assert rows == {rid: (op, "grants_only_read") for rid, op in refused.items()}

    def receipted(ids: list[str]) -> list[str]:
        """The request ids among `ids` a read receipt names, in either receipt table."""
        rows = ch_client.query(
            " UNION ALL ".join(
                f"SELECT request_id FROM {table} WHERE org = {{org:String}}"
                " AND request_id IN {ids:Array(String)}"
                for table in ("loom.read_receipts", "loom.read_receipts_private")
            ),
            parameters={"org": org, "ids": ids},
        ).result_rows
        return [r[0] for r in rows]

    # Receipts are written for served items alone. The twin's read of the same key is
    # served, so once its receipt is in, a receipt a refused read wrote would be too.
    served = f"flags-{uuid.uuid4().hex}"
    assert _post(base, twin, "memory.get", fact, request_id=served).status_code == 200
    wait_until(lambda: receipted([served]) or None, max_wait=30, description="a served receipt")
    assert receipted(list(refused)) == []

    for op, body in (
        (
            "code.repo.set_access",
            {
                "org": org,
                "namespace": held,
                "classification": "restricted",
                "join_policy": "closed",
            },
        ),
        ("ops.capabilities", {}),
    ):
        r = _post(base, granter, op, body)
        assert r.status_code == 403, r.text[:300]
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("AUTH_INSUFFICIENT", "grants_only")
    with httpx.Client(base_url=base, timeout=30.0) as c:
        download = c.get(
            "/v1/knowledge.download",
            params={"org": org, "namespace": held, "source_uri": "doc:1"},
            headers={"Authorization": f"Bearer {granter}"},
        )
    assert download.status_code == 403
    assert download.json()["detail"]["reason"] == "grants_only"
    who = _whoami(base, granter).json()
    assert who["bot_flags"] == "enforced"
    assert who["flags"] == bot_flags.flags_out(BotFlags(grants_only=True), row=False)
    assert (who["act"], who["acting_for_mode"]) == ("", "own")

    operator = mint_test_token(
        org=org, roles=["platform_admin"], subject="ops@example.com", is_service_account=False
    )
    with httpx.Client(base_url=base, timeout=30.0) as c:
        listed = c.post(
            "/v1/admin/bots.list", json={}, headers={"Authorization": f"Bearer {operator}"}
        )
    assert listed.status_code == 200, listed.text[:300]
    labels = {b["name"]: b["label"] for b in listed.json()["bots"] if b["org"] == org}
    assert labels == {names[0]: "grants only (max viewer)", names[1]: ""}
    others = ("code.repo.set_access", "ops.capabilities")
    want = {(op, False, "grants_only"): 1 for op in others}
    assert _ledger(ch_client, machines.subject(names[0]), others, want) == want


def test_a_grants_only_bot_grants_and_revokes_for_persons_up_to_its_maximum(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when a grants-only bot grants above its maximum, grants a principal that is no
    person, takes a grant wider than it may give, such as an admin's, or leaves a grant it
    gives out of the audit log."""
    org, ns = unique_org("bot-grants"), f"team-{uuid.uuid4().hex[:6]}"
    _written(control_plane_url, org, ns)
    person, owner = f"p-{uuid.uuid4().hex[:6]}@example.com", "owner@example.com"
    admin = _token(org, [ns], role="admin", flags=None, subject="sa:bot-flags-admin")
    granter = _token(
        org, [ns], role="admin", flags={"grants_only": True}, subject="sa:bot-flags-granter"
    )
    at = {"org": org, "namespace": ns}
    r = _post(control_plane_url, admin, "grants.create", {**at, "subject": owner, "role": "admin"})
    assert r.status_code == 200, r.text[:300]

    r = _post(
        control_plane_url, granter, "grants.create", {**at, "subject": person, "role": "viewer"}
    )
    assert r.status_code == 200, r.text[:300]
    audited = _audited(ch_client, org, "sa:bot-flags-granter", "grants.create")
    assert (ns, person, "viewer") in {
        (a.get("namespace"), a.get("subject"), a.get("role")) for a in audited
    }, audited
    listed = _post(control_plane_url, granter, "grants.list", at)
    assert listed.status_code == 200, listed.text[:300]
    assert person in {str(g.get("subject")) for g in listed.json()["rows"]}
    r = _post(control_plane_url, granter, "grants.revoke", {**at, "subject": person})
    assert r.status_code == 200 and r.json()["revoked"] is True, r.text[:300]

    for subject, role in (
        (person, "writer"),
        ("group:eng", "viewer"),
        ("everyone", "viewer"),
        ("public", "viewer"),
        ("agent:helper", "viewer"),
        ("sa:other", "viewer"),
    ):
        body = {**at, "subject": subject, "role": role}
        _forbidden(_post(control_plane_url, granter, "grants.create", body))
    for subject in (owner, "group:eng"):
        _forbidden(_post(control_plane_url, granter, "grants.revoke", {**at, "subject": subject}))
    held = _post(control_plane_url, admin, "grants.list", at).json()["rows"]
    assert {(g["subject"], g["role"]) for g in held if g["subject"] == owner} == {(owner, "admin")}


def test_a_grants_only_bot_takes_no_part_in_the_person_erasure(
    control_plane_url: str, ch_client: Any
) -> None:
    """Fails when a grants-only bot previews, requests or exports a person's erasure, is
    refused in words that tell a namespace that exists from one that does not, or is
    refused past the bot-flag gate: each call leaves one refused ledger row labelled
    `grants_only`, and none a served one."""
    org, ns = unique_org("bot-erasure"), f"team-{uuid.uuid4().hex[:6]}"
    missing = f"nope-{uuid.uuid4().hex[:6]}"
    _written(control_plane_url, org, ns)
    subject = f"sa:granter-{uuid.uuid4().hex[:6]}"
    granter = _token(org, ["*"], role="admin", flags={"grants_only": True}, subject=subject)
    admin = _token(org, [ns], role="admin", flags=None, subject="sa:bot-flags-admin")
    before = _post(control_plane_url, admin, "erasure.list", {"org": org})
    bodies: dict[str, list[tuple[int, str]]] = {}
    for name in (ns, missing):
        calls = (
            (
                "erasure.speaker_preview",
                {
                    "org": org,
                    "namespaces": [name],
                    "identifiers": {"emails": ["p@example.com"]},
                },
            ),
            (
                "erasure.request",
                {
                    "org": org,
                    "scope_type": "speaker",
                    "scope_value": json.dumps(
                        {"namespaces": [name], "identifiers": {"emails": ["p@example.com"]}}
                    ),
                    "preview_sha256": "0" * 64,
                    "requester": "sa:granter",
                },
            ),
            (
                "erasure.export",
                {"org": org, "scope_type": "namespace", "scope_value": name, "requester": "x"},
            ),
        )
        for op, body in calls:
            r = _post(control_plane_url, granter, op, body)
            _forbidden(r)
            assert r.json()["detail"]["message"] == f"{op} is not open to a grants-only bot"
            bodies.setdefault(op, []).append(_body(r, name))
    # Each answer is the same whichever namespace it names, the request id aside.
    assert all(existing == absent for existing, absent in bodies.values()), bodies
    after = _post(control_plane_url, admin, "erasure.list", {"org": org})
    assert after.status_code == before.status_code
    if after.status_code == 200:
        assert after.json() == before.json()
    ops = ("erasure.speaker_preview", "erasure.request", "erasure.export")
    want = {(op, False, "grants_only"): 2 for op in ops}
    assert _ledger(ch_client, subject, ops, want) == want


def test_a_strict_bot_reads_for_a_person_only_what_the_person_may_read(
    control_plane_url: str,
) -> None:
    """Fails when a strict bot acting for a person reads a namespace its roles name but the
    person holds no grant on, answers it apart from a missing namespace, or keeps reading
    once the person's grant is revoked; an attribution bot reads it by its own roles."""
    org = unique_org("bot-strict")
    a, r_ns = f"a-{uuid.uuid4().hex[:6]}", f"r-{uuid.uuid4().hex[:6]}"
    missing = f"nope-{uuid.uuid4().hex[:6]}"
    for ns in (a, r_ns):
        _written(control_plane_url, org, ns)
    person = f"p-{uuid.uuid4().hex[:6]}@example.com"
    admin = _token(org, [a], role="admin", flags=None, subject="sa:bot-flags-admin")
    granted = {"org": org, "namespace": a, "subject": person, "role": "viewer"}
    assert _post(control_plane_url, admin, "grants.create", granted).status_code == 200
    ceiling = {a: "viewer", r_ns: "viewer"}
    strict = _token(
        org,
        [a, r_ns],
        role="viewer",
        flags={"acting_for": "strict"},
        subject="gateway",
        ns_roles=ceiling,
    )
    attribution = _token(
        org, [a, r_ns], role="viewer", flags=None, subject="gateway", ns_roles=ceiling
    )
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        who = c.get(
            "/v1/whoami",
            headers={"Authorization": f"Bearer {strict}", "X-Loom-On-Behalf-Of": person},
        ).json()
    if who.get("effective_subject") != person:
        pytest.skip("the server under test does not trust `gateway` (LOOM_TRUSTED_CALLERS)")
    assert who["acting_for_mode"] == "strict"
    assert sorted(c["namespace"] for c in who["ceiling"]) == sorted(ceiling)
    assert {c["role"] for c in who["ceiling"]} == {"viewer"}

    def search(token: str, ns: str) -> httpx.Response:
        body = {"org": org, "namespace": ns, "query": "launch"}
        return _post(control_plane_url, token, "memory.search", body, acting_for=person)

    assert search(strict, a).status_code == 200, search(strict, a).text[:300]
    refused = search(strict, r_ns)
    assert refused.status_code == 403 and "launch moved" not in refused.text
    assert _body(refused, r_ns) == _body(search(strict, missing), missing)
    assert search(attribution, r_ns).status_code == 200

    revoked = {"org": org, "namespace": a, "subject": person}
    assert _post(control_plane_url, admin, "grants.revoke", revoked).status_code == 200
    deadline = time.monotonic() + 60
    while search(strict, a).status_code == 200 and time.monotonic() < deadline:
        time.sleep(2)  # until the person's grant read past its cache says it is gone
    assert search(strict, a).status_code == 403


async def test_a_strict_bot_reads_a_repository_only_within_the_persons_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a strict bot acting for a person, its roles naming each repository below,
    reads one that person may not, or is refused one in other words than a namespace that
    does not exist: an org-readable repository is read with no grant; a standard one the
    person has not joined, and a restricted one they hold no direct grant on, answer as
    missing, with no hint about joining; a direct grant admits the restricted one; and an
    org-readable one answers as missing once neither its entry nor
    `LOOM_CODE_ORG_READABLE` makes it so. The gate runs in this process on the
    deployment's grant store, with the repositories as the deployment's entries."""
    from server.auth import gateway
    from server.auth.authz import check_authorized
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from server.settings import settings
    from tests.integration import _in_process

    org, tag = unique_org("bot-strict-code"), uuid.uuid4().hex[:6]
    readable, standard, restricted = (f"code-{kind}-{tag}" for kind in ("a", "b", "s"))
    missing = f"code-nope-{tag}"
    granted, ungranted, bot = f"pat-{tag}", f"lee-{tag}", f"sa:strict-{tag}"

    def entries(org_readable: bool) -> str:
        reach = (
            (readable, {"org_readable": org_readable}),
            (standard, {}),
            (restricted, {"classification": "restricted"}),
        )
        return json.dumps(
            [{"org": org, "namespace": ns, "repo": f"example/{ns}", **e} for ns, e in reach]
        )

    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    monkeypatch.setattr(settings, "code_org_readable", False)
    monkeypatch.setattr(settings, "code_repos_json", entries(True))
    monkeypatch.setattr(settings, "trusted_callers", bot)
    repositories = (readable, standard, restricted)
    token = AuthInfo(
        subject=bot,
        org=org,
        namespaces=repositories,
        roles=(),
        ns_roles=tuple((ns, "viewer") for ns in repositories),
        is_service_account=True,
        bot_flags=BotFlags(acting_for="strict"),
    )

    async def refusal(person: str, namespace: str) -> str | None:
        """The gate's refusal of the bot's read for `person`, the namespace's name blanked;
        None when it is admitted."""
        acting = gateway.effective_auth(token, person)
        try:
            await check_authorized(acting, Role.VIEWER, org, namespace)
        except PermissionError as e:
            return str(e).replace(namespace, "<ns>")
        return None

    async with _in_process.stores() as ch:
        now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        direct = {
            "org": org,
            "namespace": restricted,
            "subject": granted,
            "role": "viewer",
            "granted_at": now,
            "granted_by": "ops",
            "revoked_at": None,
            "version": 1,
            "status": "active",
        }
        await grant_rows(ch, [direct])
        gone = await refusal(ungranted, missing)
        assert gone is not None and "join" not in gone.lower(), gone
        assert await refusal(ungranted, readable) is None
        assert await refusal(ungranted, standard) == gone
        assert await refusal(ungranted, restricted) == gone
        assert await refusal(granted, restricted) is None
        monkeypatch.setattr(settings, "code_repos_json", entries(False))
        assert await refusal(ungranted, readable) == gone


def test_the_fleet_reports_bot_flags_enforced(
    control_plane_url: str, mint_test_token: Mint
) -> None:
    token = mint_test_token(org=unique_org("bot-caps"), roles=["viewer"])
    r = _post(control_plane_url, token, "ops.capabilities", {})
    assert r.status_code == 200, r.text[:300]
    assert r.json()["bot_flags"] == "enforced"


def test_public_holds_no_grant_on_a_plain_namespace(
    control_plane_url: str, mint_test_token: Mint
) -> None:
    """Fails when a grant is written under `public` on a namespace that is not a shared
    collection, the one place a public grant is held."""
    base, org, ns = control_plane_url, unique_org("bot-public"), f"team-{_hex()}"
    _stores(base, lambda ch: register_rows(ch, [_namespace(org, ns)]))
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"])
    for subject in ("public", "Public"):
        r = _post(
            base,
            admin,
            "grants.create",
            {"org": org, "namespace": ns, "subject": subject, "role": "viewer"},
        )
        assert r.status_code == 422, r.text[:300]
        assert "shared collections only" in r.json()["detail"]["message"], r.text[:300]
    grants = _stores(base, lambda ch: stored_grants(ch, org))
    assert "public" not in {str(g["subject"]).lower() for g in grants}


def test_a_grant_an_older_account_named_public_holds_is_its_persons_until_revoked(
    control_plane_url: str, mint_test_token: Mint
) -> None:
    """Fails when a grant under the handle `public`, which an account made before the
    handle was reserved holds, stops serving its person's verified email before it is
    revoked, survives a revoke of that email, or when a new grant to the email is written
    under the handle."""
    base, org = control_plane_url, unique_org("bot-tie")
    team, other, email = f"team-{_hex()}", f"other-{_hex()}", f"x-{_hex()}@example.com"

    async def seed(ch: Any) -> None:
        account = _namespace(org, "home-public", owner="public", contact=email)
        await register_rows(ch, [account, _namespace(org, team), _namespace(org, other)])
        await grant_rows(ch, [_grant(org, team, "public", "writer")])

    _stores(base, seed)
    person = mint_test_token(
        org=org, namespaces=["*"], roles=["viewer"], subject=email, is_service_account=False
    )
    admin = mint_test_token(org=org, namespaces=[team, other], roles=["admin"])
    fact = {"org": org, "namespace": team, "agent": "itest", "memory_key": "fact/1"}
    wrote = _post(base, person, "memory.set", {**fact, "value": _FACT})
    assert wrote.status_code == 200, wrote.text[:300]
    revoked = _post(base, admin, "grants.revoke", {"org": org, "namespace": team, "subject": email})
    assert revoked.status_code == 200 and revoked.json()["revoked"] is True, revoked.text[:300]
    wait_until(
        lambda: _post(base, person, "memory.set", {**fact, "value": "x"}).status_code == 403,
        max_wait=30,
        description="the revoked grant refuses the write",
    )
    r = _post(
        base,
        admin,
        "grants.create",
        {"org": org, "namespace": other, "subject": email, "role": "viewer"},
    )
    assert r.status_code == 422, r.text[:300]
    assert r.json()["detail"]["reason"] == "public_reserved"
    grants = _stores(base, lambda ch: stored_grants(ch, org))
    assert [g for g in grants if g["namespace"] == other] == []


@pytest.mark.slow
def test_self_signup_gives_no_account_the_name_public(control_plane_url: str) -> None:
    """Fails when self-signup makes an account whose login handle is the reserved
    subject `public`."""
    from server.identity.store import namespaces as namespaces_repo

    org = unique_org("bot-signup")
    signup = {
        "namespace": "public",
        "email": f"x-{_hex()}@example.com",
        "password": "a long sign-up passphrase",
        "ttl_days": 1,
    }
    with loom_server(
        "public-signup", {"LOOM_SELF_SIGNUP": "open", "LOOM_SELF_SIGNUP_ORG": org}
    ) as url:
        r = httpx.post(f"{url}/v1/auth/self-signup", json=signup, timeout=30.0)
    assert r.status_code == 422, r.text[:300]
    assert r.json()["detail"]["reason"] == "public_reserved"
    assert _stores(control_plane_url, lambda ch: namespaces_repo.fetch_row(org, "public")) is None
