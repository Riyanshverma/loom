"""stewardship.assign, with the list and get that read it back, over an in-memory
table: who may be named a steward, what an assignment keeps and writes, what it
refuses, and what its dry run answers and leaves. The statements themselves run on
clickhouse-local at the end of the file and on a server in
tests/integration/test_stewardship.py."""

from __future__ import annotations

import functools
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

import server.auth.bearer as bearer
import server.transport._common as transport_common
from server.core import label_scope, pg
from server.core.datetimes import as_aware_utc
from server.core.errors import NotFoundError, OverloadedError, ValidationError
from server.memory.api.models_stewardship import (
    StewardshipAssignInput,
    StewardshipAssignOutput,
    StewardshipGetInput,
    StewardshipGetOutput,
    StewardshipListInput,
    StewardshipListOutput,
)
from server.memory.api.ops_stewardship import stewardship_assign
from server.memory.app import stewardship as app
from server.memory.domain import stewardship as rules
from server.memory.store import pg_memory
from server.memory.store import stewardship as store
from server.memory.store.reads import label_heads_by_identity_keys, live_revisions
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.nesting_transports import wire
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "team"
ANA, BO = "ana@example.com", "bo@example.com"
SHA = "a" * 64
# The time of the row: all that the item of a dry run and of the write after it differ in.
STAMP = {"assigned_at"}
# The store's insert, kept before a fixture puts the in-memory table in its place.
INSERT_EVENT = store.insert_event


def _identity_key(row: dict[str, Any]) -> tuple[str, ...]:
    return (
        ORG,
        row["namespace"],
        row["agent"],
        row["user_id"],
        row["session_id"],
        row["memory_key"],
    )


_IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
_LABEL_HEAD = ("version", "input_namespaces", "label_set_id", "reach_removed")


def _label_head(
    key: tuple[str, ...], row: dict[str, Any], *, include_tombstoned: bool
) -> dict[str, Any]:
    """A row of the world, or a head of the Postgres authority, as
    `label_heads_by_identity_keys` reads it: its identity, version and label columns,
    and its deletion with `include_tombstoned`, never its value."""
    fields = _LABEL_HEAD + (("tombstoned_at",) if include_tombstoned else ())
    values = dict(zip(_IDENTITY, key, strict=True)) | {c: row.get(c) for c in fields}
    if include_tombstoned:
        values["expired"] = row.get("expired", False)
    return values


class _World:
    """The table as a list of rows, read the way the two statements read it, with the
    heads, grants, revocations and groups a handler consults."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.memory: list[dict[str, Any]] = []
        self.asked: list[tuple[str, str, str, str]] = []
        self.roles: dict[str, Role] = {ANA: Role.WRITER, BO: Role.ADMIN}
        self.revoked: set[str] = set()
        self.groups: dict[str, list[str]] = {"platform": ["user:u1"]}
        self.fleet = app.STEWARDSHIP_MIGRATION
        self.rows_asked: list[list[tuple[str, ...]]] = []

    async def insert_event(self, row: dict[str, Any], **_: Any) -> None:
        """A row with the table's defaults for the columns its event leaves out."""
        defaults = {"steward": "", "review_every_days": 0, "target_revision": -1}
        self.rows.append({**defaults, "result": "", "sha256": "", "target_version": 0, **row})

    def _newest(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            rows,
            key=lambda r: (
                r["at"],
                r["steward"],
                r["review_every_days"],
                r["sha256"],
                r["actor"],
                r["result"],
                r["target_version"],
                r["target_revision"],
            ),
            reverse=True,
        )

    async def target_events(
        self, org: str, ns: str, kind: str, key: str, agent: str, per_event: int, **_: Any
    ) -> list[dict[str, Any]]:
        wanted = {(kind, key, agent), ("namespace", "", "-")}
        own = [
            r
            for r in self.rows
            if (r["org"], r["namespace"]) == (org, ns)
            and (r["target_kind"], r["target_key"], r["agent"]) in wanted
        ]
        out, taken = [], Counter[tuple[str, str]]()
        for r in self._newest(own):
            slot = (r["target_kind"], r["event"])
            if taken[slot] < per_event:
                taken[slot] += 1
                out.append(r)
        return out

    async def namespace_state(self, org: str, ns: str, cap: int, **_: Any) -> list[dict[str, Any]]:
        targets: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for r in self.rows:
            if (r["org"], r["namespace"]) == (org, ns):
                targets.setdefault((r["target_kind"], r["target_key"], r["agent"]), []).append(r)
        out = []
        for (kind, key, agent), rows in targets.items():
            assigns = self._newest([r for r in rows if r["event"] == "assign"])
            reviews = self._newest([r for r in rows if r["event"] == "review"])
            a = assigns[0] if assigns else {"steward": "", "review_every_days": 0, "actor": ""}
            if kind != "namespace" and a["review_every_days"] == 0:
                continue
            # No review reads the tuple's zeros, the revision among them.
            none = {"result": "", "sha256": "", "target_version": 0, "target_revision": 0}
            r = reviews[0] if reviews else none
            out.append(
                {
                    "target_kind": kind,
                    "target_key": key,
                    "agent": agent,
                    "steward": a["steward"],
                    "review_every_days": a["review_every_days"],
                    "assigned_by": a["actor"],
                    "assigned_at": a.get("at", datetime(1970, 1, 1)),
                    "result": r["result"],
                    "sha256": r["sha256"],
                    "target_version": r["target_version"],
                    "reviewed_by": r.get("actor", ""),
                    "reviewed_at": r.get("at", datetime(1970, 1, 1)),
                    "target_revision": r["target_revision"],
                }
            )
        return out[:cap]

    async def live_revisions(
        self, org: str, ns: str, *, identities: Sequence[tuple[str, str, str, str]], **_: Any
    ) -> list[dict[str, Any]]:
        """The live rows named, under the namespace and its shadow, that the request's
        label scope admits, as the store's read applies its condition."""
        self.asked += list(identities)
        named = set(identities)
        scope = await label_scope.scope(org, [ns])
        return [
            dict(r)
            for r in self.memory
            if (r["agent"], r["user_id"], r["session_id"], r["memory_key"]) in named
            and r["tombstoned_at"] is None
            and label_scope.admits(r, scope)
        ]

    async def label_heads(
        self, keys: Sequence[tuple[str, ...]], *, include_tombstoned: bool = False, **_: Any
    ) -> dict[tuple[str, ...], dict[str, Any]]:
        """Each named key's newest row, a deleted one with `include_tombstoned`, whatever
        the request may read, as `label_heads_by_identity_keys` reads it."""
        self.rows_asked.append(list(keys))
        return {
            key: _label_head(key, r, include_tombstoned=include_tombstoned)
            for r in self.memory
            if (key := _identity_key(r)) in keys
            and (include_tombstoned or r["tombstoned_at"] is None)
        }

    def deletes(
        self, key: str, *, agent: str = "-", namespace: str = NS, version: int | None = None
    ) -> None:
        """The key's live row under `namespace`, tombstoned at `version` (the next one by
        default) with the label it carried."""
        (row,) = (
            r
            for r in self.memory
            if (r["memory_key"], r["agent"], r["namespace"]) == (key, agent, namespace)
            and r["tombstoned_at"] is None
        )
        row.update(tombstoned_at=datetime(2026, 1, 2), version=version or row["version"] + 1)

    def holds(self, key: str, *, agent: str = "-", user_id: str = "-", **over: Any) -> None:
        """A live memory row under `key`, shared unless `user_id` says otherwise, stored
        in the namespace with no label unless `over` says otherwise."""
        self.memory.append(
            {
                "agent": agent,
                "user_id": user_id,
                "session_id": "-",
                "memory_key": key,
                "status": "active",
                "hash_withheld": "",
                "content_sha256": SHA,
                "version": 7,
                "namespace": NS,
                "label_set_id": 0,
                "reach_removed": [],
                "input_namespaces": [],
                "tombstoned_at": None,
                **over,
            }
        )

    def assigns(self) -> list[tuple[str, str, int]]:
        return [
            (r["target_key"], r["steward"], r["review_every_days"])
            for r in self.rows
            if r["event"] == "assign"
        ]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def direct_roles(org: str, ns: str, subjects: Sequence[str], **_: Any) -> dict[str, Any]:
        return {s: w.roles.get(s) for s in subjects}

    async def fleet_at(_ch: object, required: int) -> bool:
        return w.fleet >= required

    async def canonical(_org: str, subject: str, **_: Any) -> str:
        return subject

    async def fetch_group(_org: str, group_id: str) -> dict[str, Any] | None:
        members = w.groups.get(group_id)
        return None if members is None else {"group_id": group_id, "members": members}

    async def groups_with_members(_org: str) -> frozenset[str]:
        return frozenset(f"group:{g}" for g, members in w.groups.items() if members)

    for name in ("insert_event", "target_events", "namespace_state"):
        monkeypatch.setattr(store, name, getattr(w, name))
    monkeypatch.setattr(app, "live_revisions", w.live_revisions)
    monkeypatch.setattr(app, "label_heads_by_identity_keys", w.label_heads)
    monkeypatch.setattr(app, "direct_roles", direct_roles)
    monkeypatch.setattr(app, "get_client", lambda: object())
    monkeypatch.setattr("server.auth.machines.fleet_at", fleet_at)
    monkeypatch.setattr(app.aliases, "canonical_subject", canonical)
    monkeypatch.setattr(
        app.revocation, "revoked_outright_any_case", lambda s, org="": s in w.revoked
    )
    monkeypatch.setattr(app.scim_groups, "fetch_group", fetch_group)
    monkeypatch.setattr(app.sharing, "groups_with_members", groups_with_members)
    w.holds("glossary/sla")
    return w


async def _assign(key: str = "glossary/sla", **fields: Any) -> StewardshipAssignOutput:
    kind = fields.pop("target_kind", "memory")
    return await app.handle_stewardship_assign(
        StewardshipAssignInput(org=ORG, namespace=NS, target_kind=kind, target_key=key, **fields)
    )


async def _get(key: str = "glossary/sla", target_kind: str = "memory") -> StewardshipGetOutput:
    return await app.handle_stewardship_get(
        StewardshipGetInput(org=ORG, namespace=NS, target_kind=target_kind, target_key=key)
    )


async def _list(**filters: Any) -> StewardshipListOutput:
    return await app.handle_stewardship_list(StewardshipListInput(org=ORG, namespace=NS, **filters))


async def test_assign_refuses_a_steward_without_a_writer_grant(world: _World) -> None:
    """A viewer grant and no grant both refuse; a writer and an admin are accepted. The
    refusal leaves the earlier assignment as the only row."""
    assert (await _assign(steward=ANA, review_every_days=90)).changed
    world.roles["viewer@example.com"] = Role.VIEWER
    for subject in ("viewer@example.com", "nobody@example.com"):
        with pytest.raises(ValidationError, match="holds no writer or admin grant"):
            await _assign(steward=subject)
    assert world.assigns() == [("glossary/sla", ANA, 90)]
    assert (await _assign(steward=BO)).changed


async def test_assign_refusal_names_the_grant_to_make(world: _World) -> None:
    """A role carried only by a token is not a grant: the refusal says what to do."""
    with pytest.raises(ValidationError) as refused:
        await _assign(steward="Nobody@Example.com", review_every_days=90)
    assert refused.value.message == (
        "nobody@example.com holds no writer or admin grant on team; "
        "grant one with grants.create, or name a group"
    )


async def test_a_dry_run_answers_as_the_write_would_and_appends_no_row(world: _World) -> None:
    """A dry run passes every check of the write, so a caller that previews an
    assignment reads the write's own answer: the refusal a steward without a grant or a
    missing memory gets, else `changed` and the item the row would leave. It appends
    nothing either way."""
    with pytest.raises(ValidationError) as refused:
        await _assign(steward="nobody@example.com", review_every_days=90, dry_run=True)
    assert refused.value.message == (
        "nobody@example.com holds no writer or admin grant on team; "
        "grant one with grants.create, or name a group"
    )
    with pytest.raises(NotFoundError):
        await _assign("notes/absent", steward=ANA, review_every_days=90, dry_run=True)
    judged = await _assign(steward=" Ana@Example.com ", review_every_days=90, dry_run=True)
    assert world.rows == [] and not (await _get()).found
    assert judged.changed and judged.dry_run and judged.item is not None

    written = await _assign(steward=ANA, review_every_days=90)
    assert written.item is not None and not written.dry_run and len(world.rows) == 1
    assert judged.item.model_dump(exclude=STAMP) == written.item.model_dump(exclude=STAMP)

    # The stored assignment, sent again, would write nothing.
    same = await _assign(steward=ANA, dry_run=True)
    assert (same.changed, same.dry_run, same.item) == (False, True, written.item)
    # A change is answered as it would read, and the stored row stays the newest.
    ended = await _assign(review_every_days=0, dry_run=True)
    assert ended.changed and ended.item is not None
    assert (ended.item.review_every_days, ended.item.state) == (0, None)
    assert world.assigns() == [("glossary/sla", ANA, 90)]
    assert (await _get()).item == written.item


async def test_a_dry_run_of_the_fallback_steward_answers_as_the_write_and_appends_no_row(
    world: _World,
) -> None:
    """Fails when a dry run of the namespace's fallback steward appends a row, passes a
    steward the write refuses, or answers another item than the write answers and the
    get then reads back."""
    with pytest.raises(ValidationError, match="the fallback steward is a person"):
        await _assign("", target_kind="namespace", steward="group:platform", dry_run=True)
    judged = await _assign("", target_kind="namespace", steward=f" {BO.title()} ", dry_run=True)
    assert world.rows == [] and not (await _get("", "namespace")).found
    assert judged.changed and judged.dry_run and judged.item is not None
    assert (judged.item.target_kind, judged.item.agent, judged.item.steward) == (
        "namespace",
        "-",
        BO,
    )

    written = await _assign("", target_kind="namespace", steward=BO)
    assert written.item is not None and not written.dry_run and len(world.rows) == 1
    assert judged.item.model_dump(exclude=STAMP) == written.item.model_dump(exclude=STAMP)
    assert (await _get("", "namespace")).item == written.item

    # Another fallback is judged against the stored one, which stays the fallback.
    other = await _assign("", target_kind="namespace", steward=ANA, dry_run=True)
    assert other.changed and other.item is not None
    assert (other.item.steward, other.item.responsible) == (ANA, ANA)
    same = await _assign("", target_kind="namespace", steward=BO, dry_run=True)
    assert (same.changed, same.dry_run, same.item) == (False, True, written.item)
    assert (await _list()).fallback_steward == BO and len(world.rows) == 1


async def test_a_dry_run_of_a_group_steward_answers_as_the_write_and_appends_no_row(
    world: _World,
) -> None:
    """Fails when a dry run that names a group appends a row, passes a group the write
    refuses, or answers another item than the write answers and the get then reads
    back."""
    world.groups["empty"] = []
    for group in ("group:empty", "group:unknown"):
        with pytest.raises(ValidationError, match="is not a live group with a member"):
            await _assign(steward=group, review_every_days=90, dry_run=True)
    judged = await _assign(steward="group:platform", review_every_days=90, dry_run=True)
    assert world.rows == [] and not (await _get()).found
    assert judged.changed and judged.dry_run and judged.item is not None
    assert (judged.item.steward, judged.item.problem) == ("group:platform", None)

    written = await _assign(steward="group:platform", review_every_days=90)
    assert written.item is not None and not written.dry_run and len(world.rows) == 1
    assert judged.item.model_dump(exclude=STAMP) == written.item.model_dump(exclude=STAMP)
    assert (await _get()).item == written.item

    # A group that lost its members reads as a problem in the dry run of another field.
    world.groups["platform"] = []
    later = await _assign(review_every_days=60, dry_run=True)
    assert later.changed and later.item is not None
    assert (later.item.review_every_days, later.item.problem) == (60, "group_inactive")
    assert world.assigns() == [("glossary/sla", "group:platform", 90)]


def test_a_dry_run_over_http_is_audited_as_one_and_inserts_no_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a dry run sent to `POST /v1/stewardship.assign` inserts into
    `loom.stewardship_events`, or leaves an audit row that does not say `dry_run`: a
    reader of the audit log would count an assignment that was never made. The write
    after it inserts the one row its answer describes, and its audit row says so."""
    table = RecordingCH()
    audited: list[dict[str, Any]] = []

    async def audit(**row: Any) -> None:
        audited.append(row)

    served = wire(monkeypatch, [stewardship_assign])
    admin = principal("admin", org=ORG, namespaces=(NS,), subject=BO, service_account=False)
    monkeypatch.setattr(bearer, "authenticate_token", AsyncMock(return_value=admin))
    monkeypatch.setattr(transport_common, "emit_op_audit", audit)
    monkeypatch.setattr(store, "insert_event", functools.partial(INSERT_EVENT, ch=table))
    target = {"org": ORG, "namespace": NS, "target_kind": "memory", "target_key": "glossary/sla"}
    assignment = {**target, "steward": ANA, "review_every_days": 90}

    judged = served.post(stewardship_assign, {**assignment, "dry_run": True})
    assert judged.status_code == 200, judged.text
    assert (judged.json()["changed"], judged.json()["dry_run"]) == (True, True)
    assert table.inserted(store.TABLE) == [] and table.calls == []
    (row,) = audited
    assert (row["op_name"], row["org"], row["namespace"], row["actor"]) == (
        "stewardship.assign",
        ORG,
        NS,
        BO,
    )
    subject = row["subject"]
    assert subject["dry_run"] is True
    # The target and the interval as sent; the steward by its length, as any text is.
    assert (subject["target_kind"], subject["target_key"]) == ("memory", "glossary/sla")
    assert (subject["review_every_days"], subject["steward"]["chars"]) == (90, len(ANA))

    written = served.post(stewardship_assign, assignment)
    assert written.status_code == 200, written.text
    item = StewardshipAssignOutput.model_validate(written.json()).item
    assert item is not None and written.json()["dry_run"] is False
    (stored,) = table.inserted(store.TABLE)
    assert stored == {
        "org": ORG,
        "namespace": NS,
        "target_kind": "memory",
        "target_key": "glossary/sla",
        "agent": item.agent,
        "at": stored["at"],
        "event": "assign",
        "steward": ANA,
        "review_every_days": 90,
        "actor": f"human:{BO}",
    }
    assert (item.steward, item.review_every_days, item.assigned_by) == (ANA, 90, f"human:{BO}")
    assert item.assigned_at == as_aware_utc(stored["at"])
    assert [r["subject"]["dry_run"] for r in audited] == [True, False]


async def test_an_assign_whose_item_cannot_be_read_appends_no_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the write appends its row before it reads the item it answers: a read
    that fails then leaves an assignment stored by a call that answered an error, and
    no audit row says who made it."""

    async def unread(*_: Any, **__: Any) -> StewardshipGetOutput:
        raise OverloadedError("the item could not be read")

    monkeypatch.setattr(app, "_read_target", unread)
    with pytest.raises(OverloadedError, match="the item could not be read"):
        await _assign(steward=ANA, review_every_days=90)
    assert world.rows == []


async def test_a_dry_run_is_refused_while_a_replica_predates_the_table(world: _World) -> None:
    """The write answers a retryable 503 during the rollout, so its dry run does too."""
    world.fleet = app.STEWARDSHIP_MIGRATION - 1
    with pytest.raises(OverloadedError, match="not every replica records stewardship"):
        await _assign(steward=ANA, review_every_days=90, dry_run=True)


@pytest.mark.parametrize("subject", ["user:u1", "sa:ci-bot", "agent:planner", "everyone", "*"])
async def test_assign_refuses_an_end_user_a_service_account_an_agent_and_everyone(
    world: _World, subject: str
) -> None:
    """None of them can call the stewardship ops, so none answers for an item, even one
    that holds a grant."""
    world.roles[subject] = Role.ADMIN
    with pytest.raises(ValidationError) as refused:
        await _assign(steward=subject, review_every_days=90)
    assert refused.value.message == f"a steward is a Loom account or a group; {subject} is neither"
    assert world.rows == []


async def test_assign_refuses_a_revoked_steward(world: _World) -> None:
    """A revoked sign-in is refused though its grant is still live."""
    world.revoked.add(ANA)
    with pytest.raises(ValidationError) as refused:
        await _assign(steward=ANA, review_every_days=90)
    assert refused.value.message == f"{ANA} cannot sign in; name another steward"


async def test_assign_names_a_live_group_and_refuses_an_empty_or_unknown_one(world: _World) -> None:
    world.groups["empty"] = []
    for group in ("group:empty", "group:unknown"):
        with pytest.raises(ValidationError, match="is not a live group with a member"):
            await _assign(steward=group, review_every_days=90)
    out = await _assign(steward="group:platform", review_every_days=90)
    assert out.item is not None and (out.item.steward, out.item.problem) == ("group:platform", None)
    with pytest.raises(ValidationError, match="the fallback steward is a person"):
        await _assign("", target_kind="namespace", steward="group:platform")


async def test_a_row_owned_by_a_user_is_not_found(world: _World) -> None:
    """A target has no user or session: a key that only one user's row holds answers as
    a key nobody holds, and the read names the shared identity."""
    world.holds("notes/private", user_id="u1")
    with pytest.raises(NotFoundError) as owned:
        await _assign("notes/private", steward=ANA, review_every_days=90)
    with pytest.raises(NotFoundError) as absent:
        await _assign("notes/absent", steward=ANA, review_every_days=90)
    assert owned.value.message == "no live memory notes/private in team"
    assert absent.value.message == "no live memory notes/absent in team"
    assert ("-", "-", "-", "notes/private") in world.asked
    assert world.rows == []


@pytest.mark.parametrize(
    ("withheld", "message"),
    [
        ("high", "a sensitive memory takes no steward"),
        ("size", "a memory over 16384 bytes takes no steward; store it as a document"),
    ],
)
async def test_assign_refuses_a_row_whose_hash_is_withheld(
    world: _World, withheld: str, message: str
) -> None:
    """A review binds a hash, and these rows are served none."""
    world.holds("secret", hash_withheld=withheld, content_sha256="")
    with pytest.raises(ValidationError) as refused:
        await _assign("secret", steward=ANA, review_every_days=90)
    assert refused.value.message == message


async def test_omitted_fields_keep_the_stored_assignment(world: _World) -> None:
    await _assign(steward=ANA, review_every_days=90)
    await _assign(review_every_days=180)
    await _assign(steward=BO)
    await _assign(steward="")
    assert world.assigns() == [
        ("glossary/sla", ANA, 90),
        ("glossary/sla", ANA, 180),
        ("glossary/sla", BO, 180),
        ("glossary/sla", "", 180),
    ]
    item = (await _get()).item
    assert item is not None and (item.steward, item.problem) == ("", "unassigned")


async def test_an_unchanged_assignment_writes_nothing(world: _World) -> None:
    """A repeat of the stored assignment, in any spelling of the steward, answers
    `changed=false` and appends no row after the one that landed."""
    first = await _assign(steward=ANA, review_every_days=90)
    assert first.changed and len(world.rows) == 1
    for fields in (
        {"steward": ANA, "review_every_days": 90},
        {"steward": " Ana@Example.com "},
        {"review_every_days": 90},
    ):
        again = await _assign(**fields)
        assert not again.changed and again.item == first.item
    assert len(world.rows) == 1
    never = await _assign("glossary/other", steward="")
    assert (never.changed, never.item) == (False, None)


async def test_an_interval_change_keeps_a_steward_with_a_problem(world: _World) -> None:
    """Only a steward that differs from the stored one is checked: the admin can change
    the interval of an item whose steward lost the grant, and the problem stays shown."""
    await _assign(steward=ANA, review_every_days=90)
    del world.roles[ANA]
    out = await _assign(steward=ANA, review_every_days=60)
    assert out.changed and out.item is not None
    assert (out.item.steward, out.item.review_every_days) == (ANA, 60)
    assert (out.item.problem, out.item.responsible) == ("steward_no_grant", "")


async def test_a_missing_item_can_be_ended(world: _World) -> None:
    """Ending stewardship needs no live target: an item whose memory is gone reads
    `missing` and leaves the list once ended; putting it back needs the memory."""
    await _assign(steward=ANA, review_every_days=90)
    world.memory.clear()
    assert [i.state for i in (await _list()).items] == ["missing"]
    ended = await _assign(review_every_days=0)
    assert ended.changed and ended.item is not None
    assert (ended.item.review_every_days, ended.item.state, ended.item.problem) == (0, None, None)
    # The stored steward's standing is not read for an ended item, so nobody is named.
    assert (ended.item.steward, ended.item.responsible) == (ANA, "")
    assert (await _get()).item == ended.item
    assert (await _list()).items == []
    with pytest.raises(NotFoundError):
        await _assign(steward=ANA, review_every_days=90)


async def test_an_end_that_names_nobody_drops_the_steward(world: _World) -> None:
    """The dashboard ends an item with steward '' and the interval 0 in one call: the
    ended item keeps no steward, so putting it back with an interval alone names nobody."""
    await _assign(steward=ANA, review_every_days=90)
    ended = await _assign(steward="", review_every_days=0)
    assert ended.changed and ended.item is not None
    assert (ended.item.steward, ended.item.review_every_days) == ("", 0)
    assert world.assigns()[-1] == ("glossary/sla", "", 0)
    assert (await _list()).items == []
    back = await _assign(review_every_days=90)
    assert back.item is not None
    assert (back.item.steward, back.item.problem) == ("", "unassigned")


async def test_a_reassignment_keeps_the_reviews(world: _World) -> None:
    """An assignment appends a row and updates none: the review recorded under the
    earlier steward is still the item's last review."""
    await _assign(steward=ANA, review_every_days=90)
    review = {
        **world.rows[0],
        "event": "review",
        "steward": "",
        "review_every_days": 0,
        "result": "confirmed",
        "sha256": SHA,
        "target_version": 7,
        "actor": f"human:{ANA}",
        "at": world.rows[0]["at"] + timedelta(seconds=1),
    }
    world.rows.append(review)
    out = await _assign(steward=BO)
    assert out.item is not None and out.item.steward == BO
    assert out.item.state == "current" and out.item.last_review is not None
    assert out.item.last_review.reviewed_by == f"human:{ANA}"
    read = await _get()
    assert [(r.result, r.of_current_content) for r in read.reviews] == [("confirmed", True)]
    assert review in world.rows


async def test_the_ceiling_refuses_the_next_item(world: _World) -> None:
    """The item after MAX_ITEMS is refused; an item already under stewardship can still
    change at the ceiling, and ending one makes room."""
    at = datetime(2026, 1, 1)
    for n in range(rules.MAX_ITEMS):
        await world.insert_event(
            store.assign_row(
                ORG,
                NS,
                ("memory", f"k{n}", "-"),
                at=at,
                steward=ANA,
                review_every_days=90,
                actor="-",
            )
        )
    with pytest.raises(ValidationError) as refused:
        await _assign(steward=ANA, review_every_days=90)
    assert refused.value.message == "team has 500 items under stewardship; end one first"
    assert len(world.rows) == rules.MAX_ITEMS
    assert (await _assign("k1", review_every_days=120)).changed
    assert (await _assign("k2", review_every_days=0)).changed
    assert (await _assign(steward=ANA, review_every_days=90)).changed


async def test_a_later_assignment_wins_over_a_faster_clock(world: _World) -> None:
    """A row another replica stamped ahead of this clock does not outrank the next
    write: it is stamped one millisecond after the newest row of the target."""
    ahead = datetime.now() + timedelta(days=2)
    await world.insert_event(
        store.assign_row(
            ORG,
            NS,
            ("memory", "glossary/sla", "-"),
            at=ahead,
            steward=ANA,
            review_every_days=90,
            actor="-",
        )
    )
    out = await _assign(steward=BO)
    assert out.item is not None and out.item.steward == BO
    assert world.rows[-1]["at"] == ahead + timedelta(milliseconds=1)
    assert rules.next_at(datetime(2026, 1, 1), None) == datetime(2026, 1, 1)
    assert [i.steward for i in (await _list()).items] == [BO]


async def test_writes_refuse_while_a_replica_predates_the_table(world: _World) -> None:
    """An older replica's erasure has no step for the rows: an assign answers a
    retryable 503 and writes nothing, while the reads keep answering."""
    await _assign(steward=ANA, review_every_days=90)
    world.fleet = app.STEWARDSHIP_MIGRATION - 1
    with pytest.raises(OverloadedError) as refused:
        await _assign(steward=BO)
    assert refused.value.message == "not every replica records stewardship; retry after the rollout"
    assert refused.value.extra == {"retry_after_s": 30}
    assert world.assigns() == [("glossary/sla", ANA, 90)]
    assert (await _get()).found and len((await _list()).items) == 1


def test_the_stewardship_gate_names_its_migration_file() -> None:
    """A renumbered migration that leaves the constant behind would open the gate to a
    replica without the table."""
    from server.core.paths import MIGRATIONS_DIR

    assert (MIGRATIONS_DIR / f"{app.STEWARDSHIP_MIGRATION}_stewardship_events.sql").is_file()


def test_assign_does_not_register_a_namespace() -> None:
    """A refused assign on a name nobody registered must not make the caller its owner."""
    from server.identity.app.namespace_autoregister import should_autoregister
    from server.memory.api.ops_stewardship import stewardship_assign
    from server.settings import settings

    assert "stewardship." in settings.namespace_autoregister_skip_prefixes.split(",")
    assert stewardship_assign.required_role == Role.ADMIN and stewardship_assign.audit
    assert not should_autoregister(stewardship_assign, ORG, "unregistered")


def _field_names(model: type[BaseModel], seen: set[type] | None = None) -> set[str]:
    """Every field name of a model and of the models its fields hold."""
    seen = seen if seen is not None else set()
    if model in seen:
        return set()
    seen.add(model)
    names = set(model.model_fields)
    for field in model.model_fields.values():
        for inner in _models_in(field.annotation):
            names |= _field_names(inner, seen)
    return names


def _models_in(annotation: Any) -> list[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return [m for arg in getattr(annotation, "__args__", ()) for m in _models_in(arg)]


async def test_no_2xx_answer_carries_a_hash(world: _World) -> None:
    """The hash a review binds is compared on the server and never served: a list or a
    history row would give back the hash a sensitive row's reads withhold."""
    for model in (StewardshipAssignOutput, StewardshipListOutput, StewardshipGetOutput):
        assert not [n for n in _field_names(model) if "sha" in n or "hash" in n], model
    await _assign(steward=ANA, review_every_days=90)
    world.rows.append(
        {
            **world.rows[0],
            "event": "review",
            "result": "confirmed",
            "sha256": SHA,
            "target_version": 7,
            "at": world.rows[0]["at"] + timedelta(seconds=1),
        }
    )
    answers = [await _get(), await _list(), await _assign(review_every_days=60)]
    assert all(SHA not in a.model_dump_json() for a in answers)


@pytest.mark.parametrize(
    ("fields", "names"),
    [
        ({}, "steward, review_every_days"),
        ({"review_every_days": 29}, "review_every_days: 30 to 730 days"),
        ({"steward": ANA, "review_every_days": 0}, "steward: an item whose stewardship ends"),
        ({"steward": ANA}, "review_every_days: an item not under stewardship needs"),
        ({"target_kind": "namespace", "steward": ANA, "review_every_days": 90}, "no interval"),
        (
            {"target_kind": "namespace", "steward": ANA, "key": "k"},
            "target_key: leave it out for the namespace",
        ),
        ({"key": "", "steward": ANA, "review_every_days": 90}, "target_key: a memory target"),
    ],
)
async def test_assign_names_the_field_and_the_rule_it_breaks(
    world: _World, fields: dict[str, Any], names: str
) -> None:
    fields = dict(fields)
    key = fields.pop("key", "" if fields.get("target_kind") == "namespace" else "glossary/sla")
    with pytest.raises(ValidationError) as refused:
        await _assign(key, **fields)
    assert names in refused.value.message
    assert world.rows == []


async def test_the_fallback_steward_answers_for_items_with_nobody_to_act(world: _World) -> None:
    """The namespace row names one person; an unassigned item, a group's item and an
    item whose steward has a problem are theirs, and `mine` lists them for that caller."""
    world.holds("b")
    world.holds("c")
    await _assign(steward="", review_every_days=90)
    await _assign("b", steward="group:platform", review_every_days=90)
    await _assign("c", steward=ANA, review_every_days=90)
    out = await _assign("", target_kind="namespace", steward=BO)
    assert out.item is not None and (out.item.steward, out.item.state) == (BO, None)
    listed = await _list()
    assert (listed.fallback_steward, listed.fallback_problem) == (BO, None)
    assert {i.target_key: i.responsible for i in listed.items} == {
        "glossary/sla": BO,
        "b": BO,
        "c": ANA,
    }
    assert listed.items[0].target_key == "glossary/sla"  # the item with a problem leads
    assert listed.counts.model_dump() == {
        "total": 3,
        "by_state": {"never_reviewed": 3},
        "by_problem": {"unassigned": 1},
        # The fallback steward answers for each of them.
        "nobody_to_act": 0,
    }
    with acting_as(
        principal("writer", org=ORG, namespaces=(NS,), subject=BO, service_account=False)
    ):
        mine = await _list(mine=True)
    assert sorted(i.target_key for i in mine.items) == ["b", "glossary/sla"]
    assert mine.counts.total == 3
    assert [i.target_key for i in (await _list(problems_only=True)).items] == ["glossary/sla"]
    cut = await _list(limit=1, fields=["steward"])
    assert cut.truncated and cut.items[0].model_dump() == {
        "target_kind": "memory",
        "target_key": "glossary/sla",
        "agent": "-",
        "steward": "",
    }


@pytest.mark.parametrize("agent", ["loom-cli", "claude-desktop", "-"])
async def test_the_namespace_target_is_one_row_whatever_agent_the_call_carries(
    world: _World, agent: str
) -> None:
    """The SDK, `loom call` and MCP put the caller's agent on every call that leaves it
    out: the namespace is the same row with it, through the assign and the get."""
    out = await _assign("", target_kind="namespace", steward=BO, agent=agent)
    assert out.changed and out.item is not None
    assert (out.item.target_kind, out.item.agent, out.item.steward) == ("namespace", "-", BO)
    assert [(r["target_kind"], r["target_key"], r["agent"]) for r in world.rows] == [
        ("namespace", "", "-")
    ]
    read = await app.handle_stewardship_get(
        StewardshipGetInput(org=ORG, namespace=NS, target_kind="namespace", agent=agent)
    )
    assert read.found and read.item == out.item
    again = await _assign("", target_kind="namespace", steward=BO, agent="another-agent")
    assert not again.changed and len(world.rows) == 1
    assert (await _list()).fallback_steward == BO


async def test_an_assignment_is_stamped_with_the_token_principal(world: _World) -> None:
    """`actor` comes from the token, case-folded as an erasure matches it; no body field
    names it."""
    admin = principal(
        "admin", org=ORG, namespaces=(NS,), subject="Lead@Example.com", service_account=False
    )
    with acting_as(admin):
        out = await _assign(steward=ANA, review_every_days=90)
    assert world.rows[0]["actor"] == "human:lead@example.com"
    assert out.item is not None and out.item.assigned_by == "human:lead@example.com"
    assert "actor" not in StewardshipAssignInput.model_fields


async def test_a_list_that_reaches_its_bound_fails(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cut list is never served as whole: the call fails and names the namespace."""
    from server.core.errors import LoomServerError

    monkeypatch.setattr(app, "_STATE_CAP", 2)
    world.holds("b")
    await _assign(steward=ANA, review_every_days=90)
    await _assign("b", steward=ANA, review_every_days=90)
    with pytest.raises(LoomServerError, match="team holds more items") as failed:
        await _list()
    assert failed.value.status_code == 500


async def test_a_row_revised_between_the_two_reads_is_read_again(world: _World) -> None:
    """A live row with no hash and no reason was revised under the read: one more read
    settles it, and a row that stays unsettled asks for a retry, never `missing`."""
    await _assign(steward=ANA, review_every_days=90)
    world.memory[0]["content_sha256"] = ""
    with pytest.raises(OverloadedError, match="changed while its state was read"):
        await _list()
    reads = 0

    async def settles_on_the_second_read(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal reads
        reads += 1
        world.memory[0]["content_sha256"] = SHA if reads > 1 else ""
        return await world.live_revisions(*args, **kwargs)

    app.live_revisions = settles_on_the_second_read  # type: ignore[assignment]
    try:
        assert [i.state for i in (await _list()).items] == ["never_reviewed"]
    finally:
        app.live_revisions = world.live_revisions  # type: ignore[assignment]
    assert reads == 2


class Postgres:
    """The Postgres authority over the real `live_revisions` and the real
    `label_heads_by_identity_keys`: `heads` holds the authority's live head of the
    item's key, `published` is the version of that row ClickHouse holds, and nothing is
    behind when a read waits for ClickHouse."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, key: str = "glossary/sla") -> None:
        self.key = key
        self.heads: dict[tuple[str, ...], dict[str, Any]] = {
            (ORG, NS, "-", "-", "-", key): {
                "version": 8,
                "value": "A promise.",
                "redacted_at": None,
                "namespace": NS,
                "label_set_id": 0,
                "reach_removed": [],
                "input_namespaces": [],
            }
        }
        self.published = 8
        self.ch = RecordingCH().on("FROM loom.memory FINAL", self._rows)
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg_memory, "served_key_heads", self._served_key_heads)
        monkeypatch.setattr(pg_memory, "barrier", self._nothing_behind)
        monkeypatch.setattr(pg_memory, "label_heads_by_identity_keys", self._label_heads)
        monkeypatch.setattr(app, "live_revisions", self._live_revisions)
        monkeypatch.setattr(app, "label_heads_by_identity_keys", label_heads_by_identity_keys)

    def _rows(self, sql: str, _params: Any) -> list[dict[str, Any]]:
        """ClickHouse's row of the key, which a condition that leaves out the entries
        its head carries (`hasAny(reach_removed, ...)`) does not return."""
        carried = any(head["reach_removed"] for head in self.heads.values())
        return [] if carried and "reach_removed" in sql else [self._row()]

    def _row(self) -> dict[str, Any]:
        return {
            "memory_key": self.key,
            "namespace": next(
                (k[1] for k, h in self.heads.items() if h["version"] == self.published), NS
            ),
            "id": "00000000-0000-0000-0000-0000000000a1",
            "version": self.published,
            "sensitivity": "low",
            "value_len": 10,
            "redacted": 0,
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "memory_type": "fact",
            "source_class": "asserted",
            "updated_at": datetime(2026, 1, 1),
            "status": "active",
        }

    async def _served_key_heads(
        self,
        org: str,
        ids: Sequence[tuple[str, ...]],
        *,
        label: label_scope.LabelScope,
        include_tombstoned: bool,
        **_: Any,
    ) -> dict[tuple[str, ...], dict[str, Any]]:
        """The live head the test caller can read under either name of the key."""
        assert not include_tombstoned
        return {
            k[2:]: {**head, "memory_id": self._row()["id"], "org": org, "memory_key": k[-1]}
            for k, head in self.heads.items()
            if k[0] == org
            and k[2:] in ids
            and head.get("tombstoned_at") is None
            and label_scope.admits(head, label)
        }

    async def _heads_by_keys(
        self, keys: Sequence[tuple[str, ...]], *, include_tombstoned: bool = False, **_: Any
    ) -> dict[tuple[str, ...], dict[str, Any]]:
        return {
            k: self.heads[k]
            for k in keys
            if k in self.heads
            and (include_tombstoned or self.heads[k].get("tombstoned_at") is None)
        }

    async def _label_heads(
        self, keys: Sequence[tuple[str, ...]], *, include_tombstoned: bool = False
    ) -> dict[tuple[str, ...], dict[str, Any]]:
        """`pg_memory.label_heads_by_identity_keys`: the heads' identity, version and
        label columns alone."""
        heads = await self._heads_by_keys(keys, include_tombstoned=include_tombstoned)
        return {
            k: _label_head(k, h, include_tombstoned=include_tombstoned) for k, h in heads.items()
        }

    async def _nothing_behind(self, *_: Any, **__: Any) -> pg_memory.Barrier:
        return pg_memory.Barrier({})

    async def _live_revisions(self, org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        return await live_revisions(org, ns, ch=self.ch, **kw)  # type: ignore[arg-type]


async def test_a_head_clickhouse_trails_is_read_again_and_never_reads_missing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority a write that commits after the wait for ClickHouse
    began leaves ClickHouse one version behind, and `live_revisions` serves no row for a
    key whose ClickHouse row is not the authority's head. The memory is live: the item
    is read once more, asks for a retry while ClickHouse trails, and reads its state
    once ClickHouse holds the head. Only a key the authority holds no live head of reads
    `missing`."""
    await _assign(steward=ANA, review_every_days=90)
    postgres = Postgres(monkeypatch)
    postgres.published = 7
    with pytest.raises(OverloadedError, match="changed while its state was read") as retry:
        await _list()
    assert retry.value.extra["retry_after_s"] == 1
    assert len(postgres.ch.calls) == 2
    postgres.published = 8
    assert [i.state for i in (await _list()).items] == ["never_reviewed"]
    postgres.heads.clear()
    assert [i.state for i in (await _list()).items] == ["missing"]


def _event(key: str, event: str, at: str, **cols: Any) -> str:
    row = {"steward": "", "review_every_days": 0, "result": "", "sha256": "", "actor": "a", **cols}
    names = ", ".join(row)
    values = ", ".join(repr(v) for v in row.values())
    kind = "namespace" if key == "" else "memory"
    return (
        "INSERT INTO loom.stewardship_events (org, namespace, target_kind, target_key, at, "
        f"event, {names}) VALUES ('acme', 'team', '{kind}', '{key}', '{at}', '{event}', {values})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_statements_read_the_newest_row_of_each_event(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """On the production table: the newest assignment and review of a target win, an
    ended item leaves the list, the namespace row stays, and another namespace's rows
    are not read."""
    db = KeptCH(tmp_path_factory.mktemp("stewardship"), ddl("stewardship_events"))
    db.create(
        _event("k1", "assign", "2026-01-01 00:00:00.000", steward=ANA, review_every_days=90),
        _event("k1", "assign", "2026-01-02 00:00:00.000", steward=BO, review_every_days=60),
        _event("k1", "review", "2026-01-03 00:00:00.000", result="confirmed", sha256=SHA),
        _event("k1", "review", "2026-01-04 00:00:00.000", result="needs_evidence", sha256="b"),
        _event("k2", "assign", "2026-01-01 00:00:00.000", steward=ANA, review_every_days=90),
        _event("k2", "assign", "2026-01-02 00:00:00.000", steward=ANA, review_every_days=0),
        _event("", "assign", "2026-01-01 00:00:00.000", steward=BO),
        _event(
            "k9", "assign", "2026-01-01 00:00:00.000", steward=ANA, review_every_days=90
        ).replace("'team'", "'other'"),
    )
    state = await store.namespace_state(ORG, NS, 10, ch=db)  # type: ignore[arg-type]
    by_key = {r["target_key"]: r for r in state}
    assert set(by_key) == {"k1", ""}
    assert (by_key["k1"]["steward"], by_key["k1"]["review_every_days"]) == (BO, 60)
    assert (by_key["k1"]["result"], by_key["k1"]["sha256"]) == ("needs_evidence", "b")
    assert (by_key[""]["steward"], by_key[""]["result"]) == (BO, "")
    events = await store.target_events(ORG, NS, "memory", "k1", "-", 1, ch=db)  # type: ignore[arg-type]
    assert sorted((r["target_kind"], r["event"], r["steward"], r["result"]) for r in events) == [
        ("memory", "assign", BO, ""),
        ("memory", "review", "", "needs_evidence"),
        ("namespace", "assign", BO, ""),
    ]
    ended = await store.target_events(ORG, NS, "memory", "k2", "-", 20, ch=db)  # type: ignore[arg-type]
    assert [r["review_every_days"] for r in ended if r["target_kind"] == "memory"] == [0, 90]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_rows_of_one_millisecond_read_the_same_in_both_statements(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Two calls at once can stamp one millisecond. Assignments that tie on it and on
    the steward are ordered by the interval and then the actor; reviews that tie on it
    and on the hash by the actor, then the result, then the version. So the list and the
    get read the same assignment and the same review whichever row was written first."""
    assigns = {
        "k1": [(60, "b"), (90, "a")],
        "k2": [(90, "a"), (60, "b")],
        "k3": [(90, "a"), (90, "b")],
        "k4": [(90, "b"), (90, "a")],
        "k5": [(90, "a")],
        "k6": [(90, "a")],
    }
    assigned = {
        "k1": (90, "a"),
        "k2": (90, "a"),
        "k3": (90, "b"),
        "k4": (90, "b"),
        "k5": (90, "a"),
        "k6": (90, "a"),
    }
    # Two people, one person with two results and one person on two versions, each pair
    # written in both orders.
    reviews = {
        "k1": [("confirmed", "a", 7), ("correction_requested", "b", 7)],
        "k2": [("correction_requested", "b", 7), ("confirmed", "a", 7)],
        "k3": [("confirmed", "a", 7), ("needs_evidence", "a", 7)],
        "k4": [("needs_evidence", "a", 7), ("confirmed", "a", 7)],
        "k5": [("confirmed", "a", 7), ("confirmed", "a", 9)],
        "k6": [("confirmed", "a", 9), ("confirmed", "a", 7)],
    }
    reviewed = {
        "k1": ("correction_requested", "b", 7),
        "k2": ("correction_requested", "b", 7),
        "k3": ("needs_evidence", "a", 7),
        "k4": ("needs_evidence", "a", 7),
        "k5": ("confirmed", "a", 9),
        "k6": ("confirmed", "a", 9),
    }
    db = KeptCH(tmp_path_factory.mktemp("stewardship-ties"), ddl("stewardship_events"))
    db.create(
        *(
            _event(
                key,
                "assign",
                "2026-01-05 00:00:00.000",
                steward=ANA,
                review_every_days=days,
                actor=actor,
            )
            for key, rows in assigns.items()
            for days, actor in rows
        ),
        *(
            _event(
                key,
                "review",
                "2026-01-06 00:00:00.000",
                result=result,
                sha256=SHA,
                target_version=version,
                actor=actor,
            )
            for key, rows in reviews.items()
            for result, actor, version in rows
        ),
    )
    state = await store.namespace_state(ORG, NS, 10, ch=db)  # type: ignore[arg-type]
    listed = {r["target_key"]: r for r in state}
    assert {k: (r["review_every_days"], r["assigned_by"]) for k, r in listed.items()} == assigned
    assert {
        k: (r["result"], r["reviewed_by"], int(r["target_version"])) for k, r in listed.items()
    } == reviewed
    for key in assigned:
        rows = await store.target_events(ORG, NS, "memory", key, "-", 1, ch=db)  # type: ignore[arg-type]
        got = {r["event"]: r for r in rows}
        assert len(rows) == 2, key
        assert (got["assign"]["review_every_days"], got["assign"]["actor"]) == assigned[key], key
        review = got["review"]
        newest = (review["result"], review["actor"], int(review["target_version"]))
        assert newest == reviewed[key], key
