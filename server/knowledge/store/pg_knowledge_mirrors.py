"""The mirror registry under the Postgres authority: loom.knowledge_mirrors, one row per
namespace and mirror (`server/knowledge/store/mirrors.py` branches here). Forgetting a
mirror marks its row `deleted`, which keeps its name until the namespace's erasure. A read
binding text Postgres cannot store answers as for no row; a write refuses it with 422."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core import namespace_creation, pg
from server.core.errors import ValidationError

TABLE = "loom.knowledge_mirrors"


async def mirrors_of(org: str, namespaces: Sequence[str], *, live_only: bool) -> dict[str, str]:
    names = [n for n in namespaces if not pg.unstorable(n)]
    if pg.unstorable(org) or not names:
        return {}
    live = " AND NOT deleted" if live_only else ""
    rows = await pg.fetch(
        f"SELECT mirror, namespace FROM {TABLE} WHERE org = $1 AND namespace = ANY($2::text[])"
        f"{live} ORDER BY mirror",
        org,
        names,
    )
    return {str(r["mirror"]): str(r["namespace"]) for r in rows}


async def owners_of(
    keys: Sequence[tuple[str, str]], *, live_only: bool = False
) -> dict[tuple[str, str], str]:
    """The namespace of each (org, mirror) of `keys` with a row, `deleted` or not, or with
    `live_only` not."""
    keys = [k for k in dict.fromkeys(keys) if not pg.unstorable(k)]
    if not keys:
        return {}
    live = " WHERE NOT m.deleted" if live_only else ""
    rows = await pg.fetch(
        f"SELECT m.org, m.mirror, m.namespace FROM {TABLE} AS m "
        "JOIN unnest($1::text[], $2::text[]) AS k(org, mirror) "
        f"ON m.org = k.org AND m.mirror = k.mirror{live}",
        [o for o, _ in keys],
        [m for _, m in keys],
    )
    return {(str(r["org"]), str(r["mirror"])): str(r["namespace"]) for r in rows}


async def any_live() -> bool:
    return await pg.fetchval(f"SELECT 1 FROM {TABLE} WHERE NOT deleted LIMIT 1") is not None


async def write(org: str, mirrors: Mapping[str, str], *, deleted: bool) -> None:
    """Each mirror ({mirror: namespace}) live, or `deleted`. A live mirror is a namespace of
    its own, which the creation hooks (`namespace_creation`) see in the same transaction."""
    if pg.unstorable([org, dict(mirrors)]):
        raise ValidationError(
            "a mirror's org or namespace holds a NUL character or a lone surrogate, which "
            "Postgres cannot store"
        )
    async with pg.transaction() as conn:
        await conn.execute(
            f"INSERT INTO {TABLE} (org, namespace, mirror, deleted) "
            "SELECT $1, ns, mirror, $4 FROM unnest($2::text[], $3::text[]) AS m(ns, mirror) "
            "ON CONFLICT (org, namespace, mirror) DO UPDATE SET deleted = EXCLUDED.deleted, "
            "written_at = now()",
            org,
            list(mirrors.values()),
            list(mirrors),
            deleted,
        )
        after = [] if deleted else await namespace_creation.created(conn, org, list(mirrors))
    await namespace_creation.committed(after)


async def copy(conn: Any, found: Sequence[tuple[str, str, str, bool, datetime]]) -> int:
    """Rows (org, namespace, mirror, deleted, written_at) Postgres does not hold yet."""
    if not found:
        return 0
    columns = [list(c) for c in zip(*found, strict=True)]
    inserted = await conn.fetch(
        f"INSERT INTO {TABLE} (org, namespace, mirror, deleted, written_at) SELECT * FROM "
        "unnest($1::text[], $2::text[], $3::text[], $4::boolean[], $5::timestamptz[]) "
        "ON CONFLICT (org, namespace, mirror) DO NOTHING RETURNING 1",
        *columns,
    )
    return len(inserted)
