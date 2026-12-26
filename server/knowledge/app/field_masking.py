"""Field-class masking of what a read serves (docs/architecture/sharing.md, Field classes).

A facet field a source's profile declares with a class is classed in the namespace the
source is registered in. To a caller whose access there does not include the class
(`field_access.held`), its cells read `masked`, and so does every spelling of a value the
item holds under it, at any revision, in every content field of the answer
(`server.operations.content`). A model nested in an answer that names another item (a
link's node, a replacing document) is masked by that item's values, and a derived link's
`projected` by the item it was read from, the link's end. A mirrored copy is
masked as its namespace's, a derived shadow as its target's. Masking runs before the
answer is built, so nothing recorded from an answer holds a hidden value. A read whose
masking cannot be decided refuses (`FieldClassesUnavailable`); the answer of a write that is
stored reads MASKED in every text instead (`mask_written`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from pydantic import BaseModel

from server.auth import field_access
from server.core import grant_cache
from server.core.ch import decision_reads, query_tag
from server.core.error_summary import error_summary
from server.core.errors import AuthInsufficientError, BackendUnavailableError, ValidationError
from server.core.field_classes import (
    MASKED,
    NO_MASKING,
    Cut,
    Declaration,
    MaskedText,
    Masking,
    OrgClasses,
    Terms,
    defined,
    hidden_names,
    origin_source,
    text_terms,
)
from server.core.listed_names import quoted_name
from server.core.naming import is_mirror_name, target_of
from server.core.ttl_cache import TtlCache
from server.knowledge.api.models_anchors import DraftOut
from server.knowledge.api.models_discussion import (
    DiscussionDocument,
    DiscussionHit,
    DiscussionParticipant,
    LowConfidenceSpan,
    Turn,
)
from server.knowledge.api.models_drafts import KnowledgeDraftDecideOutput
from server.knowledge.api.models_grep import GrepLine
from server.knowledge.api.models_knowledge import (
    DocumentPassage,
    EntityOut,
    KnowledgeFacetExplain,
    KnowledgeGetOutput,
    KnowledgeListOutput,
    KnowledgeOutlineOutput,
    _CitedChunk,
    _KnowledgeListEntry,
    _SearchHit,
)
from server.knowledge.api.models_links import GraphEdge
from server.knowledge.domain import doc_lines
from server.knowledge.domain.catalogue_declaration import CatalogueColumns
from server.knowledge.domain.docset import FacetPredicate
from server.knowledge.domain.entity_catalog import catalogue_of
from server.knowledge.domain.facets import INPUT_TEXT, INPUT_TITLE
from server.knowledge.domain.grep_match import CUT, LINE_CHARS_MAX
from server.knowledge.store import field_classes as store
from server.knowledge.store import mirrors
from server.knowledge.store import sources as sources_store
from server.live.domain.jsonrows import row_text, rows_sha256
from server.live.domain.model import JsonValue, LegResult, ResultTable
from server.observability import degradations, metrics
from server.operations.content import content_names
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: how deep a JSON value is walked for a hidden key; deeper values are
# replaced whole.
_JSON_DEPTH: Final = 8
# not a setting: the item values one read takes, per value an item holds now: values
# removed at earlier revisions are read too, so a past-time read masks them. Past the
# bound an item's texts read MASKED whole.
_REVISIONS_PER_VALUE: Final = 4
# (org, class) pairs a declaration names that this deployment does not define, warned of
# once per process.
_warned: set[tuple[str, str]] = set()
# (org, mirror) -> the namespace that owns it. A mirror's name is drawn at random when its
# namespace makes it and never names another, so an entry never goes stale.
_MIRROR_OWNERS: TtlCache[tuple[str, str], str] = TtlCache(
    math.inf, name="knowledge.mirror_owners", maxsize=10_000
)
# Fields the content census reads as ids or names that still spell the item's own text: a
# speaker's label, a participant's address, a glossary term's name.
_ITEM_TEXT: Final[Mapping[type[BaseModel], frozenset[str]]] = {
    Turn: frozenset({"speaker"}),
    DiscussionHit: frozenset({"speakers"}),
    DiscussionParticipant: frozenset({"email"}),
    _SearchHit: frozenset({"glossary_name"}),
}
# Texts cut out of a longer one, which may begin or end inside a value (`Terms.mask`).
_WINDOWS: Final[Mapping[type[BaseModel], frozenset[str]]] = {
    DocumentPassage: frozenset({"content"}),
    KnowledgeFacetExplain: frozenset({"excerpt"}),
    _KnowledgeListEntry: frozenset({"content_preview"}),
}

Item = tuple[str, str]  # (storage namespace, address)


class FieldClassesUnavailable(BackendUnavailableError):
    """503: the org's field class declarations could not be read or are more than one read
    takes, or a mirror's owner, the caller's grants or the values a read's items hold
    under a hidden field could not be read; nothing was served. (Values past one read's
    bound mask the items' texts whole.) Resend after `retry_after_s`."""

    def __init__(self) -> None:
        super().__init__(
            "The field classes of what this read serves could not be read, so nothing was "
            "served; try again in a few seconds.",
            retry_after_s=5,
            reason="field_classes_unavailable",
        )


async def org_classes(org: str) -> OrgClasses:
    """The org's declarations, kept as a grant map is until a profile apply changes them."""
    return await grant_cache.org_value(grant_cache.FIELD_CLASSES, org, _load)


async def _load(org: str) -> OrgClasses:
    try:
        found = await store.declarations(org)
    except store.DeclarationsCapped:
        log.warning(
            "field class declarations passed %d; classed reads refuse", store.DECLARATIONS_MAX
        )
        raise FieldClassesUnavailable() from None
    except Exception as e:  # an unread declaration list refuses the read, never unmasks
        raise FieldClassesUnavailable() from e
    known = defined()
    for d in found:
        if d.cls not in known and (org, d.cls) not in _warned:
            _warned.add((org, d.cls))
            log.warning(
                "field class %s declared in namespace %s is not defined; its values stay masked",
                d.cls,
                d.namespace,
            )
    return OrgClasses.build(found)


async def check_declarations(org: str, adding: Sequence[Declaration], *, replacing: str) -> None:
    """422 `field_class_conflict` for the first of `adding` whose name its namespace holds
    under another class from a rule whose origin does not start with `replacing` (the
    rules the write replaces). Read fresh: a cached list could miss a declaration another
    process just wrote. A rule a removed source left keeps its class, as the source's
    documents can stay; the refusal names the source as removed, and the way to replace
    its rules."""
    if not adding:
        return
    try:
        current = OrgClasses.build(await store.declarations(org))
    except store.DeclarationsCapped:
        raise FieldClassesUnavailable() from None
    if found := current.conflicts(adding, replacing=replacing):
        d, other, origin = found[0]
        source = origin_source(origin)
        if source in await sources_store.active_names_in(org, [d.namespace]):
            held_by, fix = origin, f"change {origin} first"
        else:
            held_by = f"{origin}, a rule of the removed source {quoted_name(source)}"
            fix = (
                f"add a source named {quoted_name(source)} again: its first profile replaces "
                "the rules the removed one left"
            )
        raise ValidationError(
            f"field {quoted_name(d.name)} in namespace {quoted_name(d.namespace)} already "
            f"carries the class {quoted_name(other)} (from {held_by}); a field carries one "
            f"class in a namespace. Use {quoted_name(other)}, or {fix}.",
            reason="field_class_conflict",
            field=d.name,
            classes=sorted({d.cls, other}),
        )


async def masking_for(org: str, storage: Iterable[str]) -> Masking:
    """The names hidden from the caller in each storage namespace a read touches. A
    mirror's owner or a grant that cannot be read raises `FieldClassesUnavailable`, as
    the declarations do."""
    classes = await org_classes(org)
    if not classes.by_namespace:
        return NO_MASKING  # the common case: one cached lookup
    try:
        scope = await _declaring(org, set(storage))
    except Exception as e:  # an unread owner refuses the read, never unmasks
        raise FieldClassesUnavailable() from e
    wanted = {s: classes.of(d) for s, d in scope.items() if classes.of(d)}
    if not wanted:
        return NO_MASKING
    declaring = sorted({scope[s] for s in wanted})
    try:
        held = await asyncio.gather(*(field_access.held(org, d) for d in declaring))
    except Exception as e:  # an unread grant refuses the read, never unmasks
        raise FieldClassesUnavailable() from e
    by_ns = dict(zip(declaring, held, strict=True))
    hidden = {s: names for s, d in wanted.items() if (names := hidden_names(d, by_ns[scope[s]]))}
    return Masking(hidden)


async def _declaring(org: str, storage: set[str]) -> dict[str, str]:
    """Each storage namespace's declaring one: a mirror's namespace (an unknown mirror
    declares nothing, so maps to itself), a shadow's target, else itself."""
    found = sorted(s for s in storage if is_mirror_name(s))
    owners = {m: o for m in found if (o := _MIRROR_OWNERS.get((org, m))) is not None}
    if unknown := [m for m in found if m not in owners]:
        # It decides which declarations mask the mirror's copies.
        with query_tag("knowledge.field_classes.mirror_owners"), decision_reads():
            read = await mirrors.owners_of([(org, m) for m in unknown])
        for (_, m), owner in read.items():
            _MIRROR_OWNERS.put((org, m), owner)
            owners[m] = owner
    return {s: owners.get(s, s) if is_mirror_name(s) else target_of(s) for s in storage}


def _too_deep(depth: int) -> bool:
    """Whether a JSON container at `depth` lies past the walk's bound: it is replaced
    whole, and nothing under it is read."""
    return depth >= _JSON_DEPTH


@dataclass(slots=True)
class ItemMasking:
    """One served item's masking: its hidden names with their classes, the terms of the
    values it holds under them, the classes of those values, and the read's count of what
    was replaced, by class."""

    hidden: Mapping[str, str]
    terms: Terms
    value_classes: frozenset[str]
    counts: Counter[str]

    def masked(self, text: str, *, cut: Cut = Cut.NONE, counted: bool = True) -> MaskedText:
        """`text` masked, `cut` naming the sides it was cut out of a longer text on;
        `counted` False for a text whose cuts another served field already counts (a span
        of the content)."""
        m = self.terms.mask(text, cut=cut)
        if counted:
            self.counts.update(m.classes)
        return m

    def text(self, text: str, *, cut: Cut = Cut.NONE) -> str:
        return self.masked(text, cut=cut).text

    def opt(self, text: str | None, *, cut: Cut = Cut.NONE) -> str | None:
        return None if text is None else self.text(text, cut=cut)

    def cell(self, name: str) -> bool:
        """Whether the cell under `name` is hidden, counted when it is."""
        cls = self.hidden.get(name)
        if cls is not None:
            self.counts[cls] += 1
        return cls is not None

    def record(self, surface: str) -> None:
        """Count what the masking replaced (`loom.read.masked_values`)."""
        _record(self.counts, surface)


@dataclass(slots=True)
class _Walk:
    """The masking of the items a page of answers serves, by where each is stored."""

    _by_item: Mapping[Item, ItemMasking]
    counts: Counter[str]
    # An answer's own address -> where its item is stored, where the two differ (a
    # mirrored copy): a model nested in the answer that names the address names the
    # stored item.
    stored: Mapping[Item, Item] = dataclasses.field(default_factory=dict)
    # The masking of an item `_by_item` does not hold: None, as it hides nothing, unless
    # the masking could not be read (`_unread`).
    default: ItemMasking | None = None

    def apply(self, m: BaseModel, item: ItemMasking | None, *, skip: Collection[str] = ()) -> None:
        """Mask `m`, which this read built, in place (`changes`)."""
        for name, value in self.changes(m, item, skip=skip).items():
            setattr(m, name, value)

    def changes(
        self, m: BaseModel, item: ItemMasking | None, *, skip: Collection[str] = ()
    ) -> dict[str, Any]:
        """Each field of `m` masking changes, with its masked value: a content field (and
        `_ITEM_TEXT`) under `item`, a model nested in it under the item it names (`_named`)
        or else `item`. A nested model that changes is copied, never changed in place, as
        a cache may share it. The fields of `skip` are the caller's."""
        kind = type(m)
        text = content_names(kind) | _ITEM_TEXT.get(kind, frozenset())
        windows = _WINDOWS.get(kind, frozenset())
        out: dict[str, Any] = {}
        for name in kind.model_fields:
            if name in skip:
                continue
            value = getattr(m, name)
            if isinstance(m, GraphEdge) and name == "projected":
                masked = self.values_of(value, m._projected_from)
            else:
                cut = Cut.BOTH if name in windows else Cut.NONE
                masked = self.value(value, item, text=name in text, cut=cut)
            if masked is not value:
                out[name] = masked
        return out

    def value(
        self,
        v: Any,
        item: ItemMasking | None,
        *,
        text: bool,
        cut: Cut = Cut.NONE,
        depth: int = 0,
    ) -> Any:
        """`v` masked, `v` itself when nothing in it changes. Under `text`, a string is
        masked and a mapping's value under a hidden key reads MASKED, a list of values
        [MASKED] (`_masked_cell`); anything else only has the models in it walked."""
        masker = item if text else None
        if isinstance(v, str):
            return masker.text(v, cut=cut) if masker is not None else v
        if isinstance(v, BaseModel):
            changes = self.changes(v, self.item_of(v, item))
            return v.model_copy(update=changes) if changes else v
        if not isinstance(v, list | tuple | dict):
            return v
        if _too_deep(depth):
            return MASKED if masker is not None else v
        if isinstance(v, dict):
            out = {
                k: _masked_cell(x)
                if masker is not None and masker.cell(str(k))
                else self.value(x, item, text=text, cut=cut, depth=depth + 1)
                for k, x in v.items()
            }
            return v if all(out[k] is x for k, x in v.items()) else out
        items = [self.value(x, item, text=text, cut=cut, depth=depth + 1) for x in v]
        return v if all(a is b for a, b in zip(items, v, strict=True)) else type(v)(items)

    def values_of(self, v: dict[str, list[str]] | None, at: Item | None) -> Any:
        """`v`, the facet values of the item stored at `at` by field (a derived link's
        `projected`), masked by that item's masking, whichever item the answer names
        them under: a hidden field's cell reads [MASKED], each other value is masked by
        the item's values. None, withheld, when `at` is unknown or its masking could not
        be read (`_unread`), as what they hide is not known."""
        if v is None:
            return v
        if at is None:
            return None
        key = self.stored.get(at, at)
        if key not in self._by_item and self.default is not None:
            return None
        return self.value(v, self.at(key), text=True)

    def item_of(self, m: BaseModel, outer: ItemMasking | None) -> ItemMasking | None:
        """The masking of the item `m` names (`_named`), else `outer`'s."""
        named = _named(m)
        return outer if named is None else self.at(self.stored.get(named, named))

    def at(self, key: Item) -> ItemMasking | None:
        """The masking of the item stored at `key`, the one lookup of a walk."""
        return self._by_item.get(key, self.default)


def _masked_cell(v: Any) -> Any:
    """What a cell under a hidden name reads: [MASKED] for a list or tuple of values, so a
    typed answer (a hit's `facets`, a field to its values) keeps its shape, else MASKED."""
    return type(v)((MASKED,)) if isinstance(v, list | tuple) else MASKED


def _named(m: BaseModel) -> Item | None:
    """The item a model nested in an answer names: where it is stored, when it records
    that (`_stored_at`), else its address (`_address`); None for a model that names none."""
    stored: Item | None = getattr(m, "_stored_at", None)
    return stored if stored is not None else _address(m)


def _address(m: BaseModel) -> Item | None:
    """A model's `namespace` and its `source_uri` or `address`, None unless it has both."""
    ns = getattr(m, "namespace", None)
    uri = getattr(m, "source_uri", None) or getattr(m, "address", None)
    return (ns, uri) if isinstance(ns, str) and ns and isinstance(uri, str) and uri else None


def _refs(value: Any, out: set[Item], depth: int = 0) -> None:
    """Into `out`, the item each model nested in `value` names (`_named`), and the item
    a derived link's `projected` was read from."""
    if isinstance(value, BaseModel):
        if isinstance(value, GraphEdge) and value._projected_from is not None:
            out.add(value._projected_from)
        for name in type(value).model_fields:
            v = getattr(value, name)
            if isinstance(v, BaseModel) and (named := _named(v)) is not None:
                out.add(named)
            _refs(v, out)
    elif isinstance(value, list | tuple | dict) and not _too_deep(depth):
        for v in value.values() if isinstance(value, dict) else value:
            if isinstance(v, BaseModel) and (named := _named(v)) is not None:
                out.add(named)
            _refs(v, out, depth + 1)


async def _items(org: str, keys: Iterable[Item], counts: Counter[str]) -> dict[Item, ItemMasking]:
    """The masking of each item whose storage namespace hides a name from the caller; the
    values they hold under those names come from one read keyed by item. When that read
    meets its bound the values are incomplete, and the items' texts read MASKED whole."""
    keys = sorted(set(keys))
    if not keys:
        return {}
    masking = await masking_for(org, {ns for ns, _ in keys})
    if masking.empty():
        return {}
    hiding = [k for k in keys if masking.names(k[0])]
    limit = len(hiding) * settings.knowledge_facets_per_item_max * _REVISIONS_PER_VALUE + 1
    try:
        rows = await store.item_values(org, hiding, masking.pairs(), limit=limit)
    except Exception as e:  # unread values refuse the read, never unmask it
        raise FieldClassesUnavailable() from e
    capped = len(rows) >= limit
    pairs: dict[Item, list[tuple[str, str]]] = {}
    classes: dict[Item, set[str]] = {}
    for r in rows:
        cls = masking.names(r.namespace).get(r.field)
        if cls is not None:
            key = (r.namespace, r.source_uri)
            classes.setdefault(key, set()).add(cls)
            pairs.setdefault(key, []).extend((cls, s) for s in text_terms(r.value_type, r.value))
    out = {}
    for k in hiding:
        names = masking.names(k[0])
        if capped:
            every = frozenset(names.values())
            out[k] = ItemMasking(names, Terms.every(every), every, counts)
        else:
            terms = Terms.of(pairs.get(k, ()))
            out[k] = ItemMasking(names, terms, frozenset(classes.get(k, ())), counts)
    return out


async def _page(
    org: str, answers: Sequence[tuple[Item, BaseModel]], *, also: Iterable[Item] = ()
) -> _Walk | None:
    """The masking of a page of answers, each with where its item is stored, of the items
    the models nested in them name, and of `also`; None when nothing they serve is hidden
    from the caller, which takes no read past the cached declarations of an org that has
    none."""
    keys = {key for key, _ in answers}
    refs = keys | set(also)
    if not refs or not (await org_classes(org)).by_namespace:
        return None
    # An address another answer's item is stored at names that item.
    stored: dict[Item, Item] = {}
    for key, m in answers:
        if (own := _address(m)) is not None and own not in keys:
            stored.setdefault(own, key)
    for _, m in answers:
        _refs(m, refs)
    counts: Counter[str] = Counter()
    items = await _items(org, {stored.get(k, k) for k in refs}, counts)
    return _Walk(items, counts, stored) if items else None


async def _written_page(org: str, answers: Sequence[tuple[Item, BaseModel]]) -> _Walk | None:
    """`_page` for the answer of a write that is stored, which a refusal would say failed:
    a masking that cannot be read masks every text whole (`_unread`)."""
    try:
        return await _page(org, answers)
    except FieldClassesUnavailable as e:
        return _unread(e)


def _unread(e: FieldClassesUnavailable) -> _Walk:
    """The walk of an answer whose masking could not be read: every text it serves reads
    MASKED whole, counted nowhere, as what it hides is not known, and `degraded` names
    `field_classes_unread`."""
    degradations.partial("knowledge", "field_classes_unread", error_summary(e.__cause__ or e))
    every = defined()
    return _Walk({}, Counter(), default=ItemMasking({}, Terms.every(every), every, Counter()))


def _record(counts: Counter[str], surface: str) -> None:
    for cls, n in sorted(counts.items()):
        metrics.record_masked_values(cls=cls, surface=surface, n=n)


def _moved_turns[D: (DiscussionHit, DiscussionDocument)](d: D, text: MaskedText) -> D:
    """`d` with the offsets of its turns, its low-confidence spans and a document's
    program turns (`_machine_spans`) moved into the masked `text` they point into, which
    the answer's `range` counts."""

    def at(start: int, end: int) -> tuple[int, int]:
        return text.at(start), text.at(end, end=True)

    def moved[S: (Turn, LowConfidenceSpan)](s: S) -> S:
        start, end = at(s.char_start, s.char_end)
        return s.model_copy(update={"char_start": start, "char_end": end})

    out = d.model_copy(
        update={
            "turns": [moved(t) for t in d.turns],
            "low_confidence_spans": [moved(s) for s in d.low_confidence_spans],
        }
    )
    if isinstance(out, DiscussionDocument):
        out._machine_spans = tuple(at(start, end) for start, end in out._machine_spans)
    return out


# ------------------------------------------------------------------ search


async def mask_search_hits(org: str, hits: Sequence[_SearchHit]) -> None:
    """Mask each hit of a search page in place, under the namespace that stores it."""
    walk = await _page(org, [(_hit_at(h), h) for h in hits])
    if walk is None:
        return
    for h in hits:
        item = walk.at(_hit_at(h))
        if item is not None:
            _mask_hit(h, item)
        walk.apply(h, item, skip=("content", "span"))
    _record(walk.counts, "search")


def _hit_at(h: _SearchHit) -> Item:
    return h._stored_at or (h.namespace, h.source_uri)


def _mask_hit(h: _SearchHit, item: ItemMasking) -> None:
    """A hit's content, a chunk of its item's text, and the span it holds, with their
    offsets. Where the chunk sits in the item's masked text depends on the text before
    it, so a hit whose item may be masked serves no `text_range`."""
    content = item.masked(h.content, cut=Cut.BOTH)
    if h.span:
        if h.content[h.span_start : h.span_end] == h.span:
            start, end = content.at(h.span_start), content.at(h.span_end, end=True)
            h.span, h.span_start, h.span_end = content.text[start:end], start, end
        else:  # its cuts are the content's, counted there
            h.span = item.masked(h.span, cut=Cut.BOTH, counted=False).text
            at = content.text.find(h.span)
            h.span_start, h.span_end = (at, at + len(h.span)) if at >= 0 else (0, 0)
    h.content = content.text
    if item.terms:
        h.text_range = None
    if h.discussion is not None and content.cuts:
        h.discussion = _moved_turns(h.discussion, content)


# ------------------------------------------------------------------ fetch


async def mask_document(org: str, out: KnowledgeGetOutput, stored: Item) -> None:
    """Mask a fetch's answer in place, `stored` naming where its item is stored (for an
    address that holds no document, the address read: its drafts are served). Called
    before the page is cut, so the page and its offsets come from the masked text. A hash
    of a text masking changed would confirm a guessed value, so it is dropped: the
    answer's `content_sha256`, and that of every draft of an item that holds a value
    under a hidden field, since one draft may be served with its text and without it."""
    walk = await _page(org, [(stored, out)])
    if walk is None:
        return
    item = walk.at(stored)
    if item is not None:
        _mask_fetched(out, item)
    walk.apply(out, item, skip=("content", "title", "facets", "facet_explain"))
    if out.your_draft is not None:
        out.your_draft = _unhashed(walk, item, out.your_draft)
    if out.draft is not None:
        out.draft = _unhashed(walk, item, out.draft)
    if out.drafts:
        out.drafts = [_unhashed(walk, item, d) for d in out.drafts]
    _record(walk.counts, "fetch")


async def mask_graph(org: str, out: KnowledgeGetOutput) -> None:
    """Mask the graph of an answer of several documents, whose items are masked as each is
    read: each node by its own item, and each edge by the item of the node it is from, but
    a derived link's `projected` by the item it was read from (`_Walk.values_of`)."""
    graph = out.graph
    if graph is None:
        return
    walk = await _page(
        org,
        [(at, n) for n in graph.nodes if (at := _named(n)) is not None],
        also=[at for e in graph.edges if (at := e._projected_from) is not None],
    )
    if walk is None:
        return
    source = {n.address: walk.item_of(n, None) for n in graph.nodes}
    out.graph = graph.model_copy(
        update={
            "nodes": [walk.value(n, None, text=False) for n in graph.nodes],
            "edges": [walk.value(e, source.get(e.from_), text=False) for e in graph.edges],
        }
    )
    _record(walk.counts, "fetch")


def mask_entity(
    entity: EntityOut, hidden: Mapping[str, str], columns: CatalogueColumns | None
) -> None:
    """Mask `entity`, a record held in a namespace that hides the names `hidden` from the
    caller, in place, as a live row is masked (`_masked_row`): an attribute read under a
    hidden name, its own or the column of `columns` its catalogue fills it from, reads
    MASKED, the names read [MASKED] when a names column is hidden, the joined records
    [MASKED] when the key column is, since each address holds its record's key, and each
    other name and attribute is masked by the values those hold. A catalogue's record with
    no `columns`, whose live source declares the catalogue no more, cannot tell which
    column filled each, so all of them read masked, counted under the first hidden class.
    Its own address, key and live call name the address the caller sent, so they stay.
    With no name hidden it is left whole."""
    if not hidden:
        return
    unknown = columns is None and catalogue_of(entity.origin) is not None
    first = min(hidden.values())

    def class_of(*names: str) -> str | None:
        """The class of the first of `names` hidden: `first` when the columns are unknown."""
        return first if unknown else next((hidden[n] for n in names if n in hidden), None)

    read_from = columns.attributes if columns is not None else {}
    name_columns = columns.names if columns is not None else ()
    key_column = (columns.key,) if columns is not None else ()
    classes = {
        a: cls for a in entity.attributes if (cls := class_of(a, read_from.get(a, a))) is not None
    }
    # The class the names and the joined records each read masked under; None leaves them.
    named = class_of(*name_columns) if entity.names else None
    keyed = class_of(*key_column) if entity.joined else None
    values = [(cls, entity.attributes[a]) for a, cls in classes.items()]
    if named is not None:
        values += [(named, n) for n in entity.names]
    counts: Counter[str] = Counter(classes.values())
    counts.update(cls for cls in (named, keyed) if cls is not None)
    terms = Terms.of((cls, t) for cls, v in values for t in text_terms("keyword", v))
    item = ItemMasking(hidden, terms, frozenset(cls for cls, _ in values), counts)
    entity.attributes = {
        a: MASKED if a in classes else item.text(v) for a, v in entity.attributes.items()
    }
    entity.names = [MASKED] if named is not None else [item.text(n) for n in entity.names]
    if keyed is not None:
        entity.joined = [MASKED]
    _record(counts, "fetch")


async def mask_decision(org: str, out: KnowledgeDraftDecideOutput) -> None:
    """Mask a draft decision's answer in place under the draft's own address, as a fetch
    of that address serves the draft (a fetch that answers a mirrored copy serves none):
    its title and notes, and its hash as a fetch drops a draft's (`mask_document`). The
    decision is stored, so a masking that cannot be read masks them whole."""
    stored = (out.draft.namespace, out.draft.source_uri)
    walk = await _written_page(org, [(stored, out)])
    if walk is None:
        return
    item = walk.at(stored)
    walk.apply(out, item)
    out.draft = _unhashed(walk, item, out.draft)
    _record(walk.counts, "draft")


def _unhashed(walk: _Walk, item: ItemMasking | None, d: DraftOut) -> DraftOut:
    """`d` with an empty `content_sha256` when its item holds a value under a hidden
    field; a copy, as a cache may share it."""
    named = walk.item_of(d, item)
    return d.model_copy(update={"content_sha256": ""}) if named is not None and named.terms else d


def _mask_fetched(out: KnowledgeGetOutput, item: ItemMasking) -> None:
    """The fetch's fields whose offsets or hash follow its text: the served text and
    `content`, the passages and turns placed in it, the title, the facet cells and their
    explanations."""
    served = out._served
    body = served.text if served is not None else out.content
    whole = item.masked(body) if body is not None else None  # counted once, as `content`
    if served is not None and whole is not None:
        out._served = dataclasses.replace(
            served,
            text=whole.text,
            passages=tuple(
                dataclasses.replace(p, start=whole.at(p.start), end=whole.at(p.end, end=True))
                for p in served.passages
            ),
        )
    if out.content is not None and whole is not None:
        out.content = (
            whole.text if out.content == body else item.masked(out.content, counted=False).text
        )
    if whole is not None and whole.cuts:
        out.body_total, out.line_count = len(whole.text), doc_lines.line_count(whole.text)
        out.hidden_passages = [
            h.model_copy(update={"start": whole.at(h.start), "end": whole.at(h.end, end=True)})
            for h in out.hidden_passages
        ]
        if out.discussion is not None:
            out.discussion = _moved_turns(out.discussion, whole)
    title = item.masked(out.title) if out.title is not None else None
    if title is not None:
        out.title = title.text
    if (title is not None and title.cuts) or (whole is not None and whole.cuts):
        out.content_sha256 = None
    if out.facets is not None:
        out.facets = {
            f: [MASKED] if item.cell(f) else [item.text(v) for v in vs]
            for f, vs in out.facets.items()
        }
    if out.facet_explain is not None:
        # A text span indexes the stored text, which is the served one with no passage
        # left out.
        text = whole if whole is not None and not (whole.cuts and out._hidden_cuts) else None
        out.facet_explain = [_explained(e, item, title, text) for e in out.facet_explain]


def _explained(
    e: KnowledgeFacetExplain,
    item: ItemMasking,
    title: MaskedText | None,
    text: MaskedText | None,
) -> KnowledgeFacetExplain:
    """`e` masked: a hidden field's entry holds no value, span or excerpt, counted as the
    field's cell in `facets`; another's span moves with the masked text it indexes, and is
    dropped when no text this answer masks is known to hold it. The block's `author` is
    masked as text in either."""
    author = item.opt(e.author)
    if e.field in item.hidden:
        return e.model_copy(
            update={"value": MASKED, "span": None, "excerpt": None, "author": author}
        )
    within = title if e.input == INPUT_TITLE else text if e.input == INPUT_TEXT else None
    span = e.span
    if span is not None and within is not None:
        span = (within.at(span[0]), within.at(span[1], end=True))
    elif span is not None and item.terms:
        span = None
    return e.model_copy(
        update={
            "value": item.text(e.value),
            "excerpt": item.opt(e.excerpt, cut=Cut.BOTH),
            "span": span,
            "author": author,
        }
    )


# ------------------------------------------------------------------ list, grep, outline


async def mask_answers(org: str, answers: Sequence[tuple[Item, BaseModel]], surface: str) -> None:
    """Mask each answer in place under the item it serves, (storage namespace, address),
    and each model nested in it under the item that model names."""
    _mask_each(await _page(org, answers), answers, surface)


async def mask_written(org: str, answers: Sequence[tuple[Item, BaseModel]], surface: str) -> None:
    """`mask_answers` for the answer of a write that is stored, which a refusal would say
    failed: a masking that cannot be read masks every text of the answers whole."""
    _mask_each(await _written_page(org, answers), answers, surface)


def _mask_each(walk: _Walk | None, answers: Sequence[tuple[Item, BaseModel]], surface: str) -> None:
    if walk is None:
        return
    for key, m in answers:
        walk.apply(m, walk.at(key))
    _record(walk.counts, surface)


async def mask_list_rows(org: str, rows: Sequence[_KnowledgeListEntry]) -> None:
    """Mask each row of a list in place, under the namespace that stores it."""
    await mask_answers(org, [(_row_at(r), r) for r in rows], "list")


async def mask_list(org: str, out: KnowledgeListOutput) -> None:
    """Mask a list's page in place, in one read: its rows (`mask_list_rows`), and its
    `drafts` each under the draft's own address, as a fetch of that address serves the
    draft, with its hash dropped as a fetch drops it (`mask_document`)."""
    rows = [(_row_at(r), r) for r in out.rows]
    drafts = [((d.namespace, d.source_uri), d) for d in out.drafts]
    walk = await _page(org, [*rows, *drafts])
    if walk is None:
        return
    for key, r in rows:
        walk.apply(r, walk.at(key))
    out.drafts = [_unhashed(walk, None, walk.value(d, None, text=False)) for d in out.drafts]
    _record(walk.counts, "list")


def _row_at(r: _KnowledgeListEntry) -> Item:
    stored = r._receipt
    return (
        (stored.namespace, stored.source_uri) if stored is not None else (r.namespace, r.source_uri)
    )


async def mask_grep_lines(org: str, lines: Sequence[GrepLine]) -> None:
    """Mask each line a grep page serves, and its context, in place."""
    walk = await _page(org, [((line.namespace, line.source_uri), line) for line in lines])
    if walk is None:
        return
    for line in lines:
        item = walk.at((line.namespace, line.source_uri))
        if item is not None:
            line.text = _grep_text(item, line.text)
            line.context_before = [_grep_text(item, t) for t in line.context_before]
            line.context_after = [_grep_text(item, t) for t in line.context_after]
        walk.apply(line, item, skip=("text", "context_before", "context_after"))
    _record(walk.counts, "grep")


def _grep_text(item: ItemMasking, line: str) -> str:
    """A grep line masked. A line longer than LINE_CHARS_MAX is served cut around its
    match, with CUT on each side it was cut on (`grep_match`), where a value may be cut in
    two: that side masks the fragment the text past CUT begins or ends with. A line whose
    own text starts or ends with CUT reads as cut there, which masks no less."""
    if len(line) <= LINE_CHARS_MAX:
        return item.text(line)
    cut, start, end = Cut.NONE, 0, len(line)
    if line.startswith(CUT):
        cut, start = cut | Cut.START, len(CUT)
    if line.endswith(CUT) and end - len(CUT) >= start:
        cut, end = cut | Cut.END, end - len(CUT)
    return line[:start] + item.text(line[start:end], cut=cut) + line[end:]


async def mask_outline(org: str, out: KnowledgeOutlineOutput, stored: Item) -> None:
    """Mask an outline in place: the title, the headings and every text its sections,
    anchors and marks serve, `stored` naming where its item is stored."""
    await mask_answers(org, [(stored, out)], "outline")


@dataclass(slots=True)
class PageMasking:
    """The masking of an answer assembled from parts, the texts built from its models among
    them, each part under the item it serves (`page_masking`)."""

    _walk: _Walk

    def model(self, key: Item, m: BaseModel, *, skip: Collection[str] = ()) -> None:
        """Mask `m`, which this read built, in place under the item stored at `key`, but for
        its fields in `skip`."""
        self._walk.apply(m, self._walk.at(key), skip=skip)

    def text(self, key: Item, text: str) -> str:
        """`text` masked under the item stored at `key`."""
        item = self._walk.at(key)
        return text if item is None else item.text(text)

    def counts(self) -> Counter[str]:
        """What the masking replaced so far, by class (a copy): for an answer that counts
        only the parts it keeps (`record`'s `left_out`)."""
        return self._walk.counts.copy()

    def record(self, surface: str, *, left_out: Counter[str] | None = None) -> None:
        """Count what the masking replaced (`loom.read.masked_values`) but `left_out`, what
        it replaced in parts the answer then left out."""
        _record(self._walk.counts - left_out if left_out else self._walk.counts, surface)


async def page_masking(
    org: str, answers: Sequence[tuple[Item, BaseModel]], *, also: Iterable[Item] = ()
) -> PageMasking | None:
    """The masking of an answer assembled from `answers`, each with where its item is
    stored, and from texts of the items `also` names, in one read; None when nothing they
    serve is hidden from the caller."""
    walk = await _page(org, answers, also=also)
    return None if walk is None else PageMasking(walk)


# ------------------------------------------------------------------ raw reads


async def item_masking(org: str, stored: Item) -> ItemMasking | None:
    """The masking of the one item a raw read serves (a download), `stored` naming where
    it is stored; None when the item hides nothing from the caller. Read while the
    request's access is bound: the bytes may be sent after it is not."""
    if not (await org_classes(org)).by_namespace:
        return None
    return (await _items(org, [stored], Counter())).get(stored)


# What a read `refuse_hidden` refuses says to do instead, unless its op names another way.
_MASKING_READS: Final = (
    "read its items with knowledge.search, knowledge.get or knowledge.list, which mask the values"
)
# The second way out each `field_class_not_granted` refusal names. A request reads a class
# only where each of its parties does, and the refusal does not say which one lacks it.
_GRANT_STEP: Final = (
    "ask an admin of the namespace to add the class to the grant that lacks it: yours, that "
    "of a bot or trusted caller the request runs through, or that of the audience it reads for"
)


async def refuse_hidden(
    org: str, namespaces: Iterable[str], op: str, *, instead: str = _MASKING_READS
) -> None:
    """403 `field_class_not_granted` for a read of `op` that serves the text of many items
    of `namespaces` and masks none of it, when a field class is hidden from the request in
    any of them; `instead` says what the caller may do. Called once the gate admitted the
    caller to each, so it tells nothing of a namespace the caller does not read."""
    masking = await masking_for(org, namespaces)
    hidden = sorted((ns, cls) for ns, names in masking.hidden.items() for cls in names.values())
    if hidden:
        ns, cls = hidden[0]
        raise AuthInsufficientError(
            f"{op} does not mask field values, and namespace {quoted_name(ns)} has a field "
            f"of the class {quoted_name(cls)}, which this request does not read there; "
            f"{instead}, or {_GRANT_STEP}.",
            reason="field_class_not_granted",
        )


def refuse_hidden_filters(masking: Masking, filters: Iterable[FacetPredicate]) -> None:
    """403 `field_class_not_granted` for the first field (sorted) of `filters`, the facet
    predicates a read keeps items by, that `masking` hides in a namespace and that a
    predicate compares values of: the items it keeps would confirm a value the caller does
    not see. A test of whether an item holds a value is served, as a `count` of the field
    is, and so is counting the field, as MASKED. The refusal names a field and a class the
    caller sees in the namespace's facet rules, and a namespace it reads, so it confirms
    no value."""
    for field in sorted({f.field for f in filters if f.by_value}):
        found = sorted((ns, names[field]) for ns, names in masking.hidden.items() if field in names)
        if found:
            ns, cls = found[0]
            raise AuthInsufficientError(
                f"facet field {quoted_name(field)} carries the class {quoted_name(cls)}, which "
                f"this request does not read in namespace {quoted_name(ns)}, so it cannot be "
                f"filtered on; drop the filter, or {_GRANT_STEP}.",
                reason="field_class_not_granted",
                field=field,
            )


def record_aggregate(masking: Masking, fields: Iterable[str]) -> None:
    """Count each of `fields` that an aggregate statement grouped or measured and that
    `masking` hides, once per statement under each class it is hidden by
    (`loom.read.masked_values`, surface `aggregate`)."""
    wanted = set(fields)
    hidden = {(f, cls) for names in masking.hidden.values() for f, cls in names.items()}
    _record(Counter(cls for f, cls in hidden if f in wanted), "aggregate")


async def refuse_classed_items(org: str, items: Iterable[Item], op: str) -> None:
    """403 `field_class_not_granted` for a read of `op` that computes over `items`, when one
    of them holds a value of a field class the caller does not read: a value computed
    across items cannot be masked by the values of any one of them."""
    found = await _items(org, items, Counter())
    classes = sorted({c for m in found.values() for c in m.value_classes})
    if classes:
        raise AuthInsufficientError(
            f"{op} reads items that hold values of the field class {quoted_name(classes[0])}, "
            "which this request does not read in the namespace, and cannot mask them; read "
            f"the items with knowledge.get, which masks them, or {_GRANT_STEP}.",
            reason="field_class_not_granted",
        )


def original_refused(item: ItemMasking) -> AuthInsufficientError:
    """403 for an original file whose item holds a value of a class the caller does not
    read: its bytes cannot be masked."""
    return AuthInsufficientError(
        f'the original file holds values of the field class "{min(item.value_classes)}", which '
        "this request does not read in the namespace; read its text with knowledge.get, "
        f"which masks them, or {_GRANT_STEP}.",
        reason="field_class_not_granted",
    )


async def mask_texts(
    org: str, rows: Sequence[tuple[Item, Sequence[str]]], surface: str, *, cut: Cut = Cut.NONE
) -> list[list[str]]:
    """Each row's texts masked under the item it names, as new lists, `cut` naming the
    sides each was cut out of a longer text on: for an answer a process keeps unmasked
    and masks on every serve, and for the text a model reads."""
    flat = [(key, t) for key, texts in rows for t in texts]
    masked = iter(await masked_texts(org, flat, surface, cut=cut))
    return [[next(masked).text for _ in texts] for _, texts in rows]


async def masked_texts(
    org: str,
    texts: Sequence[tuple[Item, str]],
    surface: str,
    *,
    cut: Cut = Cut.NONE,
    written: bool = False,
) -> list[MaskedText]:
    """Each text masked under the item it names, with the ranges the masking replaced, so
    an offset into a text moves into its masked one (`MaskedText.at`); `cut` as
    `mask_texts` takes it. `written` for texts a write that is stored answers with: a
    masking that cannot be read masks each whole (`mask_written`)."""
    if not texts:
        return []
    counts: Counter[str] = Counter()
    try:
        if not (await org_classes(org)).by_namespace:
            return [MaskedText(t) for _, t in texts]
        walk = _Walk(await _items(org, (key for key, _ in texts), counts), counts)
    except FieldClassesUnavailable as e:
        if not written:
            raise
        walk = _unread(e)
    out = [item.masked(t, cut=cut) if (item := walk.at(key)) else MaskedText(t) for key, t in texts]
    _record(walk.counts, surface)
    return out


async def mask_cited_chunks(org: str, chunks: Sequence[_CitedChunk]) -> None:
    """Mask each chunk a synthesis cites in place, under the item that stores it: its
    locator and its discussion's names. Its text reached the model masked
    (`mask_texts`)."""
    keyed = [((c._cited.namespace, c._cited.source_uri), c) for c in chunks if c._cited is not None]
    await mask_answers(org, keyed, "synthesize")


# ------------------------------------------------------------------ live


async def mask_live_results(found: Sequence[tuple[str, LegResult]]) -> list[LegResult]:
    """Each (registration org, leg result) with its rows masked: a cell under a name hidden
    in the registration's namespace, at any depth up to the JSON bound, reads MASKED, and
    each other string of the row is masked by the row's own hidden values (a live row has
    no stored facets). Masked on every serve, so a cached result stays unmasked. The
    masking is read once for each registration namespace, however many legs it has."""
    scopes = sorted(
        {(org, r.namespace) for org, r in found if r.table is not None and r.table.rows}
    )
    maskings = await asyncio.gather(*(masking_for(org, [ns]) for org, ns in scopes))
    hidden = {(org, ns): m.names(ns) for (org, ns), m in zip(scopes, maskings, strict=True)}
    counts: Counter[str] = Counter()
    out = []
    for org, r in found:
        table = r.table
        if table is not None and table.rows and (names := hidden[(org, r.namespace)]):
            r = dataclasses.replace(r, table=_masked_table(table, names, counts))
        out.append(r)
    _record(counts, "live")
    return out


async def mask_handle_rows(
    org: str,
    columns: Sequence[tuple[str, str]],
    rows: Sequence[Sequence[JsonValue]],
    filed: Sequence[str],
) -> tuple[tuple[JsonValue, ...], ...] | None:
    """A page of a stored live result's `rows`, each under the registration namespace it is
    filed under (`filed`), masked as `mask_live_results` masks a leg's, again on every
    read: the call that stored them masked them for the classes the caller held then, and
    a class revoked since is honoured here. None when no row's namespace hides a name from
    the caller."""
    masking = await masking_for(org, set(filed))
    if masking.empty():
        return None
    hidden = {ns: names for ns in set(filed) if (names := masking.names(ns))}
    classes = {ns: [names.get(name) for name, _ in columns] for ns, names in hidden.items()}
    counts: Counter[str] = Counter()
    out = tuple(
        _masked_row(row, classes[ns], hidden[ns], counts) if ns in hidden else tuple(row)
        for ns, row in zip(filed, rows, strict=True)
    )
    _record(counts, "live")
    return out


def _masked_table(
    table: ResultTable, hidden: Mapping[str, str], counts: Counter[str]
) -> ResultTable:
    classes = [hidden.get(name) for name, _ in table.columns]
    rows = tuple(_masked_row(row, classes, hidden, counts) for row in table.rows)
    return dataclasses.replace(
        table,
        rows=rows,
        sizes=tuple(len(row_text(r)) for r in rows),
        rows_sha256=rows_sha256(rows),
    )


def _masked_row(
    row: Sequence[JsonValue],
    classes: Sequence[str | None],
    hidden: Mapping[str, str],
    counts: Counter[str],
) -> tuple[JsonValue, ...]:
    """One live row masked: a cell under a hidden column (`classes`, by position) reads
    MASKED, or [MASKED] for a list (`_masked_cell`), and each other string is masked by the
    row's own hidden values."""
    values: list[tuple[str, str]] = []
    for cls, cell in zip(classes, row, strict=True):
        _hidden_values(cell, hidden, cls, values, 0)
    terms = Terms.of((c, s) for c, v in values for s in text_terms("keyword", v))
    item = ItemMasking(hidden, terms, frozenset(c for c, _ in values), counts)
    walk = _Walk({}, counts)
    masked: list[JsonValue] = []
    for cls, cell in zip(classes, row, strict=True):
        if cls is not None:
            counts[cls] += 1
            masked.append(_masked_cell(cell))
        else:
            masked.append(walk.value(cell, item, text=True))
    return tuple(masked)


def _hidden_values(
    value: Any, hidden: Mapping[str, str], cls: str | None, out: list[tuple[str, str]], depth: int
) -> None:
    """Into `out`, (class, text) of each scalar under a hidden name in `value`; `cls` is
    the class of the name `value` itself is under, None for none. A container past the
    JSON bound is replaced whole by the walk, so nothing under it is read here either."""
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, dict | list):
        if _too_deep(depth):
            return
        if isinstance(value, dict):
            for k, v in value.items():
                _hidden_values(v, hidden, cls or hidden.get(str(k)), out, depth + 1)
        else:
            for v in value:
                _hidden_values(v, hidden, cls, out, depth + 1)
    elif cls is not None:
        out.append((cls, str(value)))
