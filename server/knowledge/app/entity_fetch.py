"""`knowledge.get` of an entity address, `entity:<kind>/<key>`: the entity record the
reader may read there, its identity alone, the items that mention it in `graph`, and its
kind's live binding as the call that reads its current state, which only a read with
`fresh` runs (docs/features/knowledge.md#reading-an-entity).

The record is the one `entity_read.served_records` serves: the one last changed among
the namespaces of its kind the reader may read. Its namespace, when the call names
another, passes the gate of a namespace a reference names before it is served
(`fetch_items.NamespaceGate`), which leaves a restricted namespace's audit row and judges
the call by that namespace's rules, and it is noted as a namespace the reply serves
from. Its names and identity attributes are masked by the field classes its namespace
hides from the reader (`_entity_out`). A call of several items reads and judges the
records of all its entity items before it reads any item (`gated_records`). An address
no such record answers, one of a kind no namespace registers and a key no entity address
can hold (a contact, for which nothing is read) all answer as a missing document does,
so no answer tells an unreadable record from none, and run no live call. The read stores
nothing of the record: no row, cache entry or read receipt, since the record is no
document; only a restricted namespace's gate leaves its audit row. With `fresh`, the
live call is run once (`entity_fresh`), and its leg's audit row is the one record of it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from itertools import batched

from server.auth.context import current_auth
from server.core import request_work
from server.core.fresh import Fresh
from server.knowledge.api.models_knowledge import EntityOut, KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.api.models_links import LinksRequest
from server.knowledge.app import (
    document_reads,
    entity_fresh,
    fetch_items,
    field_masking,
    fresh_reads,
    item_labels,
    item_links_read,
)
from server.knowledge.app.item_links_read import LinkWalk
from server.knowledge.domain.addresses import parse_entity
from server.knowledge.domain.catalogue_declaration import CatalogueColumns
from server.knowledge.domain.entity_options import refuse_document_fields
from server.live.app import broker, catalogues
from server.memory.app import entity_read
from server.memory.app.entity_read import RecordView, Served
from server.observability import metrics
from server.observability.budget_shape import note_costlier_budget_shape


async def fetch_entity(
    input: KnowledgeGetInput, keep: frozenset[str] | None, *, item: bool = False
) -> KnowledgeGetOutput:
    """The answer of a read of the entity address `input.source_uri`, projected to
    `keep`: the record in `entity_record` where `keep` holds it (`_entity_out`), labelled
    by its namespace and by the class its writer stored, with `fresh` what its live call
    reads now (`_live`), and with `graph` the links `input.links` names, else the items
    that mention the record (`_mentions`), each in what the reply budget leaves beside
    the rest (`_fit_fresh`, `_graph`). The record's reads and the live call run beside
    the walk, which needs neither until the answer is measured. A field of a document's
    read is refused before anything is read (422 `entity_option`). An `item` of a call of
    several answers its record alone: the call refused the item's own fields before
    reading any, its other fields are meant for its documents, and its one graph holds
    the links."""
    if not item:
        refuse_document_fields(input)
    served = await _served(input)
    if served is None:
        metrics.record_entity_fetch("missing")
        out = document_reads.missing_answer(input.source_uri)
        out._projection = keep
        return out
    r = served.record
    request_work.note_served(r.namespace)
    # Labelled by its writer's class (`imported` for a catalogue's), as a document is.
    out = KnowledgeGetOutput(
        found=True, source_uri=r.address, namespace=r.namespace, source_class=r.source_class or None
    )
    out._projection = keep  # before the fresh rows and the graph are measured
    # The record's reads and the live call start before the walk, which waits on neither,
    # so the live call has the whole fresh deadline; the walk runs in the request's own
    # context, where it notes its shape.
    record = asyncio.create_task(
        _record_answer(input.org, out, served, keep), name="knowledge.get.entity_record"
    )
    live = (
        asyncio.create_task(_live(input, served), name="knowledge.get.entity_live")
        if input.fresh
        else None
    )
    try:
        walk = None if item else await _mentions(input, served, out)
        await record
    except BaseException:
        started = [t for t in (record, live) if t is not None]
        for task in started:
            task.cancel()
        await asyncio.gather(*started, return_exceptions=True)
        raise
    if live is not None:
        _fit_fresh(input, out, await live, walk)
    if walk is not None:
        await _graph(input, out, walk)
    metrics.record_entity_fetch("found")
    return out


async def _record_answer(
    org: str, out: KnowledgeGetOutput, served: Served, keep: frozenset[str] | None
) -> None:
    """`out.entity_record`, where `keep` holds it (`_entity_out`), and the audience label
    of the record's namespace."""
    if keep is None or "entity_record" in keep:
        out.entity_record = await _entity_out(org, served)
    await item_labels.label_answer(org, out, served.record.namespace)


async def gated_records(
    org: str, addresses: Iterable[str], gate: fetch_items.NamespaceGate
) -> dict[str, Served]:
    """Each entity address among `addresses`, as sent -> the record a read of it serves
    the reader (`entity_read.served_records`, MAX_ADDRESSES at a time), where `gate` lets
    the call serve from the record's namespace. An address is an entity's as the read
    routes it, by `parse_entity` as sent: one that becomes an entity address only in its
    canonical form, such as with a leading space, is a document's, so no record of it is
    read or judged. An address no readable record answers, one whose record's namespace
    `gate` refuses and one no entity address can hold (a contact, for which nothing is
    read) are absent, as a missing document is."""
    named = dict.fromkeys(a for a in addresses if parse_entity(a) is not None)
    served: dict[str, Served] = {}
    for part in batched(named, entity_read.MAX_ADDRESSES):
        served |= await entity_read.served_records(org, part)
    allowed = await gate.among({s.record.namespace for s in served.values()})
    return {a: s for a, s in served.items() if s.record.namespace in allowed}


async def _served(input: KnowledgeGetInput) -> Served | None:
    """The record a read of the address serves the reader, where the call may serve from
    its namespace (`gated_records`): for an item of a call of several, among the records
    the call found and judged before it read any item; else found and judged for this
    read alone."""
    records: Mapping[str, Served] | None = input._entity_records
    if records is None:
        gate = fetch_items.NamespaceGate(input.org, input.namespace)
        records = await gated_records(input.org, [input.source_uri], gate)
    return records.get(input.source_uri)


async def _live(input: KnowledgeGetInput, served: Served) -> entity_fresh.EntityFresh:
    """What the live call of the record's kind reads now (`entity_fresh`), for the
    request's live reach and until the fetch's fresh deadline."""
    reach = broker.request_reach(current_auth())
    return await entity_fresh.run_entity_fresh(
        input.org, served, reach, deadline=fresh_reads.fresh_deadline()
    )


def _fit_fresh(
    input: KnowledgeGetInput,
    out: KnowledgeGetOutput,
    got: entity_fresh.EntityFresh,
    walk: LinkWalk | None,
) -> None:
    """`out.fresh`: the leading rows of `got` that fit the reply budget beside the rest of
    `out` and the least graph `walk` serves (`_fits`), `rows_cut` set when any is left
    out; or why none were read, in `fresh_unavailable`. Rows make the answer's
    `source_class` `external`: its label says so, and over MCP their text is fenced."""
    out._fresh_leg = got.leg
    metrics.record_fetch_fresh(outcome=got.outcome)
    read = got.fresh
    if read is None or read.rows is None:
        out.fresh_unavailable = got.unavailable
        return
    out.source_class = "external"
    rows = read.rows

    def first(n: int) -> Fresh:
        return read.model_copy(
            update={"rows": rows[:n], "rows_cut": read.rows_cut or n < len(rows)}
        )

    def fits(n: int) -> bool:
        return _fits(input, out.model_copy(update={"fresh": first(n)}), walk)

    n = len(rows)
    if not fits(n):
        lo, hi, n = 1, n - 1, 0
        while lo <= hi:  # the most leading rows that fit: each one more makes the answer longer
            mid = (lo + hi) // 2
            if fits(mid):
                n, lo = mid, mid + 1
            else:
                hi = mid - 1
    out.fresh = first(n)


def _fits(input: KnowledgeGetInput, out: KnowledgeGetOutput, walk: LinkWalk | None) -> bool:
    """Whether `out` fits the reply budget beside the least graph `walk` serves when
    `item_links_read.answer_graph` cuts it (`item_links_read.least_links`), or alone with
    no walk. True with no budget."""
    if walk is None:
        left = document_reads.room_left(out)
        return left is None or left >= 0
    room = document_reads.graph_room(out, input)
    least = item_links_read.least_links(walk, item_links_read.graph_only(input.fields))
    return room is None or room.fits(walk.graph(least, room.reason))


async def _entity_out(org: str, served: Served) -> EntityOut:
    """The record `served` holds as the answer serves it, with the records joined to it
    (`entity_read.describe_served`), masked by the names its namespace hides from the
    reader (`field_masking.mask_entity`): only a namespace that hides one reads the
    columns the record's catalogue fills it from."""
    view = await entity_read.describe_served(org, served)
    out = EntityOut(
        address=view.address,
        kind=view.kind,
        key=view.key,
        namespace=view.namespace,
        names=list(view.names),
        attributes=dict(view.attributes),
        state=view.state,
        retired_at=view.retired_at,
        first_seen=view.first_seen,
        last_seen=view.last_seen,
        origin=view.origin,
        joined=list(view.joined),
        live=item_links_read.entity_live(view.live),
    )
    hidden = (await field_masking.masking_for(org, [view.namespace])).names(view.namespace)
    if hidden:  # a namespace that hides no name reads no catalogue columns
        field_masking.mask_entity(out, hidden, await _columns(org, view))
    return out


async def _columns(org: str, view: RecordView) -> CatalogueColumns | None:
    """The columns the record's catalogue fills it from (`catalogues.record_columns`),
    which decide what its masking hides: one that cannot be read refuses the read, never
    unmasks it."""
    try:
        return await catalogues.record_columns(org, view.namespace, view.origin)
    except Exception as e:  # an unread declaration refuses the read, never unmasks
        raise field_masking.FieldClassesUnavailable() from e


async def _mentions(input: KnowledgeGetInput, served: Served, out: KnowledgeGetOutput) -> LinkWalk:
    """The walk of the links `input.links` asks for, else of the items that mention the
    record, strong and lead alike, since every stored mention under the seed relation is
    a lead: from the record as from an item read (`item_links_read.read_links`), the
    record's node carrying its live call, and noted on `out` before anything is measured
    beside it. Priced as a read of one document with links."""
    links = input.links or LinksRequest(relations=["mentions"], direction="in", authority="all")
    read = input.model_copy(update={"links": links})
    r = served.record
    seed = item_links_read.entity_seed(r.address, r.namespace, input.namespace)
    walk = await item_links_read.read_links(read, seed, call=fetch_items.carried_arguments(input))
    note_costlier_budget_shape("knowledge.get", item_links_read.budget_shape(walk))
    for node in walk.seeds:
        node.live = item_links_read.entity_live(served.live)
    item_links_read.note_walk(out, walk, read)
    return walk


async def _graph(input: KnowledgeGetInput, out: KnowledgeGetOutput, walk: LinkWalk) -> None:
    """`out.graph`: `walk` fitted to what the reply budget leaves beside the rest of the
    answer, and masked by each node's own item."""
    room = document_reads.graph_room(out, input)
    only = item_links_read.graph_only(input.fields)
    out.graph = item_links_read.answer_graph(walk, room, graph_only=only)
    await field_masking.mask_graph(input.org, out)
