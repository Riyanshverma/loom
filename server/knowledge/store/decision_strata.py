"""loom.decision_strata: a namespace's measurement tasks of mined decisions
(`server.knowledge.app.decision_strata` draws and reports them,
`server.knowledge.app.decision_labels` labels them; docs/features/memory/decision-strata.md).

Every statement of the table is here, and the three reads a draw takes its documents by:
`document_candidates` over the live documents a list scans, `linked_addresses` over the
link ends of the documents it sampled, and `documents_at` over the documents those ends
name. Each takes the namespaces' own rows the request's label condition keeps (`_names`;
a link copies the label columns of the item that states it), and both document reads
leave out the copies the caller's `exclude` term withholds: a draw never takes a document
or follows a link its caller's list leaves out. Both also leave out a document holding a
detected hidden passage, which a report never scores. Every read of the table binds the org, the
namespace and the task, selects named columns and reads `FINAL` without merging across
partitions: every row of a task carries its `expires_at`, so a task lies in one part. A
row is inserted without `version`, which the column default stamps, and without `ts` but
for a report row, whose writer stamps it to answer with the time the row holds.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, Final

from server.core import ch, ch_params, label_scope
from server.core.repo_base import query_all_sliced
from server.knowledge.domain.decision_strata import ORIGIN_KEYS
from server.knowledge.domain.kinds import created_date_kinds
from server.knowledge.domain.source_fields import created_sql
from server.knowledge.store.documents import excluded_sql, holds_hidden_sql, list_filters_sql

TABLE: Final = "loom.decision_strata"
# A task's rows share one monthly part.
FINAL_SETTINGS: Final = {"do_not_merge_across_partitions_select_final": 1}
# Each row names its identity, its writer and its expiry; the insert refuses one without.
REQUIRED: Final = frozenset(
    {
        "org",
        "namespace",
        "task_id",
        "row_kind",
        "item_id",
        "labeller",
        "actor",
        "source_class",
        "user_id",
        "expires_at",
    }
)
# Every column a task or item row is written with and read back by: a row that replaces
# another copies each of them.
COLUMNS: Final = (
    "task_id",
    "row_kind",
    "item_id",
    "labeller",
    "item_kind",
    "origin",
    "item_namespace",
    "source_uri",
    "revision",
    "source_name",
    "set_id",
    "per_item",
    "memory_id",
    "memory_key",
    "body",
    "state",
    "actor",
    "source_class",
    "agent",
    "user_id",
    "session_id",
    "expires_at",
)
# Each column a task or item row may leave at its default, with that default: every row of
# one insert is built over them, so each names the same columns (the client takes the
# column list from the first row).
BLANK: Final = {
    "item_id": "",
    "labeller": "",
    "item_kind": "",
    "origin": "",
    "item_namespace": "",
    "source_uri": "",
    "revision": 0,
    "source_name": "",
    "set_id": "",
    "per_item": 0,
    "memory_id": "",
    "memory_key": "",
    "body": "",
    "state": "",
}
# The columns of an item row that every claim, label and adjudication row on it copies,
# so a privacy removal of its address takes them with one keyed delete.
ITEM_COLUMNS: Final = (
    "task_id",
    "item_id",
    "item_kind",
    "origin",
    "item_namespace",
    "source_uri",
    "revision",
    "source_name",
    "set_id",
    "per_item",
    "memory_id",
    "memory_key",
    "expires_at",
)
_SCOPE: Final = "org = {org:String} AND namespace = {ns:String}"
_TASK_ROWS: Final = f"SELECT {', '.join(COLUMNS)} FROM {TABLE} FINAL WHERE {_SCOPE} AND"
# The open task first, then the newest drawn.
_LATEST: Final = (
    f"{_TASK_ROWS} row_kind = 'task'"
    " ORDER BY state = 'open' DESC, expires_at DESC, task_id DESC LIMIT 1"
)
_TASK: Final = f"{_TASK_ROWS} task_id = {{task:String}} AND row_kind = 'task' LIMIT 1"
_ITEMS: Final = (
    f"{_TASK_ROWS} task_id = {{task:String}} AND row_kind = 'item' AND item_id > {{after:String}}"
    " ORDER BY item_id LIMIT {lim:UInt32}"
)
# The task's item rows, for a subquery.
_TASK_ITEMS: Final = (
    f"FROM {TABLE} FINAL WHERE {_SCOPE} AND task_id = {{task:String}} AND row_kind = 'item'"
)
# The task's item, claim, label and adjudication rows, each with when it was written (a
# claim's seat is by its time).
_FROM_TASK_SETS: Final = (
    f" FROM {TABLE} FINAL WHERE {_SCOPE} AND task_id = {{task:String}}"
    " AND row_kind IN ('item', 'claim', 'label', 'adjudication')"
)
# Every column of those rows: a report reads them all.
_TASK_SETS: Final = f"SELECT {', '.join(COLUMNS)}, ts{_FROM_TASK_SETS}"
# Those rows of some sets (`%s`), found by their items' ids, read from the sets' item rows:
# `item_id` is in the sort key and `set_id` is not, so the read skips the rest of the
# task's rows and their label bodies.
_SET_ROWS: Final = f"{_TASK_SETS} AND item_id IN (SELECT item_id {_TASK_ITEMS} AND set_id IN %s)"
_SETS: Final = "{sets:Array(String)}"
# The columns of the task's rows that its progress counts: no label's body.
_PROGRESS: Final = (
    "SELECT row_kind, item_id, set_id, origin, item_kind, item_namespace, source_uri,"
    f" memory_id, labeller, state, ts{_FROM_TASK_SETS}"
)
# The task's latest report: its body and when it was written.
_REPORT: Final = (
    f"SELECT body, ts FROM {TABLE} FINAL WHERE {_SCOPE} AND task_id = {{task:String}}"
    " AND row_kind = 'report' AND item_id = '' AND labeller = '' LIMIT 1"
)
# The set of one item, by the item's row.
_SET_OF_ITEM: Final = f"(SELECT set_id {_TASK_ITEMS} AND item_id = {{item:String}})"
# A page of the sets of a kind in which a labeller's newest claim row holds the set, to
# label or to adjudicate it, by set id.
_HELD_BY: Final = f"""
SELECT DISTINCT set_id
FROM {TABLE} FINAL
WHERE {_SCOPE} AND task_id = {{task:String}} AND row_kind = 'claim'
  AND labeller = {{labeller:String}} AND state IN ('held', 'adjudicating')
  AND item_kind = {{kind:String}} AND set_id > {{after:String}}
ORDER BY set_id
LIMIT {{limit:UInt32}}"""
# A claim's scan of the task's items of a kind and their claims: each item with its state,
# its address, set and decision, and its set's place in the labeller's own hash order of
# the task's seed, each claim with its labeller, state and time.
_CLAIM_SCAN: Final = f"""
SELECT row_kind, labeller, state, ts, {", ".join(ITEM_COLUMNS)},
       cityHash64({{seed:UInt64}}, set_id, {{labeller:String}}) AS h
FROM {TABLE} FINAL
WHERE {_SCOPE} AND task_id = {{task:String}} AND row_kind IN ('item', 'claim')
  AND item_kind = {{kind:String}}"""
# The origin keys' values of a document, as `lineage.origin_of` reads them.
_ORIGIN_VALUES: Final = ", ".join(f"JSONExtractString(metadata, '{k}') AS {k}" for k in ORIGIN_KEYS)
_SOURCE_NAME: Final = "JSONExtractString(metadata, 'source_name')"
_CREATED: Final = created_sql("metadata")
# A document's item time, as a lineage edge holds it (`lineage.item_time_of`): a meeting
# copy's start when it records one, else its source date (`dated_at`). Both samples of a
# rule take their window by it.
_ITEM_TIME: Final = (
    "if(JSONExtractString(metadata, 'source_kind') IN {created_kinds:Array(String)}"
    f" AND {_CREATED} IS NOT NULL, {_CREATED}, dated_at)"
)
# The live documents of the namespaces (`/*names*/`) and sources with their item time in
# the window, each with its source and origin keys, in the draw's hash order; `LIMIT BY`
# gives each value tuple of the origin keys its own first rows, so a small origin is never
# crowded out by a large one.
_CANDIDATES: Final = f"""
SELECT namespace, source_uri, {_SOURCE_NAME} AS source_name, {_ORIGIN_VALUES},
       cityHash64({{seed:UInt64}}, namespace, source_uri) AS h
FROM loom.documents FINAL
WHERE org = {{org:String}} AND /*names*/
  AND {_SOURCE_NAME} IN {{sources:Array(String)}}
  AND {_ITEM_TIME} BETWEEN {{since:DateTime64(3)}} AND {{until:DateTime64(3)}}/*where*/
ORDER BY h, namespace, source_uri
LIMIT {{per:UInt32}} BY {", ".join(ORIGIN_KEYS)}"""


def _cut(address: str) -> str:
    """`address` before its first `#`, trimmed of spaces and lower-cased: every spelling
    of one canonical address (`addresses.canonical`) cuts to the same text."""
    return f"lowerUTF8(trimBoth(splitByChar('#', {address})[1]))"


# The live documents of the namespace (`/*names*/`) and sources whose address cuts as one
# of the addresses does: every document at one of them, and others the caller tells apart
# by the address key. One scan: the addresses are bound whole, in as many form fields as
# they take (`ch_params.bound_rows`).
_AT: Final = f"""
SELECT namespace, source_uri, {_SOURCE_NAME} AS source_name, {_ORIGIN_VALUES}
FROM loom.documents FINAL
WHERE org = {{org:String}} AND /*names*/
  AND {_SOURCE_NAME} IN {{sources:Array(String)}} AND superseded_at IS NULL
  AND {_cut("source_uri")} IN (SELECT {_cut("address")} FROM (/*addresses*/))/*where*/"""
# The other ends of the live links one of the namespace's own items (`/*names*/`) asserts
# at each key, items only (an entity end names no document), each pair once, in the draw's
# hash order.
_LINKED: Final = """
SELECT end_key, other_key, other_address
FROM loom.item_link_ends FINAL
WHERE org = {org:String} AND end_key IN {keys:Array(UInt64)} AND /*names*/
  AND removed = 0 AND NOT startsWith(other_address, 'entity:')
GROUP BY end_key, other_key, other_address
ORDER BY end_key, cityHash64({seed:UInt64}, {ns:String}, other_address), other_address
LIMIT {per:UInt32} BY end_key"""


async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
    """Insert `rows` as built; the column defaults stamp `version`, and `ts` on a row
    built without one."""
    await ch.get_client().insert(TABLE, list(rows), required_columns=REQUIRED)


async def latest_task(org: str, namespace: str) -> dict[str, Any] | None:
    """The namespace's open task row, else its newest closed one; None for none. A draw
    decides by it whether a task is open, right after another call wrote one, so it is a
    decision read with sequential consistency."""
    with ch.own_write_reads(), ch.decision_reads():
        rows = await ch.get_client().query_all(
            _LATEST, {"org": org, "ns": namespace}, settings=dict(FINAL_SETTINGS)
        )
    return rows[0] if rows else None


async def task(org: str, namespace: str, task_id: str) -> dict[str, Any] | None:
    """The namespace's task row of `task_id`; None for a task of another namespace or none.
    A get or a close decides by it whether the task exists and a close whether it writes,
    so it is a decision read with sequential consistency."""
    with ch.own_write_reads(), ch.decision_reads():
        rows = await ch.get_client().query_all(
            _TASK, {"org": org, "ns": namespace, "task": task_id}, settings=dict(FINAL_SETTINGS)
        )
    return rows[0] if rows else None


async def items_page(
    org: str, namespace: str, task_id: str, *, after: str, limit: int
) -> list[dict[str, Any]]:
    """At most `limit` item rows of the task past item id `after`, in item id order. A
    draw answers by it right after its insert, so it reads with sequential consistency."""
    with ch.own_write_reads():
        return await ch.get_client().query_all(
            _ITEMS,
            {"org": org, "ns": namespace, "task": task_id, "after": after, "lim": limit},
            settings=dict(FINAL_SETTINGS),
        )


async def progress(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
    """The task's item, claim, label and adjudication rows without their bodies:
    `row_kind`, `item_id`, `set_id`, `origin`, `item_kind`, `item_namespace`, `source_uri`,
    `memory_id`, `labeller`, `state` and `ts`. A draw answers by it right after its
    insert, so it reads with sequential consistency."""
    with ch.own_write_reads():
        return await ch.get_client().query_all(
            _PROGRESS,
            {"org": org, "ns": namespace, "task": task_id},
            settings=dict(FINAL_SETTINGS),
        )


async def _names(org: str, namespaces: Sequence[str], params: dict[str, Any]) -> str:
    """The namespace condition of a draw's document read: the request's label condition
    over the rows of `namespaces` themselves, no shadow's, its values set in `params`. A
    row whose removal lapsed for the caller is left out, as `knowledge.list` leaves it out."""
    scope = label_scope.without_shadows(await label_scope.scope(org, namespaces))
    return label_scope.namespaces_sql(scope, params)


def _without_hidden(params: dict[str, Any]) -> str:
    """' AND …' leaving out a document whose hidden spans list a detected passage
    (`documents.holds_hidden_sql`, as `ds.hides_passages` reads them): a report scores no
    such document, so the draw does not ask anyone to label it."""
    return f" AND NOT ({holds_hidden_sql(params)})"


async def document_candidates(
    org: str,
    namespaces: Sequence[str],
    sources: Sequence[str],
    *,
    seed: int,
    per: int,
    since: datetime,
    until: datetime,
    exclude: Callable[[dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    """The live documents of `namespaces` written by one of `sources` whose item time
    (`_ITEM_TIME`) is within [since, until] (naive UTC), as `knowledge.list` scans them under
    either authority and the request's label condition (`_names`), less those `exclude`
    leaves out (`documents.excluded_sql`) and those that hold a detected hidden passage
    (`_without_hidden`), each with its `source_name`, its `ORIGIN_KEYS` values and `h`,
    its place in the hash order of `seed`: in that order, at most `per` for each value
    tuple of the origin keys."""
    if not namespaces or not sources:
        return []
    params: dict[str, Any] = {
        "org": org,
        "sources": list(sources),
        "seed": seed,
        "per": per,
        "created_kinds": list(created_date_kinds()),
        "since": since,
        "until": until,
    }
    names = await _names(org, namespaces, params)
    where = list_filters_sql(
        params, include_superseded=False, tag_filter=None, tags_none=(), dated=None
    )
    where += excluded_sql(params, exclude) + _without_hidden(params)
    sql = _CANDIDATES.replace("/*names*/", names).replace("/*where*/", where)
    return await ch.get_client().query_all(sql, params)


async def documents_at(
    org: str,
    namespace: str,
    sources: Sequence[str],
    addresses: Sequence[str],
    *,
    exclude: Callable[[dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    """The live documents of `namespace` written by one of `sources` whose address is a
    spelling of one of `addresses` (canonical), each with its `source_name` and its
    `ORIGIN_KEYS` values; also some that only cut alike (`_cut`), which the caller tells
    apart by the address key. Only rows the request's label condition keeps (`_names`)
    and `exclude` does not leave out, and that hold no detected hidden passage
    (`_without_hidden`). One statement, which scans the namespace once; none for no
    address."""
    if not addresses or not sources:
        return []
    params: dict[str, Any] = {"org": org, "sources": list(sources)}
    names = await _names(org, [namespace], params)
    bound = ch_params.bound_rows(
        params, "addresses", ("address",), ("String",), [(a,) for a in addresses]
    )
    sql = (
        _AT.replace("/*names*/", names)
        .replace("/*addresses*/", bound)
        .replace("/*where*/", excluded_sql(params, exclude) + _without_hidden(params))
    )
    return await ch.get_client().query_all(sql, params)


async def linked_addresses(
    org: str, namespace: str, keys: Sequence[int], *, seed: int, per: int
) -> list[dict[str, Any]]:
    """For each address key of `keys`, the items at the other end of the live links an
    item of `namespace` asserts there, in either direction, of the rows the request's
    label condition keeps (`_names`): rows of `end_key`, `other_key` and `other_address`
    (canonical), at most `per` a key, in the hash order of `seed`."""
    if not keys:
        return []
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": list(keys),
        "seed": seed,
        "per": per,
    }
    names = await _names(org, [namespace], params)
    return await query_all_sliced(
        ch.get_client(), _LINKED.replace("/*names*/", names), params, "keys"
    )


async def set_rows(
    org: str, namespace: str, task_id: str, set_ids: Sequence[str]
) -> list[dict[str, Any]]:
    """Every item, claim, label and adjudication row of the task's sets `set_ids`, each
    with its `ts`. A claim decides what the caller may act on, right after a write of
    their own or another labeller's, so it is a decision read with sequential
    consistency."""
    if not set_ids:
        return []
    with ch.own_write_reads(), ch.decision_reads():
        return await ch.get_client().query_all(
            _SET_ROWS % _SETS,
            {"org": org, "ns": namespace, "task": task_id, "sets": sorted(set(set_ids))},
            settings=dict(FINAL_SETTINGS),
        )


async def item_set_rows(
    org: str, namespace: str, task_id: str, item_id: str
) -> list[dict[str, Any]]:
    """`set_rows` of the set holding item `item_id`; none for an item the task does not
    hold."""
    with ch.own_write_reads(), ch.decision_reads():
        return await ch.get_client().query_all(
            _SET_ROWS % _SET_OF_ITEM,
            {"org": org, "ns": namespace, "task": task_id, "item": item_id},
            settings=dict(FINAL_SETTINGS),
        )


async def held_by(
    org: str, namespace: str, task_id: str, labeller: str, kind: str, *, after: str, limit: int
) -> list[str]:
    """The task's sets of `kind` in which `labeller` holds a claim: the first `limit` by
    set id past `after`."""
    with ch.own_write_reads(), ch.decision_reads():
        rows = await ch.get_client().query_all(
            _HELD_BY,
            {
                "org": org,
                "ns": namespace,
                "task": task_id,
                "labeller": labeller,
                "kind": kind,
                "after": after,
                "limit": limit,
            },
            settings=dict(FINAL_SETTINGS),
        )
    return [str(r["set_id"]) for r in rows]


async def claim_scan(
    org: str, namespace: str, task_id: str, *, kind: str, labeller: str, seed: int
) -> list[dict[str, Any]]:
    """The task's item and claim rows of `kind`: `row_kind`, `labeller`, `state`, `ts`,
    the `ITEM_COLUMNS`, and `h`, the set's place in the hash order of `seed` and
    `labeller`, so two labellers scan the sets in different orders. It reads the caller's
    own claims right after they wrote them, so it is a decision read with sequential
    consistency: a set they just claimed never reads as free to them."""
    with ch.own_write_reads(), ch.decision_reads():
        return await ch.get_client().query_all(
            _CLAIM_SCAN,
            {
                "org": org,
                "ns": namespace,
                "task": task_id,
                "kind": kind,
                "labeller": labeller,
                "seed": seed,
            },
            settings=dict(FINAL_SETTINGS),
        )


async def task_sets(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
    """Every item, claim, label and adjudication row of the task, each with its `ts`: what
    a report scores."""
    return await ch.get_client().query_all(
        _TASK_SETS, {"org": org, "ns": namespace, "task": task_id}, settings=dict(FINAL_SETTINGS)
    )


async def stored_report(org: str, namespace: str, task_id: str) -> dict[str, Any] | None:
    """The task's latest report row, `body` and `ts`; None before the first. It sees a
    report this caller just wrote."""
    with ch.own_write_reads():
        rows = await ch.get_client().query_all(
            _REPORT, {"org": org, "ns": namespace, "task": task_id}, settings=dict(FINAL_SETTINGS)
        )
    return rows[0] if rows else None
