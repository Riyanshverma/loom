"""`entity_type`: a search serves only memory rows that name an entity of the type or a
subtype (docs/features/entity-graph.md#entity-type-filters).

The type resolves in each namespace's own tree (`type_filter.resolve_each`): a namespace
where it names no accepted type is not searched, and the search is refused only when it
names one nowhere. One read of the type rows of the search's agent, user and session gives
each other namespace the entities a row typed with the type (`_read_sets`), and its legs
read only rows naming one of them (`SearchQuery.entity_names`): a superset, as a type row
is not checked against its row's current value. The type resolves before the query's
embedding and the read starts beside it (`scope._prelaunch_canonical_lookup`). A namespace
whose set passes `TYPE_SET_MAX` names, or every namespace when the read passes its row cap,
reads unfiltered and the check alone decides ("checked on ranked hits"). The namespaces
read beside the search (`taken_up`, `private`) get their sets from a read of their own
(`widen`).

The check (`enforce_entity_type`) decides on the whole fused pool before the page is cut:
it reads the entities of each stored row the legs did not fill, labels them by the vote
(`entity_type_rows.entity_types`) and keeps a row one of whose entities is of the type.
Where the legs bound a set, only the entities in it vote: no other has a type row of the
type within the same identity bounds, so none could pass. It fails closed: a hit that
names no stored row (a chunk, digest, summary, computed row or shared copy) is dropped,
and so is every hit of a namespace whose vote passed its row cap (`partial`); any other
failed read refuses the search (503 `entity_types_unread`). A kept row is stamped;
`keep_stamped` serves no hit without the stamp, so a stage that adds rows after the check
cannot pass the filter.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from typing import Any

from server.core.ch import get_client, query_step_tag
from server.core.ch_errors import TOO_MANY_ROWS_CODE, error_code
from server.core.errors import ValidationError
from server.core.vectors import private_first
from server.identity.app.request_scope import request_scope
from server.memory.api.models_search import MemorySearchInput, TypeCheck, _MemorySearchHit
from server.memory.app.search.context import SearchContext
from server.memory.app.search.review_filter import stored_row_hit
from server.memory.app.type_filter import (
    TYPE_SET_MAX,
    EntityTypesUnread,
    SearchTypeFilter,
    resolve_each,
)
from server.memory.domain.search_types import TypeNames, hit_row
from server.memory.store import entity_type_rows
from server.memory.store.entities import RowEntities, row_entities
from server.observability import degradations, metrics

log = logging.getLogger(__name__)

# The stages a typed search leaves out, as none serves a memory row the check could judge.
GATED = (
    "entity_type: the record plane, the chunk share, computed answers, definitions, entity "
    "summaries and observations not run (none serves a memory row)"
)


def asked(input: Any) -> bool:
    """Whether a search names an entity type."""
    return getattr(input, "entity_type", None) is not None


def refuse_combinations(input: MemorySearchInput) -> None:
    """Refuse a search of shared rows, which carry no type rows (`entity_type_scope`), and
    by name the tiers, which place rows from outside the ranked pool after the check. A
    time field is refused with the others (`past_time.asked`)."""
    if not asked(input):
        return
    if input.scope != "private":
        raise ValidationError(
            "entity_type filters the namespace's own memories; this search reads shared ones. "
            "Leave entity_type out.",
            reason="entity_type_scope",
        )
    for field, sent in {
        "recent_first": input.recent_first > 0,
        "anchor_first": input.anchor_first > 0,
    }.items():
        if sent:
            raise ValidationError(f"entity_type cannot be combined with {field}")


def refuse_another_type(sent: str | None, parked: object) -> None:
    """Refuse a later page sent with another `entity_type` than its first call's (`parked`,
    None for an untyped one): the page holds the rows that call's check kept, or rows no
    check judged."""
    if sent is not None and sent != parked:
        raise ValidationError(
            "entity_type cannot change between pages: send the first page's or none"
        )


def parked(stored: object, readable: Collection[str]) -> TypeCheck | None:
    """The `type_check` a later page answers: the one its search parked with the tail
    (`search_pages.encode_page`), naming only the namespaces of `readable`, those the
    reader still reads; None for a page parked without one."""
    if not isinstance(stored, dict):
        return None
    check = TypeCheck.model_validate(stored)
    return TypeCheck(
        ranked_only=[ns for ns in check.ranked_only if ns in readable],
        skipped=[ns for ns in check.skipped if ns in readable],
        partial=check.partial,
    )


@dataclass(slots=True)
class TypeScope:
    """A search's `entity_type` over the namespaces it reads: where it resolved and, for
    each of those, the entity names its legs bind (`names`, None for a namespace checked on
    its ranked hits alone), read from the type rows within `bounds`. `partial` is set once
    a vote passed its row cap."""

    asked: str  # the spelling the request sent
    resolved: SearchTypeFilter
    names: dict[str, TypeNames | None]
    # The identity bounds of the read that gave `names` (`entity_type_rows.scope_where`).
    bounds: entity_type_rows.Scope
    partial: bool = False

    def names_for(self, ns: str) -> TypeNames | None:
        """The entity names a leg reading `ns` binds: its set, sorted; None when its legs
        read unfiltered; none for a namespace the type did not resolve in, whose legs read
        no row."""
        return self.names.get(ns, TypeNames(()))

    def add_pass(self, merged: TypeCheck) -> None:
        """Add how the type applied in a pass whose hits this one merges (the iterative
        judge's retry, over the same namespaces): its capped vote, and each namespace it
        checked on its ranked hits alone, so the answer says so for the hits it gave."""
        self.partial = self.partial or merged.partial
        for ns in merged.ranked_only:
            if ns in self.names:
                self.names[ns] = None

    def answer(self) -> TypeCheck:
        return TypeCheck(
            ranked_only=[ns for ns, names in self.names.items() if names is None],
            skipped=list(self.resolved.skipped),
            partial=self.partial,
        )

    def explain(self) -> str:
        """The `score_explanation` sentences of the filter: the stages left out, then each
        namespace checked on its ranked hits or not searched, and a capped vote."""
        lines = [GATED]
        lines += [
            f"entity_type checked on ranked hits in {ns}: its legs read every type, so fewer "
            "hits may show"
            for ns, names in self.names.items()
            if names is None
        ]
        lines += [
            f"entity_type: {self.asked} is not an accepted entity type in {ns}; {ns} not searched"
            for ns in self.resolved.skipped
        ]
        if self.partial:
            lines.append("type_check: partial")
        return "; ".join(lines)


async def settle(input: MemorySearchInput, resolved: SearchTypeFilter) -> TypeScope:
    """The type scope of a search whose type resolved as `resolved` (`resolve_each`, which
    the search awaits before its embedding, so a refusal costs no provider call): the
    entity sets of the namespaces it resolved in."""
    bounds = entity_type_rows.scope_where(input)
    names = await _read_sets(input.org, resolved, bounds)
    return TypeScope(str(input.entity_type), resolved, names, bounds)


async def widen(ctx: SearchContext, namespaces: Sequence[str]) -> tuple[SearchContext, TypeCheck]:
    """`ctx` with a type scope over `namespaces`, for a read of other namespaces beside the
    search (`taken_up`, `private`), and how the type applies to them: `skipped` names those
    it names no accepted type in, which are not read, and `ranked_only` those checked on
    their ranked hits alone. `ctx` as it is, with nothing to add, when its scope holds
    every one of `namespaces` within the read's identity bounds (`scope_where`); else the
    type is resolved and the sets read again within them: private notes are read across
    the person's agents, where the search's set holds its own agent's rows alone. `ctx` as
    it is without a type scope."""
    scope = ctx.type_scope
    if scope is None:
        return ctx, TypeCheck()
    bounds = entity_type_rows.scope_where(ctx.input)
    if bounds == scope.bounds and all(ns in scope.names for ns in namespaces):
        return ctx, TypeCheck()
    try:
        resolved = await resolve_each(ctx.input.org, namespaces, scope.asked)
    except ValidationError:
        return ctx, TypeCheck(skipped=list(namespaces))
    names = await _read_sets(ctx.input.org, resolved, bounds)
    own = TypeScope(scope.asked, resolved, names, bounds)
    return replace(ctx, type_scope=own), own.answer()


def add(answer: TypeCheck, more: TypeCheck) -> None:
    """Add to `answer` how the type applied in namespaces read beside the search's own
    (`more`), each namespace once."""
    answer.ranked_only += [ns for ns in more.ranked_only if ns not in answer.ranked_only]
    answer.skipped += [ns for ns in more.skipped if ns not in answer.skipped]
    answer.partial = answer.partial or more.partial


def without(answer: TypeCheck, namespace: str) -> TypeCheck:
    """`answer` without `namespace`: what the team's ledger row says of a check that named
    the caller's home for their private notes alone."""
    return TypeCheck(
        ranked_only=[ns for ns in answer.ranked_only if ns != namespace],
        skipped=[ns for ns in answer.skipped if ns != namespace],
        partial=answer.partial,
    )


async def _read_sets(
    org: str, resolved: SearchTypeFilter, bounds: entity_type_rows.Scope
) -> dict[str, TypeNames | None]:
    """Each resolved namespace's entity names, from one read of the type rows within the
    search's identity `bounds` (`entity_type_rows.type_set_sql`); None for a namespace
    with more than `TYPE_SET_MAX`, and for every one when the read passes its row cap. Any
    other failure refuses the search (503 `entity_types_unread`). Each namespace is counted
    by how its legs read (`record_type_filter`): `set` or `ranked`."""
    sets = {ns: f.names for ns, f in resolved.filters.items()}
    sql, params = entity_type_rows.type_set_sql(org, sets, most=TYPE_SET_MAX + 1, scope=bounds)
    rows: list[dict[str, Any]] | None
    try:
        with query_step_tag("search.type_set"):
            rows = await get_client().query_all(sql, params=params)
    except Exception as e:  # past its row cap the ranked hits are checked; else refuse
        if error_code(e) != TOO_MANY_ROWS_CODE:
            raise EntityTypesUnread() from e
        rows = None
    found: dict[str, list[str]] = {ns: [] for ns in sets}
    for r in rows or ():
        found[str(r["namespace"])] = [str(e) for e in r["entities"]]
    names: dict[str, TypeNames | None] = {
        ns: None
        if rows is None or len(found[ns]) > TYPE_SET_MAX
        else TypeNames(tuple(sorted(found[ns])))
        for ns in sets
    }
    for bound in names.values():
        metrics.record_type_filter(kind="set" if bound is not None else "ranked")
    return names


async def enforce_entity_type(
    ctx: SearchContext, hits: list[_MemorySearchHit]
) -> list[_MemorySearchHit]:
    """The hits of `hits` one of whose entities is of the type in their namespace, in
    order, each stamped `_typed`; `entity_type_dropped` counts the others."""
    scope = ctx.type_scope
    assert scope is not None  # set whenever the search names a type
    typed, capped = await _typed(ctx.input, scope, hits)
    scope.partial = scope.partial or capped
    kept = [hits[i] for i in sorted(typed)]
    for hit in kept:
        hit._typed = True
    _count(ctx.actual_work, len(hits) - len(kept))
    return kept


async def typed_hits(
    input: MemorySearchInput,
    hits: Sequence[_MemorySearchHit],
    types: TypeScope | None,
    answer: TypeCheck | None,
) -> set[int] | None:
    """The indexes of the hits of other namespaces than the searched ones (`taken_up`,
    `private`) that pass the check, each judged in its own namespace's tree as `types`, the
    type scope of the read that found them (`widen`), resolved it; None without a type. A
    hit of a namespace `types` holds no filter for is left out. A capped vote marks
    `answer` partial."""
    if not asked(input):
        return None
    if not hits or types is None:
        return set()
    typed, capped = await _typed(input, types, hits)
    if capped and answer is not None:
        answer.partial = True
    return typed


async def _typed(
    input: MemorySearchInput, scope: TypeScope, hits: Sequence[_MemorySearchHit]
) -> tuple[set[int], bool]:
    """The indexes of the stored-row hits of `hits` one of whose entities the vote of their
    namespace, within the bounds of `scope`'s set read, labels with a type of its filter in
    `scope`, and whether a vote passed its row cap: that namespace's hits are then left
    unlabelled and out (`entity_types_capped`). Any other failed vote refuses the search
    (503 `entity_types_unread`)."""
    resolved = scope.resolved
    by_ns: dict[str, list[int]] = {}
    for i, hit in enumerate(hits):
        ns = hit.namespace or input.namespace
        if stored_row_hit(hit) and ns in resolved.filters:
            by_ns.setdefault(ns, []).append(i)
    entities = await _entities(input, hits, by_ns)

    async def vote(ns: str) -> dict[str, str] | None:
        named = {e for i in by_ns[ns] for e in entities[i]}
        if (bound := scope.names.get(ns)) is not None:
            # The others have no type row of the type within these bounds: none can pass.
            named = named.intersection(bound.names)
        try:
            with query_step_tag("search.type_check"):
                return await entity_type_rows.entity_types(
                    get_client(),
                    org=input.org,
                    namespace=ns,
                    entities=sorted(named),
                    accepted=resolved.accepted[ns],
                    scope=scope.bounds,
                )
        except Exception as e:  # past its row cap its hits are left out; else refuse
            if error_code(e) != TOO_MANY_ROWS_CODE:
                raise EntityTypesUnread() from e
            degradations.partial("memory.search", "entity_types_capped", e)
            metrics.record_type_filter(kind="capped")
            return None

    namespaces = list(by_ns)
    labels = await private_first.each(vote)(namespaces)
    typed: set[int] = set()
    for ns, voted in zip(namespaces, labels, strict=True):
        if voted is not None:
            f = resolved.filters[ns]
            typed.update(i for i in by_ns[ns] if any(f.admits(voted.get(e)) for e in entities[i]))
    return typed, any(voted is None for voted in labels)


async def _entities(
    input: MemorySearchInput, hits: Sequence[_MemorySearchHit], by_ns: dict[str, list[int]]
) -> dict[int, list[str]]:
    """The entities of each hit `by_ns` lists: those a later step filled or the fact leg
    read with the row (`_row_entities`), else its row's, point-read once per namespace
    holding such hits within the request's read scope (`row_entities`) and matched by the
    row the hit serves (`_row_identity`). A hit whose row is gone has none. A failed read
    refuses the search (503 `entity_types_unread`)."""
    found = {
        i: list(hits[i].entities or hits[i]._row_entities) for ids in by_ns.values() for i in ids
    }
    missing = {ns: [i for i in ids if not found[i]] for ns, ids in by_ns.items()}
    missing = {ns: ids for ns, ids in missing.items() if ids}

    async def read(ns: str) -> RowEntities:
        try:
            with query_step_tag("search.type_entities"):
                return await row_entities(
                    get_client(),
                    org=input.org,
                    namespaces=[ns],
                    keys=[hits[i].memory_key for i in missing[ns]],
                    scope=request_scope(),
                )
        except Exception as e:  # a hit whose entities are unread can be neither kept nor dropped
            raise EntityTypesUnread() from e

    held: RowEntities = {}
    for part in await private_first.each(read)(list(missing)):
        held.update(part)
    for ids in missing.values():
        for i in ids:
            # A stored-row hit names its writer (`stored_row_hit`).
            identity = hits[i]._row_identity
            writers = held.get(hit_row(hits[i], input.namespace), {})
            found[i] = writers.get(identity, []) if identity is not None else []
    return found


def _count(work: dict[str, Any], dropped: int) -> None:
    work["entity_type_dropped"] = int(work.get("entity_type_dropped", 0)) + dropped


def keep_stamped(ctx: SearchContext, hits: list[_MemorySearchHit]) -> list[_MemorySearchHit]:
    """`hits` without the rows the check did not stamp, which a stage added after it ran;
    the parked tail and the reader's order lose them too."""
    kept = [h for h in hits if h._typed]
    ctx.page_tail = [h for h in ctx.page_tail if h._typed]
    ctx.reader_order = [h for h in ctx.reader_order if h._typed]
    if dropped := len(hits) - len(kept):
        _count(ctx.actual_work, dropped)
    return kept
