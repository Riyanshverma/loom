"""`loom.speaker_erasure_items` and its Postgres copy, docs/architecture/speaker-erasure.md.

Two kinds of list share the table. A speaker saga's write-ahead lists (the documents with
the revision it read, held documents, decision keys, kept titles, the preview record it
copied) sit under the erasure id, one row per item, written before the write each guards
and read page by page as the union of both stores. A preview record (`write_preview`) sits
under the preview id in ClickHouse alone, until its TTL: it has no ledger row, which every
Postgres row references. Addresses, revisions, hashes and keys only.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal

from server.core import pg
from server.core.ch import decision_reads, sequential_reads
from server.core.ch_params import one_of
from server.core.datetimes import naive_utc_now
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.erasure.domain.scopes import IdentifiedHashes
from server.memory.domain.decision_verdicts import Kept
from server.memory.domain.lineage import MemoryKey

TABLE = "loom.speaker_erasure_items"
# A saga's lists: documents rewritten, deleted ones removed, held ones, decision keys, kept
# titles, documents whose head no longer held the person (`erased`: every version below it
# purged, a deleted head removed for good; `already_removed`: no copy held their words),
# and the keys of the decisions quoting the person outside the erasure's reach, which stay
# and the receipt counts (`decision_outside`).
OUTSIDE = "decision_outside"
KINDS = (
    "document",
    "deleted",
    "held",
    "decision",
    "title_kept",
    "erased",
    "already_removed",
    OUTSIDE,
)
# The preview record: one marker row per namespace the preview answered, one row per
# document it listed, one with the keyed hashes of the person's words in each listed
# document that holds any, one per derived row it found (listed, past its cap or outside
# the requester's reach), and one with the hashes of the upstream ids it matched there. A
# saga copies them under its own erasure id, the marker last. Beside them, one row per
# upstream id the preview found by the person's stored identity, in each namespace whose
# block matched it: its person hash, `slack_id` for a chat member id and `uid` for another,
# which a confirmation adds to the stored scope and no saga copies.
PREVIEW_NAMESPACE = "preview_namespace"
PREVIEW_DOC = "preview_doc"
PREVIEW_RUNS = "preview_runs"
PREVIEW_DERIVED = "preview_derived"
PREVIEW_IDS = "preview_ids"
PREVIEW_IDENTIFIED = "preview_identified"
# The record's rows a saga copies before the namespace's marker.
PREVIEW_ROWS = (PREVIEW_DOC, PREVIEW_RUNS, PREVIEW_DERIVED, PREVIEW_IDS)
# The `state` of a `preview_doc` row filed under a mirror: one of the person's copies
# behind a mirror line the preview matched, with, beside it, its `preview_runs` row of the
# keyed runs of their words there. No marker covers the mirror and no answer, hash or
# export reads them: the confirmation's gate reads the state, and a saga copies the run
# rows of the mirrors its request includes, which its judgement of a row built from a
# copy reads.
MIRROR_STATE = "mirror"
# Beside the namespaces: one row (namespace and key '') with the person's hashes, the
# namespaces the preview answered and each one's part of its hash, which a later call
# adding rows reads; and one row per row the requester added from the identifier search,
# under the row's own namespace, keyed by its address or memory id. A saga copies them
# before the first namespace's marker.
PREVIEW_PERSON = "preview_person"
PREVIEW_ADDED = "preview_added"
# Beside the namespaces: one row (namespace and key '') whose `keys` are the sorted person
# keys of the records the person's upstream ids name, [] when none does, written by every
# preview: a record without it was written by an earlier build, and no confirmation takes
# it. A confirmation stores the keys in its scope, since only the preview holds the ids
# in clear, and no saga copies the row.
PREVIEW_PERSON_KEYS = "preview_person_keys"
# A person saga's decision items, each recorded before the writes it guards.
# `decision_found`: each decision found through its sources or its stored people fields.
# `decision_quote` (key: the decision key, a tab, a record or proposal id): a version or
# pending proposal that quotes the person through an item the erasure removes, as a page
# read it or by the runs recorded of the item, so the decision is judged on all at once.
# `decision_kept`: each kept decision the erasure changes, its value the earlier versions
# it scrubs (record id -> the memory versions holding its text), the proposals it deletes
# and whether its people fields lose the person's keys; a later judgement adds to it and
# never drops an entry.
DECISION_FOUND = "decision_found"
DECISION_QUOTE = "decision_quote"
DECISION_KEPT = "decision_kept"
# not a setting: rows one insert or one page read carries
WRITE_PAGE = 1000
# not a setting: value bytes one insert of the record carries (a document's run hashes
# can reach a few hundred KB)
WRITE_BYTES = 8 << 20
# not a setting: run-hash rows one read of the record carries, about WRITE_BYTES
RUNS_PAGE = 20
# The table's TTL (migration 261) ends a record this long after the preview. A
# confirmation leaves its saga a day of it to copy the record. Merges remove an ended
# record part by part, so a saga copies a namespace's record only while an hour of the
# TTL is left, when no row of it is gone.
PREVIEW_KEPT = timedelta(days=90)
PREVIEW_CONFIRMABLE = PREVIEW_KEPT - timedelta(days=1)
PREVIEW_COPYABLE = PREVIEW_KEPT - timedelta(hours=1)
# (kind, namespace, key, value)
Item = tuple[str, str, str, str]
# A page's position: the (namespace, key) of the last item read; None for the first page.
After = tuple[str, str] | None


def key_text(key: MemoryKey) -> str:
    """A decision key as an item and a wait row store it: the JSON list of its parts."""
    return json.dumps(list(key))


def key_of(text: str) -> MemoryKey:
    k = json.loads(text)
    return (str(k[0]), str(k[1]), str(k[2]), str(k[3]), str(k[4]))


def decision_item(key: MemoryKey) -> Item:
    return ("decision", key[0], key_text(key), "")


def outside_item(key: MemoryKey) -> Item:
    return (OUTSIDE, key[0], key_text(key), "")


def found_item(key: MemoryKey) -> Item:
    return (DECISION_FOUND, key[0], key_text(key), "")


def found_items(key: MemoryKey, quoted: Collection[str]) -> list[Item]:
    """A found decision's item, and one for each version or proposal of it that quotes the
    person."""
    return [
        found_item(key),
        *((DECISION_QUOTE, key[0], quote_key(key, i), "") for i in sorted(quoted)),
    ]


def quote_key(key: MemoryKey, version_id: str) -> str:
    return f"{key_text(key)}\t{version_id}"


def kept_value(kept: Kept) -> str:
    """A kept decision's `decision_kept` item value."""
    return dumps(
        {
            "scrub": {r: sorted(set(v)) for r, v in kept.scrub.items()},
            "proposals": sorted(set(kept.proposals)),
            "clear": kept.clear,
        }
    )


def kept_of(key: MemoryKey, value: str | None) -> Kept:
    """A kept decision's recorded changes, from its `decision_kept` item value (None:
    none recorded)."""
    v = json.loads(value or "{}")
    return Kept(
        key,
        {str(r): tuple(int(n) for n in ns) for r, ns in (v.get("scrub") or {}).items()},
        tuple(str(p) for p in v.get("proposals") or ()),
        bool(v.get("clear")),
    )


def dumps(value: Mapping[str, Any]) -> str:
    """An item's value as every writer stores it: sorted keys, compact."""
    return json.dumps(dict(value), sort_keys=True, separators=(",", ":"))


def loads(value: str | None) -> dict[str, Any]:
    """An item's value as `dumps` stored it; {} for none, one unreadable, or one that is
    no object."""
    try:
        v = json.loads(value or "{}")
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def _rev(value: str) -> int:
    try:
        return int(json.loads(value or "{}").get("rev") or 0)
    except (ValueError, AttributeError):
        return 0


def _latest(rows: Iterable[Item]) -> dict[tuple[str, str, str], str]:
    """(kind, namespace, key) -> value; of two values of one item the larger `rev` wins."""
    values: dict[tuple[str, str, str], str] = {}
    for kind, ns, key, value in rows:
        old = values.get((kind, ns, key))
        if old is None or _rev(value) >= _rev(old):
            values[(kind, ns, key)] = value
    return values


_PG_INSERT = (
    "INSERT INTO loom.speaker_erasure_items (org, erasure_id, kind, namespace, key, value) "
    "SELECT $1, $2::uuid, k, n, key, v FROM unnest($3::text[], $4::text[], $5::text[], "
    "$6::text[]) AS t(k, n, key, v) "
    "ON CONFLICT (org, erasure_id, kind, namespace, key) DO UPDATE SET value = EXCLUDED.value"
)


async def _insert_pg(org: str, erasure_id: str, rows: Sequence[Item]) -> None:
    kinds, nss, keys, values = (list(col) for col in zip(*rows, strict=True))
    await pg.execute(_PG_INSERT, org, erasure_id, kinds, nss, keys, values)


async def _insert_ch(
    org: str, erasure_id: str, requested_at: datetime, rows: Sequence[Item], ch: _CHClient
) -> None:
    version = time.time_ns()
    await ch.insert(
        TABLE,
        [
            {
                "org": org,
                "erasure_id": uuid.UUID(erasure_id),
                "kind": kind,
                "namespace": ns,
                "key": key,
                "value": value,
                "requested_at": requested_at,
                "version": version,
            }
            for kind, ns, key, value in rows
        ],
        settings={"async_insert": 0},
    )


async def insert_items(
    org: str,
    erasure_id: str,
    requested_at: datetime,
    rows: Sequence[Item],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Postgres first under its authority, then ClickHouse; either failure raises before
    the write the items guard. Idempotent."""
    if not rows:
        return
    if pg.enabled():
        await _insert_pg(org, erasure_id, rows)
    await _insert_ch(org, erasure_id, requested_at, rows, ch or _default_client())


def _ch_where(namespace: str | None) -> str:
    where = "org = {org:String} AND erasure_id = {id:UUID} AND kind = {kind:String}"
    if namespace is not None:
        where += " AND namespace = {ns:String}"
    return where


async def _page_ch(
    org: str,
    erasure_id: str,
    kind: str,
    namespace: str | None,
    after: After,
    limit: int,
    ch: _CHClient,
    namespaces: Sequence[str] = (),
) -> list[Item]:
    where = _ch_where(namespace)
    if namespaces:
        where += " AND namespace IN {nss:Array(String)}"
    if after is not None:
        where += " AND (namespace, key) > ({an:String}, {ak:String})"
    an, ak = after or ("", "")
    with sequential_reads():
        found = await ch.query_all(
            f"SELECT namespace, key, value FROM {TABLE} FINAL WHERE {where}"
            " ORDER BY namespace, key LIMIT {limit:UInt32}",
            {
                "org": org,
                "id": erasure_id,
                "kind": kind,
                "ns": namespace or "",
                "nss": sorted(set(namespaces)),
                "an": an,
                "ak": ak,
                "limit": limit,
            },
        )
    return [(kind, str(r["namespace"]), str(r["key"]), str(r["value"])) for r in found]


async def _page_pg(
    org: str, erasure_id: str, kind: str, namespace: str | None, after: After, limit: int
) -> list[Item]:
    an, ak = after if after is not None else (None, None)
    found = await pg.fetch(
        "SELECT namespace, key, value FROM loom.speaker_erasure_items"
        " WHERE org = $1 AND erasure_id = $2::uuid AND kind = $3"
        " AND ($4::text IS NULL OR namespace = $4)"
        " AND ($5::text IS NULL OR (namespace, key) > ($5, $6::text))"
        " ORDER BY namespace, key LIMIT $7",
        org,
        erasure_id,
        kind,
        namespace,
        an,
        ak,
        limit,
    )
    return [(kind, str(r["namespace"]), str(r["key"]), str(r["value"])) for r in found]


def _merged(pages: Sequence[Sequence[Item]], limit: int) -> list[Item]:
    """Two stores' pages as one, in (namespace, key) order: every item up to the last one
    a full page read, so the next page misses none either store holds."""
    full = [(p[-1][1], p[-1][2]) for p in pages if len(p) >= limit]
    bound = min(full) if full else None
    values = _latest(r for p in pages for r in p)
    return sorted(
        (kind, ns, key, value)
        for (kind, ns, key), value in values.items()
        if bound is None or (ns, key) <= bound
    )


async def page(
    org: str,
    erasure_id: str,
    kind: str,
    namespace: str | None,
    after: After,
    limit: int,
    *,
    requested_at: datetime,
    ch: _CHClient | None = None,
) -> list[Item]:
    """One page of a saga's items of `kind`, in `namespace` (None: every one), after the
    (namespace, key) `after`, in that order: the union of both stores, at least `limit`
    items unless it is the last page. The items one store lacks are written back to it
    before the answer, so a replay after a restore of either finds them in both."""
    client = ch or _default_client()
    ch_rows = await _page_ch(org, erasure_id, kind, namespace, after, limit, client)
    if not pg.enabled():
        return _merged([ch_rows], limit)
    pg_rows = await _page_pg(org, erasure_id, kind, namespace, after, limit)
    out = _merged([ch_rows, pg_rows], limit)
    if missing := sorted(set(out) - set(pg_rows)):
        await _insert_pg(org, erasure_id, missing)
    if missing := sorted(set(out) - set(ch_rows)):
        await _insert_ch(org, erasure_id, requested_at, missing, client)
    return out


async def values(
    org: str,
    erasure_id: str,
    kind: str,
    namespace: str,
    keys: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, str]:
    """key -> value of the items of `keys` a saga or a preview record recorded, read in
    both stores (ClickHouse a form field's worth of keys at a time); the larger `rev`
    wins."""
    if not keys:
        return {}
    wanted = sorted(set(keys))
    with sequential_reads():
        found = await query_all_sliced(
            ch or _default_client(),
            f"SELECT key, value FROM {TABLE} FINAL WHERE {_ch_where(namespace)}"
            " AND key IN {keys:Array(String)}",
            {"org": org, "id": erasure_id, "kind": kind, "ns": namespace, "keys": wanted},
            "keys",
        )
    rows = [(kind, namespace, str(r["key"]), str(r["value"])) for r in found]
    if pg.enabled():
        stored = await pg.fetch(
            "SELECT key, value FROM loom.speaker_erasure_items WHERE org = $1"
            " AND erasure_id = $2::uuid AND kind = $3 AND namespace = $4 AND key = ANY($5)",
            org,
            erasure_id,
            kind,
            namespace,
            wanted,
        )
        rows += [(kind, namespace, str(r["key"]), str(r["value"])) for r in stored]
    return {key: value for (_k, _n, key), value in _latest(rows).items()}


# ---- The preview record ----


async def write_preview(
    org: str,
    preview_id: str,
    rows: Sequence[Item],
    *,
    written_at: datetime,
    ch: _CHClient | None = None,
) -> None:
    """A preview's record rows, in ClickHouse alone and page by page, stamped
    `written_at`, the instant the table's TTL counts from."""
    client = ch or _default_client()
    for i in range(0, len(rows), WRITE_PAGE):
        await _insert_ch(org, preview_id, written_at, rows[i : i + WRITE_PAGE], client)


class ItemBatch:
    """Rows handed to `write` in the order added, an insert once WRITE_PAGE rows or
    WRITE_BYTES of values wait, so many short lists share a few inserts and no insert
    carries more than either bound (a row past WRITE_BYTES goes alone). A row added after
    another is never written before it. Concurrent adds take turns; `close` writes the
    rest."""

    def __init__(self, write: Callable[[list[Item]], Awaitable[None]]) -> None:
        self._write_page = write
        self._rows: list[Item] = []
        self._bytes = 0
        self._lock = asyncio.Lock()

    async def add(self, rows: Sequence[Item]) -> None:
        async with self._lock:
            for row in rows:
                size = len(row[3])
                if self._bytes + size > WRITE_BYTES:
                    await self._write()
                self._rows.append(row)
                self._bytes += size
                if len(self._rows) >= WRITE_PAGE or self._bytes >= WRITE_BYTES:
                    await self._write()

    async def close(self) -> None:
        async with self._lock:
            await self._write()

    async def _write(self) -> None:
        rows, self._rows, self._bytes = self._rows, [], 0
        if rows:
            await self._write_page(rows)


class PreviewWriter(ItemBatch):
    """A preview's record rows, gathered across its namespace blocks (`ItemBatch`), so an
    org-wide preview of many namespaces with few rows each makes a few inserts, not one a
    namespace. Every row carries one stamp, so the TTL ends the record whole, and each
    namespace's marker holds it for a confirmation to judge the record's age. The answer
    waits for `close`."""

    def __init__(self, org: str, preview_id: str, *, at: datetime | None = None) -> None:
        super().__init__(self._insert)
        self._org, self._id = org, preview_id
        # A later call adding rows writes them with the record's own stamp.
        self._at = at or naive_utc_now()

    @property
    def at(self) -> datetime:
        return self._at

    def marker(self, namespace: str) -> Item:
        """The namespace's marker row: it tells a namespace answered with nothing listed
        from one the record does not hold, and holds the record's stamp."""
        return (PREVIEW_NAMESPACE, namespace, "", dumps({"at": self._at.isoformat()}))

    async def _insert(self, rows: list[Item]) -> None:
        await write_preview(self._org, self._id, rows, written_at=self._at)


async def preview_page(
    org: str,
    preview_id: str,
    kind: str,
    namespace: str,
    after: str | None,
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> list[Item]:
    """One page of a preview record's rows of `kind` in `namespace`, by key after `after`
    (None: from the first)."""
    at = None if after is None else (namespace, after)
    return await _page_ch(org, preview_id, kind, namespace, at, limit, ch or _default_client())


async def preview_values(
    org: str,
    preview_id: str,
    kind: str,
    namespace: str,
    keys: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, str]:
    """key -> value of a preview record's rows of `kind` for `keys` (a page's addresses)
    in `namespace`."""
    if not keys:
        return {}
    found = await (ch or _default_client()).query_all(
        f"SELECT key, value FROM {TABLE} FINAL WHERE {_ch_where(namespace)}"
        " AND key IN {keys:Array(String)}",
        {"org": org, "id": preview_id, "kind": kind, "ns": namespace, "keys": sorted(set(keys))},
    )
    return {str(r["key"]): str(r["value"]) for r in found}


async def preview_holds(
    org: str,
    preview_id: str,
    kind: str,
    namespaces: Sequence[str],
    values_of: Sequence[str],
    *,
    flag: str = "",
    ch: _CHClient | None = None,
) -> bool:
    """Whether a preview record holds a row of `kind` in one of `namespaces` whose
    value's own `kind` is one of `values_of` and, with `flag`, whose value sets that key
    true: one statement for every namespace."""
    if not namespaces or not values_of:
        return False
    params: dict[str, Any] = {
        "org": org,
        "id": preview_id,
        "kind": kind,
        "nss": sorted(set(namespaces)),
        "kinds": list(values_of),
    }
    flagged = ""
    if flag:
        flagged, params["flag"] = " AND JSONExtractBool(value, {flag:String})", flag
    with sequential_reads():
        found = await (ch or _default_client()).query_all(
            f"SELECT 1 AS found FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND erasure_id = {id:UUID} AND kind = {kind:String}"
            " AND namespace IN {nss:Array(String)}"
            f" AND JSONExtractString(value, 'kind') IN {{kinds:Array(String)}}{flagged} LIMIT 1",
            params,
        )
    return bool(found)


async def preview_holds_copies(
    org: str, preview_id: str, mirrors: Sequence[str], *, ch: _CHClient | None = None
) -> bool:
    """Whether a preview record holds a row of one of the person's copies behind a mirror
    line (a `preview_doc` row in state MIRROR_STATE) under one of `mirrors`: one statement
    for every mirror, none for no mirror."""
    if not mirrors:
        return False
    with sequential_reads():
        found = await (ch or _default_client()).query_all(
            f"SELECT 1 AS found FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND erasure_id = {id:UUID} AND kind = {kind:String}"
            " AND namespace IN {mirrors:Array(String)}"
            " AND JSONExtractString(value, 'state') = {state:String} LIMIT 1",
            {
                "org": org,
                "id": preview_id,
                "kind": PREVIEW_DOC,
                "mirrors": sorted(set(mirrors)),
                "state": MIRROR_STATE,
            },
        )
    return bool(found)


def _younger(marker: str, age: timedelta) -> bool:
    """Whether a marker's record was written less than `age` ago; a marker with no
    readable stamp was not."""
    try:
        at = datetime.fromisoformat(str(json.loads(marker or "{}").get("at") or ""))
    except (ValueError, AttributeError):
        return False
    return naive_utc_now() - at < age


async def preview_marker(
    org: str,
    preview_id: str,
    namespace: str,
    *,
    younger_than: timedelta,
    ch: _CHClient | None = None,
) -> Item | None:
    """The namespace's marker row of a preview record written less than `younger_than`
    ago; None when the record does not hold the namespace (an earlier build's preview, a
    namespace it did not answer, or a record past its TTL) or is older."""
    rows = await preview_page(org, preview_id, PREVIEW_NAMESPACE, namespace, None, 1, ch=ch)
    return rows[0] if rows and _younger(rows[0][3], younger_than) else None


# The person hash kinds of a `preview_identified` row (its value).
IdentifiedKind = Literal["slack_id", "uid"]


def identified_item(namespace: str, kind: IdentifiedKind, id_hash: str) -> Item:
    """The record's row of an upstream id the preview found by the person's stored
    identity in `namespace`'s block: its `kind` person hash, never the id."""
    return (PREVIEW_IDENTIFIED, namespace, id_hash, kind)


async def read_identified(
    org: str,
    preview_id: str,
    namespaces: Sequence[str],
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> IdentifiedHashes:
    """The person hashes the preview record holds in any of `namespaces`
    (`identified_item`), at most `limit` of each kind; none of a record too old to confirm
    (PREVIEW_CONFIRMABLE), which `read_preview` answers as gone: every row of a record
    carries the stamp its markers hold. One statement, a decision read: a hash it misses
    is a participant the erasure leaves and its keep-out entry lets back in."""
    if not namespaces:
        return IdentifiedHashes()
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT value, key FROM {TABLE} WHERE org = {{org:String}}"
            " AND erasure_id = {id:UUID} AND kind = {kind:String}"
            " AND namespace IN {nss:Array(String)} AND requested_at > {since:DateTime}"
            " GROUP BY value, key ORDER BY value, key LIMIT {limit:UInt32} BY value",
            {
                "org": org,
                "id": preview_id,
                "kind": PREVIEW_IDENTIFIED,
                "nss": sorted(set(namespaces)),
                "since": naive_utc_now() - PREVIEW_CONFIRMABLE,
                "limit": limit,
            },
        )
    by_kind: dict[str, set[str]] = {"slack_id": set(), "uid": set()}
    for r in rows:
        by_kind.get(str(r["value"]), set()).add(str(r["key"]))
    return IdentifiedHashes(frozenset(by_kind["slack_id"]), frozenset(by_kind["uid"]))


async def preview_markers(
    org: str,
    preview_id: str,
    namespaces: Sequence[str],
    *,
    younger_than: timedelta,
    ch: _CHClient | None = None,
) -> set[str]:
    """Of `namespaces`, those whose marker row a preview record holds, written less than
    `younger_than` ago: `preview_marker` of every one in one statement."""
    if not namespaces:
        return set()
    term, params = one_of("namespace", sorted(set(namespaces)), "markers")
    with sequential_reads():
        found = await (ch or _default_client()).query_all(
            f"SELECT namespace, value FROM {TABLE} FINAL WHERE org = {{org:String}}"
            f" AND erasure_id = {{id:UUID}} AND kind = {{kind:String}} AND {term}",
            {"org": org, "id": preview_id, "kind": PREVIEW_NAMESPACE, **params},
        )
    return {str(r["namespace"]) for r in found if _younger(str(r["value"]), younger_than)}


async def preview_person(
    org: str, preview_id: str, *, younger_than: timedelta, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The record's person row, its value read, written less than `younger_than` ago;
    None when the record holds none (an earlier build's preview, or one past its TTL) or
    is older."""
    rows = await preview_page(org, preview_id, PREVIEW_PERSON, "", None, 1, ch=ch)
    if not rows or not _younger(rows[0][3], younger_than):
        return None
    value = json.loads(rows[0][3] or "{}")
    return value if isinstance(value, dict) else None


async def preview_keys(
    org: str,
    preview_id: str,
    kind: str,
    keys: Sequence[str],
    *,
    except_states: Collection[str] = (),
    except_flag: str = "",
    flag: str = "",
    ch: _CHClient | None = None,
) -> set[str]:
    """Of `keys`, those a preview record holds as `kind` in any namespace, with
    `except_states` in a row whose value's `state` is none of them, with `except_flag` in
    one whose value does not set that key true, and with `flag` in one whose value sets
    that key true, read a form field's worth of keys at a time."""
    if not keys:
        return set()
    params: dict[str, Any] = {"org": org, "id": preview_id, "kind": kind, "keys": sorted(set(keys))}
    other = ""
    if except_states:
        other = " AND JSONExtractString(value, 'state') NOT IN {states:Array(String)}"
        params["states"] = sorted(except_states)
    if except_flag:
        other += " AND NOT JSONExtractBool(value, {except_flag:String})"
        params["except_flag"] = except_flag
    if flag:
        other += " AND JSONExtractBool(value, {flag:String})"
        params["flag"] = flag
    with sequential_reads():
        found = await query_all_sliced(
            ch or _default_client(),
            f"SELECT DISTINCT key FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND erasure_id = {id:UUID} AND kind = {kind:String}"
            f" AND key IN {{keys:Array(String)}}{other}",
            params,
            "keys",
        )
    return {str(r["key"]) for r in found}


async def count(org: str, erasure_id: str, kind: str, *, ch: _CHClient | None = None) -> int:
    """How many items of `kind` a saga or a preview record holds, every namespace, in
    ClickHouse alone, which every write reaches; their values are not read."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT count() AS n FROM {TABLE} FINAL WHERE {_ch_where(None)}",
            {"org": org, "id": erasure_id, "kind": kind},
        )
    return int(rows[0]["n"]) if rows else 0


async def preview_holders(
    org: str, preview_id: str, kind: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, set[str]]:
    """key -> the namespaces under which a preview record holds `kind` rows of `keys`:
    a derived row found from the person's items in several namespaces is recorded under
    each."""
    if not keys:
        return {}
    with sequential_reads():
        found = await (ch or _default_client()).query_all(
            f"SELECT DISTINCT namespace, key FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND erasure_id = {id:UUID} AND kind = {kind:String} AND key IN {keys:Array(String)}",
            {"org": org, "id": preview_id, "kind": kind, "keys": sorted(set(keys))},
        )
    out: dict[str, set[str]] = {}
    for r in found:
        out.setdefault(str(r["key"]), set()).add(str(r["namespace"]))
    return out


async def items_page(
    org: str,
    erasure_id: str,
    kind: str,
    after: After,
    limit: int,
    *,
    namespaces: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[Item]:
    """One page of a saga's or a preview record's items of `kind`, in every namespace
    (None) or those of `namespaces`, in (namespace, key) order after `after`, read from
    ClickHouse alone, which every write reaches: what a receipt, a preview or an export
    lists, writing nothing back. An empty `namespaces` reads no row and sends no
    statement."""
    if namespaces is not None and not namespaces:
        return []
    client = ch or _default_client()
    return await _page_ch(org, erasure_id, kind, None, after, limit, client, namespaces or ())


async def read_preview(
    org: str, preview_id: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]] | None:
    """address -> value of each document the preview listed in `namespace`; None when the
    record does not hold the namespace or is too old to confirm (PREVIEW_CONFIRMABLE). A
    preview lists at most 1,000 live and 1,000 deleted documents a namespace, read in
    pages; their run hashes are rows of their own, never read here. Decision reads: a
    document they miss is one the confirmation neither judges nor erases."""
    client = ch or _default_client()
    out: dict[str, dict[str, Any]] = {}
    with decision_reads():
        marker = await preview_marker(
            org, preview_id, namespace, younger_than=PREVIEW_CONFIRMABLE, ch=client
        )
        if marker is None:
            return None
        after: str | None = None
        while rows := await preview_page(
            org, preview_id, PREVIEW_DOC, namespace, after, WRITE_PAGE, ch=client
        ):
            out.update((key, json.loads(value or "{}")) for _k, _n, key, value in rows)
            if len(rows) < WRITE_PAGE:
                break
            after = rows[-1][2]
    return out


__all__ = [
    "DECISION_FOUND",
    "DECISION_KEPT",
    "DECISION_QUOTE",
    "KINDS",
    "MIRROR_STATE",
    "OUTSIDE",
    "PREVIEW_ADDED",
    "PREVIEW_CONFIRMABLE",
    "PREVIEW_COPYABLE",
    "PREVIEW_DERIVED",
    "PREVIEW_DOC",
    "PREVIEW_IDENTIFIED",
    "PREVIEW_IDS",
    "PREVIEW_NAMESPACE",
    "PREVIEW_PERSON",
    "PREVIEW_PERSON_KEYS",
    "PREVIEW_ROWS",
    "PREVIEW_RUNS",
    "RUNS_PAGE",
    "TABLE",
    "WRITE_PAGE",
    "After",
    "IdentifiedKind",
    "Item",
    "ItemBatch",
    "PreviewWriter",
    "count",
    "decision_item",
    "dumps",
    "found_item",
    "found_items",
    "identified_item",
    "insert_items",
    "items_page",
    "kept_of",
    "kept_value",
    "key_of",
    "key_text",
    "loads",
    "outside_item",
    "page",
    "preview_holders",
    "preview_holds",
    "preview_holds_copies",
    "preview_keys",
    "preview_marker",
    "preview_markers",
    "preview_page",
    "preview_person",
    "preview_values",
    "quote_key",
    "read_identified",
    "read_preview",
    "values",
    "write_preview",
]
