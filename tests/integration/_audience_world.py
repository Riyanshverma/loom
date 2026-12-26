"""One org whose collections an audience reads apart, for the audience cases, against a
live server that requires a bearer.

The person `ana` (a session, pinned to no user) made the collections K, S, P and J. She
granted K to the group `g`, P to everyone and J to the group `h`, and S to no one. The
one member of both groups is `user:bob`, so each is a group with a member, which an
audience can name (`sharing.groups_with_members`). A group member is `user:` and an id,
the subject an end user's token carries. The gate matches a member against the exact
token subject (`sharing._held_by`), and a person's own token never carries a `user:`
subject, so the person `bob` reads K and J by grants of his own. As an audience,
`user:bob` names that person instead. Each collection holds a document and a shared
memory with a word of its own, and K holds a memory of one user too. Beside them ana
writes to the memory namespaces M and N by grant: bob reads M by a grant of his own, and
N no one but ana. M holds three memories and N one, written last. The same org without S
is made apart (`with_s`).

`person_accounts` and `scim_group` give any test's org the persons and the groups an
audience names.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from tests.integration._eventually import ACL_OPS, acl_change_adopted
from tests.integration._resources import past_rate_limit_sync, seed_namespaces, unique_org

READER = "ana"
# The user of K's memory of one user.
USER_ID = f"{READER}-user"
# The person who reads K, J and M by grants of his own, and S and N not at all.
# `user:bob`, an end user with the same id, is the one member of both groups.
OTHER = "bob"
# The words every document and memory holds beside its own.
PHRASE = "quarterly renewal plan"


@dataclass
class World:
    base: str
    org: str
    tag: str
    token: str
    idp: str
    k: str
    s: str
    p: str
    j: str
    group: str
    other_group: str
    # The memory namespaces: M, which bob reads, and N, which only ana reads.
    m: str
    n: str
    # A word of each collection's document and shared memory, by collection.
    words: dict[str, str] = field(default_factory=dict)
    # The words of M's memories, and the key of N's, whose text is `PHRASE` alone.
    m_words: list[str] = field(default_factory=list)
    n_key: str = ""
    # The word of K's memory of one user.
    user_word: str = ""
    # The shared memory of each collection, by collection.
    memory_ids: dict[str, str] = field(default_factory=dict)
    # The id of ana's session, which every mint of `token` names.
    session: str = ""

    def post(
        self,
        op: str,
        body: dict[str, Any],
        *,
        audience: str | None = None,
        header: str | None = None,
        token: str | None = None,
    ) -> httpx.Response:
        """`op` as `ana` (or `token`) in the org, with `audience` in the body and
        `header` as `X-Loom-Audience` when given."""
        sent = {"org": self.org, **body}
        if audience is not None:
            sent["audience"] = audience
        headers = {"Authorization": f"Bearer {token or self.token}"}
        if header is not None:
            headers["X-Loom-Audience"] = header
        return past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=sent, headers=headers, timeout=60)
        )

    def collections(self) -> tuple[str, ...]:
        """K, S (when the org has it), P and J."""
        return tuple(ns for ns in (self.k, self.s, self.p, self.j) if ns)

    def ok(self, op: str, body: dict[str, Any], **kw: Any) -> dict[str, Any]:
        r = self.post(op, body, **kw)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        if op in ACL_OPS:
            acl_change_adopted()
        return dict(r.json())

    def scim_group(self, group: str, *members: str, idp: str | None = None) -> None:
        """The group `group` of the org `idp` administers, with `members`."""
        scim_group(self.base, idp or self.idp, group, *members)


_WORLDS: dict[tuple[str, bool], World] = {}


def person_accounts(ch_client: Any, org: str, *persons: str) -> None:
    """The accounts of `persons` in `org`, so `user:<person>` names a person of the org.
    Seeded before any request names the org, so no cache holds its directory."""
    seed_namespaces(
        ch_client,
        [
            {
                "org": org,
                "namespace": f"person-{person}",
                "owner_email": person,
                "contact_email": f"{person}@example.com",
                "password_hash": "",
            }
            for person in persons
        ],
    )


def scim_group(base: str, idp: str, group: str, *members: str) -> None:
    """The group `group`, with `members`, of the org whose identity provider token is
    `idp`, once every replica adopted it."""
    r = httpx.post(
        f"{base}/scim/v2/Groups",
        json={"externalId": group, "members": [{"value": m} for m in members]},
        headers={"Authorization": f"Bearer {idp}"},
        timeout=30,
    )
    assert r.status_code == 201, r.text[:400]
    acl_change_adopted()


def person_token(
    mint: Callable[..., str],
    org: str,
    subject: str = READER,
    *,
    aud_principal: str = "",
    session_id: str = "",
) -> str:
    """A signed-in session of the person `subject`: pinned to no user, so an audience
    may narrow its reads; with `aud_principal`, bound to that audience. `session_id`
    names the session, a new one when empty."""
    return mint(
        org=org,
        namespaces=["*"],
        roles=["writer"],
        subject=subject,
        is_service_account=False,
        session_id=session_id or uuid.uuid4().hex,
        ttl_seconds=1800,
        aud_principal=aud_principal,
    )


def _tokens(mint: Callable[..., str], org: str, session: str) -> tuple[str, str]:
    """ana's token for her session `session` and the identity provider's, minted now."""
    idp = mint(org=org, namespaces=["*"], roles=["org_admin"], subject="audience-idp")
    return person_token(mint, org, session_id=session), idp


def audience_world(
    base: str, mint: Callable[..., str], ch_client: Any, *, with_s: bool = True
) -> World:
    """The org of the audience cases, made once per server; without S when `with_s` is
    false. Each call mints its tokens: a run outlives the ones the org was made with."""
    if (base, with_s) in _WORLDS:
        world = _WORLDS[base, with_s]
        world.token, world.idp = _tokens(mint, world.org, world.session)
        return world
    org, tag, session = unique_org("audience"), uuid.uuid4().hex[:6], uuid.uuid4().hex
    person_accounts(ch_client, org, READER, OTHER)
    token, idp = _tokens(mint, org, session)
    world = World(
        base=base,
        org=org,
        tag=tag,
        token=token,
        idp=idp,
        k=f"col-k-{tag}",
        s=f"col-s-{tag}" if with_s else "",
        p=f"col-p-{tag}",
        j=f"col-j-{tag}",
        group=f"g{tag}",
        other_group=f"h{tag}",
        m=f"mem-m-{tag}",
        n=f"mem-n-{tag}",
        session=session,
    )
    for namespace in world.collections():
        world.ok("collection.create", {"namespace": namespace})
    world.scim_group(world.group, OTHER)
    world.scim_group(world.other_group, OTHER)
    for namespace, subject in (
        (world.k, f"group:{world.group}"),
        (world.p, "everyone"),
        (world.j, f"group:{world.other_group}"),
        (world.k, OTHER),
        (world.j, OTHER),
    ):
        world.ok("grants.create", {"namespace": namespace, "subject": subject, "role": "viewer"})
    for namespace in world.collections():
        word = f"zqaud{uuid.uuid4().hex[:10]}"
        world.words[namespace] = word
        text = f"{word} {PHRASE}"
        world.ok(
            "knowledge.upsert",
            {"namespace": namespace, "source_uri": f"doc/{tag}", "content": text},
        )
        stored = world.ok(
            "memory.set",
            {"namespace": namespace, "agent": "a", "memory_key": f"note-{tag}", "value": text},
        )
        world.memory_ids[namespace] = str(stored["memory_id"])
    world.user_word = f"zqaud{uuid.uuid4().hex[:10]}"
    world.ok(
        "memory.set",
        {
            "namespace": world.k,
            "agent": "a",
            "user_id": USER_ID,
            "memory_key": f"mine-{tag}",
            "value": f"{world.user_word} {PHRASE}",
        },
    )
    _memory_namespaces(world)
    _WORLDS[base, with_s] = world
    return world


def _memory_namespaces(world: World) -> None:
    """M and N, which ana writes to by grant, and bob's grant on M; three memories in M,
    each with a word of its own, then one in N whose text is the phrase alone, so a
    search for it ranks N's memory above any of M's."""
    for namespace in (world.m, world.n):
        registered = {"namespace": namespace, "owner_email": READER}
        world.ok("namespace.register", registered, token=world.idp)
        grant = {"namespace": namespace, "subject": READER, "role": "writer"}
        world.ok("grants.create", grant, token=world.idp)
    viewer = {"namespace": world.m, "subject": OTHER, "role": "viewer"}
    world.ok("grants.create", viewer, token=world.idp)
    world.m_words = [f"zqaud{uuid.uuid4().hex[:10]}" for _ in range(3)]
    world.n_key = f"plan-n-{world.tag}"
    notes = [(f"plan-m{n}-{world.tag}", f"{word} {PHRASE}") for n, word in enumerate(world.m_words)]
    for namespace, (key, value) in [
        *((world.m, note) for note in notes),
        (world.n, (world.n_key, PHRASE)),
    ]:
        body = {"namespace": namespace, "agent": "a", "memory_key": key, "value": value}
        world.ok("memory.set", body | {"wait_for_verdict": True})


def without_request_id(answer: httpx.Response) -> Any:
    """The answer's body without the request id it carries, at the top or in `detail`."""
    body = answer.json()
    if isinstance(body, dict):
        body = {k: v for k, v in body.items() if k != "request_id"}
        if isinstance(body.get("detail"), dict):
            body["detail"] = {k: v for k, v in body["detail"].items() if k != "request_id"}
    return body
