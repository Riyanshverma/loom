"""A namespace's vector search method per vector class and scope, as its admin chooses
it: the scopes each class takes, the refusals, the reason sentences every surface
prints, and what a viewer of the status may see.

A set names one of the four methods, `brute_force` (the class's scan method, named in
the reply) or `default` (the scope's override cleared, so it reads the class default
and follows a later change of it). A scope is `''` (the whole namespace) for every
class, or `agent:<agent>` for conversations.

Every sentence a surface prints as it arrives names methods in plain words
(`METHOD_WORDS`) and durations in one unit (`duration_text`), so no server text carries
a method id or raw seconds. A refusal names the caller's own scope and figures only,
and of a budget only the setting it would pass: the budget's remainder is other orgs'
data.

Fail closed: a fact that could not be read (a ClickHouse replica's version, the vector
index memory budget) refuses `hnsw`.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any, Final, Literal, NamedTuple

from server.core.vectors.index import domain as vi
from server.core.vectors.index.classes import Method, VectorClass
from server.settings import (
    VECTOR_BUDGET_SETTING,
    VECTOR_BUILDS_SETTING,
    VECTOR_MIN_CHUNKS_SETTING,
    VECTOR_ORG_BUILDS_SETTING,
    VECTOR_ORG_SHARE_SETTING,
)

RequestedMethod = Literal["exact", "codes_first", "hnsw", "ivf", "brute_force", "default"]
# The warnings a dry run or a scope's status gives; a change that adds one widens this.
WarningCode = Literal[
    "below_min_size",
    "budget_share",
    "org_share",
    "part_budget",
    "scoped_graph",
    "cold_load",
    "no_reference",
    "one_cluster",
    "default_not_built",
    "index_rows_expire",
    "kept_by_upgrade",
]

# How every sentence names a method: the dashboard's short method labels.
METHOD_WORDS: Final[Mapping[str, str]] = {
    "exact": "exact scan",
    "codes_first": "compressed scan",
    "hnsw": "HNSW",
    "ivf": "IVF",
}

# A conversations scope of one agent. Its characters are those a slot name may hold.
AGENT_SCOPE: Final = re.compile(r"agent:[A-Za-z0-9_.:-]{1,128}")
_AGENT_PREFIX: Final = "agent:"
# The scopes each class takes, as the invalid-scope sentence lists them.
_SCOPES_TAKEN: Final[Mapping[VectorClass, str]] = {
    "documents": "'' (the whole namespace)",
    "memory": "'' (the whole namespace)",
    "code": "'' (the whole namespace)",
    "conversations": "'' (the whole namespace) or agent:<agent>",
    "entities": "'' (the whole namespace)",
    "tracker": "'' (the whole namespace)",
    "other": "'' (the whole namespace)",
}

# Refusals of a set, raised before any write.
INVALID_SCOPE: Final = "{scope} is not a scope of the {cls} class, which takes {scopes}."
METHOD_UNAVAILABLE: Final = "The {cls} class cannot use {method} yet."
# An agent's conversations are a partition of the namespace's conversation graph, which
# one build fills for every agent at once: the graph is set for the whole namespace.
AGENT_GRAPH: Final = (
    "An agent's conversations are read from the namespace's HNSW graph, which holds every "
    "agent's. Set HNSW for the whole namespace (scope ''); an agent's scope takes a scan."
)
BUDGET_EXCEEDED: Final = (
    "This build needs {size} of loaded memory, past the deployment's index memory "
    f"budget ({VECTOR_BUDGET_SETTING}). Ask a platform admin to raise it, or move another "
    "scope off a graph."
)
SWITCHED_OFF: Final = (
    "Graph and cluster indexes are switched off on this deployment "
    f"({VECTOR_BUDGET_SETTING} is 0). Ask a platform admin to turn them back on."
)
ORG_SHARE_EXCEEDED: Final = (
    "Your organization would use {percent}% of its share of loaded memory "
    f"({VECTOR_ORG_SHARE_SETTING} is {{share}}). Ask a platform admin to raise it, or "
    "move another of your scopes off a graph."
)

# The deployment states that refuse a graph (`not_eligible`).
VERSION_UNREAD: Final = "The version of every ClickHouse replica could not be read."
RESERVED: Final = (
    "This namespace is an access mirror or a code store, which Loom keeps for its own "
    "rows. It takes no graph or cluster index."
)
BUDGET_UNREAD: Final = "The vector index memory budget could not be read."

# The reasons a scope's status can carry besides the read path's skip words.
REASON_ERASURE: Final = "erasure"
REASON_FLEET: Final = "fleet_upgrading"
REASON_DISABLED: Final = "disabled"
REASON_ONE_CLUSTER: Final = "one_cluster"
REASON_DEFAULT_NOT_BUILT: Final = "default_not_built"
REASON_DELETES_PENDING: Final = "deletes_pending"
# A documents whole-namespace scope that follows the class default, a graph, with no
# build asked for: below the graph minimum (the read path's `below_min_size`), or past
# it while a source of the namespace has not completed its first full listing or while
# its graph would pass the memory budget or the org's share of it.
REASON_BELOW_MIN: Final = vi.SKIP_BELOW_MIN
REASON_BACKFILL_PENDING: Final = "backfill_pending"
REASON_OVER_BUDGET: Final = "over_budget"
# The warning of a scope the upgrade kept on its scan although it holds the graph
# minimum's chunks: its class default would serve it a graph.
KEPT_BY_UPGRADE: Final = "kept_by_upgrade"
# A ready graph that a ClickHouse replica has not loaded, or read too slowly: the read
# path's `cold`.
REASON_WARMING: Final = "warming"

# An `ivf` scope read as one cluster, with `{rows}` the rows it waits for: the status
# names the setting beside them, a dry run's warning carries it apart.
ONE_CLUSTER: Final = "Read as one cluster until it holds {rows}; it clusters then on its own."
# The start of a failed `ivf` build's sentence for its unapplied deletes.
_DELETES_LEFT: Final = (
    "ClickHouse left the deletes of the rows the build moved into their clusters "
    "unapplied for an hour (system.mutations says why); "
)

# One sentence for each reason a scope's status carries, and for each warning it carries
# besides. Placeholders: `{serving}`, `{configured}`, `{default}` (methods, through
# METHOD_WORDS; `{default}` the class default), `{limit}` (the setting that queues or
# holds a build), `{recall}` and `{floor}` (a recall check's figure and the bar it
# missed), `{rows}` and `{setting}` (a class's scan threshold and its setting),
# `{deletes}` (the deletes an `ivf` build waits for ClickHouse to apply).
DETAIL: Final[Mapping[str, str]] = {
    vi.SKIP_BUILDING: (
        "The graph is being built; {serving} serves until it passes its recall check."
    ),
    vi.SKIP_MERGING: (
        "ClickHouse is merging the graph's parts; {serving} serves until the graphs are built."
    ),
    vi.SKIP_PAGE_SIZE: (
        "A search that sets only its query asks for more candidates than ClickHouse "
        "searches a graph for, because of the deployment's reranker head "
        "(knowledge_search_rerank_top); {serving} serves it. A search that takes no "
        "reranker can use a ready graph."
    ),
    vi.SKIP_FILTERED: (
        "A search of this namespace leaves out rows its graph cannot filter: a source not "
        "verified within the withhold bound, a source whose state could not be read, a "
        "source set to withhold that is past its deletion bound, or rows the caller does "
        "not read; {serving} serves until its worker verifies the source, a full listing "
        "brings the deletion clock within its bound, or no row is left out."
    ),
    vi.SKIP_UNVERIFIED: (
        "The graph has not been verified in the last ten minutes; {serving} serves until "
        "the index worker verifies it."
    ),
    REASON_WARMING: (
        "A ClickHouse replica has not loaded the graph since it started, has dropped it "
        "from its cache, or read it too slowly; {serving} serves until the index worker "
        "finds it loaded on every replica."
    ),
    REASON_ERASURE: (
        "An erasure is removing vectors from the graph; {serving} serves until the graph "
        "is built again when the erasure ends."
    ),
    REASON_FLEET: (
        "A server that does not write graph rows is running or stopped recently; "
        "{serving} serves until every server runs this release and the graph is built again."
    ),
    vi.RECALL_CHECK_FAILED: (
        "The recall check measured {recall} (needs {floor}); {serving} keeps serving."
    ),
    vi.MATERIALIZE_FAILED: (
        "ClickHouse could not build the graph: the mutation that builds it was killed or "
        "still failed an hour after it was created (system.mutations says why); {serving} "
        "keeps serving. Setting {configured} again builds the graph again."
    ),
    vi.DELETES_UNAPPLIED: _DELETES_LEFT + "{serving} keeps serving.",
    vi.QUEUED: (
        "The build waits for a free slot under {limit}. It starts on its own, oldest "
        "first; {serving} serves until it is ready."
    ),
    vi.HELD: (
        "The build is held: its loaded bytes would pass {limit}; {serving} serves until "
        "memory is freed or the limit is raised."
    ),
    REASON_DISABLED: (
        "Graph and cluster indexes are switched off on this deployment "
        f"({VECTOR_BUDGET_SETTING} is 0); {{serving}} serves."
    ),
    REASON_ONE_CLUSTER: ONE_CLUSTER.format(rows="{rows} rows ({setting})"),
    REASON_DEFAULT_NOT_BUILT: (
        "No build begins for a scope that follows the class default, {configured}; "
        "{serving} serves until {configured} is set for it."
    ),
    REASON_BELOW_MIN: (
        "This namespace holds fewer chunks than a graph pays off from "
        f"({VECTOR_MIN_CHUNKS_SETTING}); {{serving}} serves, and the graph is built on "
        "its own once the namespace passes that size."
    ),
    REASON_BACKFILL_PENDING: (
        f"This namespace is past the graph minimum ({VECTOR_MIN_CHUNKS_SETTING}); "
        "{serving} serves until each of its sources has completed its first full "
        "listing, and the graph is built on its own then."
    ),
    REASON_OVER_BUDGET: (
        f"This namespace is past the graph minimum ({VECTOR_MIN_CHUNKS_SETTING}), and its "
        f"graph would pass {VECTOR_BUDGET_SETTING} or {VECTOR_ORG_SHARE_SETTING}; "
        "{serving} serves, and the graph is built on its own once it fits."
    ),
    REASON_DELETES_PENDING: (
        "The build waits for ClickHouse to apply {deletes} deletes of the rows it moved "
        "into their clusters."
    ),
    KEPT_BY_UPGRADE: (
        "Kept on {configured} by the upgrade although past the minimum size; choose the "
        "class default ({default}) to adopt it."
    ),
    "not_built": "The graph is not built; {serving} serves until it is.",
    "moving": (
        "The index worker checks the recall of {configured} on this namespace before "
        "searches move to it; {serving} serves until it passes."
    ),
    "failed": "The build failed; {serving} keeps serving.",
    "method_not_served": "This release cannot serve {configured} for this class; {serving} serves.",
    "unknown_method": ("The stored method is one this release does not know; {serving} serves."),
    "state_unread": "The method could not be read; {serving} serves.",
}
# Why an `ivf` build failed, by the reason its `build` row names, then what its searches
# read meanwhile (`{read}`, `ivf_read`).
IVF_FAILED: Final[Mapping[str, str]] = {
    vi.RECALL_CHECK_FAILED: (
        "The clusters' recall check measured {recall} (needs {floor}); searches read {read}."
    ),
    vi.DELETES_UNAPPLIED: _DELETES_LEFT + "searches read {read}.",
}
# A queued build that names no setting: the set wrote it, and the next pass of the
# index worker begins it or names the slot it waits for.
QUEUED_FOR_PASS: Final = (
    "The build is queued for the index worker's next pass; {serving} serves until it is ready."
)
# A held build whose row names no setting: one the release before this one wrote as
# failed for the index cache.
HELD_UNNAMED: Final = (
    "The build is held: its loaded bytes would pass the vector index memory budget; "
    "{serving} serves until memory is freed or the budget is raised."
)
# A held build whose graphs fit again, behind a bound on the builds in flight: it filled
# its staging table, and waits to build its graphs there or to check their recall.
HELD_FOR_SLOT: Final = (
    "The build's graphs fit the vector index memory budget, and it waits for a free slot "
    "under {limit} to build them or check their recall; {serving} serves until it is ready."
)
_SLOT_SETTINGS: Final = frozenset({VECTOR_BUILDS_SETTING, VECTOR_ORG_BUILDS_SETTING})
_METHOD_KEYS: Final = ("serving", "configured", "default")


def words(method: str) -> str:
    """A method as a sentence names it; an id this release does not know, as it is."""
    return METHOD_WORDS.get(method, method)


class _Facts(dict[str, Any]):
    """A sentence's facts; one the caller did not give reads as ''."""

    def __missing__(self, key: str) -> str:
        return ""


def ivf_read(generation: int) -> str:
    """What the searches of an `ivf` scope read: the clusters of its serving generation,
    or at generation 0 its coded copy as one cluster."""
    return (
        f"the clusters of generation {generation:,}"
        if generation
        else "its coded copy as one cluster"
    )


def detail(reason: str, **facts: Any) -> str:
    """The sentence of `reason` formatted with the scope's `facts`, each method through
    METHOD_WORDS; '' for no reason, or one with no sentence. A failed `ivf` build's
    sentence (`read` given) also says what its searches read."""
    limit = str(facts.get("limit") or "")
    if reason in IVF_FAILED and facts.get("read"):
        template = IVF_FAILED[reason]
    elif reason == vi.QUEUED and not limit:
        template = QUEUED_FOR_PASS
    elif reason == vi.HELD and not limit:
        template = HELD_UNNAMED
    elif reason == vi.HELD and limit in _SLOT_SETTINGS:
        template = HELD_FOR_SLOT
    else:
        template = DETAIL.get(reason, "")
    named = {k: words(str(facts.get(k) or "")) for k in _METHOD_KEYS}
    return template.format_map(_Facts({**facts, **named, "limit": limit}))


def valid_scope(cls: VectorClass, scope: str) -> bool:
    """Whether `scope` is a scope of `cls`: `''` for every class, and `agent:<agent>`
    for conversations."""
    return scope == "" or (cls == "conversations" and AGENT_SCOPE.fullmatch(scope) is not None)


def invalid_scope(cls: VectorClass, scope: str) -> str:
    return INVALID_SCOPE.format(scope=scope, cls=cls, scopes=_SCOPES_TAKEN[cls])


def unavailable(cls: VectorClass, method: Method) -> str:
    return METHOD_UNAVAILABLE.format(cls=cls, method=words(method))


def agent_graph(scope: str, requested: str) -> str:
    """The refusal of `hnsw` asked for an agent's scope (`AGENT_GRAPH`): no build fills
    one agent's partition alone, so the scope would wait for a graph forever; '' for any
    other scope or method."""
    return AGENT_GRAPH if requested == vi.HNSW and scope.startswith(_AGENT_PREFIX) else ""


def resolve(requested: RequestedMethod, *, scan: Method, default: Method) -> Method:
    """The method a set asks for: `brute_force` is the class's scan method, `default`
    the class default."""
    if requested == vi.BRUTE_FORCE:
        return scan
    if requested == vi.DEFAULT:
        return default
    return requested


def budget_refusal(
    limit: str, *, switched_off: bool, need: int, percent: float, share: float
) -> tuple[str, str]:
    """The `reason` and the sentence of a graph or router past `limit`, the budget
    setting it would pass: the switched-off budget, the deployment's budget (with the
    scope's own `need` only), or the org's share (`percent` of it after the change)."""
    if limit == VECTOR_ORG_SHARE_SETTING:
        return "org_share_exceeded", ORG_SHARE_EXCEEDED.format(
            percent=f"{percent:.0f}", share=f"{share:g}"
        )
    if switched_off:
        return "budget_exceeded", SWITCHED_OFF
    return "budget_exceeded", BUDGET_EXCEEDED.format(size=size(need))


def size(count: int) -> str:
    """A byte count as a person reads it: `1.3 GiB`."""
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def duration_text(seconds: float) -> str:
    """A duration in one unit, rounded: `45 s`, `12 min`, `4 h`, `7 days`."""
    whole = max(0, round(seconds))
    if whole < 60:
        return f"{whole} s"
    if (minutes := round(whole / 60)) < 60:
        return f"{minutes} min"
    if (hours := round(whole / 3600)) < 24:
        return f"{hours} h"
    days = round(whole / 86400)
    return f"{days} day" if days == 1 else f"{days} days"


def progress(done: int, total: int) -> int | None:
    """Whole percent of `done` over `total`, rounded down and at most 99, as the copy's
    figure is: what is left to do may grow while it runs. None with nothing to do."""
    if total <= 0:
        return None
    return min(99, max(0, done) * 100 // total)


class Facts(NamedTuple):
    """The deployment states that decide whether a graph or cluster index may be set
    for a namespace. None is a fact that could not be read."""

    # An access mirror's or a code store's name, which Loom keeps for its own rows: a
    # mirror's searches carry each reader's access term, a filter the plan cannot count
    # before the read.
    namespace_is_reserved: bool
    # The oldest version among ClickHouse's replicas, and the refusal Loom's floor gives
    # it ('' when admitted): a replica below the floor may have joined since the server
    # started.
    clickhouse_version: str | None
    clickhouse_refusal: str
    # Whether the vector index memory budget could be read.
    budget_read: bool


def refusal(facts: Facts, method: Method) -> str:
    """Why `method` may not be set for a namespace whatever its size, as one
    sentence; '' when it may. A scan is never refused. `hnsw`: the ClickHouse release,
    a reserved name, an unread budget, in that order. `ivf`: a reserved name, then an
    unread budget. A graph in place is none: the move keeps it serving until its check
    passes, and the index build drops it then. A budget or share the change would pass
    depends on the change, so it is no refusal here: the set answers it."""
    if method == vi.HNSW:
        if facts.clickhouse_version is None:
            return VERSION_UNREAD
        if facts.clickhouse_refusal:
            return facts.clickhouse_refusal
    if method in (vi.HNSW, vi.IVF):
        if facts.namespace_is_reserved:
            return RESERVED
        if not facts.budget_read:
            return BUDGET_UNREAD
    return ""


def _failed(index: vi.IndexState) -> bool:
    """Whether the build row says the build of the newest reset failed its own check."""
    return (
        index.build == vi.FAILED and index.detail.get("reset") == index.reset and not index.held()
    )


def _held(index: vi.IndexState) -> bool:
    """Whether the build row says the build of the newest reset is held for the memory
    budget. A held row of an older reset is begun again by the next pass."""
    return index.held() and index.detail.get("reset") == index.reset


def failed_reason(index: vi.IndexState) -> str:
    """Why the build of the newest reset failed, as its row names it, one of
    `vi.GRAPH_FAIL_REASONS`; '' when it did not fail or names none of them."""
    reason = str(index.detail.get("reason") or "")
    return reason if _failed(index) and reason in vi.GRAPH_FAIL_REASONS else ""


def rebuild_reason(index: vi.IndexState) -> str:
    """Why a rebuild whose searches still read the graph it is to replace has not
    replaced it: held for the memory budget (`vi.HELD`), or failed (`failed_reason`);
    '' while it is under way."""
    return vi.HELD if _held(index) else failed_reason(index)


def graph_ready(index: vi.IndexState, *, model: str, width: int) -> bool:
    """Whether the build row says the graph of the newest reset, `model` and `width` is
    built: the graph a search reads."""
    return index.build == vi.READY and index.names(model=model, width=width)


def not_serving(
    index: vi.IndexState, skip: str, *, disabled: bool, fleet_ready: bool, below_age_ms: int | None
) -> str:
    """Why a search of a documents namespace whose stored method is `hnsw` that sets
    only its query does not read the graph, as one reason word; '' when it does. `skip`
    is the read path's answer for such a search ('' when it reads the graph), and
    `below_age_ms` the age of the newest beat of a process below the state table's
    migration, None when unread."""
    if disabled:
        return REASON_DISABLED
    if not skip:
        return ""
    if index.reset_pending:
        return REASON_ERASURE
    if _held(index):
        return vi.HELD
    if index.build == vi.QUEUED:
        # A queued row names no reset: it waits for a slot whichever reset is newest.
        return vi.QUEUED
    if _failed(index):
        return failed_reason(index) or vi.SKIP_BUILDING
    if not fleet_ready or (
        index.build == vi.READY and below_age_ms is not None and index.build_age_ms >= below_age_ms
    ):
        return REASON_FLEET
    if skip in (vi.SKIP_PAGE_SIZE, vi.SKIP_FILTERED, vi.SKIP_MERGING):
        # The plan's words for a ready, verified graph whose search asks for more
        # candidates than the ceiling, of a namespace that holds a withheld source, or
        # whose parts rescore too many rows. The status plans with no caller's removals.
        return skip
    if skip == vi.SKIP_COLD:
        return REASON_WARMING
    if skip in (vi.SKIP_UNVERIFIED, vi.SKIP_FAILED):
        return vi.SKIP_UNVERIFIED
    return vi.SKIP_BUILDING


def memory_share(limit: int, share: float, org: int) -> float | None:
    """The org's loaded bytes `org` over its allowance, `share` of the memory budget
    `limit`; None at budget 0, which switches every graph and router off."""
    allowance = share * limit
    return org / allowance if allowance else None


# --- What a viewer of the status sees ---

# The scope fields a viewer reads on every scope, besides the scope's id and label.
VIEWER_FIELDS: Final = frozenset(
    {
        "configured",
        "serving",
        "phase",
        "source",
        "reason",
        "detail",
        "progress",
        "recall",
        "warnings",
    }
)
# The sizes a viewer reads besides on documents' whole-namespace scope alone: the
# namespace's own document vectors, which its readers already count, and whether each
# replica holds its graph, by the replica's place (`ReplicaWarmth.replica`).
WHOLE_DOCUMENTS_FIELDS: Final = frozenset(
    {
        "rows",
        "indexed_rows",
        "dead_share",
        "memory_bytes",
        "memory_counted_by",
        "storage_bytes",
        "clusters",
        "ivf",
        "replicas",
    }
)
# The `ivf` block's fields a viewer never reads, at the value it reads in their place.
IVF_ADMIN_ONLY: Final[Mapping[str, Any]] = {"band": 0, "band_held_by": ""}
_IDENTITY: Final = frozenset({"scope", "label"})


def redact(
    scope: Mapping[str, Any], *, whole_documents: bool, defaults: Mapping[str, Any]
) -> dict[str, Any]:
    """A scope's status as a viewer reads it: every field at its default (`defaults`,
    by field; None for a field with none) but the scope's id, its label and
    VIEWER_FIELDS, and on documents' whole-namespace scope WHOLE_DOCUMENTS_FIELDS too,
    with the `ivf` block's band left out. A field a later change adds is hidden until
    it is named here."""
    kept = VIEWER_FIELDS | _IDENTITY | (WHOLE_DOCUMENTS_FIELDS if whole_documents else set())
    out = {k: (v if k in kept else defaults.get(k)) for k, v in scope.items()}
    if isinstance(block := out.get("ivf"), Mapping):
        out["ivf"] = {**block, **IVF_ADMIN_ONLY}
    return out


def agent_labels(scopes: Iterable[str], *, key: bytes) -> dict[str, str]:
    """`agent#1`, `agent#2`, ... for each `agent:` scope, numbered and listed in the order
    of a hash of the agent id keyed by `key`: a viewer reads no agent id and no order of
    them, and each scope keeps a label of its own. `#` is in no scope a set accepts."""
    agents = sorted(
        {s for s in scopes if s.startswith(_AGENT_PREFIX)},
        key=lambda s: hashlib.blake2b(s.encode(), key=key[:64], digest_size=8).digest(),
    )
    return {s: f"agent#{n}" for n, s in enumerate(agents, start=1)}
