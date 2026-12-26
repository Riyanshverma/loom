"""`reads.live_revisions` names rows by id, by identity or by both: the branches its
statement carries for each call, and the rows each form returns on clickhouse-local
against the production table."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.core.hashing import served_content_sha256
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, scope_and
from server.memory.store.reads import RowKey, live_revisions
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

OWN_U1 = ReadFilters(scope="own_user", user_id="u1", session_id=None)

A1 = "00000000-0000-0000-0000-0000000000a1"
A2 = "00000000-0000-0000-0000-0000000000a2"
A3 = "00000000-0000-0000-0000-0000000000a3"
A4 = "00000000-0000-0000-0000-0000000000a4"
A5 = "00000000-0000-0000-0000-0000000000a5"
A6 = "00000000-0000-0000-0000-0000000000a6"

# The list each `IN` of a statement reads.
_IN_LIST = re.compile(r"\bIN\s*\{(\w+):Array\(")


@pytest.mark.parametrize(
    ("ids", "identities", "branches"),
    [
        ([A1], [], {"ids"}),
        ([], [("a", "u1", "s", "k2")], {"identities"}),
        ([A1], [("a", "u1", "s", "k2")], {"ids", "identities"}),
    ],
)
async def test_an_empty_list_sends_no_branch_for_it(
    ids: list[str], identities: list[RowKey], branches: set[str]
) -> None:
    """An `IN` over an empty list keeps the other branch from pruning by the key, so the
    statement names only the lists that hold a row, inside the same tenant and read scope."""
    ch = RecordingCH(strict=False)
    await live_revisions(
        "o",
        "n",
        scope=OWN_U1,
        memory_ids=ids,
        identities=identities,
        hash_max_bytes=0,
        ch=ch,  # type: ignore[arg-type]
    )
    (sent,) = ch.calls
    sql = " ".join(sent.sql.split())
    assert set(_IN_LIST.findall(sql)) == branches
    assert [name for name in branches if not sent.params[name]] == []
    assert {"ids", "identities"} & sent.params.keys() == branches
    assert (" OR " in sql) == (len(branches) == 2)
    assert (
        "WHERE org = {org:String} AND (namespace = {ls_t0:String}) AND tombstoned_at IS NULL" in sql
    )
    assert scope_and(OWN_U1, {}).strip() in sql
    assert sql.endswith("LIMIT {cap:UInt32}")
    assert sent.params["cap"] == len(ids) + len(identities)
    assert (sent.params["org"], sent.params["ls_t0"], sent.params["scope_uid"]) == ("o", "n", "u1")


async def test_both_lists_empty_runs_no_statement() -> None:
    """A call that names no row answers nothing without a round trip."""
    ch = RecordingCH()
    rows = await live_revisions(
        "o",
        "n",
        scope=WHOLE_NAMESPACE,
        memory_ids=[],
        identities=[],
        hash_max_bytes=100,
        ch=ch,  # type: ignore[arg-type]
    )
    assert rows == []
    assert ch.calls == []


def _memory(
    mid: str,
    namespace: str,
    user: str,
    key: str,
    version: int = 1,
    tombstoned: bool = False,
    *,
    label: int = 0,
    value: str = "v",
    sensitivity: str = "low",
    newer: bool = False,
    expired: bool = False,
) -> str:
    gone = "'2026-01-02 00:00:00'" if tombstoned else "NULL"
    created = "2026-01-03" if newer else "2026-01-01"
    expiry = "'2026-01-04 00:00:00'" if expired else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, tombstoned_at, label_set_id, sensitivity, expires_at, created_at, updated_at) VALUES "
        f"('o', '{namespace}', 'a', '{user}', 's', '{key}', '{mid}', '{value}', {version}, {gone}, {label}, "
        f"'{sensitivity}', {expiry}, '{created} 00:00:00', '{created} 00:00:00')"
    )


@pytest.fixture(scope="module")
def memory(tmp_path_factory: pytest.TempPathFactory) -> KeptCH:
    """Namespace `n` holds u1's k1 and k2 (k2 at its second version), u2's k3, u2's
    tombstoned k4 and an unnamed k6; namespace `other` holds a row with k2's identity."""
    db = KeptCH(tmp_path_factory.mktemp("live-revisions"), ddl("memory"))
    db.create(
        _memory(A1, "n", "u1", "k1"),
        _memory(A2, "n", "u1", "k2"),
        _memory(A2, "n", "u1", "k2", version=2),
        _memory(A3, "n", "u2", "k3"),
        _memory(A4, "n", "u2", "k4", tombstoned=True),
        _memory(A5, "other", "u1", "k2"),
        _memory(A6, "n", "u1", "k6"),
    )
    return db


# Both branches in one statement, a list that names no row bound empty.
_JOINED = """
    SELECT toString(memory_id) AS id, version
    FROM loom.memory FINAL
    WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL
      AND (memory_id IN {ids:Array(UUID)}
           OR (agent, user_id, session_id, memory_key)
              IN {identities:Array(Tuple(String, String, String, String))})
"""

_K2: RowKey = ("a", "u1", "s", "k2")
_K3: RowKey = ("a", "u2", "s", "k3")
_K4: RowKey = ("a", "u2", "s", "k4")
_ABSENT: RowKey = ("a", "u1", "s", "absent")


def _revisions(rows: list[dict[str, Any]], id_column: str) -> list[tuple[str, int]]:
    return sorted((str(r[id_column]), int(r["version"])) for r in rows)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    ("ids", "identities", "whole", "own_u1"),
    [
        # by id: the live row of this namespace, not the tombstoned one or another's
        ([A1, A3, A4, A5], [], [(A1, 1), (A3, 1)], [(A1, 1)]),
        # by identity: the head version, and nothing for a key that holds no row
        ([], [_K2, _K3, _K4, _ABSENT], [(A2, 2), (A3, 1)], [(A2, 2)]),
        # by both: a row named by its id and by its identity is one row
        ([A1, A3, A4, A5], [_K2, _K3, _K4], [(A1, 1), (A2, 2), (A3, 1)], [(A1, 1), (A2, 2)]),
    ],
)
async def test_each_shape_returns_the_rows_of_the_joined_form(
    memory: KeptCH,
    ids: list[str],
    identities: list[RowKey],
    whole: list[tuple[str, int]],
    own_u1: list[tuple[str, int]],
) -> None:
    """A shape that drops or adds a row against the joined statement fails here, over
    the whole namespace and inside one user's read scope."""
    for scope, expected in ((WHOLE_NAMESPACE, whole), (OWN_U1, own_u1)):
        params: dict[str, Any] = {"org": "o", "ns": "n", "ids": ids, "identities": identities}
        joined = await memory.query_all(_JOINED + scope_and(scope, params), params)
        rows = await live_revisions(
            "o",
            "n",
            scope=scope,
            memory_ids=ids,
            identities=identities,
            hash_max_bytes=0,
            ch=memory,  # type: ignore[arg-type]
        )
        assert _revisions(rows, "memory_id") == _revisions(joined, "id") == expected


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("postgres", [True, False])
@pytest.mark.parametrize("by_id", [True, False])
async def test_a_key_with_two_live_copies_cites_the_served_one(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    by_id: bool,
) -> None:
    """An interruption before supersession can leave two heads for one key."""
    from server.core import label_scope, pg, request_work
    from server.memory.store import pg_memory

    db = KeptCH(tmp_path_factory.mktemp("two-live-copies"), ddl("memory"))
    db.create(
        _memory(A1, "n", "u1", "k1", version=1),
        _memory(A2, "n", "u1", "k2", version=4),
        _memory(A1, "n~derived", "u1", "k1", version=3, label=7, value="shared"),
        _memory(A2, "n~derived", "u1", "k2", version=2, label=7, value="old"),
    )
    keys: list[RowKey] = [("a", "u1", "s", "k1"), _K2]
    scope = label_scope.LabelScope(targets=("n",), shadows={"n~derived": (7,)})

    async def labels(org: str, targets: list[str]) -> label_scope.LabelScope:
        assert (org, targets) == ("o", ["n"])
        return scope

    async def heads(org: str, ids: list[RowKey], **kw: Any) -> dict[RowKey, Any]:
        assert kw == {
            "label": scope,
            "scope": OWN_U1,
            "include_tombstoned": False,
            "include_expired": True,
        }
        return {
            keys[0]: {
                "org": org,
                "namespace": "n~derived",
                "memory_key": "k1",
                "memory_id": A1,
                "version": 3,
                "value": "shared",
                "label_set_id": 7,
            },
            keys[1]: {"namespace": "n", "memory_id": A2, "version": 4, "value": "v"},
        }

    monkeypatch.setattr(label_scope, "scope", labels)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg_memory, "served_key_heads", heads)
    with request_work.bind(request_work.RequestWork()):
        rows = await live_revisions(
            "o",
            "n",
            scope=OWN_U1,
            memory_ids=[A1, A2] if by_id else [],
            identities=[] if by_id else keys,
            hash_max_bytes=100,
            ch=db,  # type: ignore[arg-type]
            noted=True,
        )
        labels_read = request_work.row_labels()
        assert labels_read and labels_read[("o", "n", "k1")][0]["label_set_id"] == 7
        assert ("o", "n", "k2") not in labels_read
    assert all(
        {"namespace", "label_set_id", "input_namespaces", "reach_removed"}.isdisjoint(row)
        for row in rows
    )
    assert _revisions(rows, "memory_id") == [(A1, 3), (A2, 4)]
    assert {str(r["memory_id"]): r["content_sha256"] for r in rows} == {
        A1: served_content_sha256("shared"),
        A2: served_content_sha256("v"),
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_an_id_must_belong_to_the_served_copy(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two copies at one version can carry different ids and sensitivity."""
    from server.core import label_scope, pg

    db = KeptCH(tmp_path_factory.mktemp("copies-by-id"), ddl("memory"))
    db.create(
        _memory(A1, "n", "u1", "k1", version=3),
        _memory(
            A2,
            "n~derived",
            "u1",
            "k1",
            version=3,
            label=7,
            newer=True,
            value="withheld",
            sensitivity="high",
        ),
        _memory(A3, "n", "u1", "k2"),
        _memory(A4, "n~derived", "u1", "k2", version=5, label=7, expired=True),
        _memory(A5, "n", "u1", "expired", expired=True),
        _memory(A6, "n", "u2", "k1", version=4),
    )

    async def labels(org: str, targets: list[str]) -> label_scope.LabelScope:
        assert (org, targets) == ("o", ["n"])
        return label_scope.LabelScope(targets=("n",), shadows={"n~derived": (7,)})

    monkeypatch.setattr(label_scope, "scope", labels)
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def cite(ids: list[str], *keys: RowKey, **kw: Any) -> list[dict[str, Any]]:
        return await live_revisions(
            "o",
            "n",
            scope=OWN_U1,
            memory_ids=ids,
            identities=keys,
            hash_max_bytes=100,
            ch=db,
            **kw,  # type: ignore[arg-type]
        )

    assert await cite([A1]) == []
    assert await cite([A6]) == []
    assert _revisions(await cite([A1], _K2), "memory_id") == [(A4, 5)]
    for served in (await cite([A2]), await cite([A1], ("a", "u1", "s", "k1"))):
        assert _revisions(served, "memory_id") == [(A2, 3)]
        assert served[0]["content_sha256"] == "" and served[0]["hash_withheld"] == "high"
    assert _revisions(await cite([A5]), "memory_id") == [(A5, 1)]
    current = await cite([A5], _K2, include_expired=False)
    assert _revisions(current, "memory_id") == [(A3, 1)]
    assert current[0]["content_sha256"] == served_content_sha256("v")


async def test_a_new_id_between_the_two_reads_cannot_supply_the_hash() -> None:
    """A different id can occupy the key without a higher version."""
    row = dict(namespace="n", agent="a", user_id="u1", session_id="s", memory_key="k2", version=3)

    def copies(sql: str, params: Any) -> list[dict[str, Any]]:
        if "max" in params:
            return [dict(row, id=A2, redacted=False, value="different")]
        return [dict(row, id=A1, sensitivity="low", value_len=1, redacted=False)]

    ch = RecordingCH().on("FROM loom.memory FINAL", copies)
    [cited] = await live_revisions(
        "o",
        "n",
        scope=OWN_U1,
        memory_ids=[A1],
        identities=[],
        hash_max_bytes=100,
        ch=ch,  # type: ignore[arg-type]
    )
    assert cited["memory_id"] == A1 and cited["content_sha256"] == ""


def _shared(
    mid: str, key: str, value: str, *, sensitivity: str = "", status: str = "active"
) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, sensitivity, status, created_at, updated_at) VALUES "
        f"('o', 'n', 'a', '-', '-', '{key}', '{mid}', '{value}', 1, '{sensitivity}', "
        f"'{status}', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_each_row_carries_its_status_and_the_rule_that_withheld_its_hash(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """A high-sensitivity row and a row over the bound come back with no hash and the
    rule that left it out; a row inside the bound is hashed as memory.get serves it; and
    each row carries its stored status, so a caller can tell a superseded row apart."""
    db = KeptCH(tmp_path_factory.mktemp("live-revisions-hash"), ddl("memory"))
    db.create(
        _shared(A1, "secret", "Short secret.", sensitivity="high"),
        _shared(A2, "long", "A value of more than sixteen bytes."),
        _shared(A3, "plain", "Plain text."),
        _shared(A4, "old", "Old text.", status="superseded"),
    )
    rows = await live_revisions(
        "o",
        "n",
        scope=WHOLE_NAMESPACE,
        memory_ids=[],
        identities=[("a", "-", "-", key) for key in ("secret", "long", "plain", "old")],
        hash_max_bytes=16,
        ch=db,  # type: ignore[arg-type]
    )
    read = {r["memory_key"]: (r["hash_withheld"], r["status"], r["content_sha256"]) for r in rows}
    assert read == {
        "secret": ("high", "active", ""),
        "long": ("size", "active", ""),
        "plain": ("", "active", served_content_sha256("Plain text.")),
        "old": ("", "superseded", served_content_sha256("Old text.")),
    }
    assert all({"sensitivity", "value_len", "redacted"}.isdisjoint(r) for r in rows)
