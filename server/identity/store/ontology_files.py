"""Repository for loom.ontology_files: the last applied version of each ontology file per
namespace, one live row per (org, namespace, source), the latest `applied_at` current.

`namespace.apply_ontology` writes a row after its terms when it was sent a source label;
`namespace.list_ontology`'s `files` and a plan's `last_applied` read them. Every statement
filters on `(org, namespace)`, a prefix of the table's key, from the caller's checked
input.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from server.core.repo_base import _CHClient, _default_client

TABLE: Final = "loom.ontology_files"
# Every column an apply writes.
ROW_COLUMNS: Final = (
    "org",
    "namespace",
    "source",
    "commit_sha",
    "plan_sha256",
    "terms_written",
    "applied_by",
    "applied_at",
)
# The most sources a listing returns; one more row read says the list was cut.
FILES_LISTED: Final = 100


async def files(
    org: str, namespace: str, *, source: str | None = None, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The applied versions of the namespace's files, latest first: every source, at most
    `FILES_LISTED` + 1 rows (the last one read says the list was cut), or with `source`
    that one source's row alone, never cut."""
    ch = ch or _default_client()
    where = "org = {org:String} AND namespace = {ns:String}"
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit": FILES_LISTED + 1}
    if source is not None:
        where += " AND source = {source:String}"
        params["source"] = source
    rows: list[dict[str, Any]] = await ch.query_all(
        "SELECT source, commit_sha, plan_sha256, terms_written, applied_by, applied_at "
        f"FROM {TABLE} FINAL WHERE {where} ORDER BY applied_at DESC LIMIT {{limit:UInt32}}",
        params=params,
    )
    return rows


async def record(row: Mapping[str, Any], *, ch: _CHClient | None = None) -> None:
    """Write one applied version; `row` holds exactly `ROW_COLUMNS`."""
    if set(row) != set(ROW_COLUMNS):
        raise ValueError(f"an applied file row holds {sorted(set(row) ^ set(ROW_COLUMNS))} wrongly")
    ch = ch or _default_client()
    await ch.insert(TABLE, [dict(row)])


def applied_row(
    org: str,
    namespace: str,
    *,
    source: str,
    commit: str,
    plan_sha256: str,
    terms_written: int,
    applied_by: str,
    applied_at: datetime,
) -> dict[str, Any]:
    """The row an apply records for its source."""
    return {
        "org": org,
        "namespace": namespace,
        "source": source,
        "commit_sha": commit,
        "plan_sha256": plan_sha256,
        "terms_written": terms_written,
        "applied_by": applied_by,
        "applied_at": applied_at,
    }
