"""A grant of a collection to `public`, against a live server that requires a bearer.

The person `ana`, an org admin, makes each case's collection P and its child C, each
with a document of a word of its own. A dry run counts what the grant opens and grants
nothing; the confirm with the dry run's hash grants, answering the dry run's counts and
those taken again; a new grant on P, a removal that starts to lapse or another admin's dry
run refuses the confirm, and so does a restriction of P. The grant opens P alone to a read
for the audience `public`, and to a child token of an org member, never C until C is
granted itself, and a collection moved under P stays closed to it; a read for an audience
counts the matches it withheld. A collection detached from P withholds the rows its
parent's `everyone` lent their removals. An admin of a collection who is not an org admin
is refused, an org admin with no grant on P is answered as for a missing collection, and a
dry run reads alike whatever a place its caller cannot read holds. The command line's pair
answers as the HTTP calls do. What a move or the confirm journals is in
`test_governance_routes.py`, which reads the journal in its own process.

The delegated child token's case skips on a server with delegation off, and the strict
one where the server does not trust `gateway`; the cases that seed a ClickHouse table
skip under the Postgres authority, which keeps those rows in Postgres.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from tests.integration._audience_world import without_request_id
from tests.integration._eventually import ACL_OPS, acl_change_adopted, wait_until
from tests.integration._resources import auth_on_sync, past_rate_limit_sync, unique_org
from tests.integration.test_label_lapse_reads import _skip_under_postgres

PHRASE = "quarterly renewal plan"
TEXT = "The quarterly plan names three goals for the team."
# A grant change binds every process at its next watermark poll, and a read.
_POLL_S = float(os.environ.get("LOOM_ACL_WATERMARK_POLL_SECONDS", "1")) + 5.0


@pytest.fixture(scope="module", autouse=True)
def _server_requires_a_bearer(control_plane_url: str) -> None:
    """Who may grant public is checked only where a call needs a bearer, so the file skips
    on a server that admits one without (the numbered integration parts run with auth
    off)."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("the server admits a call without a bearer: run with LOOM_AUTH_REQUIRED=true")


@dataclass
class Org:
    base: str
    org: str
    mint: Callable[..., str]

    def token(self, subject: str, *roles: str, namespaces: tuple[str, ...] = ("*",)) -> str:
        """A dashboard session of the person `subject`, pinned to no user: a first-party
        one, so an org admin's own authority (`authz.org_wide_admin`) holds on it."""
        return self.mint(
            org=self.org,
            namespaces=list(namespaces),
            roles=list(roles),
            subject=subject,
            is_service_account=False,
            session_id=uuid.uuid4().hex,
            first_party=True,
            ttl_seconds=1800,
        )

    def post(
        self, token: str, op: str, body: dict[str, Any], *, acting_for: str = ""
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"}
        if acting_for:
            headers["X-Loom-On-Behalf-Of"] = acting_for
        sent = {"org": self.org, **body}
        return past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=sent, headers=headers, timeout=60)
        )

    def ok(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = self.post(token, op, body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        if op in ACL_OPS:
            acl_change_adopted()
        return dict(r.json())


@dataclass
class Case:
    p: str
    c: str
    # A word of each collection's document, by collection.
    words: dict[str, str]


@pytest.fixture(scope="module")
def org(control_plane_url: str, mint_test_token: Any) -> Org:
    return Org(base=control_plane_url, org=unique_org("public-grant"), mint=mint_test_token)


@pytest.fixture(scope="module")
def ana(org: Org) -> str:
    return org.token("ana", "org_admin", "admin", "writer")


def _case(org: Org, ana: str) -> Case:
    tag = uuid.uuid4().hex[:6]
    case = Case(p=f"col-p-{tag}", c=f"col-c-{tag}", words={})
    org.ok(ana, "collection.create", {"namespace": case.p})
    org.ok(ana, "collection.create", {"namespace": case.c, "parent": case.p})
    for namespace in (case.p, case.c):
        word = f"zqpub{uuid.uuid4().hex[:10]}"
        case.words[namespace] = word
        org.ok(
            ana,
            "knowledge.upsert",
            {"namespace": namespace, "source_uri": f"doc/{tag}", "content": f"{word} {PHRASE}"},
        )
    return case


def _public(namespace: str, **fields: Any) -> dict[str, Any]:
    return {"namespace": namespace, "subject": "public", "role": "viewer", **fields}


def _dry_run(org: Org, token: str, namespace: str) -> dict[str, Any]:
    out = org.ok(token, "grants.create", _public(namespace, dry_run=True))
    assert out["granted"] is False and out["granted_at"] is None, out
    return dict(out["preview"])


def _granted(org: Org, token: str, namespace: str) -> dict[str, Any]:
    """`namespace` granted to `public` by its dry run and the confirm of its hash."""
    preview = _dry_run(org, token, namespace)
    out = org.ok(
        token, "grants.create", _public(namespace, preview_sha256=preview["preview_sha256"])
    )
    assert out["granted"] is True and out["granted_at"], out
    return out


def _refused(answer: httpx.Response, status: int, reason: str) -> None:
    assert answer.status_code == status, answer.text[:400]
    assert answer.json()["detail"]["reason"] == reason, answer.text[:400]


def _subjects(org: Org, token: str, case: Case) -> set[str]:
    listed = org.ok(token, "grants.list", {"namespace": case.p})
    return {str(g["subject"]) for g in listed["rows"]}


def _searched(namespace: str) -> dict[str, Any]:
    return {"namespace": namespace, "namespace_scope": "this", "query": PHRASE, "top_k": 10}


def _search_for(org: Org, token: str, case: Case, audience: str) -> httpx.Response:
    """A search for `audience` of every collection the caller reads, from P, whose
    coverage counts the matches the audience withheld."""
    body = {
        "namespace": case.p,
        "namespace_scope": "all_mine",
        "query": PHRASE,
        "top_k": 50,
        "coverage": "full",
        "audience": audience,
    }
    answer = org.post(token, "knowledge.search", body)
    assert answer.status_code == 200, answer.text[:400]
    return answer


def _served(case: Case, answer: httpx.Response) -> set[str]:
    """The collections of the case whose word `answer` holds."""
    return {ns for ns, word in case.words.items() if word in answer.text}


def _served_to(org: Org, token: str, case: Case, audience: str = "public") -> set[str]:
    """The collections of the case a search for `audience` serves."""
    return _served(case, _search_for(org, token, case, audience))


def _group(org: Org, members: tuple[str, ...]) -> str:
    """A new group of the org with `members`, made through SCIM as an identity provider
    makes it."""
    group = f"g{uuid.uuid4().hex[:6]}"
    idp = org.mint(org=org.org, namespaces=["*"], roles=["org_admin"], subject=f"idp-{group}")
    r = httpx.post(
        f"{org.base}/scim/v2/Groups",
        json={"externalId": group, "members": [{"value": m} for m in members]},
        headers={"Authorization": f"Bearer {idp}"},
        timeout=30,
    )
    assert r.status_code == 201, r.text[:400]
    acl_change_adopted()
    return group


def _audited(ch_client: Any, org: Org, case: Case) -> list[dict[str, Any]]:
    """The subjects of the `grants.create` audit rows on P that granted, once one landed
    or 30 s passed: an op's audit row lands after its answer."""
    sql = (
        "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
        " AND namespace = {ns:String} AND event_type = 'grants.create'"
        " AND JSONExtractBool(subject, 'dry_run') = false"
    )
    deadline = time.monotonic() + 30
    while True:
        ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
        rows = ch_client.query(sql, parameters={"org": org.org, "ns": case.p})
        if rows.result_rows or time.monotonic() > deadline:
            return [json.loads(row[0]) for row in rows.result_rows]
        time.sleep(1)


def _recorded_hmacs(ch_client: Any, org: Org, case: Case) -> list[str]:
    """The keyed hashes of the dry-run records on P: a dry run answers once its record is
    written."""
    rows = ch_client.query(
        "SELECT JSONExtractString(subject, 'preview_hmac') FROM loom.audit_log"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND event_type = 'grants.public_preview'",
        parameters={"org": org.org, "ns": case.p},
    )
    return [str(row[0]) for row in rows.result_rows]


def _derived(org: Org, ana: str, target: str, source: str, tag: str) -> None:
    """A memory of the collection `source`, which everyone in the org reads, and a bot's
    memory in `target` written from it: the write stores the removal of `source` for
    `everyone` in place of its label entry."""
    org.ok(
        ana,
        "memory.set",
        {"namespace": source, "agent": "bot", "memory_key": "src", "value": TEXT, "labels": []},
    )
    writer = org.mint(
        org=org.org, namespaces=[target, source], roles=["writer"], subject=f"bot-{tag}"
    )
    org.ok(
        writer,
        "memory.set",
        {
            "namespace": target,
            "agent": "bot",
            "memory_key": "plan_goals",
            "value": TEXT,
            "derived_from": [f"memory:{source}/src"],
        },
    )


def test_a_dry_run_counts_and_grants_nothing(org: Org, ana: str) -> None:
    """Fails when a dry run, or a grant to public sent without the hash, writes a grant,
    or when two dry runs of an unchanged collection answer different counts or hashes."""
    case = _case(org, ana)
    first = _dry_run(org, ana, case.p)
    assert first["items_readable"] >= first["items_without_removals"] >= 1
    assert len(first["preview_sha256"]) == 64
    unhashed = org.ok(ana, "grants.create", _public(case.p))
    assert unhashed["granted"] is False
    assert unhashed["preview"] == first
    assert "public" not in _subjects(org, ana, case)


def test_a_confirm_grants_the_collection_alone_with_both_counts(
    org: Org, ana: str, ch_client: Any
) -> None:
    """Fails when a document added between the dry run and its confirm refuses the
    confirm, or is not counted again because an end user wrote it (every reader of the
    collection is served it), when the answer or the op's audit row lacks the dry run's
    counts or those taken again, when that row holds a withheld count or the plain hash
    or another keyed hash than the dry run's record, when the grant opens the
    collection's child to the public, or when the child's own confirmed grant does
    not."""
    case = _case(org, ana)
    preview = _dry_run(org, ana, case.p)
    # Written by a token pinned to one end user, which stamps the document's `user_id`.
    pinned = org.mint(
        org=org.org,
        namespaces=["*"],
        roles=["writer"],
        subject="ana",
        is_service_account=False,
        read_user_id="ana",
    )
    org.ok(
        pinned,
        "knowledge.upsert",
        # A write by such a token is a bot's, which declares what it was written from.
        {
            "namespace": case.p,
            "source_uri": "doc/added",
            "content": f"added {PHRASE}",
            "labels": [],
        },
    )
    out = org.ok(ana, "grants.create", _public(case.p, preview_sha256=preview["preview_sha256"]))
    assert out["granted"] is True and out["granted_at"]
    opened = preview["items_without_removals"]
    previewed, applied = out["previewed"], out["applied"]
    assert applied["items_readable"] == preview["items_readable"] + 1
    assert (previewed["items_without_removals"], applied["items_without_removals"]) == (
        opened,
        opened + 1,
    )
    assert "public" in _subjects(org, ana, case)
    assert _served_to(org, ana, case) == {case.p}
    (audited,) = _audited(ch_client, org, case)
    # The hash is held keyed, as the dry run's record holds it, never plain: the argument
    # is recorded as its length.
    assert audited["preview_sha256"] == {"chars": 64}
    assert preview["preview_sha256"] not in json.dumps(audited)
    assert _recorded_hmacs(ch_client, org, case) == [audited["preview_hmac"]]
    assert audited["previewed"]["items_without_removals"] == opened
    assert audited["applied"]["items_without_removals"] == opened + 1
    # The documents counted under the caller's removal entries, the rows counted inside
    # its read scope, and what stays withheld, are answered to the caller and never stored.
    for field in ("items_readable", "rows_readable", "shadow_rows_withheld"):
        assert field in out["applied"] and field not in audited["applied"], field
    _granted(org, ana, case.c)
    assert _served_to(org, ana, case) == {case.p, case.c}


def test_each_audience_is_served_what_it_reads_of_a_public_collection(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """W is granted to everyone, P to the public, and C, P's child, to no one. Fails when a
    read for the audience `public` serves W or C, or counts as withheld other matches than
    W's and C's, when one for `everyone` or for a group does not serve P and W or serves C,
    when the one for `everyone` counts other matches than C's, or when an org member with
    no grant of their own is not served P, or is answered on C other than as for a
    collection that does not exist."""
    # An org of its own: the matches an audience withholds are then this case's alone.
    org = Org(base=control_plane_url, org=unique_org("public-audience"), mint=mint_test_token)
    ana = org.token("ana", "org_admin", "admin", "writer")
    case = _case(org, ana)
    tag = uuid.uuid4().hex[:6]
    w, word = f"col-w-{tag}", f"zqpub{uuid.uuid4().hex[:10]}"
    org.ok(ana, "collection.create", {"namespace": w})
    org.ok(
        ana,
        "knowledge.upsert",
        {"namespace": w, "source_uri": "doc/w", "content": f"{word} {PHRASE}"},
    )
    case.words[w] = word
    org.ok(ana, "grants.create", {"namespace": w, "subject": "everyone", "role": "viewer"})
    group = _group(org, ("bob",))
    _granted(org, ana, case.p)
    answers = {a: _search_for(org, ana, case, a) for a in ("public", "everyone", f"group:{group}")}
    served = {a: _served(case, answer) for a, answer in answers.items()}
    assert served == {
        "public": {case.p},
        "everyone": {case.p, w},
        f"group:{group}": {case.p, w},
    }, served
    # Each page is shorter than the search asks for, so every match of a collection the
    # caller reads and the audience does not is counted: W's and C's for the public, C's
    # alone for everyone.
    withheld = {
        a: answers[a].json()["coverage"].get("withheld", {}).get("audience", 0)
        for a in ("public", "everyone")
    }
    assert withheld == {"public": 2, "everyone": 1}, withheld
    eve = org.token(f"eve-{tag}", "writer")
    read = org.post(eve, "knowledge.search", _searched(case.p))
    assert read.status_code == 200 and case.words[case.p] in read.text, read.text[:400]
    absent = f"col-none-{tag}"
    held = org.post(eve, "knowledge.search", _searched(case.c))
    missing = org.post(eve, "knowledge.search", _searched(absent))
    assert held.status_code == missing.status_code != 200, held.text[:400]
    as_missing = json.loads(json.dumps(without_request_id(missing)).replace(absent, case.c))
    assert without_request_id(held) == as_missing


def test_a_changed_collection_or_another_admins_dry_run_refuses_the_confirm(
    org: Org, ana: str
) -> None:
    """Fails when a confirm grants after a new grant on the collection, or with the hash
    of another admin's dry run."""
    case = _case(org, ana)
    stale = _dry_run(org, ana, case.p)["preview_sha256"]
    org.ok(ana, "grants.create", {"namespace": case.p, "subject": "cy", "role": "admin"})
    _refused(
        org.post(ana, "grants.create", _public(case.p, preview_sha256=stale)),
        409,
        "preview_changed",
    )
    cy = org.token("cy", "org_admin", "admin", "writer")
    theirs = _dry_run(org, cy, case.p)["preview_sha256"]
    _refused(
        org.post(ana, "grants.create", _public(case.p, preview_sha256=theirs)),
        409,
        "preview_required",
    )
    assert "public" not in _subjects(org, ana, case)


def test_a_removal_that_starts_to_lapse_refuses_the_confirm(org: Org, ana: str) -> None:
    """A bot writes into P, after the dry run, from a memory of a collection everyone in
    the org reads: the write stores a removal the grant would lapse. Fails when the
    confirm of the earlier hash grants, or when a dry run made after the write does not
    list P with the removal's rule."""
    case = _case(org, ana)
    tag = uuid.uuid4().hex[:6]
    source = f"col-n-{tag}"
    org.ok(ana, "collection.create", {"namespace": source})
    org.ok(ana, "grants.create", {"namespace": source, "subject": "everyone", "role": "viewer"})
    org.ok(ana, "grants.create", {"namespace": case.p, "subject": "everyone", "role": "writer"})
    stale = _dry_run(org, ana, case.p)["preview_sha256"]
    _derived(org, ana, case.p, source, tag)
    _refused(
        org.post(ana, "grants.create", _public(case.p, preview_sha256=stale)),
        409,
        "preview_changed",
    )
    lapsing = _dry_run(org, ana, case.p)["lapsed_withheld"]
    assert [t["namespace"] for t in lapsing] == [case.p], lapsing
    assert "everyone" in lapsing[0]["by_rule"], lapsing
    assert "public" not in _subjects(org, ana, case)


def test_only_an_org_admin_grants_public_and_only_as_viewer(org: Org, ana: str) -> None:
    """Fails when an admin of a collection who is not an org admin, or a grant of more
    than viewer, is answered with anything but its refusal."""
    bob = org.token("bob", "writer")
    own = f"col-bob-{uuid.uuid4().hex[:6]}"
    org.ok(bob, "collection.create", {"namespace": own})
    _refused(org.post(bob, "grants.create", _public(own, dry_run=True)), 403, "public_grant_admin")
    case = _case(org, ana)
    _refused(
        org.post(ana, "grants.create", {**_public(case.p), "role": "writer"}),
        422,
        "public_grant_role",
    )


def test_a_restricted_collection_is_never_granted_to_the_public(
    org: Org, ana: str, ch_client: Any
) -> None:
    """R is restricted after its dry run, by an operator's change to its directory row.
    Fails when the confirm grants it, or answers anything but 422
    `public_grant_restricted`, whether the process it lands on read the restriction yet
    or not. The token names R, as the restricted gate asks of a reader."""
    _skip_under_postgres(org.base)
    restricted = f"col-r-{uuid.uuid4().hex[:6]}"
    org.ok(ana, "collection.create", {"namespace": restricted})
    named = org.token("ana", "org_admin", "admin", "writer", namespaces=(restricted,))
    preview = _dry_run(org, named, restricted)
    ch_client.command(
        "INSERT INTO loom.namespaces SELECT * REPLACE ('restricted' AS classification,"
        " updated_at + 1 AS updated_at) FROM loom.namespaces FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org.org, "ns": restricted},
    )
    confirm = _public(restricted, preview_sha256=preview["preview_sha256"])
    _refused(org.post(named, "grants.create", confirm), 422, "public_grant_restricted")
    listed = org.ok(named, "grants.list", {"namespace": restricted})
    assert "public" not in {str(g["subject"]) for g in listed["rows"]}


def test_an_org_admin_with_no_grant_is_answered_as_for_a_missing_collection(
    org: Org, ana: str
) -> None:
    """Fails when an org admin who holds no grant on the collection learns from the
    answer that it exists."""
    case = _case(org, ana)
    dee = org.token("dee", "org_admin", "admin", "writer")
    absent = f"col-p-{uuid.uuid4().hex[:6]}"
    held = org.post(dee, "grants.create", _public(case.p, dry_run=True))
    missing = org.post(dee, "grants.create", _public(absent, dry_run=True))
    assert held.status_code == missing.status_code != 200, held.text[:400]
    shown = json.dumps(without_request_id(held)).replace(case.p, "<ns>")
    unknown = json.dumps(without_request_id(missing)).replace(absent, "<ns>")
    assert shown == unknown


def test_a_dry_run_reads_alike_whatever_a_place_its_caller_cannot_read_holds(
    org: Org, ch_client: Any
) -> None:
    """W, a collection only `cy` reads, is a working namespace whose default label is P,
    and holds the removal of a collection everyone reads: a grant of P to the public
    lapses it. Fails when `ana`'s dry run names W, or answers other bytes when W's
    removal holds 40 rows than when it holds none; `cy`, who reads W, is shown it. Fails
    too when P's audit log, which holds `cy`'s dry run and every reader of P reads as
    stored, names W or holds a count over the caller's reach, to `ana` or to `cy`."""
    _skip_under_postgres(org.base)
    world = Org(base=org.base, org=unique_org("public-grant-unread"), mint=org.mint)
    tag = uuid.uuid4().hex[:6]
    p, w, source = f"col-p-{tag}", f"col-w-{tag}", f"col-n-{tag}"
    # Stored before any call in the org, so every process reads it with its first read of
    # the org's label state.
    ch_client.insert(
        "loom.namespace_label_settings",
        [[world.org, w, [p], [f"sa:helper-{tag}"], "it-suite"]],
        column_names=["org", "namespace", "default_label", "working_for", "set_by"],
    )
    owner = world.token("ana", "org_admin", "admin", "writer")
    cy = world.token("cy", "org_admin", "admin", "writer")
    for namespace in (p, source):
        world.ok(owner, "collection.create", {"namespace": namespace})
    world.ok(owner, "grants.create", {"namespace": source, "subject": "everyone", "role": "viewer"})
    world.ok(owner, "grants.create", {"namespace": p, "subject": "cy", "role": "admin"})
    world.ok(cy, "collection.create", {"namespace": w})
    replies: list[bytes] = []
    for rows in (0, 40):
        ch_client.insert(
            "loom.label_removals",
            [[world.org, w, source, 0, "everyone", rows]],
            column_names=[
                "org",
                "namespace",
                "removed_namespace",
                "incarnation",
                "rule",
                "est_rows",
            ],
        )
        r = world.post(owner, "grants.create", _public(p, dry_run=True))
        assert r.status_code == 200, r.text[:400]
        assert w not in r.text, r.text[:400]
        replies.append(r.content)
    assert replies[0] == replies[1]
    shown = _dry_run(world, cy, p)["lapsed_withheld"]
    assert [(t["namespace"], t["rows"], t["by_rule"]) for t in shown] == [(w, 40, {"everyone": 40})]
    for token in (owner, cy):
        audit = {"namespace": p, "event_type": "grants.public_preview"}
        rows = world.ok(token, "audit.list", audit)["rows"]
        assert len(rows) == 3 and w not in json.dumps(rows), rows
        for row in rows:
            assert set(json.loads(row["subject"])["counts"]) == {
                "items_without_removals",
                "feeding_sources",
                "feeding_sources_truncated",
            }, row


def _child_token(org: Org, kind: str, person: str, ceiling: dict[str, str]) -> str:
    """A token that reads for `person` within `ceiling`: `delegated`, a consented bot's
    delegation token as the token exchange mints it (the person its subject and creator,
    the bot its `act`, the consent its parent); `strict`, a strict bot's own token, sent
    acting for the person."""
    if kind == "strict":
        return mint_token(
            "gateway",
            org.org,
            list(ceiling),
            [],
            ns_roles=ceiling,
            ttl_seconds=600,
            bot_flags={"acting_for": "strict"},
        )
    bot = f"pub{uuid.uuid4().hex[:6]}x"
    operator = org.mint(
        org="*",
        namespaces=["*"],
        roles=["platform_admin"],
        subject="operator@example.com",
        is_service_account=False,
    )
    registered = {
        "name": bot,
        "org": org.org,
        "namespace_roles": [f"{ns}={role}" for ns, role in ceiling.items()],
        "generate_key": True,
        "delegation": "consented",
        "redirect_uris": ["https://helper.example.com/back"],
    }
    created = org.post(operator, "admin/bots.create", registered)
    assert created.status_code == 200, created.text[:400]
    consent, now = uuid.uuid4().hex, int(time.time())
    return mint_token(
        person,
        org.org,
        list(ceiling),
        [],
        ns_roles=ceiling,
        ttl_seconds=600,
        is_service_account=False,
        issued_at=now,
        parents=[consent],
        parent_subjects=[f"sa:{bot}"],
        parent_iats=[now],
        creator=person,
        reads_as_creator=True,
        ceiling_bound=True,
        act=f"sa:{bot}",
        delegation_id=consent,
    )


@pytest.mark.parametrize("kind", ["delegated", "strict"])
def test_a_child_token_reads_the_collection_as_its_person_and_never_its_child(
    org: Org, ana: str, kind: str
) -> None:
    """An org member with no grant of their own reads P through its public grant. Fails
    when a consented bot's delegation token for the member, or a strict bot acting for the
    member, both naming P and C, is not served P's document, or is served C's."""
    case = _case(org, ana)
    _granted(org, ana, case.p)
    person = f"mia-{uuid.uuid4().hex[:6]}@example.com"
    token = _child_token(org, kind, person, {case.p: "viewer", case.c: "viewer"})
    acting_for = person if kind == "strict" else ""
    headers = {"Authorization": f"Bearer {token}"}
    if acting_for:
        headers["X-Loom-On-Behalf-Of"] = acting_for
    who = httpx.get(f"{org.base}/v1/whoami", headers=headers, timeout=30).json()
    if kind == "delegated" and not who.get("act"):
        pytest.skip("the server under test has delegation off")
    if kind == "strict" and who.get("effective_subject") != person:
        pytest.skip("the server under test does not trust `gateway` (LOOM_TRUSTED_CALLERS)")
    read = org.post(token, "knowledge.search", _searched(case.p), acting_for=acting_for)
    assert read.status_code == 200 and case.words[case.p] in read.text, read.text[:400]
    child = org.post(token, "knowledge.search", _searched(case.c), acting_for=acting_for)
    assert child.status_code == 403, child.text[:400]
    assert case.words[case.c] not in child.text


def test_a_collection_moved_under_a_public_one_stays_closed_to_the_public(
    org: Org, ana: str
) -> None:
    """Fails when a collection moved under one granted to `public` and `everyone` is served
    to a read for the audience `public`, which reads only the collection it was granted,
    or not to an org member, who reads it through `everyone` on its new parent."""
    case = _case(org, ana)
    _granted(org, ana, case.p)
    org.ok(ana, "grants.create", {"namespace": case.p, "subject": "everyone", "role": "viewer"})
    moved = f"col-d-{uuid.uuid4().hex[:6]}"
    word = f"zqpub{uuid.uuid4().hex[:10]}"
    org.ok(ana, "collection.create", {"namespace": moved})
    org.ok(
        ana,
        "knowledge.upsert",
        {"namespace": moved, "source_uri": "doc/moved", "content": f"{word} {PHRASE}"},
    )
    case.words[moved] = word
    org.ok(ana, "collection.move", {"namespace": moved, "parent": case.p})
    assert _served_to(org, ana, case) == {case.p}
    eve = org.token("eve", "writer")
    read = org.post(eve, "knowledge.search", _searched(moved))
    assert read.status_code == 200 and word in read.text, read.text[:400]


@pytest.mark.slow
def test_a_collection_detached_from_a_public_parent_withholds_what_it_lent_everyone(
    org: Org, ana: str
) -> None:
    """C reads `everyone` only through P, granted to the public and to everyone, and a
    bot's memory in the namespace T, written from a memory of C, carries C's removal for
    `everyone`. Fails when a reader of T who cannot read C is still served the memory a
    grant poll after C is detached from P."""
    case = _case(org, ana)
    _granted(org, ana, case.p)
    org.ok(ana, "grants.create", {"namespace": case.p, "subject": "everyone", "role": "viewer"})
    tag = uuid.uuid4().hex[:6]
    target = f"t-{tag}"
    _derived(org, ana, target, case.c, tag)
    reader = org.mint(org=org.org, namespaces=[target], roles=["viewer"], subject=f"reader-{tag}")

    def listed() -> bool:
        r = org.post(reader, "memory.list", {"namespace": target, "agent": "bot"})
        assert r.status_code == 200, r.text[:400]
        return any(e.get("memory_key") == "plan_goals" for e in r.json().get("entries", []))

    assert listed()
    assert org.ok(ana, "collection.move", {"namespace": case.c})["moved"] is True
    wait_until(lambda: not listed(), max_wait=_POLL_S, description="the memory withheld")


def test_the_cli_pair_grants_as_the_http_calls_do(
    org: Org, ana: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom call grants.create` naming `public` sends its confirm from a shell
    with no terminal, when at a person's terminal its dry run answers other counts or
    another hash than the same dry run over HTTP, when a hash made before a new grant is
    not refused `preview_changed` through the command line, or when the hash of a fresh
    dry run does not grant there."""
    from loom import cli

    case = _case(org, ana)
    over_http = _dry_run(org, ana, case.p)
    monkeypatch.setenv("LOOM_API_KEY", ana)
    fields = [f"org={org.org}", f"namespace={case.p}", "subject=public", "role=viewer"]
    server = ["--org", org.org, "--server", org.base]

    def loom(*extra: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = cli.main(["call", "grants.create", *fields, *extra, *server])
        printed = capsys.readouterr()
        return code, printed.out, printed.err

    # Off a terminal the CLI sends nothing, a confirm whose hash would grant included.
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit) as stopped:
        loom(f"preview_sha256={over_http['preview_sha256']}")
    assert stopped.value.code == 2
    assert "public" not in _subjects(org, ana, case)
    # A person at a terminal, who says yes; the answer is still the JSON on standard output.
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    code, out, err = loom("dry_run:=true")
    assert code == 0, err
    assert json.loads(out)["preview"] == over_http
    org.ok(ana, "grants.create", {"namespace": case.p, "subject": "cy", "role": "viewer"})
    code, _, err = loom(f"preview_sha256={over_http['preview_sha256']}")
    assert code != 0 and "reason: preview_changed" in err, err
    code, out, err = loom("dry_run:=true")
    assert code == 0, err
    fresh = json.loads(out)["preview"]["preview_sha256"]
    code, out, err = loom(f"preview_sha256={fresh}")
    assert code == 0, err
    assert json.loads(out)["granted"] is True
    acl_change_adopted()
    assert "public" in _subjects(org, ana, case)
