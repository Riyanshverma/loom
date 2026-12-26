"""Which tables carry the label columns, and the columns themselves (docs/architecture/labels.md).

A row written from reads of other namespaces is stored in its target's derived shadow
(`naming.shadow_of`) with the label entries it needs a reader to hold. A head table carries
the four head columns; a dependent table, whose rows a read takes without their head (chunks,
embeddings), carries the label set id and the removals. Every content table the erasure census
knows is one of the two or is listed in `UNLABELLED_TABLES` with the reason it needs neither
(`tests/unit/test_label_table_census.py`).

`memory.set`, `memory.pin`, `knowledge.upsert` and the working-memory writes
(`working_memory.set`, `working_memory.append`, `working_memory.replace`) compute their own
label and store a labelled write in its target's shadow with the label columns
(`server/memory/app/labels.py`); a copy (a copy rule's, `memory.copy_to`,
`memory.cross_promote`) computes its own from the row it copies; every other version write
carries the columns from the row it replaces, so a row keeps its label through rewrites.

A read of a labelled or dependent table takes its whole namespace condition from here
(`where`, `namespaces_sql`, `admits`): the namespaces the request reads, and the rows whose
removals lapsed for a reader that does not hold them left out, and each target's shadow rows
whose label set the request may read let in. The request's `LabelScope` comes from the
loader the platform installs at boot (`namespace_labels.request_scope`); without one, as in
the CLI and unit tests, a scope is the plain namespace filter. A reply names a served shadow
row's target, never the shadow (`present`, `present_answer`).

A label can also carry per-item entries, an interned item set (`ItemRef`, `item_set_id`):
the loader admits such a set only when every item's current list admits the request
(`install_item_check`), and a read's `per_item` mode, never wider than its block's
`per_item_ceiling`, says whether it lets those rows in.

Whether a removal lapsed is one pure rule (`lapsed`) over the facts of its target
(`grant_facts`), built from the org's grants, collection tree and label state
(`Primitives`). The same rule over those facts before and after a grant or setting change
(`with_change`, `newly_lapsed`) names the removals the change would lapse, which a dry run
reports and which the read predicate applies once the change is made.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple, cast, get_args

from pydantic import BaseModel

from server.core import ch_params, collection_tree, naming, readiness, set_ids
from server.core.per_item_scope import Rows
from server.core.principals import EVERYONE, PUBLIC
from server.core.set_ids import pg_int64

# The migration that adds the columns and the label state tables
# (schemas/migrations/350_label_state.sql). A default label is written only once every live
# build reads it (`namespace_labels.filter_reach`).
LABEL_READER_MIGRATION: Final = 350
# The migration that records which namespaces each run read (schemas/migrations/373_run_reads.sql),
# and the label-write gate: reads are recorded, and a write is labelled from them, only once
# every live build runs it. Every build at or above it reads every labelled table through
# this module.
LABEL_MIGRATION: Final = 373
# The first build that stores a labelled write (schemas/migrations/394_write_labels_gate.sql,
# no statement). The build before it runs `LABEL_MIGRATION` too, but stores such a write
# unlabelled in its target, so the write-labels capability is enforced only from here.
WRITE_LABELS_MIGRATION: Final = 394
# The first build that reads a working-memory block under its namespace and the namespace's
# derived shadow (schemas/migrations/408_working_memory_labels_gate.sql, no statement). The
# builds before it store a working-memory write unlabelled in its target and keep only their
# own text when they append to a block stored in the shadow, so a labelled block is stored,
# and the write-labels capability is enforced, only once every live build runs it.
LABELLED_BLOCKS_MIGRATION: Final = 408
# The migration that adds the label columns to the derived tables that carry removals
# (schemas/migrations/420_derived_label_columns.sql). A derivation writes them, and derives
# from a row that carries removals, only once every live build runs it: an older build's
# rewrite of a derived row drops the columns.
DERIVED_LABEL_MIGRATION: Final = 420
# The migration that adds the interned item sets (schemas/migrations/427_label_item_sets.sql).
# Every build at or above it runs each item's check before it serves a row whose label set
# carries items; no such row is written before every live build runs it.
PER_ITEM_LABEL_MIGRATION: Final = 427
# The migration that records per-item reads (schemas/migrations/435_run_read_items.sql): a
# read records the mirrored items it serves once every live build runs it, and a bot is
# declared to keep contexts apart only then.
PER_ITEM_MIGRATION: Final = 435

# The head tables: those a write that stores content writes.
LABELLED_TABLES: Final = frozenset(
    {
        "loom.documents",
        "loom.memory",
        "loom.memory_records",
        "loom.conversations",
        "loom.session_briefs",
        "loom.skills",
        "loom.knowledge_reports",
        # Loaded ahead of each turn by any namespace-wide reader of its namespace, so a block
        # written after a restricted read is labelled too.
        "loom.working_memory",
    }
)
# The tables whose rows a read takes without their head.
DEPENDENT_TABLES: Final = frozenset(
    {
        "loom.chunks",
        "loom.memory_embeddings",
        "loom.memory_chunks",
        "loom.conversation_embeddings",
        "loom.memory_record_fields",
        # the narrow coded copy of each chunk's vector, which a vector scan reads
        "loom.chunk_ivf",
    }
)
# How a derived table keeps a labelled row's content from a reader outside its label:
# `resolves_source`, it serves a row only with the source rows it came from, read under
# the label scope; `carries_removals`, it holds text of its own and carries the removals
# of its sources (`DEPENDENT_COLUMNS_DDL`), read through `where`. A row derived from heads
# carries their removals and a `label_set_id` of 0, since a derivation never reads a shadow
# row (`labels.derivable`); an item's links, facets and derivation record copy the owner
# head's label columns, its set id included.
DerivedRule = Literal["resolves_source", "carries_removals"]
# A derived table another plane adds registers here in its own change
# (`tests/unit/test_derived_tables.py`).
DERIVED_TABLES: Final[Mapping[str, DerivedRule]] = MappingProxyType(
    {
        # Served only once every source row reads back under the scope
        # (`summary_sources.current_summary_sources`).
        "loom.session_summaries": "resolves_source",
        # Each fact is served with the loom.memory rows it was derived from.
        "loom.derived_facts": "resolves_source",
        # The entity graph: a fact is served once a loom.memory row backs it
        # (`store.graph_support`), and no row with a label or removals feeds it at this
        # build: the extractor takes none, and a write of one states no relation and
        # projects no edge (`graph_holders.derives_graph`). A build that does not run
        # `DERIVED_LABEL_MIGRATION` projected entities and edges from rows that carry
        # removals, and no graph read tests one, so a request whose scope leaves out rows of
        # a namespace reads none of its graph (`app.graph_support.withheld`).
        **dict.fromkeys(
            (
                "loom.entity_triples",
                "loom.entity_edges",
                "loom.entity_triple_rows",
                "loom.entity_edge_rows",
                "loom.entity_triple_memories",
                "loom.entity_edge_memories",
                "loom.entity_name_keys",
                "loom.entity_canonical_map",
                "loom.entity_type_rows",
                "loom.entity_vectors",
                "loom.entity_degree",
                "loom.entity_decisions",
            ),
            "resolves_source",
        ),
        # Served with its decision, a loom.memory row read under the scope.
        "loom.decision_sources": "resolves_source",
        # Served with its memory row.
        "loom.memory_code_links": "resolves_source",
        # Served with the document heads they name, read under the scope.
        "loom.document_links": "resolves_source",
        "loom.document_link_targets": "resolves_source",
        "loom.document_anchors": "resolves_source",
        "loom.address_aliases": "resolves_source",
        "loom.link_audit_labels": "resolves_source",
        # Text of their own: a summary, a community's name, a thread's title.
        "loom.entity_summaries": "carries_removals",
        "loom.entity_communities": "carries_removals",
        "loom.conversation_threads": "carries_removals",
        # An item's links, facets and derivation record, copied from its head; the link
        # ends through `item_link_ends_mv`.
        "loom.item_links": "carries_removals",
        "loom.item_link_ends": "carries_removals",
        "loom.document_facets": "carries_removals",
        "loom.item_derivations": "carries_removals",
    }
)
# The derived tables that carry `label_set_id` and `reach_removed`.
CARRYING_DERIVED: Final = frozenset(t for t, r in DERIVED_TABLES.items() if r == "carries_removals")
# A table that holds every version of a head table carries the head columns too.
LABELLED_HISTORY: Final[Mapping[str, str]] = MappingProxyType(
    {
        "loom.memory_versions": "loom.memory",
        "loom.memory_record_versions": "loom.memory_records",
        "loom.session_brief_revisions": "loom.session_briefs",
    }
)

# A head row's label: the sorted entries a reader must hold ('<namespace>#<incarnation>' or
# 'user:<subject>'), their set id (0: unlabelled), the removals the row carries
# ('<namespace>#<incarnation>:<rule>') and the run it was derived in.
HEAD_COLUMNS: Final[Mapping[str, Any]] = MappingProxyType(
    {"input_namespaces": (), "label_set_id": 0, "reach_removed": (), "derived_from_run": ""}
)
DEPENDENT_COLUMNS: Final[Mapping[str, Any]] = MappingProxyType(
    {"label_set_id": 0, "reach_removed": ()}
)
# The dependent columns as a table that adds them declares them.
DEPENDENT_COLUMNS_DDL: Final = (
    "`label_set_id` UInt64 DEFAULT 0, `reach_removed` Array(String) DEFAULT []"
)
# The tables whose rows carry their writer, by the column that names it. A write that
# revises or deletes a row (never a read) passes its writer as `own_actor`, so the writer
# of a shadow row it can no longer read may still revise or delete it.
OWN_ACTOR_COLUMNS: Final[Mapping[str, str]] = MappingProxyType({"loom.memory": "actor"})
# What starts a person entry of a label, as against a namespace entry.
PERSON_ENTRY_PREFIX: Final = "user:"
# What ends a kept person entry, `user:<P>#kept`: a write kept for its person, which reads
# as `user:<P>` does.
KEPT_SUFFIX: Final = "#kept"


def is_person_entry(entry: str) -> bool:
    """Whether a label entry names a person ('user:<subject>') rather than a namespace."""
    return entry.startswith(PERSON_ENTRY_PREFIX)


# What a build before person entries appends to every entry it reads from a run, a person
# entry this build recorded too (`entry_parts`, at incarnation 0): a write it labels from
# such a run carries `user:<P>#0` or `user:<P>/<bot>#0`.
OLDER_PERSON_SUFFIX: Final = "#0"


def person_parts(entry: str) -> tuple[str, str]:
    """`(<p>, <bot>)` of a person entry `user:<P>/<bot>`, the person lower-cased, and
    `(<p>, '')` of the plain `user:<P>`; either form read without the `OLDER_PERSON_SUFFIX`
    an older build's write carries."""
    named = entry.removeprefix(PERSON_ENTRY_PREFIX).removesuffix(OLDER_PERSON_SUFFIX)
    person, _, bot = named.partition("/")
    return person.lower(), bot


def kept_entry(person: str) -> str:
    """The kept person entry of `person`, lower-cased: `user:<p>#kept`."""
    return f"{PERSON_ENTRY_PREFIX}{person.lower()}{KEPT_SUFFIX}"


def is_kept_entry(entry: str) -> bool:
    """Whether a label entry is a kept person entry (`user:<P>#kept`)."""
    return is_person_entry(entry) and entry.endswith(KEPT_SUFFIX)


def person_of(entry: str) -> str:
    """The person a person entry names, lower-cased (`person_parts`), of its kept form
    `user:<P>#kept` too."""
    return person_parts(entry.removesuffix(KEPT_SUFFIX))[0]


def entry_namespace(entry: str) -> str:
    """The namespace of a label entry (`<namespace>` of `<namespace>#<incarnation>`); a
    person entry whole."""
    return entry_parts(entry)[0]


def label_names(entries: Iterable[str]) -> tuple[list[str], bool]:
    """What a reader is shown of a label: the namespaces its `entries` name, sorted, a
    person's entry left out, and whether one of them names a person."""
    names: set[str] = set()
    person = False
    for entry in entries:
        if is_person_entry(entry):
            person = True
        else:
            names.add(entry_namespace(entry))
    return sorted(names), person


def entry_parts(entry: str) -> tuple[str, int]:
    """`(namespace, incarnation)` of a label entry or a removal's holder
    (`<namespace>#<incarnation>`); a person entry whole, at incarnation 0. The one parser
    of the entry form, as `Removal` is its one formatter."""
    if is_person_entry(entry):
        return entry, 0
    head, sep, incarnation = entry.rpartition("#")
    return (head, int(incarnation)) if sep else (entry, 0)


def newest_label(order: str = "version") -> str:
    """The label columns of a group's row with the greatest `order` (its newest version),
    each under its column's name: a read that resolves versions with argMax tests the label
    condition (`namespaces_sql`) in its HAVING, where these names stand for the
    aggregates."""
    return ", ".join(f"argMax({c}, {order}) AS {c}" for c in ("reach_removed", "label_set_id"))


NEWEST_LABEL: Final = newest_label()


def head_defaults() -> dict[str, Any]:
    """`HEAD_COLUMNS` as a new row stores them: fresh lists, never shared."""
    return {c: list(v) if isinstance(v, tuple) else v for c, v in HEAD_COLUMNS.items()}


def _getter(row: object) -> Callable[[str, Any], Any]:
    """The column reader of `row`, a mapping of column to value or an object with the
    columns as attributes: `get(column, default)`."""
    if isinstance(row, Mapping):
        return row.get
    return lambda column, default: getattr(row, column, default)


def carried(row: object, columns: Mapping[str, Any] = HEAD_COLUMNS) -> dict[str, Any]:
    """The label `columns` of `row`, the row a write replaces or the head a dependent row is
    built from, each as it is stored: a column the row lacks takes its default. `row` is a
    mapping of column to value, or an object with the columns as attributes."""
    get = _getter(row)
    out: dict[str, Any] = {}
    for column, default in columns.items():
        value = get(column, None)
        if isinstance(default, tuple):
            out[column] = list(value or ())
        elif isinstance(default, int):
            out[column] = int(value or 0)
        else:
            out[column] = str(value or "")
    return out


def is_labelled(row: object) -> bool:
    """Whether `row` (as `carried` reads it) holds a head column other than its default."""
    return carried(row) != head_defaults()


def copy_widens(row: object, into: str | None) -> bool:
    """Whether a copy of `row` (as `carried` reads it) stored in `into` would be served to
    readers `row` is not, or carry a label column into a namespace that holds none: `row`
    is stored in a derived shadow, or holds a label set or entries, or carries a removal
    and the copy leaves its namespace. A read tests a removal against the summary of the
    namespace it reads, which lists only that namespace's removals, so only a copy into
    the row's own namespace keeps a removal tested. Elsewhere every removal is refused,
    the destination's own too: no reader of the destination needs it, and a row that
    carries one makes the destination refuse a snapshot or an export. `into` None: a store
    with no label columns (`loom.shared`), which keeps no removal, so every one is
    refused."""
    label = carried(row)
    namespace = str(_getter(row)("namespace", "") or "")
    if naming.is_shadow(namespace) or label["label_set_id"] or label["input_namespaces"]:
        return True
    return into != namespace and bool(label["reach_removed"])


# --- Reading labelled rows ------------------------------------------------------------

# Why a row's label dropped a namespace it read: the target's default label holds it, or
# every reader of the target reaches it (granted to the public, to everyone in the org, or
# org-readable code). The removal lapses once its rule no longer holds (`lapsed`).
RemovalRule = Literal["default_label", "public", "everyone", "org_readable"]
_RULES: Final = frozenset(get_args(RemovalRule))
# What a removal entry adds to the namespace it names: its rule.
_RULE_TAIL: Final = ":[a-z_]+$"
_RULE_TAIL_RE: Final = re.compile(_RULE_TAIL)


@dataclass(frozen=True, slots=True)
class Removal:
    """One `label_removals` entry: rows of `target`, and of its shadow, written while
    `rule` held carry `entry` in `reach_removed`."""

    target: str
    namespace: str
    incarnation: int
    rule: RemovalRule
    est_rows: int = 0
    cleared: bool = False

    @property
    def entry(self) -> str:
        """What a row carries in `reach_removed`: `<namespace>#<incarnation>:<rule>`."""
        return f"{self.namespace}#{self.incarnation}:{self.rule}"

    @property
    def holder(self) -> str:
        """What a reader holds to read past the entry: `<namespace>#<incarnation>`."""
        return f"{self.namespace}#{self.incarnation}"


def removal_holder(entry: str) -> str:
    """What a reader holds to read past a removal entry (`Removal.holder` of
    `Removal.entry`), as `namespaces_sql` strips the rule in SQL."""
    return _RULE_TAIL_RE.sub("", entry)


def removal_parts(entry: str) -> tuple[str, int, str]:
    """`(namespace, incarnation, rule)` of a removal entry `<ns>#<inc>:<rule>`, or of a
    namespace's label entry `<ns>#<inc>` with the rule ''."""
    holder = removal_holder(entry)
    namespace, incarnation = entry_parts(holder)
    return namespace, incarnation, entry[len(holder) + 1 :]


@dataclass(frozen=True, slots=True)
class SummaryEntry(Removal):
    """A `label_removals` row whole: its entry, when a count last estimated it
    (`counted_at`; None when the read did not ask for it) and who wrote it (`actor`)."""

    counted_at: datetime | None = None
    actor: str = ""


# The `label_removals` columns of a `SummaryEntry`, every column but `org` and `version`:
# what a read of whole entries selects and a write of one sets.
SUMMARY_COLUMNS: Final = (
    "namespace",
    "removed_namespace",
    "incarnation",
    "rule",
    "est_rows",
    "counted_at",
    "cleared",
    "actor",
)


def summary_entry(row: Mapping[str, Any]) -> SummaryEntry:
    """A `label_removals` row as read, with the columns the read asked for."""
    return SummaryEntry(
        target=str(row["namespace"]),
        namespace=str(row["removed_namespace"]),
        incarnation=int(row["incarnation"]),
        rule=cast("RemovalRule", str(row["rule"])),
        est_rows=int(row.get("est_rows") or 0),
        cleared=bool(row.get("cleared")),
        counted_at=row.get("counted_at"),
        actor=str(row.get("actor") or ""),
    )


def removal_key(entry: str) -> tuple[str, int, RemovalRule] | None:
    """`removal_parts` of text a row carries in `reach_removed`, its rule one of
    `RemovalRule`; None for text of another shape."""
    try:
        namespace, incarnation, rule = removal_parts(entry)
    except ValueError:  # an incarnation that is no number
        return None
    if "#" in entry and namespace and rule in _RULES:
        return namespace, incarnation, cast("RemovalRule", rule)
    return None


@dataclass(frozen=True, slots=True)
class TargetGrants:
    """What the grants and label settings hold now for one target over some namespaces,
    which a write's removals read: the target's default label, whether the public reaches
    it, the namespaces granted to the public and to everyone in the org (org-readable code
    included), and those of the latter that are org-readable code, the rule a write
    records for them."""

    target: str
    default_label: frozenset[str] = frozenset()
    public_reachable: bool = False
    granted_public: frozenset[str] = frozenset()
    granted_everyone: frozenset[str] = frozenset()
    org_readable: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class GrantFacts(TargetGrants):
    """What holds now for one target's removals: its `TargetGrants` over the removed
    namespaces, and each one's incarnation (absent: 0), which a lapse reads too."""

    incarnations: Mapping[str, int] = field(default_factory=dict)


def lapsed(entries: Iterable[Removal], facts: GrantFacts) -> frozenset[str]:
    """The entries of `entries` whose rule no longer holds under `facts`: the one lapse
    rule. An entry of an earlier incarnation of its namespace (one erased since) always
    lapses; otherwise a `default_label` entry lapses once the target's default label
    leaves the namespace out, a `public` one once the namespace is not granted to the
    public, and an `everyone` or `org_readable` one once it is not granted to everyone
    in the org, or once the public reaches the target."""
    out: set[str] = set()
    for r in entries:
        if r.incarnation != facts.incarnations.get(r.namespace, 0):
            gone = True
        elif r.rule == "default_label":
            gone = r.namespace not in facts.default_label
        elif r.rule == "public":
            gone = r.namespace not in facts.granted_public
        else:
            gone = r.namespace not in facts.granted_everyone or facts.public_reachable
        if gone:
            out.add(r.entry)
    return frozenset(out)


# Why a removal lapsed, in the order `lapse_reason` tests them.
LapseReason = Literal[
    "namespace_erased",
    "default_label_narrowed",
    "audience_public_dropped",
    "public_revoked",
    "target_public",
    "everyone_revoked",
    "org_readable_cleared",
]


@dataclass(frozen=True, slots=True)
class Primitives:
    """The org facts the lapse rule reads, from which `grant_facts` builds each target's:
    each namespace's incarnation (absent: 0); the collections with a live `everyone` or
    `public` grant of their own; the collection tree (each collection's parent, '' for a
    root); of the namespaces asked, the code ones, those the directory marks org-readable
    and those whose audience grants name the public; each namespace's default label, and
    the working namespaces (`working_for` set)."""

    incarnations: Mapping[str, int] = field(default_factory=dict)
    everyone_direct: frozenset[str] = frozenset()
    public_direct: frozenset[str] = frozenset()
    parent: Mapping[str, str] = field(default_factory=dict)
    code: frozenset[str] = frozenset()
    org_readable: frozenset[str] = frozenset()
    audience_public: frozenset[str] = frozenset()
    default_label: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    working_for: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class GrantChange:
    """One change of a grant or setting that a dry run previews: a revoke or a grant of
    `everyone` or `public` (`subject`) on `namespace`, a move of the collection under
    `parent` ('' detaches it), whether a repository's audience grants name the public, a
    code namespace's org-readable flag, or a namespace's new default label with whether
    it is a working namespace after the change (`working_for`; None leaves it as it is)."""

    kind: Literal["revoke", "grant", "move", "audience", "org_readable", "default_label"]
    namespace: str
    subject: str = ""
    parent: str | None = None
    audience_public: bool | None = None
    org_readable: bool | None = None
    default_label: tuple[str, ...] = ()
    working_for: bool | None = None


def public_reach(p: Primitives) -> frozenset[str]:
    """What the public reaches by a grant of its own: a collection granted to it (never its
    children) and a repository whose audience grants name it."""
    return p.public_direct | p.audience_public


def target_grants(target: str, names: Iterable[str], p: Primitives) -> TargetGrants:
    """What holds now for `target` over `names` under `p`. A collection is granted to
    everyone when it or an ancestor holds the grant; org-readable code counts as granted
    to everyone too. The public reaches the target by a grant of its own, or as a working
    namespace whose whole default label the public reaches."""
    wanted = set(names)
    public = public_reach(p)
    org_readable = p.org_readable & wanted
    everyone = {
        n
        for n in wanted
        if any(a in p.everyone_direct for a in collection_tree.lineage(p.parent, n))
    }
    label = p.default_label.get(target, ())
    reachable = target in public or (
        target in p.working_for and bool(label) and public.issuperset(label)
    )
    return TargetGrants(
        target=target,
        default_label=frozenset(label),
        public_reachable=reachable,
        granted_public=public & wanted,
        granted_everyone=frozenset(everyone | org_readable),
        org_readable=org_readable,
    )


def grant_facts(target: str, names: Iterable[str], p: Primitives) -> GrantFacts:
    """What the lapse rule reads for `target`'s removals of `names` under `p`: their
    `target_grants`, and each one's incarnation."""
    wanted = set(names)
    g = target_grants(target, wanted, p)
    # Every field `TargetGrants` declares, so the lapse rule reads what a write reads.
    shared = {f.name: getattr(g, f.name) for f in fields(TargetGrants)}
    return GrantFacts(
        **shared,
        incarnations=MappingProxyType({n: p.incarnations.get(n, 0) for n in sorted(wanted)}),
    )


def lapse_reason(r: Removal, facts: GrantFacts, p: Primitives) -> LapseReason:
    """Why the lapsed removal `r` no longer holds: its namespace was erased since, the
    target's default label dropped it, the public grant it rested on went (a repository's
    audience grant, for code), the public reaches the target, or the `everyone` grant or
    the org-readable flag it rested on went."""
    if r.incarnation != facts.incarnations.get(r.namespace, 0):
        return "namespace_erased"
    if r.rule == "default_label":
        return "default_label_narrowed"
    if r.rule == "public":
        return "audience_public_dropped" if r.namespace in p.code else "public_revoked"
    if facts.public_reachable:
        return "target_public"
    return "everyone_revoked" if r.rule == "everyone" else "org_readable_cleared"


def with_change(p: Primitives, change: GrantChange) -> Primitives:
    """`p` with the one fact `change` changes, as a new value: `p` and the maps it holds are
    never written. A grant of `everyone` changes nothing a lapse reads."""
    n = change.namespace

    def toggled(held: frozenset[str], on: bool | None) -> frozenset[str]:
        return held | {n} if on else held - {n}

    if change.kind == "revoke" and change.subject == EVERYONE:
        return replace(p, everyone_direct=p.everyone_direct - {n})
    if change.kind == "revoke" and change.subject == PUBLIC:
        return replace(p, public_direct=p.public_direct - {n})
    if change.kind == "grant" and change.subject == PUBLIC:
        return replace(p, public_direct=p.public_direct | {n})
    if change.kind == "move":
        return replace(p, parent=MappingProxyType({**p.parent, n: change.parent or ""}))
    if change.kind == "audience":
        return replace(p, audience_public=toggled(p.audience_public, change.audience_public))
    if change.kind == "org_readable":
        return replace(p, org_readable=toggled(p.org_readable, change.org_readable))
    if change.kind == "default_label":
        labels = {**p.default_label, n: tuple(sorted(set(change.default_label)))}
        working = p.working_for
        if change.working_for is not None:
            working = toggled(working, change.working_for)
        return replace(p, default_label=MappingProxyType(labels), working_for=working)
    return p


def newly_lapsed(
    entries: Iterable[Removal], before: Primitives, after: Primitives
) -> dict[str, list[Removal]]:
    """The entries of `entries` that hold under `before` and lapse under `after`, by
    target. Cleared entries are kept: a cleared entry still names rows that carry it."""
    of_target: dict[str, list[Removal]] = {}
    for r in entries:
        of_target.setdefault(r.target, []).append(r)
    out: dict[str, list[Removal]] = {}
    for target, held in of_target.items():
        names = {r.namespace for r in held}
        was = lapsed(held, grant_facts(target, names, before))
        now = lapsed(held, grant_facts(target, names, after))
        if gone := [r for r in held if r.entry in now and r.entry not in was]:
            out[target] = gone
    return out


class Withheld(NamedTuple):
    """A target a change would hide rows in: the rows its newly lapsed entries hold, as
    the summary estimates them over the target and its shadow (shadow rows the caller may
    not read included), and whether every one of those entries was counted; an entry no
    count has estimated yet adds nothing to `rows`, which is then a lower bound. `by_rule`
    splits `rows` by the rule each entry rested on."""

    target: str
    rows: int
    counted: bool
    by_rule: Mapping[str, int]


class HeldPersons(NamedTuple):
    """The person entries a context holds: those it holds `exact`ly, and the `prefix` of
    the bot forms it holds ('' for none)."""

    exact: frozenset[str]
    prefix: str


@dataclass(frozen=True, slots=True)
class AdmitContext:
    """What a request holds to read a label: the entries `<namespace>#<incarnation>` of the
    namespaces its effective reach reads now (its caller's, under its delegation and its
    audience); the person it reads as, lower-cased (`reader`: a person's own or personal
    token, a delegation's or a strict acting-for caller's person; '' for none); the run
    family of a request that follows the bot rules (`bot`); and the audience it reads for
    (`audience`, lower-cased; '' for the caller alone)."""

    allowed: frozenset[str] = frozenset()
    reader: str = ""
    bot: str = ""
    audience: str = ""
    # The person entries the context holds, worked out once: every entry of every label
    # set a read checks asks for them.
    persons: HeldPersons = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """The person read as holds their own entry and every bot's form of it, with no
        audience or with their own; the request's bot holds its form of the person its
        audience names alone, when it reads as nobody or as that person (a delegation
        reads no further than its person)."""
        exact: set[str] = set()
        prefix = ""
        own = f"{PERSON_ENTRY_PREFIX}{self.reader}"
        if self.reader and self.audience in ("", own):
            exact.add(own)
            prefix = f"{own}/"
        if (
            self.bot
            and is_person_entry(self.audience)
            and self.reader in ("", person_of(self.audience))
        ):
            exact.add(f"{self.audience}/{self.bot}")
        object.__setattr__(self, "persons", HeldPersons(frozenset(exact), prefix))


def entry_admitted(entry: str, ctx: AdmitContext) -> bool:
    """Whether `ctx` holds one label entry. A person entry `user:<P>` is held by P read as
    with no audience or the audience `user:<P>`; its bot form `user:<P>/<bot>` by those too,
    and by that bot's request under the audience exactly `user:<P>` that reads as nobody
    else, never under no audience, where the bot's answer could reach a group. A kept
    entry is held as the entry it extends."""
    if not is_person_entry(entry):
        return entry in ctx.allowed
    entry = entry.removesuffix(KEPT_SUFFIX)
    held = ctx.persons
    return entry in held.exact or bool(held.prefix and entry.startswith(held.prefix))


def set_admitted(entries: Iterable[str], ctx: AdmitContext) -> bool:
    """Whether `ctx` holds every entry of a label set."""
    return all(entry_admitted(e, ctx) for e in entries)


# --- Per-item entries ----------------------------------------------------------------

# A label can carry per-item entries: the mirrored documents its row was derived from,
# each read only by a reader its own access list admits now. A label set names them by the
# id of an interned item set (`loom.label_item_sets`, `label_sets.item_set_id`), and its
# own id covers them (`label_identity`), so a row's columns stay as they are.


@dataclass(frozen=True, order=True, slots=True)
class ItemRef:
    """One per-item entry: a mirrored document, by its access mirror and its source URI,
    the pair a mirror's check takes."""

    mirror: str
    source_uri: str


# The row a whole purge of a document adds to every item set that held it, before it
# deletes the document's items (`document_purge`): a set holding it reads for nobody, and
# the same items are stored again under the id of a later generation (`item_set_id`), so
# no write at the address makes the retired set whole again. No item is ever this one.
RETIRED_ITEM: Final = ItemRef("", "")


def item_key(item: ItemRef) -> str:
    """An item as its set's id hashes it: its mirror and source URI joined by a unit
    separator. ValueError, before any row is written, for an item missing either part (the
    retired marker's form), and for a mirror or source URI holding a unit separator or a
    newline (what `set_ids.set_id` joins keys on): two item sets could then hash alike."""
    if not item.mirror or not item.source_uri:
        raise ValueError("an item names a mirror and a source URI")
    key = f"{item.mirror}\x1f{item.source_uri}"
    if "\n" in key or key.count("\x1f") != 1:
        raise ValueError("an item's mirror or source URI holds a newline or unit separator")
    return key


def item_set_id(items: Iterable[ItemRef], generation: int = 0) -> int:
    """The id of an item set, whatever the order or repetition of its items; 0 for none.
    A set of the same items that a purge retired is stored under its next generation's
    id (`labels.record_item_set`), the id of its item keys with `generation:<n>` beside
    them, which no item key equals."""
    keys = [item_key(i) for i in items]
    if keys and generation:
        keys.append(f"generation:{generation}")
    return set_ids.set_id(keys)


def label_identity(entries: Sequence[str], item_set: int) -> int:
    """A label set's id: that of its entries, and for a label that carries items, that of
    its entries with its item set's id beside them, so a label of items alone has an id,
    and is stored in a shadow, as any other label is."""
    if not item_set:
        return set_ids.set_id(entries)
    return set_ids.set_id((*entries, f"items:{item_set:016x}"))


def refuse_misnamed_set(label_set_id: int, entries: Sequence[str], item_set: int) -> None:
    """Raise ValueError when a label set that carries `item_set` is to be stored under
    another id than its `label_identity`: under that of its entries alone, a row judged by
    its entries (`admits` on a capped shadow) would read as one whose label carries none."""
    if item_set and label_set_id != label_identity(entries, item_set):
        raise ValueError(
            f"a label set carrying item set {item_set} is stored under its label's id,"
            f" not {label_set_id}"
        )


# Which per-item rows a read lets in: `admitted`, those whose every item's list admits the
# request; `none`, no row whose label carries items; `own`, of those, only the rows the
# reader wrote (`own_actor` on a table that names its writer, else as `none`).
_LETS_IN: Final[Mapping[Rows, int]] = MappingProxyType(
    {Rows.NONE: 0, Rows.OWN: 1, Rows.ADMITTED: 2}
)


def _stricter(a: Rows, b: Rows) -> Rows:
    return a if _LETS_IN[a] <= _LETS_IN[b] else b


# The check of a request's reader against each item's current list: the items it admits,
# or None when it could not be verified, which admits none. The knowledge plane installs it
# at boot (`install_item_check`); without one every per-item label set is refused.
ItemCheck = Callable[[str, Sequence[ItemRef]], Awaitable[frozenset[ItemRef] | None]]
_item_check: ItemCheck | None = None


def install_item_check(fn: ItemCheck) -> None:
    """Set the check every per-item label set of this process is read through."""
    global _item_check
    _item_check = fn


def item_check() -> ItemCheck | None:
    return _item_check


# The item rows one request loads, and so the items it checks: a set counts its
# `item_count` once. Past it the request's remaining per-item label sets are refused, and
# no reply says so.
# not a setting: a bound on the work one request does, far above what a reader holds
LABEL_ITEM_ROWS_LOADED_MAX: Final = 20_000
# The most per-item rows the reads of a block let in (`per_item_ceiling`).
_ceiling: ContextVar[Rows] = ContextVar("loom_per_item_ceiling", default=Rows.ADMITTED)


@contextmanager
def per_item_ceiling(mode: Rows) -> Iterator[None]:
    """Render every read inside the block under at most `mode`, whatever a call asks: a
    surface whose text reaches readers no check ran for reads under `none`. A write's
    own-writer clause (`own_actor` passed with a `per_item` other than `own`) is no read:
    it still lets in every shadow row of its writer, so the writer may revise or delete
    it."""
    token = _ceiling.set(_stricter(mode, _ceiling.get()))
    try:
        yield
    finally:
        _ceiling.reset(token)


def lets_in_per_item() -> bool:
    """Whether a read here may let in a row whose label carries items: not under a `none`
    ceiling, where the loader checks no item."""
    return _ceiling.get() != Rows.NONE


# The label set ids one shadow's term binds; past it, and for a capped shadow, the term reads
# `loom.label_sets` in a subquery that applies `entry_admitted`, and binds beside it the
# shadow's checked sets that carry items, of which the loader lets in at most this many, so
# a statement never binds an unbounded array.
# not a setting: a statement shape, the same on every deployment
SHADOW_IDS_BOUND_MAX: Final = 1_000


@dataclass(frozen=True, slots=True)
class LabelScope:
    """What one request may read of one set of targets. `targets` are the namespaces the
    gate authorized, sorted, or None for an org-wide read. `unheld` maps a target to the
    lapsed entries its rows may carry that the request does not hold; `summary_unread`
    says the removals could not be read, so a row carrying any entry the request does not
    hold (`allowed`) is left out. `shadows` maps a target's shadow to the label sets the
    request may read there, and `capped` names the shadows whose sets the loader could not
    read whole. `per_item` maps a shadow to those of its readable sets that carry items,
    each item's list having admitted the request: a read under another mode (`Rows`) leaves
    them out. `org` and `admit` (what the request holds) let the term of a shadow past
    `SHADOW_IDS_BOUND_MAX` ids, or of a capped one, apply the same rule in SQL over
    `loom.label_sets`; without `admit` (the sets are not stored in ClickHouse) a term binds
    the ids the scope holds, and a capped shadow serves only those. `shadows_unread` says
    the label sets, or the grant of a namespace one names, could not be read, so `shadows`
    may lack a set the request reads: a read serves fewer rows, while a caller that keeps
    the readable sets past the request (an erasure's plan) refuses instead. `uncounted`
    says the request's audience cut label sets of a shadow whose rows no read counts, so
    each read that takes the scope reads partial for the audience. The condition reads
    neither, so `cache_key` leaves both out."""

    targets: tuple[str, ...] | None
    unheld: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    summary_unread: bool = False
    shadows: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    allowed: frozenset[str] = frozenset()
    capped: frozenset[str] = frozenset()
    org: str = ""
    admit: AdmitContext | None = None
    shadows_unread: bool = False
    per_item: Mapping[str, frozenset[int]] = field(default_factory=dict)
    uncounted: bool = False

    @property
    def narrows(self) -> bool:
        """Whether the condition leaves out rows of the targets themselves, beyond their
        names: a read that ranks from a copy without the label columns (postings) applies
        it to the rows it ranks."""
        return bool(self.unheld) or self.summary_unread

    @property
    def plain(self) -> bool:
        """Whether the condition is the plain namespace filter, so every reader of the
        targets reads the same rows: only then may what one reader was served be kept for
        another."""
        return not (self.narrows or self.shadows or self.capped)

    def leaves_out(self, target: str) -> bool:
        """Whether the condition leaves out rows of `target` itself, beyond its name: a
        read through a namespace's clusters, whose probed clusters are the query's nearest
        whatever the reader may see in them, scans it."""
        return self.summary_unread or bool(self.unheld.get(target))

    @property
    def reads_labels(self) -> bool:
        """Whether the condition reads a label column of the row (a removal, or the label
        set of a readable shadow), so it holds of one version of a key and not another: a
        read that applies it merges versions first (`FINAL`). A read that selects those
        columns to test them selects them only then, so a scope with nothing to leave out
        renders the statement the plain filter had."""
        return self.narrows or bool(_readable_shadows(self, self.targets or (), Rows.ADMITTED))

    @property
    def cache_key(self) -> tuple[Any, ...]:
        """The scope as one hashable value, the same whatever order its mappings were built
        in: what a cache of a read's answer keys on beside the read's own arguments, since a
        grant change moves the scope and leaves the rows as they were. Two scopes with one
        key render one condition under one per-item mode. Two that render one condition can
        still differ in key (an `allowed` set the condition does not read), which costs a
        cache entry, never another reader's answer. A shadow judged in SQL (`_shadow_term`)
        binds the org and what the request holds (`admit`, its person entries too), so both
        are part of it, and a read under a mode other than `admitted` leaves out the sets of
        `per_item`, so they are part of it too. The mode itself is not: a caller that caches
        by the key and reads under another mode than `admitted`, by its `per_item` or a
        block's ceiling, keys on that mode as well."""
        return (
            self.targets,
            tuple(sorted(self.unheld.items())),
            self.summary_unread,
            tuple(sorted(self.shadows.items())),
            tuple(sorted(self.allowed)),
            tuple(sorted(self.capped)),
            self.org,
            None if self.admit is None else (tuple(sorted(self.admit.allowed)), self.admit.persons),
            tuple((s, tuple(sorted(ids))) for s, ids in sorted(self.per_item.items())),
        )


def _column(column: str, alias: str) -> tuple[str, str]:
    """The namespace column and the prefix of the label columns, under `alias`."""
    return (f"{alias}.{column}", f"{alias}.") if alias else (column, "")


def _groups(scope: LabelScope) -> dict[tuple[str, ...], list[str]]:
    """The targets grouped by the entries they leave out, in target order; one group
    with no target for a scope of none, which reads nothing."""
    groups: dict[tuple[str, ...], list[str]] = {}
    for target in scope.targets or ():
        groups.setdefault(tuple(scope.unheld.get(target, ())), []).append(target)
    return groups or {(): []}


def without_shadows(scope: LabelScope) -> LabelScope:
    """`scope` over its targets' own rows: no shadow row is read."""
    return beside_write(scope, 0)


def beside_write(scope: LabelScope, label_set_id: int) -> LabelScope:
    """`scope` over the rows a write of the label set `label_set_id` (0: unlabelled) is
    judged beside: its targets' own rows and, for a labelled write, the shadow rows of its
    own set where the request reads them. A write is never folded into, marked against or
    refused by a row whose readers differ from its own: an unlabelled one reads no shadow
    row, and a labelled one no row of another set."""
    shadows = {
        shadow: (label_set_id,)
        for shadow, ids in scope.shadows.items()
        if label_set_id and label_set_id in ids
    }
    if shadows == scope.shadows and not scope.capped:
        return scope
    per_item = {
        shadow: frozenset({label_set_id})
        for shadow, ids in scope.per_item.items()
        if label_set_id and label_set_id in ids
    }
    return replace(scope, shadows=shadows, capped=frozenset(), per_item=per_item)


def sql_admitted(scope: LabelScope) -> dict[str, frozenset[str]]:
    """Each capped shadow whose term judges its sets in SQL (`_shadow_term`), with the
    entries the request holds: a row served there carries a set made of them alone,
    whether the loader read that set or not. A bot's form of the person the request reads
    as, held by its prefix, is noted as the person's plain entry, which reads no wider."""
    if scope.admit is None:
        return {}
    return dict.fromkeys(scope.capped, scope.admit.allowed | scope.admit.persons.exact)


class _Render(NamedTuple):
    """How one render treats rows of a target's shadow: the per-item mode it applies, the
    writer column of the table ('' when it names none or no writer was given), and whether
    a write's own-writer clause lets in every shadow row that writer wrote."""

    mode: Rows
    writer: str
    write: bool


def _render(per_item: Rows, own_actor: str, table: str) -> _Render:
    """The mode a render applies, the stricter of `per_item` and the block's ceiling;
    `own` without a writer column renders as `none`. An `own` read binds `own_actor` to
    its own per-item rows alone: the clause that lets a write that revises or deletes rows
    reach every shadow row of its writer is a write's, under the other modes."""
    writer = OWN_ACTOR_COLUMNS.get(table, "") if own_actor else ""
    mode = _stricter(per_item, _ceiling.get())
    if mode == Rows.OWN and not writer:
        mode = Rows.NONE
    return _Render(mode, writer, bool(writer) and per_item != Rows.OWN)


class _Shadow(NamedTuple):
    """One readable shadow under a render: the label sets any row of it is read by, and
    the per-item sets read only on the reader's own rows (`own`)."""

    name: str
    ids: list[int]
    own: list[int]


def _readable_shadows(scope: LabelScope, targets: Iterable[str], mode: Rows) -> list[_Shadow]:
    """Each shadow of `targets` holding a label set the request may read under `mode`,
    with those sets, and each capped one a statement can judge in SQL (`_shadow_term`)."""
    out = []
    for target in targets:
        shadow = naming.shadow_of(target)
        ids = scope.shadows.get(shadow, ())
        items = scope.per_item.get(shadow, frozenset()) if mode != Rows.ADMITTED else frozenset()
        plain = [i for i in ids if i not in items]
        own = sorted(items) if mode == Rows.OWN else []
        if plain or own or (shadow in scope.capped and scope.admit is not None):
            out.append(_Shadow(shadow, plain, own))
    return out


def namespaces_sql(
    scope: LabelScope,
    params: dict[str, Any],
    *,
    column: str = "namespace",
    alias: str = "",
    prefix: str = "ls",
    shadows_only: bool = False,
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> str:
    """The whole namespace condition of a read under `scope`, as one parenthesized term
    over `column` (and the label columns beside it under `alias`), each value bound in
    `params` under a name that starts with `prefix`. With nothing to leave out it is the
    plain filter: `namespace = {..}` for one target, `namespace IN {..}` for several, and
    for an org-wide read every name but the reserved ones. It holds a label column only
    where a removal lapsed for the request, a shadow is readable, or the removals were not
    read. Applied where version resolution has already happened (a `FINAL` WHERE, the
    outer level of an `argMax` read), never before it. `shadows_only`: the targets'
    readable shadows alone, for a read beside one of the targets themselves (`0` when
    none is readable, `reads_shadows`). A write that revises or deletes rows of `table`
    passes its writer as `own_actor`: each target's shadow rows that writer wrote are let
    in too (`OWN_ACTOR_COLUMNS`). `per_item` says which rows whose label carries items are
    let in (`per_item_scope.Rows`)."""
    col, a = _column(column, alias)
    render = _render(per_item, own_actor, table)
    if scope.targets is None:
        params[f"{prefix}_r"] = naming.RESERVED_NAME_PATTERN
        condition = f"NOT match({col}, {{{prefix}_r:String}})"
        hidden = []
        for i, (target, entries) in enumerate(sorted(scope.unheld.items())):
            params[f"{prefix}_p{i}"], params[f"{prefix}_u{i}"] = target, list(entries)
            hidden.append(
                f"({col} = {{{prefix}_p{i}:String}}"
                f" AND hasAny({a}reach_removed, {{{prefix}_u{i}:Array(String)}}))"
            )
        if hidden:
            condition += f" AND NOT ({' OR '.join(hidden)})"
    else:
        alternatives, slot = [], 0
        for i, (entries, members) in enumerate(_groups(scope).items()):
            names = []
            if not shadows_only:
                if len(members) == 1:
                    params[f"{prefix}_t{i}"] = members[0]
                    names.append(f"{col} = {{{prefix}_t{i}:String}}")
                else:
                    params[f"{prefix}_g{i}"] = members
                    names.append(f"{col} IN {{{prefix}_g{i}:Array(String)}}")
            for shadow in _readable_shadows(scope, members, render.mode):
                term = (f"{prefix}_s{slot}", f"{prefix}_l{slot}")
                own = ""
                if shadow.own:
                    params[f"{prefix}_o"] = own_actor
                    own = f"{a}{render.writer} = {{{prefix}_o:String}}"
                names.append(_shadow_term(scope, params, col, a, term, shadow, own=own))
                slot += 1
            if not names:
                continue
            part = " OR ".join(names)
            if entries:
                params[f"{prefix}_u{i}"] = list(entries)
                part = (
                    f"(({part}) AND NOT hasAny({a}reach_removed, {{{prefix}_u{i}:Array(String)}}))"
                )
            alternatives.append(part)
        if render.write:
            params[f"{prefix}_o"] = own_actor
            for i, target in enumerate(scope.targets):
                params[f"{prefix}_w{i}"] = naming.shadow_of(target)
                alternatives.append(
                    f"({col} = {{{prefix}_w{i}:String}}"
                    f" AND {a}{render.writer} = {{{prefix}_o:String}})"
                )
        condition = " OR ".join(alternatives) or "0"
    if scope.summary_unread:
        condition = f"({condition}) AND {_unread_sql(scope, params, a, prefix)}"
    return f"({condition})"


def removals_and(
    scope: LabelScope, target: str, params: dict[str, Any], *, prefix: str = "lr"
) -> str:
    """The part of `scope`'s condition that leaves out rows of `target` or its shadow by
    the removal entries they carry, as one `AND …` clause to append to a WHERE ('' when it
    leaves out none), each value bound in `params` under a name that starts with
    `prefix`: for a read that picks those rows by another key, such as a shadow's rows by
    label set, and admits only what `namespaces_sql` would."""
    terms = []
    if entries := scope.unheld.get(target):
        params[f"{prefix}_u"] = list(entries)
        terms.append(f"NOT hasAny(reach_removed, {{{prefix}_u:Array(String)}})")
    if scope.summary_unread:
        terms.append(_unread_sql(scope, params, "", prefix))
    return "".join(f" AND {t}" for t in terms)


def _unread_sql(scope: LabelScope, params: dict[str, Any], a: str, prefix: str) -> str:
    """While the removals are unread, a row is kept only when every entry it carries is
    one the request holds (`allowed`)."""
    unread = f"empty({a}reach_removed)"
    if scope.allowed:
        params[f"{prefix}_a"] = sorted(scope.allowed)
        unread = (
            f"({unread} OR arrayAll(e -> has({{{prefix}_a:Array(String)}},"
            f" replaceRegexpOne(e, '{_RULE_TAIL}', '')), {a}reach_removed))"
        )
    return unread


def _shadow_term(
    scope: LabelScope,
    params: dict[str, Any],
    col: str,
    a: str,
    names: tuple[str, str],
    shadow: _Shadow,
    *,
    own: str = "",
) -> str:
    """One shadow's rows whose label set the request may read, its name and ids bound under
    `names`: the ids as one array, or past `SHADOW_IDS_BOUND_MAX` ids and for a capped
    shadow the shadow's sets that carry no items read in a subquery that keeps those every
    entry of which the request holds (`admit`), which also admits the sets the loader could
    not read, and its checked per-item sets bound beside it, since no statement can run an
    item's check. With `own` (the reader's writer term), the shadow's own-only per-item
    sets are read on the rows that writer wrote. The statement needs no decision settings
    for the subquery: the query condition cache only skips granules it found without a
    match, so an entry made before the sets changed can hide a row of a set admitted since,
    never serve one of a set the request may not read."""
    shadow_name, ids_name = names
    params[shadow_name] = shadow.name
    ids = shadow.ids
    terms = []
    whole = len(ids) <= SHADOW_IDS_BOUND_MAX and shadow.name not in scope.capped
    if whole or scope.admit is None:
        if ids:
            params[ids_name] = ids
            terms.append(f"{a}label_set_id IN {{{ids_name}:Array(UInt64)}}")
    else:
        params[f"{ids_name}_org"] = scope.org
        rule = _admitted_sql(scope.admit, params, f"{ids_name}_a")
        terms.append(
            f"{a}label_set_id IN (SELECT label_set_id"
            f" FROM loom.label_sets FINAL WHERE org = {{{ids_name}_org:String}}"
            f" AND namespace = {{{shadow_name}:String}} AND removed = 0 AND item_set_id = 0"
            f" AND {rule})"
        )
        checked = scope.per_item.get(shadow.name, frozenset())
        if items := [i for i in ids if i in checked]:
            params[f"{ids_name}_i"] = items
            terms.append(f"{a}label_set_id IN {{{ids_name}_i:Array(UInt64)}}")
    if own:
        params[f"{ids_name}_k"] = shadow.own
        terms.append(f"({a}label_set_id IN {{{ids_name}_k:Array(UInt64)}} AND {own})")
    sets = terms[0] if len(terms) == 1 else f"({' OR '.join(terms)})"
    return f"({col} = {{{shadow_name}:String}} AND {sets})"


def _admitted_sql(ctx: AdmitContext, params: dict[str, Any], name: str) -> str:
    """`set_admitted` over a label set's `input_namespaces`, for `ctx`, each value bound in
    `params` under a name that starts with `name`: every entry a namespace entry `ctx`
    holds, or a person entry it holds exactly or by its bot-form prefix, or the kept form
    of one it holds exactly."""
    exact = ctx.persons.exact
    params[name], params[f"{name}_pe"], params[f"{name}_pp"] = (
        sorted(ctx.allowed),
        sorted({*exact, *(e + KEPT_SUFFIX for e in exact)}),
        ctx.persons.prefix,
    )
    return (
        f"arrayAll(e -> has({{{name}:Array(String)}}, e) OR has({{{name}_pe:Array(String)}}, e)"
        f" OR ({{{name}_pp:String}} != '' AND startsWith(e, {{{name}_pp:String}})),"
        " input_namespaces)"
    )


def key_sql(
    scope: LabelScope,
    params: dict[str, Any],
    *,
    column: str = "namespace",
    alias: str = "",
    prefix: str = "lk",
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> str:
    """The namespace names alone of `scope`'s condition, the same for every version of a
    key: the targets and their readable shadows (every shadow, for a write's own-writer
    clause), or for an org-wide read every name but the reserved ones. The pruning term of
    a read that resolves versions after its WHERE, and the form for a statement that holds
    no label column."""
    col, _ = _column(column, alias)
    if scope.targets is None:
        params[f"{prefix}_r"] = naming.RESERVED_NAME_PATTERN
        return f"NOT match({col}, {{{prefix}_r:String}})"
    params[names_param(prefix)] = _key_names(scope, own_actor, table, per_item)
    return f"{col} IN {{{names_param(prefix)}:Array(String)}}"


def _key_names(scope: LabelScope, own_actor: str, table: str, per_item: Rows) -> list[str]:
    """The names `key_sql` and `pg_key` bind for a scope of named targets: the targets
    and their readable shadows under `per_item` (`read_names`), or every target's shadow
    for a write's own-writer clause."""
    render = _render(per_item, own_actor, table)
    if not render.write:
        return read_names(scope, render.mode)
    targets = scope.targets or ()
    return [*targets, *map(naming.shadow_of, targets)]


def names_param(prefix: str = "lk") -> str:
    """The parameter `key_sql` binds a scope's list of namespaces under, for a read that
    cuts a long list across statements."""
    return f"{prefix}_n"


def pieces(targets: Iterable[str]) -> Iterator[list[str]]:
    """`targets`, sorted and once each, in pieces whose scope binds each of its lists in
    one ClickHouse form field (`ch_params`). `key_sql` binds a target beside its shadow,
    which the scope may read, so a target counts for both. A read over more targets than
    one piece runs once per piece, under that piece's scope."""
    return ch_params.chunks_multi(sorted(set(targets)), widths=_key_width)


def _key_width(target: str) -> tuple[int]:
    """What `target` and its shadow add to `key_sql`'s list."""
    return (ch_params.rendered_width(target) + ch_params.rendered_width(naming.shadow_of(target)),)


def read_names(scope: LabelScope, per_item: Rows = Rows.ADMITTED) -> list[str]:
    """The namespaces a read under a scope of named targets reads rows of: the targets
    and their readable shadows under `per_item`. What a statement beside the rows binds
    (their retirements), which carries no label column and so only narrows what the rows'
    condition already admits."""
    targets = scope.targets or ()
    return [*targets, *reads_shadows(scope, targets, per_item)]


def reads_shadows(
    scope: LabelScope, targets: Iterable[str], per_item: Rows = Rows.ADMITTED
) -> list[str]:
    """The shadows of `targets` the request may read a row of under `per_item`, never
    wider than the block's ceiling."""
    mode = _stricter(per_item, _ceiling.get())
    return [shadow.name for shadow in _readable_shadows(scope, targets, mode)]


# A place in a statement for `scope`'s condition (`fill`): `/*label*/` for the whole
# condition and `/*key*/` for the names alone, each optionally over an alias (`/*label:m*/`);
# `/*newest_label*/` for the label columns of an argMax read's newest version (by `version`,
# or by the column after a colon), and `/*label_columns*/` for the columns themselves.
_PLACE: Final = re.compile(r"/\*(label_columns|newest_label|label|key)(?::(\w+))?\*/")


def fill(
    sql: str, scope: LabelScope, params: dict[str, Any], *, per_item: Rows = Rows.ADMITTED
) -> str:
    """`sql` with `scope`'s condition in each of its places, every value bound in `params`:
    the whole condition (`namespaces_sql`) at `/*label*/`, where versions are resolved (the
    `WHERE` after `FINAL`, the outer level or `HAVING` of an `argMax` read, each row of an
    append-only table), and the names alone (`key_sql`) at `/*key*/`, before that or on a
    table that holds no label column. `/*label:m*/` and `/*key:m*/` render over the alias
    `m`. A select list whose outer level or `HAVING` tests the condition carries the label
    columns it tests only while the condition reads them (`reads_labels`), so a scope with
    nothing to leave out selects none: `/*newest_label*/` adds each group's newest version
    of them (`newest_label`; `/*newest_label:newest*/` orders by `newest`), and
    `/*label_columns*/` the columns of the row itself, which take no alias: a place that
    names one raises ValueError."""
    rendered: dict[str, str] = {}

    def term(place: re.Match[str]) -> str:
        if place[0] not in rendered:
            kind, arg = place[1], place[2] or ""
            if kind == "label_columns" and arg:
                raise ValueError(f"{place[0]}: the row's own label columns take no alias")
            if kind in ("label", "key"):
                render = namespaces_sql if kind == "label" else key_sql
                rendered[place[0]] = render(scope, params, alias=arg, per_item=per_item)
            elif not scope.reads_labels:
                rendered[place[0]] = ""
            elif kind == "newest_label":
                rendered[place[0]] = f", {newest_label(arg or 'version')}"
            else:
                rendered[place[0]] = f", {', '.join(DEPENDENT_COLUMNS)}"
        return rendered[place[0]]

    return _PLACE.sub(term, sql)


def pg_namespaces(
    scope: LabelScope,
    bind: Callable[[Any], str],
    *,
    column: str = "namespace",
    row: str = "row",
    alias: str = "",
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> str:
    """`namespaces_sql` for Postgres, over a head whose label fields sit in the `jsonb`
    column `row`, or with `row` '' in columns of their own (`reach_removed text[]`, and
    `label_set_id bigint` holding the id signed, `set_ids.pg_int64`): `bind` binds each
    value and returns its placeholder. A row with no removal field reads as one that
    carries none. `own_actor`, `table` and `per_item` render as `namespaces_sql` renders
    them."""
    col, a = _column(column, alias)
    render = _render(per_item, own_actor, table)
    writer = render.writer
    if row:
        removed = f"({a}{row}->'reach_removed')"
        count, elements = f"jsonb_array_length({removed})", f"jsonb_array_elements_text({removed})"
    else:
        removed = f"{a}reach_removed"
        count, elements = f"cardinality({removed})", f"unnest({removed})"

    def field(name: str) -> str:
        return f"{a}{row}->>'{name}'" if row else f"{a}{name}"

    def carries(entries: Iterable[str]) -> str:
        if row:
            return f"coalesce({removed} ?| {bind(list(entries))}::text[], false)"
        return f"({removed} && {bind(list(entries))}::text[])"

    def in_sets(ids: list[int]) -> str:
        if row:
            return f"({field('label_set_id')})::numeric = ANY({bind(ids)}::numeric[])"
        return f"{field('label_set_id')} = ANY({bind([pg_int64(i) for i in ids])}::bigint[])"

    if scope.targets is None:
        condition = f"{col} !~ {bind(naming.RESERVED_NAME_PATTERN)}::text"
        hidden = [
            f"({col} = {bind(target)}::text AND {carries(entries)})"
            for target, entries in sorted(scope.unheld.items())
        ]
        if hidden:
            condition += f" AND NOT ({' OR '.join(hidden)})"
    else:
        alternatives = []
        for entries, members in _groups(scope).items():
            names = [f"{col} = ANY({bind(members)}::text[])"]
            for shadow in _readable_shadows(scope, members, render.mode):
                if shadow.ids:
                    names.append(f"({col} = {bind(shadow.name)}::text AND {in_sets(shadow.ids)})")
                if shadow.own:
                    names.append(
                        f"({col} = {bind(shadow.name)}::text AND {in_sets(shadow.own)}"
                        f" AND {field(writer)} = {bind(own_actor)}::text)"
                    )
            part = " OR ".join(names)
            if entries:
                part = f"(({part}) AND NOT {carries(entries)})"
            alternatives.append(part)
        if render.write:
            shadows = [naming.shadow_of(t) for t in scope.targets]
            alternatives.append(
                f"({col} = ANY({bind(shadows)}::text[])"
                f" AND {field(writer)} = {bind(own_actor)}::text)"
            )
        condition = " OR ".join(alternatives)
    if scope.summary_unread:
        unread = f"coalesce({count}, 0) = 0"
        if scope.allowed:
            unread = (
                f"({unread} OR NOT EXISTS (SELECT 1 FROM {elements}"
                f" AS e(v) WHERE NOT (regexp_replace(e.v, '{_RULE_TAIL}', '')"
                f" = ANY({bind(sorted(scope.allowed))}::text[]))))"
            )
        condition = f"({condition}) AND {unread}"
    return f"({condition})"


def pg_key(
    scope: LabelScope,
    bind: Callable[[Any], str],
    *,
    column: str = "namespace",
    alias: str = "",
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> str:
    """`key_sql` for Postgres, `bind` binding each value and returning its placeholder: the
    namespace names alone, for a read that judges each head it fetched by its label fields
    (`admits`)."""
    col, _ = _column(column, alias)
    if scope.targets is None:
        return f"{col} !~ {bind(naming.RESERVED_NAME_PATTERN)}::text"
    return f"{col} = ANY({bind(_key_names(scope, own_actor, table, per_item))}::text[])"


def admits(
    row: object,
    scope: LabelScope,
    *,
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> bool:
    """Whether `scope`'s condition keeps `row`, one row already fetched (a mapping, or an
    object with the columns as attributes): its namespace is a target (for an org-wide
    read, any name but a reserved one) or a readable shadow of one, and it carries no
    entry the request leaves out. A shadow row is readable when the scope holds its label
    set, or, where the shadow's term judges its sets in SQL (`_shadow_term`), when the
    request holds every entry of the row's `input_namespaces` as the term does and its set
    carries no items; a row that carries no entries there (a dependent row) needs its set
    held. With `own_actor` and `table`, a target's shadow row that writer wrote is kept
    too, and `per_item` keeps the rows whose label carries items, as `namespaces_sql`
    keeps them."""
    get = _getter(row)
    namespace = str(get("namespace", "") or "")
    target = naming.target_of(namespace)
    removed = [str(e) for e in get("reach_removed", ()) or ()]
    held = not scope.summary_unread or all(removal_holder(e) in scope.allowed for e in removed)
    if scope.targets is None:
        if naming.is_reserved_name(namespace):
            return False
    elif namespace not in scope.targets:
        # Past the targets only a target's shadow: any other name is its own target.
        if target not in scope.targets:
            return False
        render = _render(per_item, own_actor, table)
        mine = bool(render.writer) and str(get(render.writer, "") or "") == own_actor
        if render.write and mine:
            return held  # the writer's own row, whatever label set it carries
        if not _shadow_admits(get, namespace, scope):
            return False
        label = int(get("label_set_id", 0) or 0)
        if render.mode != Rows.ADMITTED and label in scope.per_item.get(namespace, ()):
            if not (render.mode == Rows.OWN and mine):
                return False
    unheld = scope.unheld.get(target, ())
    return held and not any(e in unheld for e in removed)


def _shadow_admits(get: Callable[..., Any], shadow: str, scope: LabelScope) -> bool:
    """Whether a fetched row of `shadow` is of a label set the scope reads (`admits`). A
    set the term judges in SQL carries no items: its id is that of its entries alone
    (`label_identity`)."""
    ids = scope.shadows.get(shadow, ())
    label = int(get("label_set_id", 0) or 0)
    if label in ids:
        return True
    if scope.admit is None or (len(ids) <= SHADOW_IDS_BOUND_MAX and shadow not in scope.capped):
        return False  # the term binds the ids alone
    entries = [str(e) for e in get("input_namespaces", ()) or ()]
    carries_none = label == label_identity(entries, 0)
    return bool(entries) and carries_none and set_admitted(entries, scope.admit)


def judged_rows[R: Mapping[str, Any]](rows: Sequence[R], *, deleted_column: str) -> list[R]:
    """The rows `admits` judges one key or address by, of its newest row under each name
    it is held under (`naming.key_names`): its live rows, those with no stamp in
    `deleted_column`, else its newest deleted one, the later in `rows` of two at one
    version. A tombstone carries the label of the row it replaced, so a row deleted or
    moved stays hidden from a caller who could not read it, and a live row under the other
    name outranks it."""
    live = [row for row in rows if row.get(deleted_column) is None]
    return live or sorted(rows, key=lambda row: int(row["version"]))[-1:]


def present(namespace: str) -> str:
    """The namespace a reply names for a row served from `namespace`: its target, never
    its shadow."""
    return naming.target_of(namespace)


# What a shadow named as a namespace inside text does not follow: a character a namespace
# name may hold, which makes it part of a longer name, or a `/`, which makes it a segment
# of a key, a URI or a path. And a character that would carry a name on past its suffix.
_NAME_CHAR: Final = r"[A-Za-z0-9_.~/-]"
_NAME_GOES_ON: Final = r"[A-Za-z0-9_-]"
# The fields that hold what a row's writer wrote, sent as stored: its text (a memory value,
# a document's text, title and description) and the clips of it a reply carries (a search
# hit's excerpt or narrowed span, a chunk's heading breadcrumb), and the identifiers it
# chose, by the end of their names (a memory key, a source URI, a path, a tag).
STORED_TEXT_FIELDS: Final = frozenset(
    {"value", "content", "title", "description", "content_excerpt", "excerpt", "span", "section"}
)
STORED_ID_SUFFIXES: Final = ("key", "keys", "uri", "uris", "path", "paths", "tags")


def present_answer(answer: Any, shadows: Collection[str]) -> Any:
    """`answer` (a model, mapping, list or value) as a reply sends it once the request served
    rows of `shadows`: every value or mapping key that names one of them names its target
    instead, and so does every mention inside a text the server composed (the namespace of
    a `memory:` or `knowledge:` reference, a rendered line), but not one inside a key or a
    URI (`_NAME_CHAR`). What a writer wrote is sent as stored (`_as_stored`). The values a
    mapping keyed by namespace held under a target and its shadow are merged (`_merged`).
    Only the containers that change are copied; the stored rows the server keeps are not
    touched, so the read's record and its receipts keep the shadow."""
    named = sorted(s for s in shadows if naming.is_shadow(s))
    if not named:
        return answer
    alternatives = "|".join(re.escape(naming.target_of(s)) for s in named)
    mention = re.compile(
        f"(?<!{_NAME_CHAR})({alternatives}){re.escape(naming.SHADOW_SUFFIX)}(?!{_NAME_GOES_ON})"
    )

    def text(value: str) -> str:
        return mention.sub(r"\1", value) if naming.SHADOW_SUFFIX in value else value

    def field_value(name: Any, value: Any) -> Any:
        return value if _as_stored(name, value) else walk(value)

    def keyed(value: Mapping[Any, Any]) -> Any:
        out: dict[Any, Any] = {}
        changed = False
        for k, v in value.items():
            key = text(k) if isinstance(k, str) else k
            new = field_value(k, v)
            changed = changed or key != k or new is not v
            if key not in out:
                out[key] = new
            elif key == k:  # the target's own entry, met after its shadow's
                out[key] = _merged(new, out[key])
            else:
                out[key] = _merged(out[key], new)
        return out if changed else value

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return text(value)
        if isinstance(value, BaseModel):
            changed = {}
            for name in type(value).model_fields:
                old = getattr(value, name)
                new = field_value(name, old)
                if new is not old:
                    changed[name] = new
            return value.model_copy(update=changed) if changed else value
        if isinstance(value, Mapping):
            return keyed(value)
        if isinstance(value, (list, tuple)):
            parts = [walk(v) for v in value]
            if all(n is o for n, o in zip(parts, value, strict=True)):
                return value
            if hasattr(value, "_fields"):  # a named tuple
                return type(value)(*parts)
            return tuple(parts) if isinstance(value, tuple) else parts
        return value

    return walk(answer)


def _as_stored(name: Any, value: Any) -> bool:
    """Whether `value`, under the field `name`, is what a row's writer wrote: any value of
    a field of `STORED_TEXT_FIELDS`, whatever its shape (a memory's value is any JSON), and
    a text, or a list of texts, of a field whose name ends in one of `STORED_ID_SUFFIXES`."""
    if not isinstance(name, str):
        return False
    if name in STORED_TEXT_FIELDS:
        return True
    if not name.endswith(STORED_ID_SUFFIXES):
        return False
    texts = value if isinstance(value, (list, tuple)) else (value,)
    return all(isinstance(v, str) for v in texts)


def _merged(target: Any, shadow: Any) -> Any:
    """The one value a reply keeps under a key a target and its shadow both held: counts
    added, flags joined, lists joined in order, mappings merged key by key; for any other
    pair (two times, two texts) the target's value, or the shadow's where the target holds
    none."""
    if isinstance(target, bool) and isinstance(shadow, bool):
        return target or shadow
    if type(target) is int and type(shadow) is int:
        return target + shadow
    if isinstance(target, (list, tuple)) and isinstance(shadow, (list, tuple)):
        return [*target, *shadow]
    if isinstance(target, Mapping) and isinstance(shadow, Mapping):
        out = dict(target)
        for k, v in shadow.items():
            out[k] = _merged(out[k], v) if k in out else v
        return out
    return shadow if target is None else target


# The request binding: the platform installs the loader at boot.
Loader = Callable[[str, tuple[str, ...] | None], Awaitable[LabelScope]]
_loader: Loader | None = None


def install(loader: Loader) -> None:
    """Set the loader every `scope` call of this process asks."""
    global _loader
    _loader = loader


def installed() -> bool:
    return _loader is not None


def readiness_check() -> readiness.CheckResult:
    """A process that serves requests has its loader: without one, every read would take
    the plain namespace filter and serve rows whose removal lapsed."""
    return readiness.result(installed(), "the label scope loader is not installed")


async def scope(org: str, targets: Iterable[str] | None) -> LabelScope:
    """The current request's scope over `targets` (None: every namespace of `org`); the
    plain namespace filter when no loader is installed."""
    key = None if targets is None else tuple(sorted(set(targets)))
    if _loader is None:
        return LabelScope(targets=key)
    return await _loader(org, key)


def every_row(*namespaces: str) -> LabelScope:
    """The plain filter of `namespaces`, which leaves out no row of them: what a write reads
    of the rows it decides on, whatever its caller may read, so each rewrite carries the
    row's label columns into its versions and no row is skipped, written over blind or left
    out of a refusal or scrub; and what a read takes where no loader is installed. A read
    that serves rows takes the request's `scope`. Every function that calls it is listed
    with its reason beside the label scope check's exemptions."""
    return LabelScope(targets=tuple(sorted(set(namespaces))))


async def admits_row(org: str, namespace: str, row: object) -> bool:
    """`admits` of `row`, one row a keyed read of `namespace` fetched, under the current
    request's `scope(org, [namespace])`."""
    return admits(row, await scope(org, [namespace]))


async def kept_rows[R](org: str, namespace: str, rows: Iterable[R]) -> list[R]:
    """Those of `rows`, fetched by a keyed read of `namespace`, that `admits` keeps under
    the current request's `scope(org, [namespace])`."""
    held = await scope(org, [namespace])
    return [row for row in rows if admits(row, held)]


async def hides(org: str, namespace: str, row: object) -> bool:
    """Whether `admits_row` leaves out `row`, a row of `namespace` that a write read
    whatever its caller may read; False for no row (None). A read answers such a row as
    missing, so a refusal over it names none of its content, and of the row at most the id
    a write that lands above it answers too."""
    return row is not None and not await admits_row(org, namespace, row)


async def where(
    params: dict[str, Any],
    *,
    org: str,
    targets: Iterable[str] | None,
    column: str = "namespace",
    alias: str = "",
    prefix: str = "ls",
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> str:
    """`namespaces_sql` of the current request's `scope(org, targets)`."""
    return namespaces_sql(
        await scope(org, targets),
        params,
        column=column,
        alias=alias,
        prefix=prefix,
        own_actor=own_actor,
        table=table,
        per_item=per_item,
    )


async def terms(
    params: dict[str, Any],
    *,
    org: str,
    targets: Iterable[str] | None,
    column: str = "namespace",
    alias: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> tuple[str, str]:
    """The whole condition and the names alone of the current request's `scope(org,
    targets)`, as `fill` renders them at `/*label*/` and `/*key*/`: the first
    (`namespaces_sql`) for the labelled rows a statement reads where versions are resolved,
    the second (`key_sql`) for a step before version resolution or a table beside them that
    holds no label column (a ledger, a projection, a link table)."""
    current = await scope(org, targets)
    return (
        namespaces_sql(current, params, column=column, alias=alias, per_item=per_item),
        key_sql(current, params, column=column, alias=alias, per_item=per_item),
    )


async def filled(
    sql: str,
    params: dict[str, Any],
    *,
    org: str,
    targets: Iterable[str] | None,
    per_item: Rows = Rows.ADMITTED,
) -> str:
    """`fill` of the current request's `scope(org, targets)`."""
    return fill(sql, await scope(org, targets), params, per_item=per_item)


async def where_pg(
    args: list[Any],
    *,
    org: str,
    targets: Iterable[str] | None,
    column: str = "namespace",
    row: str = "row",
    alias: str = "",
    own_actor: str = "",
    table: str = "",
    per_item: Rows = Rows.ADMITTED,
) -> str:
    """`pg_namespaces` of the current request's `scope(org, targets)`, each value appended
    to `args` and named by its `$n`."""
    return pg_namespaces(
        await scope(org, targets),
        binder(args),
        column=column,
        row=row,
        alias=alias,
        own_actor=own_actor,
        table=table,
        per_item=per_item,
    )


def binder(args: list[Any]) -> Callable[[Any], str]:
    """The `bind` of `pg_namespaces` for a statement whose values are `args`: it appends
    each value and names it by its `$n`."""

    def bind(value: Any) -> str:
        args.append(value)
        return f"${len(args)}"

    return bind


# --- Content tables that carry no label column, each with its reason ---------------------

_PROMOTED = (
    "a promoted copy of a memory row: promotion copies no row that carries a label or a "
    "removal, so no copy holds derived content"
)
_INDEX_COPY = (
    "a graph index copy of base rows: each candidate is read again on its base row, whose "
    "read applies the label condition, and no shadow is indexed"
)
_DERIVED_FROM_ITEM = (
    "derived from the items it points at or describes; a reader is checked on those items"
)
_CODE = (
    "the code index of a repository and what code ops derive from it: written from the "
    "repository's files and history and read under the repository's own access"
)
_KEYS_OF_ROWS = (
    "keys and identifiers of the rows it points at, no text; a read through it is checked "
    "on those rows"
)
_LEDGER = (
    "a record of calls, runs, jobs and their outcomes for audit, quotas and operators; no "
    "search or fetch serves it as content"
)
_OPERATOR_COPY = "an operator's copy of an org's rows for transfer or restore; no request reads it"
_REPLAY = "a stored answer, replayed only to the caller whose call made it"
_CACHE = "a cache keyed by its input, served only to a call in the same namespace with that input"
_PIPELINE = (
    "derived by Loom's own pipelines (extraction, consolidation, the entity graph, word "
    "statistics) from rows of its own namespace, and read in that namespace"
)
_DOCUMENT_PART = (
    "part of a document's stored form (bytes, parses, anchors, links, marks, drafts, held "
    "values, tables), written with the document and read through it"
)
_SOURCE_STATE = (
    "a source's sync state (listings, statistics, members, uploads, pushes), written by its "
    "sync from the upstream"
)
_CONFIG = (
    "the registry and configuration of namespaces, sources, grants, rules, live "
    "registrations and composite reads, which an admin, the operator's configuration or "
    "the sync writes"
)
_ADMIN_TEXT = (
    "text a namespace's writers or admins write about it (guides, schema checks, suites, "
    "corrections, reviews, learnings); no write stores a read of another namespace there"
)
_TASKS = (
    "work items agents hand one another in a namespace, listed to its members as tasks; no "
    "search or fetch serves them as content"
)
_IDENTITY = "who a person is and what they consented to: identifiers, no content"
_ENTITY_RECORD = (
    "the identity records of a namespace's entity kinds, written only by the source that "
    "owns each key (a catalogue or an identity stream) from its upstream"
)
_LABEL_STATE = (
    "the label entries of the label sets, their item sets and the removal records: "
    "namespace names, subjects, item addresses and rules, read only to decide a label"
)
_RUN_READS = (
    "the namespaces each run read and the people it read as or for: names and subjects, "
    "no content, read only to label the run's writes"
)
_ANSWER_FEEDBACK = (
    "an assistant answer's record and its labels: the answer's hash, the names and item "
    "keys of the namespaces it read, and each labeler's own note; never served as content, "
    "and a namespace erasure deletes every row that names the namespace"
)
_DECISION_SAMPLE = (
    "a namespace admin's decision sample: its rule, and items named by address, revision "
    "and memory key, no text; a reply lists an item only when the reader's label condition "
    "admits its document or the reader's access list admits its copy at its exact address"
)

UNLABELLED_TABLES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "loom.shared": _PROMOTED,
        "loom.shared_versions": _PROMOTED,
        "loom.chunk_vectors": _INDEX_COPY,
        "loom.memory_vectors": _INDEX_COPY,
        # A build's copies before it moves them into the index table; no search reads them.
        "loom.chunk_vectors_staging": _INDEX_COPY,
        "loom.memory_vectors_staging": _INDEX_COPY,
        # Each vector class's graph table and the staging table its build fills.
        **dict.fromkeys(
            (
                "loom.code_hnsw",
                "loom.code_hnsw_staging",
                "loom.conversations_hnsw",
                "loom.conversations_hnsw_staging",
                "loom.entities_hnsw",
                "loom.entities_hnsw_staging",
                "loom.tracker_hnsw",
                "loom.tracker_hnsw_staging",
                "loom.other_hnsw",
                "loom.other_hnsw_staging",
            ),
            _INDEX_COPY,
        ),
        "loom.memory_chunk_vectors": _INDEX_COPY,
        "loom.memory_chunk_vectors_staging": _INDEX_COPY,
        "loom.vector_centroids": (
            "the cluster centres a vector read routes a query by, each the mean of a cluster "
            "of one namespace's coded copy (`loom.chunk_ivf`): a read takes cluster ids from "
            "them and serves none"
        ),
        **dict.fromkeys(
            (
                "loom.link_target_checks",
                "loom.address_alias_owners",
                "loom.document_facet_items",
            ),
            _DERIVED_FROM_ITEM,
        ),
        **dict.fromkeys(
            (
                "loom.code_answers",
                "loom.code_call_sites_unresolved",
                "loom.code_caller_guards",
                "loom.code_chunks",
                "loom.code_chunks_prefix",
                "loom.code_context_packs",
                "loom.code_contract_facets",
                "loom.code_coverage_files",
                "loom.code_coverage_watches",
                "loom.code_doc_stats",
                "loom.code_edges",
                "loom.code_files",
                "loom.code_gh_items",
                "loom.code_index_state",
                "loom.code_paths_batches",
                "loom.code_paths_parts",
                "loom.code_pr_decision_reads",
                "loom.code_pr_history",
                "loom.code_pr_reviews",
                "loom.code_registrations",
                "loom.code_repair_done",
                "loom.code_review_briefs",
                "loom.code_scip_batches",
                "loom.code_scip_parts",
                "loom.code_summaries",
                "loom.code_symbol_ids",
                "loom.code_symbol_names",
                "loom.code_symbol_stats",
                "loom.code_symbols",
                "loom.code_term_df",
                "loom.code_term_freq",
                "loom.code_test_facets",
                "loom.code_test_map",
                "loom.code_unit_risk",
                "loom.code_unit_signal",
                "loom.ontology_code_refs",
            ),
            _CODE,
        ),
        **dict.fromkeys(
            (
                "loom.memory_code_link_queue",
                "loom.memory_event_refs",
                "loom.memory_instruction_refs",
                "loom.memory_belief_sources",
                "loom.memory_chunk_sources",
                "loom.operator_edges",
                "loom.speaker_outside_rows",
            ),
            _KEYS_OF_ROWS,
        ),
        **dict.fromkeys(
            (
                "loom.agent_events",
                "loom.agent_events_private",
                "loom.agent_run_claims",
                "loom.agent_runs",
                "loom.agent_spend_hourly",
                "loom.code_hook_events",
                "loom.code_run_links",
                "loom.code_search_outcome",
                "loom.code_search_trace",
                "loom.compliance_exports",
                "loom.consolidation_runs",
                "loom.delete_version_checks",
                "loom.document_mark_events",
                "loom.erasure_hold_waits",
                "loom.events",
                "loom.knowledge_ingest_cancels",
                "loom.knowledge_ingestions",
                "loom.memory_copy_rule_runs",
                "loom.memory_drops",
                "loom.memory_exposures",
                "loom.memory_extraction_queue",
                "loom.memory_projection_failures",
                "loom.memory_suggestion_jobs",
                "loom.memory_usage_events",
                "loom.memory_webhook_outbox",
                "loom.procedure_runs",
                "loom.read_receipts",
                "loom.read_receipts_private",
                "loom.run_checks",
                "loom.run_intents",
                "loom.run_state",
                "loom.search_misses",
                "loom.search_trace_log",
                "loom.session_outcomes_by_user",
                "loom.stewardship_events",
                "loom.subject_last_seen",
                "loom.task_events",
            ),
            _LEDGER,
        ),
        "loom.tasks": _TASKS,
        **dict.fromkeys(
            (
                "loom.instance_transfers",
                "loom.instance_transfer_parts",
                "loom.instance_transfer_orgs",
            ),
            _OPERATOR_COPY,
        ),
        "loom.idempotency": _REPLAY,
        "loom.live_handles": _REPLAY,
        **dict.fromkeys(
            (
                "loom.llm_response_cache",
                "loom.embedding_cache",
                "loom.code_commit_cache",
                "loom.code_search_memo",
                "loom.memory_ask_precedents",
            ),
            _CACHE,
        ),
        **dict.fromkeys(
            (
                "loom.chunk_term_freq",
                "loom.chunk_terms",
                "loom.conversation_states",
                "loom.decision_proposals",
                "loom.discussion_turns",
                "loom.entity_pairs",
                "loom.knowledge_gaps",
                "loom.memory_categories",
                "loom.memory_change_requests",
                "loom.memory_doc_stats",
                "loom.memory_evidence",
                "loom.memory_record_conflicts",
                "loom.memory_reinforcement",
                "loom.memory_spelling_freq",
                "loom.memory_suggestion_rejections",
                "loom.memory_suggestions",
                "loom.memory_term_freq",
                "loom.memory_user_corrections",
                "loom.query_nodes",
                "loom.session_brief_marks",
                "loom.session_term_freq",
            ),
            _PIPELINE,
        ),
        **dict.fromkeys(
            (
                "loom.blob_uploads",
                "loom.context_blobs",
                "loom.dataset_rows",
                "loom.datasets",
                "loom.document_blobs",
                "loom.document_drafts",
                "loom.document_marks",
                "loom.document_open_marks",
                "loom.document_parses",
                "loom.knowledge_held_items",
            ),
            _DOCUMENT_PART,
        ),
        **dict.fromkeys(
            (
                "loom.knowledge_group_members",
                "loom.knowledge_mirrors",
                "loom.knowledge_source_changes",
                "loom.knowledge_source_kept_items",
                "loom.knowledge_source_listings",
                "loom.knowledge_source_passes",
                "loom.knowledge_source_push",
                "loom.knowledge_source_stats",
                "loom.knowledge_source_unread",
                "loom.knowledge_uploads",
                "loom.knowledge_source_archive_imports",
                "loom.knowledge_catalog_index",
            ),
            _SOURCE_STATE,
        ),
        **dict.fromkeys(
            (
                "loom.chunk_vector_state",
                "loom.code_repo_audience",
                "loom.collections",
                "loom.document_rules",
                "loom.knowledge_composites",
                "loom.knowledge_source_cards",
                "loom.knowledge_source_controls",
                "loom.knowledge_source_rules",
                "loom.knowledge_sources",
                "loom.legal_holds",
                "loom.live_sources",
                "loom.live_specs",
                "loom.memory_copy_rules",
                "loom.memory_vector_state",
                "loom.code_vector_state",
                "loom.conversations_vector_state",
                "loom.entities_vector_state",
                "loom.tracker_vector_state",
                "loom.other_vector_state",
                "loom.namespace_grants",
                "loom.namespace_invites",
                "loom.namespaces",
                "loom.query_history_sources",
                "loom.conflict_allowlist",
                "loom.speaker_suppressions",
            ),
            _CONFIG,
        ),
        **dict.fromkeys(
            (
                "loom.corrections",
                "loom.decision_reviews",
                "loom.knowledge_schema_checks",
                "loom.knowledge_suite_drafts",
                "loom.knowledge_suite_results",
                "loom.knowledge_suites",
                "loom.learnings_queue",
                "loom.learnings_supporters",
                "loom.namespace_guides",
            ),
            _ADMIN_TEXT,
        ),
        "loom.skill_reviews": (
            "a reviewer's approval of one skill revision: its name, revision and file hash, "
            "the reviewer and the time, no text; read only for a revision the skill's own "
            "read served, which applies the label condition"
        ),
        **dict.fromkeys(
            (
                "loom.connected_accounts",
                "loom.delegation_consents",
                "loom.person_aliases",
                "loom.principal_groups",
            ),
            _IDENTITY,
        ),
        "loom.entity_records": _ENTITY_RECORD,
        "loom.label_sets": _LABEL_STATE,
        "loom.label_item_sets": _LABEL_STATE,
        "loom.label_removals": _LABEL_STATE,
        "loom.run_reads": _RUN_READS,
        "loom.answer_feedback": _ANSWER_FEEDBACK,
        "loom.decision_strata": _DECISION_SAMPLE,
    }
)
