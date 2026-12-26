"""Knowledge document heads under the Postgres authority (`loom.knowledge_heads`) and the
loom.documents rows each commit still owes ClickHouse (`loom.knowledge_deliveries`).

A commit replaces a source's head only over the version its writer read: two writes of
one source cannot both publish, so revisions stay one per version. ClickHouse's
loom.documents is a projection published from the committed rows; the chunks a commit
names were inserted before it, and the retirement of the source's older chunk versions
is a delivery target of its own. docs/architecture/storage-authority.md, "Knowledge
documents", describes the tables and the order.
"""

from __future__ import annotations

import asyncio
import time
import weakref
from collections.abc import AsyncIterator, Mapping, Sequence, Set
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, Final, Literal, NamedTuple

from server.core import (
    content_keys,
    election_fence,
    governance_journal,
    org_quota,
    org_registry,
    pg,
    pg_lease,
    usage_counts,
    write_deadline,
)
from server.core.datetimes import as_aware_utc, to_naive_utc_second
from server.core.errors import NotFoundError, PreconditionFailedError
from server.core.past_time import bound_time
from server.core.seal import SEALED
from server.knowledge.domain.document_heads import TEXT_FIELDS, TEXT_KEYS, slim_head
from server.knowledge.domain.owed_originals import JOB_SHAS, NEEDS_ORIGINAL, OPEN_JOB, OWED_SHAS
from server.knowledge.domain.removals import NIL_DOC_ID
from server.knowledge.domain.sealed_documents import (
    CONTENT_BYTES,
    DELIVERIES,
    DROP_KEYS,
    ROTATED_KEYS,
    key_ref,
    key_sql,
    open_document,
    reseal,
    seal_document,
    source_key_ref,
)
from server.knowledge.domain.serving import Serving
from server.observability import pg_pipeline
from server.settings import settings

# The published copies' table, in hourly partitions (`server.core.hourly_partitions`).
PUBLISHED = "knowledge_published"
# Delivery targets (bits of `targets`).
DOCUMENT_ROW = 1  # the loom.documents row
RETIRE_OLDER = 2  # the source's chunk versions older than this one, superseded
COMMIT_TOKEN = 1  # the lease token a commit's own publication holds
# The `last_error` a delivery the publication withholds is parked with: an operator
# reads it, a claim answers whether its row carries it (`Delivery.withheld`), and a hold
# leaves a row that carries it as it is.
PURGED_NOT_PUBLISHED: Final = "not published: a purged privacy removal at its address"

# loom.documents' DateTime columns, kept as ISO text: what ClickHouse stores and reads.
_DATETIME_COLS = frozenset(
    {"superseded_at", "ingested_at", "blob_erased_at", "hidden_visible_at", "protected_at"}
)
# The order every locker of heads takes them in.
_KEY_ORDER = "ORDER BY org, namespace, source_uri"


class HeadMoved(PreconditionFailedError):
    """409 — the source's head is no longer the version this write read: another write
    of the source committed first. The write starts over from a fresh read."""

    def __init__(self, source_uri: str, message: str = "", **extra: Any) -> None:
        super().__init__(
            message or f"{source_uri!r} was written by another request after this one read it",
            **extra,
        )
        self.source_uri = source_uri


class HeadUnpublished(HeadMoved):
    """409 `reason: "head_unpublished"` — the source's head is a version ClickHouse does
    not hold, which a read of the document does not serve: a write or a delete of the
    source is refused while it stays so, and neither a fresh read nor a repeat changes
    that. The reconcile after a ClickHouse restore publishes the head, or moves or drops
    one past the restore horizon; the reconcile after a Postgres restore deletes one the
    first leaves."""

    def __init__(self, source_uri: str) -> None:
        super().__init__(
            source_uri,
            f"{source_uri!r} has a newest version that ClickHouse does not hold: a read of "
            "the document does not serve it, and a write or a delete of the address is "
            "refused while it stays so. `loom reconcile --restored clickhouse --point "
            "<time> --apply` publishes it, or moves or drops one whose text is past the "
            "restore horizon; where that command leaves it, `loom reconcile --restored "
            "postgres --point <time> --apply` deletes it. A fresh read or the same request "
            "sent again changes nothing.",
            reason="head_unpublished",
        )


class DocumentErased(NotFoundError):
    """404 — an erasure removed the document this write was built from after it was
    read: the write is not committed, and the document stays erased."""

    def __init__(self) -> None:
        super().__init__("the document was erased while this write ran")


class Delivery(NamedTuple):
    """A committed row still owed to ClickHouse, as a claim holds it: `row` as stored,
    sealed, with its source's content key. `withheld`: the row carries
    `PURGED_NOT_PUBLISHED` in `last_error`, so the publication parks it again unsent."""

    org: str
    namespace: str
    source_uri: str
    version: int
    row: dict[str, Any]
    targets: int
    token: int
    attempts: int
    content_key: bytes | None = None
    withheld: bool = False

    def document(self) -> dict[str, Any]:
        """The loom.documents row to publish, opened: a row that cannot be opened fails its
        own publish."""
        return decode_row(open_document(self.row, self.content_key))


# The columns the heads and deliveries also keep as Postgres text (the keys a lock, an
# erasure and the census read): one holding text Postgres cannot store is refused.
_KEY_COLUMNS = ("org", "namespace", "source_uri", "user_id")


def refuse_unstorable_keys(row: Mapping[str, Any]) -> None:
    """ValidationError (422) when a key column of `row` holds text Postgres cannot store."""
    pg.refuse_unstorable({col: row.get(col) for col in _KEY_COLUMNS})


def encode_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A loom.documents row as JSON values (the pool's jsonb codec encodes them), every
    value kept exactly: text Postgres cannot store goes in base64 (`pg.ENCODED`), so any row
    ClickHouse holds can be written again. A key column holding such text is refused."""
    refuse_unstorable_keys(row)
    out: dict[str, Any] = {}
    for col, val in row.items():
        # Whole seconds, as ClickHouse's DateTime keeps them: the head serves what a read
        # of the published row would.
        out[col] = (
            to_naive_utc_second(val).isoformat() if isinstance(val, datetime) else pg.keep_text(val)
        )
    return out


def decode_row(stored: Mapping[str, Any]) -> dict[str, Any]:
    """The insertable loom.documents row back from its JSON."""
    out = {col: pg.restore_text(val) for col, val in stored.items()}
    for col in _DATETIME_COLS:
        if isinstance(out.get(col), str):
            out[col] = datetime.fromisoformat(out[col])
    return out


_LOCK_HEADS = (
    "SELECT source_uri, version, deleted FROM loom.knowledge_heads "
    "WHERE org = $1 AND namespace = $2 AND source_uri = ANY($3::text[]) "
    f"{_KEY_ORDER} FOR UPDATE"
)
# A row keeps the `doc_id` of the document its writer read (`build_document_row`), and a
# write carrying columns of a live one names it (`built_from`): one an erasure removed
# since, at any version, is refused. Evidence expires by age; the sweep only reclaims it.
ERASED = (
    "SELECT EXISTS (SELECT 1 FROM loom.erased_documents WHERE org = $1 AND namespace = $2 "
    "AND doc_id = ANY($3::text[]) AND erased_at > now() - make_interval(hours => $4))"
)
# A source's first head: refused (no row back) when a concurrent commit inserted one, as a
# lock taken on a row that does not exist yet holds nothing.
_INSERT_HEAD = (
    "INSERT INTO loom.knowledge_heads "
    "(org, namespace, source_uri, version, revision, deleted, user_id, row, "
    "chunks_revision, chunks_version) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10) "
    "ON CONFLICT (org, namespace, source_uri) DO NOTHING RETURNING 1"
)
# A commit that inserted no chunks ($9 and $10 NULL) keeps the ones the head serves.
_UPDATE_HEAD = (
    "UPDATE loom.knowledge_heads SET version = $4, revision = $5, deleted = $6, "
    "user_id = $7, row = $8::jsonb, committed_at = now(), "
    "chunks_revision = COALESCE($9::integer, chunks_revision), "
    "chunks_version = COALESCE($10::bigint, chunks_version) "
    "WHERE org = $1 AND namespace = $2 AND source_uri = $3"
)
_INSERT_DELIVERY = (
    "INSERT INTO loom.knowledge_deliveries "
    "(org, namespace, source_uri, version, user_id, row, targets, lease_until) "
    "VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, now() + make_interval(secs => $8))"
)


async def commit(
    rows: Sequence[Mapping[str, Any]],
    *,
    over: Mapping[str, int],
    targets: Mapping[str, int],
    built_from: Sequence[str] = (),
    chunked: Set[str] = frozenset(),
) -> float:
    """Commit `rows` (loom.documents rows of one namespace) as their sources' heads, each
    only over the version `over[source_uri]` its writer read (0: none), and record what
    each owes ClickHouse (`targets[source_uri]`, bits of DOCUMENT_ROW and RETIRE_OLDER) under
    COMMIT_TOKEN for LOOM_PG_PUBLISH_LEASE_SECONDS. HeadMoved when a head moved. For the
    sources in `chunked`, whose write inserted chunks at the row's version, the head
    serves those chunks from now on (`serves`); another commit keeps the ones it serves.

    A source with no head yet (a document written before its namespace had heads, or by
    a build that writes none) takes its first head from this commit, whatever its writer
    read from ClickHouse; two first commits of one source race, and the second is
    refused. A head older than the version the writer read is replaced the same way:
    the writer read a newer row such a build wrote. Returns the `time.monotonic()` past
    which the commit's own publication must send nothing more (`pg_lease.leased`)."""
    if not rows:
        return 0.0
    org, namespace = str(rows[0]["org"]), str(rows[0]["namespace"])
    if any((r["org"], r["namespace"]) != (org, namespace) for r in rows):
        raise ValueError("one commit holds one namespace's rows")
    by_uri = {str(r["source_uri"]): r for r in rows}
    if len(by_uri) != len(rows):  # every row is published, so each must be its source's head
        raise ValueError("one commit holds one row per source")
    uris = sorted(by_uri)
    encoded = [(by_uri[u], encode_row(by_uri[u])) for u in uris]  # refused before any lock
    lease_s = float(settings.pg_publish_lease_seconds)
    started = time.monotonic()  # before the commit: the lease runs from its start
    async with pg.transaction() as conn:
        await pg.bound_lock_waits(conn)
        # Shared with every commit of the namespace; an erasure of it holds it alone.
        await conn.execute(
            f"SELECT pg_advisory_xact_lock_shared({pg.KNOWLEDGE_LOCK_KEY})", org, namespace
        )
        locked = await conn.fetch(_LOCK_HEADS, org, namespace, uris)
        held = {r["source_uri"]: int(r["version"]) for r in locked}
        was_live = {r["source_uri"] for r in locked if not r["deleted"]}
        # Read after the heads' locks, which an erasure holds until it commits.
        if await conn.fetchval(
            ERASED,
            org,
            namespace,
            [*(str(r["doc_id"]) for r, _ in encoded), *built_from],
            settings.pg_erasure_evidence_hours,
        ):
            raise DocumentErased()
        for uri in uris:
            # A head past what the writer read moved since; one behind it is older than
            # a row the writer read from ClickHouse (a build that commits no heads
            # wrote it), which this commit adopts.
            if uri in held and held[uri] > int(over.get(uri, 0)):
                raise HeadMoved(uri)
            # A row not above what it replaces would move the head back (a host whose
            # clock runs behind, a version taken before its read).
            if int(by_uri[uri]["version"]) <= max(held.get(uri, 0), int(over.get(uri, 0))):
                raise HeadMoved(uri)
        # Under the namespace's document lock, which a deleter of keys holds alone: Postgres
        # makes each source's key, and the delivery is sealed under it. The head keeps no
        # text (`document_heads`).
        keys = await content_keys.keys_for(conn, [source_key_ref(org, namespace, u) for u in uris])
        for row, plain in encoded:
            uri = str(row["source_uri"])
            stored = seal_document(plain, keys[source_key_ref(org, namespace, uri)])
            revision, version = int(row.get("revision") or 0), int(row["version"])
            head = (
                org,
                namespace,
                uri,
                version,
                revision,
                row.get("superseded_at") is not None,
                str(row.get("user_id") or "-"),
                slim_head(stored),
                *((revision, version) if uri in chunked else (None, None)),
            )
            if uri in held:
                await conn.execute(_UPDATE_HEAD, *head)
            elif await conn.fetchval(_INSERT_HEAD, *head) is None:
                raise HeadMoved(uri)
            await conn.execute(
                _INSERT_DELIVERY,
                org,
                namespace,
                uri,
                int(row["version"]),
                str(row.get("user_id") or "-"),
                stored,
                int(targets[uri]),
                lease_s,
            )
        # A removal's governance record commits with its tombstone (`governance_journal`).
        await governance_journal.commit_pending(conn)
        # Last, so the counter row is the last lock taken and held only to the commit.
        live = {u for u in uris if by_uri[u].get("superseded_at") is None}
        delta = len(live - was_live) - len(was_live - live)
        await usage_counts.apply(conn, org, org_quota.DOCUMENTS, delta, key=uris[0])
    return pg_lease.lease_deadline(lease_s, started)


def _copy_row_sql(row: str, param: int) -> str:
    """The text keys (`TEXT_KEYS`, bound as parameter `param`) of the stored row `row`, in
    SQL: what a published copy keeps of it, as `_copy_row` keeps it in Python."""
    return (
        f"COALESCE((SELECT jsonb_object_agg(k, {row} -> k) FROM unnest(${param}::text[]) AS f(k) "
        f"WHERE {row} ? k), '{{}}'::jsonb)"
    )


# The columns of a published copy (`loom.knowledge_published`) a writer sets.
_COPY_COLUMNS = "org, namespace, source_uri, version, user_id, revision, doc_id, row"


def _copy_published(rows: str, keys: int) -> str:
    """Insert the published copy of each delivery the statement's CTE `rows` returned (its
    key columns, `user_id` and `row`) whose head is still at its version: its key columns
    and its row's text keys (`TEXT_KEYS`, parameter `keys`). A copy of a version already
    replaced is never read (`hold_for_republish`). Its partition is the hour of the
    statement: with none attached the statement fails, and the delivery stays owed."""
    return (
        f"INSERT INTO loom.knowledge_published ({_COPY_COLUMNS}) "
        "SELECT g.org, g.namespace, g.source_uri, g.version, g.user_id, "
        "COALESCE((g.row ->> 'revision')::integer, 0), COALESCE(g.row ->> 'doc_id', ''), "
        f"{_copy_row_sql('g.row', keys)} FROM {rows} g JOIN loom.knowledge_heads h "
        "ON (h.org, h.namespace, h.source_uri, h.version) "
        "= (g.org, g.namespace, g.source_uri, g.version)"
    )


async def complete(org: str, namespace: str, source_uri: str, version: int, *, token: int) -> None:
    """A delivery the worker took over is published, under the token that holds it: kept
    settled with its lease ending now, and its text kept for the restore horizon
    (`_copy_published`). The request it replaced may still land an insert, which an erasure
    of its scope waits out from that lease (`sweep_settled` deletes it once no such insert
    can land). A commit's own publication deletes its deliveries instead (`complete_own`)."""
    await pg.execute(
        "WITH done AS (UPDATE loom.knowledge_deliveries SET settled = true, lease_until = now() "
        "WHERE org = $1 AND namespace = $2 AND source_uri = $3 AND version = $4 "
        "AND lease_token = $5 RETURNING org, namespace, source_uri, version, user_id, row) "
        + _copy_published("done", 6),
        org,
        namespace,
        source_uri,
        version,
        token,
        list(TEXT_KEYS),
    )


async def complete_own(rows: Sequence[Mapping[str, Any]]) -> None:
    """The deliveries a commit's own publication finished (under COMMIT_TOKEN), for each
    of one namespace's committed rows: deleted, their text kept for the restore horizon
    (`_copy_published`), in one statement. A delivery another holder took over is left to
    it, which settles it (`complete`)."""
    with governance_journal.not_journalled("store.settled"):
        await pg.execute(
            "WITH gone AS (DELETE FROM loom.knowledge_deliveries d "
            "USING unnest($3::text[], $4::bigint[]) AS k(source_uri, version) "
            "WHERE d.org = $1 AND d.namespace = $2 "
            "AND (d.source_uri, d.version) = (k.source_uri, k.version) AND d.lease_token = $5 "
            "RETURNING d.org, d.namespace, d.source_uri, d.version, d.user_id, d.row) "
            + _copy_published("gone", 6),
            rows[0]["org"],
            rows[0]["namespace"],
            [str(r["source_uri"]) for r in rows],
            [int(r["version"]) for r in rows],
            COMMIT_TOKEN,
            list(TEXT_KEYS),
        )


class Head(NamedTuple):
    """A source's head as a read finds it: the loom.documents row without its text
    (`document_heads`), and whether a delivery of that version is still owed to
    ClickHouse."""

    row: dict[str, Any]
    owed: bool


# The columns of loom.knowledge_heads that are also keys of the row it stores.
_HEAD_KEYS = frozenset({"source_uri", "version"})
# The text a head read cannot serve: `document_text.text_at` reads it.
_TEXT_COLUMNS = frozenset({*TEXT_FIELDS, "content_preview"})


async def heads(
    org: str, namespace: str, uris: Sequence[str], *, columns: tuple[str, ...] = ()
) -> dict[str, Head]:
    """The heads of these sources (deleted ones included). A key Postgres cannot store holds
    no head (`encode_row` refuses one), and is not sent. With `columns` each head's row
    holds those columns alone; `source_uri` and `version` alone come from the head's own
    columns. A head holds no text: ValueError for a text column, which
    `document_text.text_at` reads."""
    if _TEXT_COLUMNS.intersection(columns):
        raise ValueError(f"a head holds no text: {sorted(_TEXT_COLUMNS.intersection(columns))}")
    uris = [u for u in uris if not pg.unstorable(u)]
    if not uris or pg.unstorable([org, namespace]):
        return {}
    args: list[Any] = [org, namespace, sorted(set(uris))]
    if not columns:
        # The text's size is no column of loom.documents.
        projection = "h.row - $4::text"
        args.append(CONTENT_BYTES)
    elif _HEAD_KEYS.issuperset(columns):
        projection = "jsonb_build_object(" + ", ".join(f"'{c}', h.{c}" for c in columns) + ")"
    else:
        projection = (
            "(SELECT jsonb_object_agg(k, h.row->k) FROM unnest($4::text[]) AS f(k) WHERE h.row ? k)"
        )
        args.append(list(columns))
    # The delivery of a head's version is one row by its primary key, and `settled` is
    # read from it, never a condition of its scan: the owed queue's partial index cannot
    # serve it. The organization is bound through a scalar subquery (`_owed_heads`), which
    # prices it as the average organization. Each address is looked up on its own, so the
    # length of the list never enters that price: read as one scan, a list longer than
    # the average organization costs less through `knowledge_heads_by_user`, which reads
    # every head of the caller's organization.
    got = await pg.fetch(
        f"SELECT h.source_uri, {projection} AS row, "
        "COALESCE((SELECT NOT d.settled FROM loom.knowledge_deliveries d "
        "WHERE (d.org, d.namespace, d.source_uri, d.version) = "
        "(h.org, h.namespace, h.source_uri, h.version)), false) AS owed "
        "FROM unnest($3::text[]) AS a(source_uri) CROSS JOIN LATERAL "
        "(SELECT * FROM loom.knowledge_heads h WHERE h.org = (SELECT $1::text) "
        "AND h.namespace = $2 AND h.source_uri = a.source_uri LIMIT 1) h",
        *args,
    )
    return {
        str(r["source_uri"]): Head(decode_row(dict(r["row"] or {})), bool(r["owed"])) for r in got
    }


async def head_lists(org: str, namespace: str, uris: Sequence[str]) -> dict[str, str]:
    """The permission list (`access_json`) of each live head among these sources, read
    without the rest of the row."""
    uris = [u for u in uris if not pg.unstorable(u)]
    if not uris or pg.unstorable([org, namespace]):
        return {}
    got = await pg.fetch(
        "SELECT source_uri, row->'access_json' AS access_json "
        "FROM loom.knowledge_heads "
        "WHERE org = $1 AND namespace = $2 AND source_uri = ANY($3::text[]) AND NOT deleted",
        org,
        namespace,
        sorted(set(uris)),
    )
    return {str(r["source_uri"]): str(pg.restore_text(r["access_json"]) or "") for r in got}


class HeadRevision(NamedTuple):
    """A head's identifiers, and the bytes of its text when it was measured."""

    version: int
    revision: int
    deleted: bool
    text_bytes: int


async def head_revisions(
    org: str, namespace: str, held: Mapping[str, int]
) -> dict[str, HeadRevision]:
    """The identifiers of each head among the sources of `held` (deleted ones included),
    read without the rest of the row. `held` gives the version ClickHouse holds of each
    source (0 for none): the text is measured, in UTF-8 bytes as Postgres stores it, only
    for a head newer than that, and is 0 otherwise. Text kept in base64 (`pg.keep_text`) is
    measured in that form, so larger than it is. A head keeps that measure plain beside its
    ciphertext (`CONTENT_BYTES`)."""
    uris = sorted(u for u in held if not pg.unstorable(u))
    if not uris or pg.unstorable([org, namespace]):
        return {}
    got = await pg.fetch(
        "SELECT h.source_uri, h.version, h.revision, h.deleted, "
        f"CASE WHEN h.version > s.version THEN (h.row->>'{CONTENT_BYTES}')::bigint "
        "ELSE 0 END AS text_bytes "
        "FROM loom.knowledge_heads h "
        "JOIN unnest($3::text[], $4::bigint[]) AS s(source_uri, version) "
        "ON h.source_uri = s.source_uri WHERE h.org = $1 AND h.namespace = $2",
        org,
        namespace,
        uris,
        [int(held[u]) for u in uris],
    )
    return {
        str(r["source_uri"]): HeadRevision(
            int(r["version"]), int(r["revision"]), bool(r["deleted"]), int(r["text_bytes"] or 0)
        )
        for r in got
    }


class HeadHash(NamedTuple):
    """A head's version, the user it belongs to, the revision its text was last
    written as and, when it was read, the `content_sha256` its row stores."""

    version: int
    deleted: bool
    content_sha256: str
    user_id: str
    revision: int


async def head_hashes(org: str, namespace: str, held: Mapping[str, int]) -> dict[str, HeadHash]:
    """The version, the user and the revision of each head among the sources of `held`
    (deleted ones included). `held` gives the version ClickHouse holds of each source (0
    for none):
    the stored content hash is read only for a head newer than that, and is '' otherwise.
    Postgres reads a head's whole row, title and text included, to answer one key of it."""
    uris = sorted(u for u in held if not pg.unstorable(u))
    if not uris or pg.unstorable([org, namespace]):
        return {}
    got = await pg.fetch(
        "SELECT h.source_uri, h.version, h.deleted, h.user_id, h.revision, "
        "CASE WHEN h.version > s.version THEN h.row->>'content_sha256' END "
        "AS content_sha256 FROM loom.knowledge_heads h "
        "JOIN unnest($3::text[], $4::bigint[]) AS s(source_uri, version) "
        "ON h.source_uri = s.source_uri WHERE h.org = $1 AND h.namespace = $2",
        org,
        namespace,
        uris,
        [int(held[u]) for u in uris],
    )
    return {
        str(r["source_uri"]): HeadHash(
            int(r["version"]),
            bool(r["deleted"]),
            str(r["content_sha256"] or ""),
            str(r["user_id"]),
            int(r["revision"]),
        )
        for r in got
    }


async def serving(org: str, sources: Sequence[tuple[str, str]]) -> dict[tuple[str, str], Serving]:
    """What the heads of these (namespace, source_uri) pairs serve, in one read; a pair
    with no head (or a key Postgres cannot store, which holds none) is absent."""
    pairs = sorted({s for s in sources if not pg.unstorable(s)})
    if not pairs or pg.unstorable(org):
        return {}
    got = await pg.fetch(
        "SELECT h.namespace, h.source_uri, h.deleted, h.revision, h.chunks_revision, "
        "h.chunks_version FROM loom.knowledge_heads h "
        "JOIN unnest($2::text[], $3::text[]) AS s(namespace, source_uri) "
        "ON (h.namespace, h.source_uri) = (s.namespace, s.source_uri) WHERE h.org = $1",
        org,
        [ns for ns, _ in pairs],
        [uri for _, uri in pairs],
    )
    return {
        (str(r["namespace"]), str(r["source_uri"])): Serving(
            bool(r["deleted"]),
            int(r["revision"]),
            None if r["chunks_revision"] is None else int(r["chunks_revision"]),
            None if r["chunks_version"] is None else int(r["chunks_version"]),
        )
        for r in got
    }


async def drop_unbacked(org: str, namespace: str, source_uri: str, version: int) -> bool:
    """Delete the source's head at `version` when it owes ClickHouse nothing: the reconcile
    after a ClickHouse restore drops a live head whose text is past the restore horizon
    and of whose source ClickHouse holds no row (`documents.follow_newest`). It holds the
    namespace's document lock alone, as it may delete the source's key (`DROP_KEYS`), and
    waits for it and for the rows its deletes take (the org's counter and retirement rows)
    as a commit waits for a lock (`pg.bound_lock_waits`): past that, the head stays for the
    next run. While the namespace's lock waits, the namespace's next commits wait behind
    it. Whether it deleted the head."""
    import asyncpg

    async with pg.transaction() as conn:
        await pg.bound_lock_waits(conn)
        try:
            # A savepoint, which a wait past the bound ends alone.
            async with conn.transaction():
                await conn.execute(
                    f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})", org, namespace
                )
                # `settled` is read from the source's deliveries, never a condition of their
                # scan, and the organization is bound through a scalar subquery, as in
                # `heads`.
                live = await conn.fetchval(
                    "DELETE FROM loom.knowledge_heads h WHERE h.org = (SELECT $1::text) "
                    "AND h.namespace = $2 AND h.source_uri = $3 AND h.version = $4 "
                    "AND NOT COALESCE((SELECT bool_or(NOT d.settled) "
                    "FROM loom.knowledge_deliveries d WHERE (d.org, d.namespace, d.source_uri) "
                    "= (h.org, h.namespace, h.source_uri)), false) RETURNING NOT h.deleted",
                    org,
                    namespace,
                    source_uri,
                    version,
                )
                dropped = False
                if live is not None:
                    # The key goes with the head, and the published copies with the key.
                    dropped = bool(await conn.fetchval(DROP_KEYS, org, [namespace], [source_uri]))
                if live:
                    await usage_counts.apply(conn, org, org_quota.DOCUMENTS, -1, key=source_uri)
                if dropped:
                    # Last, so the org's retirement row is held only to the commit.
                    await content_keys.mark_deleted(conn, org)
        except asyncpg.exceptions.LockNotAvailableError:
            return False
    return live is not None


async def committed_revision(
    org: str, namespace: str, source_uri: str, ingestion_id: str
) -> int | None:
    """The revision an ingestion job committed for the source, from its head or a
    delivery still owed: a commit the worker publishes counts as published."""
    if pg.unstorable([org, namespace, source_uri, ingestion_id]):
        return None  # no head or delivery holds what Postgres cannot store
    got = await pg.fetchval(
        "SELECT max((row->>'revision')::int) FROM ("
        "  SELECT row FROM loom.knowledge_heads "
        "  WHERE org = $1 AND namespace = $2 AND source_uri = $3 "
        "  UNION ALL SELECT row FROM loom.knowledge_deliveries "
        "  WHERE org = $1 AND namespace = $2 AND source_uri = $3) AS r "
        "WHERE row->>'ingestion_id' = $4",
        org,
        namespace,
        source_uri,
        ingestion_id,
    )
    return None if got is None else int(got)


async def claim_due(limit: int, *, refused: Sequence[str]) -> tuple[list[Delivery], float]:
    """Deliveries whose lease ran out, taken under the next token for another lease:
    publications a request did not finish, and the `time.monotonic()` past which their
    publication must send nothing more (`pg_lease.leased`). `attempts` counts the
    publishes ClickHouse refused before (`failed`). Those of the `refused` orgs and of
    deleted ones are left out (`org_registry.work_refused`). Each claim answers whether
    its row carries `PURGED_NOT_PUBLISHED` in `last_error` (`Delivery.withheld`): such a
    row is claimed as any due row, and its publication parks it again."""
    lease_s = float(settings.pg_delivery_lease_seconds)  # the worker's, as memory's
    started = time.monotonic()  # before the claim: the lease runs from its start
    got = await pg.fetch(
        "UPDATE loom.knowledge_deliveries d SET lease_token = d.lease_token + 1, "
        "lease_until = now() + make_interval(secs => $2) "
        "FROM (SELECT org, namespace, source_uri, version FROM loom.knowledge_deliveries "
        "WHERE lease_until < now() AND NOT settled "
        f"AND {org_registry.pg_refused_sql('knowledge_deliveries.org', 3)} "
        "ORDER BY lease_until LIMIT $1 FOR UPDATE SKIP LOCKED) due "
        "WHERE (d.org, d.namespace, d.source_uri, d.version) = "
        "(due.org, due.namespace, due.source_uri, due.version) "
        # The key of a row the claim sees was committed with it or before.
        f"RETURNING d.org, d.namespace, d.source_uri, d.version, d.row, {key_sql('d')} "
        "AS content_key, d.targets, d.lease_token, d.attempts, "
        "d.last_error = $4 AS withheld",
        limit,
        lease_s,
        list(refused),
        PURGED_NOT_PUBLISHED,
    )
    claims = [
        Delivery(
            str(r["org"]),
            str(r["namespace"]),
            str(r["source_uri"]),
            int(r["version"]),
            r["row"],
            int(r["targets"]),
            int(r["lease_token"]),
            int(r["attempts"]),
            None if r["content_key"] is None else bytes(r["content_key"]),
            bool(r["withheld"]),
        )
        for r in got
    ]
    return claims, pg_lease.lease_deadline(lease_s, started)


async def content_key(delivery: Delivery) -> bytes | None:
    """The content key of `delivery`'s source, read in a statement of its own. A claim whose
    statement began before a purge's key rotation committed, and that locked the row once it
    had (`rotate_keys`), read the old key beside the row sealed again: this statement reads
    the new one."""
    key = await pg.fetchval(
        f"SELECT {key_sql('d')} FROM loom.knowledge_deliveries d "
        "WHERE d.org = $1 AND d.namespace = $2 AND d.source_uri = $3 AND d.version = $4",
        delivery.org,
        delivery.namespace,
        delivery.source_uri,
        delivery.version,
    )
    return None if key is None else bytes(key)


async def failed(delivery: Delivery, error: str, *, park: bool) -> None:
    """ClickHouse refused a publish of `delivery`: one more attempt counted and its error
    kept; `park`: past the attempts allowed, its lease made endless so no claim takes it
    again until an operator acts, and the failure's time kept in `fenced_until`. The
    publication also parks with it, unsent, a delivery it withholds
    (`PURGED_NOT_PUBLISHED`): a claim that takes that one again answers it withheld."""
    await pg.execute(
        "UPDATE loom.knowledge_deliveries SET attempts = attempts + 1, last_error = $6, "
        # Parked: the send that failed started before now, so the insert bound from now
        # covers it (`pg.LEASE_LEFT_S`).
        "fenced_until = CASE WHEN $7 THEN LEAST(lease_until, now()) ELSE fenced_until END, "
        "lease_until = CASE WHEN $7 THEN 'infinity'::timestamptz ELSE lease_until END "
        "WHERE org = $1 AND namespace = $2 AND source_uri = $3 AND version = $4 "
        "AND lease_token = $5",
        delivery.org,
        delivery.namespace,
        delivery.source_uri,
        delivery.version,
        delivery.token,
        error[:2000],
        park,
    )


async def release(deliveries: Sequence[Delivery]) -> None:
    """Claims a pass did not publish, ClickHouse refusing nothing: due again at once,
    with no attempt counted."""
    if not deliveries:
        return
    await pg.execute(
        "UPDATE loom.knowledge_deliveries d SET lease_until = now() "
        "FROM unnest($1::text[], $2::text[], $3::text[], $4::bigint[], $5::bigint[]) "
        "AS k(org, namespace, source_uri, version, token) "
        "WHERE (d.org, d.namespace, d.source_uri, d.version, d.lease_token) "
        "= (k.org, k.namespace, k.source_uri, k.version, k.token)",
        [d.org for d in deliveries],
        [d.namespace for d in deliveries],
        [d.source_uri for d in deliveries],
        [d.version for d in deliveries],
        [d.token for d in deliveries],
    )


async def owed_originals(org: str, namespace: str) -> set[str]:
    """The originals and extraction artifacts the live documents of the namespace's
    unpublished commits name (owed or parked deliveries; a tombstone or an erased
    original needs none), and the originals its open ingestion jobs name, each the file it
    was uploaded with, the transcript it reads and the artifact it stored: their ClickHouse
    rows may not have landed, so the originals sweep, which reads ClickHouse, may not see
    them named."""
    if pg.unstorable([org, namespace]):
        return set()  # no delivery or job holds what Postgres cannot store
    rows = await pg.fetch(
        f"SELECT sha FROM loom.knowledge_deliveries, {OWED_SHAS} AS sha "
        f"WHERE org = $1 AND namespace = $2 AND {NEEDS_ORIGINAL} "
        f"UNION SELECT sha FROM loom.knowledge_jobs, {JOB_SHAS} AS sha "
        f"WHERE org = $1 AND namespace = $2 AND {OPEN_JOB}",
        org,
        namespace,
    )
    return {str(r["sha"]) for r in rows}


async def unpublished(org: str, namespace: str) -> tuple[int, int]:
    """The namespace's commits whose publication has not finished: (owed, parked), owed
    ones still within a publisher's lease or due for the delivery worker, parked ones
    that ClickHouse kept refusing, a reconcile holds or a publication withheld. A
    delivery whose row landed but whose older chunk versions are not retired yet counts
    too."""
    if pg.unstorable([org, namespace]):
        return 0, 0  # no delivery holds what Postgres cannot store
    row = await pg.fetchrow(
        "SELECT count(*) FILTER (WHERE lease_until <> 'infinity') AS owed, "
        "count(*) FILTER (WHERE lease_until = 'infinity') AS parked "
        "FROM loom.knowledge_deliveries WHERE org = $1 AND namespace = $2 AND NOT settled",
        org,
        namespace,
    )
    return int(row["owed"]), int(row["parked"])


async def owed_ending(org: str, namespace: str, suffix: str) -> Literal["parked", "owed", ""]:
    """`parked` when a delivery of a source whose address ends in `suffix` is parked,
    else `owed` when one is still owed, else ""."""
    if pg.unstorable([org, namespace, suffix]):
        return ""  # no delivery holds what Postgres cannot store
    row = await pg.fetchrow(
        "SELECT bool_or(lease_until = 'infinity') AS parked, count(*) > 0 AS owed "
        "FROM loom.knowledge_deliveries WHERE org = $1 AND namespace = $2 "
        "AND NOT settled AND right(source_uri, length($3)) = $3",
        org,
        namespace,
        suffix,
    )
    return "parked" if row["parked"] else "owed" if row["owed"] else ""


# The newest commits `actor` ($3) wrote whose own delivery is owed or parked. The head
# decides, so an older delivery under a newer head is not named. Each match reads its
# head's whole row for the actor, so a caller's bound also bounds the text read.
#
# The statement's shape, not the planner's row estimates, sets the order of the read and
# keeps it off the owed queue's index: the deliveries of one range of addresses (`span`),
# then the head at each one's address. Which index that leads with `org` serves each scan
# is still priced.
# - The head is a LATERAL subquery that its LIMIT keeps apart from the join, so no plan
#   walks the namespace's heads and looks for a delivery of each.
# - `settled` is tested in that subquery and never on the delivery scan, so the owed
#   queue's partial index cannot serve the scan: it holds every tenant's owed deliveries,
#   and statistics taken while nothing was owed price it as empty.
# - The organization is bound through a scalar subquery, so the planner prices it as the
#   average organization. Priced as one its statistics never saw, every index of the
#   table costs one row, and `knowledge_deliveries_by_user` reads the organization's
#   deliveries.
def _owed_heads(span: str, *, tombstones: bool) -> str:
    live = "" if tombstones else "AND NOT h.deleted "
    return (
        "SELECT d.source_uri FROM loom.knowledge_deliveries d CROSS JOIN LATERAL "
        f"(SELECT FROM loom.knowledge_heads h WHERE NOT d.settled {live}"
        "AND h.org = d.org AND h.namespace = d.namespace AND h.source_uri = d.source_uri "
        "AND h.version = d.version AND h.row->>'actor' = $3 LIMIT 1) h "
        f"WHERE d.org = (SELECT $1::text) AND d.namespace = $2 AND {span} ORDER BY d.source_uri"
    )


async def owed_heads(
    org: str,
    namespace: str,
    prefix: str,
    actor: str,
    after: str,
    limit: int,
    *,
    tombstones: bool,
) -> list[str]:
    """The addresses under `prefix` and past `after`, in order and at most `limit`, whose
    head `actor` wrote and whose head's own delivery is owed or parked: live heads only,
    or tombstones too. Reads the deliveries of that range of addresses, in order until
    the limit, and for each the head at its address (`_owed_heads`)."""
    if pg.unstorable([org, namespace, prefix, after]):
        return []  # no delivery holds what Postgres cannot store
    span = "d.source_uri >= $4 AND d.source_uri < $5 AND d.source_uri > $6"
    rows = await pg.fetch(
        f"{_owed_heads(span, tombstones=tombstones)} LIMIT $7",
        org,
        namespace,
        actor,
        prefix,
        _past(prefix),
        after,
        limit,
    )
    return [str(r["source_uri"]) for r in rows]


def _past(prefix: str) -> str:
    """The end of the range of addresses under `prefix`: the columns compare bytewise
    (COLLATE "C"), so it is the prefix with its last character, always ':', raised by
    one."""
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


async def owed_prefixes(org: str, namespace: str, prefixes: list[str], actor: str) -> set[str]:
    """Which of `prefixes` hold an address whose live head `actor` wrote and whose head's
    own delivery is owed or parked (`owed_heads`), in one statement: for each prefix the
    deliveries of its range of addresses, in order until the first such head."""
    if pg.unstorable([org, namespace]):
        return set()
    prefixes = sorted({p for p in prefixes if not pg.unstorable(p)})
    if not prefixes:
        return set()
    span = "d.source_uri >= r.lo AND d.source_uri < r.hi"
    rows = await pg.fetch(
        "SELECT r.lo FROM unnest($4::text[], $5::text[]) AS r(lo, hi) "
        f"CROSS JOIN LATERAL ({_owed_heads(span, tombstones=False)} LIMIT 1) o",
        org,
        namespace,
        actor,
        prefixes,
        [_past(p) for p in prefixes],
    )
    return {str(r["lo"]) for r in rows}


async def owed_heads_in(org: str, namespace: str, *, limit: int) -> list[tuple[str, int, bool]]:
    """(address, revision, deleted) of the namespace's heads, live and tombstone, any
    writer, whose own delivery is owed or parked, in address order and at most `limit`:
    the deliveries in primary-key order, and for each the head at its address."""
    if pg.unstorable([org, namespace]):
        return []
    rows = await pg.fetch(
        "SELECT d.source_uri, h.revision, h.deleted FROM loom.knowledge_deliveries d "
        "CROSS JOIN LATERAL (SELECT h.revision, h.deleted FROM loom.knowledge_heads h "
        "WHERE NOT d.settled AND h.org = d.org AND h.namespace = d.namespace "
        "AND h.source_uri = d.source_uri AND h.version = d.version LIMIT 1) h "
        "WHERE d.org = (SELECT $1::text) AND d.namespace = $2 ORDER BY d.source_uri LIMIT $3",
        org,
        namespace,
        limit,
    )
    return [(str(r["source_uri"]), int(r["revision"]), bool(r["deleted"])) for r in rows]


async def owed_heads_at(org: str, namespace: str, uris: list[str], actor: str) -> list[str]:
    """Which of `uris`, in address order, have a live head `actor` wrote whose own
    delivery is owed or parked (`owed_heads`). Reads deliveries from the first of the
    addresses to the last at most, and for each the head at its address."""
    if pg.unstorable([org, namespace]):
        return []
    # No delivery holds an address Postgres cannot store. Python orders text by code
    # point, which is the columns' bytewise order, so the list's ends bound the scan.
    uris = sorted({uri for uri in uris if not pg.unstorable(uri)})
    if not uris:
        return []
    span = "d.source_uri = ANY($4::text[]) AND d.source_uri >= $5 AND d.source_uri <= $6"
    rows = await pg.fetch(
        _owed_heads(span, tombstones=False),
        org,
        namespace,
        actor,
        uris,
        uris[0],
        uris[-1],
    )
    return [str(r["source_uri"]) for r in rows]


async def backlog(cap: int) -> pg_pipeline.Backlog:
    """The knowledge deliveries owed, for the pipeline gauges: not parked (up to `cap`),
    parked, and the age of the oldest owed one by its head's commit."""
    row = await pg.fetchrow(
        "SELECT (SELECT count(*) FROM (SELECT 1 FROM loom.knowledge_deliveries "
        "  WHERE NOT settled AND lease_until < 'infinity' LIMIT $1) p) AS pending, "
        "(SELECT count(*) FROM (SELECT 1 FROM loom.knowledge_deliveries "
        "  WHERE lease_until = 'infinity' AND NOT settled LIMIT $1) k) AS parked, "
        "(SELECT extract(epoch FROM clock_timestamp() - min(h.committed_at)) "
        "  FROM (SELECT org, namespace, source_uri FROM loom.knowledge_deliveries "
        "    WHERE NOT settled AND lease_until < 'infinity' ORDER BY lease_until LIMIT $1) d "
        "  JOIN loom.knowledge_heads h USING (org, namespace, source_uri)) AS oldest",
        cap + 1,  # one past the cap says the count stopped
    )
    return pg_pipeline.backlog_from(row, cap)


async def parked_count() -> int:
    """Parked deliveries: documents committed in Postgres that ClickHouse kept refusing,
    a reconcile holds or a publication withheld; an operator reads `last_error`."""
    return int(
        await pg.fetchval(
            "SELECT count(*) FROM loom.knowledge_deliveries "
            "WHERE lease_until = 'infinity' AND NOT settled"  # the queue's index
        )
    )


async def sweep_erasure_evidence(
    limit: int, after: datetime | None = None
) -> tuple[int, datetime | None]:
    """Delete up to `limit` erased documents' ids older than LOOM_PG_ERASURE_EVIDENCE_HOURS,
    oldest first from `after` (the retention worker's cursor). Returns how many, and the
    latest erasure time deleted. Leader-only: fenced by the workers election's term."""
    row = await pg.fetchrow(
        "WITH gone AS (DELETE FROM loom.erased_documents WHERE ctid IN ("
        "  SELECT ctid FROM loom.erased_documents "
        "  WHERE erased_at < now() - make_interval(hours => $1) "
        "  AND erased_at >= coalesce($3::timestamptz, '-infinity') "
        f"  AND {election_fence.fence(4, 5)} "
        "  ORDER BY erased_at LIMIT $2 FOR UPDATE SKIP LOCKED) RETURNING erased_at) "
        "SELECT count(*), max(erased_at) FROM gone",
        settings.pg_erasure_evidence_hours,
        limit,
        after,
        *election_fence.fence_args(),
    )
    return int(row[0]), row[1]


async def erasure_evidence_age(after: datetime | None = None) -> float:
    """Seconds since the first id `sweep_erasure_evidence` would delete from `after`
    passed its hours; 0 for none."""
    age = await pg.fetchval(
        "SELECT extract(epoch FROM now() - erased_at - make_interval(hours => $1)) "
        "FROM loom.erased_documents WHERE erased_at < now() - make_interval(hours => $1) "
        "AND erased_at >= coalesce($2::timestamptz, '-infinity') ORDER BY erased_at LIMIT 1",
        settings.pg_erasure_evidence_hours,
        after,
    )
    return float(age or 0)


# A settled delivery whose lease is older than the insert bound ($1): no request it
# replaced can still land a row. From the cursor ($2) on.
_SETTLED = (
    "settled AND lease_until < now() - make_interval(secs => $1) "
    "AND lease_until >= coalesce($2::timestamptz, '-infinity')"
)


async def sweep_settled(limit: int, after: datetime | None = None) -> tuple[int, datetime | None]:
    """Delete up to `limit` settled deliveries (`complete`) past the insert bound, oldest
    lease first from `after` (the retention worker's cursor). Returns how many, and the
    latest lease deleted. Leader-only: fenced by the workers election's term."""
    row = await pg.fetchrow(
        "WITH gone AS (DELETE FROM loom.knowledge_deliveries WHERE ctid IN ("
        f"  SELECT ctid FROM loom.knowledge_deliveries WHERE {_SETTLED} "
        f"  AND {election_fence.fence(4, 5)} "
        "  ORDER BY lease_until LIMIT $3 FOR UPDATE SKIP LOCKED) RETURNING lease_until) "
        "SELECT count(*), max(lease_until) FROM gone",
        pg.insert_bound_s(),
        after,
        limit,
        *election_fence.fence_args(),
    )
    return int(row[0]), row[1]


async def settled_age(after: datetime | None = None) -> float:
    """Seconds since the first delivery `sweep_settled` would delete from `after` passed
    the insert bound; 0 for none."""
    age = await pg.fetchval(
        "SELECT extract(epoch FROM now() - lease_until - make_interval(secs => $1)) "
        f"FROM loom.knowledge_deliveries WHERE {_SETTLED} ORDER BY lease_until LIMIT 1",
        pg.insert_bound_s(),
        after,
    )
    return float(age or 0)


# The take-backs of a namespace this process is sending: they wait for one Postgres lock, so
# they take turns on one lock here and hold one short place. Each waiter keeps a reference
# to the lock, so its entry goes with the last waiter.
_taking_back: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


@asynccontextmanager
async def _take_back_turn(org: str, namespace: str) -> AsyncIterator[None]:
    """This process's turn to take a commit of the namespace back, waited for until the
    request's write deadline (504 past it)."""
    lock = _taking_back.setdefault((org, namespace), asyncio.Lock())
    try:
        await asyncio.wait_for(lock.acquire(), write_deadline.left_s())
    except TimeoutError:
        raise write_deadline.refusal("a Postgres commit") from None
    try:
        yield
    finally:
        lock.release()


async def _lock_alone_until_deadline(conn: Any, org: str, namespace: str) -> None:
    """The namespace's document lock alone, waited for until the request's write deadline
    (504 past it)."""
    try:
        await conn.execute(
            f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})",
            org,
            namespace,
            timeout=write_deadline.left_s(),
        )
    except TimeoutError:
        raise write_deadline.refusal("a Postgres commit") from None


async def drop_version(org: str, namespace: str, source_uri: str, version: int) -> list[float]:
    """Delete the source's head while it is `version`, and that version's delivery: a commit
    its writer takes back. Returns the seconds left on the deleted delivery's lease
    (`pg.LEASE_LEFT_S`), which the writer waits out before it cleans ClickHouse: a holder of
    it may still land the row. Errors answer as `pg.transaction`'s do.

    It holds the namespace's document lock alone, as it may delete the source's key
    (`DROP_KEYS`), and waits for it on a short session, one take-back of the namespace at a
    time in this process, until the request's write deadline (504 past it):
    docs/operations/postgres.md says why."""
    with pg.background_waits():
        async with _take_back_turn(org, namespace), pg.dedicated() as conn:
            committing = False
            try:
                async with conn.transaction():
                    await _lock_alone_until_deadline(conn, org, namespace)
                    live = await conn.fetchval(
                        "DELETE FROM loom.knowledge_heads WHERE org = $1 AND namespace = $2 "
                        "AND source_uri = $3 AND version = $4 RETURNING NOT deleted",
                        org,
                        namespace,
                        source_uri,
                        version,
                    )
                    left = await conn.fetch(
                        "DELETE FROM loom.knowledge_deliveries d WHERE org = $1 "
                        "AND namespace = $2 AND source_uri = $3 AND version = $4 "
                        f"RETURNING {pg.LEASE_LEFT_S} AS left_s",
                        org,
                        namespace,
                        source_uri,
                        version,
                    )
                    dropped = False
                    if live is not None or left:
                        # With the copies sealed under the key: a takeover's publication may
                        # have copied the version taken back.
                        dropped = bool(
                            await conn.fetchval(DROP_KEYS, org, [namespace], [source_uri])
                        )
                    if live:
                        await usage_counts.apply(conn, org, org_quota.DOCUMENTS, -1, key=source_uri)
                    if dropped:
                        # Last, so the org's retirement row is held only to the commit.
                        await content_keys.mark_deleted(conn, org)
                    write_deadline.check("a Postgres commit")
                    committing = True
            except Exception as e:
                pg.raise_if_unavailable_on(conn, e, committing=committing)
                raise
    return [float(r["left_s"]) for r in left]


async def publication_may_land(org: str, namespace: str, source_uri: str) -> bool:
    """Whether a publication of the source may still land in ClickHouse: a delivery is
    owed, or one the worker took over and settled is within the insert bound of its
    lease, so the request it replaced may still be sending."""
    return bool(
        await pg.fetchval(
            "SELECT EXISTS (SELECT 1 FROM loom.knowledge_deliveries WHERE org = $1 "
            "AND namespace = $2 AND source_uri = $3 AND (NOT settled "
            "OR lease_until > now() - make_interval(secs => $4)))",
            org,
            namespace,
            source_uri,
            pg.insert_bound_s(),
        )
    )


def _hold(where: str, texts: int, mark: int, withheld: int) -> str:
    """Owe again each head `where` selects (`h`), held parked and marked (parameter
    `mark`), merged into the delivery of its version when one is still there, owed or
    settled, unless that delivery carries `PURGED_NOT_PUBLISHED` (parameter `withheld`),
    which is left as it is. Otherwise its version's newest published copy supplies the
    text, sealed, and the head every other field (`texts`, the `TEXT_KEYS` parameter), so
    what was changed in place since the publication (a name a user erasure rewrote, an
    erased original) is published as the head holds it. A head with neither is not held:
    its publication is older than the restore horizon (`uncovered`)."""
    return (
        "INSERT INTO loom.knowledge_deliveries AS d (org, namespace, source_uri, version, "
        "user_id, row, targets, lease_until, fenced_until, last_error) "
        "SELECT h.org, h.namespace, h.source_uri, h.version, h.user_id, "
        f"COALESCE(o.row, c.row || (h.row - ${texts}::text[])), "
        f"{DOCUMENT_ROW | RETIRE_OLDER}, 'infinity', now(), ${mark} "
        "FROM loom.knowledge_heads h "
        "LEFT JOIN LATERAL (SELECT o.row FROM loom.knowledge_deliveries o "
        "WHERE (o.org, o.namespace, o.source_uri, o.version) "
        "= (h.org, h.namespace, h.source_uri, h.version)) o ON true "
        # A copy is published after its head's commit: every hourly partition before that
        # is pruned.
        "LEFT JOIN LATERAL (SELECT c.row FROM loom.knowledge_published c "
        "WHERE (c.org, c.namespace, c.source_uri, c.version) "
        "= (h.org, h.namespace, h.source_uri, h.version) AND c.published_at >= h.committed_at "
        "ORDER BY c.published_at DESC LIMIT 1) c ON true "
        f"WHERE {where} AND (o.row IS NOT NULL OR c.row IS NOT NULL) "
        "ON CONFLICT (org, namespace, source_uri, version) DO UPDATE SET "
        "targets = d.targets | EXCLUDED.targets, lease_until = 'infinity', "
        "fenced_until = GREATEST(d.fenced_until, now()), last_error = EXCLUDED.last_error, "
        f"settled = false, attempts = 0 WHERE d.last_error <> ${withheld}"
    )


async def hold_for_republish(
    after: datetime, leave_out: Sequence[tuple[str, str, str]] = ()
) -> int:
    """Owe again every head committed after `after` (its row, and the retirement of the
    older versions a restored ClickHouse may serve), as deliveries held parked and marked
    `pg_lease.HELD_BY_RECONCILE` (`_hold`). A head of `leave_out` (org, namespace,
    source_uri) is not owed, and a delivery of a head's version that carries
    `PURGED_NOT_PUBLISHED` is left as it is and not counted. Returns how many."""
    done = await pg.execute(
        _hold(
            "h.committed_at > $1 AND NOT EXISTS (SELECT 1 FROM unnest($4::text[], $5::text[], "
            "$6::text[]) AS k(org, namespace, source_uri) WHERE k.org = h.org "
            "AND k.namespace = h.namespace AND k.source_uri = h.source_uri)",
            2,
            3,
            7,
        ),
        after,
        list(TEXT_KEYS),
        pg_lease.HELD_BY_RECONCILE,
        [k[0] for k in leave_out],
        [k[1] for k in leave_out],
        [k[2] for k in leave_out],
        PURGED_NOT_PUBLISHED,
    )
    return int(done.split()[-1])


async def head_page(
    after: tuple[str, str, str] | None, limit: int, *, committed_after: datetime | None = None
) -> list[dict[str, Any]]:
    """Up to `limit` heads, deleted ones included, in key order after `after` (org,
    namespace, source_uri): each one's key and version. With `committed_after`, only the
    heads committed after it, as `hold_for_republish` selects them."""
    args: list[Any] = [limit]
    terms: list[str] = []
    if after is not None:
        args += list(after)
        terms.append("(org, namespace, source_uri) > ($2, $3, $4)")
    if committed_after is not None:
        args.append(committed_after)
        terms.append(f"committed_at > ${len(args)}")
    where = f"WHERE {' AND '.join(terms)}" if terms else ""
    rows = await pg.fetch(
        f"SELECT org, namespace, source_uri, version FROM loom.knowledge_heads {where} "
        "ORDER BY org, namespace, source_uri LIMIT $1",
        *args,
    )
    return [dict(r) for r in rows]


_KEYS = "unnest($1::text[], $2::text[], $3::text[]) AS k(org, namespace, source_uri)"


async def hold_heads(keys: Sequence[tuple[str, str, str]]) -> int:
    """Owe these heads again, as `hold_for_republish` does for a window: a delivery
    that carries `PURGED_NOT_PUBLISHED` is left as it is and not counted."""
    if not keys:
        return 0
    done = await pg.execute(
        _hold(f"(h.org, h.namespace, h.source_uri) IN (SELECT * FROM {_KEYS})", 4, 5, 6),
        [k[0] for k in keys],
        [k[1] for k in keys],
        [k[2] for k in keys],
        list(TEXT_KEYS),
        pg_lease.HELD_BY_RECONCILE,
        PURGED_NOT_PUBLISHED,
    )
    return int(done.split()[-1])


class Uncovered(NamedTuple):
    """A head a hold leaves: no delivery of its version and no published copy of it, so
    its publication is older than the restore horizon."""

    org: str
    namespace: str
    source_uri: str
    version: int
    user_id: str
    deleted: bool


# The same test as `_hold`'s, so it reads alike before a hold (a dry run) and after one.
_UNCOVERED = (
    "SELECT h.org, h.namespace, h.source_uri, h.version, h.user_id, h.deleted "
    "FROM loom.knowledge_heads h WHERE {where} AND NOT EXISTS (SELECT 1 "
    "FROM loom.knowledge_deliveries d WHERE (d.org, d.namespace, d.source_uri, d.version) "
    "= (h.org, h.namespace, h.source_uri, h.version)) AND NOT EXISTS (SELECT 1 "
    "FROM loom.knowledge_published c WHERE (c.org, c.namespace, c.source_uri, c.version) "
    "= (h.org, h.namespace, h.source_uri, h.version) AND c.published_at >= h.committed_at) "
    "ORDER BY h.org, h.namespace, h.source_uri"
)


async def uncovered_since(after: datetime) -> list[Uncovered]:
    """The heads committed after `after` that `hold_for_republish` leaves."""
    rows = await pg.fetch(_UNCOVERED.format(where="h.committed_at > $1"), after)
    return [Uncovered(**dict(r)) for r in rows]


async def uncovered_of(keys: Sequence[tuple[str, str, str]]) -> list[Uncovered]:
    """Which of these heads `hold_heads` leaves."""
    if not keys:
        return []
    rows = await pg.fetch(
        _UNCOVERED.format(where=f"(h.org, h.namespace, h.source_uri) IN (SELECT * FROM {_KEYS})"),
        [k[0] for k in keys],
        [k[1] for k in keys],
        [k[2] for k in keys],
    )
    return [Uncovered(**dict(r)) for r in rows]


# A tombstone published again with no text: every text column empty.
_NO_TEXT = {
    "content": "",
    "description": "",
    "hidden_json": "",
    "hidden_visible": [],
    "hidden_reviewed": [],
    "change_note": "",
}
_HOLD_ROW = (
    "INSERT INTO loom.knowledge_deliveries (org, namespace, source_uri, version, user_id, row, "
    "targets, lease_until, fenced_until, last_error) "
    f"VALUES ($1, $2, $3, $4, $5, $6::jsonb, {DOCUMENT_ROW | RETIRE_OLDER}, 'infinity', now(), "
    "$7) ON CONFLICT (org, namespace, source_uri, version) DO NOTHING"
)


async def hold_tombstones(org: str, namespace: str, held: Mapping[str, int]) -> int:
    """Owe again, held as `hold_for_republish` holds, each tombstone head of `held` (source
    -> the version its caller read) still at that version with no delivery of it: its row
    as the head holds it with every text column empty, sealed under the source's key. Its
    publication keeps the document deleted and retires the chunks a restored ClickHouse
    serves, and no text past the restore horizon comes back (`knowledge.restore` answers
    `not_restorable` for it). How many it held."""
    uris = sorted(u for u in held if not pg.unstorable(u))
    if not uris or pg.unstorable([org, namespace]):
        return 0
    async with pg.transaction() as conn:
        await conn.execute(
            f"SELECT pg_advisory_xact_lock_shared({pg.KNOWLEDGE_LOCK_KEY})", org, namespace
        )
        locked = await conn.fetch(
            "SELECT h.source_uri, h.version, h.user_id, h.row FROM loom.knowledge_heads h "
            "WHERE h.org = $1 AND h.namespace = $2 AND h.source_uri = ANY($3::text[]) "
            "AND h.deleted AND NOT EXISTS (SELECT 1 FROM loom.knowledge_deliveries d "
            "WHERE (d.org, d.namespace, d.source_uri, d.version) "
            f"= (h.org, h.namespace, h.source_uri, h.version)) {_KEY_ORDER} FOR UPDATE",
            org,
            namespace,
            uris,
        )
        at = [r for r in locked if int(r["version"]) == int(held[str(r["source_uri"])])]
        keys = await content_keys.keys_for(
            conn, [source_key_ref(org, namespace, str(r["source_uri"])) for r in at]
        )
        for r in at:
            uri = str(r["source_uri"])
            row = {**dict(r["row"]), **_NO_TEXT}
            row.pop(CONTENT_BYTES, None)
            await conn.execute(
                _HOLD_ROW,
                org,
                namespace,
                uri,
                int(r["version"]),
                str(r["user_id"]),
                seal_document(row, keys[source_key_ref(org, namespace, uri)]),
                pg_lease.HELD_BY_RECONCILE,
            )
    return len(at)


# A row's doc_ids the erasure evidence names, of those given ($3).
_ERASED_IDS = (
    "SELECT doc_id FROM loom.erased_documents WHERE org = $1 AND namespace = $2 "
    "AND doc_id = ANY($3::text[]) AND erased_at > now() - make_interval(hours => $4)"
)
# A head moved onto ClickHouse's row: no chunks recorded, so it serves every chunk of its
# revision (`server/knowledge/domain/serving.py`).
_FOLLOW_HEAD = (
    "UPDATE loom.knowledge_heads SET version = $4, revision = $5, deleted = $6, "
    "user_id = $7, row = $8::jsonb, committed_at = $9, chunks_revision = NULL, "
    "chunks_version = NULL WHERE org = $1 AND namespace = $2 AND source_uri = $3"
)
_INSERT_COPY = (
    f"INSERT INTO loom.knowledge_published ({_COPY_COLUMNS}) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)"
)


def _copy_row(stored: Mapping[str, Any]) -> dict[str, Any]:
    """What a published copy keeps of the stored row `stored`: its text keys."""
    return {k: stored[k] for k in TEXT_KEYS if k in stored}


async def follow_clickhouse(
    org: str, namespace: str, rows: Mapping[str, tuple[int, Mapping[str, Any]]]
) -> set[str]:
    """Point each head at `rows[source][1]`, ClickHouse's newest row of its source, while
    the head is still at the version `rows[source][0]` its caller read: a newer row after a
    Postgres restore, an older one past the restore horizon. The head then owes nothing:
    its commit time is the row's version, as `authority_mover.knowledge_head` writes one,
    and no chunks are recorded. The row's text is kept for the restore horizon, as a
    publication keeps it. A row whose `doc_id` the erasure evidence names is left. Locks as
    a commit does and waits for them within `pg.bound_lock_waits`: past that, nothing moves,
    for a later read or run. The sources it moved."""
    import asyncpg

    uris = sorted(u for u in rows if not pg.unstorable(u))
    if not uris or pg.unstorable([org, namespace]):
        return set()
    encoded = {u: encode_row(rows[u][1]) for u in uris}
    moved: set[str] = set()
    async with pg.transaction() as conn:
        await pg.bound_lock_waits(conn)
        try:
            # A savepoint, which a wait past the bound ends alone.
            async with conn.transaction():
                await conn.execute(
                    f"SELECT pg_advisory_xact_lock_shared({pg.KNOWLEDGE_LOCK_KEY})",
                    org,
                    namespace,
                )
                locked = await conn.fetch(_LOCK_HEADS, org, namespace, uris)
                erased = {
                    str(r["doc_id"])
                    for r in await conn.fetch(
                        _ERASED_IDS,
                        org,
                        namespace,
                        [str(encoded[u].get("doc_id") or "") for u in uris],
                        settings.pg_erasure_evidence_hours,
                    )
                }
                at = [
                    r
                    for r in locked
                    if int(r["version"]) == int(rows[r["source_uri"]][0])
                    and str(encoded[r["source_uri"]].get("doc_id") or "") not in erased
                ]
                keys = await content_keys.keys_for(
                    conn, [source_key_ref(org, namespace, r["source_uri"]) for r in at]
                )
                delta = 0
                for r in at:
                    uri, row = str(r["source_uri"]), encoded[r["source_uri"]]
                    stored = seal_document(row, keys[source_key_ref(org, namespace, uri)])
                    version, revision = int(row["version"]), int(row.get("revision") or 0)
                    user_id = str(row.get("user_id") or "-")
                    live = row.get("superseded_at") is None
                    await conn.execute(
                        _FOLLOW_HEAD,
                        org,
                        namespace,
                        uri,
                        version,
                        revision,
                        not live,
                        user_id,
                        slim_head(stored),
                        bound_time(version),
                    )
                    await conn.execute(
                        _INSERT_COPY,
                        org,
                        namespace,
                        uri,
                        version,
                        user_id,
                        revision,
                        str(row.get("doc_id") or ""),
                        _copy_row(stored),
                    )
                    delta += int(live) - int(not r["deleted"])
                    moved.add(uri)
                # Last, so the counter row is the last lock taken and held only to the commit.
                # Admitted whatever the org holds: ClickHouse serves the document already.
                with org_quota.retiring(max(delta, 0)):
                    await usage_counts.apply(conn, org, org_quota.DOCUMENTS, delta, key=uris[0])
        except asyncpg.exceptions.LockNotAvailableError:
            return set()
    return moved


# ---- the upgrade's one-time copy of the texts heads held -------------------------------


async def text_page(after: tuple[str, ...] | None, limit: int) -> list[dict[str, Any]]:
    """The keys of up to `limit` heads in key order after `after` (org, namespace,
    source_uri), each with its stored row's size: `pg_column_size` reads a large row's TOAST
    pointer, not the row, so the page reads no text."""
    args: list[Any] = [limit]
    where = ""
    if after is not None:
        args += list(after)
        where = "WHERE (org, namespace, source_uri) > ($2, $3, $4)"
    rows = await pg.fetch(
        "SELECT org, namespace, source_uri, pg_column_size(row) AS size "
        f"FROM loom.knowledge_heads {where} {_KEY_ORDER} LIMIT $1",
        *args,
    )
    return [dict(r) for r in rows]


async def copy_texts(conn: Any, keys: Sequence[tuple[str, str, str]], keep: timedelta) -> int:
    """For these heads, in the transaction `conn` holds: keep the text of each committed
    within `keep` (the restore horizon) whose version owes ClickHouse nothing, sealed, as
    its publication's copy (`loom.knowledge_published`), then store every one of them
    without its text (`slim_head`). A head stored plain, as an earlier build or the
    authority copy stored it, is sealed under its source's key, made here under its
    namespace's document lock as a commit makes it; one stored sealed is copied as it is.
    A head that holds no text is passed over, so a page run again copies nothing twice. A
    head with an owed delivery gets its copy at that delivery's publication. How many it
    copied."""
    if not keys:
        return 0
    for org, namespace in sorted({(k[0], k[1]) for k in keys}):
        await conn.execute(
            f"SELECT pg_advisory_xact_lock_shared({pg.KNOWLEDGE_LOCK_KEY})", org, namespace
        )
    heads = await conn.fetch(
        "SELECT h.org, h.namespace, h.source_uri, h.version, h.user_id, h.revision, h.row, "
        "h.committed_at > now() - $4::interval AS recent, EXISTS (SELECT 1 "
        "FROM loom.knowledge_deliveries d WHERE (d.org, d.namespace, d.source_uri, d.version) "
        "= (h.org, h.namespace, h.source_uri, h.version) AND NOT d.settled) AS owed "
        f"FROM loom.knowledge_heads h WHERE (h.org, h.namespace, h.source_uri) IN "
        f"(SELECT * FROM {_KEYS}) AND h.row ?| $5::text[] "
        "ORDER BY h.org, h.namespace, h.source_uri FOR UPDATE",
        [k[0] for k in keys],
        [k[1] for k in keys],
        [k[2] for k in keys],
        keep,
        list(TEXT_KEYS),
    )
    copied = [h for h in heads if h["recent"] and not h["owed"]]
    refs = [key_ref(h) for h in copied if SEALED not in h["row"]]
    made = await content_keys.keys_for(conn, refs)
    for h in copied:
        row = dict(h["row"])
        stored = row if SEALED in row else seal_document(row, made[key_ref(h)])
        await conn.execute(
            _INSERT_COPY,
            h["org"],
            h["namespace"],
            h["source_uri"],
            int(h["version"]),
            str(h["user_id"]),
            int(h["revision"]),
            str(row.get("doc_id") or ""),
            _copy_row(stored),
        )
    if heads:
        await conn.execute(
            "UPDATE loom.knowledge_heads h SET row = s.row "
            "FROM unnest($1::text[], $2::text[], $3::text[], $4::jsonb[]) "
            "AS s(org, namespace, source_uri, row) "
            "WHERE (h.org, h.namespace, h.source_uri) = (s.org, s.namespace, s.source_uri)",
            [h["org"] for h in heads],
            [h["namespace"] for h in heads],
            [h["source_uri"] for h in heads],
            [slim_head(h["row"]) for h in heads],
        )
    return len(copied)


async def held_sources() -> list[dict[str, Any]]:
    """(org, namespace, source_uri, uploaded, original_filename) of each live head
    `hold_for_republish` and `hold_heads` hold, `uploaded` for a file knowledge.ingest
    stored: a deleted one has no chunks to build again."""
    rows = await pg.fetch(
        "SELECT DISTINCT d.org, d.namespace, d.source_uri, "
        "COALESCE(h.row->>'artifact_sha256', '') <> '' AS uploaded, "
        "COALESCE(h.row->>'original_filename', '') AS original_filename "
        "FROM loom.knowledge_deliveries d "
        "JOIN loom.knowledge_heads h USING (org, namespace, source_uri) "
        "WHERE d.lease_until = 'infinity' AND d.last_error = $1 AND NOT h.deleted "
        "ORDER BY d.org, d.namespace, d.source_uri",
        pg_lease.HELD_BY_RECONCILE,
    )
    return [dict(r) for r in rows]


async def release_held() -> int:
    """Make every delivery marked `HELD_BY_RECONCILE` due now (`hold_for_republish`'s and
    the heads-behind hold's); returns how many."""
    done = await pg.execute(
        "UPDATE loom.knowledge_deliveries SET lease_until = now(), last_error = '' "
        "WHERE lease_until = 'infinity' AND last_error = $1",
        pg_lease.HELD_BY_RECONCILE,
    )
    return int(done.split()[-1])


# The document id a head carries, as a removal record names it: the zero UUID for a
# document stored without one.
_HEAD_DOC = f"COALESCE(NULLIF(h.row->>'doc_id', ''), '{NIL_DOC_ID}')"


async def purged_heads(
    org: str, namespace: str, purged: Sequence[tuple[str, str, int, datetime]]
) -> dict[str, tuple[int, bool, bool]]:
    """The heads, live or deleted, each one a purged record matches, for the records
    `purged` (address, document id, the version of the head the removal read or 0 for a
    record that holds none, when the privacy removal record entered state `purged`), as
    source to (version, named, timed). A head is answered when it carries the document
    id a record names at its address, or was committed before a record of its address
    entered the state: each text write of the removed document stored another id.
    `named` for a head that is the purged document's whatever ClickHouse holds: it
    carries the id a record names, or it was committed before a record entered the state
    and stands at or below the version that record holds, so, while the address kept a
    head, it is the head the removal read or an earlier text. `timed` for a head
    committed before a record that holds no version entered the state: it is the purged
    document's unless ClickHouse holds a row of the address at or above its version, one
    the purge kept or a later write. An answered head that is neither was written above
    the version its record holds, after the removal's read, and is kept. A head written
    since the purge carries another id and was committed later, and is not answered,
    whatever its version. Postgres reads a head only at an address `purged` names."""
    if not purged:
        return {}
    rows = await pg.fetch(
        "SELECT h.source_uri, h.version, "
        f"bool_or({_HEAD_DOC} = p.doc_id "
        "OR (h.version <= p.below AND h.committed_at < p.purged_at)) AS named, "
        "bool_or(p.below = 0 AND h.committed_at < p.purged_at) AS timed "
        "FROM loom.knowledge_heads h "
        "JOIN unnest($3::text[], $4::text[], $5::bigint[], $6::timestamptz[]) "
        "AS p(source_uri, doc_id, below, purged_at) ON h.source_uri = p.source_uri "
        f"AND ({_HEAD_DOC} = p.doc_id OR h.committed_at < p.purged_at) "
        "WHERE h.org = $1 AND h.namespace = $2 GROUP BY h.source_uri, h.version",
        org,
        namespace,
        [uri for uri, _, _, _ in purged],
        [doc_id for _, doc_id, _, _ in purged],
        [below for _, _, below, _ in purged],
        [at for _, _, _, at in purged],
    )
    return {
        str(r["source_uri"]): (int(r["version"]), bool(r["named"]), bool(r["timed"])) for r in rows
    }


# The rows a source's key seals besides its head, which holds no text, each table with the
# columns of its primary key: the deliveries and the published copies.
_KEPT = (
    (DELIVERIES.table, DELIVERIES.key),
    (PUBLISHED, (*DELIVERIES.key, ("published_at", "timestamptz"))),
)
# How a rotation stores a row's sealed fields again, every other field kept.
_RESEALED = "row = t.row || s.sealed"


def _kept_rows(table: str, columns: tuple[tuple[str, str], ...]) -> str:
    """The rows of `loom.<table>` of the sources $3 of namespace $2 of org $1, locked in key
    order, each with its primary key's `columns` and its stored size (`pg_column_size` reads
    no document). A settle, which copies a delivery's row into a published copy, then waits
    and copies the row sealed again."""
    names = ", ".join(c for c, _ in columns)
    return (
        f"SELECT {names}, pg_column_size(row) AS size FROM loom.{table} "
        "WHERE org = $1 AND namespace = $2 AND source_uri = ANY($3::text[]) "
        f"ORDER BY {names} FOR UPDATE"
    )


async def rotate_keys(conn: Any, org: str, namespace: str, uris: Sequence[str]) -> int:
    """Rotate the content key of each source of `uris` that has one: a fresh key under the
    same id, in the transaction `conn` holds under the namespace's document lock held alone,
    which keeps every commit of the namespace out. The source's deliveries and published
    copies, locked and read under the old key, are sealed again under the new one, a page of
    up to `content_keys.PAGE_BYTES` stored at a time. A purge of older versions runs it for
    the sources it keeps rows of: the rows it deleted, left in freed pages, the WAL and base
    backups, open under no key once the org's next retirement passes, which the caller marks
    owed, last. Answers how many keys it rotated."""
    by_ref = {source_key_ref(org, namespace, u): u for u in uris}
    old = await content_keys.stored_keys(conn, by_ref)
    if not old:
        return 0
    held = sorted(by_ref[ref] for ref in old)
    kept = []
    for table, columns in _KEPT:
        rows = await conn.fetch(_kept_rows(table, columns), org, namespace, held)
        kept.append((table, columns, rows))
    await conn.execute(ROTATED_KEYS, org, namespace, sorted(ref[2] for ref in old))
    new = await content_keys.keys_for(conn, old)
    for table, columns, rows in kept:
        names = [c for c, _ in columns]
        while rows:
            page = content_keys.within(rows, content_keys.PAGE_BYTES)
            rows = rows[len(page) :]
            got = await conn.fetch(
                content_keys.locked_rows(table, columns, "t.row AS stored"),
                *[[r[c] for r in page] for c in names],
            )
            values = [reseal(r["stored"], old[key_ref(r)], new[key_ref(r)]) for r in got]
            await conn.execute(
                content_keys.update_rows(table, columns, _RESEALED),
                *[[r[c] for r in got] for c in names],
                values,
            )
    return len(old)


# The sources of namespace $2 a purge emptied below a version ($3 addresses, $4 versions).
_BELOW = "unnest($3::text[], $4::bigint[]) AS p(source_uri, floor)"


async def drop_purged(org: str, namespace: str, floors: Sequence[tuple[str, int]]) -> int:
    """Delete, for each (address, version floor) of `floors`, the head below the floor,
    live or deleted, and every delivery and published copy below it, in one transaction
    under the namespace's document lock held alone, waited for as a commit waits for a
    lock. The floor of a purged document's head is one past its version, so the head goes
    with every delivery and copy of the address, whichever write each is of. The floor of
    a head that stays is its version, so only the deliveries and copies of older versions
    go, which the purge deleted. A head committed since is at or above its floor and
    stays. The key of a source left with no head or owed delivery goes with them
    (`DROP_KEYS`), that of a source whose head stays is rotated (`rotate_keys`), and the org
    is then marked owed a retirement of its wrap (`content_keys.mark_deleted`). Each
    document id is kept as deletion evidence, so no write built from the document commits,
    but the id of a head that stays, and a live head goes from the org's document count.
    Returns how many heads went."""
    if not floors:
        return 0
    uris = [uri for uri, _ in floors]
    args = (org, namespace, uris, [int(floor) for _, floor in floors])
    async with pg.transaction() as conn:
        await pg.bound_lock_waits(conn)
        await conn.execute(f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})", org, namespace)
        heads = await conn.fetch(
            f"DELETE FROM loom.knowledge_heads h USING {_BELOW} WHERE h.org = $1 "
            "AND h.namespace = $2 AND h.source_uri = p.source_uri AND h.version < p.floor "
            "RETURNING h.source_uri, h.row->>'doc_id' AS doc_id, NOT h.deleted AS live",
            *args,
        )
        sent = await conn.fetch(
            f"DELETE FROM loom.knowledge_deliveries d USING {_BELOW} WHERE d.org = $1 "
            "AND d.namespace = $2 AND d.source_uri = p.source_uri AND d.version < p.floor "
            f"RETURNING d.source_uri, d.row->>'doc_id' AS doc_id, {pg.LEASE_LEFT_S} AS left_s",
            *args,
        )
        # The published copies below the floor, which the purge deleted too.
        copies = await conn.fetch(
            f"DELETE FROM loom.knowledge_published c USING {_BELOW} WHERE c.org = $1 "
            "AND c.namespace = $2 AND c.source_uri = p.source_uri AND c.version < p.floor "
            "RETURNING c.doc_id",
            *args,
        )
        gone = sorted({str(r["source_uri"]) for r in [*heads, *sent]})
        dropped = await conn.fetchval(DROP_KEYS, org, [namespace] * len(gone), gone)
        # The key of a source whose head stays is rotated, so the restored rows of the
        # versions deleted here open under no key once the org's retirement passes.
        rotated = await rotate_keys(conn, org, namespace, uris)
        left = [float(r["left_s"]) for r in sent]
        # A head that stays may carry the id of an older delivery of its document.
        kept = await conn.fetch(
            "SELECT row->>'doc_id' AS doc_id FROM loom.knowledge_heads "
            "WHERE org = $1 AND namespace = $2 AND source_uri = ANY($3::text[])",
            org,
            namespace,
            uris,
        )
        fenced = {str(r["doc_id"]) for r in [*heads, *sent, *copies] if r["doc_id"]}
        await conn.execute(
            "INSERT INTO loom.erased_documents AS e (org, namespace, doc_id, quiet_at) "
            "SELECT $1, $2, id, now() + make_interval(secs => $3) "
            "FROM unnest($4::text[]) AS g(id) "
            "ON CONFLICT (org, namespace, doc_id) DO UPDATE SET erased_at = now(), "
            "quiet_at = GREATEST(e.quiet_at, EXCLUDED.quiet_at)",
            org,
            namespace,
            max(left) + pg.insert_bound_s() if left else 0.0,
            sorted(fenced - {str(r["doc_id"]) for r in kept}),
        )
        # Last: the counter row and then the org's retirement row are held only to the commit.
        live = sum(1 for r in heads if r["live"])
        if live:
            await usage_counts.apply(conn, org, org_quota.DOCUMENTS, -live, key=gone[0])
        if dropped or rotated:
            await content_keys.mark_deleted(conn, org)
    return len(heads)


# A purge's addresses with their floors: every revision below `floor` goes, every
# dataset catalog row below `vfloor` (`loom.documents` versions), and with `whole` the
# jobs created before `removed_at`, the per-item labels' references to the address and the
# runs' reads of it.
_FLOORS = (
    "unnest($3::text[], $4::bigint[], $5::bigint[], $6::bool[], $7::timestamptz[])"
    " AS f(source_uri, floor, vfloor, whole, removed_at)"
)
# The floor of a whole purge of an address step 0 found nothing of (`document_purge.FULL`).
WHOLE = 2**63 - 1
_PURGE_STEPS = (
    # deliveries below the floor, with what their publishers may still send
    "DELETE FROM loom.knowledge_deliveries d USING "
    + _FLOORS
    + " WHERE d.org = $1 AND d.namespace = $2 AND d.source_uri = f.source_uri"
    " AND COALESCE((d.row->>'revision')::bigint, 0) < f.floor"
    f" RETURNING d.row->>'doc_id' AS doc_id, {pg.LEASE_LEFT_S} AS left_s",
    # published copies below the floor, which hold no lease
    "DELETE FROM loom.knowledge_published c USING "
    + _FLOORS
    + " WHERE c.org = $1 AND c.namespace = $2 AND c.source_uri = f.source_uri"
    " AND c.revision < f.floor RETURNING c.doc_id AS doc_id, NULL::float8 AS left_s",
    # deleted heads below the floor; a live head never goes
    "DELETE FROM loom.knowledge_heads h USING "
    + _FLOORS
    + " WHERE h.org = $1 AND h.namespace = $2 AND h.source_uri = f.source_uri AND h.deleted"
    " AND h.revision < f.floor RETURNING h.row->>'doc_id' AS doc_id, NULL::float8 AS left_s",
    # the ingestion jobs of whole purges created before the removal, open or finished,
    # the ones `_RESIDUE` counts; one created since is a new write's. A run of a deleted
    # job stops at its next read or save (`ingest_run.JobGone`).
    "DELETE FROM loom.knowledge_jobs j USING "
    + _FLOORS
    + " WHERE j.org = $1 AND j.namespace = $2 AND j.source_uri = f.source_uri"
    " AND f.whole AND j.created_at < f.removed_at"
    " RETURNING NULL AS doc_id, NULL::float8 AS left_s",
    "DELETE FROM loom.knowledge_datasets k USING "
    + _FLOORS
    + " WHERE k.org = $1 AND k.namespace = $2 AND k.source_uri = f.source_uri"
    " AND k.doc_version < f.vfloor RETURNING NULL AS doc_id, NULL::float8 AS left_s",
    # whole purges: the label items naming the address, by its mirror (the namespace),
    # each set that held one retired by the marker row (`label_scope.RETIRED_ITEM`) in the
    # same statement, so no label set that carried it reads again
    "WITH gone AS (DELETE FROM loom.label_item_sets i USING "
    + _FLOORS
    + " WHERE i.org = $1 AND i.mirror = $2 AND i.source_uri = f.source_uri AND f.whole"
    " RETURNING i.item_set_id)"
    " INSERT INTO loom.label_item_sets (org, item_set_id, mirror, source_uri)"
    " SELECT $1, item_set_id, '', '' FROM gone GROUP BY item_set_id"
    " ON CONFLICT (org, item_set_id, mirror, source_uri) DO NOTHING"
    " RETURNING NULL AS doc_id, NULL::float8 AS left_s",
    # whole purges: the runs' reads of the address, by its mirror (the namespace)
    "DELETE FROM loom.run_read_items r USING "
    + _FLOORS
    + " WHERE r.org = $1 AND r.namespace = $2 AND r.item = f.source_uri AND f.whole"
    " RETURNING NULL AS doc_id, NULL::float8 AS left_s",
)


async def delete_pg_knowledge_by_uris(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    doc_ids: Sequence[str],
    floors: Sequence[int],
    floor_versions: Sequence[int],
    whole: Sequence[bool],
    removed_at: Sequence[datetime | None],
    sagas: Sequence[str] = (),
) -> set[str]:
    """Below each address's floor (`floors`, `floor_versions`, `whole` and `removed_at`
    aligned with `uris`), in one transaction under the namespace's document lock: deleted
    heads (never a live one), deliveries, published copies, dataset catalog rows and, for
    whole purges only, the jobs created before the removal, the per-item labels' references
    to the address and the runs' reads of it; every removed `doc_id` and each of `doc_ids`
    kept as deletion evidence, a live head's aside, so no write built from a purged revision
    commits. A head the lock finds that the floors did not account for (`locked_floors`)
    keeps its revision and what is newer. The key of a source left with no head or owed
    delivery goes too (`DROP_KEYS`), that of a source kept with rows below a floor is
    rotated (`rotate_keys`), the org marked owed a retirement (`content_keys.mark_deleted`)
    and the receipt of each erasure of `sagas` raised to it. Then the wait for the removed
    deliveries' publishers. Answers the addresses of a whole purge such a head ended: a
    write since step 0, maybe not yet in ClickHouse. A deadlock with a concurrent erasure
    runs the transaction again, three times in all."""
    import asyncpg

    if not uris:
        return set()
    flags = list(whole)
    for attempt in range(3):
        try:
            leases, kept = await _purge_by_uris(
                org,
                namespace,
                list(uris),
                list(doc_ids),
                (list(floors), list(floor_versions), flags),
                [as_aware_utc(t) for t in removed_at],
                sagas,
            )
            break
        except asyncpg.exceptions.DeadlockDetectedError:
            if attempt == 2:
                raise
    await pg.wait_out(leases)
    return {u for u, was, now in zip(uris, flags, kept, strict=True) if was and not now}


# The deliveries `d` of named (address, revision) pairs of one namespace.
_REVISION_DELIVERIES = (
    "d.org = $1 AND d.namespace = $2"
    " AND (d.source_uri, COALESCE((d.row->>'revision')::bigint, 0)) IN"
    " (SELECT * FROM unnest($3::text[], $4::bigint[]))"
)


# The published copies `c` of named (address, revision) pairs of one namespace.
_REVISION_COPIES = (
    "c.org = $1 AND c.namespace = $2"
    " AND (c.source_uri, c.revision) IN (SELECT * FROM unnest($3::text[], $4::bigint[]))"
)


async def delete_revisions(
    org: str, namespace: str, pairs: Sequence[tuple[str, int]], *, sagas: Sequence[str] = ()
) -> list[float]:
    """Delete the deliveries and published copies of these (address, revision) pairs, each a
    revision below its head (`document_purge.purge_revisions`): the head is never named, and
    no text of a purged revision stays for the restore horizon. In one transaction under the
    namespace's document lock held alone, which also rotates each address's key
    (`rotate_keys`), then marks the org owed a retirement, the receipt of each erasure of
    `sagas` raised to it. Answers the seconds left on each deleted delivery's lease
    (`pg.LEASE_LEFT_S`), for `pg.wait_out`; a copy holds no lease."""
    if not pairs:
        return []
    uris, revisions = [u for u, _ in pairs], [int(r) for _, r in pairs]
    async with pg.transaction() as conn:
        await pg.bound_lock_waits(conn)
        await conn.execute(f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})", org, namespace)
        rows = await conn.fetch(
            f"DELETE FROM loom.knowledge_deliveries d WHERE {_REVISION_DELIVERIES} "
            f"RETURNING {pg.LEASE_LEFT_S} AS left_s",
            org,
            namespace,
            uris,
            revisions,
        )
        await conn.execute(
            f"DELETE FROM loom.knowledge_published c WHERE {_REVISION_COPIES}",
            org,
            namespace,
            uris,
            revisions,
        )
        if await rotate_keys(conn, org, namespace, sorted(set(uris))):
            # Last, so the org's retirement row is held only to the commit.
            await content_keys.mark_deleted(conn, org, *sagas)
    return [float(r["left_s"]) for r in rows if r["left_s"] is not None]


async def revision_deliveries_left(
    org: str, namespace: str, pairs: Sequence[tuple[str, int]]
) -> int:
    """How many deliveries of these (address, revision) pairs are still stored."""
    if not pairs:
        return 0
    n = await pg.fetchval(
        f"SELECT count(*) FROM loom.knowledge_deliveries d WHERE {_REVISION_DELIVERIES}",
        org,
        namespace,
        [u for u, _ in pairs],
        [int(r) for _, r in pairs],
    )
    return int(n or 0)


async def revision_copies_left(org: str, namespace: str, pairs: Sequence[tuple[str, int]]) -> int:
    """How many published copies of these (address, revision) pairs are still stored."""
    if not pairs:
        return 0
    n = await pg.fetchval(
        f"SELECT count(*) FROM loom.knowledge_published c WHERE {_REVISION_COPIES}",
        org,
        namespace,
        [u for u, _ in pairs],
        [int(r) for _, r in pairs],
    )
    return int(n or 0)


def locked_floors(
    uris: Sequence[str],
    floors: tuple[list[int], list[int], list[bool]],
    heads: Sequence[Mapping[str, Any]],
) -> tuple[list[int], list[int], list[bool]]:
    """The floors as the heads locked now leave them. A live head keeps its revision and
    its version's dataset rows (a restore or a write since step 0); a deleted head at or
    above the floor was written since and keeps its own; a head where step 0 found none
    (`WHOLE`) keeps everything. Each ends a whole purge of its address."""
    revs, vers, whole = list(floors[0]), list(floors[1]), list(floors[2])
    at = {u: i for i, u in enumerate(uris)}
    for h in heads:
        i, rev = at[str(h["source_uri"])], int(h["revision"])
        if revs[i] == WHOLE:
            revs[i] = vers[i] = 0
        elif not h["deleted"] or rev >= revs[i]:
            revs[i], vers[i] = min(revs[i], rev), min(vers[i], int(h["version"]))
        else:
            continue
        whole[i] = False
    return revs, vers, whole


async def _purge_by_uris(
    org: str,
    namespace: str,
    uris: list[str],
    doc_ids: list[str],
    floors: tuple[list[int], list[int], list[bool]],
    removed_at: list[datetime | None],
    sagas: Sequence[str],
) -> tuple[list[float], list[bool]]:
    """The purge's transaction: the leases of the deliveries it removed, and each
    address's `whole` as the locked heads left it."""
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        await conn.execute(
            f"SET LOCAL idle_in_transaction_session_timeout = {pg.idle_across_ch_read_ms()}"
        )
        await conn.execute(f"SELECT pg_advisory_xact_lock({pg.KNOWLEDGE_LOCK_KEY})", org, namespace)
        heads = await conn.fetch(
            "SELECT source_uri, revision, version, deleted, row->>'doc_id' AS doc_id "
            "FROM loom.knowledge_heads "
            "WHERE org = $1 AND namespace = $2 AND source_uri = ANY($3::text[]) "
            f"{_KEY_ORDER} FOR UPDATE",
            org,
            namespace,
            uris,
        )
        revs, vers, whole = locked_floors(uris, floors, heads)
        args = (org, namespace, uris, revs, vers, whole, removed_at)
        removed = [r for sql in _PURGE_STEPS for r in await conn.fetch(sql, *args)]
        # Under the lock held alone: the key of a source the purge left no head or owed
        # delivery of goes with its rows, and that of a source it keeps rows of below a
        # floor is rotated.
        dropped = await conn.fetchval(DROP_KEYS, org, [namespace] * len(uris), uris)
        below = [u for u, floor in zip(uris, revs, strict=True) if floor]
        rotated = await rotate_keys(conn, org, namespace, below)
        left = [float(r["left_s"]) for r in removed if r["left_s"] is not None]
        live = {r["doc_id"] for r in heads if not r["deleted"]}
        fenced = sorted({*doc_ids, *(r["doc_id"] for r in removed if r["doc_id"])} - live)
        if fenced:
            await conn.execute(
                "INSERT INTO loom.erased_documents AS e (org, namespace, doc_id, quiet_at) "
                "SELECT $1, $2, id, now() + make_interval(secs => $3) "
                "FROM unnest($4::text[]) AS g(id) "
                "ON CONFLICT (org, namespace, doc_id) DO UPDATE SET erased_at = now(), "
                "quiet_at = GREATEST(e.quiet_at, EXCLUDED.quiet_at)",
                org,
                namespace,
                max(left) + pg.insert_bound_s() if left else 0.0,
                fenced,
            )
        if dropped or rotated:
            # Last, so the org's retirement row is held only to the commit.
            await content_keys.mark_deleted(conn, org, *sagas)
    return left, whole


_RESIDUE_FLOORS = (
    "unnest($3::text[], $4::bigint[], $5::bool[], $6::timestamptz[])"
    " AS f(source_uri, floor, whole, removed_at)"
)
_RESIDUE = (
    "SELECT h.source_uri, 'pg:loom.knowledge_heads' AS tbl, count(*) AS n"
    f" FROM loom.knowledge_heads h JOIN {_RESIDUE_FLOORS} ON h.source_uri = f.source_uri"
    " WHERE h.org = $1 AND h.namespace = $2 AND h.deleted AND h.revision < f.floor"
    " GROUP BY h.source_uri"
    " UNION ALL SELECT d.source_uri, 'pg:loom.knowledge_deliveries', count(*)"
    f" FROM loom.knowledge_deliveries d JOIN {_RESIDUE_FLOORS} ON d.source_uri = f.source_uri"
    " WHERE d.org = $1 AND d.namespace = $2"
    " AND COALESCE((d.row->>'revision')::bigint, 0) < f.floor GROUP BY d.source_uri"
    " UNION ALL SELECT c.source_uri, 'pg:loom.knowledge_published', count(*)"
    f" FROM loom.knowledge_published c JOIN {_RESIDUE_FLOORS} ON c.source_uri = f.source_uri"
    " WHERE c.org = $1 AND c.namespace = $2 AND c.revision < f.floor GROUP BY c.source_uri"
    " UNION ALL SELECT j.source_uri, 'pg:loom.knowledge_jobs', count(*)"
    f" FROM loom.knowledge_jobs j JOIN {_RESIDUE_FLOORS} ON j.source_uri = f.source_uri"
    " WHERE j.org = $1 AND j.namespace = $2 AND f.whole AND j.created_at < f.removed_at"
    " GROUP BY j.source_uri"
    " UNION ALL SELECT i.source_uri, 'pg:loom.label_item_sets', count(*)"
    f" FROM loom.label_item_sets i JOIN {_RESIDUE_FLOORS} ON i.source_uri = f.source_uri"
    " WHERE i.org = $1 AND i.mirror = $2 AND f.whole GROUP BY i.source_uri"
    " UNION ALL SELECT r.item, 'pg:loom.run_read_items', count(*)"
    f" FROM loom.run_read_items r JOIN {_RESIDUE_FLOORS} ON r.item = f.source_uri"
    " WHERE r.org = $1 AND r.namespace = $2 AND f.whole GROUP BY r.item"
)


async def purge_residue(
    org: str,
    namespace: str,
    uris: Sequence[str],
    floors: Sequence[int],
    whole: Sequence[bool],
    removed_at: Sequence[datetime | None],
) -> list[tuple[str, str, int]]:
    """What a purge by `delete_pg_knowledge_by_uris` leaves of these addresses: deleted
    heads, deliveries and published copies below each floor, every job of a whole purge
    created before the removal, open ones included, and a whole purge's label items and
    runs' reads of the address. (source_uri, table, rows) for each table with a row left."""
    if not uris:
        return []
    rows = await pg.fetch(
        _RESIDUE,
        org,
        namespace,
        list(uris),
        [int(f) for f in floors],
        list(whole),
        [as_aware_utc(t) for t in removed_at],
    )
    return [(str(r["source_uri"]), str(r["tbl"]), int(r["n"])) for r in rows]
