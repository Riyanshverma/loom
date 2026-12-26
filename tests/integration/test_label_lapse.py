"""Removals that lapse in place when a grant changes, against a live server
(docs/architecture/labels.md#lapsed-removals).

A bot writes into the namespace `t` from a memory of the collection `n` that everyone in
the org reads: the write stores a removal of `n` (`n#<incarnation>:everyone`) in place of
a label entry, and its summary entry. Revoking `everyone` on `n`, or detaching `n` from
the parent it inherited the grant from or moving it under one no such grant reaches, hides
the row from every reader of `t` who cannot read `n` within a grant poll, on every server
process, and an id read answers as for a missing row, while a reader who holds `n` is
still served it; the row stays where it is with its removal, and no vector is written
again. Narrowing a default label lapses the removals of the namespaces it no longer names
the same way, and so does a grant to the public on `t`, seeded in the store since no op
writes one, or, where `t` is a repository, audience grants that name the public, whose dry
run lists `t`. Where the source is a repository whose audience grants name the public, the
write stores a `public` removal of it, and dropping `public` there lapses it the same way;
so does a revoke of a grant to the public on a collection `n`, seeded in the store, and
restricting a repository `n` the deployment configures org-readable, on a server started
with that configuration, which clears its org readability. A revoke dry run lists `t`,
leaves no trace of a place its caller does not read and changes nothing. A revision, a
copy and a merge with an unlabelled row keep the removal, so the change hides them too,
and a copy carries the source's default label.

Nothing here drives a failed summary read: the unit tests cover it
(`tests/unit/test_label_lapse.py`). A summary entry written through one ClickHouse
replica and read through the others is `tests/integration/test_label_lapse_replicas.py`.

Skips without LOOM_BASE_URL and LOOM_CH_HOST, on a server that does not require sign-in
(it labels no write), and under the Postgres authority, whose heads the ClickHouse reads
of the stored row do not reach.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.core.naming import shadow_of
from tests.integration import _in_process
from tests.integration._eventually import acl_change_adopted, registry_change_adopted, wait_until
from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server
from tests.integration.test_copy_rules_stored import needs_sign_in, ok, person, post
from tests.integration.test_default_label_hidden import _label
from tests.integration.test_label_lapse_reads import _carried, _skip_under_postgres

pytestmark = pytest.mark.slow

_KEY = "plan_goals"
_TEXT = "The quarterly plan names three goals for the team."
# A row of `t` written from nothing, which carries no removal.
_OPEN = {"memory_key": "office_hours", "value": "The office opens at nine."}
_MEMORY = frozenset({"loom.memory", "loom.memory_embeddings"})
# A grant change binds every process at its next watermark poll, and a read.
_POLL_S = float(os.environ.get("LOOM_ACL_WATERMARK_POLL_SECONDS", "1")) + 5.0
# A label setting written to the store binds within one grant cache TTL, and a read.
_ADOPTED_S = float(os.environ.get("LOOM_GRANT_CACHE_TTL_SECONDS", "10")) + 5.0
# The registry read interval of the server `_readable_world` starts; a repository's access
# change binds it within one interval, and a read.
_REGISTRY_REFRESH_S = 2
_REGISTRY_S = _REGISTRY_REFRESH_S + 5.0


def _at(org: str, namespace: str) -> dict[str, Any]:
    return {"org": org, "namespace": namespace, "agent": "bot"}


@dataclass
class World:
    """An org with the collection `n` everyone reads, the namespace `t` a bot wrote into
    from a memory of `n`, and the tokens that read it: `lacking` names `t` alone, and
    reads `n` only while everyone in the org does, `holding` reads `t` and `n` by the
    owner's grant. Each read as `lacking` is for `audience` when one is set, which is how a
    change that leaves `n` with everyone is read by someone who does not read it."""

    base: str
    org: str
    tag: str
    n: str
    t: str
    owner_subject: str
    owner: str
    writer: str
    lacking: str
    holding: str
    entry: str
    memory_id: str
    audience: str = ""

    def read(self, token: str, op: str, body: dict[str, Any], *, base: str = "") -> httpx.Response:
        """`op` as `token`, for the world's audience where the token is `lacking`."""
        for_audience = (
            {"audience": self.audience} if self.audience and token == self.lacking else {}
        )
        return post(base or self.base, token, op, {**body, **for_audience})

    def listed(self, token: str, namespace: str = "", *, base: str = "", key: str = _KEY) -> bool:
        r = self.read(token, "memory.list", _at(self.org, namespace or self.t), base=base)
        assert r.status_code == 200, r.text[:300]
        return any(e.get("memory_key") == key for e in r.json().get("entries", []))

    def found(self, token: str) -> bool:
        r = self.read(token, "memory.get", {**_at(self.org, self.t), "memory_key": _KEY})
        assert r.status_code == 200, r.text[:300]
        return bool(r.json().get("found"))

    def searched(self, token: str) -> bool:
        body = {**_at(self.org, self.t), "query": "quarterly plan goals", "top_k": 5}
        r = self.read(token, "memory.search", body)
        assert r.status_code == 200, r.text[:300]
        return any(h.get("memory_key") == _KEY for h in r.json().get("results", []))

    def by_id(self, token: str, memory_id: str) -> str:
        """The id read's reply, with the id it names written as `<id>`."""
        r = self.read(token, "memory.get_by_id", {"org": self.org, "memory_id": memory_id})
        assert r.status_code == 200, r.text[:300]
        return r.text.replace(memory_id, "<id>")


def _stored(ch_client: Any, org: str, namespace: str, key: str = _KEY) -> list[str]:
    """The `reach_removed` of the key's live row, as ClickHouse holds it."""
    rows = ch_client.query(
        "SELECT reach_removed FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_key = {key:String}"
        " AND tombstoned_at IS NULL",
        parameters={"org": org, "ns": namespace, "key": key},
    ).result_rows
    assert len(rows) == 1, rows
    return list(rows[0][0])


def _vectors(ch_client: Any, org: str, namespace: str) -> int:
    """Every vector row of the key, each version and each replaced one."""
    return int(
        ch_client.query(
            "SELECT count() FROM loom.memory_embeddings WHERE org = {org:String}"
            " AND namespace = {ns:String} AND memory_key = {key:String} AND embedding_dim > 0",
            parameters={"org": org, "ns": namespace, "key": _KEY},
        ).result_rows[0][0]
    )


def _world(
    base: str,
    mint: Any,
    ch_client: Any,
    *,
    parent: bool = False,
    collection: bool = False,
    repository: bool = False,
    warm: tuple[str, ...] = (),
) -> World:
    """`n` granted to everyone (through a parent granted to everyone with `parent`), a
    memory of `n`, and a bot's memory in `t` derived from it; with `collection`, `t` is a
    collection everyone in the org writes, and with `repository` a repository's trunk the
    owner maintains, on which the bot and the readers hold grants. Each process of `warm`
    reads `t` before the bot's write, so the removal summary it holds lacks the write's
    entry."""
    needs_sign_in(base)
    _skip_under_postgres(base)
    org, tag = unique_org("label-lapse-grant"), uuid.uuid4().hex[:6]
    n, owner_subject = f"col-n-{tag}", f"owner-{tag}"
    t = f"col-t-{tag}" if collection else f"t-{tag}"
    if repository:
        t = f"code-{t}"
        roles = {owner_subject: "admin", f"bot-{tag}": "writer", f"reader-{tag}": "viewer"}
        _repository(org, t, roles)
    owner = mint(org=org, namespaces=["*"], roles=["admin", "org_admin"], subject=owner_subject)
    granted = f"col-p-{tag}" if parent else n
    if parent:
        ok(base, owner, "collection.create", {"org": org, "namespace": granted})
    create = {"org": org, "namespace": n, "parent": granted if parent else ""}
    ok(base, owner, "collection.create", create)
    grant = {"org": org, "namespace": granted, "subject": "everyone", "role": "viewer"}
    ok(base, owner, "grants.create", grant)
    if collection:
        ok(base, owner, "collection.create", {"org": org, "namespace": t})
        ok(base, owner, "grants.create", {**grant, "namespace": t, "role": "writer"})
    acl_change_adopted()
    return _written(base, mint, ch_client, org, tag, n, t, owner_subject, owner, warm=warm)


def _written(
    base: str,
    mint: Any,
    ch_client: Any,
    org: str,
    tag: str,
    n: str,
    t: str,
    owner_subject: str,
    owner: str,
    *,
    rule: str = "everyone",
    warm: tuple[str, ...] = (),
) -> World:
    """The owner's memory of `n`, and a bot's memory in `t` derived from it, which stores a
    removal of `n` under `rule`; each process of `warm` reads `t` before the bot's write."""
    source = {**_at(org, n), "memory_key": "src", "value": _TEXT, "labels": []}
    ok(base, owner, "memory.set", source)
    writer = mint(org=org, namespaces=[t, n], roles=["writer"], subject=f"bot-{tag}")
    lacking = mint(org=org, namespaces=[t], roles=["viewer"], subject=f"reader-{tag}")
    for process in warm:
        r = post(process, lacking, "memory.list", _at(org, t))
        assert r.status_code == 200 and not r.json().get("entries"), r.text[:300]
    derived = {**_at(org, t), "memory_key": _KEY, "value": _TEXT}
    written = ok(base, writer, "memory.set", {**derived, "derived_from": [f"memory:{n}/src"]})
    [entry] = _stored(ch_client, org, t)
    assert entry.startswith(f"{n}#") and entry.endswith(f":{rule}"), entry
    return World(
        base=base,
        org=org,
        tag=tag,
        n=n,
        t=t,
        owner_subject=owner_subject,
        owner=owner,
        writer=writer,
        lacking=lacking,
        holding=mint(org=org, namespaces=[t, n], roles=["viewer"], subject=owner_subject),
        entry=entry,
        memory_id=str(written["memory_id"]),
    )


def _audience_world(base: str, mint: Any, ch_client: Any) -> World:
    """`n` is a repository's trunk whose audience grants name the public, so a bot's
    write into `t` from a memory of `n` stores a removal of `n` under `public`; the owner
    and the bot hold grants on `n`, and `lacking` reads `t` alone."""
    needs_sign_in(base)
    _skip_under_postgres(base)
    org, tag = unique_org("label-lapse-audience"), uuid.uuid4().hex[:6]
    n, t, owner_subject = f"code-n-{tag}", f"t-{tag}", f"owner-{tag}"
    _repository(org, n, {owner_subject: "admin", f"bot-{tag}": "writer"})
    owner = mint(org=org, namespaces=["*"], roles=["admin", "org_admin"], subject=owner_subject)
    _set_audience(base, owner, org, n, ["public"])
    acl_change_adopted()
    return _written(base, mint, ch_client, org, tag, n, t, owner_subject, owner, rule="public")


def _repository(org: str, namespace: str, roles: dict[str, str]) -> None:
    """A standard repository of `org` registered at its trunk `namespace`, with a grant
    there for each subject of `roles`, once every server process read the registry,
    before any request names the org."""

    async def register() -> None:
        from server.code.app.index import repo_registry

        await repo_registry.insert_entry(
            org=org,
            namespace=namespace,
            repo=f"acme/{namespace}",
            branch="main",
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[],
            exclude=[],
            created_by="label-lapse-suite",
        )
        await _grant_rows(org, namespace, roles)

    _in_process.run(register)
    registry_change_adopted(time.monotonic())


async def _grant_rows(org: str, namespace: str, roles: dict[str, str]) -> None:
    """A live grant on `namespace` for each subject of `roles`, written to the store, as a
    code namespace takes its grants."""
    from server.core.datetimes import naive_utc_now
    from server.identity.store import grants

    for subject, role in roles.items():
        await grants.insert_row(
            {
                "org": org,
                "namespace": namespace,
                "subject": subject,
                "role": role,
                "granted_at": naive_utc_now().replace(microsecond=0),
                "granted_by": "label-lapse-suite",
                "revoked_at": None,
                "version": 1,
                "status": "active",
                "expires_at": None,
                "reason": "",
            }
        )


def _public_world(base: str, mint: Any, ch_client: Any) -> World:
    """`n` is a collection granted to the public, seeded in the store, so a bot's write
    into `t` from a memory of `n` stores a removal of `n` under `public`; the owner, who
    created `n`, and the bot hold grants on `n`, and `lacking` reads `t` alone."""
    needs_sign_in(base)
    _skip_under_postgres(base)
    org, tag = unique_org("label-lapse-public"), uuid.uuid4().hex[:6]
    n, t, owner_subject = f"col-n-{tag}", f"t-{tag}", f"owner-{tag}"
    owner = mint(org=org, namespaces=["*"], roles=["admin", "org_admin"], subject=owner_subject)
    ok(base, owner, "collection.create", {"org": org, "namespace": n, "parent": ""})
    grant = {"org": org, "namespace": n, "subject": f"bot-{tag}", "role": "writer"}
    ok(base, owner, "grants.create", grant)
    _grant_public(ch_client, org, n)
    # No watermark moves: the seeded grant binds every process within a grant cache TTL.
    time.sleep(_ADOPTED_S)
    return _written(base, mint, ch_client, org, tag, n, t, owner_subject, owner, rule="public")


@contextmanager
def _readable_world(base: str, mint: Any, ch_client: Any) -> Iterator[World]:
    """`n` is a repository's trunk the deployment configures org-readable, served by a
    server of its own started with that configuration, so a bot's write into `t` from a
    memory of `n` stores a removal of `n` under `org_readable`; the owner and the bot hold
    grants on `n`, and `lacking` reads `t` alone."""
    needs_sign_in(base)
    _skip_under_postgres(base)
    org, tag = unique_org("label-lapse-readable"), uuid.uuid4().hex[:6]
    n, t, owner_subject = f"code-n-{tag}", f"t-{tag}", f"owner-{tag}"
    entry = {"org": org, "namespace": n, "repo": f"acme/{n}", "indexer": "external"}
    env = {
        "LOOM_AUTH_REQUIRED": "true",
        "LOOM_CODE_REPOS_JSON": json.dumps([{**entry, "org_readable": True}]),
        "LOOM_CODE_REPOS_REFRESH_SECONDS": str(_REGISTRY_REFRESH_S),
    }
    roles = {owner_subject: "admin", f"bot-{tag}": "writer"}
    _in_process.run(lambda: _grant_rows(org, n, roles))
    with loom_server("label-lapse-readable", env) as served:
        owner = mint(org=org, namespaces=["*"], roles=["admin", "org_admin"], subject=owner_subject)
        yield _written(
            served, mint, ch_client, org, tag, n, t, owner_subject, owner, rule="org_readable"
        )


def _grant_public(ch_client: Any, org: str, namespace: str) -> None:
    """A live grant to the public on `namespace`, seeded in the store: no op writes one.
    No watermark moves, so it binds within a grant cache TTL."""
    ch_client.insert(
        "loom.namespace_grants",
        [[org, namespace, "public", "viewer", "seed", time.time_ns()]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )


def _set_audience(
    base: str, owner: str, org: str, namespace: str, grants: list[str]
) -> dict[str, Any]:
    """Set the audience grants of the repository at `namespace` to `grants` through a dry
    run and its confirm; the dry run's preview."""
    change = {"org": org, "namespace": namespace, "audience_grants": grants}
    shown = ok(base, owner, "code.repo.set_access", {**change, "dry_run": True})
    preview = dict(shown["audience_preview"])
    confirm = {**change, "preview_sha256": preview["preview_sha256"]}
    assert ok(base, owner, "code.repo.set_access", confirm)["audience_grants"] == grants
    return preview


def _revoke(w: World, *, base: str = "", subject: str = "everyone") -> None:
    revoke = {"org": w.org, "namespace": w.n, "subject": subject}
    assert ok(base or w.base, w.owner, "grants.revoke", revoke)["revoked"] is True


def _hidden_in_place(w: World, ch_client: Any, *, within: float = _POLL_S) -> None:
    """Once `within` has passed, when the change binds every server process, `lacking`, for
    the world's audience where one is set, is served no row of the key, by key, list or
    search, its id read answers as for an id no row holds, and each scan tests the
    removals; the reader who holds `n` is served it under the plain filter; the row is
    stored as it was."""
    time.sleep(within)
    assert not w.listed(w.lacking) and not w.found(w.lacking) and not w.searched(w.lacking)
    assert w.by_id(w.lacking, w.memory_id) == w.by_id(w.lacking, str(uuid.uuid4()))
    at = _at(w.org, w.t)
    calls = {
        "memory.list": w.read(w.lacking, "memory.list", at),
        "memory.search": w.read(w.lacking, "memory.search", {**at, "query": "plan"}),
    }
    for op, carried_by in _carried(ch_client, calls, _MEMORY).items():
        assert any(carried_by), (op, carried_by)
    assert w.listed(w.holding) and w.found(w.holding)
    assert '"found":true' in w.by_id(w.holding, w.memory_id).replace(" ", "")
    calls = {"memory.list": post(w.base, w.holding, "memory.list", at)}
    for op, carried_by in _carried(ch_client, calls, _MEMORY).items():
        assert not any(carried_by), op
    assert _stored(ch_client, w.org, w.t) == [w.entry]
    if w.audience:
        read_beside_the_audience(w)


def read_beside_the_audience(w: World) -> None:
    """A read for the world's audience is served a row of `t` that carries no removal, so
    the row it is not served is hidden and not merely out of its reach; and `lacking` for no
    audience, who reads `n` as everyone in the org does, is still served that row."""
    owner = person(w.org, [w.t], w.owner_subject, "admin")
    ok(w.base, owner, "memory.set", {**_at(w.org, w.t), **_OPEN, "labels": []})
    assert w.listed(w.lacking, key=_OPEN["memory_key"])
    assert _KEY in post(w.base, w.lacking, "memory.list", _at(w.org, w.t)).text


def test_revoking_everyone_hides_the_rows_written_from_the_collection(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the revoke leaves the row served to a reader of `t` who cannot read
    `n`, hides it from the reader who holds `n`, or moves, rewrites or embeds it again."""
    w = _world(control_plane_url, mint_test_token, ch_client)
    wait_until(lambda: _vectors(ch_client, w.org, w.t) > 0, max_wait=60.0, description="embedded")
    assert w.listed(w.lacking) and w.found(w.lacking)
    wait_until(lambda: w.searched(w.lacking), max_wait=30.0, description="searchable")
    vectors = _vectors(ch_client, w.org, w.t)

    _revoke(w)
    _hidden_in_place(w, ch_client)
    assert _vectors(ch_client, w.org, w.t) == vectors


@pytest.mark.parametrize("change", ["detach", "moved"])
def test_leaving_a_parent_granted_to_everyone_hides_the_rows(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, change: str
) -> None:
    """Fails when `n`, detached from the parent everyone reads or moved under a parent
    no grant to everyone reaches, leaves the row its inherited grant lent the removal
    served to a reader of `t` who cannot read `n`."""
    w = _world(control_plane_url, mint_test_token, ch_client, parent=True)
    assert w.listed(w.lacking)
    _hidden_in_place(w, ch_client, within=lapse(change, w, ch_client))


def _labelled_world(base: str, mint: Any, ch_client: Any) -> World:
    """`t`'s default label names `n`, so a bot's write into `t` from a memory of `n`
    stores a removal of `n`; `lacking` reads `t` alone and so is refused `t`."""
    needs_sign_in(base)
    _skip_under_postgres(base)
    org, tag = unique_org("label-lapse-default"), uuid.uuid4().hex[:6]
    n, t = f"n-{tag}", f"t-{tag}"
    writer = mint(org=org, namespaces=[t, n], roles=["writer"], subject=f"bot-{tag}")
    lacking = mint(org=org, namespaces=[t], roles=["viewer"], subject=f"r-{tag}")
    _label(org, t, [n])
    wait_until(
        lambda: post(base, lacking, "memory.list", _at(org, t)).status_code == 403,
        max_wait=_ADOPTED_S,
        description="the default label adopted",
    )
    source = {**_at(org, n), "memory_key": "src", "value": _TEXT, "labels": []}
    ok(base, writer, "memory.set", source)
    derived = {**_at(org, t), "memory_key": _KEY, "value": _TEXT}
    written = ok(base, writer, "memory.set", {**derived, "derived_from": [f"memory:{n}/src"]})
    [entry] = _stored(ch_client, org, t)
    assert entry.startswith(f"{n}#") and entry.endswith(":default_label"), entry
    return World(
        base=base,
        org=org,
        tag=tag,
        n=n,
        t=t,
        owner_subject=f"h-{tag}",
        owner="",
        writer=writer,
        lacking=lacking,
        holding=mint(org=org, namespaces=[t, n], roles=["viewer"], subject=f"h-{tag}"),
        entry=entry,
        memory_id=str(written["memory_id"]),
    )


def _clear_label(w: World) -> None:
    """Clear `t`'s default label, and wait until `lacking` may read `t`."""
    _label(w.org, w.t, [])
    wait_until(
        lambda: post(w.base, w.lacking, "memory.list", _at(w.org, w.t)).status_code == 200,
        max_wait=_ADOPTED_S,
        description="the cleared label adopted",
    )


# The changes that lapse a removal: a revoke of `everyone` on `n`, a detach of `n` from the
# parent granted to everyone, a move of `n` from under that parent to one no grant to
# everyone reaches, a cleared default label on `t`, `public` dropped from the audience
# grants of the repository `n`, a revoke of the grant to the public on `n`, a grant to the
# public on the collection `t`, seeded in the store, and the repository `n` restricted,
# which clears the org readability its deployment entry gave it.
LAPSES = (
    "revoke",
    "detach",
    "moved",
    "narrowed_label",
    "audience_dropped",
    "public_revoke",
    "public_target",
    "readable_cleared",
)


@contextmanager
def lapsed_world(change: str, base: str, mint: Any, ch_client: Any) -> Iterator[World]:
    """The world `change` starts from (`LAPSES`), before the change, served by a server of
    its own where `n` needs a deployment configuration."""
    if change == "readable_cleared":
        with _readable_world(base, mint, ch_client) as w:
            yield w
    elif change == "narrowed_label":
        yield _labelled_world(base, mint, ch_client)
    elif change == "audience_dropped":
        yield _audience_world(base, mint, ch_client)
    elif change == "public_revoke":
        yield _public_world(base, mint, ch_client)
    else:
        parent, collection = change in ("detach", "moved"), change == "public_target"
        yield _world(base, mint, ch_client, parent=parent, collection=collection)


def lapse(change: str, w: World, ch_client: Any) -> float:
    """Make `change` (`LAPSES`) in `w`; the seconds it may take to bind every process. A
    grant to the public on `t` leaves `n` with everyone in the org, so `lacking` reads for
    the public from then on."""
    if change in ("revoke", "public_revoke"):
        _revoke(w, subject="everyone" if change == "revoke" else "public")
        return _POLL_S
    if change in ("detach", "moved"):
        parent = f"col-q-{w.tag}" if change == "moved" else ""
        if parent:
            ok(w.base, w.owner, "collection.create", {"org": w.org, "namespace": parent})
            acl_change_adopted()
        move = {"org": w.org, "namespace": w.n, "parent": parent}
        assert ok(w.base, w.owner, "collection.move", move)["moved"] is True
        return _POLL_S
    if change == "audience_dropped":
        preview = _set_audience(w.base, w.owner, w.org, w.n, [])
        assert [p["namespace"] for p in preview["withheld"]] == [w.t], preview
        return _POLL_S
    if change == "public_target":
        _grant_public(ch_client, w.org, w.t)
        w.audience = "public"
        return _ADOPTED_S
    if change == "readable_cleared":
        restrict = {"org": w.org, "namespace": w.n, "classification": "restricted"}
        ok(w.base, w.owner, "code.repo.set_access", restrict)
        return _REGISTRY_S
    _clear_label(w)
    return _ADOPTED_S


def test_narrowing_a_default_label_hides_the_rows_written_from_what_it_named(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """`t`'s default label names `n`, so a bot's write into `t` from a memory of `n`
    stores a removal of `n`. Fails when clearing the label leaves the row served to a
    reader of `t` who cannot read `n`, or hides it from one who can."""
    w = _labelled_world(control_plane_url, mint_test_token, ch_client)
    assert w.listed(w.holding)
    _clear_label(w)
    _hidden_in_place(w, ch_client, within=_ADOPTED_S)


def test_a_public_grant_on_the_place_hides_the_rows_written_from_a_collection_everyone_reads(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """`t` is a collection, and a bot's row there written from `n`, which everyone in the
    org reads, carries a removal of `n`. Once the public reaches `t`, everyone in the org
    no longer stands for every reader of `t`, so the removal lapses. Fails when the grant
    to the public leaves the row served to a read of `t` for the public, which does not
    read `n`, hides it from a reader who does or from a member who reads for no audience, or
    moves it, or when the public is not served a row of `t` that carries no removal."""
    w = _world(control_plane_url, mint_test_token, ch_client, collection=True)
    assert w.listed(w.lacking) and w.listed(w.holding)
    _hidden_in_place(w, ch_client, within=lapse("public_target", w, ch_client))


def test_a_public_audience_on_the_repository_hides_the_rows_written_from_a_collection(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """`t` is a repository's trunk, and a bot's row there written from `n`, which everyone
    in the org reads, carries a removal of `n`. Once the repository's audience grants name
    the public, everyone in the org no longer stands for every reader of `t`, so the
    removal lapses. Fails when the change's dry run does not list `t` or changes anything,
    or when the confirmed change leaves the row served to a read of `t` for the public,
    which does not read `n`, hides it from a reader who does or from a member who reads for
    no audience, or moves it, or when the public is not served a row of `t` that carries no
    removal."""
    w = _world(control_plane_url, mint_test_token, ch_client, repository=True)
    assert w.listed(w.lacking) and w.listed(w.holding)
    change = {"org": w.org, "namespace": w.t, "audience_grants": ["public"]}
    shown = ok(w.base, w.owner, "code.repo.set_access", {**change, "dry_run": True})
    preview = shown["audience_preview"]
    assert [p["namespace"] for p in preview["withheld"]] == [w.t], preview
    assert shown["audience_grants"] == [] and w.listed(w.lacking)
    confirm = {**change, "preview_sha256": preview["preview_sha256"]}
    assert ok(w.base, w.owner, "code.repo.set_access", confirm)["audience_grants"] == ["public"]
    w.audience = "public"
    _hidden_in_place(w, ch_client)


def test_dropping_the_public_audience_of_the_source_repository_hides_the_rows(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """`n` is a repository's trunk whose audience grants name the public, and a bot's row
    in `t` written from `n` carries a removal of `n` under `public`. Once `public` is
    dropped there, the public no longer stands for every reader of `n`, so the removal
    lapses. Fails when the change's dry run does not list `t`, or when the confirmed
    change leaves the row served to a reader of `t` who cannot read `n`, hides it from one
    who can, or moves it."""
    w = _audience_world(control_plane_url, mint_test_token, ch_client)
    assert w.listed(w.lacking) and w.listed(w.holding)
    _hidden_in_place(w, ch_client, within=lapse("audience_dropped", w, ch_client))


def test_revoking_the_public_grant_hides_the_rows_written_from_the_collection(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """`n` is a collection granted to the public, and a bot's row in `t` written from `n`
    carries a removal of `n` under `public`. Fails when revoking that grant leaves the row
    served to a reader of `t` who cannot read `n`, hides it from one who can, or moves
    it."""
    w = _public_world(control_plane_url, mint_test_token, ch_client)
    assert w.listed(w.lacking) and w.listed(w.holding)
    _hidden_in_place(w, ch_client, within=lapse("public_revoke", w, ch_client))


def test_restricting_an_org_readable_repository_hides_the_rows(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """`n` is a repository the deployment configures org-readable, and a bot's row in `t`
    written from `n` carries a removal of `n` under `org_readable`. Fails when restricting
    the repository, which clears its org readability, leaves the row served to a reader
    of `t` who cannot read `n` past the next registry read, hides it from one who can, or
    moves it."""
    with _readable_world(control_plane_url, mint_test_token, ch_client) as w:
        assert w.listed(w.lacking) and w.listed(w.holding)
        _hidden_in_place(w, ch_client, within=lapse("readable_cleared", w, ch_client))


def test_every_process_hides_the_rows_within_a_poll(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Three processes over one store, each of which read `t` before the bot's write, so
    the removal summary each holds lacks the write's entry: a revoke on another process
    right after the write hides the row on each of them within a watermark poll. Fails
    when a process that did not take the revoke, or that has not read the new entry yet,
    keeps serving the row. Three ClickHouse replicas, a server on each:
    `tests/integration/test_label_lapse_replicas.py`."""
    needs_sign_in(control_plane_url)
    _skip_under_postgres(control_plane_url)
    env = {"LOOM_AUTH_REQUIRED": "true"}
    with (
        loom_server("label-lapse-b", env) as b,
        loom_server("label-lapse-c", env) as c,
    ):
        processes = (control_plane_url, b, c)
        w = _world(control_plane_url, mint_test_token, ch_client, warm=processes)
        _revoke(w, base=b)
        for base in processes:
            wait_until(
                lambda base=base: not w.listed(w.lacking, base=base),
                max_wait=_POLL_S,
                description=f"the row hidden on {base}",
            )
            assert w.listed(w.holding, base=base)


def test_a_revoke_dry_run_lists_the_place_and_changes_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when the dry run omits `t`, which its caller reads; when its reply differs
    between `t2`, which its caller does not read, holding no row and holding 40; or when
    it revokes the grant or hides the row."""
    w = _world(control_plane_url, mint_test_token, ch_client)
    t2 = f"{w.t}-unread"
    holder, _, rule = w.entry.rpartition(":")
    incarnation = int(holder.rpartition("#")[2])
    admin = mint_test_token(
        org=w.org, namespaces=[w.n, w.t], roles=["admin"], subject=w.owner_subject
    )
    body = {"org": w.org, "namespace": w.n, "subject": "everyone", "dry_run": True}
    replies: list[bytes] = []
    for rows in (0, 40):
        ch_client.insert(
            "loom.label_removals",
            [[w.org, t2, w.n, incarnation, rule, rows]],
            column_names=[
                "org",
                "namespace",
                "removed_namespace",
                "incarnation",
                "rule",
                "est_rows",
            ],
        )
        r = post(control_plane_url, admin, "grants.revoke", body)
        assert r.status_code == 200, r.text[:300]
        out = r.json()
        assert (out["revoked"], out["dry_run"]) == (False, True), out
        assert [p["namespace"] for p in out["withheld"]] == [w.t], out
        assert t2 not in r.text
        replies.append(r.content)
    assert replies[0] == replies[1]

    listed = ok(control_plane_url, w.owner, "grants.list", {"org": w.org, "namespace": w.n})
    assert any(g["subject"] == "everyone" and g["status"] == "active" for g in listed["rows"])
    acl_change_adopted()
    assert w.listed(w.lacking)


def test_a_revision_and_a_copy_keep_the_removal(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a revision of the row, or a copy of it into another namespace, drops
    the removal of `n`: the revoke would then leave the revised row or the copy served to
    readers who cannot read `n`."""
    w = _world(control_plane_url, mint_test_token, ch_client)
    u = f"u-{w.tag}"
    head = post(control_plane_url, w.writer, "memory.get", {**_at(w.org, w.t), "memory_key": _KEY})
    assert head.status_code == 200 and head.json().get("found"), head.text[:300]
    revise = {"org": w.org, "memory_id": head.json()["memory_id"], "value": f"{_TEXT} Revised."}
    assert ok(control_plane_url, w.writer, "memory.update_by_id", revise)["updated"] is True
    assert _stored(ch_client, w.org, w.t) == [w.entry]

    # A person's copy: a bot's is labelled with the namespace it copies from too.
    copier = person(w.org, [w.t, u], f"copier-{w.tag}")
    copy = {"from_org": w.org, "from_namespace": w.t, "memory_key": _KEY, "to_namespace": u}
    ok(control_plane_url, copier, "memory.copy_to", {**copy, "target_agent": "bot"})
    assert _stored(ch_client, w.org, u) == [w.entry]
    reader_u = mint_test_token(
        org=w.org, namespaces=[u], roles=["viewer"], subject=f"reader-u-{w.tag}"
    )
    assert w.listed(reader_u, u)

    _revoke(w)
    wait_until(
        lambda: not w.listed(w.lacking) and not w.listed(reader_u, u),
        max_wait=_POLL_S,
        description="the revised row and its copy hidden",
    )
    assert w.listed(w.holding)


def test_a_merge_with_an_unlabelled_row_keeps_the_removal(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when `memory.consolidate_apply` merges a row that carries the removal of `n`
    with an unlabelled row of `t` and stores the summary without the removal: the revoke
    would then leave text written from `n` served to readers who cannot read `n`."""
    w = _world(control_plane_url, mint_test_token, ch_client)
    plan = "The quarterly plan for the platform team lists three goals"
    row = {**_at(w.org, w.t), "entities": ["roadmap"], "classify": False}
    source = [f"memory:{w.n}/src"]
    derived = {**row, "memory_key": "plan_owner", "value": f"{plan} and one owner."}
    ok(control_plane_url, w.writer, "memory.set", {**derived, "derived_from": source})
    plain = {**row, "memory_key": "plan_due", "value": f"{plan}, due in March.", "labels": []}
    # A person's write: a bot that read `n` cannot declare one from outside Loom.
    ok(control_plane_url, person(w.org, [w.t], w.owner_subject), "memory.set", plain)
    assert _stored(ch_client, w.org, w.t, "plan_due") == []

    # The rows share an entity, so they cluster at this cosine.
    preview = {
        **_at(w.org, w.t),
        "dry_run": True,
        "min_age_seconds": 0,
        "similarity_threshold": 0.3,
    }

    def previewed() -> dict[str, Any] | None:
        out = ok(control_plane_url, w.owner, "memory.consolidate", preview)
        both = {"plan_owner", "plan_due"}
        return next((c for c in out["consolidated"] if both <= set(c["merged_keys"])), None)

    # A row is a candidate once its vector is stored, after the write answers.
    cluster = wait_until(
        previewed, max_wait=90, interval=1.0, description="the two rows previewed as one"
    )
    apply = {**_at(w.org, w.t), "clusters": [cluster]}
    [answer] = ok(control_plane_url, w.owner, "memory.consolidate_apply", apply)["clusters"]
    assert answer["status"] == "applied", answer
    summary = answer["canonical_key"]
    assert _stored(ch_client, w.org, w.t, summary) == [w.entry]
    assert w.listed(w.lacking, key=summary)

    _revoke(w)
    wait_until(
        lambda: not w.listed(w.lacking, key=summary),
        max_wait=_POLL_S,
        description="the summary hidden",
    )
    assert w.listed(w.holding, key=summary)


def test_a_copy_carries_its_source_s_default_label(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A copy out of `s`, whose default label names `k`, is labelled with `k`: stored in
    the destination's shadow and served only to a reader of the destination who reads
    `k`. Fails when the copy lands unlabelled in `d`, served to every reader of `d`."""
    needs_sign_in(control_plane_url)
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-copy-default"), uuid.uuid4().hex[:6]
    s, k, d = f"s-{tag}", f"k-{tag}", f"d-{tag}"
    # A person's copy: a bot's is labelled with `s` too.
    copier = person(org, [s, k, d], f"c-{tag}")
    reader_s = mint_test_token(org=org, namespaces=[s], roles=["viewer"], subject=f"rs-{tag}")
    lacking = mint_test_token(org=org, namespaces=[d], roles=["viewer"], subject=f"rd-{tag}")
    holding = mint_test_token(org=org, namespaces=[d, k], roles=["viewer"], subject=f"hd-{tag}")
    source = {**_at(org, s), "memory_key": _KEY, "value": _TEXT, "labels": []}
    ok(control_plane_url, copier, "memory.set", source)
    _label(org, s, [k])
    wait_until(
        lambda: post(control_plane_url, reader_s, "memory.list", _at(org, s)).status_code == 403,
        max_wait=_ADOPTED_S,
        description="the default label adopted",
    )

    copy = {"from_org": org, "from_namespace": s, "memory_key": _KEY, "to_namespace": d}
    ok(control_plane_url, copier, "memory.copy_to", {**copy, "target_agent": "bot"})
    rows = ch_client.query(
        "SELECT input_namespaces FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_key = {key:String} AND tombstoned_at IS NULL",
        parameters={"org": org, "ns": shadow_of(d), "key": _KEY},
    ).result_rows
    assert len(rows) == 1 and any(e.startswith(f"{k}#") for e in rows[0][0]), rows
    assert not any(e.startswith(f"{s}#") for e in rows[0][0]), rows

    def listed(token: str) -> bool:
        r = post(control_plane_url, token, "memory.list", _at(org, d))
        assert r.status_code == 200, r.text[:300]
        return any(e.get("memory_key") == _KEY for e in r.json().get("entries", []))

    # Every process serves the label's readers once it has read the label set.
    acl_change_adopted()
    assert listed(holding) and not listed(lacking)
