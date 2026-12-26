"""Every statement of `loom.content_screen_terms`, an org's outbound screen terms and
detector actions (`server.knowledge.domain.screen`), with its row builder.

The reads decide what an answer for a shared audience may carry, so each runs with the
query condition cache off and sequential consistency: a change made through one replica
applies to the next screen on any replica. Each reads one org's rows by the sort key's
prefix.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Final

from server.core.ch import decision_settings
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.screen import DETECTOR_ID_PREFIX, Action

TABLE: Final = "loom.content_screen_terms"
_COLUMNS: Final = "term_id, term, action, author, created_at"


def _settings() -> dict[str, int]:
    return {**decision_settings(), "select_sequential_consistency": 1}


def term_row(
    org: str, term_id: str, term: str, action: Action, author: str, *, removed: bool = False
) -> dict[str, Any]:
    """The one row builder of the table, every column filled: a term, a detector's action
    (`term_id` 'detector:<kind>', no term) or, with `removed`, the tombstone of either.
    `created_at` is when this row was written."""
    now = time.time_ns()
    return {
        "org": org,
        "term_id": term_id,
        "term": term,
        "action": action,
        "author": author,
        "created_at": datetime.fromtimestamp(now / 1e9, UTC),
        "removed": int(removed),
        "version": now,
    }


async def probe(org: str, *, ch: _CHClient | None = None) -> tuple[int, int]:
    """(the newest version, the row count) of `org`'s rows, tombstones included: what
    changes whenever the list does, read without merging."""
    row = await (ch or _default_client()).query_all(
        f"SELECT max(version) AS v, count() AS n FROM {TABLE} WHERE org = {{org:String}}",
        params={"org": org},
        settings=_settings(),
    )
    return (int(row[0]["v"] or 0), int(row[0]["n"] or 0)) if row else (0, 0)


async def load(org: str, cap: int, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """`org`'s live rows, terms and detector actions alike, by id, at most `cap`."""
    return await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND removed = 0 ORDER BY term_id LIMIT {cap:UInt32}",
        params={"org": org, "cap": cap},
        settings=_settings(),
    )


async def page(
    org: str, *, after: str, limit: int, contains: str = "", ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """`org`'s live terms after the id `after`, by id, at most `limit`; with `contains`,
    only those holding it, compared without case. No detector row."""
    params: dict[str, Any] = {
        "org": org,
        "detector": DETECTOR_ID_PREFIX,
        "after": after,
        "limit": limit,
    }
    where = ""
    if contains:
        where = " AND positionCaseInsensitiveUTF8(term, {contains:String}) > 0"
        params["contains"] = contains
    return await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND removed = 0 AND NOT startsWith(term_id, {detector:String}) "
        f"AND term_id > {{after:String}}{where} ORDER BY term_id LIMIT {{limit:UInt32}}",
        params=params,
        settings=_settings(),
    )


async def write(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One synchronous insert of `rows` (`term_row`), acknowledged once stored, so the
    next probe on any replica sees it."""
    if rows:
        await (ch or _default_client()).insert(
            TABLE, list(rows), settings={"async_insert": 0, "wait_for_async_insert": 1}
        )


__all__ = ["TABLE", "load", "page", "probe", "term_row", "write"]
