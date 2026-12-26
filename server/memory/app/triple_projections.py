"""The triples and entity types a point write states, and the triples' reconcile when a
revision, an Undo or a follow changes what a row holds."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from server.core.ch_writes import async_insert_settings
from server.core.datetimes import naive_utc_now, parse_iso_dt
from server.core.error_summary import error_summary
from server.identity.app import namespace_ontology
from server.identity.app.namespace_ontology import relation_map_or_identity
from server.identity.domain.ontology_notes import named_set
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetResult
from server.memory.app import entity_resolution, graph_holders
from server.memory.app.projection_errors import (
    ProjectionScope,
    bulk_projection_payload,
    failed_projection,
    record_input_projection_failure,
    restated_repair_payload,
)
from server.memory.app.projection_failures import (
    TRIPLES_RECONCILE,
    TRIPLES_REOPEN,
)
from server.memory.app.projections import (
    as_bulk_write,
    close_triples,
    end_edges,
    end_triples_now,
    entity_triple_row,
    open_triples_among,
    reopen_triples,
    repair_intervals,
    restated_types,
    triple_row_link,
    write_entity_triples,
)
from server.memory.app.provenance import writer_actor
from server.memory.domain import triples_follow_rows as tfr
from server.memory.domain.entity_sentinels import public_entities
from server.memory.domain.graph_quality import is_single_valued_relation
from server.memory.store import entity_type_rows
from server.observability import degradations

if TYPE_CHECKING:
    from server.identity.domain.relation_map import RelationMap

log = logging.getLogger(__name__)


async def project_stated_relations(
    row: Mapping[str, Any],
    value: Any,
    relations: list[tfr.Triple],
    *,
    revised: bool,
    op: str,
    ch: Any,
) -> None:
    """Write the `relations` a point write states, as a `memory.bulk_set` entry's are:
    linked to `row` (the `loom.memory` row holding `value`), and through the interval
    repair, which may close an older single-valued fact and, under `newest_wins`,
    retire the rows behind it. A row that may not state graph facts (`states_graph_facts`:
    a proposal, expired, deleted, or `'high'` sensitivity) states none, while a live
    ended row (`valid_to` in the past) still states its historical interval as
    `memory.bulk_set` does. Then, for a row `revised`
    (it held a value before this write), the facts it held are reconciled with its
    new value (`close_dropped_facts`). It runs after the same-key supersession and
    before the follow of the rows it retired (`auto_resolution.follow_beside_response`),
    so the follow sees the successor these state. A first write is fenced on the
    value it states (`row`'s `content_sha256`), as its edges are: it states nothing once
    another write revised or retired the row, and is reconciled as a revision if that
    happened while it wrote. Fail-open: a failed write is recorded for the projection
    repair to replay."""
    if relations and graph_holders.states_graph_facts(row):
        # A revision closes what it dropped itself, after these land.
        if revised or await _holds_its_value(row, ch=ch):
            await _write_stated_relations(row, value, relations, op=op, ch=ch)
            # Overtaken while they were written: the revision's close may have run
            # before they landed, so close them as a revision would.
            if not revised and not await _holds_its_value(row, ch=ch):
                revised = True
    if revised:
        scope = ProjectionScope(
            org=row["org"], namespace=row["namespace"], agent=row["agent"], user_id=row["user_id"]
        )
        await reconcile_row_facts(scope, [str(row["memory_id"])], reopen=False, op=op, ch=ch)


async def project_stated_types(
    row: Mapping[str, Any],
    types: Mapping[str, str] | None,
    relations: Sequence[Sequence[str]],
    *,
    sent: Iterable[str] = (),
    revised: bool,
    also_named: Iterable[str] = (),
    keep_from: str | None,
    typed_at: datetime | None = None,
    op: str,
    ch: Any,
) -> None:
    """Write the types a point write states as type rows of `row`, stamped past the row's
    latest typing (`typed_after`): another replica's clock may run ahead. Over a key that
    held a row (`revised`) a map also clears what it leaves out (`restated_types`), since
    the row keeps its id and an earlier typing of its value votes again; with no map, a
    revision of the value hashed `keep_from` keeps that value's typing of the entities the
    row still names. Fail-open with no replay record (`entity_types_unwritten`)."""
    if (types is None and keep_from is None) or not graph_holders.states_graph_facts(row):
        return
    try:
        latest: datetime | None = None
        if types is None:
            named = named_set(public_entities(row.get("entities")), relations)
            stated, latest = await _kept_types(row, str(keep_from), named, ch=ch)
        elif revised:
            value = (str(row["memory_id"]), str(row["content_sha256"]))
            entities = [*public_entities(row.get("entities")), *public_entities(also_named)]
            typed = await entity_type_rows.typed_names(
                ch,
                org=row["org"],
                namespace=row["namespace"],
                values={value},
                names={*types, *named_set(entities, relations)},
            )
            stated = restated_types(types, sent, typed.named.get(value, set()))
            latest = typed.latest.get(value[0])
        else:  # a new key's id: no type row names it yet
            stated = dict(types)
        if stated:
            at = entity_type_rows.typed_after(latest, typed_at or row["updated_at"])
            await entity_type_rows.insert_rows(
                ch, entity_type_rows.type_rows(row, stated, typed_at=at)
            )
    except Exception as e:  # noqa: BLE001 — a projection; the write stands
        degradations.partial(op, "entity_types_unwritten", e)
        log.warning("%s: entity types not written: %s", op, error_summary(e))


async def _kept_types(
    row: Mapping[str, Any], previous: str, names: Collection[str], *, ch: Any
) -> tuple[dict[str, str], datetime | None]:
    """The typing the value hashed `previous` of `row`'s memory row gave each of `names`,
    of the types the namespace accepts, and the latest typing of those names in the row
    (`entity_type_rows.typing_of`). `({}, None)` with no names, while the vocabulary is
    unread, or while the namespace accepts no entity type (`typing_of` reads nothing then):
    a revision that sent no types then has nothing to carry over."""
    if not names:
        return {}, None
    snapshot = await namespace_ontology.snapshot_or_none(row["org"], row["namespace"])
    if snapshot is None:
        return {}, None
    return await entity_type_rows.typing_of(
        ch,
        org=row["org"],
        namespace=row["namespace"],
        memory_id=str(row["memory_id"]),
        content_sha256=previous,
        names=names,
        accepted=tuple(snapshot.types.accepted),
    )


async def _holds_its_value(row: Mapping[str, Any], *, ch: Any) -> bool:
    """Whether the stored row still holds `row`'s value (`graph_holders.HOLDS_VALUE`)."""
    version = [(str(row["memory_id"]), str(row["content_sha256"]))]
    key = (str(row["agent"]), str(row["user_id"]), str(row["session_id"]), str(row["memory_key"]))
    held = await graph_holders.rows_holding(
        row["org"], row["namespace"], version, ch=ch, holder=graph_holders.HOLDS_VALUE, key=key
    )
    return bool(held)


async def _write_stated_relations(
    row: Mapping[str, Any], value: Any, relations: list[tfr.Triple], *, op: str, ch: Any
) -> None:
    try:
        write, results = as_bulk_write(row, value, relations)
    except Exception as e:  # noqa: BLE001 — a projection; the write stands
        log.warning("%s: relations not projected: %s", op, error_summary(e))
        return
    ends = [str(t[i]) for t in relations for i in (0, 2)]
    try:
        # The triples store the names as written; the map only keeps reads current.
        await asyncio.gather(
            write_entity_triples(write, results, ch=ch),
            entity_resolution.resolve_entities_for_write(write.org, write.namespace, ends, ch=ch),
        )
    except Exception as e:  # noqa: BLE001 — a projection; the write stands
        log.warning(
            "%s: relations projection failed (recorded for repair): %s", op, error_summary(e)
        )
        await record_input_projection_failure(
            write,
            projection=failed_projection("entity_triples", e),
            error=e,
            memory_keys=[results[0].memory_key],
            payload=bulk_projection_payload(write, results, error=e),
            source_operation=op,
            source_resource_id=f"{op}:{results[0].memory_id}",
        )


async def reconcile_row_facts(
    input: Any,
    ids: list[str],
    *,
    reopen: bool,
    op: str,
    ch: Any,
    hashes: Mapping[str, str] | None = None,
    restored_at: datetime | None = None,
    restore_id: str | None = None,
) -> None:
    """Fail-open `reopen_held_facts` (`reopen`) or `close_dropped_facts` for the rows
    `ids` of `input`'s namespace. An Undo passes the time it restored at and the
    `content_sha256` each row had (`hashes`): a row revised since is left to its
    revision, now and on a replay. A failure is recorded for the projection repair with
    both and the Undo's id, which its replay finds its rows by. `restore_id`: the same
    for every call that finishes one restore, so a repeat writes no new markers."""
    restored_at, restore_id = restored_at or naive_utc_now(), restore_id or uuid.uuid4().hex
    try:
        if reopen:
            # Lazy: graph_undo imports this module at its top.
            from server.memory.app import graph_undo

            await graph_undo.reopen_held_facts(
                input, ids, ch=ch, restored_at=restored_at, restore_id=restore_id, hashes=hashes
            )
        else:
            await close_dropped_facts(input, ids, ch=ch)
    except Exception as e:  # noqa: BLE001 — a projection; the write stands
        log.warning("%s: facts not reconciled (recorded for repair): %s", op, error_summary(e))
        payload: dict[str, Any] = {"memory_ids": ids, "reopen": reopen}
        if reopen:
            payload["restored_at"] = restored_at.isoformat()
            payload["restore_id"] = restore_id
            payload["content_sha256"] = dict(hashes or {})
        # An Undo's or a fallback's markers whose repair failed: the closes it made.
        payload.update(restated_repair_payload(e))
        await record_input_projection_failure(
            input,
            projection=TRIPLES_RECONCILE,
            error=e,
            payload=payload,
            source_operation=op,
            source_resource_id=f"{op}:{ids[0]}",
        )


# The triples the rows {ids} link that are stored only as facet edges. A revision or a
# retirement closes no facet edge, so the reads that decide a close leave them out.
# This build writes no such link (`write_entity_triples`): the build before it would
# close the edge by one, so the readers ship first (rolling-upgrade rule 116).
FACET_LINKS_SQL = """
    SELECT subject, relation, object
    FROM loom.entity_triples
    WHERE org = {org:String} AND namespace = {ns:String}
      AND (subject, relation, object) IN (
          SELECT subject, relation, object
          FROM loom.entity_triple_rows
          WHERE org = {org:String} AND namespace = {ns:String}
            AND memory_id IN {ids:Array(UUID)})
    GROUP BY subject, relation, object
    HAVING countIf(provenance != 'facet') = 0
"""


async def linked_triples(input: Any, ids: list[str], *, ch: Any) -> list[tfr.Triple]:
    """The triples the rows `ids` link at any of their values, facet edges aside."""
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT subject, relation, object
        FROM loom.entity_triple_rows
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_id IN {{ids:Array(UUID)}}
          AND (subject, relation, object) NOT IN ({FACET_LINKS_SQL})
        SETTINGS select_sequential_consistency = 1
        """,
        params={"org": input.org, "ns": input.namespace, "ids": ids},
    )
    return sorted((str(r["subject"]), str(r["relation"]), str(r["object"])) for r in rows)


def _link_row(input: Any, link: tfr.RowLink) -> dict[str, Any]:
    return triple_row_link(
        input.org,
        input.namespace,
        link.memory_id,
        link.content_sha256,
        link.triple,
        key=link.key,
        inferred=link.inferred,
    )


async def link_rows(input: Any, links: Sequence[tfr.RowLink], *, ch: Any) -> None:
    """Write `links`: each says its row holds its triple at the value it names. As a
    write's own links, synchronous, and a repeat is the same row."""
    if links:
        await ch.insert("loom.entity_triple_rows", [_link_row(input, link) for link in links])


async def link_carried_facts(input: Any, ids: list[str], *, ch: Any, two_step: bool = False) -> int:
    """Link the facts the rows `ids` carry from a value they were revised from to the
    value each holds now, for a write that gives a row a new value and reconciles
    nothing. It closes nothing. Returns the number of links written. `two_step` reads
    the rows' heads in two steps by sort key, as the relink pass does
    (`graph_holders.live_holders`)."""
    linked = await linked_triples(input, ids, ch=ch)
    found = await graph_holders.live_holders(
        input.org, input.namespace, linked, ch=ch, rows=ids, two_step=two_step
    )
    await link_rows(input, found.owed, ch=ch)
    return len(found.owed)


async def close_dropped_facts(input: Any, ids: list[str], *, ch: Any) -> None:
    """Close the facts linked to the rows `ids` that no row holds any longer: a
    revision that no longer states them (`tfr.carried`), or that made its row one
    that holds none. One still valid later ends now. A fact one of the rows `ids`
    carries from a value it was revised from is linked to the value the row holds
    now, before any close; another row's carry is left to its own revision."""
    linked = await linked_triples(input, ids, ch=ch)
    found = await graph_holders.live_holders(input.org, input.namespace, linked, ch=ch)
    held = frozenset(found.holders)
    gone = [t for t in linked if t not in held]
    # The links go in beside the read of what is open, and both land before a close.
    _, opened = await asyncio.gather(
        link_rows(input, [link for link in found.owed if link.memory_id in ids], ch=ch),
        open_triples_among(ch, org=input.org, namespace=input.namespace, triples=gone),
    )
    if opened:
        await write_follow_plan(input, tfr.FollowPlan(closes=sorted(opened), inserts=[]), ch=ch)
    await end_triples_now(ch, org=input.org, namespace=input.namespace, triples=gone)
    await after_the_close(input, gone, held, ch=ch)


async def after_the_close(
    input: Any,
    gone: list[tfr.Triple],
    held: frozenset[tfr.Triple],
    *,
    ch: Any,
) -> None:
    """End the edges of the `gone` facts and keep one value current for each
    single-valued relation they touch, under every form of its verb (`_single_valued`),
    from one read of the triples.

    gone: the facts the rows revised or retired no longer keep, closed now or before
        (a replay finds the close already landed and still checks).
    held: the facts the caller found a live row still holds."""
    if not gone:
        return
    names = sorted({e for s, _r, o in gone for e in (s, o)})
    rmap = await relation_map_or_identity(input.org, input.namespace)
    single = _single_valued(gone, rmap)
    # On the fly: the closes just made are mutations that may still be pending.
    rows = await ch.query_all(
        """
        SELECT subject, relation, object, valid_from, valid_to, invalid_at, seen_at
        FROM loom.entity_triples
        WHERE org = {org:String} AND namespace = {ns:String}
          AND ((subject IN {names:Array(String)} AND object IN {names:Array(String)})
               OR (subject, relation) IN {single:Array(Tuple(String, String))})
        SETTINGS select_sequential_consistency = 1, apply_mutations_on_fly = 1
        """,
        params={"org": input.org, "ns": input.namespace, "names": names, "single": sorted(single)},
    )
    between = [r for r in rows if r["subject"] in names and r["object"] in names]
    await _close_dropped_edges(input, gone, held, between, ch=ch)
    await _keep_one_current(
        input,
        [r for r in rows if (r["subject"], r["relation"]) in single],
        ch=ch,
        same_verb=rmap.fold_for_write,
        held=held,
    )


def _single_valued(facts: Iterable[tfr.Triple], rmap: RelationMap) -> set[tuple[str, str]]:
    """The (subject, stored relation) pairs of the single-valued relations of `facts`,
    each under every form of its verb (`RelationMap.alias_forms`): a value stored under
    an alias's form before the alias was registered is closed by the verb's next value
    under its own form, so settling the relation reads both."""
    declared = rmap.cardinality()
    return {
        (subject, form)
        for subject, relation in {(s, r) for s, r, _o in facts}
        if is_single_valued_relation(relation, declared)
        for form in rmap.alias_forms(relation)
    }


async def _close_dropped_edges(
    input: Any,
    gone: list[tfr.Triple],
    held: frozenset[tfr.Triple],
    rows: list[Mapping[str, Any]],
    *,
    ch: Any,
) -> None:
    """End the edges of the `gone` facts with them (`tfr.edge_ends`), unless a live row
    still holds another fact between the same two entities, or a live row's current
    value names both (`end_edges`). `rows` are the stored triples between the
    entities; only those neither in `gone` nor `held` are asked about."""
    known = set(gone) | held
    others = sorted(
        {(str(r["subject"]), str(r["relation"]), str(r["object"])) for r in rows} - known
    )
    held = held | await graph_holders.stated_by_live_rows(input.org, input.namespace, others, ch=ch)
    ends = tfr.edge_ends(gone, held, rows, naive_utc_now())
    await end_edges(ch, org=input.org, namespace=input.namespace, ends=ends)


def _fact(row: Mapping[str, Any]) -> tfr.Triple:
    return (str(row["subject"]), str(row["relation"]), str(row["object"]))


async def _standing(
    input: Any,
    rows: list[Mapping[str, Any]],
    *,
    ch: Any,
    held: frozenset[tfr.Triple] = frozenset(),
) -> frozenset[tfr.Triple]:
    """The values of `rows` with no end, or an end still to come, that a live row
    holds: only such a value can be current, and only while a row holds it. `held`:
    the facts the caller already found a live row holding, which are not read again."""
    now = naive_utc_now()
    ahead = {_fact(r) for r in rows if r["valid_to"] is None or r["valid_to"] > now}
    known = frozenset(ahead & held)
    if not (asked := sorted(ahead - known)):
        return known
    found = await graph_holders.live_holders(input.org, input.namespace, asked, ch=ch)
    return known | frozenset(found.holders)


async def settle_single_valued(input: Any, ids: list[str], *, repair: bool, ch: Any) -> None:
    """Keep one value current for each single-valued relation the rows `ids` link, after
    a write that changed whether they hold their facts: a delete, a rejection, a row
    made 'high', an expiry pass, a rollback. A relation, under every form of its verb
    (`_single_valued`), whose current value no live row holds any longer gets back the
    newest value a live row still holds (`_keep_one_current`). `repair`: the rows may
    hold their facts again, so the values they hold first go through the interval
    repair, as a write of them does: a value stated again while they held none closes
    when theirs starts. A row with no link costs one read of an empty key range."""
    from server.memory.store import graph_settle

    linked = await graph_settle.linked_facts(input.org, input.namespace, ids, ch=ch)
    if not linked:
        return
    rmap = await relation_map_or_identity(input.org, input.namespace)
    single = sorted(_single_valued(linked, rmap))
    if not single:
        return
    rows = await graph_settle.relation_rows(input.org, input.namespace, single, ch=ch)
    stands = await _standing(input, rows, ch=ch)
    if repair and await _repair_held_again(input, frozenset(linked), rows, stands, ch=ch):
        # Its closes are queued: read them applied.
        rows = await graph_settle.relation_rows(input.org, input.namespace, single, ch=ch)
    await _keep_one_current(input, rows, ch=ch, same_verb=rmap.fold_for_write, stands=stands)


async def _repair_held_again(
    input: Any,
    linked: frozenset[tfr.Triple],
    rows: list[Mapping[str, Any]],
    stands: frozenset[tfr.Triple],
    *,
    ch: Any,
) -> bool:
    """The interval repair for the open values among `linked` that a live row holds, as
    a write of them runs it, so one value of each relation stays open: the newer by the
    stored order. An open value no live row holds is left out of it. True when the
    repair closed a value."""
    opened = [r for r in rows if r["valid_to"] is None]
    again = [dict(r) for r in opened if _fact(r) in linked and _fact(r) in stands]
    if not again:
        return False
    unheld = frozenset(_fact(r) for r in opened) - stands
    repairs = await repair_intervals(
        input, again, ch=ch, at=naive_utc_now(), on_fly=True, unheld=unheld
    )
    return bool(repairs)


async def _keep_one_current(
    input: Any,
    rows: list[Mapping[str, Any]],
    *,
    ch: Any,
    same_verb: Callable[[str], str],
    stands: frozenset[tfr.Triple] | None = None,
    held: frozenset[tfr.Triple] = frozenset(),
) -> None:
    """One value of a single-valued relation stays current, never neither. A value is
    current only while a live row holds it (`stands`, read here when not given, except
    for the facts the caller found `held`): a deleted row's value stays open and counts
    for nothing. A relation is a subject and a verb: values stored under two forms of
    one verb (`same_verb`, `RelationMap.fold_for_write`) are its values alike. For each
    relation of `rows` (the stored triples of the relations a close or a retirement
    touched) with no such value valid now, the newest value a live row still holds is
    stated again from the relation's last close, as an Undo states it, edge included:
    London undone over Paris, then revised away, gives Paris back from then on. It goes
    through the Undo's `reopen_held_facts` with the rows holding it, so a row revised
    meanwhile is left to its revision. The interval repair of what it states leaves out
    the open values no live row holds, which would close it as it starts."""
    from server.memory.app import graph_undo
    from server.memory.domain.graph_quality import observation_key

    now = naive_utc_now()
    if stands is None:
        stands = await _standing(input, rows, ch=ch, held=held)

    def relation(r: Mapping[str, Any]) -> tuple[str, str]:
        return (r["subject"], same_verb(r["relation"]))

    # When each relation's open values start ("moving to Berlin on Dec 1").
    open_starts: dict[tuple[str, str], list[Any]] = {}
    for r in rows:
        if r["valid_to"] is None and _fact(r) in stands:
            open_starts.setdefault(relation(r), []).append(r["valid_from"])

    def valid_now(r: Mapping[str, Any]) -> bool:
        started = r["valid_from"] is None or r["valid_from"] <= now
        ends = r["valid_to"]
        if not started or (ends is not None and ends <= now) or _fact(r) not in stands:
            return False
        if ends is None or r["invalid_at"] is None:
            return True
        # A close gave it a later end (`invalid_at` set): it holds on only while an open
        # value starts by then to take over, and not once that value is gone too.
        starts = open_starts.get(relation(r), [])
        return any(start is None or start <= ends for start in starts)

    current = {relation(r) for r in rows if valid_now(r)}
    # A value still open starts later ("moving on Dec 1"): it is not stated again.
    closed = [r for r in rows if relation(r) not in current and r["valid_to"] is not None]
    if not closed:
        return
    found = await graph_holders.live_holders(
        input.org,
        input.namespace,
        sorted({(r["subject"], r["relation"], r["object"]) for r in closed}),
        ch=ch,
    )
    holders = found.holders
    # Oldest first, so each relation ends up with its newest held row.
    newest: dict[tuple[str, str], Mapping[str, Any]] = {}
    for r in sorted(
        closed, key=lambda r: observation_key(r["valid_from"], r["seen_at"], r["object"])
    ):
        if (r["subject"], r["relation"], r["object"]) in holders:
            newest[relation(r)] = r
    # A value that ended on its own stays ended; a close stamps `invalid_at`.
    back = sorted(
        (r["subject"], r["relation"], r["object"], str(r["invalid_at"]), str(r["seen_at"]))
        for r in newest.values()
        if r["invalid_at"] is not None
    )
    if not back:
        return
    # Stated as of the relations' last close, which a replay reads back as it is: every
    # attempt dates its edge and triple markers alike.
    restated = {(s, same_verb(r)) for s, r, *_ in back}
    restored_at = max(
        r["invalid_at"] for r in rows if relation(r) in restated and r["invalid_at"] is not None
    )
    # Named by the closes it answers, so a replay finds the markers an attempt wrote.
    # The row's own seen_at (microseconds) too: a marker closed again in the second of
    # the close it answered is another row, and needs a marker of its own.
    restore_id = uuid.uuid5(uuid.NAMESPACE_OID, repr((back, str(restored_at)))).hex
    facts = frozenset(t[:3] for t in back)
    # Only rows found holding a value stated again, each value's newest few: a value many
    # rows link would have each of them read again by the Undo's check.
    hashes: dict[str, str] = {}
    for f in facts:
        latest_first = sorted(holders[f], key=lambda h: (h.updated_at, h.id), reverse=True)
        hashes.update({h.id: h.sha for h in latest_first[:_FALLBACK_ROWS]})
    await graph_undo.reopen_held_facts(
        input,
        sorted(hashes),
        ch=ch,
        restore_id=restore_id,
        restored_at=restored_at,
        hashes=hashes,
        facts=facts,
        adapter_name="row-fallback",
        unheld=frozenset(_fact(r) for r in rows if r["valid_to"] is None) - stands,
    )


# The rows a fallback asks to state each value again: one is enough, and a few more
# keep it from failing when the newest is revised meanwhile.
_FALLBACK_ROWS = 8  # not a setting: algorithm shape


async def write_derived_facts(
    input: MemoryBulkSetInput,
    results: list[_BulkSetResult],
    *,
    ch: Any,
) -> None:
    """Persist per-occurrence derived operands to loom.derived_facts.

    ONE row per occurrence — never deduped/summed at write time — so
    cross-session SUM / COUNT / max-min(occurred_at) stay correct at read
    time. Mirrors write_entity_triples: shared canonicalizer, names as written,
    fail-open, async insert. Empty `derived` produces zero rows.
    """
    from server.memory.app.extract import MAX_DERIVED_PER_FACT
    from server.memory.domain.graph_quality import canonical_entity_text
    from server.memory.domain.search_text import canonicalize_verb

    now = naive_utc_now()
    rows: list[dict[str, Any]] = []
    # Same cap the extractor applies when emitting `derived`; a lower cap here would silently
    # drop the operands past it.
    _MAX_DERIVED_PER_MEMORY = MAX_DERIVED_PER_FACT

    for entry, result in zip(input.entries, results, strict=True):
        derived = list(getattr(entry, "derived", None) or [])
        if not derived:
            continue
        _conf = float(getattr(entry, "confidence", 1.0) or 1.0)
        kept = 0
        for d in derived:
            if kept >= _MAX_DERIVED_PER_MEMORY:
                break
            if not isinstance(d, dict):
                continue
            predicate = canonicalize_verb(str(d.get("predicate", "")).strip())
            obj = canonical_entity_text(str(d.get("object", "")).strip())
            if len(predicate) < 2 or len(obj) < 1:
                continue
            # subject defaults to "user"; the extractor may override for
            # third-party occurrences.
            subject = canonical_entity_text(str(d.get("subject") or "user").strip())
            nv = d.get("numeric_value")
            try:
                numeric_value = None if nv is None else float(nv)
            except (TypeError, ValueError):
                numeric_value = None
            occurred_at = parse_iso_dt(d.get("occurred_at") or "") or parse_iso_dt(
                getattr(entry, "temporal_anchor", "") or ""
            )
            rows.append(
                {
                    "org": input.org,
                    "namespace": input.namespace,
                    "agent": input.agent or "",
                    "user_id": input.user_id or "",
                    "memory_key": result.memory_key,
                    "subject": subject,
                    "predicate": predicate,
                    "object": obj,
                    # Fold category surface variance via the same canonicalizer
                    # the object gets, so surfaces don't split read-time COUNT/SUM.
                    "category": canonical_entity_text(str(d.get("category") or "").strip()),
                    "numeric_value": numeric_value,
                    "unit": str(d.get("unit") or "").strip(),
                    "occurred_at": occurred_at,
                    "session_id": input.session_id or "",
                    "confidence": _conf,
                    "created_at": now,
                }
            )
            kept += 1

    if not rows:
        return

    await ch.insert(
        "loom.derived_facts",
        rows,
        settings={"async_insert": 1, "wait_for_async_insert": 0},
    )


async def write_follow_plan(input: Any, plan: tfr.FollowPlan, *, ch: Any) -> tuple[int, int]:
    """Write the plan's successors and the links of what its winners keep, then close
    its triples: a close that lands after a failed insert would leave a replay nothing
    open to follow. Returns (closed, inserted), not counting a triple opened again
    after its close."""
    arrived = naive_utc_now()
    # Whole seconds, as `invalid_at` stores it: a reopen finds this close by it.
    now = arrived.replace(microsecond=0)
    # The plan read open triples by their raw text and so can miss a successor a
    # failed close left open ("Berlin, Germany" is `berlin germany`): look it up.
    already = await open_triples_among(
        ch, org=input.org, namespace=input.namespace, triples=[s.triple for s in plan.inserts]
    )
    inserted = await _insert_successors(
        input, plan.inserts, already, at=arrived, ch=ch, kept=plan.links
    )
    closed = await _close_planned(input, plan, now, ch=ch) if plan.closes else 0
    # After the closes, which date a closed value by its own row's replacement.
    await _repair_successors(input, plan.inserts, at=arrived, ch=ch)
    return closed, inserted


async def _close_planned(input: Any, plan: tfr.FollowPlan, now: datetime, *, ch: Any) -> int:
    """Close the plan's triples at `now` and open again those a live row holds.
    Returns how many stay closed."""

    # valid_to = when its own row was replaced (an erased winner's: now);
    # invalid_at = now.
    def _until(t: tfr.Triple) -> datetime:
        at = plan.closed_at.get(t)
        return at if isinstance(at, datetime) else now

    until = [(s, r, o, _until((s, r, o))) for s, r, o in plan.closes]
    closes: list[tuple[str, str, str, datetime, datetime | None]] = [(*c, now) for c in until]
    await close_triples(ch, org=input.org, namespace=input.namespace, closes=closes)
    try:
        held = await reopen_held(
            org=input.org, namespace=input.namespace, closes=until, closed_at=now, ch=ch
        )
    except Exception as e:  # noqa: BLE001 — the closes are in; the repair re-checks them
        log.warning(
            "triples follow rows: re-check after the close failed (recorded): %s", error_summary(e)
        )
        await record_input_projection_failure(
            input,
            projection=TRIPLES_REOPEN,
            error=e,
            payload={
                "closes": [[s, r, o, at.isoformat()] for s, r, o, at in until],
                "closed_at": now.isoformat(),
            },
            source_operation="triples.follow_rows",
            source_resource_id=f"triples.follow_rows:{input.namespace}",
        )
        # Audited as closed; the repair logs what it opens again.
        held = frozenset()
    closed = [t for t in plan.closes if t not in held]
    try:
        from server.observability import audit as _audit

        for s, r, o in closed[:16]:
            await _audit.emit(
                event_type="triple.follows_row_supersession",
                org=input.org,
                namespace=input.namespace,
                # The resolver and the projection repair run with no auth context.
                actor=writer_actor("process:loom"),
                # The closed fact's text is memory content, short enough that a hash of
                # it confirms a guess: its length alone.
                subject={"closed": {"chars": len(f"{s} {r} {o}")}},
            )
    except Exception as e:  # noqa: BLE001 — the closes are in; the trail is best effort
        log.debug("triples follow rows: audit skipped: %s", error_summary(e))
    return len(closed)


async def _repair_successors(
    input: Any, successors: list[tfr.Successor], *, at: datetime, ch: Any
) -> None:
    """Repair the open successor triples as a write of them is repaired: an older
    value another live row still states closes when the successor starts. Read back
    rather than taken from the insert, so a replay that inserts none still repairs them."""
    if not successors:
        return
    rows = await ch.query_all(
        """
        SELECT subject, relation, object, valid_from, max(seen_at) AS seen_at
        FROM loom.entity_triples
        WHERE org = {org:String} AND namespace = {ns:String}
          AND (subject, relation, object) IN {triples:Array(Tuple(String, String, String))}
          AND valid_to IS NULL AND invalid_at IS NULL AND adapter_name = 'row-supersession'
        GROUP BY subject, relation, object, valid_from
        SETTINGS select_sequential_consistency = 1
        """,
        params={
            "org": input.org,
            "ns": input.namespace,
            "triples": sorted({s.triple for s in successors}),
        },
    )
    if rows:
        # The follow's closes just queued may still be pending: read them applied.
        await repair_intervals(input, [dict(r) for r in rows], ch=ch, at=at, on_fly=True)


async def reopen_held(
    *,
    org: str,
    namespace: str,
    closes: list[tuple[str, str, str, datetime]],
    closed_at: datetime,
    ch: Any,
) -> frozenset[tfr.Triple]:
    """Undo the close at `closed_at` (`closes` as `reopen_triples` takes them) for the
    triples a live row holds, and return those. A row written while a follow ran may
    state a triple it closed ("back to London"): the close also ends the open row that
    write inserted. Every writer lands a triple's row links first, so once the close is
    queued they are found here."""
    held = await graph_holders.stated_by_live_rows(org, namespace, [c[:3] for c in closes], ch=ch)
    await reopen_triples(
        ch,
        org=org,
        namespace=namespace,
        closes=[c for c in closes if c[:3] in held],
        closed_at=closed_at,
    )
    return held


async def _insert_successors(
    input: Any,
    successors: list[tfr.Successor],
    already: set[tfr.Triple],
    *,
    at: datetime,
    ch: Any,
    kept: Sequence[tfr.RowLink] = (),
) -> int:
    """Insert the successor triples not `already` open, after every successor's key
    and row links: a triple that landed without them would never get them, as a
    replay sees it open and skips it. Each triple is written once, though several
    winners may be linked to it; a repeated link is the same row. `at` is the follow's
    arrival, in microseconds. `kept`: the links of the triples the winners keep, which
    go in with the successors'. Returns how many triples were written."""
    now = at.replace(microsecond=0)
    new: dict[tfr.Triple, tfr.Successor] = {}
    for ins in successors:
        if ins.triple not in already:
            new.setdefault(ins.triple, ins)
    keyed = {(ins.triple, ins.memory_key): ins for ins in successors if ins.memory_key}
    adapter = "row-supersession"
    triples = [
        entity_triple_row(
            input.org,
            input.namespace,
            ins.subject,
            ins.relation,
            ins.object,
            provenance=ins.provenance,
            confidence=ins.confidence,
            adapter_name=adapter,
            last_seen=now,
            seen_at=at,
            valid_from=ins.valid_from if isinstance(ins.valid_from, datetime) else None,
        )
        for ins in new.values()
    ]
    provenance = [
        {
            "org": input.org,
            "namespace": input.namespace,
            "subject": ins.subject,
            "relation": ins.relation,
            "object": ins.object,
            "memory_key": ins.memory_key,
            "seen_at": now,
            "confidence": ins.confidence,
            "adapter_name": adapter,
        }
        for ins in keyed.values()
    ]
    links = [
        triple_row_link(
            input.org,
            input.namespace,
            ins.memory_id,
            ins.content_sha256,
            ins.triple,
            key=ins.row,
            inferred=True,
        )
        for ins in successors
        if ins.memory_id
    ]
    links += [_link_row(input, link) for link in kept]
    settings = async_insert_settings()
    if provenance:
        await ch.insert("loom.entity_triple_memories", provenance, settings=settings)
    if links:
        await ch.insert("loom.entity_triple_rows", links, settings=settings)
    if triples:
        await ch.insert("loom.entity_triples", triples, settings=settings)
    return len(triples)
