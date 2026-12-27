"""`audit.reads` against a live server: who reads which receipts, the filters, the pages.

Receipts are written straight into both tables, so each case knows the rows it should get
back. A namespace's admin reads its ordinary receipts, a viewer is refused, a platform
admin also reads the org's private receipts but none of a restricted namespace it holds no
grant on, another org's caller gets what a missing namespace gets, an org admin reads no
restricted namespace or collection it only views, each filter returns exactly the rows it
matches and only in the caller's view, a person matches by subject as by address, 120
receipts page as 50, 50 and 20 through `next` and the SDK's iterator, and a read of
receipts writes no audit row but the access row a restricted namespace's reads leave. A
continuation's lifetime is pinned in the unit tests with a fake clock: shortening the live
setting here would expire the parked search pages of every case running beside it.

Two cases read the receipts real reads write: a bot's listing of three mirrored copies is
one request of three private receipts in the platform admin's view, and a person's read in
a run names the persons its ledger row and its run name.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from server.auth.jwt import mint_token  # noqa: E402
from server.core.ch import get_client  # noqa: E402
from tests.integration import _in_process  # noqa: E402
from tests.integration._eventually import (  # noqa: E402
    eventually,
    wait_until,
)
from tests.integration._resources import (  # noqa: E402
    ch_client_from_env,
    grant_rows,
    register_rows,
    unique_org,
)

ORG = unique_org("audit-reads")
OTHER_ORG = unique_org("audit-reads-other")
_COLUMNS = [
    "ts",
    "org",
    "namespace",
    "kind",
    "item_key",
    "operation",
    "request_id",
    "actor",
    "bot",
    "person",
    "audience",
    "source_id",
    "leg",
    "credential_mode",
    "run_id",
]


def _ns(label: str) -> str:
    return f"ar-{label}-{uuid.uuid4().hex[:6]}"


def _receipt(namespace: str, n: int, *, org: str = ORG, **values: Any) -> dict[str, Any]:
    """Receipt `n` of `namespace`, `n` minutes old: inside the default 24-hour window."""
    return {
        "ts": datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=n + 1),
        "org": org,
        "namespace": namespace,
        "kind": "memory",
        "item_key": f"k{n}",
        "operation": "memory.search",
        "request_id": f"req-{namespace}-{n}",
        "actor": "reader@example.com",
        "bot": "",
        "person": "",
        "audience": [],
        "source_id": "",
        "leg": "indexed",
        "credential_mode": "",
        "run_id": "",
        **values,
    }


def _insert(ch: Any, table: str, rows: list[dict[str, Any]]) -> None:
    ch.insert(table, [[row[c] for c in _COLUMNS] for row in rows], column_names=_COLUMNS)


def _seed(table: str, rows: list[dict[str, Any]]) -> None:
    """`rows` into `table` through a client of its own, closed once they are written, for
    a fixture made once for the module: `ch_client` lives for one test, so such a fixture
    cannot ask for it. It inserts as `ch_client` does."""
    client = ch_client_from_env(
        settings={"async_insert": 0, "wait_for_async_insert": 1, "insert_deduplicate": 0}
    )
    try:
        _insert(client, table, rows)
    finally:
        client.close()


def _admin(namespace: str) -> str:
    """A token holding admin on `namespace` alone."""
    return mint_token(
        subject=f"admin-{namespace}",
        org=ORG,
        namespaces=[namespace],
        roles=["admin"],
        ttl_seconds=600,
    )


def _post(
    base_url: str, token: str, body: dict[str, Any], op: str = "audit.reads"
) -> httpx.Response:
    return httpx.post(
        f"{base_url}/v1/{op}",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )


def _person_token(org: str, namespaces: list[str], roles: list[str], subject: str) -> str:
    return mint_token(
        subject=subject,
        org=org,
        namespaces=namespaces,
        roles=roles,
        ttl_seconds=600,
        is_service_account=False,
    )


def _refused(response: httpx.Response) -> None:
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "AUTH_INSUFFICIENT"


def _walk(base_url: str, token: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    """Every row of the pages `body` starts, each later page sent as `next` names it."""
    rows: list[dict[str, Any]] = []
    while True:
        page = _post(base_url, token, body)
        assert page.status_code == 200, page.text
        out = page.json()
        rows += out["rows"]
        if not out.get("next"):
            return rows
        body = out["next"]["arguments"]


def _ledger(ch: Any, subject: str) -> list[dict[str, str]]:
    """The `args` of each ledger row of `audit.reads` that `subject` called."""
    rows = ch.query(
        "SELECT args FROM loom.agent_events WHERE operation = 'audit.reads'"
        " AND subject = {subject:String} AND ts > now() - INTERVAL 1 HOUR",
        parameters={"subject": subject},
    ).result_rows
    return [dict(args) for (args,) in rows]


def _audit_rows(ch: Any, org: str, namespace: str) -> list[tuple[str, str, str]]:
    return [
        (str(event), str(actor), str(rid))
        for event, actor, rid in ch.query(
            "SELECT event_type, actor, request_id FROM loom.audit_log"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": org, "ns": namespace},
        ).result_rows
    ]


def _keys(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return [row["item_key"] for row in response.json()["rows"]]


@pytest.fixture(scope="module")
def shape() -> dict[str, str]:
    """Two namespaces of the org with three ordinary receipts each, and three private
    receipts of a mirror leg, all read by one reader no other case names."""
    n1, n2 = _ns("n1"), _ns("n2")
    reader = f"shape-{uuid.uuid4().hex[:6]}@example.com"
    ordinary = [_receipt(ns, i, actor=reader) for ns in (n1, n2) for i in range(3)]
    _seed("loom.read_receipts", ordinary)
    mirror = f"acl-{uuid.uuid4().hex[:24]}"
    private = [
        _receipt(mirror, 10 + i, operation="knowledge.get", leg="live", actor=reader)
        for i in range(3)
    ]
    _seed("loom.read_receipts_private", private)
    return {"n1": n1, "n2": n2, "reader": reader}


@pytest.fixture(scope="module")
def tokens(shape: dict[str, str]) -> dict[str, str]:
    def mint(org: str, namespaces: list[str], roles: list[str], subject: str) -> str:
        return mint_token(
            subject=subject,
            org=org,
            namespaces=namespaces,
            roles=roles,
            ttl_seconds=600,
            is_service_account=True,
        )

    return {
        "n1_admin": mint(ORG, [shape["n1"]], ["admin"], "n1-admin"),
        "n1_viewer": mint(ORG, [shape["n1"]], ["viewer"], "n1-viewer"),
        "platform": mint(ORG, ["*"], ["platform_admin"], "platform"),
        "other_org": mint(OTHER_ORG, ["*"], ["org_admin", "admin"], "other-admin"),
    }


def test_audit_reads_out_of_reach_answers_as_missing(
    control_plane_url: str, shape: dict[str, str], tokens: dict[str, str]
) -> None:
    """Another org's admin naming the org's namespace gets the answer a namespace nobody
    registered gets, and no receipt of it."""
    real = _post(control_plane_url, tokens["other_org"], {"org": ORG, "namespace": shape["n1"]})
    missing = _post(control_plane_url, tokens["other_org"], {"org": ORG, "namespace": _ns("none")})
    assert real.status_code == missing.status_code, (real.text, missing.text)
    assert shape["n1"] not in real.text
    if real.status_code == 200:
        assert real.json()["rows"] == missing.json()["rows"] == []


def test_a_viewer_is_refused_and_the_namespaces_admin_served(
    control_plane_url: str, shape: dict[str, str], tokens: dict[str, str]
) -> None:
    named = {"org": ORG, "namespace": shape["n1"]}
    refused = _post(control_plane_url, tokens["n1_viewer"], named)
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert sorted(_keys(_post(control_plane_url, tokens["n1_admin"], named))) == ["k0", "k1", "k2"]
    # Unnamed, the admin's view is every namespace it administers: n1 alone.
    page = _post(control_plane_url, tokens["n1_admin"], {"org": ORG})
    assert {row["namespace"] for row in page.json()["rows"]} == {shape["n1"]}
    assert all(row["store"] == "ordinary" for row in page.json()["rows"])


def test_only_a_platform_admin_reads_the_private_receipts(
    control_plane_url: str, shape: dict[str, str], tokens: dict[str, str]
) -> None:
    # The reader filter keeps each page to this case's receipts, whatever other cases
    # write into the org and whenever they run.
    body = {"org": ORG, "actor": [shape["reader"]]}
    admin = _post(control_plane_url, tokens["n1_admin"], body).json()
    assert admin["private_read"] is False
    assert {(row["store"], row["namespace"]) for row in admin["rows"]} == {
        ("ordinary", shape["n1"])
    }
    platform = _post(control_plane_url, tokens["platform"], body).json()
    assert platform["private_read"] is True
    private = [row for row in platform["rows"] if row["store"] == "private"]
    assert len(private) == 3
    # A private receipt names no version and no hash, and its namespace as a code.
    assert {row["namespace"] for row in private} == {"mirror"}
    assert all(row["version"] is None and row["content_sha256"] is None for row in private)
    ordinary = {row["namespace"] for row in platform["rows"] if row["store"] == "ordinary"}
    assert ordinary == {shape["n1"], shape["n2"]}


def test_each_filter_returns_exactly_the_rows_it_matches(
    control_plane_url: str, ch_client: Any, tokens: dict[str, str]
) -> None:
    ns = _ns("filters")
    rows = [
        _receipt(ns, 0, actor="ann@example.com"),
        _receipt(ns, 1, actor="bob@example.com", bot="helper"),
        _receipt(ns, 2, person="Cy@Example.com"),
        _receipt(ns, 3, audience=["user:cy@example.com"]),
        _receipt(ns, 4, source_id="src-1", kind="document", item_key="https://example.com/a"),
        _receipt(ns, 5, request_id="req-shared"),
        _receipt(ns, 6, request_id="req-shared"),
        _receipt(ns, 7, run_id="run-1"),
        _receipt(ns, 8, run_id="run-1"),
        _receipt(ns, 9, run_id="run-2"),
    ]
    _insert(ch_client, "loom.read_receipts", rows)
    token = _admin(ns)

    def keys(**body: Any) -> list[str]:
        return sorted(_keys(_post(control_plane_url, token, {"org": ORG, "namespace": ns, **body})))

    assert keys(actor=["ann@example.com"]) == ["k0"]
    assert keys(actor=["ann@example.com", "bob@example.com"]) == ["k0", "k1"]
    assert keys(bot="helper") == ["k1"]
    # A person matches as the reader, the person read for or a member of the audience, in
    # any case.
    assert keys(person="cy@example.com") == ["k2", "k3"]
    assert keys(source_id="src-1") == ["https://example.com/a"]
    assert keys(item={"kind": "document", "key": "https://example.com/a"}) == [
        "https://example.com/a"
    ]
    assert keys(request_id="req-shared") == ["k5", "k6"]
    assert keys(run="run-1") == ["k7", "k8"]
    # A window that holds none of them.
    now = datetime.now(UTC)
    earlier = {"since": (now - timedelta(hours=3)).isoformat()}
    assert keys(**earlier, until=(now - timedelta(hours=2)).isoformat()) == []


def test_a_person_filter_matches_the_person_by_subject_and_by_email(
    control_plane_url: str, ch_client: Any
) -> None:
    """The directory ties the subject `u-<tag>` to its address: a filter by either spelling
    returns the receipts that name the person under either, as the reader, the person read
    for and in the audience, and none of another person's."""
    tag = uuid.uuid4().hex[:6]
    subject, email, ns = f"u-{tag}", f"u-{tag}@example.com", _ns("subject")
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    account = {
        "org": ORG,
        "namespace": f"home-{tag}",
        "owner_email": subject,
        "contact_email": email,
        "description": "",
        "active": True,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }

    async def seed() -> None:
        await register_rows(get_client(), [account])

    _in_process.run(seed)
    rows = [
        _receipt(ns, 0, actor=subject),
        _receipt(ns, 1, person=email),
        _receipt(ns, 2, audience=[f"user:{subject}"]),
        _receipt(ns, 3, audience=[f"user:{email.upper()}"]),
        _receipt(ns, 4, actor="someone@example.com", person="else@example.com"),
    ]
    _insert(ch_client, "loom.read_receipts", rows)
    token = _admin(ns)
    for person in (subject, email):
        body = {"org": ORG, "namespace": ns, "person": person}
        assert sorted(_keys(_post(control_plane_url, token, body))) == ["k0", "k1", "k2", "k3"]


def test_120_receipts_page_as_50_50_and_20_through_next(
    control_plane_url: str, ch_client: Any
) -> None:
    ns = _ns("pages")
    _insert(ch_client, "loom.read_receipts", [_receipt(ns, i) for i in range(120)])
    token = _admin(ns)
    body: dict[str, Any] = {"org": ORG, "namespace": ns}
    sizes: list[int] = []
    seen: list[str] = []
    while True:
        page = _post(control_plane_url, token, body)
        assert page.status_code == 200, page.text
        out = page.json()
        sizes.append(len(out["rows"]))
        seen += [row["receipt_id"] for row in out["rows"]]
        if not out.get("next"):
            break
        assert out["next"]["op"] == "audit.reads"
        body = out["next"]["arguments"]
    assert sizes == [50, 50, 20]
    assert len(set(seen)) == 120
    whole = _post(control_plane_url, token, {"org": ORG, "namespace": ns, "limit": 500}).json()
    assert [row["receipt_id"] for row in whole["rows"]] == seen
    assert whole.get("next") is None


def test_reading_receipts_writes_no_audit_row(
    control_plane_url: str, ch_client: Any, shape: dict[str, str], tokens: dict[str, str]
) -> None:
    page = _post(control_plane_url, tokens["n1_admin"], {"org": ORG, "namespace": shape["n1"]})
    assert page.status_code == 200, page.text
    rid = page.headers["X-Request-Id"]

    def ledger() -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.agent_events WHERE org = {org:String}"
                " AND operation = 'audit.reads' AND request_id = {rid:String}",
                parameters={"org": ORG, "rid": rid},
            ).result_rows[0][0]
        )

    wait_until(ledger, max_wait=30, description="the read's ledger row")
    audit = ch_client.query(
        "SELECT count() FROM loom.audit_log WHERE org = {org:String} AND request_id = {rid:String}",
        parameters={"org": ORG, "rid": rid},
    ).result_rows[0][0]
    assert audit == 0


@dataclass(frozen=True)
class Restricted:
    """An org holding a restricted namespace that is no repository, an ordinary one and
    a mirror's private receipts; its restricted namespace's admin (a direct admin grant
    and a token naming it), an org admin holding only a direct viewer grant there and a
    token naming it, and a platform admin holding none."""

    org: str
    restricted: str
    plain: str
    admin: str
    org_admin: str
    platform: str
    admin_subject: str


@pytest.fixture(scope="module")
def restricted() -> Restricted:
    org = unique_org("audit-reads-restricted")
    r1, plain = _ns("r1"), _ns("plain")
    admin, org_admin = "r1-admin@example.com", "org-admin@example.com"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    namespaces = [
        {
            "org": org,
            "namespace": ns,
            "owner_email": "owner@example.com",
            "description": "",
            "active": True,
            "visibility": "private",
            "classification": classification,
            "created_at": now,
            "updated_at": now,
        }
        for ns, classification in ((r1, "restricted"), (plain, "standard"))
    ]
    grants = [
        {
            "org": org,
            "namespace": r1,
            "subject": subject,
            "role": role,
            "granted_at": now,
            "granted_by": "owner@example.com",
            "revoked_at": None,
            "version": 1,
            "status": "active",
        }
        for subject, role in ((admin, "admin"), (org_admin, "viewer"))
    ]

    async def seed() -> None:
        # Before any request names the org, so no snapshot of it lacks the restriction.
        await register_rows(get_client(), namespaces)
        await grant_rows(get_client(), grants)

    _in_process.run(seed)
    _seed("loom.read_receipts", [_receipt(ns, i, org=org) for ns in (r1, plain) for i in range(3)])
    mirror = f"acl-{uuid.uuid4().hex[:24]}"
    # A marked request's receipt under the restricted namespace, and a mirror leg's.
    private = [_receipt(r1, 10, org=org, leg="live"), _receipt(mirror, 11, org=org, leg="live")]
    _seed("loom.read_receipts_private", private)
    return Restricted(
        org=org,
        restricted=r1,
        plain=plain,
        admin=_person_token(org, [r1], ["admin"], admin),
        org_admin=_person_token(org, ["*", r1], ["org_admin"], org_admin),
        platform=mint_token(
            subject="ar-platform",
            org=org,
            namespaces=["*"],
            roles=["platform_admin"],
            ttl_seconds=600,
        ),  # fmt: skip
        admin_subject=admin,
    )


def test_each_read_of_a_restricted_namespace_leaves_one_access_row_and_no_other(
    control_plane_url: str, ch_client: Any, restricted: Restricted
) -> None:
    """Its admin is served its ordinary receipts, and each call leaves exactly the one
    `namespace.restricted_access` row naming the caller that any read admitted there
    leaves."""
    named = {"org": restricted.org, "namespace": restricted.restricted}
    rids = []
    for _ in range(2):
        page = _post(control_plane_url, restricted.admin, named)
        assert sorted(_keys(page)) == ["k0", "k1", "k2"]
        assert page.json()["private_read"] is False
        rids.append(page.headers["X-Request-Id"])

    def rows() -> list[tuple[str, str, str]]:
        found = _audit_rows(ch_client, restricted.org, restricted.restricted)
        mine = [row for row in found if row[2] in rids]
        return mine if {rid for *_, rid in mine} == set(rids) else []

    found = wait_until(rows, max_wait=30, description="the access rows")
    assert sorted(rid for *_, rid in found) == sorted(rids)
    for event, actor, _ in found:
        assert event == "namespace.restricted_access"
        assert restricted.admin_subject in actor


def test_an_org_admin_reads_no_restricted_namespace_it_only_views(
    control_plane_url: str, restricted: Restricted
) -> None:
    """The org-wide view never holds a namespace whose own view refuses the caller: an org
    admin with a viewer grant on the restricted namespace and a token naming it reads the
    org's other receipts, none of the restricted namespace's, and naming it is refused."""
    page = _post(control_plane_url, restricted.org_admin, {"org": restricted.org})
    assert page.status_code == 200, page.text
    shown = {row["namespace"] for row in page.json()["rows"]}
    assert restricted.plain in shown and restricted.restricted not in shown
    named = {"org": restricted.org, "namespace": restricted.restricted}
    _refused(_post(control_plane_url, restricted.org_admin, named))


def test_a_platform_admin_reads_no_restricted_namespace_it_holds_no_grant_on(
    control_plane_url: str, restricted: Restricted
) -> None:
    """Neither store's receipts of the restricted namespace are in the platform admin's
    org-level view, while a mirror's private receipt is, as `mirror`."""
    out = _post(control_plane_url, restricted.platform, {"org": restricted.org}).json()
    assert out["private_read"] is True
    ordinary = {row["namespace"] for row in out["rows"] if row["store"] == "ordinary"}
    assert restricted.plain in ordinary and restricted.restricted not in ordinary
    private = [row for row in out["rows"] if row["store"] == "private"]
    assert [row["namespace"] for row in private] == ["mirror"]


def test_an_org_admin_viewing_a_collection_reads_none_of_its_receipts(
    control_plane_url: str, ch_client: Any
) -> None:
    """A collection's receipts are its admins': an org admin holding only a viewer grant
    on it reads none of them in its org-level view, and naming it is refused."""
    tag = uuid.uuid4().hex[:6]
    col, viewer = f"col-ar-{tag}", f"org-admin-{tag}@example.com"
    owner = _person_token(ORG, [col], ["admin"], f"col-owner-{tag}@example.com")
    for op, body in (
        ("collection.create", {"org": ORG, "namespace": col}),
        ("grants.create", {"org": ORG, "namespace": col, "subject": viewer, "role": "viewer"}),
    ):
        r = _post(control_plane_url, owner, body, op)
        assert r.status_code == 200, f"{op}: {r.text}"
    # One source's receipts in the collection and in an ordinary namespace of the org.
    plain, source = _ns("beside"), f"src-{tag}"
    rows = [_receipt(ns, i, source_id=source) for ns in (col, plain) for i in range(2)]
    _insert(ch_client, "loom.read_receipts", rows)
    named = {"org": ORG, "namespace": col, "source_id": source}
    assert sorted(_keys(_post(control_plane_url, owner, named))) == ["k0", "k1"]
    org_admin = _person_token(ORG, ["*"], ["org_admin"], viewer)
    page = _post(control_plane_url, org_admin, {"org": ORG, "source_id": source})
    assert page.status_code == 200, page.text
    assert {row["namespace"] for row in page.json()["rows"]} == {plain}
    _refused(_post(control_plane_url, org_admin, named))


def test_a_person_filter_returns_only_the_rows_of_the_callers_view(
    control_plane_url: str, ch_client: Any
) -> None:
    """A person with receipts in n1 and n2, as the reader, the person read for and in the
    audience: n1's admin's person and actor filters return n1's rows alone, named or
    org-level, the rows they return were the person to have none in n2."""
    person = f"x-{uuid.uuid4().hex[:6]}@example.com"
    n1, n2 = _ns("px1"), _ns("px2")

    def rows(ns: str) -> list[dict[str, Any]]:
        return [
            _receipt(ns, 0, actor=person),
            _receipt(ns, 1, person=person),
            _receipt(ns, 2, audience=[f"user:{person}"]),
            _receipt(ns, 3),
        ]

    _insert(ch_client, "loom.read_receipts", rows(n1) + rows(n2))
    token = _admin(n1)
    for filters, keys in (({"person": person}, ["k0", "k1", "k2"]), ({"actor": [person]}, ["k0"])):
        for scope in ({"namespace": n1}, {}):
            page = _post(control_plane_url, token, {"org": ORG, **scope, **filters})
            assert sorted(_keys(page)) == keys, (filters, scope)
            assert {row["namespace"] for row in page.json()["rows"]} == {n1}


@pytest.fixture(scope="module")
def walked() -> dict[str, str]:
    """A person with 120 receipts in one namespace: 40 as the reader, 40 as the person
    read for and 40 in the audience, and the namespace's admin."""
    person, ns = f"walk-{uuid.uuid4().hex[:6]}@example.com", _ns("walk")
    values = ({"actor": person}, {"person": person}, {"audience": [f"user:{person}"]})
    rows = [_receipt(ns, i, **values[i % 3]) for i in range(120)]
    _seed("loom.read_receipts", rows + [_receipt(ns, 200 + i) for i in range(5)])
    return {"person": person, "ns": ns, "token": _admin(ns), "subject": f"admin-{ns}"}


async def test_the_pages_and_the_sdk_iterator_yield_a_persons_receipts_once_each(
    control_plane_url: str, ch_client: Any, walked: dict[str, str]
) -> None:
    """Followed by `next` and through the SDK's iterator, a person's 120 receipts arrive
    once each; no call writes an audit row, and no ledger row's `args` name the person."""
    from loom import Agent

    body = {"org": ORG, "namespace": walked["ns"], "person": walked["person"]}
    pages = [row["receipt_id"] for row in _walk(control_plane_url, walked["token"], body)]
    async with Agent(
        org=ORG,
        namespace=walked["ns"],
        agent="auditor",
        base_url=control_plane_url,
        api_key=walked["token"],
    ) as admin:
        iterated = [
            row["receipt_id"]
            async for row in admin.audit.reads(namespace=walked["ns"], person=walked["person"])
        ]
    assert len(pages) == len(set(pages)) == 120
    assert sorted(iterated) == sorted(pages)

    # 50, 50 and 20 each way.
    ledger = wait_until(
        lambda: (found := _ledger(ch_client, walked["subject"])) and len(found) >= 6 and found,
        max_wait=30,
        description="the ledger rows of the calls",
    )
    assert not [args for args in ledger if walked["person"] in args.values()]
    assert _audit_rows(ch_client, ORG, walked["ns"]) == []


def test_loom_call_reads_one_page_and_writes_no_audit_row(
    control_plane_url: str,
    ch_client: Any,
    walked: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from loom import cli

    monkeypatch.setenv("LOOM_API_KEY", walked["token"])
    body = {"org": ORG, "namespace": walked["ns"], "person": walked["person"]}
    capsys.readouterr()
    code = cli.main(
        ["call", "audit.reads", "--data", json.dumps(body), "--server", control_plane_url]
    )
    out, err = capsys.readouterr()
    assert code == 0, err
    page = json.loads(out)
    assert len(page["rows"]) == 50 and page["next"]["op"] == "audit.reads"
    wait_until(
        lambda: _ledger(ch_client, walked["subject"]), max_wait=30, description="a ledger row"
    )
    assert _audit_rows(ch_client, ORG, walked["ns"]) == []


@pytest.mark.skip(reason="needs labelled reads, which no write path records")
def test_a_labelled_read_in_a_collection_lists_only_as_a_private_receipt() -> None:
    """A read of a labelled item in a collection leaves its receipt in the private store
    alone: the platform admin's page lists it as `private`, the collection admin's none."""


async def test_a_bots_listing_of_three_mirrored_copies_is_one_request_of_three_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bot b1, acting for a person, lists a namespace whose mirrored source holds three
    copies anyone may read. The one request leaves three receipts in the private store, and
    the platform admin's `audit.reads` by its request id lists exactly those rows, each
    naming the bot, the person, no audience (a copy is never read for an audience), the
    source and the credential mode of an indexed copy, under `mirror` with no version and
    no hash. The handlers run here as the transport runs them, on a server that requires
    auth, which is where a copy is served."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import instances, request_work
    from server.core.logging_config import request_id_var
    from server.insights.api.models_reads import AuditReadsInput
    from server.knowledge.api.models_knowledge import KnowledgeListInput
    from server.knowledge.domain.access_list import AccessList, to_json
    from server.memory.store import read_receipts as store
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.settings import settings
    from tests.integration import _mirrored_copy

    async def current(*_: Any) -> bool:
        return True

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    # This process sends no heartbeat: every replica reads as at the receipt tables'
    # migration, so receipts are written and `audit.reads` serves.
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": store.MIGRATION_V2}])
    monkeypatch.setattr(instances, "fleet_at_cached", current)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    ns, person, rid = _ns("bot"), "pat@example.com", f"ar-bot-{uuid.uuid4().hex[:12]}"
    # A trusted bot acting for a person, as `gateway.effective_auth` makes its token.
    bot = AuthInfo(
        subject=person,
        org=ORG,
        namespaces=(ns,),
        roles=(Role.VIEWER,),
        is_service_account=True,
        impersonated_by="sa:b1",
    )
    platform = AuthInfo(
        subject="ops@example.com",
        org=ORG,
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )

    async def served(op: str, input: Any, auth: AuthInfo, request_id: str) -> Any:
        """One request in a task of its own, as the transport runs it."""

        async def call() -> Any:
            set_current_auth(auth)
            request_id_var.set(request_id)
            with request_work.bind(request_work.RequestWork()):
                return await OPERATIONS_BY_NAME[op].handler(input)

        return await asyncio.create_task(call())

    async def listed_by_request() -> Any:
        out = await served(
            "audit.reads", AuditReadsInput(org=ORG, request_id=rid), platform, f"{rid}-audit"
        )
        return out if len(out.rows) == 3 else None

    async with _in_process.stores() as ch:
        anyone = AccessList(anyone=True)
        copy = await _mirrored_copy.install(ORG, ns, "the first copy", anyone)
        addresses = [copy.uri]
        for n in (2, 3):
            addresses.append(f"gdrive:copy-{n}#{copy.source}")
            await _mirrored_copy.document(
                ORG, copy.mirror, addresses[-1], f"copy {n}", title=f"Copy {n}",
                access_json=to_json(anyone), tags=(f"source-id:{copy.source}",),
            )  # fmt: skip
        listing = await served(
            "knowledge.list", KnowledgeListInput(org=ORG, namespace=ns), bot, rid
        )
        out = await eventually(listed_by_request, max_wait=30, description="three receipts")
        stored = await ch.query_all(
            "SELECT toString(receipt_id) AS id FROM loom.read_receipts_private"
            " WHERE org = {org:String} AND request_id = {rid:String}",
            params={"org": ORG, "rid": rid},
        )

    assert len(listing.rows) == 3
    assert out.private_read is True
    assert sorted(row.receipt_id for row in out.rows) == sorted(str(r["id"]) for r in stored)
    assert sorted(row.item_key for row in out.rows) == sorted(addresses)
    for row in out.rows:
        assert (row.store, row.namespace, row.request_id) == ("private", "mirror", rid)
        assert (row.version, row.content_sha256) == (None, None)
        assert (row.kind, row.leg) == ("list_entry", "indexed")
        assert (row.bot, row.person, row.audience) == ("b1", person, [])
        assert (row.source_id, row.credential_mode) == (copy.source, "")


@pytest.mark.lite_differs(
    "insights.query answers 503 ANALYSIS_UNAVAILABLE: SQL access runs as the analyst user, "
    "which chDB does not have"
)
def test_a_receipt_names_the_persons_its_ledger_row_and_its_run_name(
    control_plane_url: str,
) -> None:
    """A person reads a memory in a run, for an end user. The receipt the namespace's admin
    lists names the person as the reader and as the person read for, and the user and run,
    as the request's ledger row names them to the namespace's viewer through
    `insights.query`, and as `run.list` by the served key names the run and its user."""
    tag = uuid.uuid4().hex[:8]
    ns, reader, rid = _ns("persons"), f"pat-{tag}@example.com", f"ar-persons-{tag}"
    writer = _person_token(ORG, [ns], ["writer"], reader)
    viewer = _person_token(ORG, [ns], ["viewer"], f"viewer-{tag}@example.com")
    admin = _admin(ns)
    identity = {"org": ORG, "namespace": ns, "agent": "w", "user_id": f"end-{tag}"}

    def call(op: str, body: dict[str, Any], token: str = writer, **headers: str) -> Any:
        r = httpx.post(
            f"{control_plane_url}/v1/{op}",
            json=body,
            headers={"Authorization": f"Bearer {token}", **headers},
            timeout=30.0,
        )
        assert r.status_code == 200, f"{op}: {r.text}"
        return r.json()

    call("memory.set", {**identity, "memory_key": "plan", "value": "the plan holds"})
    run = call("run.begin", {**identity, "goal": "answer from the plan"})["run_id"]
    read = call(
        "memory.get", {**identity, "memory_key": "plan"},
        **{"X-Loom-Run-Id": run, "X-Request-Id": rid},
    )  # fmt: skip
    assert read["found"], read

    def receipt() -> dict[str, Any]:
        rows = call("audit.reads", {"org": ORG, "namespace": ns, "request_id": rid}, admin)
        return dict(rows["rows"][0]) if rows["rows"] else {}

    def ledger() -> list[list[Any]]:
        sql = (
            "SELECT subject, user_id, run_id FROM loom.analysis_agent_events"
            f" WHERE request_id = '{rid}'"
        )
        return list(
            call("insights.query", {"org": ORG, "namespace": ns, "sql": sql}, viewer)["rows"]
        )

    got = wait_until(receipt, max_wait=30, description="the read's receipt")
    [(subject, user, ledger_run)] = wait_until(ledger, max_wait=30, description="its ledger row")
    by_key = {"org": ORG, "namespace": ns, "served_key": "plan"}
    runs = wait_until(
        lambda: call("run.list", by_key, viewer)["runs"],
        max_wait=30,
        description="the run the key was served to",
    )
    assert (got["actor"], got["person"], got["audience"]) == (reader, reader, [])
    assert (got["user_id"], got["run_id"]) == (identity["user_id"], run)
    assert (subject, user, ledger_run) == (got["actor"], got["user_id"], got["run_id"])
    assert [(r["run_id"], r["user_id"]) for r in runs] == [(got["run_id"], got["user_id"])]
