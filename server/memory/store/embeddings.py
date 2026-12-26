"""The loom.memory_embeddings mirror: its live rows per key, the version
re-emits that change a state-of-row column on it (tombstone, status, any
override), and the status reconciliation against loom.memory.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from server.core import pg
from server.core.ch_params import chunks
from server.core.ch_writes import committed_insert_settings, partition_blocks
from server.core.datetimes import naive_utc_now
from server.core.hashing import hash_text
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import refusals
from server.memory.store.inserts import insert_embedding_rows
from server.memory.store.rows import (
    ATTESTATION_COLUMNS,
    EMBEDDING_PERSISTED_COLS,
    IDENTITY_COLUMNS,
    IdentityKey,
    KeyInNamespace,
    attested_flag,
    build_embedding_row,
    created_month,
    identity_key,
    key_in_namespace,
    next_version,
    reemit_version,
)
from server.memory.store.sweeps import memory_mirror_rows_for_keys

_log = logging.getLogger(__name__)


# A FINAL point read filters on its sort key in PREWHERE. memory_embeddings
# is sorted by (org, namespace, agent, user_id, session_id, scope,
# embedding_model, memory_key); with `scope` and `embedding_model`
# unconstrained the primary-key range is the identity prefix across every
# part, and under FINAL the WHERE is applied after the merge, so every
# selected column — the embedding above all — is read for every one of those
# granules to return one row (139.5 MiB per call). A PREWHERE on the sort-key columns is
# applied per part before the merge, so only the granules holding a matching
# row read their other columns: 9.9 MiB for the same call. Sort-key columns
# are identical across a row's versions, so filtering on them before FINAL
# cannot drop a newer version; `tombstoned_at` is not a key column and stays
# in WHERE, after the merge.
EMB_KEY_PREWHERE = (
    "org = {org:String} AND namespace = {ns:String}"
    " AND agent = {a:String} AND user_id = {u:String}"
    " AND session_id = {s:String} AND memory_key = {k:String}"
)


async def live_embedding_rows_for_key(
    ch: _CHClient,
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    memory_key: str,
) -> list[dict[str, Any]]:
    """Every live memory_embeddings row of one (identity, memory_key) — one per
    (scope, embedding_model) — with the key in PREWHERE."""
    return await ch.query_all(
        f"""
        SELECT * FROM loom.memory_embeddings FINAL
        PREWHERE {EMB_KEY_PREWHERE}
        WHERE tombstoned_at IS NULL
        """,
        params={
            "org": org,
            "ns": namespace,
            "a": agent,
            "u": user_id,
            "s": session_id,
            "k": memory_key,
        },
    )


# The most models `vector_models` lists for one key, which holds a row per model.
VECTOR_MODELS_MAX = 64  # not a setting: a bound on one statement's rows


async def vector_models(
    org: str,
    namespace: str,
    ident: KeyInNamespace,
    content_sha256: str,
    *,
    ch: _CHClient | None = None,
) -> list[str]:
    """The embedding models of which the key at `ident` (agent, user_id, session_id,
    memory_key) holds a live vector of the text whose hash is `content_sha256`, sorted:
    memory.get's `embedding_models`. A vector stored with no content hash (written before
    hashes, or copied from such a row) counts, as search serves it; a stub
    (`embedding_dim = 0`), a tombstone and a vector of another text's hash do not. Only the
    key's own rows (`private`), one per model under FINAL, with the sort-key columns in
    PREWHERE; no vector column is read."""
    if not content_sha256:
        return []
    agent, user_id, session_id, memory_key = ident
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT embedding_model
        FROM loom.memory_embeddings FINAL
        PREWHERE {EMB_KEY_PREWHERE} AND scope = 'private'
        WHERE tombstoned_at IS NULL AND embedding_dim > 0
          AND (content_sha256 = {{sha:String}} OR NOT match(content_sha256, '^[0-9a-f]{{64}}$'))
        ORDER BY embedding_model
        LIMIT {VECTOR_MODELS_MAX}
        """,
        params={
            "org": org,
            "ns": namespace,
            "a": agent,
            "u": user_id,
            "s": session_id,
            "k": memory_key,
            "sha": content_sha256,
        },
    )
    return [str(r["embedding_model"]) for r in rows]


async def mirror_status_to_embeddings(
    memory_rows: list[dict[str, Any]],
    *,
    ch: _CHClient | None = None,
    dry_run: bool = False,
    batch: int = 500,
    strict: bool = False,
    judged: bool = False,
    sequential: bool = False,
    carry: tuple[str, ...] = (),
) -> int:
    """Re-emit each identity's live vector rows with its memory row's `status` (and
    `invalid_at`, and `tombstoned_at` for a tombstone), at the memory row's `version`, or
    at read + 1 without one; a vector at or above that version (a newer write's) and one
    already mirrored are left alone, except that a tombstone retires one above it when the
    key's head is deleted or 'high'. Read by the full identity: a key repeats across
    identities, each with its own status. Returns the rows re-emitted (with `dry_run`, the
    rows it would). Never raises, unless `strict`. `sequential` reads the vector rows
    sequentially consistent, so a vector row written just before is found.

    `carry` names more columns copied from the memory row (a decision's `tags`): a vector
    whose carried column differs is re-emitted even when its status is mirrored already.
    `verified` among them is derived (`_carried`): loom.memory holds the attestation, and
    a search reads the flag from the vector row. It needs whole version rows: one without
    the attestation columns raises KeyError.

    `judged` (a verdict reached after the write): only the vectors of the memory row's
    content (`_of_content`) are copied, at a version drawn before a sequential read, so a
    metadata copy stays below it and a newer revision's vector stays above it; a vector
    a retire hid meanwhile stays hidden."""
    ch = ch or _default_client()
    drawn = next_version() if judged else 0
    wanted: dict[IdentityKey, dict[str, Any]] = {}
    heads: dict[IdentityKey, dict[str, Any]] = {}
    for m in memory_rows:
        key = (
            str(m.get("org") or ""),
            str(m.get("namespace") or ""),
            str(m.get("agent") or "-"),
            str(m.get("user_id") or "-"),
            str(m.get("session_id") or "-"),
            str(m.get("memory_key") or ""),
        )
        overrides: dict[str, Any] = {
            "status": m.get("status"),
            **{column: _carried(m, column) for column in carry},
        }
        # A served head's None is its value too: a vector served again loses the end a
        # retirement stamped on it.
        if m.get("invalid_at") is not None or (
            "invalid_at" in m and m.get("status") in SERVED_STATUSES
        ):
            overrides["invalid_at"] = m.get("invalid_at")
        if m.get("tombstoned_at") is not None:
            overrides["tombstoned_at"] = m.get("tombstoned_at")
        if judged:
            overrides["version"] = drawn
            heads[key] = m
        elif m.get("version"):
            overrides["version"] = int(m["version"])
        wanted[key] = overrides
    keys = list(wanted)
    out: list[dict[str, Any]] = []
    above: list[dict[str, Any]] = []  # live rows a tombstone's version does not cover
    step = max(1, int(batch))
    for start in range(0, len(keys), step):
        chunk = keys[start : start + step]
        try:
            rows = await _live_rows_for_keys(ch, chunk, sequential=judged or sequential)
        except Exception as e:  # a mirror, never the write; strict re-raises
            if strict:
                raise
            _log.warning("status mirror: embeddings read failed for %d keys: %s", len(chunk), e)
            continue
        for r in rows:
            want = wanted.get(identity_key(r))
            if (
                judged
                and not _of_content(r, heads[identity_key(r)])
                and not _unproven_retirement(r, want)
            ):
                continue  # another revision's vector
            if judged and str(r.get("status") or "") not in SERVED_STATUSES:
                continue  # a retire (a refines supersede) won meanwhile
            if want is None or (
                str(r.get("status") or "") == str(want["status"])
                and "tombstoned_at" not in want
                and ("invalid_at" not in want or r.get("invalid_at") == want["invalid_at"])
                and all(r.get(column) == want[column] for column in carry)
            ):
                continue  # not asked for, or already mirrored
            row = _copy_row(r, want)
            if row is not None:
                out.append(row)
            elif "tombstoned_at" in want:
                above.append(r)
    if dry_run:
        return len(out)
    if out or above:
        try:
            out = await _send_mirrored(out, above, wanted, judged=judged, ch=ch)
        except Exception as e:  # a mirror, never the write; strict re-raises
            if strict:
                raise
            _log.warning("status mirror: embeddings re-emit failed (%d rows): %s", len(out), e)
            return 0
    return len(out)


def _of_content(vector: Mapping[str, Any], memory_row: Mapping[str, Any]) -> bool:
    """Whether a vector row is of the content its memory row holds. A verification stores
    the hash of the value as served on the memory row alone, so a vector written before it
    can hold the value's other hash (`refusals.holds`)."""
    sha = hash_text(vector.get("content_sha256"))
    return sha == hash_text(memory_row.get("content_sha256")) or refusals.holds(memory_row, sha)


def _carried(memory_row: Mapping[str, Any], column: str) -> Any:
    """What a vector row takes for a carried `column` of `memory_row`: the row's value.
    `verified` is no loom.memory column: it is the flag the row's search document is
    written with (`rows.attested_flag`) and the drift repair reads, so a decision that
    attests sets it and one that removes the attestation clears it."""
    if column != "verified":
        return memory_row.get(column)
    # Indexed: a row without the attestation columns fails here; read with a default it
    # would clear a live flag.
    return attested_flag({c: memory_row[c] for c in ATTESTATION_COLUMNS})


async def _send_mirrored(
    copies: list[dict[str, Any]],
    above: list[dict[str, Any]],
    wanted: Mapping[IdentityKey, dict[str, Any]],
    *,
    judged: bool,
    ch: _CHClient,
) -> list[dict[str, Any]]:
    """Insert a mirror's `copies` and retire, with those that landed under a deleted or
    'high' head, the live rows `above` a tombstone's version. The rows it wrote."""
    out = await insert_embedding_rows(copies, ch=ch) if copies else []
    if not judged:
        out += await _retire_held_status_copies(copies, out, wanted, ch=ch)
    await retire_copies_under_unembedded_heads(
        [*out, *above], ch=ch, sequential=judged or bool(above)
    )
    return out


async def _retire_held_status_copies(
    candidates: list[dict[str, Any]],
    written: list[dict[str, Any]],
    wanted: Mapping[IdentityKey, dict[str, Any]],
    *,
    ch: _CHClient,
) -> list[dict[str, Any]]:
    """Retire an older, unpublishable vector at its canonical retirement's pin."""

    def receipt(row: Mapping[str, Any]) -> tuple[Any, ...]:
        return tuple(row[c] for c in (*_BARE_TOMBSTONE_KEPT, "version"))

    acknowledged = {receipt(r) for r in written}
    now = naive_utc_now()
    bare = []
    for row in candidates:
        overrides = wanted[identity_key(row)]
        pin = overrides.get("version")
        if (
            pin is not None
            and int(row["version"]) == int(pin)
            and overrides.get("status", "active") not in SERVED_STATUSES
            and receipt(row) not in acknowledged
        ):
            bare.append(_bare_tombstone(row, int(pin), now))
    return await insert_embedding_rows(bare, ch=ch) if bare else []


def status_divergence_sql() -> str:
    """Identity rows (org, namespace, agent, user_id, session_id, memory_key)
    whose latest live memory status differs from the latest live embeddings
    status under the SAME identity. Used by `loom reconcile-status`. Per
    identity, not per key: one key under hundreds of identities carries a
    status per identity, and the newest version's status says nothing about
    the others.

    Liveness is judged on the newest version (HAVING), not per row (WHERE):
    filtering tombstones before argMax hands a deleted key its pre-delete
    status, so it reads as divergent forever — the re-emit writes nothing
    for it — and crowds live rows out of the LIMIT."""
    return """
        WITH m AS (
            SELECT org, namespace, agent, user_id, session_id, memory_key,
                   argMax(status, version) AS ms, max(version) AS mv,
                   argMax(tuple(invalid_at), version).1 AS invalid_at
            FROM loom.memory
            WHERE org = {org:String} AND namespace = {ns:String}
            GROUP BY org, namespace, agent, user_id, session_id, memory_key
            HAVING argMax(tombstoned_at IS NULL, version) = 1),
        e AS (
            SELECT org, namespace, agent, user_id, session_id, memory_key,
                   argMax(status, version) AS es
            FROM loom.memory_embeddings
            WHERE org = {org:String} AND namespace = {ns:String}
            GROUP BY org, namespace, agent, user_id, session_id, memory_key
            HAVING argMax(tombstoned_at IS NULL, version) = 1)
        SELECT m.org AS org, m.namespace AS namespace, m.memory_key AS memory_key,
               m.agent AS agent, m.user_id AS user_id, m.session_id AS session_id,
               m.ms AS status, m.invalid_at AS invalid_at, e.es AS embeddings_status,
               m.mv AS memory_version
        FROM m INNER JOIN e USING (org, namespace, agent, user_id, session_id, memory_key)
        WHERE m.ms != e.es
        LIMIT {lim:UInt32}
    """


async def divergent_namespaces(
    org: str,
    *,
    since_days: int = 0,
    limit: int = 5000,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Namespaces of `org` with at least one identity row whose latest memory
    status differs from its mirror's, with the row count per namespace —
    the org-wide entry point of `loom reconcile-status --all-namespaces`.
    `since_days` bounds both scans by created_at so
    the sweep reads recent parts, not the whole table; 0 = everything."""
    ch = ch or _default_client()
    window = " AND created_at > now() - INTERVAL {days:UInt32} DAY" if since_days > 0 else ""
    sql = f"""
        WITH m AS (
            SELECT org, namespace, agent, user_id, session_id, memory_key,
                   argMax(status, version) AS ms
            FROM loom.memory
            WHERE org = {{org:String}}{window}
            GROUP BY org, namespace, agent, user_id, session_id, memory_key
            HAVING argMax(tombstoned_at IS NULL, version) = 1),
        e AS (
            SELECT org, namespace, agent, user_id, session_id, memory_key,
                   argMax(status, version) AS es
            FROM loom.memory_embeddings
            WHERE org = {{org:String}}{window}
            GROUP BY org, namespace, agent, user_id, session_id, memory_key
            HAVING argMax(tombstoned_at IS NULL, version) = 1)
        SELECT m.namespace AS namespace, count() AS divergent_rows
        FROM m INNER JOIN e USING (org, namespace, agent, user_id, session_id, memory_key)
        WHERE m.ms != e.es
        GROUP BY namespace
        ORDER BY divergent_rows DESC
        LIMIT {{lim:UInt32}}
    """
    params: dict[str, Any] = {"org": org, "lim": int(limit)}
    if since_days > 0:
        params["days"] = int(since_days)
    rows = await ch.query_all(sql, params=params)
    return [
        {"namespace": str(r["namespace"]), "divergent_rows": int(r["divergent_rows"])} for r in rows
    ]


async def reconcile_embedding_status(
    org: str,
    namespace: str,
    *,
    limit: int = 5000,
    dry_run: bool = True,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Find identity rows whose embeddings status diverged from the memory
    table and re-emit those embeddings rows with the memory status. Returns
    counts by memory status found, `divergent_rows` (identity rows, the unit
    the mirror is written in) and `mirrored` rows written (the same count on
    a dry run — what it WOULD write), and `held_back`. Under the Postgres authority a row
    is held back when its head is newer than loom.memory's (a reject's vectors land
    before its publish) or gone (an erasure not yet in ClickHouse): mirroring the older
    status would undo the authority's change. Held-back rows count against `limit`, so a
    namespace holding `limit` of them mirrors nothing until they publish or their
    erasure reaches ClickHouse."""
    ch = ch or _default_client()
    version = next_version()  # before the scan: a row written after it is newer, and kept
    scanned = await ch.query_all(
        status_divergence_sql(), params={"org": org, "ns": namespace, "lim": int(limit)}
    )
    rows = await _at_authority_head(scanned)
    counts = {"held_back": len(scanned) - len(rows)}
    for r in rows:
        counts[str(r["status"])] = counts.get(str(r["status"]), 0) + 1
    counts["divergent_rows"] = len(rows)
    if not rows:
        counts["mirrored"] = 0
        return counts
    # A copy to a status not served by default is a retire, stamped with the pre-scan
    # version so a late metadata copy can't bring it back. One that serves the row
    # again takes read + 1, so a memory.delete racing the pass keeps its retire.
    counts["mirrored"] = await mirror_status_to_embeddings(
        [
            dict(r) | ({} if str(r["status"]) in SERVED_STATUSES else {"version": version})
            for r in rows
        ],
        ch=ch,
        dry_run=dry_run,
    )
    return counts


async def _at_authority_head(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The divergent rows whose authority head exists and is no newer than loom.memory's
    row (all of them on the ClickHouse authority)."""
    from server.memory.store import pg_memory

    if not rows or not pg.enabled():
        return rows
    heads = await pg_memory.head_versions([identity_key(r) for r in rows])
    return [
        r
        for r in rows
        if (head := heads.get(identity_key(r))) is not None and head <= int(r["memory_version"])
    ]


async def reemit_embedding_rows_for_key(
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    memory_key: str,
    *,
    ch: _CHClient | None = None,
    **overrides: Any,
) -> int:
    """Re-emit every live memory_embeddings row of one (identity, memory_key)
    as a new version with `overrides` applied — the RMT rule: every persisted
    column carried forward, the vectors included, the read row's version + 1
    (`reemit_version`: a write that lands after the read keeps winning; a
    `version` in `overrides` replaces it). This is the ONLY way a state-of-row
    column (expires_at, confidence, tags, tombstoned_at, status) changes on the
    vector table: a lightweight UPDATE leaves a patch part, and one patch part
    switches the codes-first lazy read off for every fact leg. The read is one
    keyed FINAL statement; the write one committed insert. Returns the rows
    re-emitted (0 when the key has no live embedding row)."""
    ch = ch or _default_client()
    rows = await live_embedding_rows_for_key(
        ch,
        org=org,
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        memory_key=memory_key,
    )
    return await reemit_rows(rows, overrides, ch=ch)


async def reemit_embedding_rows_for_keys(
    items: list[tuple[IdentityKey, dict[str, Any]]],
    *,
    ch: _CHClient | None = None,
    batch: int = 500,
    of_content: Mapping[IdentityKey, str] | None = None,
) -> int:
    """`reemit_embedding_rows_for_key` for many keys at once: keyed FINAL reads
    and one committed insert per `batch` keys, instead of a read and an insert
    per key (one-row parts from a sweep of ~1,000 keys a pass would dominate
    memory_embeddings' part count). Each key keeps its own overrides (a
    `version` among them replaces the read row's + 1, and only rows older than it are
    re-emitted; a tombstone also retires a newer one whose key's head is deleted or
    'high'); a key listed twice takes the last. A key in `of_content` re-emits only
    the rows of that content hash, so a copy never carries another version's text; the
    caller names only a real hash (`is_content_hash`), since a placeholder is shared by
    every version written before hashes. Returns the rows re-emitted, with the newer ones a
    tombstone retired."""
    ch = ch or _default_client()
    by_key: dict[IdentityKey, dict[str, Any]] = {k: dict(o) for k, o in items}
    keys = list(by_key)
    written = 0
    for start in range(0, len(keys), max(1, int(batch))):
        chunk = keys[start : start + max(1, int(batch))]
        deletion = any(by_key[k].get("tombstoned_at") is not None for k in chunk)
        rows = await _live_rows_for_keys(ch, chunk, sequential=deletion)
        out: list[dict[str, Any]] = []
        above: list[dict[str, Any]] = []
        for r in rows:
            key = identity_key(r)
            want = (of_content or {}).get(key)
            if want is not None and hash_text(r.get("content_sha256")) != want:
                continue
            overrides = by_key.get(key)
            row = _copy_row(r, overrides) if overrides is not None else None
            if row is not None:
                out.append(row)
            elif overrides is not None and overrides.get("tombstoned_at") is not None:
                above.append(r)
        if out or above:
            out = await insert_embedding_rows(out, ch=ch) if out else []
            retired = await retire_copies_under_unembedded_heads(
                [*out, *above], ch=ch, sequential=deletion
            )
            # A live copy retired at once is counted among `out`; a tombstone never is.
            written += len(out) + (retired if deletion else 0)
    return written


async def live_rows_for_keys(
    keys: list[IdentityKey], *, ch: _CHClient | None = None, sequential: bool = False
) -> list[dict[str, Any]]:
    """Every live memory_embeddings row of the given identity keys, at most
    `_HEAD_READ_BATCH` keys per statement."""
    ch = ch or _default_client()
    out: list[dict[str, Any]] = []
    for start in range(0, len(keys), _HEAD_READ_BATCH):
        out += await _live_rows_for_keys(
            ch, keys[start : start + _HEAD_READ_BATCH], sequential=sequential
        )
    return out


async def head_sensitivities(
    keys: list[IdentityKey], *, ch: _CHClient | None = None, sequential: bool = False
) -> dict[IdentityKey, str]:
    """The live head's sensitivity per identity key (absent when there is none). Under
    ClickHouse at most `_HEAD_READ_BATCH` keys per statement; under Postgres one durable
    read of the heads, since the answer decides which copied rows ClickHouse tombstones."""
    if pg.enabled():
        from server.memory.store import pg_memory

        return await pg_memory.head_sensitivities(keys)
    ch = ch or _default_client()
    heads: dict[IdentityKey, str] = {}
    for start in range(0, len(keys), _HEAD_READ_BATCH):
        heads |= await _head_sensitivity(ch, keys[start : start + _HEAD_READ_BATCH], sequential)
    return heads


async def stub_heads(
    keys: list[IdentityKey], *, ch: _CHClient | None = None, sequential: bool = False
) -> dict[IdentityKey, dict[str, Any]]:
    """The live head of each identity key as the embedding worker reads it before a fill
    (absent when there is none): its `sensitivity`, which decides whether the key may
    keep a vector, and the `memory_type`, `value` and `content_sha256` the fill's texts
    are built from. At most `_HEAD_READ_BATCH` keys per statement."""
    ch = ch or _default_client()
    heads: dict[IdentityKey, dict[str, Any]] = {}
    for start in range(0, len(keys), _HEAD_READ_BATCH):
        rows = await _head_columns(
            ch,
            keys[start : start + _HEAD_READ_BATCH],
            sequential,
            ("sensitivity", "memory_type", "value", "content_sha256"),
        )
        heads |= {identity_key(r): r for r in rows}
    return heads


async def conflict_marks(
    keys: list[IdentityKey], *, model: str, ch: _CHClient | None = None
) -> dict[IdentityKey, tuple[str, datetime | None]]:
    """The content hash and conflict resolver mark of each identity key's own live
    row of `model`, the row a stub of the key replaces (absent when there is none), at
    most `_HEAD_READ_BATCH` keys per statement."""
    ch = ch or _default_client()
    marks: dict[IdentityKey, tuple[str, datetime | None]] = {}
    for start in range(0, len(keys), _HEAD_READ_BATCH):
        # Sequential: the stub written from this replaces the row it reads, so a replica
        # that lacks a row written moments ago would hand the stub an older row's mark.
        rows = await _live_rows_for_keys(
            ch,
            keys[start : start + _HEAD_READ_BATCH],
            sequential=True,
            columns=(
                *IDENTITY_COLUMNS,
                "scope",
                "embedding_model",
                "content_sha256",
                "conflict_checked_at",
            ),
        )
        marks |= {
            identity_key(r): (hash_text(r["content_sha256"]), r["conflict_checked_at"])
            for r in rows
            if r["scope"] == _STUB_SCOPE and r["embedding_model"] == model
        }
    return marks


async def _live_rows_for_keys(
    ch: _CHClient,
    keys: list[IdentityKey],
    *,
    sequential: bool = False,
    columns: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Every live memory_embeddings row of the given identity keys (only its `columns` when
    named), in keyed FINAL reads (the key tuple in PREWHERE, see `EMB_KEY_PREWHERE`) of
    as many keys as one form field carries: a key's rendered tuple is wider than any of
    its six columns, so each column's list fits too."""
    from server.memory.store.sql import _SEQUENTIAL

    rows: list[dict[str, Any]] = []
    for part in chunks(keys):
        cols = list(zip(*part, strict=True))
        rows += await ch.query_all(
            f"""
            SELECT {", ".join(columns) or "*"} FROM loom.memory_embeddings FINAL
            PREWHERE (org, namespace, agent, user_id, session_id, memory_key) IN arrayZip(
                {{o:Array(String)}}, {{n:Array(String)}}, {{a:Array(String)}},
                {{u:Array(String)}}, {{s:Array(String)}}, {{k:Array(String)}})
            WHERE tombstoned_at IS NULL
            {_SEQUENTIAL if sequential else ""}
            """,
            params={
                "o": list(cols[0]),
                "n": list(cols[1]),
                "a": list(cols[2]),
                "u": list(cols[3]),
                "s": list(cols[4]),
                "k": list(cols[5]),
            },
        )
    return rows


def embedding_stub_row(mirror: Mapping[str, Any], *, embedding_model: str) -> dict[str, Any]:
    """The `embedding_dim = 0` row that queues a memory for the embedding worker, from its
    embedding-mirror row (`memory_mirror_rows_for_keys`). `embedding_model` is the model
    the fill is written under: it is part of the sort key, so a stub of another model is
    another row and the fill never replaces it. The stub takes the memory row's version:
    a later write of the key, a 'high' one's fence included, lands above the stub and
    above its fill at + 1."""
    return build_embedding_row(
        **mirror,
        embedding_model=embedding_model,
        embedding_dim=0,
        embedding=[],  # dim 0 marks the stub; the insert pads the vector to the column's width
        tombstoned_at=None,
        embed_attempts=0,
        embed_last_error="",
        embed_failed_at=None,
    )


_STUB_SCOPE = EMBEDDING_PERSISTED_COLS["scope"]


async def queue_for_embedding(
    keys: Sequence[IdentityKey], *, embedding_model: str, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Queue the memories at `keys` for the embedding worker: one stub
    (`embedding_stub_row`) per key whose live head is embedded, so a 'high' row, a type
    with no vector, an empty value and a deleted key get none. A key that holds a live
    embedding row of the head's content in the stub's own slot (its scope, under
    `embedding_model`) gets none either: that row is its vector, or the stub already
    queued. A row of another model or scope is another row of the sort key: it does not
    stand in for the served one. For a writer that stores a memory without its vector,
    called after its memory insert with the keys it wrote. Returns the stubs written
    (`queue_heads_for_embedding`)."""
    from server.memory.store.sql import read_your_writes_enabled

    ch = ch or _default_client()
    sequential = read_your_writes_enabled()
    wanted = sorted(set(keys))
    queued: list[dict[str, Any]] = []
    for start in range(0, len(wanted), _HEAD_READ_BATCH):
        heads = await memory_mirror_rows_for_keys(
            wanted[start : start + _HEAD_READ_BATCH], ch=ch, sequential=sequential
        )
        queued += await queue_heads_for_embedding(heads, embedding_model=embedding_model, ch=ch)
    return queued


async def queue_heads_for_embedding(
    heads: Sequence[Mapping[str, Any]], *, embedding_model: str, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """`queue_for_embedding` for heads already read as embedding-mirror rows
    (`memory_mirror_rows_for_keys`, or the embedding worker's orphan scan): one stub for
    each whose key holds no live embedding row of its content in the stub's slot, read
    by key, at most `_HEAD_READ_BATCH` heads per statement.

    The insert admits a stub only under the hash of its head's value
    (`refusals.publication`), so it refuses the stub of a head replaced since it was
    read and of a head stored without a content hash. Those are not written, and their
    count is logged. Returns the stubs written."""
    from server.memory.store.sql import read_your_writes_enabled

    if not heads:
        return []
    ch = ch or _default_client()
    sequential = read_your_writes_enabled()
    built = 0
    queued: list[dict[str, Any]] = []
    for start in range(0, len(heads), _HEAD_READ_BATCH):
        batch = heads[start : start + _HEAD_READ_BATCH]
        held = await _live_rows_for_keys(
            ch,
            [identity_key(h) for h in batch],
            sequential=sequential,
            columns=(*IDENTITY_COLUMNS, "scope", "embedding_model", "content_sha256"),
        )
        mirrored = {
            (identity_key(e), hash_text(e.get("content_sha256")))
            for e in held
            if e.get("scope") == _STUB_SCOPE and e.get("embedding_model") == embedding_model
        }
        stubs = [
            embedding_stub_row(h, embedding_model=embedding_model)
            for h in batch
            if not _mirrored(h, mirrored)
        ]
        built += len(stubs)
        queued += await insert_embedding_rows(stubs, ch=ch)
    if len(queued) < built:
        _log.warning(
            "%d of %d embedding stubs were not admitted by the embeddings insert: the head "
            "of each changed during the write, or its stored content hash is not the hash "
            "of its value",
            built - len(queued),
            built,
        )
    return queued


def _mirrored(head: Mapping[str, Any], mirrored: set[tuple[IdentityKey, str]]) -> bool:
    """A live embedding row in the stub's slot carries the head's content hash. A head
    stored without a hash is never taken as mirrored (two defaults prove no shared text):
    its stub is built, and the insert refuses it."""
    sha = hash_text(head.get("content_sha256"))
    return is_content_hash(sha) and (identity_key(head), sha) in mirrored


def _unproven_retirement(row: Mapping[str, Any], overrides: Mapping[str, Any] | None) -> bool:
    return bool(
        overrides is not None
        and overrides.get("status", "active") not in SERVED_STATUSES
        and not is_content_hash(hash_text(row.get("content_sha256")))
    )


def _copy_row(r: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any] | None:
    """A new version of read row `r` with `overrides`: at read + 1, or at the `version`
    the overrides pin (a retire's, or the expiry sweep's demote). None when the row is
    at or above that pin: it is a newer write's, and an older retire must not touch
    it."""
    pinned = overrides.get("version")
    if pinned is not None and int(r.get("version") or 0) >= int(pinned):
        return None
    copy = _reemitted(r, overrides)
    if _unproven_retirement(r, overrides):
        return _bare_tombstone(r, int(copy["version"]), naive_utc_now())
    return copy


def _reemitted(r: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Read row `r` re-emitted with `overrides`, at read + 1 unless they pin a version."""
    return build_embedding_row(
        **(
            {c: val for c, val in r.items() if c in EMBEDDING_PERSISTED_COLS}
            | {"version": reemit_version(r)}
            | dict(overrides)
        )
    )


async def reemit_rows(
    rows: list[dict[str, Any]], overrides: dict[str, Any], *, ch: _CHClient
) -> int:
    """Re-emit read rows as new versions with `overrides` (see `_copy_row`); returns
    the rows written."""
    out = [row for r in rows if (row := _copy_row(r, overrides)) is not None]
    if out:
        out = await insert_embedding_rows(out, ch=ch)
        await retire_copies_under_unembedded_heads(out, ch=ch)
    return len(out)


# Identity keys per keyed read, at most: a read also splits them to fit one form field.
_HEAD_READ_BATCH = 500


async def retire_copies_under_unembedded_heads(
    written: list[dict[str, Any]], *, ch: _CHClient | None = None, sequential: bool = False
) -> int:
    """After a copy of live vector rows (a touch, a verify, a tag, a status mirror),
    re-read the keys' heads; a key whose head is 'high' or deleted has each copied
    row tombstoned two above itself. A copy that read its head before a 'high' write
    landed would otherwise carry the vector up past that write's retire, and copies
    chain: each one checks after its own insert, so the last to land retires above
    itself. A deletion passes the live rows its version does not cover, and a write its
    own when the row was deleted before they were in: whichever lands last reads the other.
    Tombstones, dim-0 rows and shared-scope rows (no head of their own) are not checked.
    A missing head counts only on a sequentially consistent read (a lagging replica can
    miss a fresh key); `sequential` asks for one whatever `ch_read_your_writes` says.
    Never raises: the rows already landed, and a failed check is logged (the orphan
    reconcile is the backstop for a deleted head). Returns the rows tombstoned."""
    from server.memory.store.sql import read_your_writes_enabled

    copies = [
        r
        for r in written
        if r.get("tombstoned_at") is None
        and str(r.get("scope") or "") != "shared"
        and int(r.get("embedding_dim") or 0) > 0
    ]
    if not copies:
        return 0
    ch = ch or _default_client()
    sequential = sequential or read_your_writes_enabled()
    try:
        keys = sorted({identity_key(r) for r in copies})
        heads = await head_sensitivities(keys, ch=ch, sequential=sequential)
        stale = {k for k in keys if heads.get(k) == "high" or (sequential and k not in heads)}
        if not stale:
            return 0
        now = naive_utc_now()
        tombstones = [
            build_embedding_row(
                **(
                    {c: v for c, v in r.items() if c in EMBEDDING_PERSISTED_COLS}
                    # two above: a read + 1 copy of this copy stays below it
                    | {"tombstoned_at": now, "version": int(r["version"]) + 2}
                )
            )
            for r in copies
            if identity_key(r) in stale
        ]
        return len(await insert_embedding_rows(tombstones, ch=ch))
    except Exception as e:  # noqa: BLE001 — the copy landed; a missed check is logged, not raised
        _log.warning("vector copy: head re-check failed for %d rows: %s", len(copies), e)
        return 0


async def _head_sensitivity(
    ch: _CHClient, keys: list[IdentityKey], sequential: bool
) -> dict[IdentityKey, str]:
    """The live head's sensitivity per identity key (absent when there is none): the
    narrow keyed read the post-copy check needs."""
    rows = await _head_columns(ch, keys, sequential, ("sensitivity",))
    return {identity_key(r): str(r.get("sensitivity") or "") for r in rows}


async def _head_columns(
    ch: _CHClient, keys: list[IdentityKey], sequential: bool, columns: tuple[str, ...]
) -> list[dict[str, Any]]:
    """The identity and the named columns of each key's live head, in keyed FINAL reads
    (the sort key in PREWHERE) of as many keys as one form field carries."""
    from server.memory.store.sql import _SEQUENTIAL

    sql = f"""
        SELECT org, namespace, agent, user_id, session_id, memory_key, {", ".join(columns)}
        FROM loom.memory FINAL
        PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                 IN {{keys:Array(Tuple(String, String, String, String, String, String))}}
        WHERE tombstoned_at IS NULL
        {_SEQUENTIAL if sequential else ""}
        """
    rows: list[dict[str, Any]] = []
    for part in chunks([tuple(k) for k in keys]):
        rows += await ch.query_all(sql, params={"keys": part})
    return rows


_EMB_SHARED_PREWHERE = (
    "org = {org:String} AND namespace = {ns:String}"
    " AND scope = 'shared' AND memory_key = {k:String}"
)


async def live_shared_embedding_rows_for_key(
    ch: _CHClient, *, org: str, namespace: str, memory_key: str, strong: bool = False
) -> list[dict[str, Any]]:
    """Every live scope='shared' memory_embeddings row of one key (the
    promote mirror carries agent='_shared'; the key is namespace-wide);
    `strong` reads every acknowledged write."""
    from server.memory.store.sql import _SEQUENTIAL

    return await ch.query_all(
        f"""
        SELECT * FROM loom.memory_embeddings FINAL
        PREWHERE {_EMB_SHARED_PREWHERE}
        WHERE tombstoned_at IS NULL
        {_SEQUENTIAL if strong else ""}
        """,
        params={"org": org, "ns": namespace, "k": memory_key},
    )


async def reemit_shared_embedding_rows(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    strong: bool = False,
    ch: _CHClient | None = None,
    **overrides: Any,
) -> int:
    """`reemit_embedding_rows_for_key` for the scope='shared' rows of a key
    (memory.demote's mirror, shared_repo), read strongly when `strong`."""
    ch = ch or _default_client()
    rows = await live_shared_embedding_rows_for_key(
        ch, org=org, namespace=namespace, memory_key=memory_key, strong=strong
    )
    return await reemit_rows(rows, overrides, ch=ch)


async def tombstone_embeddings_for_key(
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    memory_key: str,
    *,
    ts: datetime,
    version: int,
    ch: _CHClient | None = None,
) -> int:
    """Mirror a loom.memory tombstone onto every live memory_embeddings row
    of one key: same identity, every persisted column carried, tombstoned_at
    set. Search reads the embeddings table, so a memory tombstoned only in
    loom.memory keeps surfacing. `version` is the loom.memory row that retires
    the key (the delete's tombstone, the sweep's relabel): a late metadata copy
    of an older read writes read + 1, below it, so it cannot bring the vector
    back. A row at or above it is kept as a newer write's, unless the key's head is deleted
    or 'high': then it is retired too. Returns the rows re-emitted and those retired."""
    key = (org, namespace, agent, user_id, session_id, memory_key)
    return await reemit_embedding_rows_for_keys(
        [(key, {"tombstoned_at": ts, "version": int(version)})], ch=ch
    )


async def tombstone_vectors_of(previous: Any, *, version: int, ch: _CHClient | None = None) -> int:
    """A new version that is not embedded ('high', or a non-searchable type) retires
    the vectors of the version it replaces: no search leg may keep serving the old
    vector or excerpt. `previous` is that version's loom.memory row (a key that was
    never embedded has nothing to drop); `version` is the new row's."""
    from server.memory.domain.memory_types import is_embedded

    if previous is None or not is_embedded(
        previous.memory_type, getattr(previous, "sensitivity", "")
    ):
        return 0
    key = (
        previous.org,
        previous.namespace,
        previous.agent,
        previous.user_id,
        previous.session_id,
        previous.memory_key,
    )
    return await retire_vectors_for_keys([(key, version)], ch=ch)


async def retire_vectors_for_keys(
    items: list[tuple[IdentityKey, int]],
    *,
    ch: _CHClient | None = None,
    bare: bool = False,
    delivered: bool = False,
) -> int:
    """Tombstone the live vectors each key had before the given version, the one of
    the unembedded memory row that replaces them: its memory_embeddings rows below
    that version and its entity_vectors rows created no later than that second. A
    concurrent embedded write that lands a newer version keeps its memory_embeddings
    rows (without `bare`, a row above the version whose key's head is deleted or 'high' is
    retired too), and its entity_vectors rows only when created in a later second. Residual:
    created_at is whole seconds, so a newer write's entity vectors from the same
    second are retired too; that write loses only its entity boost. `bare`: each
    memory_embeddings tombstone holds no text or vector (`_bare_tombstones`) rather than
    the row's own, so one that lands after a redaction's purge leaves nothing to scrub.
    `delivered`: a delivery's retirement of its old vectors, which only `bare` sends, and
    which runs under its delivery lease and takes no fence under Postgres
    (`refusals.publication`).
    Returns the memory_embeddings rows retired."""
    from server.core.datetimes import naive_utc_now

    if delivered and not bare:
        raise ValueError("a delivery retires its old vectors with bare tombstones")
    if not items:
        return 0
    ch = ch or _default_client()
    now = naive_utc_now()
    if bare:
        n = await _bare_tombstones(items, ch=ch, delivered=delivered)
    else:
        n = await reemit_embedding_rows_for_keys(
            [(key, {"tombstoned_at": now, "version": int(v)}) for key, v in items], ch=ch
        )
    # entity_vectors has no version, only a created_at in whole seconds (see the residual above).
    cutoffs = {key: version_second(v) for key, v in items}
    await tombstone_entity_vectors_for_keys(list(cutoffs), ts=now, ch=ch, created_by=cutoffs)
    return n


# What a bare tombstone keeps of the row it retires: the sort key, and `created_at`, the
# partition key, so the two merge.
_BARE_TOMBSTONE_KEPT = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "scope",
    "embedding_model",
    "memory_key",
    "created_at",
)


def _bare_tombstone(r: dict[str, Any], version: int, now: datetime) -> dict[str, Any]:
    return build_embedding_row(
        **{c: r[c] for c in _BARE_TOMBSTONE_KEPT}, tombstoned_at=now, version=version
    )


async def _bare_tombstones(
    items: list[tuple[IdentityKey, int]], *, ch: _CHClient, delivered: bool = False
) -> int:
    """A tombstone with no text or vector for each live memory_embeddings row below its
    key's version, at that version, from a read of only the columns a tombstone keeps,
    sent as a delivery's when `delivered`. Returns the rows retired."""
    now = naive_utc_now()
    pins = {key: int(v) for key, v in items}
    keys = list(pins)
    n = 0
    for start in range(0, len(keys), _HEAD_READ_BATCH):
        rows = await _live_rows_for_keys(
            ch,
            keys[start : start + _HEAD_READ_BATCH],
            columns=(*_BARE_TOMBSTONE_KEPT, "version"),
        )
        out = [
            _bare_tombstone(r, pins[identity_key(r)], now)
            for r in rows
            if int(r["version"]) < pins[identity_key(r)]
        ]
        # A retirement across many keys can span more partitions than an insert takes.
        for block in partition_blocks(out, created_month):
            n += len(await insert_embedding_rows(block, ch=ch, delivered=delivered))
    return n


async def reject_embedding_rows(
    items: list[tuple[IdentityKey, int, str | None]],
    *,
    status: str = "rejected",
    ch: _CHClient | None = None,
) -> int:
    """Each key's live memory_embeddings rows below its status version, each key read once:
    those of the given content hash copied at that version with `status` ('rejected' for a
    reject, 'active' for a reopen), every other one (older text, or any row when the hash
    is None) retired with no text, as a redaction may be purging it. A later 'high'
    write's fence or tombstone shares a copy's sort key at a higher version, so it wins
    whatever order they land in. Run it under
    `sequential_reads()`, so a row that landed on another replica is read too. Returns the
    rows written."""
    ch = ch or _default_client()
    n = await _bare_tombstones([(key, v) for key, v, sha in items if sha is None], ch=ch)
    pins = {key: (int(v), sha) for key, v, sha in items if sha is not None}
    keys = list(pins)
    now = naive_utc_now()
    for start in range(0, len(keys), _HEAD_READ_BATCH):
        rows = await _live_rows_for_keys(ch, keys[start : start + _HEAD_READ_BATCH])
        out = []
        for r in rows:
            version, sha = pins[identity_key(r)]
            if int(r["version"]) >= version:
                continue  # a newer write's
            if str(r.get("content_sha256") or "") != sha:
                out.append(_bare_tombstone(r, version, now))
            else:
                out.append(_reemitted(r, {"status": status, "version": version}))
        # A retirement across many keys can span more partitions than an insert takes.
        for block in partition_blocks(out, created_month):
            n += len(await insert_embedding_rows(block, ch=ch))
    return n


async def fence_vectors(
    items: list[tuple[IdentityKey, int]], *, model: str, ch: _CHClient | None = None
) -> int:
    """Write a tombstoned, vector-less row for each key at the given version, the one
    of the 'high' memory row that keeps the key unembedded. An older write's vector
    still in flight carries its own (lower) memory version, so it lands under this row
    and stays hidden, even for a key that had no vector to retire. `model` is the served
    embedder's: it is in the sort key, and only rows of that model are written. Returns
    the rows written."""
    if not items:
        return 0
    ch = ch or _default_client()
    from server.core.datetimes import naive_utc_now

    now = naive_utc_now()
    rows = [
        build_embedding_row(
            org=key[0],
            namespace=key[1],
            agent=key[2],
            user_id=key[3],
            session_id=key[4],
            memory_key=key[5],
            scope="private",
            embedding_model=model,
            embedding_dim=0,
            created_at=now,
            tombstoned_at=now,
            version=int(version),
        )
        for key, version in items
    ]
    admitted = await insert_embedding_rows(rows, ch=ch)
    return len(admitted)


def version_second(version: int) -> datetime:
    """The naive-UTC second a next_version() stamp (epoch ns) was drawn in."""
    return datetime.fromtimestamp(int(version) // 1_000_000_000, UTC).replace(tzinfo=None)


def _naive_utc(ts: datetime) -> datetime:
    return ts.astimezone(UTC).replace(tzinfo=None) if ts.tzinfo else ts


async def tombstone_entity_vectors_for_keys(
    keys: list[IdentityKey],
    *,
    ts: datetime,
    ch: _CHClient | None = None,
    created_by: dict[IdentityKey, datetime] | None = None,
) -> int:
    """Re-emit the live loom.entity_vectors rows of each key with `tombstoned_at`
    (the table is RMT on created_at, so the copy keeps it and wins as the later
    insert). That table has no session column: a key's rows are matched on
    (agent, user_id, memory_key). `created_by` keeps a key's rows created after its
    cutoff (a newer write's). One read per namespace and form field of keys. Returns
    rows re-emitted."""
    from server.memory.store.sweeps import entity_vectors_live_sql

    ch = ch or _default_client()
    by_ns: dict[tuple[str, str], dict[tuple[str, str, str], datetime | None]] = {}
    for full in keys:
        org, ns, agent, user_id, _session, key = full
        wanted = by_ns.setdefault((org, ns), {})
        cutoff = created_by.get(full) if created_by else None
        prior = wanted.get((agent, user_id, key))
        if prior is not None and cutoff is not None:
            cutoff = max(prior, cutoff)  # two sessions share these rows: retire the most
        wanted[(agent, user_id, key)] = cutoff
    written = 0
    for (org, ns), wanted in by_ns.items():
        live = await query_all_sliced(
            ch,
            entity_vectors_live_sql(),
            {"org": org, "ns": ns, "keys": sorted({k for _, _, k in wanted})},
            "keys",
        )
        rows = []
        for r in live:
            ident = (str(r.get("agent")), str(r.get("user_id")), str(r.get("memory_key")))
            if ident not in wanted:
                continue
            cutoff, created = wanted[ident], r.get("created_at")
            if (
                cutoff is not None
                and isinstance(created, datetime)
                and _naive_utc(created) > cutoff
            ):
                continue
            rows.append({**r, "tombstoned_at": ts})
        if rows:
            await ch.insert(
                "loom.entity_vectors",
                rows,
                settings=committed_insert_settings(),
            )
            written += len(rows)
    return written


async def unsupersede_embeddings(
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    memory_key: str,
    *,
    status: str = "active",
    ch: _CHClient | None = None,
) -> int:
    """Inverse of the supersede re-emit for one key: every live
    memory_embeddings row goes back to `status` (the restored memory row's:
    `active`, `conflicted` or `duplicate`) with the retirement
    stamp cleared, so recall sees it again. A row already so is left as it is: an Undo
    finished again writes nothing. Returns rows re-emitted."""
    ch = ch or _default_client()
    rows = await live_embedding_rows_for_key(
        ch,
        org=org,
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        memory_key=memory_key,
    )
    out = [
        build_embedding_row(
            **(
                {c: val for c, val in r.items() if c in EMBEDDING_PERSISTED_COLS}
                | {"status": status, "invalid_at": None, "version": reemit_version(r)}
            )
        )
        for r in rows
        if r.get("status") != status or r.get("invalid_at") is not None
    ]
    if out:
        out = await insert_embedding_rows(out, ch=ch)
        await retire_copies_under_unembedded_heads(out, ch=ch)
    return len(out)


async def embedding_mirror_for_keys(
    org: str,
    namespace: str,
    memory_keys: list[str],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every live `memory_embeddings` row under the keys, with the identity
    tuple and the status the MIRROR carries — what the search leg's own
    predicate sees. `SELECT *` so a row can be re-emitted
    with only its status changed (the `supersede_duplicates` pattern). A form field of
    keys a statement."""
    keys = sorted({str(k) for k in memory_keys if k})
    ch = ch or _default_client()
    return await query_all_sliced(
        ch,
        """
        SELECT * FROM loom.memory_embeddings FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND memory_key IN {keys:Array(String)}
          AND tombstoned_at IS NULL
        """,
        {"org": org, "ns": namespace, "keys": keys},
        "keys",
    )


async def restamp_embedding_rows(
    rows: list[dict[str, Any]],
    *,
    status: str,
    version: int,
    ch: _CHClient | None = None,
) -> int:
    """Re-emit mirror rows with `status` at `version` — an insert, never an
    in-place ALTER (those diverge under FINAL). `duplicate` hides a row from
    search, so this is a retire: `version` is the memory row's that caused it
    (or one drawn before the caller's scan), and rows at or above it are kept.
    Every other persisted column is carried forward. Returns the rows written."""
    overrides = {"status": status, "version": int(version)}
    out = [row for r in rows if (row := _copy_row(r, overrides)) is not None]
    if out:
        out = await insert_embedding_rows(out, ch=ch)
        await retire_copies_under_unembedded_heads(out, ch=ch)
    return len(out)


async def live_vectors(
    org: str,
    namespace: str,
    idents: list[KeyInNamespace],
    *,
    model: str,
    sequential: bool = True,
    ch: _CHClient | None = None,
) -> dict[KeyInNamespace, list[float]]:
    """The live vector of `model` of each (agent, user_id, session_id, memory_key), read
    with sequential consistency. A key keeps a live row per model; another model's is in
    another space. `sequential` off reads without it, for a caller that tolerates a
    replica's lag."""
    rows = await _live_vector_rows(org, namespace, idents, model, sequential=sequential, ch=ch)
    return {key_in_namespace(r): list(r["embedding"]) for r in rows}


async def published_vectors(
    org: str,
    namespace: str,
    revisions: Sequence[Mapping[str, Any]],
    *,
    model: str,
    ch: _CHClient | None = None,
) -> list[list[float] | None]:
    """The live vector of `model` of each revision's key (`live_vectors`) when it is one of
    the revision's text, by content hash: what a semantic admission measures a gap's
    published rows by. An empty vector when ClickHouse holds none of that text: the key has
    no live row (deleted since, or never held, as for a key a restore brings back), or its
    live row is a stub, or another text's, such as the one a restore replaced until the
    restore's send writes its stub (a restore commits no search document). A check reading
    ClickHouse finds no peer there either. None when the key has a live vector and a hash,
    the revision's or the vector's, is a placeholder, which proves neither a shared text nor
    another (`_mirrored`)."""
    idents = sorted({key_in_namespace(r) for r in revisions})
    rows = await _live_vector_rows(org, namespace, idents, model, sequential=True, ch=ch)
    live = {key_in_namespace(r): r for r in rows}
    out: list[list[float] | None] = []
    for r in revisions:
        row = live.get(key_in_namespace(r))
        if row is None or not row["embedding_dim"]:
            out.append([])  # no vector of any text, whatever the hashes
            continue
        sha = hash_text(r.get("content_sha256"))
        held = hash_text(row["content_sha256"])
        if not (is_content_hash(sha) and is_content_hash(held)):
            out.append(None)
        elif held != sha:
            out.append([])
        else:
            out.append(list(row["embedding"]))
    return out


async def _live_vector_rows(
    org: str,
    namespace: str,
    idents: list[KeyInNamespace],
    model: str,
    *,
    sequential: bool,
    ch: _CHClient | None,
) -> list[Any]:
    from server.memory.store.sql import _SEQUENTIAL

    if not idents:
        return []
    # Sort-key columns, in PREWHERE as EMB_KEY_PREWHERE's are.
    return await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT agent, user_id, session_id, memory_key, content_sha256, embedding_dim, embedding
        FROM loom.memory_embeddings FINAL
        PREWHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND embedding_model = {{model:String}}
          AND (agent, user_id, session_id, memory_key)
              IN {{ids:Array(Tuple(String, String, String, String))}}
        WHERE tombstoned_at IS NULL {_SEQUENTIAL if sequential else ""}
        """,
        {"org": org, "ns": namespace, "ids": idents, "model": model},
        "ids",
    )


async def namespace_vector_rows(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """Every row of the namespace's memory vectors: an upper bound of what the fact leg's
    vector scan of it reads (the chunk leg's `memory_chunks` are not counted). A scan of one
    scope reads up to all of them, as the sort key holds the scope after the agent, user and
    session, so the index skips the other scope's granules only as far as those sort them
    apart. The scan filters tombstones after the head test (`fact_sql.head_test_sql`), so
    tombstoned rows and versions not yet merged away count; another model's rows count too,
    though the index may skip some of their granules."""
    row = await (ch or _default_client()).query_one(
        "SELECT count() AS vector_rows FROM loom.memory_embeddings "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": org, "ns": namespace},
    )
    return int(row["vector_rows"]) if row else 0


async def holds_user_rows(
    org: str,
    namespaces: Sequence[str],
    statuses: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> bool:
    """Whether any of `namespaces` holds a live memory vector of one user (a `user_id`
    other than `-`) in one of `statuses`, the ones the search serves. Read without
    `FINAL`: a version a later one replaced or tombstoned answers until the two merge, so
    the answer can overstate for that long, never understate. The sort key holds the
    user after the agent, so a namespace whose every row is `-` is read whole, its user
    column alone."""
    if not namespaces:
        return False
    row = await (ch or _default_client()).query_one(
        "SELECT 1 AS held FROM loom.memory_embeddings "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND user_id != '-' "
        "AND tombstoned_at IS NULL AND status IN {statuses:Array(String)} "
        "LIMIT 1",
        {"org": org, "nss": sorted(set(namespaces)), "statuses": list(statuses)},
    )
    return row is not None
