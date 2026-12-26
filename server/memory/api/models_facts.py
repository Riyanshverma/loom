"""Facts plane — query the `(subject, relation, object)` triples the
extractor emits into `loom.entity_triples` (aggregated by triple) and
`loom.entity_triple_memories` (triple → source memory_keys).

Surface: list / related / traverse / path / expire_by_adapter. Handlers
live in `server/memory/app/facts.py`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, Field, PrivateAttr

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput, Coverage
from server.memory.api.models_identity import IdentityEntry, OmitsEmptyIdentity
from server.operations.arguments import PerItemInput
from server.operations.reply_shape import ReplyResume

_MAX_LIMIT = 500
_DEFAULT_LIMIT = 50


def _named(relations: list[str]) -> list[str]:
    return [r for r in relations if r.strip()]


# The relations a typed walk or path keeps. A blank entry names none and is left out, so
# a list of blanks walks as no list does: the edge set, the relation filter and the walk's
# memo key all read this one list.
Relations = Annotated[list[str], AfterValidator(_named)]

# An entity type a filter names, by its name or an alias, as a register stores one.
TypeName = Annotated[str, Field(min_length=1, max_length=200)]


# A fact's or an edge's registered-name fields, and `facts.related`'s `truncated`, are left
# out of the wire at their defaults, so a namespace with no registered verb, and a read
# with no type filter, answer without them.
def _when_true() -> Any:
    return Field(default=False, exclude_if=lambda value: not value)


def _unless_set() -> Any:
    return Field(default=None, exclude_if=lambda value: value is None)


# A neighbour's or a node's type, served only under a type filter.
def _typed() -> Any:
    return Field(default="", exclude_if=lambda value: not value)


# ============================================================
# facts.list
# ============================================================


class FactsListInput(ReplyResume, PerItemInput, AudienceInput):
    org: str
    namespace: str
    # Only triples with this subject, in any spelling a stored node can have for it
    # (`repo` for `repos`); subject/object/relation AND together, and unfiltered returns
    # top triples by co_occur.
    subject: str | None = None
    # Only triples with this object, in any spelling of it, as `subject`; ignored when
    # `entity` is set.
    object: str | None = None
    # Only triples with this relation: a registered name, alias or inverse spelling, or
    # any stored verb, normalised the way writes store it (`works_at` -> `work_at`). A
    # registered verb also reads the facts stored under its aliases, and those stored
    # under its inverse with their ends swapped, each served under the spelling's name.
    relation: str | None = None
    # Triples with this subject or object, in any spelling of it, as `subject`. Wins over
    # subject/object when both are passed.
    entity: str | None = None
    # At most this many triples; the server caps it at 500.
    limit: int = Field(default=_DEFAULT_LIMIT, ge=1, le=_MAX_LIMIT)
    # `co_occur` ranks by observation count, then recency; `recency` by `last_seen` first.
    sort_by: Literal["co_occur", "recency"] = "co_occur"
    # Add each triple's `source_keys`: the keys of the memories that state it now, or
    # with `as_of` of the memories that stated it. Off by default.
    include_sources: bool = False
    # Add each triple's `sources` (every source key with its row's status, one more
    # read) and `stale`. Off by default.
    include_source_status: bool = False
    # Drop triples observed fewer than this many times (summed over their rows).
    min_co_occur: int = Field(default=1, ge=1)
    # Only triples whose interval holds this time: from `valid_from` up to, not
    # including, `valid_to`. A triple with a recorded end is served while a memory that
    # stated it is not deleted, rejected or `high` and the version that stated it is
    # not redacted; one with no recorded end, while a live memory states it now.
    as_of: datetime | None = None
    # Provenance tiers to keep: any of "extracted", "inferred",
    # "facet". None = every tier. Older rows carry ''
    # and are read as inferred.
    provenance: list[Literal["extracted", "inferred", "facet"]] | None = Field(
        default=None, fail_fast=True
    )
    # Only facts whose subject's entity type is this type or a subtype; a name or an alias.
    subject_type: TypeName | None = None
    # Only facts whose object's entity type is this type or a subtype; a name or an alias.
    object_type: TypeName | None = None


class SourceRef(BaseModel):
    memory_key: str
    # The status of the key's row: "active", "conflicted", "superseded", "duplicate",
    # "deleted" for a deleted memory, or "" when no row was found. A key with several
    # rows reads as its live one.
    status: str


class FactRow(BaseModel):
    subject: Annotated[str, CONTENT]
    # The relation's registered name: the verb's name, or its inverse's for a read asked
    # for the inverse, and for a row a read anchored by one end serves in that orientation.
    # A verb the namespace does not register, or whose stored form two registered
    # spellings share, as stored.
    relation: str
    object: Annotated[str, CONTENT]
    co_occur: int
    last_seen: datetime
    # The type of the subject and of the object among the namespace's accepted entity
    # types: the one the most rows gave it, of at most 256 rows. "" when it has none.
    subject_type: str = ""
    object_type: str = ""
    # "extracted" (both endpoints in the carrier text),
    # "inferred", or "facet" (a loom-minted navigation edge); "" when no tier
    # was recorded. The strongest tier among the rows behind this triple.
    provenance: str = ""
    # Only when include_sources=True: the keys of the memories behind the triple, at
    # most 10. A key whose memory no longer states the triple is not listed.
    source_keys: list[str] = Field(default_factory=list)
    # Only when include_source_status=True: each source key with its row's status.
    sources: list[SourceRef] = Field(default_factory=list)
    # True when the triple is served on its interval alone and none of its `sources` is
    # live: in a namespace whose memories are not linked to their triples yet, and for
    # a triple stored only as facet edges.
    stale: bool = False
    # False when the namespace's identity joins this subject with another stored name
    # that states a newer value of this single-valued relation: that value is current.
    current: bool = True
    # Why `current` is false ("identity: <subject> is the same entity as <name>"); null
    # when it is true.
    not_current_reason: Annotated[str | None, CONTENT] = None
    # True when some fact behind this row is stored the other way, under the relation's
    # inverse.
    via_inverse: bool = _when_true()
    # On a via_inverse row: the registered relation name its facts are stored under, read
    # the other way.
    read_from: str | None = _unless_set()
    # The verb as stored, when it is not the stored form of `relation`: an alias's, or the
    # inverse's on a via_inverse row.
    relation_stored: Annotated[str | None, CONTENT] = _unless_set()
    # The stored forms behind the row: the declared cardinality of a single-valued relation
    # is read by stored form. Never served.
    _stored: tuple[str, ...] = PrivateAttr(default=())


class FactsListOutput(OmitsEmptyIdentity, AudienceEcho):
    # The matching triples in `sort_by` order. Without `as_of`, only the triples a live
    # memory's current value states and whose interval has not ended.
    rows: list[FactRow]
    # True when more triples matched than `limit`, and when a list with no `subject`,
    # `object`, `entity` or `relation` stopped after testing 50 times `limit`
    # candidates with fewer than `limit` found: filter by a name for the exact list.
    # Also true when triples naming a name a person hides filled the page on its third
    # read, at four times `limit`. Rows of one fact stored both ways are merged into one,
    # so a truncated page may hold fewer than `limit` rows: raise limit. Also true when
    # the type filter's label budget ran out (add subject, object or entity, or name a
    # narrower type).
    truncated: bool = False
    # One entry for each asked name the namespace's identity widened to more stored
    # names or hides; omitted when there is none.
    identity: list[IdentityEntry] | None = None
    # Set when `as_of` was sent: the graph is today's, filtered by that date, and keeps
    # no history, so the block is at level `today_only` and never complete.
    coverage: Coverage | None = None


# ============================================================
# facts.related
# ============================================================


class FactsRelatedInput(ReplyResume, PerItemInput, AudienceInput):
    org: str
    namespace: str
    # The entity whose neighbours to list, matched as subject or object in any spelling a
    # stored node can have for it: canonicalised like a write, as given lowered, or in the
    # other number (`repo` for `repos`).
    entity: str
    # At most this many neighbours; the server caps it at 200.
    top_k: int = Field(default=20, ge=1, le=200)
    # Only triples whose interval holds this time, as `facts.list` reads `as_of`;
    # `None` keeps the triples a live memory states now.
    as_of: datetime | None = None
    # Only neighbours whose entity type is this type or a subtype; each neighbour then
    # carries entity_type.
    neighbor_type: TypeName | None = None


class _RelatedEntity(BaseModel):
    entity: Annotated[str, CONTENT]
    co_occur: int
    # The neighbour's side of the entity's relations: `object` where the entity is the
    # subject, `subject` where it is the object, `both` for a neighbour on both sides. A
    # relation stored under its verb's inverse counts as its verb reads it, the other way.
    role: Literal["subject", "object", "both"]
    # With neighbor_type: the neighbour's entity type, as FactRow.subject_type reads one.
    entity_type: str = _typed()


class FactsRelatedOutput(OmitsEmptyIdentity, AudienceEcho):
    # `entity` canonicalised like a write, or "" when it has no canonical form.
    entity: Annotated[str, CONTENT]
    # Its type among the namespace's accepted entity types: the one the most rows gave
    # it, of at most 256 rows. "" when it has none.
    entity_type: str = ""
    # Neighbours of `entity` over any relation a live memory states, by summed
    # `co_occur` descending.
    related: list[_RelatedEntity]
    # True when neighbours naming a name a person hides, or of another type than
    # neighbor_type, filled the list on its third read, at four times `top_k`, and when
    # the type filter's label budget ran out (name a narrower type); omitted when false.
    truncated: bool = _when_true()
    # One entry for each asked name the namespace's identity widened to more stored
    # names or hides; omitted when there is none.
    identity: list[IdentityEntry] | None = None
    # Set when `as_of` was sent: the graph is today's, filtered by that date, and keeps
    # no history, so the block is at level `today_only` and never complete.
    coverage: Coverage | None = None


# ============================================================
# facts.traverse — N-hop graph walk, one bounded query per hop
# ============================================================


class FactsTraverseInput(ReplyResume, PerItemInput, AudienceInput):
    """Walk the entity co-occurrence graph N hops out from a seed, one
    bounded query per hop. At each hop every frontier
    entity keeps its `top_k_per_hop` strongest unvisited neighbours and
    only those expand further, so the walk holds at most K^hops nodes,
    and never more than `max_nodes` in total. Hop weight accumulates
    (1/hop) so nearer neighbors rank higher; each entity is reported once,
    at the first hop that reached it.
    """

    org: str
    namespace: str
    # Entity to walk from; canonicalised like the write path (articles, possessives,
    # plurals), and walked from every spelling a stored node can have for it (`repo` and
    # `repos`).
    seed_entity: str
    # How many hops out from the seed to walk (1–4). A closure walks 4 unless sent.
    max_hops: int = Field(default=2, ge=1, le=4)
    # Neighbours each frontier entity keeps per hop, strongest first (1–100).
    top_k_per_hop: int = Field(default=20, ge=1, le=100)
    # Ignore edges whose summed observation count is below this.
    min_co_occur: int = Field(default=1, ge=1)
    # Hard ceiling on returned nodes across all hops. When a hop would cross
    # it, that hop keeps its strongest pairs up to the ceiling and the walk
    # stops; the output reports `truncated=True`.
    max_nodes: int = Field(default=400, ge=1, le=5000)
    # Only edges valid at this time; `None` keeps the edges still valid now.
    as_of: datetime | None = None
    # Walk only these labels of the TYPED graph (loom.entity_triples: subject -relation->
    # object) instead of the co-occurrence table; a blank entry is ignored, so a list of
    # only blanks walks as no list does. Each edge's provenance is in
    # entity_triple_memories, and `labeled=True` walks every typed edge. Either switches
    # the edge set; each returned node then carries `via_relation`, the label of the edge
    # that reached it, and `via_direction` ("out" = seed side is the subject, "in" = seed
    # side is the object). A registered verb walks the facts stored under its name,
    # aliases and inverse, each edge labelled and directed as the spelling asked reads it.
    # Default off: the co-occurrence walk.
    relations: Relations = Field(default_factory=list, max_length=20)
    # True walks every typed edge a live memory states (see `relations` above); False
    # walks co-occurrence.
    labeled: bool = False
    # Hub-expansion policy. A reached entity whose total
    # co-occurrence degree (loom.entity_degree) is at or above this value is
    # REPORTED at the hop that reached it but is NOT expanded: it never joins
    # the next frontier, so its generic neighbourhood ("user", "pr", "file")
    # cannot fill the later hops. The seed always expands — a caller who
    # wants a hub's own neighbourhood seeds the walk from it. 0 = expand
    # everything (the plain co-occurrence walk), as is None. Namespace-specific:
    # read the degree tail first (on one namespace 500 was the 96th percentile).
    hub_degree: int | None = Field(default=None, ge=0)
    # Relative hub rule: a reached node is a hub when the
    # edge that reached it explains at most this share of the node's own
    # degree — `via_co_occur / degree`, the probability of the parent given
    # the node. Unlike `hub_degree` it
    # does not depend on the namespace's degree scale and does not hold a
    # seed's strong, specific pairs. Either rule holding is enough. 0 = off;
    # None = the deployment default `LOOM_FACTS_TRAVERSE_HUB_SHARE`.
    hub_share: float | None = Field(default=None, ge=0.0, le=1.0)
    # What the per-hop trim ranks by. `co_occur` keeps the
    # K pairs with the most co-mentions; `specificity` keeps the K
    # pairs whose co-mentions are the largest share of the neighbour's own
    # degree (via_co_occur / degree — within one parent this orders like
    # PMI), so a hop keeps the neighbours the parent explains rather than
    # the namespace's biggest nodes; `cosine` is the middle ground
    # (via_co_occur / sqrt(degree)). None = the deployment default
    # `LOOM_FACTS_TRAVERSE_RANK_BY`.
    rank_by: Literal["co_occur", "specificity", "cosine"] | None = None
    # Follow ONE transitive relation (relations=[name]) from the seed in one direction:
    # "out" = what the seed reaches (everything it depends on), "in" = what reaches it
    # (everything that depends on it). Up to max_hops (4 unless sent), cycle-safe, no
    # top-K or hub trimming; each node carries the chain of stored facts behind it, and
    # `truncated` says when max_nodes ended the walk. The relation must be marked
    # transitive; an alias walks as its name, the inverse the other way, and the facts
    # stored under the inverse are walked with their ends swapped. Walks facts recorded in
    # memories, not code imports: for code use code.impact or code.callers.
    closure: Literal["out", "in"] | None = None
    # Only walk through nodes whose entity type is one of these or a subtype; the seed is
    # exempt.
    node_types: list[TypeName] | None = Field(default=None, max_length=8, fail_fast=True)


class _PathEdge(BaseModel):
    entity_a: Annotated[str, CONTENT]  # the end nearer `entity_a` of the request
    entity_b: Annotated[str, CONTENT]  # the end nearer `entity_b`
    relation: str = ""  # typed walk only: the registered name, as FactRow.relation
    direction: str = ""  # typed walk only: "out" | "in" relative to entity_a
    co_occur: int  # observations of this pair inside the validity window
    # The span of the edge's observations' intervals; None for a bound any observation
    # leaves open, as on _TraversalNode.
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    # True when some fact behind the edge is stored the other way, under the relation's
    # inverse: its `direction` is the one the relation asked reads.
    via_inverse: bool = _when_true()
    # On a via_inverse edge: the registered relation name its facts are stored under.
    read_from: str | None = _unless_set()
    # The verb as stored, when it is not the stored form of `relation`.
    relation_stored: Annotated[str | None, CONTENT] = _unless_set()


class _TraversalNode(BaseModel):
    # The node's name: the display name of its cluster in the namespace's identity.
    entity: Annotated[str, CONTENT]
    # The stored names of the cluster the walk reached for this node, in the order it
    # reached them.
    spellings: Annotated[list[str], CONTENT] = Field(default_factory=list)
    hop: int
    cumulative_weight: float
    via_co_occur: int  # the strongest edge that brought this node in
    # True when the hub policy reported this node without
    # expanding it (degree >= hub_degree, or via_co_occur / degree <=
    # hub_share). Its own neighbours are absent from the
    # walk by choice, not because the graph ends here.
    hub: bool = False
    # The node's total co-occurrence degree in the namespace (entity_degree)
    # as the hub policy or the specificity trim read it; 0 when neither ran.
    degree: int = 0
    # Typed walk only: the label of that edge, the registered name as FactRow.relation.
    via_relation: str = ""
    via_direction: str = ""  # typed walk only: "out" | "in" relative to the parent
    # Typed walk only: true when some fact behind that edge is stored the other way, under
    # the relation's inverse; `via_direction` is the one `via_relation` reads.
    via_inverse: bool = _when_true()
    # On a via_inverse node: the registered relation name the edge's facts are stored under.
    read_from: str | None = _unless_set()
    # Typed walk only: the edge's verb as stored, when it is not the stored form of
    # `via_relation`.
    relation_stored: Annotated[str | None, CONTENT] = _unless_set()
    # Typed walk only: provenance tier of the edge that reached
    # this node — "extracted", "inferred" or "facet"; "" on the co-occurrence walk.
    via_provenance: str = ""
    # The validity window of the edge that reached this node, as ISO text: the span of its
    # observations' intervals, a bound empty when any observation leaves it open. The
    # observations are those `via_co_occur` sums: those of a deleted row and of a replaced
    # value count while a live row keeps the edge (docs/features/entity-graph.md).
    valid_from: str = ""
    valid_to: str = ""
    # Community of the node in the latest entity_communities pass; None when the worker
    # has not run or the entity is unclustered.
    community_id: int | None = None
    # With node_types: the node's entity type, as FactRow.subject_type reads one.
    entity_type: str = _typed()
    # The chain of nodes that reached this node, each named by its `entity`, this one
    # last. It starts at the stored name of the seed its first edge is stored on, which
    # may not be `seed`; hop == len(path) - 1. Lets a reader draw the walk as a tree
    # instead of a star, and lets an agent cite the route.
    path: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # Closure only: the facts from the seed to this node, in order, each served under the
    # relation asked as a path edge is; entity_a is the end nearer the seed, direction "out"
    # when entity_a is the subject as served.
    chain: list[_PathEdge] = Field(default_factory=list)


class FactsTraverseOutput(OmitsEmptyIdentity, AudienceEcho):
    # the first name of the seed's cluster with an edge, else its canonical form
    seed: Annotated[str, CONTENT]
    # Community of the seed in the latest community pass; `None` when unclustered.
    seed_community_id: int | None = None
    nodes: list[_TraversalNode]  # ordered by hop ASC, then cumulative_weight DESC
    # True when `max_nodes` cut the walk short, and when the node_types filter's label
    # budget ran out before a frontier was labelled (name narrower types).
    truncated: bool = False
    # Entities the hub policy reported but did not expand,
    # in the order the walk met them; empty when the policy is off or no
    # node crossed the threshold.
    hubs: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # One entry for each asked name the namespace's identity widened to more stored
    # names or hides; omitted when there is none.
    identity: list[IdentityEntry] | None = None
    # Set when `as_of` was sent: the graph is today's, filtered by that date, and keeps
    # no history, so the block is at level `today_only` and never complete.
    coverage: Coverage | None = None


# ============================================================
# facts.path — a path between two named entities
# ============================================================


class FactsPathInput(ReplyResume, PerItemInput, AudienceInput):
    """Find how two entities are connected: a bounded bidirectional
    breadth-first search over the same validity-filtered edge set
    `facts.traverse` walks, meeting in the middle. `max_hops` bounds the
    TOTAL path length (a ... b), not the depth from one end.
    """

    org: str
    namespace: str
    # One end of the path; canonicalised like the write path, and searched from every
    # spelling a stored node can have for it (`repo` and `repos`).
    entity_a: str = Field(min_length=1, max_length=500)
    # The other end; canonicalised the same way.
    entity_b: str = Field(min_length=1, max_length=500)
    # Longest path to look for, counted end to end (1–4).
    max_hops: int = Field(default=3, ge=1, le=4)
    # Neighbours each frontier entity keeps per hop, strongest first (1–100).
    top_k_per_hop: int = Field(default=20, ge=1, le=100)
    # Ignore edges whose summed observation count is below this.
    min_co_occur: int = Field(default=1, ge=1)
    # Only edges valid at this time; `None` keeps the edges still valid now.
    as_of: datetime | None = None
    # Typed graph (loom.entity_triples) instead of co-occurrence: `relations` restricts
    # to those labels and ignores a blank entry, so a list of only blanks searches as no
    # list does; `labeled=True` walks every typed edge. Each returned edge then carries
    # `relation` and `direction` ("out" = entity_a is the subject), a registered verb's
    # edges under the name asked. Same switch, same meaning as facts.traverse.
    relations: Relations = Field(default_factory=list, max_length=20)
    # True walks every typed edge (see `relations` above); False walks co-occurrence.
    labeled: bool = False


class FactsPathOutput(OmitsEmptyIdentity, AudienceEcho):
    entity_a: Annotated[str, CONTENT]  # canonical form searched
    # Canonical form searched for the other end.
    entity_b: Annotated[str, CONTENT]
    # True when a path within `max_hops` exists; also True when both ends canonicalise alike.
    found: bool
    # The nodes from entity_a to entity_b when found, each by its cluster's display name;
    # [] otherwise. `edges` hold the stored names.
    path: Annotated[list[str], CONTENT]
    edges: list[_PathEdge]  # len(path) - 1 when found
    hops: int  # len(edges) when found; hops explored when not
    # True when the answer may be incomplete: the hop budget ran out with
    # unexplored frontier, or per-hop top-k trimming dropped neighbours on
    # the way. False + not found = the two entities are not connected
    # within `max_hops` on qualifying edges.
    truncated: bool
    # One entry for each asked name the namespace's identity widened to more stored
    # names or hides; omitted when there is none.
    identity: list[IdentityEntry] | None = None
    # Set when `as_of` was sent: the graph is today's, filtered by that date, and keeps
    # no history, so the block is at level `today_only` and never complete.
    coverage: Coverage | None = None


# ============================================================
# facts.expire_by_adapter
# ============================================================


class FactsExpireByAdapterInput(BaseModel):
    """Delete for good one extractor adapter's triples, leaving the memories they came from.

    Their links to those memories go too. The rows are removed (`ALTER TABLE ... DELETE`),
    not tombstoned: this clears the output of a faulty adapter.
    """

    org: str
    namespace: str
    # Extractor adapter whose triples to delete (exact match on `adapter_name`).
    adapter_name: str
    # Confidence ceiling: only expire triples with confidence < threshold. 1.0 = no ceiling.
    max_confidence: float = Field(default=1.0, ge=0.0, le=1.0)


class FactsExpireByAdapterOutput(BaseModel):
    # Rows removed from `loom.entity_triples`; 0 when none matched.
    expired_triples: int
    # Rows removed from `loom.entity_triple_memories` (triple -> source key links).
    expired_triple_memories: int
