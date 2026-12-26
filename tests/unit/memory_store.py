"""An in-process loom.memory for handler tests that need the table to keep state.

`MemoryStore` models the storage contract the write paths rely on:
ReplacingMergeTree(version) over the sort key
(org, namespace, agent, user_id, session_id, memory_key), where FINAL serves
the highest version, plus the memory_versions mirror, which records every
inserted row. `wire_memory_store` installs it behind the repository reads and
the ClickHouse client that memory.set, memory.update, memory.pin and
memory.delete use. Every collaborator a test does not name is a fake that
records its calls. A query the store does not model answers empty, the way a
table with no matching rows would.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from typing import Any

import pytest

from server.core import label_scope
from server.core.datetimes import to_naive_utc
from server.core.naming import is_shadow, named, shadow_of, target_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory import store as mr
from server.memory.domain.temporal_sql import SERVED_STATUSES
from tests.unit.schema_ddl import ddl

SortKey = tuple[str, str, str, str, str, str]


@cache
def _ddl_defaults() -> dict[str, str]:
    """Column -> DEFAULT expression of loom.memory ('NULL' for a bare Nullable)."""
    out: dict[str, str] = {}
    for line in ddl("memory").splitlines():
        m = re.match(r"\s+`([a-z_0-9]+)`\s+(.+?),?$", line)
        if not m or " MATERIALIZED " in f" {m.group(2)} ":
            continue
        d = re.search(r" DEFAULT (.+)$", m.group(2))
        if d:
            out[m.group(1)] = d.group(1)
        elif m.group(2).startswith("Nullable"):
            out[m.group(1)] = "NULL"
    return out


def _default_value(expr: str) -> Any:
    if expr == "now()":
        return datetime.now(UTC).replace(tzinfo=None)
    if expr == "generateUUIDv4()":
        return str(uuid.uuid4())
    if expr == "NULL":
        return None
    if expr == "[]":
        return []
    if expr.startswith("'"):
        return expr.strip("'")
    return float(expr) if "." in expr else int(expr)


def _in_scope(row: dict[str, Any], scope: ReadFilters) -> bool:
    """`scope_where`: a narrowed read keeps its user's rows, and its session's."""
    return (not scope.narrowed or row["user_id"] == scope.user_id) and (
        scope.scope != "own_session" or row["session_id"] == scope.session_id
    )


def _wildcard_order(row: dict[str, Any]) -> tuple[bool, int]:
    """`reads.WILDCARD_KEY_ORDER` as a `max` key: a live served row first, then the newest."""
    served = row.get("tombstoned_at") is None and (row["status"] or "active") in SERVED_STATUSES
    return served, int(row["version"])


def sort_key(row: dict[str, Any]) -> SortKey:
    return (
        row["org"],
        row["namespace"],
        row["agent"],
        row["user_id"],
        row["session_id"],
        row["memory_key"],
    )


@dataclass
class MemoryStore:
    """Rows as ClickHouse holds them, before and after FINAL."""

    versions: list[dict[str, Any]] = field(default_factory=list)
    blacklist: list[dict[str, Any]] = field(default_factory=list)
    blacklist_versions: list[int] = field(default_factory=list)
    embeddings: list[dict[str, Any]] = field(default_factory=list)
    other_inserts: list[tuple[str, list[dict[str, Any]]]] = field(default_factory=list)
    # (memory_key, columns the insert left to their DDL default, the key had a live head)
    partial_inserts: list[tuple[str, tuple[str, ...], bool]] = field(default_factory=list)

    def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        name = table.removeprefix("loom.")
        if name == "memory":
            for row in rows:
                self._insert_memory_row(dict(row))
        elif name == "blacklist":
            self.blacklist.extend(dict(r) for r in rows)
        elif name == "blacklist_version":
            self.blacklist_versions.extend(int(r["version"]) for r in rows)
        elif name == "memory_embeddings":
            self.embeddings.extend(dict(r) for r in rows)
        else:
            self.other_inserts.append((name, [dict(r) for r in rows]))

    def _insert_memory_row(self, row: dict[str, Any]) -> None:
        """ClickHouse fills an omitted column with its DDL default; an unknown
        column is an insert error."""
        defaults = _ddl_defaults()
        unknown = sorted(set(row) - set(defaults) - set(mr.MEMORY_PERSISTED_COLS))
        assert not unknown, f"loom.memory has no columns {unknown}"
        missing = tuple(sorted(c for c in mr.MEMORY_PERSISTED_COLS if c not in row))
        if missing:
            head = self.final().get(sort_key(row))
            live = head is not None and head["tombstoned_at"] is None
            self.partial_inserts.append((row["memory_key"], missing, live))
            for c in missing:
                row[c] = _default_value(defaults[c])
        self.versions.append(row)

    def final(self) -> dict[SortKey, dict[str, Any]]:
        """The collapsed table: the highest version per sort key; on a tie the
        later insert wins, as a merge keeps the last-inserted duplicate."""
        heads: dict[SortKey, dict[str, Any]] = {}
        for row in self.versions:
            k = sort_key(row)
            if k not in heads or int(row["version"]) >= int(heads[k]["version"]):
                heads[k] = row
        return heads

    def head(self, *, memory_key: str, **ident: str) -> dict[str, Any] | None:
        """The FINAL row of one key, narrowed by whichever identity fields are given."""
        rows = [
            r
            for r in self.final().values()
            if r["memory_key"] == memory_key and all(r[f] == v for f, v in ident.items())
        ]
        assert len(rows) <= 1, f"{memory_key!r} is live under {len(rows)} identities"
        return rows[0] if rows else None

    def history(self, memory_id: str) -> list[dict[str, Any]]:
        """memory_versions for one memory, oldest first."""
        return sorted(
            (r for r in self.versions if str(r["memory_id"]) == memory_id),
            key=lambda r: int(r["version"]),
        )

    def status_before(self, p: dict[str, Any]) -> dict[str, Any] | None:
        """`history.status_before`'s read of memory_versions: the newest version of the
        key and memory id below `version` whose status is not one of those skipped."""
        key = (p["org"], p["ns"], p["a"], p["u"], p["s"], p["k"])
        rows = [
            r
            for r in self.history(str(p["id"]))
            if sort_key(r) == key
            and int(r["version"]) < int(p["version"])
            and r["status"] not in p["skipping"]
        ]
        return {"version": rows[-1]["version"], "was": rows[-1]["status"]} if rows else None

    def _hydrate(self, row: dict[str, Any]) -> mr.MemoryRow:
        return mr._hydrate({**row, "value_text": row["value"]})

    async def get_by_key(
        self,
        identity: mr.Identity,
        memory_key: str,
        *,
        scope: ReadFilters,
        include_tombstoned: bool = False,
        **_: Any,
    ) -> mr.MemoryRow | None:
        rows = [
            r
            for r in self.final().values()
            if r["org"] == identity.org
            and r["namespace"] == identity.namespace
            and r["memory_key"] == memory_key
            and (
                # The `*` agent keeps a named user and session; '-' and '*' open the axis.
                all(
                    named(v, wildcard=True) in (None, r[f])
                    for f, v in (("user_id", identity.user_id), ("session_id", identity.session_id))
                )
                if identity.agent == "*"
                else (r["agent"], r["user_id"], r["session_id"])
                == (identity.agent, identity.user_id, identity.session_id)
            )
            and _in_scope(r, scope)
            and (include_tombstoned or r["tombstoned_at"] is None)
        ]
        if not rows:
            return None
        return self._hydrate(max(rows, key=_wildcard_order))

    async def get_by_key_for_write(
        self,
        identity: mr.Identity,
        memory_key: str,
        *,
        scope: ReadFilters = WHOLE_NAMESPACE,
        **kw: Any,
    ) -> mr.MemoryRow | None:
        return await self.get_by_key(identity, memory_key, scope=scope, **kw)

    async def live_heads_of_key(
        self,
        identity: mr.Identity,
        memory_key: str,
        *,
        scope: ReadFilters,
        include_tombstoned: bool = False,
        **_: Any,
    ) -> list[mr.MemoryRow]:
        """The key's live head under its target and under the target's derived shadow; with
        `include_tombstoned`, the deleted one of a name that holds no live one."""
        target = target_of(identity.namespace)
        heads = []
        for name in (target, shadow_of(target)):
            named_as = identity.model_copy(update={"namespace": name})
            head = await self.get_by_key(named_as, memory_key, scope=scope)
            if head is None and include_tombstoned:
                head = await self.get_by_key(
                    named_as, memory_key, scope=scope, include_tombstoned=True
                )
            if head is not None:
                heads.append(head)
        return heads

    async def get_many_by_keys(
        self,
        identity: mr.Identity,
        memory_keys: list[str],
        *,
        scope: ReadFilters,
        ch: Any = None,
        strong: bool = False,
        exclude_high_sensitivity: bool = False,
        max_value_chars: int | None = None,
    ) -> list[mr.MemoryRow]:
        """The live row of each key the ClickHouse read picks (`_wildcard_order`). `*` opens an
        axis; under the `*` agent so does a user or session left at '-'.
        `exclude_high_sensitivity` leaves 'high' rows out, a read that is not `strong`
        leaves out a 'high' row past its retention window, and a body total past
        `max_value_chars` raises TimeoutError."""
        wild = identity.agent == "*"
        now = datetime.now(UTC).replace(tzinfo=None)

        def held(field: str, value: str) -> Callable[[dict[str, Any]], bool]:
            return lambda r: value == "*" or (wild and value == "-") or r[field] == value

        def kept(r: dict[str, Any]) -> bool:
            high = r["sensitivity"] == "high"
            lapsed = high and r["expires_at"] is not None and to_naive_utc(r["expires_at"]) <= now
            return not (exclude_high_sensitivity and high) and (strong or not lapsed)

        match = [held("agent", identity.agent), held("user_id", identity.user_id)]
        match.append(held("session_id", identity.session_id))
        heads = []
        for key in dict.fromkeys(memory_keys):
            rows = [
                r
                for r in self.final().values()
                if (r["org"], r["namespace"], r["memory_key"])
                == (identity.org, identity.namespace, key)
                and r["tombstoned_at"] is None
                and all(m(r) for m in match)
                and _in_scope(r, scope)
                and kept(r)
            ]
            if rows:
                heads.append(max(rows, key=_wildcard_order))
        if max_value_chars is not None and sum(len(r["value"]) for r in heads) > max_value_chars:
            raise TimeoutError
        return [self._hydrate(r) for r in heads]

    async def get_by_id(
        self, memory_id: str, *, org: str, namespace: str, own_actor: str = "", **_: Any
    ) -> mr.MemoryRow | None:
        """The id's row under `namespace`, or under its derived shadow when the request's
        label scope admits it (`label_scope.key_sql`)."""
        names = {namespace} if is_shadow(namespace) else {namespace, shadow_of(namespace)}
        scope = await label_scope.scope(org, [namespace])
        for r in self.final().values():
            if (
                str(r["memory_id"]) == str(memory_id)
                and r["org"] == org
                and r["namespace"] in names
                and label_scope.admits(r, scope, own_actor=own_actor, table="loom.memory")
            ):
                return self._hydrate(r) if r["tombstoned_at"] is None else None
        return None

    async def namespaces_of_id(self, org: str, memory_id: str, **_: Any) -> list[str]:
        return sorted(
            {
                str(r["namespace"])
                for r in self.final().values()
                if str(r["memory_id"]) == str(memory_id)
                and r["org"] == org
                and r["tombstoned_at"] is None
            }
        )

    async def live_rows_for_key(self, input: Any, _ch: Any) -> list[dict[str, Any]]:
        """memory.update's namespace-wide key resolution."""
        rows = [
            r
            for r in self.final().values()
            if r["org"] == input.org
            and r["namespace"] == input.namespace
            and r["memory_key"] == input.memory_key
            and r["tombstoned_at"] is None
            and r["status"] in ("active", "duplicate", "conflicted")
            and getattr(input, "agent", None) in (None, "", "-", "*", r["agent"])
            and all(
                getattr(input, f, None) in (None, "", "-", r[f]) for f in ("user_id", "session_id")
            )
        ]
        return sorted(rows, key=lambda r: -int(r["version"]))


class StoreClient:
    """The ClickHouse client the handlers get: inserts land in the store. It
    answers the blacklist cache's reads (every org's patterns or some orgs', the version
    watermark) and the status-before read of the version history; any other read returns
    no rows."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self.queries: list[str] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.store.insert(table, rows)

    async def query_one(self, sql: str, params: Any = None, **__: Any) -> dict[str, Any] | None:
        self.queries.append(sql)
        if "FROM loom.blacklist_version" in sql:
            v = self.store.blacklist_versions
            return {"n": len(v), "s": sum(v)}
        if "status AS was FROM loom.memory_versions" in sql:
            return self.store.status_before(params)
        return None

    async def query_all(self, sql: str, params: Any = None, **__: Any) -> list[dict[str, Any]]:
        self.queries.append(sql)
        if "FROM loom.memory FINAL" in sql and "keys" in (params or {}):
            keys = {tuple(k) for k in params["keys"]}
            return [r for k, r in self.store.final().items() if k in keys]
        if "FROM loom.blacklist FINAL" in sql:
            orgs = (params or {}).get("orgs")  # a read of some orgs' patterns
            return [
                r
                for r in self.store.blacklist
                if r["tombstoned_at"] is None and (orgs is None or r["org"] in orgs)
            ]
        return []

    async def execute(self, sql: str, *_: Any, **__: Any) -> None:
        self.queries.append(sql)


class FixedEmbedder:
    """One vector for every text: the conflict check is faked, so similarity
    never decides anything here."""

    model_name = "fake-fixed"
    dim = 4

    async def embed(self, _text: str) -> list[float]:
        return [0.5, 0.5, 0.5, 0.5]

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [[0.5, 0.5, 0.5, 0.5] for _ in texts]


@dataclass
class Recorded:
    """Side calls that leave loom.memory, in call order."""

    audit: list[dict[str, Any]] = field(default_factory=list)
    conflict_checks: list[dict[str, Any]] = field(default_factory=list)


def wire_memory_store(monkeypatch: pytest.MonkeyPatch, store: MemoryStore) -> Recorded:
    """Route the memory write paths through `store`; returns the side-call log.

    The conflict check answers `clear` (a lifecycle test is about versions and
    status, not similarity), and the entity projection, same-key supersession,
    usage events and audit rows become no-ops or recorders. The fleet runs this build:
    a write stores the evidence class it states and a pin or an attestation records who
    made it, with no heartbeat read.
    """
    from server.memory.app import conflicts as cf
    from server.memory.app import handlers as mem
    from server.memory.app import restore as _restore_mod
    from server.memory.app import set_commit as set_commit
    from server.memory.app import stack as _stack_mod
    from server.memory.app import update as update_mod
    from server.memory.domain.conflicts import ConflictResult

    client = StoreClient(store)
    recorded = Recorded()
    for target in (
        "server.core.ch.get_client",
        "server.memory.app.handlers.get_client",
        "server.memory.app.write.get_client",
        "server.memory.app.update.get_client",
        "server.memory.app.move.get_client",
        "server.core.repo_base._default_client",
        "server.memory.app.blacklist_guard.get_client",
        "server.memory.app.conflicts.get_client",
        "server.memory.app.verify.get_client",
    ):
        monkeypatch.setattr(target, lambda: client, raising=False)
    for target in (
        "server.memory.app.handlers.get_embedder",
        "server.memory.app.write.get_embedder",
        "server.memory.app.update.get_embedder",
    ):
        monkeypatch.setattr(target, lambda: FixedEmbedder(), raising=False)
    monkeypatch.setattr(mr, "get_by_key", store.get_by_key)
    monkeypatch.setattr(mr, "get_by_key_for_write", store.get_by_key_for_write)
    monkeypatch.setattr(mr, "live_heads_of_key", store.live_heads_of_key)
    monkeypatch.setattr(mr, "get_many_by_keys", store.get_many_by_keys)
    monkeypatch.setattr(mr, "get_by_id", store.get_by_id)
    monkeypatch.setattr(mr, "namespaces_of_id", store.namespaces_of_id)
    monkeypatch.setattr(update_mod, "live_rows_for_key", store.live_rows_for_key)

    async def _check(**kw: Any) -> ConflictResult:
        recorded.conflict_checks.append(kw)
        return ConflictResult(verdict="clear", peers=[])

    async def _none(*_: Any, **__: Any) -> None:
        return None

    async def _zero(*_: Any, **__: Any) -> int:
        return 0

    async def _at_this_build(migration: int) -> bool:
        return True

    async def _audit(event_type: str, **kw: Any) -> str:
        recorded.audit.append({"event_type": event_type, **kw})
        return "hash"

    monkeypatch.setattr(cf, "check_on_commit", _check)
    monkeypatch.setattr(cf, "mark_peers_conflicted", _none)
    monkeypatch.setattr("server.memory.app.provenance.fleet_at_cached", _at_this_build)
    monkeypatch.setattr("server.observability.audit.emit", _audit)
    monkeypatch.setattr("server.observability.audit.emit_strict", _audit)
    monkeypatch.setattr(mr, "record_usage_event", _none)
    monkeypatch.setattr("server.memory.app.key_supersession.supersede_same_key_rows", _zero)
    monkeypatch.setattr(set_commit, "_project_set_entities_fail_open", _none)
    monkeypatch.setattr(mem, "get_client", lambda: client)
    monkeypatch.setattr(_stack_mod, "get_client", lambda: client)
    monkeypatch.setattr(_restore_mod, "get_client", lambda: client)
    # The blacklist cache is process state: start it dirty and put it back after.
    import server.memory.app.blacklist_guard as bl

    for name, value in (("_cache", {}), ("_dirty", True), ("_cached_version", (-1, -1))):
        monkeypatch.setattr(bl, name, value)
    monkeypatch.setattr(bl, "_pending_hits", {})
    return recorded


def heads_from(
    get_by_id: Callable[..., Awaitable[Any]],
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """`heads_by_ids` answered by a per-id `get_by_id` fake: each id read alone over the
    whole namespace, the ones found keyed by the id given. Ids are not parsed, so a test
    of a caller may name rows `m1`; `test_heads_by_ids.py` pins that the real read
    skips a string that is not a UUID."""

    async def heads_by_ids(
        org: str,
        namespace: str,
        memory_ids: Sequence[str],
        *,
        ch: Any = None,
        strong: bool = False,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for mid in memory_ids:
            row = await get_by_id(
                mid, org=org, namespace=namespace, ch=ch, scope=WHOLE_NAMESPACE, strong=strong
            )
            if row is not None:
                out[mid] = row
        return out

    return heads_by_ids


def pair_read_from(
    monkeypatch: pytest.MonkeyPatch, get_by_key: Callable[..., Awaitable[Any]]
) -> None:
    """The keyed writes' pair read (`live_heads_of_key`) answered by a `get_by_key` fake:
    the key's live head under the one name the fake holds, read as a write reads it, a
    deleted one too with `include_tombstoned`."""

    async def live_heads_of_key(
        identity: mr.Identity,
        memory_key: str,
        *,
        scope: ReadFilters,
        include_tombstoned: bool = False,
        **_: Any,
    ) -> list[Any]:
        # Asked for only when wanted: a fake of the live read need not take the flag.
        deleted = {"include_tombstoned": True} if include_tombstoned else {}
        head = await get_by_key(
            identity, memory_key, scope=scope, fresh=True, strong=True, **deleted
        )
        if head is None or (getattr(head, "tombstoned_at", None) and not include_tombstoned):
            return []
        return [head]

    monkeypatch.setattr(mr, "live_heads_of_key", live_heads_of_key)


async def one_holder(*_: Any, **__: Any) -> list[str]:
    """`namespaces_of_id` for a test whose stubbed `get_by_id` answers from one namespace."""
    return ["ns"]


def stub_status_before(monkeypatch: pytest.MonkeyPatch, status: str = "") -> list[mr.MemoryRow]:
    """Replaces the status-before read an Undo makes: each row it asks about is recorded and
    answered `status`."""
    asked: list[mr.MemoryRow] = []

    async def before(row: mr.MemoryRow, *, skipping: tuple[str, ...], ch: Any = None) -> str:
        asked.append(row)
        return status

    monkeypatch.setattr(mr, "status_before", before)
    return asked


def seed_summary_sources(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
    """Give model-policy fixtures real, complete extractive digests and source heads."""
    heads = {}
    for row in rows:
        key = (row.get("derived_from") or [f"source:{row['session_id']}"])[0]
        for column in ("agent", "user_id", "session_id"):
            row.setdefault(column, "-")
        text = row["summary_text"]
        row.update(derived_from=[key], key_facts=[text])
        source = mr.MemoryRow(
            memory_id=str(uuid.uuid4()),
            org=row["org"],
            namespace=row["namespace"],
            agent=row["agent"],
            user_id=row["user_id"],
            session_id=row["session_id"],
            memory_key=key,
            memory_type="semantic",
            value=text,
            confidence=1,
            version=1,
            pinned=False,
            created_at=datetime.now(UTC),
            expires_at=None,
        )
        heads[mr.identity_key(source)] = source

    async def read(keys: Any, **kwargs: Any) -> dict[Any, Any]:
        assert kwargs["sequential"]
        return {key: heads[key] for key in keys if key in heads}

    monkeypatch.setattr("server.memory.store.summary_sources.memory_rows_by_identity_keys", read)
