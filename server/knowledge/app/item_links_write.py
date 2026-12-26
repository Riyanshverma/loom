"""Items own their links: every write replaces the owned set of the asserter class its
writer owns (docs/architecture/links.md#writing-links).

One item's new versions and tombstones go in one statement, new versions first, so a
reader sees the old set or the new set, and a failure leaves more links, never fewer; an
unchanged set writes nothing. A derive owns only the asserter prefixes its build's
contributors write, so a build never tombstones what another build's contributors wrote.
Every assertion is checked against the namespace's relation registry and its authority
settled in one place (`plan`). Deleting an owner, or removing the source that wrote it,
tombstones every link and alias it owned. Every stored item owns one `lookup_form` alias
from its canonical address to its stored one. A source item's facet values are the
derive's too: written beside its links by an owned-set diff, and tombstoned with them.
Refusals, invalid assertions, the per-item cap and the facet values dropped are counted
on the item's derivation record and the source's sync state, never stored as text. No
row is stated until every live replica runs these writers (`links_open`); a retraction
and a move's carry, which touch only rows that exist, run whenever a row may exist
(`may_hold_rows`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import batched, chain
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, Protocol

from server.auth.machines import ROLLOUT_INCOMPLETE, rollout_refusal
from server.code.domain import pr_links
from server.core import label_scope, rmt_carry
from server.core.ch import decision_reads, get_client, query_step_tag, sequential_reads
from server.core.ch_errors import retry_may_pass
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import OverloadedError
from server.core.hashing import as_valid_unicode
from server.core.instances import fleet_at_cached, fleet_state
from server.identity.app.namespace_ontology import load_relations
from server.identity.domain import relations
from server.identity.domain.relations import RelationIndex
from server.knowledge.app import anchoring, facet_dictionaries, facet_rules, source_profile
from server.knowledge.app.source_claims import ClaimNested, claim_sources
from server.knowledge.domain import (
    declared_links,
    hidden_text,
    machine_blocks,
    source_fields,
    unfurl,
)
from server.knowledge.domain.addresses import canonical, endpoint_token, key
from server.knowledge.domain.assigned_source import is_copy_address
from server.knowledge.domain.discussion import TurnMap, discussion_kind
from server.knowledge.domain.document_access import source_id
from server.knowledge.domain.extraction import READ_IN_PART
from server.knowledge.domain.facets import (
    COUNT_PREFIX,
    DictionaryFacet,
    FacetDiff,
    FacetKey,
    FacetResult,
    FacetRule,
    LiveFacet,
    apply_dictionaries,
    dictionary_inputs,
    facet_diff,
)
from server.knowledge.domain.item_links import (
    ALL_ALIAS_REASONS,
    DERIVE_ALIAS_REASONS,
    FAILED_ALONE,
    LINEAGE_ASSERTER,
    LINK_WRITE_MIGRATION,
    SERVED_TEXT_MIGRATION,
    STATEMENT_BYTES_MAX,
    STATEMENT_ROWS_MAX,
    AliasAssertion,
    AliasDiff,
    AliasReason,
    AsserterClass,
    Authority,
    Basis,
    Contribution,
    Contributor,
    DeriveInput,
    ExtractorCount,
    ItemRef,
    LineageLink,
    LinkAssertion,
    LinkDiff,
    LinkTally,
    LiveAlias,
    LiveRow,
    OwnedKey,
    WriteCounts,
    Writer,
    alias_diff,
    asserter_kind,
    board_asserter,
    cap,
    check_lineage,
    diff,
    owned_key,
    owns,
    passing,
    statements,
    stored_address,
    tombstone,
)
from server.knowledge.domain.legal_holds import source_names_of
from server.knowledge.domain.source_profile import (
    EXTRACTORS_CLASS,
    FACETS_CLASS,
    KEYS_CLASS,
    SERVED_TEXT,
    TEXT_CLASS,
    SourceProfile,
    StoredProfile,
    class_digests,
    digest_current,
    digest_parts,
    digest_text,
    needs_refetch,
    strip_entries,
    stripped_by,
    with_text,
)
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    has_home,
    home,
    json_object,
)
from server.knowledge.store import discussion_turns, legal_holds, source_access
from server.knowledge.store import document_facets as facets_store
from server.knowledge.store import documents as documents_store
from server.knowledge.store import item_links as store
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.item_links import DerivationRecord
from server.memory.app import labels
from server.memory.app.provenance import writer_actor
from server.memory.domain.labels import derivable
from server.observability.metrics import (
    count_labels_derivation_skipped,
    record_extractor_matches,
    record_links_deferred,
    record_links_refused,
    record_links_written,
)
from server.settings import settings
from server.settings.catalog import links_per_item_cap

if TYPE_CHECKING:
    from server.knowledge.app.boilerplate import Restrips
    from server.knowledge.app.document_effects import WriteContext
    from server.knowledge.domain.extraction import MatchNote

log = logging.getLogger("loom.knowledge.item_links_write")

# The asserter prefixes a source's rules write: what an item no source wrote loses.
# Explicit declarers write `person:` and `agent:` rows, which only they and the owner's
# deletion remove. A source's board listings write `board:<source>/` rows
# (`github_boards`), which its removal retracts as well (`removal_asserters`).
SOURCE_ASSERTERS: Final = ("field:", "stated:", "extractor:", "block:")
# What an owner's deletion retracts: the prefix of every asserter `asserter_kind` accepts
# but decision lineage, whose rows the decision owns and only `assert_lineage_links`
# retracts.
EVERY_ASSERTER: Final = (*SOURCE_ASSERTERS, "board:", "person:", "agent:")


def _kind_contribution(inp: DeriveInput) -> Contribution:
    """The links and aliases the item's source kind derives itself (`DeriveInput.kind_derive`,
    a `field:` asserter's links among them); none for a kind without one, or before its
    gate."""
    return inp.kind_derive(inp) if inp.kind_derive is not None else Contribution()


# The writers a derive runs over each stored source item, in rule order: the links the
# source profile's field rules declare, the URLs the text states, the matches of the
# profile's reference extractors, the links and aliases the source's kind derives, the
# profile's facet values, which assert no link, the links its machine blocks state, then
# the links a worker's row declares itself. The two that read references in the text
# also read the pages a source's write quoted after it, as leads (`_with_quoted`).
_CONTRIBUTORS: tuple[Contributor, ...] = (
    Contributor("links", ("field:",), declared_links.declared),
    Contributor("links", ("stated:",), declared_links.stated, reads_text=True),
    Contributor(
        "extractors", ("extractor:",), source_profile.extraction_contributor, reads_text=True
    ),
    Contributor("links", ("field:",), _kind_contribution),
    Contributor("facets", (), facet_rules.facets_contributor),
    Contributor("blocks", ("block:",), machine_blocks.block_links),
    Contributor("links", (declared_links.ENTRY_LINKS_ASSERTER,), declared_links.entry_links),
)
# The profile classes only the write path brings current: they change the stored chunks,
# which a derive from a stored row does not rewrite. A derive stamps one from the write
# that keyed the chunks (`WriteContext.keys_digest`) or a check that compared them
# (`catch_up`'s `keys_checked`), and otherwise keeps the record's part.
WRITE_PATH_CLASSES: Final = (KEYS_CLASS,)
# not a setting: the copies one catch-up wave derives
WAVE_MAX: Final = 100
# not a setting: the waves one turn's catch-up runs, the halves of a split wave counted as
# waves, so a turn derives 2,000 copies at most and one source's backlog is bounded per turn
CATCH_UP_WAVES: Final = 20
# not a setting: how long the catch-up leaves an item whose derive failed alone
# (`FAILED_ALONE`) before it tries it again, so an item that always fails costs its split
# once an hour, and one a later build derives waits an hour at most
FAILED_RETRY_S: Final = 3600
# not a setting: the share of what is left of its claim's block a wave's retraction of a
# source removed meanwhile takes; it is the wave's last step, so the claim's next waves and
# its exit keep the rest
WAVE_RETRACT_SHARE: Final = 0.5
# Every metric label of a namespace's own relation, so the labels stay bounded.
_OTHER_RELATION: Final = "other"

RecordState = Literal["current", "retracted"]
State = Literal["current", "retracted", "pending"]

# The profile of an item no stored profile governs: the defaults.
_DEFAULT_PROFILE: Final = StoredProfile(SourceProfile())
# The profile of a worker's copy while its source has none stored: its items are its
# worker's, so no link of theirs is derived from their fields or text until a namespace
# admin applies one (`sources._set_profile`).
_WORKER_COPY_PROFILE: Final = StoredProfile(SourceProfile(link_edges=False))
# The columns of a stored row whose values a moved item's aliases carry, and its pending
# record with the row's label columns too.
_MOVED_HEAD: Final = (
    "source_class",
    "agent",
    "user_id",
    "session_id",
    *label_scope.DEPENDENT_COLUMNS,
)

# The links counted into the source's sync state, and each mirrored source's registry
# namespace and name by its id (one read a pass), while a sync turn runs.
_TALLY: ContextVar[LinkTally | None] = ContextVar("link_tally", default=None)
_REGISTRY: ContextVar[dict[str, tuple[str, str]] | None] = ContextVar("link_registry", default=None)
# Each written item's counts by its stored address, while a worker's upload is stored.
_OWNERS: ContextVar[dict[str, WriteCounts] | None] = ContextVar("link_owners", default=None)


def owned_classes() -> tuple[str, ...]:
    """The asserter prefixes the registered contributors write: what a derive owns."""
    return tuple(dict.fromkeys(p for c in _CONTRIBUTORS for p in c.asserters))


def derive_classes() -> tuple[str, ...]:
    """The profile digest classes the registered contributors read: what a derivation
    record must hold at the profile's digests to be current to this build. A class
    another build reads is not compared, so builds that run different contributors
    never mark each other's records behind."""
    return tuple(dict.fromkeys(c.digest_class for c in _CONTRIBUTORS))


def owns_facets() -> bool:
    """Whether a registered contributor states facet values: a derive owns an item's
    facet rows only then, so a build without one never tombstones another's."""
    return FACETS_CLASS in derive_classes()


def applied_digests(own: SourceProfile, applied: SourceProfile) -> dict[str, str]:
    """The digest of every profile class this build applies: the derive's under
    `applied`, the source's profile with its kind's default rules
    (`source_profile.applied_profile`), and the write path's (`WRITE_PATH_CLASSES`) under
    `own`, the source's profile alone, which a write keys its chunks under
    (`key_outputs.key_profile`). The sync's skip check compares the derive's alone."""
    return class_digests(applied, derive_classes()) | class_digests(own, WRITE_PATH_CLASSES)


async def links_open() -> bool:
    """True once every live replica runs the link writers (LINK_WRITE_MIGRATION), read at
    most once per `instances.FLEET_CACHE_S` per process; False on any read error
    (`fleet_at` fails closed)."""
    return await fleet_at_cached(LINK_WRITE_MIGRATION)


async def may_hold_rows() -> bool:
    """Whether a row may exist for a deletion, a source's removal or a move to reach:
    the gate reads open, or its cached answer reads closed and a fresh fleet read does
    not show a replica behind (an unread fleet counts as open). A replica whose cache
    still reads closed then never leaves live a row another wrote once the gate opened;
    before the gate, when no row can exist, they read no link table. A rollback below the
    gate after rows were written reads behind too, and those rows stay
    (docs/architecture/links.md#rolling-upgrade)."""
    if await links_open():
        return True
    return await fleet_state(get_client(), LINK_WRITE_MIGRATION) is not False


async def served_open() -> bool:
    """True once every live replica derives from the text a read serves
    (SERVED_TEXT_MIGRATION), read at most once per `instances.FLEET_CACHE_S` per process;
    False on any read error (`fleet_at` fails closed). From then on a record without the
    `text` part, which every derive of this build stamps, reads behind (`with_text`), so
    the sync's catch-up and a catch-up lap derive again every item an earlier build
    derived."""
    return await fleet_at_cached(SERVED_TEXT_MIGRATION)


def not_ready() -> OverloadedError:
    """The refusal of a link write before every live replica runs the link writers."""
    return OverloadedError(ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete")


@contextlib.contextmanager
def tally_into(tally: LinkTally) -> Iterator[None]:
    """Count the link writes of the block, its child tasks' included, into `tally`."""
    token, registry = _TALLY.set(tally), _REGISTRY.set({})
    try:
        yield
    finally:
        _REGISTRY.reset(registry)
        _TALLY.reset(token)


@contextlib.contextmanager
def registry_kept() -> Iterator[None]:
    """The block's mirrored-source registry reads (`_registered`) kept in the bound memo
    (`tally_into`), or in a fresh one when none is bound."""
    if _REGISTRY.get() is not None:
        yield
        return
    token = _REGISTRY.set({})
    try:
        yield
    finally:
        _REGISTRY.reset(token)


@contextlib.contextmanager
def counts_into(owners: dict[str, WriteCounts]) -> Iterator[None]:
    """Keep the counts of each item the block's link writes wrote, its child tasks'
    included, in `owners` by the item's stored address: the last write's of each."""
    token = _OWNERS.set(owners)
    try:
        yield
    finally:
        _OWNERS.reset(token)


# ---- planning a write ----


@dataclass(frozen=True, slots=True)
class Entry:
    """One owner a write replaces the owned rows of: what it states, who writes, what
    its contributors dropped before asserting (the extractors' matches dropped and their
    counts by extractor too), the text hash, profile version and profile class digests
    its record keeps, a preview's match notes, and its facet values (None: a write that
    states none)."""

    item: ItemRef
    writer: Writer
    links: Sequence[LinkAssertion] = ()
    aliases: Sequence[AliasAssertion] = ()
    counts: Mapping[str, int] = field(default_factory=dict)
    content_sha256: str = ""
    profile_version: int = 0
    profile_digests: Mapping[str, str] = field(default_factory=dict)
    matches_dropped: int = 0
    extractors: Mapping[str, ExtractorCount] = field(default_factory=dict)
    # asserters whose live links the write keeps as stored (`Contribution.held`)
    held: frozenset[str] = frozenset()
    notes: Sequence[MatchNote] = ()
    # The `keys` digest of the profile the item's stored chunks were keyed under, by the
    # write that stored them or a check that compared them; None keeps the record's.
    keys_digest: str | None = None
    facets: FacetResult | None = None
    # the machine blocks its derive ignored, as (block rule id, reason)
    block_issues: Sequence[tuple[str, str]] = ()
    # its blocks as read, for a preview
    blocks: machine_blocks.Evaluated | None = None
    # no stored row names the owner (`_entry_of`): it takes its record's label columns
    # (`_headed`), and its link tombstones keep those of the rows they retire (`_link_rows`)
    headless: bool = False


@dataclass(frozen=True, slots=True)
class Owned:
    """What one owner's write does: its link, alias and facet diffs, its counts, its
    record as read (None: none, or not read), how many of its wanted links it keeps, the
    keys of its link inserts that rewrite a live link (a new payload) rather than add one,
    its facet rows as read, tombstones too, and for a lineage plan the keys of the
    write's asserters it holds, live or tombstoned, that the write does not keep."""

    entry: Entry
    links: LinkDiff
    aliases: AliasDiff
    counts: WriteCounts
    record: DerivationRecord | None
    kept: int = 0
    rewrites: frozenset[OwnedKey] = frozenset()
    facets: FacetDiff = FacetDiff()
    facets_live: Mapping[FacetKey, LiveFacet] = field(default_factory=dict)
    dropped: frozenset[OwnedKey] = frozenset()

    @property
    def writes(self) -> bool:
        return bool(
            self.links.inserts
            or self.links.tombstones
            or self.aliases.inserts
            or self.aliases.tombstones
            or self.facets.writes
        )


@dataclass(frozen=True, slots=True)
class Plan:
    """A write of many owners of one namespace, as `_write` stores it."""

    org: str
    namespace: str
    owners: tuple[Owned, ...]
    now: datetime
    now_ns: int

    @property
    def counts(self) -> dict[str, WriteCounts]:
        return {o.entry.item.owner_uri: o.counts for o in self.owners}

    def dropped_keys(self, owner_uri: str) -> frozenset[OwnedKey]:
        """For a lineage plan, the owner's keys of the plan's asserters, live or
        tombstoned, that the write does not keep: those it tombstones and those an earlier
        write left tombstoned. Empty for any other plan."""
        return next(
            (o.dropped for o in self.owners if o.entry.item.owner_uri == owner_uri), frozenset()
        )


def normalised(
    index: RelationIndex,
    relation: str,
    from_address: str,
    to_address: str,
    *,
    lineage: bool = False,
) -> relations.Normalised | relations.Refusal:
    """A link between two addresses in their stored form, as the write path stores it:
    the relation under its registered name, the ends swapped for an inverse spelling or
    for a direction they fit only reversed (`relations.normalise` over their endpoint
    tokens). A decision relation is refused unless decision lineage writes it
    (`lineage`)."""
    return relations.normalise(
        index,
        relation,
        endpoint_token(from_address),
        endpoint_token(to_address),
        from_address,
        to_address,
        lineage=lineage,
    )


def _retired(index: RelationIndex) -> frozenset[str]:
    return frozenset(n for n, d in index.relations.items() if d.status == "tombstoned")


def _known_kind(asserter: str) -> bool:
    """Whether `asserter_kind` knows who stands behind `asserter`."""
    try:
        asserter_kind(asserter)
    except ValueError:
        return False
    return True


def _checked(
    org: str,
    links: Iterable[LinkAssertion],
    index: RelationIndex,
    asserters: AsserterClass,
    counts: Counter[str],
    *,
    lineage: bool = False,
) -> dict[OwnedKey, LinkAssertion]:
    """`links` in their stored form by their owned key, keyed once here, each first of its
    key: addresses without signature parameters and canonical, the relation under its
    registered name (ends swapped for an inverse spelling), attributes in their typed
    text, and the authority settled against the relation's class. A refused or invalid
    one is counted, never stored; so is one whose asserter has no known kind, which no
    owner's deletion would retract. A decision relation passes only for decision
    lineage (`lineage`)."""
    kept: dict[OwnedKey, LinkAssertion] = {}
    for a in links:
        if not owns(a.asserter, asserters) or not _known_kind(a.asserter):
            counts["asserter_invalid"] += 1
            continue
        try:
            (f, f_cut), (t, t_cut) = stored_address(a.from_address), stored_address(a.to_address)
        except ValueError:
            counts["address_invalid"] += 1
            continue
        n = normalised(index, a.relation, f, t, lineage=lineage)
        if isinstance(n, relations.Refusal):
            counts[n.reason] += 1
            continue
        attrs = relations.check_attributes(
            n.definition, a.attributes, attributes_max=settings.knowledge_relation_attributes_max
        )
        if isinstance(attrs, relations.Refusal):
            counts[attrs.reason] += 1
            continue
        if a.valid_from and a.valid_to and a.valid_to < a.valid_from:
            counts["validity"] += 1
            continue
        if f_cut or t_cut:
            counts["signature_stripped"] += 1  # stored, without the signature
        stated_strong = a.authority == Authority.STRONG
        auth = relations.settle_authority(
            n.definition, policy_matched=stated_strong, basis=str(a.basis), ceiling=a.ceiling
        )
        rule = a.authority_rule if stated_strong else f"relation:{n.relation}"
        out = replace(
            a,
            relation=n.relation,
            from_address=n.from_address,
            to_address=n.to_address,
            attributes=dict(attrs),
            authority=Authority(auth),
            authority_rule=rule if auth == Authority.STRONG.value else "",
        )
        kept.setdefault(owned_key(out, org), out)
    return kept


def _wanted_aliases(
    item: ItemRef, aliases: Iterable[AliasAssertion], counts: Counter[str]
) -> list[AliasAssertion]:
    """`aliases` with each alias address in its stored form (`stored_address`), the first
    of each alias key. One whose alias address is no address, or that names an address
    not in canonical form (but in the owner's own lookup alias, which names its stored
    address), is counted and dropped."""
    kept: dict[int, AliasAssertion] = {}
    for a in aliases:
        own = a.reason == AliasReason.LOOKUP_FORM and a.canonical_address == item.owner_uri
        try:
            address, cut = stored_address(a.alias_address)
            if not own and canonical(a.canonical_address) != a.canonical_address:
                raise ValueError("address_invalid")
        except ValueError:
            counts["address_invalid"] += 1
            continue
        if cut:
            counts["signature_stripped"] += 1
        kept.setdefault(key(item.org, address), replace(a, alias_address=address))
    return list(kept.values())


async def _indexes(
    org: str,
    entries: Sequence[Entry],
    live: Mapping[str, Mapping[Any, LiveRow]],
    asserters: AsserterClass,
) -> dict[str, RelationIndex]:
    """The relation registry of each registry namespace whose owners state links or
    hold live rows of `asserters` (a retired relation's rows are kept): no read for a
    write that touches no link."""
    wanted = {
        e.item.registry_namespace or e.item.namespace
        for e in entries
        if e.links
        or any(
            not r.removed and owns(r.asserter, asserters)
            for r in live.get(e.item.owner_uri, {}).values()
        )
    }
    return {ns: await load_relations(org, ns) for ns in sorted(wanted)}


async def plan(
    org: str,
    namespace: str,
    entries: Sequence[Entry],
    *,
    asserters: AsserterClass,
    aliases: frozenset[str],
    records: bool,
    retract: bool = False,
    facets: bool = False,
    lineage: bool = False,
    relabel: bool = False,
) -> Plan:
    """What replaces the live rows of `entries` (owners of `namespace`) that `asserters`
    and `aliases` own, and with `facets` their facet values: one keyed read of the
    owners' links, and of their aliases, facets and records when asked; no read of links
    for a write that states none and owns none. With `records` the facets are read only
    for the owners that have a record: only a derive writes facet values, under the
    record it wrote first, and a purge deletes them before the record. A pending record
    (`records`) rewrites every wanted row and sends every owned link tombstone again,
    and so does one written under other label columns than the owner head's
    (`_relabelled`) for the links and facet values, which carry them; with `relabel`, a
    write that keeps no record does so for an owner whose live links of `asserters`
    carry other label columns than its own (`_links_relabelled`). An owner with no
    stored row takes its record's (`_headed`). With `retract` a live row of a retired
    relation is tombstoned too. Only decision lineage passes `lineage`, which lets its
    assertions state the decision relations. It writes nothing: a preview runs it alone."""
    now, now_ns = naive_utc_now_ms(), time.time_ns()
    owners = [e.item.owner_uri for e in entries]
    reads_links = bool(asserters) or any(e.links for e in entries)
    with sequential_reads():
        live = await store.live_owned(org, namespace, owners) if reads_links else {}
        live_aliases = await store.live_aliases(org, namespace, owners) if aliases else {}
        stored = await store.derivation_records(org, namespace, owners) if records else {}
        faceted = [u for u in owners if u in stored] if records else owners
        live_facets = (
            await facets_store.live_facets(org, namespace, faceted) if facets and faceted else {}
        )
        indexes = {} if retract else await _indexes(org, entries, live, asserters)
    retired = {ns: _retired(index) for ns, index in indexes.items()}
    planned = []
    for e in entries:
        uri = e.item.owner_uri
        registry = e.item.registry_namespace or e.item.namespace
        index = indexes.get(registry)
        counts: Counter[str] = Counter(e.counts)
        kept = (
            _checked(org, e.links, index, asserters, counts, lineage=lineage)
            if index is not None
            else {}
        )
        owned = live.get(uri, {})
        # a held asserter's live links it did not state again stay as stored: neither
        # diffed nor tombstoned, and counted against the item's cap as the others are
        holds = tuple(e.held)
        held = {
            k
            for k, r in owned.items()
            if holds and k not in kept and not r.removed and owns(r.asserter, holds)
        }
        if held:
            owned = {k: r for k, r in owned.items() if k not in held}
        others = len(held) + sum(
            1 for r in owned.values() if not r.removed and not owns(r.asserter, asserters)
        )
        kept, capped = cap(kept, max(0, settings.knowledge_links_per_item_max - others))
        record = stored.get(uri)
        e = _headed(e, record)
        pending = record is not None and record.state == "pending"
        # An owner whose label columns changed writes its links and facet values again,
        # which carry them; an alias carries none.
        rewrite = pending or (
            _relabelled(record, e)
            if record is not None
            else relabel and _links_relabelled(owned, e.item, asserters)
        )
        links = diff(
            owned,
            kept,
            writer=e.writer,
            asserters=asserters,
            retired=retired.get(registry, frozenset()),
            rewrite=rewrite,
            now=now,
            now_ns=now_ns,
        )
        alias = alias_diff(
            live_aliases.get(uri, {}),
            _wanted_aliases(e.item, e.aliases, counts),
            org=org,
            item=e.item,
            writer=e.writer,
            reasons=aliases,
            rewrite=pending,
            now=now,
            now_ns=now_ns,
        )
        held_facets = live_facets.get(uri, {})
        facet = (
            facet_diff(
                held_facets,
                e.facets.values if e.facets is not None else (),
                item=e.item,
                writer=e.writer,
                rewrite=rewrite,
                now=now,
                now_ns=now_ns,
                unread=e.facets.unread if e.facets is not None else frozenset(),
            )
            if facets
            else FacetDiff()
        )
        retracted = sum(1 for t in links.tombstones if not owned[t.key].removed)
        written = WriteCounts.of(
            counts,
            written=len(links.inserts),
            retracted=retracted,
            capped=capped,
            matches_dropped=e.matches_dropped,
            facets_written=len(facet.inserts),
            facets_dropped=sum(e.facets.dropped.values()) if e.facets is not None else 0,
        )
        rewrites = frozenset(
            w.key for w in links.inserts if (r := owned.get(w.key)) is not None and not r.removed
        )
        # what a lineage erase deletes (`Plan.dropped_keys`): no other writer reads it
        dropped = (
            frozenset(k for k, r in owned.items() if owns(r.asserter, asserters)) - kept.keys()
            if lineage
            else frozenset()
        )
        planned.append(
            Owned(
                e,
                links,
                alias,
                written,
                record,
                kept=len(kept),
                rewrites=rewrites,
                facets=facet,
                facets_live=held_facets,
                dropped=dropped,
            )
        )
    return Plan(org, namespace, tuple(planned), now, now_ns)


# ---- writing a plan ----


def _link_rows(p: Plan, o: Owned) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    e = o.entry
    # A tombstone carries the owner head's label columns, as every new version does; with
    # no head (`Entry.headless`), those of the row it retires, which the live read holds.
    label = {} if e.headless else e.item.label_columns()
    return (
        [
            store.link_row(
                e.item,
                w.assertion,
                e.writer,
                asserted_at=w.asserted_at,
                version=w.version,
                ends=w.ends,
            )
            for w in o.links.inserts
        ],
        [
            {**store.owned_row(p.org, p.namespace, e.item.owner_uri, t), **label}
            for t in o.links.tombstones
        ],
    )


def _alias_rows(p: Plan, o: Owned) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    e = o.entry
    return (
        [
            store.alias_row(
                e.item,
                e.writer,
                alias_address=w.assertion.alias_address,
                canonical_address=w.assertion.canonical_address,
                reason=w.assertion.reason,
                asserted_at=w.asserted_at,
                version=w.version,
            )
            for w in o.aliases.inserts
        ],
        [store.owned_row(p.org, p.namespace, e.item.owner_uri, t) for t in o.aliases.tombstones],
    )


def _facet_rows(p: Plan, o: Owned) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    e = o.entry
    label = e.item.label_columns()
    return (
        [
            facets_store.facet_row(e.item, e.writer, w.value, version=w.version)
            for w in o.facets.inserts
        ],
        [
            {**facets_store.owned_row(p.org, p.namespace, e.item.owner_uri, t), **label}
            for t in o.facets.tombstones
        ],
    )


def _record_row(
    e: Entry, counts: WriteCounts, state: State, version: int, digests: Mapping[str, str]
) -> dict[str, Any]:
    return store.derivation_row(
        e.item,
        e.writer,
        content_sha256=e.content_sha256,
        profile_version=e.profile_version,
        profile_digest=digest_text(digests),
        state=state,
        counts=counts.derivation(),
        version=version,
    )


def _stamped(e: Entry) -> dict[str, str]:
    """The class digests a write of `e` sets: those it derived, and the `keys` one its
    chunks were keyed or checked under."""
    if e.keys_digest is None:
        return dict(e.profile_digests)
    return {**e.profile_digests, KEYS_CLASS: e.keys_digest}


def _recorded(o: Owned) -> dict[str, str]:
    """The class digests the owner's record holds once written: `_stamped`, and for a
    derive that stamps no `keys` digest the record's own `keys` part, which still names
    the profile its chunks were keyed under."""
    digests = _stamped(o.entry)
    # Only a source's derive sets class digests: an unsourced owner's record and a
    # retraction's keep no `keys` part.
    if o.entry.profile_digests and KEYS_CLASS not in digests and o.record is not None:
        if kept := digest_parts(o.record.profile_digest).get(KEYS_CLASS):
            digests[KEYS_CLASS] = kept
    return digests


def _headed(e: Entry, record: DerivationRecord | None) -> Entry:
    """`e`, a headless owner with its record's label columns: with no head to take them
    from, the record it writes, pending or retracted, and its facet tombstones, whose live
    read holds no label column, keep those its record was written under."""
    if not e.headless or record is None:
        return e
    item = replace(
        e.item, label_set_id=record.label_set_id, reach_removed=tuple(record.reach_removed)
    )
    return replace(e, item=item)


def _relabelled(record: DerivationRecord, e: Entry) -> bool:
    """Whether the owner head's label columns changed since its record was written: every
    row the owner holds is then written again with the head's new ones."""
    return (record.label_set_id, tuple(record.reach_removed)) != (
        e.item.label_set_id,
        tuple(e.item.reach_removed),
    )


def _links_relabelled(
    owned: Mapping[OwnedKey, LiveRow], item: ItemRef, asserters: AsserterClass
) -> bool:
    """Whether a live link of `asserters` the owner holds was written under other label
    columns than `item` carries, its head's: how a write that keeps no record finds an
    owner whose head took other label columns since."""
    label = (item.label_set_id, tuple(item.reach_removed))
    return any(
        not r.removed
        and owns(r.asserter, asserters)
        and (r.label_set_id, tuple(r.reach_removed)) != label
        for r in owned.values()
    )


def _settled(o: Owned, state: RecordState) -> bool:
    """Whether the owner's record needs no new version once its rows are written: it
    reads `state` at the owner's revision, text, source, label columns and the profile
    digests of the classes this write sets (`_stamped`), or, for a retraction, there is
    none. A part the write keeps from the record forces no new version."""
    r, item = o.record, o.entry.item
    if r is None:
        return state == "retracted"
    if state == "retracted":
        return r.state == "retracted"
    return (
        (r.state, r.revision, r.content_sha256, r.source_name)
        == ("current", item.revision, o.entry.content_sha256, item.source_name)
        and not _relabelled(r, o.entry)
        and digest_current(r.profile_digest, _stamped(o.entry))
    )


async def _write(p: Plan, *, records: RecordState | None, recorded_only: bool = False) -> None:
    """Store `p`: with `records`, first a `pending` record for each owner with rows to
    write, then the link rows, the alias rows and the facet rows in statements of whole
    owners (each owner's new versions before its tombstones, so one owner's facet swap is
    one part and one view block), then the final records, versioned when they are
    written, so, while the replicas' clocks agree, a record a source's removal wrote
    while the rows went in does not hide one that follows them. With `recorded_only`, an
    owner with no record gets none.
    A failed statement raises: the owners before it are on their new set, those after it
    on their old one, and each keeps its pending record, which the next write of it reads
    as a rewrite."""
    changed = [o for o in p.owners if o.writes]
    recorded = [o for o in p.owners if o.record is not None] if recorded_only else p.owners
    base = {
        o.entry.item.owner_uri: passing(p.now_ns, o.record.version) if o.record else p.now_ns
        for o in recorded
    }
    if records and (pending := [o for o in recorded if o.writes]):
        await store.insert_derivations(
            [
                _record_row(
                    o.entry, o.counts, "pending", base[o.entry.item.owner_uri], _recorded(o)
                )
                for o in pending
            ]
        )
    for table, rows_of in (
        (store.insert_links, _link_rows),
        (store.insert_aliases, _alias_rows),
        (facets_store.insert_facets, _facet_rows),
    ):
        packed = statements(
            (rows_of(p, o) for o in changed),
            rows_max=STATEMENT_ROWS_MAX,
            bytes_max=STATEMENT_BYTES_MAX,
        )
        for statement in packed:
            await table(statement)
    if records:
        final = [o for o in recorded if o.writes or not _settled(o, records)]
        if final:
            now_ns = time.time_ns()
            await store.insert_derivations(
                [
                    _record_row(
                        o.entry,
                        o.counts,
                        records,
                        passing(now_ns, base[o.entry.item.owner_uri]),
                        _recorded(o),
                    )
                    for o in final
                ]
            )
    _counted(p)


def _counted(p: Plan) -> None:
    """The plan's counts into the bound sync tally, the bound item counts
    (`counts_into`) and the link and extractor metrics, the extractors' by (origin,
    outcome): `matched`, or the reason a match or output was not asserted."""
    tally, owners = _TALLY.get(), _OWNERS.get()
    written: Counter[tuple[str, str]] = Counter()
    refused: Counter[str] = Counter()
    matches: Counter[tuple[str, str]] = Counter()
    for o in p.owners:
        if owners is not None:
            owners[o.entry.item.owner_uri] = o.counts
        if tally is not None:
            tally.add(o.counts)
            tally.add_extractors(o.entry.extractors)
            if o.entry.facets is not None:
                tally.add_facets(o.entry.facets)
            if o.entry.block_issues:
                tally.add_block_issues(o.entry.item.owner_uri, o.entry.block_issues)
        refused.update(o.counts.refused)
        for w in o.links.inserts:
            label = w.assertion.relation
            if relations.seed_entry(label) is None:
                label = _OTHER_RELATION
            written[(label, str(w.assertion.authority))] += 1
        for extractor, c in o.entry.extractors.items():
            origin = extractor.partition("/")[0]
            matches[(origin, "matched")] += c.matched
            for reason, n in c.dropped.items():
                matches[(origin, reason)] += n
    if written:
        record_links_written(written)
    if refused:
        record_links_refused(refused)
    if matches := +matches:
        record_extractor_matches(matches)


# ---- explicit declarers ----


async def assert_links(
    item: ItemRef,
    assertions: Sequence[LinkAssertion],
    *,
    asserters: AsserterClass,
    writer: Writer,
) -> WriteCounts:
    """Replace `item`'s live links of `asserters` with `assertions`. The caller serialises
    writes of one owner's asserter class (a document claim or its own lease). Raises
    OverloadedError(rollout_incomplete) before the gate, and any store error: an explicit
    declaration lives in no text a later derive could read."""
    if not await links_open():
        raise not_ready()
    with query_step_tag("knowledge.links.assert"):
        p = await plan(
            item.org,
            item.namespace,
            [Entry(item, writer, links=tuple(assertions))],
            asserters=asserters,
            aliases=frozenset(),
            records=False,
        )
        await _write(p, records=None)
    return p.counts[item.owner_uri]


ASSERT_BATCH_OWNERS: Final = 500  # not a setting: the owners one keyed read and write take


@dataclass(frozen=True, slots=True)
class Asserted:
    """One owner's whole set of links of a batch's asserter class: () retracts its rows."""

    item: ItemRef
    assertions: Sequence[LinkAssertion]
    content_sha256: str = ""  # the text hash its derivation record keeps


def _summed(counts: Iterable[WriteCounts]) -> WriteCounts:
    """The counts of many owners' writes as one."""
    reasons: Counter[str] = Counter()
    written = retracted = capped = 0
    for c in counts:
        reasons.update(c.reasons)
        written, retracted, capped = written + c.written, retracted + c.retracted, capped + c.capped
    return WriteCounts.of(reasons, written=written, retracted=retracted, capped=capped)


async def assert_batch(
    owned: Sequence[Asserted],
    *,
    writer: Writer,
    asserters: AsserterClass,
    record_digests: Mapping[str, str] | None = None,
) -> WriteCounts:
    """`assert_links` for many owners of one (org, namespace), every row written as
    `writer`: ASSERT_BATCH_OWNERS owners at a time, each chunk one `plan` (one keyed read
    of its owners' live rows) and one `_write`, so its rows, versions and counters are
    `assert_links`'s. Each owner's `ItemRef` carries its head's label columns, and a live
    row of the class written under others is written again with them (`relabel`). With
    `record_digests` (class -> digest), a writer outside a source's derive then records
    each owner of the chunk (`_batch_records`). The counts summed. Raises
    OverloadedError(rollout_incomplete) before the gate, and any store error, as
    `assert_links` does."""
    if not owned:
        return WriteCounts()
    if not await links_open():
        raise not_ready()
    org, namespace = owned[0].item.org, owned[0].item.namespace
    if any((o.item.org, o.item.namespace) != (org, namespace) for o in owned):
        raise ValueError("assert_batch: every owner of one org and namespace")
    counts: list[WriteCounts] = []
    with query_step_tag("knowledge.links.assert"):
        for chunk in batched(owned, ASSERT_BATCH_OWNERS):
            entries = [
                Entry(o.item, writer, links=tuple(o.assertions), content_sha256=o.content_sha256)
                for o in chunk
            ]
            p = await plan(
                org,
                namespace,
                entries,
                asserters=asserters,
                aliases=frozenset(),
                records=False,
                relabel=True,
            )
            await _write(p, records=None)
            if record_digests:
                await store.insert_derivations(_batch_records(p, record_digests))
            counts += p.counts.values()
    return _summed(counts)


def _batch_records(p: Plan, digests: Mapping[str, str]) -> list[dict[str, Any]]:
    """One derivation record per owner of `p`, written after its rows: at the item's
    revision, text hash and source name, with `digests` as its classes and the owner's
    counts; `retracted` for an owner that states nothing and lost rows. A failure between
    the rows and the records leaves an owner's record behind, so its writer derives it
    again, where the diff writes nothing and the record lands."""
    version = time.time_ns()
    return [
        _record_row(
            o.entry,
            o.counts,
            "retracted" if not o.entry.links and o.links.tombstones else "current",
            version,
            digests,
        )
        for o in p.owners
    ]


async def assert_exact(
    item: ItemRef,
    assertions: Sequence[LinkAssertion],
    retract: Collection[OwnedKey] = (),
    *,
    writer: Writer,
) -> WriteCounts:
    """Write `assertions` and tombstone the `retract` keys of `item`, touching no other
    row: the form of `assert_links` for a declarer that owns single keys rather than an
    asserter class, such as one person's confirmation beside another person's. Each
    assertion is checked as `assert_links` checks it; the per-item cap does not apply, as
    each key is one person's on a link the owner holds already. The caller serialises
    writes of the owner. Raises as `assert_links` does."""
    if not await links_open():
        raise not_ready()
    asserters = tuple(sorted({a.asserter for a in assertions} | {k.asserter for k in retract}))
    now, now_ns = naive_utc_now_ms(), time.time_ns()
    counts: Counter[str] = Counter()
    with query_step_tag("knowledge.links.assert"):
        with sequential_reads():
            owned = await store.live_owned(item.org, item.namespace, [item.owner_uri])
            index = (
                await load_relations(item.org, item.registry_namespace or item.namespace)
                if assertions
                else None
            )
        live = owned.get(item.owner_uri, {})
        wanted = {} if index is None else _checked(item.org, assertions, index, asserters, counts)
        named = {*wanted, *retract}
        links = diff(
            {k: r for k, r in live.items() if k in named},
            wanted,
            writer=writer,
            asserters=asserters,
            retired=frozenset(),
            rewrite=False,
            now=now,
            now_ns=now_ns,
        )
        written = WriteCounts.of(
            counts, written=len(links.inserts), retracted=len(links.tombstones), capped=0
        )
        entry = Entry(item, writer, links=tuple(assertions))
        owner = Owned(entry, links, AliasDiff(), written, None)
        await _write(Plan(item.org, item.namespace, (owner,), now, now_ns), records=None)
    return written


async def assert_lineage_links(
    owner: ItemRef, links: Sequence[LineageLink], *, writer: Writer, erase: bool = False
) -> WriteCounts:
    """Replace the live lineage links of the decision `owner` with `links`, its whole
    set: what is new is written and what is gone tombstoned, each row `declared`,
    settled strong by the decision relations' class and asserted by LINEAGE_ASSERTER.
    Only decision lineage calls it, holding the decision's own lease. With `erase`,
    every version of each lineage key the decision holds that the write does not keep
    (outside the set, or dropped from it by the checks or the item cap) is deleted, live
    or tombstoned by this call or an earlier one, so no row names a removed item. Links
    past `knowledge_links_per_item_max` are not written: counted in `capped` and logged.
    A `links` that does not fit its owner raises ValueError (`check_lineage`); before
    the gate it raises as `assert_links` does."""
    check_lineage(owner.owner_uri, links)
    if not await links_open():
        raise not_ready()
    # A lead here means no trust policy matched: the class settles each row strong.
    wanted = tuple(
        LinkAssertion(
            link.relation,
            link.from_address,
            link.to_address,
            Basis.DECLARED,
            Authority.LEAD,
            LINEAGE_ASSERTER,
        )
        for link in links
    )
    with query_step_tag("knowledge.links.lineage"):
        # Its reads choose what is tombstoned and, with `erase`, deleted.
        with decision_reads():
            p = await plan(
                owner.org,
                owner.namespace,
                [Entry(owner, writer, links=wanted)],
                asserters=LINEAGE_ASSERTER,
                aliases=frozenset(),
                records=False,
                lineage=True,
            )
        await _write(p, records=None)
    if erase and (gone := p.dropped_keys(owner.owner_uri)):
        with query_step_tag("knowledge.links.lineage_erase"):
            await store.delete_owned_keys(owner.org, owner.namespace, owner.owner_uri, list(gone))
    counts = p.counts[owner.owner_uri]
    if counts.capped:
        log.warning(
            "decision %s: %d lineage links past knowledge_links_per_item_max were not written",
            owner.owner_uri,
            counts.capped,
        )
    return counts


async def assert_aliases(
    org: str,
    namespace: str,
    owned: Mapping[str, Sequence[AliasAssertion]],
    *,
    writer: Writer,
    reasons: frozenset[str],
    source_name: str = "",
    revision: int = 0,
) -> dict[str, WriteCounts]:
    """Replace each owner's live aliases of `reasons` with its listed ones (`owned`, by
    owner address; '' for a source-level mapping); the counts by owner. Raises as
    `assert_links` does."""
    if not await links_open():
        raise not_ready()
    entries = [
        Entry(ItemRef(org, namespace, uri, revision, source_name), writer, aliases=tuple(a))
        for uri, a in owned.items()
    ]
    with query_step_tag("knowledge.links.assert"):
        p = await plan(org, namespace, entries, asserters=(), aliases=reasons, records=False)
        await _write(p, records=None)
    return p.counts


async def retract_aliases(org: str, namespace: str, cuts: Mapping[str, int], *, actor: str) -> int:
    """Tombstone each live alias an owner of `cuts` (owner address -> version) asserted
    at or before its cut, read from the owner-keyed copy; an alias asserted after its cut,
    by an owner written again, stays. `actor` is the remover. Answers the aliases
    tombstoned. Raises as `assert_aliases` does."""
    if not cuts:
        return 0
    if not await links_open():
        raise not_ready()
    with query_step_tag("knowledge.links.retract"):
        live = await store.live_aliases(org, namespace, list(cuts))
        now, now_ns = naive_utc_now_ms(), time.time_ns()
        rows = [
            store.owned_row(
                org, namespace, owner, tombstone(row, actor=actor, now=now, now_ns=now_ns)
            )
            for owner, aliases in live.items()
            for row in aliases.values()
            if not row.removed and row.version <= cuts[owner]
        ]
        for statement in statements(
            [(rows, [])], rows_max=STATEMENT_ROWS_MAX, bytes_max=STATEMENT_BYTES_MAX
        ):
            await store.insert_aliases(statement)
    return len(rows)


# ---- the document write's derive and retraction ----


def _source_tag(tags: Sequence[str]) -> str:
    """The name in a `source:<name>` tag of `tags`, the first by sort order of several,
    '' with none."""
    return min(source_names_of(tags), default="")


def written_by_source(row: DocumentRow) -> bool:
    """Whether a source's sync wrote the row: derived from it as stored. A pushed,
    uploaded or agent-written row owns only its lookup alias and explicit links."""
    return sync_wrote(row.actor, row.source_uri, row.tags)


def sync_wrote(actor: str, source_uri: str, tags: Sequence[str]) -> bool:
    """`written_by_source` over a row's writer, address and tags, for a read that selects
    no whole row."""
    return actor == SYNC_WORKER_ACTOR and bool(_source_tag(tags) or source_id(source_uri, tags))


def _writer(row: DocumentRow, actor: str) -> Writer:
    """The identity a row's link rows carry, so they go with the item's user."""
    return Writer(
        actor=actor,
        source_class=row.source_class,
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
    )


def _lookup(row: DocumentRow) -> AliasAssertion:
    """The row's own alias: its address in canonical form (`plan` strips and
    canonicalises it) names the address it is stored under."""
    return AliasAssertion(row.source_uri, row.source_uri, AliasReason.LOOKUP_FORM)


async def _registries(org: str, rows: Sequence[DocumentRow]) -> dict[str, tuple[str, str]]:
    """Each mirrored source id among `rows` -> (registration namespace, source name)
    (`_registered`)."""
    ids = {sid: r.namespace for r in rows if (sid := source_id(r.source_uri, r.tags))}
    return await _registered(org, ids)


async def _registered(org: str, ids: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    """Each mirrored source id of `ids` (id -> the mirror its copy is in) ->
    (registration namespace, source name): a mirror's namespace, then its active mirrored
    registrations, read once a sync turn (`tally_into`) or a block (`registry_kept`) and
    otherwise at each call. An id no active registration holds is absent."""
    memo = _REGISTRY.get()
    found = memo if memo is not None else {}
    if missing := {sid: ns for sid, ns in ids.items() if sid not in found}:
        owners = await legal_holds.mirror_owners(org, sorted(set(missing.values())))
        registered = await source_access.active_sources(org, sorted(set(owners.values())))
        by_id = {str(s["source_id"]): (str(s["namespace"]), str(s["name"])) for s in registered}
        found.update({sid: by_id[sid] for sid in missing if sid in by_id})
    return found


@dataclass(frozen=True, slots=True)
class _Derived:
    row: DocumentRow
    actor: str
    item: ItemRef
    source: tuple[str, str]  # (registration namespace, source name)
    source_id: str = ""  # a mirrored copy's registration id; '' for one keyed by name

    @property
    def namespace(self) -> str:
        return self.item.namespace


class NamedItem(NamedTuple):
    """How a derive names a source item."""

    item: ItemRef  # its owner reference
    source: tuple[str, str]  # (registration namespace, source name)
    source_id: str  # a mirrored copy's registration id; '' for one keyed by name


def _head_label(head: object) -> dict[str, Any]:
    """The label columns of an owner's stored row or head read, which every link, facet
    value and derivation record of the item copies (`ItemRef`)."""
    label = label_scope.carried(head, label_scope.DEPENDENT_COLUMNS)
    return {"label_set_id": label["label_set_id"], "reach_removed": tuple(label["reach_removed"])}


def _named(
    org: str,
    namespace: str,
    source_uri: str,
    revision: int,
    tags: Sequence[str],
    registry: Mapping[str, tuple[str, str]],
    *,
    head: object = None,
) -> NamedItem | None:
    """How a derive names the source item at `source_uri` with `tags` in `namespace`. A
    mirrored copy (`source_id`: its address and `source-id:` tag agree; it carries its
    source's `source:<name>` tag too) is keyed by the source's id under the registration
    namespace `registry` gives it (`_registered`); any other by the name in its
    `source:<name>` tag under `namespace`. None for a mirrored copy `registry` does not
    hold and for an item with neither tag. `head`: the item's stored row, whose label
    columns the rows derived from it copy (None: a lookup that writes none)."""
    if sid := source_id(source_uri, tags):
        if (source := registry.get(sid)) is None:
            return None
        key = sid
    elif key := _source_tag(tags):
        source = (namespace, key)
    else:
        return None
    label = _head_label(head) if head is not None else {}
    item = ItemRef(org, namespace, source_uri, revision, key, source[0], **label)
    return NamedItem(item, source, sid)


async def _derived_items(org: str, pairs: Sequence[tuple[DocumentRow, str]]) -> list[_Derived]:
    """The source items of `pairs` (row, actor) with their owner reference (`_named`); a
    mirrored copy no active registration holds is left out."""
    registry = await _registries(org, [r for r, _ in pairs])
    out = [
        _Derived(row, actor, *named)
        for row, actor in pairs
        if (
            named := _named(
                org, row.namespace, row.source_uri, row.revision, row.tags, registry, head=row
            )
        )
    ]
    if unknown := len(pairs) - len(out):
        record_links_refused({"source_unknown": unknown})
    return out


async def contribute(
    inputs: Sequence[DeriveInput], quoted: Sequence[DeriveInput | None] = ()
) -> list[Contribution]:
    """Every registered contributor over each input, in registry order, the results of
    one input merged. A wave whose inputs carry extractors runs in one worker thread
    however short, since a deployment's rule may scan even a short text slowly; any other
    runs there past `anchoring.PARSE_IN_THREAD_CHARS` of title and text
    (`anchoring.off_loop`) and inline below it. The contributors read only their input:
    what they need is read and compiled before. `quoted`, aligned with `inputs`: the
    pages a source's write quoted after an item's text (`_derive_inputs`), which only the
    contributors that read text read; their links join as leads (`_with_quoted`)."""
    made, _ = await _contribute_beside(inputs, None, quoted)
    return made


async def _contribute_beside[T](
    inputs: Sequence[DeriveInput],
    beside: Callable[[DeriveInput], T] | None,
    quoted: Sequence[DeriveInput | None] = (),
) -> tuple[list[Contribution], list[T]]:
    """`contribute`, and `beside` over each input in the same step: the same thread call
    when the inputs go off the loop. `beside` is pure, as the contributors are."""
    run = _CONTRIBUTORS
    readers = tuple(c for c in run if c.reads_text)
    pages = list(quoted) + [None] * (len(inputs) - len(quoted))

    def one(i: DeriveInput, q: DeriveInput | None) -> Contribution:
        own = _merged([c.run(i) for c in run])
        if q is not None and readers:
            own = _with_quoted(own, _merged([c.run(q) for c in readers]), i.item.org)
        return _without_self_links(own, i.owner_address)

    def every() -> tuple[list[Contribution], list[T]]:
        read = [_with_blocks(i) for i in inputs]
        made = [one(i, q) for i, q in zip(read, pages, strict=True)]
        return made, [beside(i) for i in read] if beside is not None else []

    if any(i.extractors for i in inputs):
        return await asyncio.to_thread(every)
    size = sum(len(i.title) + len(i.text) for i in inputs)
    size += sum(len(q.text) for q in pages if q is not None) if readers else 0
    return await anchoring.off_loop(size, every)


def _with_quoted(own: Contribution, quoted: Contribution, org: str) -> Contribution:
    """`own`, what the item's own text states, with the links of the pages it quotes as
    leads: no quoted page states a strong link for its item. A link the item's own text
    states keeps its own, and the quoted pages' aliases are dropped. The links capped at
    leads are counted `untrusted_links`."""
    stated = {owned_key(a, org) for a in own.links}
    leads = tuple(
        replace(a, authority=Authority.LEAD, authority_rule="", ceiling="lead")
        for a in quoted.links
        if owned_key(a, org) not in stated
    )
    if not leads:
        return own
    counts = Counter(own.counts)
    counts["untrusted_links"] += len(leads)
    return replace(own, links=own.links + leads, counts=dict(counts))


def _without_self_links(made: Contribution, owner: str) -> Contribution:
    """`made` without the links between its owner and an address its own aliases name the
    owner by, such as a pull request's text naming one of its own commits: each would
    link the item to itself, so each is counted `self_link` as the registry counts a link
    whose two ends are one address."""
    names = {a.alias_address for a in made.aliases if a.canonical_address == owner}
    if not names:
        return made
    kept = tuple(
        a
        for a in made.links
        if not (
            (a.from_address == owner and a.to_address in names)
            or (a.to_address == owner and a.from_address in names)
        )
    )
    if len(kept) == len(made.links):
        return made
    counts = Counter(made.counts)
    counts["self_link"] += len(made.links) - len(kept)
    return replace(made, links=kept, counts=dict(counts))


def _worker_profile(stored: StoredProfile | None) -> StoredProfile:
    """The profile a worker's copy derives under: its source's, once a namespace admin
    stored one, else `_WORKER_COPY_PROFILE`."""
    return stored if stored is not None and stored.version else _WORKER_COPY_PROFILE


def _with_blocks(inp: DeriveInput) -> DeriveInput:
    """`inp` with its machine blocks read under its profile's block rules, once for every
    contributor that reads them; as it is for a profile with none. They are read over
    the row's text as the derive holds it (`DeriveInput.block_text`, a write's stored
    text), each lone surrogate as `?` (one character for one, so every offset holds). A
    discussion's turn map names who wrote each block: one with no map has no block of a
    known author, so none is trusted, rather than each taken as its opener's."""
    rules = inp.profile.profile.blocks
    if not rules or inp.blocks is not None:
        return inp
    if inp.turn_map is None and discussion_kind(inp.metadata):
        author = ""
    else:
        author = str(inp.metadata.get(source_fields.AUTHOR_KEY) or "")
    text = as_valid_unicode(inp.block_text)
    ev = machine_blocks.evaluate(text, rules, inp.turn_map, author, inp.block_hidden)
    return replace(inp, blocks=ev)


def _merged(parts: Sequence[Contribution]) -> Contribution:
    counts: Counter[str] = Counter()
    for p in parts:
        counts.update(p.counts)
    return Contribution(
        links=tuple(a for p in parts for a in p.links),
        aliases=tuple(a for p in parts for a in p.aliases),
        counts=dict(counts),
        matches_dropped=sum(p.matches_dropped for p in parts),
        extractors={k: c for p in parts for k, c in p.extractors.items()},
        held=frozenset(a for p in parts for a in p.held),
        notes=tuple(n for p in parts for n in p.notes),
        facets=next((p.facets for p in parts if p.facets is not None), None),
        block_issues=tuple(b for p in parts for b in p.block_issues),
        blocks=next((p.blocks for p in parts if p.blocks is not None), None),
    )


@dataclass(frozen=True, slots=True)
class Extracting:
    """What a derive of one source's items in one namespace reads before its
    contributors run, for its extractors and facet rules: the profile's extractors as
    this build runs them (`source_profile.Loaded`: the compiled ones, those it does not
    run and the container rule), the highest number known under each container prefix
    of the items, and the facet rules' compiled patterns and map lookups."""

    loaded: source_profile.Loaded = source_profile.NOT_LOADED
    known: Mapping[str, int] = field(default_factory=dict)
    facet_compiled: Mapping[str, Any] = field(default_factory=dict)


async def _extracting(
    org: str,
    namespace: str,
    source: tuple[str, str],
    profile: StoredProfile,
    digest: str,
    owners: Sequence[str],
) -> Extracting:
    """The extractors of `source`, (registration namespace, name), whose profile's
    `extractors` class digests to `digest`, the ones with a link or mention output, and
    the highest numbers stored in `namespace` under the container prefixes of `owners`
    for their range checks; none while `link_edges` is off. An extractor whose outputs
    are all keys is the write path's (`key_outputs`): the derive runs none. The facet
    rules' patterns and lookups whatever `link_edges` says (`compiled_facets`)."""
    p = profile.profile
    compiled = await source_profile.compiled_facets(
        profile, org=org, namespace=source[0], name=source[1]
    )
    if not p.link_edges:
        return Extracting(facet_compiled=compiled)
    loaded = await source_profile.source_extractors(
        p, digest, org=org, namespace=source[0], name=source[1]
    )
    run = replace(loaded, compiled=tuple(c for c in loaded.compiled if c.asserts))
    if not (run.compiled or run.unloaded):
        return Extracting(facet_compiled=compiled)
    known = await source_profile.known_numbers(org, namespace, p, run, owners)
    return Extracting(run, known, compiled)


_NOT_EXTRACTING: Final = Extracting()


def owner_address(source_uri: str) -> str:
    """The address a derive asserts a stored item's links from: its canonical form, or
    the stored address itself where it has none, whose links `plan` counts invalid."""
    try:
        return canonical(source_uri)
    except ValueError:
        return source_uri


async def item_source(
    org: str, namespace: str, source_uri: str, tags: Sequence[str]
) -> NamedItem | None:
    """How a write that keys its chunks names a sync's item at `source_uri` with `tags` in
    `namespace` (`_named`, at revision 0). None for an item no profile's write rules
    govern: a worker's copy, whose source's profile holds none, since its put stores the
    text and chunks it sent (`source_profile.validate_worker_rules`), and its derive
    reads the profile apart (`_worker_profile`); one with neither tag; and a mirrored copy
    no active registration holds."""
    if is_copy_address(source_uri):
        return None
    sid = source_id(source_uri, tags)
    registry = await _registered(org, {sid: namespace}) if sid else {}
    return _named(org, namespace, source_uri, 0, tags, registry)


def served_text(row: DocumentRow) -> hidden_text.Served:
    """The text an agent's read serves of `row`, which a derive reads (`hidden_text.served`
    with the passages a person shows to agents): no link, mention or facet value comes
    from a passage a read leaves out. A match's span is an offset into that text; a
    facet value's is stored as one into the stored text (`DeriveInput.cuts`). A write's
    derive serves no text to a caller, so its read is not counted."""
    return hidden_text.served(row.content, row.hidden_json, row.hidden_visible)


def _derive_inputs(
    d: _Derived,
    profile: StoredProfile,
    ext: Extracting = _NOT_EXTRACTING,
    *,
    notes: int = 0,
    turn_maps: Mapping[tuple[str, str, int], TurnMap | None] | None = None,
    served: hidden_text.Served | None = None,
    kind_derive: Callable[[DeriveInput], Contribution] | None = None,
) -> tuple[DeriveInput, DeriveInput | None]:
    """What the contributors read of `d`'s row: the text a read serves of it, the passages
    that text keeps and the ranges of the stored text it leaves out. That is `served`
    when a dry run served the row already (`source_profile._as_served`, whose row holds
    `served.text`, its sections over it), else `served_text` of the stored row. Block
    rules read the row's text as it is, with its turn map (`DeriveInput.block_text`).
    Both texts have the pages a source's write quoted after the item's text blanked
    (`unfurl.ranges_of`, over the row's text); when it quotes any, the second input holds
    those pages alone, the item's own text blanked, with no tags or metadata. Blanking
    keeps every offset and newline."""
    row = d.row
    blocks = bool(profile.profile.blocks)
    stored = unfurl.ranges_of(row)
    if served is None:
        served = served_text(row)
        quoted = unfurl.served_ranges(stored, served.cuts)
    else:  # the row holds the served text already
        quoted = stored
    own = DeriveInput(
        item=d.item,
        owner_address=owner_address(row.source_uri),
        title=row.title,
        text=hidden_text.blank_ranges(served.text, quoted),
        tags=tuple(row.tags),
        metadata=json_object(row.metadata),
        profile=profile,
        writer_is_sync=d.actor == SYNC_WORKER_ACTOR,
        known_numbers=ext.known,
        extractors=ext.loaded.compiled,
        container=ext.loaded.container,
        unloaded=ext.loaded.unloaded_ids,
        notes=notes,
        facet_compiled=ext.facet_compiled,
        facet_limit=settings.knowledge_facets_per_item_max,
        hidden=tuple((p.start, p.end) for p in served.passages),
        cuts=served.cuts,
        block_text=hidden_text.blank_ranges(row.content, stored) if blocks else "",
        block_hidden=tuple(hidden_text.row_spans(row)) if blocks else (),
        turn_map=(turn_maps or {}).get((row.namespace, row.source_uri, row.revision)),
        kind_derive=kind_derive,
    )
    if not quoted:
        return own, None
    pages = hidden_text.blank_ranges(served.text, unfurl.complement(quoted, len(served.text)))
    return own, replace(own, text=pages, tags=(), metadata={})


async def read_turn_maps(
    org: str, rows: Iterable[DocumentRow]
) -> dict[tuple[str, str, int], TurnMap]:
    """The turn maps of the discussions among `rows`, by (namespace, address, revision):
    one read for them all, none when none is a discussion (only a discussion stores a
    map). Read with sequential consistency: a write's derive, or a re-strip of a copy a
    sync just wrote, runs right after the write stored the map, which a replica that has
    not seen it yet would answer without."""
    keys = [
        (r.namespace, r.source_uri, r.revision)
        for r in rows
        if discussion_kind(json_object(r.metadata))
    ]
    if not keys:
        return {}
    with sequential_reads():
        return await discussion_turns.turn_maps_many(org, keys)


async def _with_dictionary_names(
    org: str, items: Sequence[tuple[_Derived, StoredProfile]], made: list[Contribution]
) -> list[Contribution]:
    """`made` with each item's dictionary facets: the codes its dictionary rules read,
    named through their datasets in its source's registration namespace, one lookup per
    namespace for the whole wave (`facet_dictionaries.lookup_many`, which reads nothing
    for a rule whose input holds no code). A failed lookup raises as the store raised it,
    before anything is written, so the wave is tried again rather than stored without
    names it would tombstone; a dataset with no served snapshot, or whose document carries
    a removal entry, names nothing, its codes counted `dictionary_unavailable`."""
    wanted: dict[str, list[tuple[int, list[FacetRule], dict[str, set[str]]]]] = {}
    for i, ((d, p), c) in enumerate(zip(items, made, strict=True)):
        rules = [r for r in p.profile.facets if isinstance(r.rule, DictionaryFacet)]
        if rules and c.facets is not None:
            codes = dictionary_inputs(c.facets, rules)
            if any(codes.values()):
                wanted.setdefault(d.item.registry_namespace, []).append((i, rules, codes))
    out = list(made)
    for namespace, group in wanted.items():
        needs = [
            facet_dictionaries.need(r, codes[r.id]) for _, rules, codes in group for r in rules
        ]
        found = await facet_dictionaries.lookup_many(org, namespace, needs)
        for i, rules, _ in group:
            c = out[i]
            assert c.facets is not None  # grouped above only with values
            names = {r.id: found.get(facet_dictionaries.need_key(r)) for r in rules}
            res = apply_dictionaries(
                c.facets, rules, names, limit=settings.knowledge_facets_per_item_max
            )
            counts = Counter(c.counts)
            for dropped, n in (res.dropped - c.facets.dropped).items():
                counts[f"{COUNT_PREFIX}{dropped.rpartition(':')[2]}"] += n
            out[i] = replace(c, facets=res, counts=dict(counts))
    return out


async def _derive(
    org: str,
    pairs: Sequence[tuple[DocumentRow, str]],
    *,
    keyed: Mapping[tuple[str, str], str] | None = None,
) -> frozenset[tuple[str, str]]:
    """Derive the source items of `pairs` (row, actor) from the text a read serves of each
    stored row (`served_text`) under their source's profile, a namespace at a time, with
    `current` records that hold the profile's version and class digests; a worker's
    copy, at an assigned source's address, under its source's stored profile alone, with
    no kind rule (`_worker_profile`). `keyed`: the
    `keys` digest each item's stored chunks were keyed or checked under, by (namespace,
    source_uri); an item it does not name keeps its record's `keys` part. The sources
    derived, (registration namespace, name), for the caller's `_after_removal` once its
    other steps ran. A profile row that does not decode raises ProfileUnreadable, a
    kind's gate whose fleet cannot be read the gate's refusal (`source_profile.kind_gate`),
    and a failed read as the store raised it, before anything is written, so the wave's
    items read `pending`. An owner held back until every live build copies label columns
    (`_split_held`) derives nothing: what it holds is withdrawn last (`_withhold`). That
    gate's fleet unread refuses too, before anything is written."""
    pairs, held = await _split_held(pairs)
    items = await _derived_items(org, pairs)
    classes = derive_classes()
    named = frozenset(d.source for d in items)
    workers = frozenset(d.source for d in items if is_copy_address(d.row.source_uri))
    # a mirrored copy's registration id is known, so only a name-keyed one's is read
    ids = {d.source: d.source_id for d in items if d.source_id}
    # a profile is read only for a registered contributor to apply
    stored = await source_profile.for_sources(org, named, ids=ids) if classes else {}
    # with its kind's default rules and own derive: one row a source names the kind its
    # sync wrote, and each kind's gate read once, its one answer for both
    rows = {d.source: d.row for d in items}
    kind_of = {s: source_fields.origin_kind(json_object(rows[s].metadata)) for s in named}
    answered = await source_profile.kind_gates(kind_of[s] for s in named - workers)
    if None in answered.values():
        # a derive under either answer would retract what the other asserts
        raise rollout_refusal()
    gates = {kind: bool(gate) for kind, gate in answered.items()}  # each read open or shut
    rules = {
        s: source_profile.KindRules(_worker_profile(stored.get(s)))
        if s in workers
        else source_profile.kind_rules(
            stored.get(s, _DEFAULT_PROFILE), kind_of[s], links=gates[kind_of[s]]
        )
        for s in named
    }
    profiles = {s: r.applied for s, r in rules.items()}
    # each source's class digests once, however many of its items the wave derives, with
    # the `text` part whatever the gate reads, since the derive reads the text a read
    # serves; to a build that does not, the part is a class outside its digests, which it
    # neither compares nor keeps when it derives the item again
    stamp = bool(classes)
    digests = {s: with_text(class_digests(p.profile, classes), stamp) for s, p in profiles.items()}
    tally = _TALLY.get()
    for ns, derived in _by_namespace(items).items():
        # each source's extractors (compiled in a worker thread) and known numbers once
        # per namespace
        ext = {
            s: await _extracting(
                org,
                ns,
                s,
                profiles[s],
                digests[s].get(EXTRACTORS_CLASS, ""),
                [owner_address(d.row.source_uri) for d in group],
            )
            for s, group in _by_source(derived).items()
        }
        if tally is not None:
            for e in ext.values():
                tally.ran(c.spec.label for c in e.loaded.compiled)
        with_profiles = [(d, profiles[d.source]) for d in derived]
        # a discussion's map names who wrote each of its machine blocks
        maps = await read_turn_maps(org, [d.row for d, p in with_profiles if p.profile.blocks])
        if _CONTRIBUTORS:
            read = [
                _derive_inputs(
                    d, p, ext[d.source], turn_maps=maps, kind_derive=rules[d.source].derive
                )
                for d, p in with_profiles
            ]
            made = await contribute([own for own, _ in read], [pages for _, pages in read])
        else:
            made = [Contribution() for _ in derived]
        made = await _with_dictionary_names(org, with_profiles, made)
        entries = [
            Entry(
                d.item,
                _writer(d.row, d.actor),
                links=c.links,
                aliases=(_lookup(d.row), *c.aliases),
                counts=dict(c.counts),
                content_sha256=d.row.content_sha256,
                profile_version=profiles[d.source].version,
                profile_digests=digests[d.source],
                matches_dropped=c.matches_dropped,
                extractors=c.extractors,
                held=c.held,
                keys_digest=(keyed or {}).get((ns, d.row.source_uri)),
                facets=c.facets,
                block_issues=c.block_issues,
            )
            for d, c in zip(derived, made, strict=True)
        ]
        if cut := sum(1 for c in made if c.counts.get(READ_IN_PART)):
            log.info("reference extractors read %d items in part", cut)
        p = await plan(
            org,
            ns,
            entries,
            asserters=owned_classes(),
            aliases=DERIVE_ALIAS_REASONS,
            records=True,
            facets=owns_facets(),
        )
        await _write(p, records="current")
    withheld: dict[str, list[tuple[DocumentRow, str]]] = {}
    for row, actor in held:
        withheld.setdefault(row.namespace, []).append((row, actor))
    for ns, group in withheld.items():
        await _withhold(org, ns, group)
    return named


# The derivation a held-back owner counts under (`loom.labels.derivation_skipped`).
_DERIVE_WORKER: Final = "item_links"


async def held_positions(heads: Sequence[Mapping[str, Any]]) -> frozenset[int]:
    """The positions of the owner `heads`, each a head's namespace and label columns, that
    derive nothing yet: until every live build copies an owner head's label columns onto
    the links, facet values and record derived from it (`labels.derivation_fleet_state`), an
    owner that is a shadow row or carries a label set or removals derives none, since an
    older build's rewrite of one would drop them. Those held back are counted in
    `loom.labels.derivation_skipped`; the gate is read only when there is one. A fleet
    that cannot be read (the gate's None) raises the gate's refusal, since a held-back
    owner's rows are withdrawn and a build that copies label columns may have written
    them."""
    held = frozenset(i for i, head in enumerate(heads) if not derivable([head], gated=False)[0])
    if not held:
        return frozenset()
    gate = await labels.derivation_fleet_state()
    if gate is None:
        raise rollout_refusal()
    if gate:
        return frozenset()
    count_labels_derivation_skipped(_DERIVE_WORKER, len(held))
    return held


async def _split_held(
    pairs: Sequence[tuple[DocumentRow, str]],
) -> tuple[list[tuple[DocumentRow, str]], list[tuple[DocumentRow, str]]]:
    """`pairs` (row, actor) split into the owners that derive and those held back
    (`held_positions`)."""
    held = await held_positions([{"namespace": r.namespace, **_head_label(r)} for r, _ in pairs])
    return (
        [p for i, p in enumerate(pairs) if i not in held],
        [p for i, p in enumerate(pairs) if i in held],
    )


async def _withhold(org: str, namespace: str, held: Sequence[tuple[DocumentRow, str]]) -> None:
    """Tombstone the source-written links and facet values of the owners `_split_held`
    holds back, (row, actor), and mark their records `pending` (`_mark_pending`), so the
    sync's catch-up derives them once every live build copies their label columns. Its
    reads choose what is tombstoned, so they are decision reads."""
    entries = [_entry_of(org, namespace, r.source_uri, r, actor) for r, actor in held]
    with decision_reads():
        p = await plan(
            org,
            namespace,
            entries,
            asserters=SOURCE_ASSERTERS,
            aliases=frozenset(),
            records=False,
            retract=True,
            facets=True,
        )
    await _write(p, records=None)
    await _mark_pending(org, namespace, [(r.source_uri, r, r, actor, None) for r, actor in held])


async def _after_removal(org: str, sources: Iterable[tuple[str, str]]) -> None:
    """Retract the rows of each source that is no longer active: a removal that ran
    while this wave derived found none of what it wrote after its own retraction. The
    registry is read again, uncached; each retraction is cut at `WAVE_RETRACT_SHARE` of
    what is left of the claim's block (`retract_late`). A wave's last step, once its
    other documents are written and its deleted ones retracted: a cut or failed
    retraction raises, as any failed step of the wave does."""
    for namespace, name in sorted(sources):
        if await sources_store.get_source(org, namespace, name) is not None:
            continue
        if (gone := await sources_store.latest_source(org, namespace, name)) is not None:
            await retract_late(gone, share=WAVE_RETRACT_SHARE)


async def unsourced(org: str, namespace: str, rows: Sequence[DocumentRow]) -> None:
    """The alias-only route for items no source wrote: each row owns one lookup alias
    from its canonical address to its stored one, so a link to it resolves in any
    readable namespace, and loses every source-written link, derive-owned alias and
    facet value it still holds. Explicit links and moved aliases stay. An item that has
    a derivation record (a person's edit took it from the sync, or a failed wave left it
    `pending`) takes a `current` one under no source name, so a removal of the source no
    longer selects it; an item with none gets none."""
    entries = [
        Entry(
            ItemRef(org, namespace, r.source_uri, r.revision, **_head_label(r)),
            _writer(r, r.actor),
            aliases=(_lookup(r),),
            content_sha256=r.content_sha256,
        )
        for r in rows
    ]
    p = await plan(
        org,
        namespace,
        entries,
        asserters=SOURCE_ASSERTERS,
        aliases=DERIVE_ALIAS_REASONS,
        records=True,
        facets=True,
    )
    await _write(p, records="current", recorded_only=True)


async def _retract(
    org: str, namespace: str, entries: Sequence[Entry], asserters: AsserterClass
) -> None:
    """Tombstone every live row of `asserters`, every alias and every facet value
    `entries` own, a retired relation's too, then mark their records `retracted`. Its
    reads choose what is tombstoned, so they are decision reads."""
    with decision_reads():
        p = await plan(
            org,
            namespace,
            entries,
            asserters=asserters,
            aliases=ALL_ALIAS_REASONS,
            records=True,
            retract=True,
            facets=True,
        )
    await _write(p, records="retracted")


def _entry_of(org: str, namespace: str, uri: str, row: DocumentRow | None, actor: str) -> Entry:
    """The owner at `uri` as its last stored row names it, so its record and tombstones
    go with the row's user; with no row, the bare owner, which keeps its record's label
    columns (`_headed`)."""
    if row is None:
        bare = ItemRef(org, namespace, uri, 0)
        return Entry(bare, Writer(actor=actor, source_class=""), headless=True)
    return Entry(
        ItemRef(org, namespace, uri, row.revision, _source_key(row), **_head_label(row)),
        _writer(row, actor),
        content_sha256=row.content_sha256,
    )


def _source_key(row: DocumentRow) -> str:
    """The source key a row's items carry: a mirrored copy's source id, else its source
    name ('' for neither)."""
    return source_id(row.source_uri, row.tags) or _source_tag(row.tags)


class _Scoped(Protocol):
    @property
    def namespace(self) -> str: ...


def _by_namespace[T: _Scoped](items: Iterable[T]) -> dict[str, list[T]]:
    """`items` by namespace, each in the order given."""
    out: dict[str, list[T]] = {}
    for i in items:
        out.setdefault(i.namespace, []).append(i)
    return out


def _by_source(items: Iterable[_Derived]) -> dict[tuple[str, str], list[_Derived]]:
    """`items` by source, (registration namespace, name), each in the order given."""
    out: dict[tuple[str, str], list[_Derived]] = {}
    for d in items:
        out.setdefault(d.source, []).append(d)
    return out


def _is_closing_owner(uri: str) -> bool:
    """Whether a document at `uri` sits where the code plane owns a change's closing links
    and derivation record (`pr_links.OWNER_PREFIX`): one an exempt route or an earlier
    build stored, since every route but those and a removal refuses the address
    (`document_review.refuse_reserved_address`)."""
    return uri.startswith(pr_links.OWNER_PREFIX)


class _Gone(NamedTuple):
    """A document a wave finds deleted: where it was, the row before it (None: no row) and
    who deleted it."""

    namespace: str
    source_uri: str
    prior: DocumentRow | None
    actor: str


async def _at_closing_owner(
    org: str, namespace: str, stored: Sequence[DocumentRow], gone: Sequence[_Gone]
) -> None:
    """The documents of `namespace` stored or deleted at a closing owner
    (`_is_closing_owner`): a stored one is given its lookup alias and loses its own
    source-written links and facet values as `unsourced` does, a deleted one loses every
    row it owns as `_retract` does, and neither touches the code plane's links
    (`Entry.held`) nor the derivation record at the address, which stays the change's."""
    held = frozenset({pr_links.ASSERTER_CLASS})
    written = [
        Entry(
            ItemRef(org, namespace, r.source_uri, r.revision, **_head_label(r)),
            _writer(r, r.actor),
            aliases=(_lookup(r),),
            held=held,
        )
        for r in stored
    ]
    removed = [
        replace(_entry_of(org, namespace, g.source_uri, g.prior, g.actor), held=held) for g in gone
    ]
    for entries, asserters, aliases, retract in (
        (written, SOURCE_ASSERTERS, DERIVE_ALIAS_REASONS, False),
        (removed, EVERY_ASSERTER, ALL_ALIAS_REASONS, True),
    ):
        if not entries:
            continue
        # its reads choose what is tombstoned
        with decision_reads():
            p = await plan(
                org,
                namespace,
                entries,
                asserters=asserters,
                aliases=aliases,
                records=False,
                retract=retract,
                facets=True,
            )
        await _write(p, records=None)


async def _apply(
    org: str,
    stored: Sequence[tuple[DocumentRow, str]],
    gone: Sequence[_Gone],
    keyed: Mapping[tuple[str, str], str],
) -> None:
    """The links of a wave's documents, (row, actor) for each stored one: those a source
    wrote derived (`keyed`: their `keys` digests by (namespace, address)), the others
    given their lookup alias (`unsourced`), the deleted ones retracted, and those at a
    closing owner, stored or deleted, kept apart from the code plane's rows there
    (`_at_closing_owner`); last, what a source removed while they derived wrote is
    retracted (`_after_removal`). Every route that derives a document's links goes
    through it."""
    others = [(r, a) for r, a in stored if not _is_closing_owner(r.source_uri)]
    derived = await _derive(org, [(r, a) for r, a in others if written_by_source(r)], keyed=keyed)
    for ns, rows in _by_namespace(r for r, _ in others if not written_by_source(r)).items():
        await unsourced(org, ns, rows)
    for ns, group in _by_namespace(g for g in gone if not _is_closing_owner(g.source_uri)).items():
        entries = [_entry_of(org, ns, g.source_uri, g.prior, g.actor) for g in group]
        await _retract(org, ns, entries, EVERY_ASSERTER)
    stored_at_closing = _by_namespace(r for r, _ in stored if _is_closing_owner(r.source_uri))
    gone_at_closing = _by_namespace(g for g in gone if _is_closing_owner(g.source_uri))
    for ns in sorted(stored_at_closing.keys() | gone_at_closing.keys()):
        await _at_closing_owner(org, ns, stored_at_closing.get(ns, []), gone_at_closing.get(ns, []))
    await _after_removal(org, derived)


async def _wave(org: str, ctxs: Sequence[WriteContext]) -> None:
    await _apply(
        org,
        [(c.row, c.actor) for c in ctxs if c.row is not None],
        [_Gone(c.namespace, c.source_uri, c.prior, c.actor) for c in ctxs if c.row is None],
        {
            (c.namespace, c.source_uri): c.keys_digest
            for c in ctxs
            if c.row is not None and c.keys_digest is not None and written_by_source(c.row)
        },
    )


async def on_wave(ctxs: Sequence[WriteContext]) -> None:
    """Derive the wave's stored source documents, give its other stored documents their
    lookup alias, retract its deleted documents, and last retract what a source removed
    while it derived wrote (`_apply`). While the gate reads closed only the deletions
    run, and only when a row may exist (`may_hold_rows`). Never raises: the documents are
    stored, and links come from stored rows a later derive reads again. A failed wave
    marks its documents' records `pending` (`_mark_pending`)."""
    if ctxs and not await links_open():
        gone = [c for c in ctxs if c.row is None]
        ctxs = gone if gone and await may_hold_rows() else []
    if not ctxs:
        return
    org = ctxs[0].org
    with query_step_tag("knowledge.links.derive"):
        try:
            await _wave(org, ctxs)
        except Exception as e:  # noqa: BLE001 — a stored document must not fail on its links; its record reads pending
            record_links_deferred(len(ctxs))
            log.warning(
                "links of %d documents in %s deferred: %s", len(ctxs), org, type(e).__name__
            )
            for ns, group in _by_namespace(ctxs).items():
                failed = [(c.source_uri, c.row, c.prior, c.actor, c.keys_digest) for c in group]
                await _mark_pending(org, ns, failed)


# A document of a failed wave: its address, its stored row (None once deleted), the row
# before it, who wrote it, and the `keys` digest its chunks were keyed or checked under
# (None: the wave stored no new chunks and checked none).
type _Failed = tuple[str, DocumentRow | None, DocumentRow | None, str, str | None]


async def _mark_pending(
    org: str, namespace: str, failed: Sequence[_Failed], *, failed_alone: bool = False
) -> None:
    """A `pending` record for every document of a failed wave, so a sync's catch-up, a sync
    that marks copies behind or a repair finds it: named by its stored row or, deleted, the
    row before it (with neither, under its record's label columns, `_headed`), and a stored
    row no source wrote under source name ''. With `failed_alone` it counts `FAILED_ALONE`,
    so the catch-up leaves it for FAILED_RETRY_S. It holds the `keys` digest the document's
    chunks were keyed or checked under, which the derive that repairs it keeps
    (`_recorded`), or with none, as for a write that stored no new chunks or a catch-up, the
    replaced record's `keys` part, which still names the profile its chunks were keyed
    under. Best effort: its own failure is logged. None at a closing owner
    (`_is_closing_owner`), whose record is the change's, so no repair reads a document there
    again: a write there that failed leaves the document without its lookup alias until an
    exempt route writes it again (the org's alias walk, a backfill that runs once, reaches
    it only while unfinished), and a deletion there that failed leaves the rows the document
    owned, at an address a reader finds no document at, until a privacy purge of it or the
    namespace's erasure."""
    failed = [f for f in failed if not _is_closing_owner(f[0])]
    if not failed:
        return
    try:
        counts = WriteCounts(reasons={FAILED_ALONE: 1} if failed_alone else {})
        now_ns = time.time_ns()
        stored = await store.derivation_records(org, namespace, [uri for uri, *_ in failed])
        rows = []
        for uri, row, prior, actor, keys in failed:
            r = stored.get(uri)
            e = _headed(_entry_of(org, namespace, uri, row or prior, actor), r)
            if row is not None and not written_by_source(row):
                e = replace(e, item=replace(e.item, source_name=""))
            if keys is None and r is not None:
                keys = digest_parts(r.profile_digest).get(KEYS_CLASS)
            at = passing(now_ns, r.version) if r else now_ns
            digests = {KEYS_CLASS: keys} if keys else {}
            rows.append(_record_row(e, counts, "pending", at, digests))
        await store.insert_derivations(rows)
    except Exception as e:  # noqa: BLE001 — the mark is best effort; the documents are stored and the next derive of each reads its text
        log.warning("links of documents in %s not marked pending: %s", org, type(e).__name__)


async def defer_links(
    org: str,
    namespace: str,
    rows: Sequence[DocumentRow],
    *,
    charged: AbstractSet[str] = frozenset(),
) -> None:
    """Count deferred, and mark `pending` (`_mark_pending`), the stored copies `rows` of
    `namespace` a pass neither wrote nor derived, as a re-strip a later try may pass
    leaves them, so the sync's catch-up of every source kind finds each at a later turn,
    whatever its listing marks. A copy whose address `charged` holds failed on its own:
    its record counts `FAILED_ALONE`, so the catch-up leaves it for FAILED_RETRY_S."""
    record_links_deferred(len(rows))
    for alone in (False, True):
        if part := [r for r in rows if (r.source_uri in charged) is alone]:
            await _mark_pending(
                org,
                namespace,
                [(r.source_uri, r, r, SYNC_WORKER_ACTOR, None) for r in part],
                failed_alone=alone,
            )


# ---- a source's removal, the sync's catch-up and a move ----


async def home_of(src: KnowledgeSource) -> str:
    """Where the source's copies live: `home(src)`, or for a mirrored source whose row
    names no mirror its namespace's live mirror ('': none, so it holds no copy).
    ValueError, as `home` raises, for an access this build does not know."""
    if has_home(src) or src.access != MIRRORED_ACCESS:
        return home(src)[0]
    # Imported here: the mirrors module imports the sources handlers, which import this.
    from server.knowledge.app.mirrors import live_mirror

    return await live_mirror(src.org, src.namespace)


async def _records_of(src: KnowledgeSource) -> tuple[str, str] | None:
    """Where the derivation records of the source's copies live and the source key they
    carry; None when no row may exist (`may_hold_rows`) or the source holds no copy."""
    if not await may_hold_rows():
        return None
    namespace = await home_of(src)
    if not namespace:
        return None
    return namespace, record_key(src)


def record_key(src: KnowledgeSource) -> str:
    """The source key its copies' derivation records carry: a mirrored source's id, else
    its name."""
    return src.source_id if src.access == MIRRORED_ACCESS else src.name


def removal_asserters(src: KnowledgeSource) -> tuple[str, ...]:
    """What removing `src` retracts of its items' rows: its rules' classes and its own
    board listings' rows, `board:<name>/`, which a source name, holding no `/`, keeps
    apart from every other source's; never a declarer's."""
    return (*SOURCE_ASSERTERS, board_asserter(f"{src.name}/"))


async def retract_source(src: KnowledgeSource) -> int:
    """Tombstone every live link of `removal_asserters`, every alias and every facet value
    the source's items own, a page of items at a time, between marking their records
    `pending` and `retracted` (`store.retract_source_rows`, its first page sized for
    items at the per-item cap's upper bound, since lowering the cap keeps the links an
    unchanged item holds), so a retry after a failure starts at the page it cut and a
    second call writes nothing. 0 when no row may exist (`may_hold_rows`). The rows
    written; raises on a store error."""
    if (records := await _records_of(src)) is None:
        return 0
    with query_step_tag("knowledge.links.retract_source"):
        written = await store.retract_source_rows(
            src.org,
            *records,
            removal_asserters(src),
            actor=writer_actor(),
            now_ns=time.time_ns(),
            links_per_item=links_per_item_cap(),
        )
    if written:
        log.info("links of a removed source in %s retracted: %d rows", src.org, written)
    return written


async def mark_source_pending(src: KnowledgeSource) -> int:
    """Mark `pending` every `current` record of the source's items, once a removal is
    refused after `retract_source` ran: a wave that wrote one while the retraction ran
    may hold it over tombstoned rows, and a pending record reads behind, so the next
    sync turn the server runs for the source derives the item again; a source assigned
    to a worker subject runs none, and its items wait for their next write. 0 when no
    row may exist. The rows written; raises on a store error."""
    if (records := await _records_of(src)) is None:
        return 0
    with query_step_tag("knowledge.links.retract_source"):
        return await store.mark_source_pending(
            src.org, *records, actor=writer_actor(), now_ns=time.time_ns()
        )


async def holds_items(src: KnowledgeSource) -> bool:
    """Whether an item whose derivation record the source wrote still reads `pending` or
    `current`, so `retract_source` has rows to write: one read of the namespace the
    source's copies live in. False when no row may exist or the source holds no copy."""
    if (records := await _records_of(src)) is None:
        return False
    with query_step_tag("knowledge.links.retract_source"):
        return await store.holds_items(src.org, *records)


async def retract_late(src: KnowledgeSource, *, share: float) -> int:
    """`retract_source` for a source retired while a wave may still write, inside a claim:
    cut at `share` of what is left of the claim's block (`rmt_carry.lease_end`), since its
    record read covers the whole namespace. A cut pass raises TimeoutError, which its
    caller handles as any store error, so the claim's block, and every step after the
    pass, outlives it; a statement it cut runs on to its claim's statement bound.
    Unbounded outside a claim."""
    end = rmt_carry.lease_end()
    if end is None:
        return await retract_source(src)
    async with asyncio.timeout((end - time.monotonic()) * share):
        return await retract_source(src)


async def behind(src: KnowledgeSource, copies: list[dict[str, str]]) -> None:
    """Mark `links_behind` "1" on each stored copy whose derivation record is missing or at
    another revision, or, unless it is set aside after a derive that failed alone
    (`_set_aside`), not `current` or not at the source profile's digest of a class this
    build derives, or, once every replica derives from the text a read serves
    (`served_open`), without the `text` part, so the sync derives it again from its stored
    row: a profile change reaches every stored item at the next passes, with no fetch. No
    mark before the gate, while the source kind's gate cannot be read
    (`source_profile.kind_gate`), as no derive runs then, or when the records or the
    profile cannot be read (logged)."""
    if not copies or not await links_open():
        return
    if (links := await source_profile.kind_gate(src.kind)) is None:
        return
    try:
        namespace = await home_of(src)
        records = await store.derivation_records(
            src.org, namespace, [c["source_uri"] for c in copies]
        )
        classes = derive_classes()
        # the profile a derive applies, as `_derive` reads it, with the kind's defaults,
        # and the `text` part as `_derive` stamps it
        stored = await source_profile.read(src)
        applied = source_profile.applied_profile(stored, src.kind, links=links).profile
        wanted: dict[str, str] = {}
        if classes:
            wanted = with_text(class_digests(applied, classes), await served_open())
    except Exception as e:  # noqa: BLE001 — unread records mark nothing; the next pass reads them again
        log.warning(
            "derivation records or profile of a source in %s unread: %s", src.org, type(e).__name__
        )
        return
    since = _failed_since()
    for c in copies:
        r = records.get(c["source_uri"])
        if (
            r is None
            or str(r.revision) != c.get("revision")
            or (
                not _set_aside(r, since)
                and (r.state != "current" or not digest_current(r.profile_digest, wanted))
            )
        ):
            c["links_behind"] = "1"


def _failed_since() -> int:
    """The version from which a record whose derive failed alone is left: FAILED_RETRY_S
    ago."""
    return time.time_ns() - FAILED_RETRY_S * 1_000_000_000


def _set_aside(r: DerivationRecord, since: int) -> bool:
    """Whether the catch-up leaves `r`'s item for now: its record reads `pending` after a
    derive that failed alone (`FAILED_ALONE`) at a version from `since` on, as
    `store.pending_items` leaves it out."""
    return r.state == "pending" and r.failed_alone and r.version >= since


class CaughtUp(NamedTuple):
    """What `catch_up` did: the copies it derived, a re-strip's writes among them; the
    items it did not reach, the pending ones it read after the copies asked among them:
    those of a wave whose claims were busy, past the turn's waves, cut off once
    `exhausted()`, the halves of a split wave no wave was left for, and of the waves after
    the one whose failure stopped the turn, and every copy asked when it ran no wave (the
    gate closed, or no home); and each wave whose failure ended it, its items with its
    failure, in the order they ran, so the one that stopped the turn is last: a copy that
    failed alone, or the wave a failure a retry may pass stopped. A copy a re-strip wrote
    is neither left nor failed: its write derived it; nor is one whose re-strip a later
    try may pass, which the re-strip marks `pending` and `Restrips.later` names to the
    caller."""

    derived: int
    left: list[str]
    failed: list[tuple[list[str], Exception]]


@dataclass
class _Turn:
    """A turn's catch-up waves (`catch_up`): at most `left` of them, each after the
    re-strip of its copies under `stored` (`boilerplate.restrip`, into `tried`), and what
    they derived, did not reach and failed."""

    src: KnowledgeSource
    exhausted: Callable[[], bool]
    keys_checked: Mapping[str, tuple[int, str]] | None
    left: int  # the waves the turn may still run
    unreached: list[str]
    tried: Restrips
    refetch: list[str] | None
    failed: list[tuple[list[str], Exception]] = field(default_factory=list)
    derived: int = 0  # the copies the waves derived
    done: int = 0  # the copies of the waves that ended
    stopped: int = 0  # the copies of the wave whose failure stopped the turn

    async def waves(self, namespace: str, stored: StoredProfile, items: list[str]) -> None:
        """`items` in waves of WAVE_MAX, in address order, a failed wave's halves run
        before the next wave, the first half first. Each wave's copies a re-strip under
        `stored` wrote are derived by that write, and those whose re-strip a later try may
        pass wait, marked `pending`, so the wave derives, leaves and fails only the others
        (`Restrips.to_derive`)."""
        # Imported here: the write path imports this module.
        from server.knowledge.app import boilerplate

        org, tried = self.src.org, self.tried
        strips = strip_entries(stored.profile)
        unsplit = map(list, batched(items, WAVE_MAX))
        split: list[list[str]] = []  # the halves of a failed wave, the next one last
        while self.left > 0 and not self.exhausted():
            wave = split.pop() if split else next(unsplit, None)
            if wave is None:
                break
            self.left -= 1
            try:
                await boilerplate.restrip(self.src, stored, namespace, wave, tried)
                rest = tried.to_derive(wave)
                n = (
                    await catch_up_wave(
                        org,
                        namespace,
                        rest,
                        keys_checked=self.keys_checked,
                        refetch=self.refetch,
                        strips=strips,
                    )
                    if rest
                    else 0
                )
            except ClaimNested:
                raise
            except Exception as e:  # re-raised if a retry may pass; else the wave is split
                rest = tried.to_derive(wave)
                if retry_may_pass(e):
                    if rest:
                        self.failed.append((rest, e))
                    self.stopped = len(wave)
                    raise
                if len(rest) > 1:
                    # halves of the whole wave, so `done` keeps counting its places in order
                    half = len(wave) // 2
                    split += (wave[half:], wave[:half])
                    continue
                if rest:
                    self.failed.append((rest, e))
                    record_links_deferred(1)
                    log.warning("links of a copy in %s deferred: %s", org, type(e).__name__)
            else:
                if n is None:
                    self.unreached.extend(rest)
                self.derived += n or 0
            self.done += len(wave)
        halves = tried.to_derive(chain.from_iterable(reversed(split)))
        if halves:
            record_links_deferred(len(halves))  # no wave was left for them; they read pending
        self.done += sum(map(len, split))
        self.unreached.extend(chain(halves, *unsplit))


async def catch_up(
    src: KnowledgeSource,
    uris: Sequence[str],
    exhausted: Callable[[], bool],
    *,
    keys_checked: Mapping[str, tuple[int, str]] | None = None,
    pending: bool = True,
    refetch: list[str] | None = None,
    restrips: Restrips | None = None,
    profile: StoredProfile | None = None,
) -> CaughtUp:
    """Derive the stored copies `uris` again from their stored rows, then, with
    `pending`, in the waves they leave, the items whose record the source wrote that still
    read `pending` (`_pending_after`), in at most CATCH_UP_WAVES waves of WAVE_MAX
    (`catch_up_wave`). What the turn's waves or `exhausted()` leave waits for a later
    turn. Re-raises `ClaimNested`: a programming error. `keys_checked`: by copy, the
    revision whose stored chunk keys a check compared and the `keys` digest they match; a
    head still at that revision is stamped with it, and one a write moved since keeps
    what that write's derive stamped.

    Before each wave, a copy the sync stored under other strip rules than the profile's
    is stripped again from its stored text and written, which derives it
    (`boilerplate.restrip`, under `profile`, else the profile read once a call): it is
    neither derived again nor left nor failed nor counted deferred. `restrips` holds what
    the turn's re-strips did, an earlier one's included, whose copies are not tried
    again: a copy kept at its stored text, whose stripped text the write refused (a
    required regression suite holds it, the write path refused it) or a program's own
    error failed, is derived from that text with the rest; one whose write a later try
    may pass (`Restrips.later`) is neither derived nor left nor failed: the re-strip
    counts it deferred and marks its record `pending` for a later turn. A failure of the
    store in a re-strip fails its wave as one of the derive does. `refetch` gets the live
    copies of the waves derived that only a fetch makes whole (`catch_up_wave`).

    A wave that fails marks its copies `pending`. On a failure no retry would pass
    (`retry_may_pass`) it is split in halves, each a wave of its own run before the next
    wave, the first half first, until the copy that fails is alone: seven splits of a
    whole wave, up to 14 waves after it. Its record counts `FAILED_ALONE`, and later
    turns leave it for FAILED_RETRY_S, so they reach the items past it. Any other failure
    stops the turn's waves. The copies of a failed wave no later wave derived are counted
    deferred.

    The answer counts the copies derived, a re-strip's writes among them, and names the
    items not reached and each wave whose failure ended it (`CaughtUp`). Before every
    live replica runs the link writers, or when the source's copies have no home, it runs
    no wave and names every copy asked as not reached."""
    asked = list(dict.fromkeys(uris))
    if not await links_open():
        return CaughtUp(0, asked, [])
    # Imported here: the write path imports this module.
    from server.knowledge.app import boilerplate

    todo = asked[: WAVE_MAX * CATCH_UP_WAVES]
    tried = restrips if restrips is not None else boilerplate.Restrips()
    wrote = len(tried.written)  # an earlier re-strip's: derived by their writes, not here
    turn = _Turn(src, exhausted, keys_checked, CATCH_UP_WAVES, asked[len(todo) :], tried, refetch)
    with query_step_tag("knowledge.links.catch_up"):
        try:
            if not (namespace := await home_of(src)):
                return CaughtUp(0, asked, [])
            stored = profile if profile is not None else await source_profile.read(src)
            await turn.waves(namespace, stored, todo)
            more = (
                await _pending_after(src, namespace, todo, turn.left * WAVE_MAX, exhausted)
                if pending
                else []
            )
            todo += more
            await turn.waves(namespace, stored, more)
        except ClaimNested:
            raise
        except Exception as e:  # noqa: BLE001 — a copy's links must not fail its sync; every later turn takes them up again
            # The waves run in address order over `todo`, a split wave's halves first half
            # first: the one that failed starts at `done`.
            record_links_deferred(len(tried.to_derive(todo[turn.done :])))
            turn.unreached.extend(tried.to_derive(todo[turn.done + turn.stopped :]))
            log.warning("links of copies in %s deferred: %s", src.org, type(e).__name__)
    return CaughtUp(turn.derived + len(tried.written) - wrote, turn.unreached, turn.failed)


async def pending_of(
    src: KnowledgeSource,
    namespace: str,
    *,
    limit: int,
    after: str = "",
    failed_since: int | None = None,
) -> list[str]:
    """The first `limit` items past `after`, in address order, whose record the source
    wrote that read `pending` in `namespace`, where its copies live, but, with
    `failed_since`, not one whose derive failed alone at a version from it on
    (`store.pending_items`)."""
    return await store.pending_items(
        src.org, namespace, record_key(src), limit=limit, after=after, failed_since=failed_since
    )


async def unstamped_since(
    src: KnowledgeSource, namespace: str, after: tuple[int, str], *, limit: int
) -> list[tuple[str, int]]:
    """`(address, version)` of up to `limit` record versions the source wrote in
    `namespace`, where its copies live, past `after`, a `(version, address)` position, by
    position, that read `current` without the `text` part (`store.unstamped_since`): ones
    a build that derives from the stored text wrote. A version a later one replaced may
    be among them."""
    part = f"{TEXT_CLASS}={SERVED_TEXT}"
    return await store.unstamped_since(
        src.org, namespace, record_key(src), part, after, limit=limit
    )


async def _pending_after(
    src: KnowledgeSource,
    namespace: str,
    listed: list[str],
    room: int,
    exhausted: Callable[[], bool],
) -> list[str]:
    """The items whose record the source wrote that read `pending`, in address order,
    besides the copies `listed`, `room` of them at most (`pending_of`), but not one whose
    derive failed alone within FAILED_RETRY_S; none once `exhausted()`. Its own failure
    is logged and gives none, so the copies `listed` stay derived, and the next turn
    reads them again."""
    if room <= 0 or exhausted():
        return []
    try:
        pending = await pending_of(
            src, namespace, limit=room + len(listed), failed_since=_failed_since()
        )
    except Exception as e:  # noqa: BLE001 — the copies listed are derived without it; the next turn reads it again
        log.warning("pending links of %s not read: %s", src.org, type(e).__name__)
        return []
    seen = set(listed)
    return [u for u in pending if u not in seen][:room]


async def catch_up_wave(
    org: str,
    namespace: str,
    uris: list[str],
    *,
    keys_checked: Mapping[str, tuple[int, str]] | None = None,
    refetch: list[str] | None = None,
    strips: AbstractSet[str] = frozenset(),
) -> int | None:
    """One wave of `catch_up`, over stored items of any writer: under their claims, the
    heads read again, the live ones a source wrote derived, the other live ones given
    their lookup alias (`unsourced`), the deleted or absent ones retracted, and those at a
    closing owner kept apart from the code plane's rows (`_apply`). The live
    items; None, with nothing done, while another writer holds a claim of the wave. A
    wave that fails marks its copies `pending`, a copy alone on a failure no retry would
    pass `FAILED_ALONE`. `refetch` gets, once the wave is derived, each live copy that a
    strip rule not among the profile's strip entries `strips` left without text, which
    only a fetch makes whole (`needs_refetch`)."""
    keys_checked = keys_checked or {}
    async with claim_sources(org, namespace, uris, wait_s=0) as held:
        if not held:
            return None
        # not served: the heads' text derives their links and aliases as a write's does;
        # only a count leaves
        heads = await documents_store.get_many_by_uris(
            org, namespace, uris, include_superseded=True, own_write=True
        )
        live = {r.source_uri: r for r in heads if r.superseded_at is None}
        prior = {r.source_uri: r for r in heads}
        # read under the claims: a head a write moved since the check is that write's
        keyed = {
            (namespace, u): checked[1]
            for u, r in live.items()
            if (checked := keys_checked.get(u)) is not None and checked[0] == r.revision
        }
        try:
            await _apply(
                org,
                [(r, r.actor) for r in live.values()],
                [
                    _Gone(namespace, u, prior.get(u), SYNC_WORKER_ACTOR)
                    for u in uris
                    if u not in live
                ],
                keyed,
            )
        except Exception as e:  # as a failed document wave's, every copy's record reads pending
            failed = [
                (u, live.get(u), prior.get(u), SYNC_WORKER_ACTOR, keyed.get((namespace, u)))
                for u in uris
            ]
            alone = len(uris) == 1 and not retry_may_pass(e)
            await _mark_pending(org, namespace, failed, failed_alone=alone)
            raise
    if refetch is not None:
        refetch += [
            u
            for u, r in live.items()
            if needs_refetch(stripped_by(json_object(r.metadata)), strips)
        ]
    return len(live)


async def carry_on_move(doc: DocumentRow, dst: DocumentRow, *, actor: str) -> None:
    """`doc`'s live links and aliases, written again as `dst`'s where it moved, at new
    versions with the same `asserted_at`: an explicit declarer's links survive a move.
    The tombstone of `doc` then retracts the old rows, so this runs whenever that
    retraction does (`may_hold_rows`): it copies only rows that exist. Never raises: the
    move is made, and a failure is logged."""
    if not await may_hold_rows():
        return
    try:
        with query_step_tag("knowledge.links.move"):
            await _carried(doc, dst, actor)
    except Exception as e:  # noqa: BLE001 — a made move must not fail on the links it carries
        log.warning("links of a moved document in %s not carried: %s", doc.org, type(e).__name__)


async def _carried(doc: DocumentRow, dst: DocumentRow, actor: str) -> None:
    uri, there_uri = doc.source_uri, dst.source_uri
    with sequential_reads():
        owned = (await store.live_owned(doc.org, doc.namespace, [uri])).get(uri, {})
        aliased = (await store.live_aliases(doc.org, doc.namespace, [uri])).get(uri, {})
        links = {k: r for k, r in owned.items() if not r.removed}
        aliases = {k: r for k, r in aliased.items() if not r.removed}
        # where it went: read only to pass the versions of the keys it carries
        there = (
            (await store.live_owned(dst.org, dst.namespace, [there_uri])).get(there_uri, {})
            if links
            else {}
        )
        their = (
            (await store.live_aliases(dst.org, dst.namespace, [there_uri])).get(there_uri, {})
            if aliases
            else {}
        )
    now_ns = time.time_ns()

    def moved(row: LiveRow | LiveAlias, past: LiveRow | LiveAlias | None) -> dict[str, Any]:
        version = passing(now_ns, max(row.version, past.version if past is not None else 0))
        out = row._replace(actor=actor, version=version)
        return store.owned_row(dst.org, dst.namespace, there_uri, out)

    # A carried link is `dst`'s: it takes the label columns of `dst`'s head.
    label = label_scope.carried(dst, label_scope.DEPENDENT_COLUMNS)
    link_rows = [{**moved(r, there.get(k)), **label} for k, r in links.items()]
    alias_rows = [moved(r, their.get(k)) for k, r in aliases.items()]
    for rows, insert in ((link_rows, store.insert_links), (alias_rows, store.insert_aliases)):
        for statement in statements(
            [(rows, [])], rows_max=STATEMENT_ROWS_MAX, bytes_max=STATEMENT_BYTES_MAX
        ):
            await insert(statement)


async def record_move(src: KnowledgeSource, old_uri: str, new_uri: str) -> None:
    """The item a sync found at `new_uri`, which its upstream moved from `old_uri`, owns
    `moved` aliases to its address from the old one and from every address the old
    item's own `moved` aliases name, beside the ones it already holds, so a link to any
    earlier address resolves to it and reports the move. The aliases carry the identity
    of the old item's stored row, which the sync writes the new one with, so they go
    with its user. A new owner with no live derivation record takes a `pending` one under
    the source's key first, with that row's label columns: until the item is written, the
    source's catch-up and its removal find the aliases by it and retract them. Nothing
    before the gate, or with no row stored at `old_uri`. Raises on a store error: a move
    is in no text a later derive could read, and the sync meets it again."""
    if not await links_open():
        return
    try:
        target, (old, _) = canonical(new_uri), stored_address(old_uri)
    except ValueError:
        return  # no address to resolve: no alias
    namespace = await home_of(src)
    if not namespace:
        return
    org = src.org
    with query_step_tag("knowledge.links.move"):
        with sequential_reads():
            heads = await documents_store.head_columns(
                org, namespace, [old_uri], _MOVED_HEAD, deleted=True
            )
            live = await store.live_aliases(org, namespace, [old_uri, new_uri])
            record = (await store.derivation_records(org, namespace, [new_uri])).get(new_uri)
        if (head := heads.get(old_uri)) is None:
            return  # nothing stored there: no item whose identity the aliases carry
        earlier = [
            a.alias_address
            for uri in (new_uri, old_uri)
            for a in live.get(uri, {}).values()
            if not a.removed and a.reason == AliasReason.MOVED
        ]
        aliases = [
            AliasAssertion(address, target, AliasReason.MOVED)
            for address in dict.fromkeys((old, *earlier))
            if canonical(address) != target  # a move back names no alias to itself
        ]
        writer = Writer(
            actor=SYNC_WORKER_ACTOR,
            source_class=str(head["source_class"]),
            agent=str(head["agent"]),
            user_id=str(head["user_id"]),
            session_id=str(head["session_id"]),
        )
        item = ItemRef(
            org, namespace, new_uri, 0, record_key(src), src.namespace, **_head_label(head)
        )
        p = await plan(
            org,
            namespace,
            [Entry(item, writer, aliases=tuple(aliases))],
            asserters=(),
            aliases=frozenset({AliasReason.MOVED.value}),
            records=False,
        )
        (o,) = p.owners
        if o.writes and (record is None or record.state == "retracted"):
            at = passing(p.now_ns, record.version) if record else p.now_ns
            await store.insert_derivations(
                [_record_row(o.entry, WriteCounts(), "pending", at, _recorded(o))]
            )
        await _write(p, records=None)


async def preview_plan[T](
    registry_namespace: str,
    rows: Sequence[DocumentRow],
    profile: StoredProfile,
    ext: Extracting = _NOT_EXTRACTING,
    *,
    kind_derive: Callable[[DeriveInput], Contribution] | None = None,
    notes: int = 0,
    beside: Callable[[DeriveInput], T] | None = None,
    served: Mapping[str, hidden_text.Served] | None = None,
) -> tuple[Plan, list[T]]:
    """What a derive of `rows`, stored copies of one source in one namespace, under
    `profile` would do to their links: the registered contributors over the input a
    derive reads of each row (`_derive_inputs`), the extractors of `ext`, read by the
    caller, keeping the first `notes` matches of each, and the source kind's own derive
    (`kind_derive`), then `plan` alone, one owner a row in their order, nothing written
    and no record read. With it, `beside` over each row's input in the contributors'
    step, its results in the rows' order. `served`, by address, holds what a dry run
    served of a row from a stored text it cut ranges out of (`source_profile._as_served`):
    the row is read as a derive reads its stored row, and a discussion's turn map, whose
    offsets are into the stored text, is carried across those cuts onto the row's text
    (`machine_blocks.remap_turns`), so each block is its own turn's. A row it does not
    name is served here, as a derive serves it."""
    derived = [
        _Derived(
            r,
            r.actor,
            ItemRef(
                r.org,
                r.namespace,
                r.source_uri,
                r.revision,
                _source_key(r),
                registry_namespace,
                **_head_label(r),
            ),
            (registry_namespace, ""),
        )
        for r in rows
    ]
    org, namespace = rows[0].org, rows[0].namespace
    served = served or {}
    cut = {uri: [(a, b, "") for a, b in s.cuts] for uri, s in served.items()}
    stored_maps = await read_turn_maps(org, rows) if profile.profile.blocks else {}
    maps = {k: machine_blocks.remap_turns(tm, cut.get(k[1], [])) for k, tm in stored_maps.items()}
    read = [
        _derive_inputs(
            d,
            profile,
            ext,
            notes=notes,
            turn_maps=maps,
            served=served.get(d.row.source_uri),
            kind_derive=kind_derive,
        )
        for d in derived
    ]
    made, extra = await _contribute_beside(
        [own for own, _ in read], beside, [pages for _, pages in read]
    )
    made = await _with_dictionary_names(org, [(d, profile) for d in derived], made)
    entries = [
        Entry(
            d.item,
            _writer(d.row, d.actor),
            links=c.links,
            counts=dict(c.counts),
            matches_dropped=c.matches_dropped,
            extractors=c.extractors,
            held=c.held,
            notes=c.notes,
            facets=c.facets,
            block_issues=c.block_issues,
            blocks=c.blocks,
        )
        for d, c in zip(derived, made, strict=True)
    ]
    p = await plan(
        org,
        namespace,
        entries,
        asserters=owned_classes(),
        aliases=frozenset(),
        records=False,
        facets=owns_facets(),
    )
    return p, extra
