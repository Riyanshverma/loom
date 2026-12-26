"""Single source of truth for memory-type classification flags.

Kept as a leaf module (no internal imports) so both handlers and the
search service can read these constants without risking a circular
import. Anywhere that needs to know "is this memory_type searchable /
embedded / queryable by similarity" must import from here.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Memory types memory.search leaves out:
#
#   episodic: session-scoped, replayed by recency not similarity; stored
#             without an embedding.
#   profile:  always-loaded prompt context (agent profile), fetched by
#             exact label. The memory.set write stores no embedding; the
#             embedding worker gives the row one for profile.render and
#             search.query (`profile_search.queue_profile_reembed`), and
#             memory.search still leaves it out so persona text does not
#             crowd its rankings.
#
# Custom taxonomies (observation/decision/... domain-specific types)
# are searchable by default. Add an entry here only when "fetched by
# exact key, never by memory.search" is the explicit design intent.
NON_SEARCHABLE_TYPES: frozenset[str] = frozenset({"episodic", "profile"})

# The `memory.set` advisory for a write of each type memory.search leaves out: an episodic
# row belongs in `semantic` to be recalled, while a profile row has its own readers, so it
# is not told to become a duplicate semantic row.
NOT_SEARCHABLE_ADVISORIES: Mapping[str, str] = {
    "episodic": (
        "not_searchable: memory_type 'episodic' is stored without an embedding, so "
        "memory.search never returns it; memory.get reads it by key. Write 'semantic' for a "
        "memory to recall by search."
    ),
    "profile": (
        "not_searchable: memory.search leaves out memory_type 'profile'; profile.render "
        "and search.query (loom_search over MCP) serve it, and memory.get reads it by key."
    ),
}


# Memory types that ARE embedded (a reflection about a run is worth finding
# by similarity) but stay out of UNFILTERED recall: they are process
# hypotheses — what worked, what failed, what to try — not facts about the
# world, and an answer synthesized from them would present a lesson as a
# claim. Reach them explicitly with memory_type="reflection".
HIDDEN_FROM_UNFILTERED_SEARCH: frozenset[str] = frozenset({"reflection"})

# A definition names a term: nothing judges it against a row under another key (`MRR`
# is not a revision of `ARR`), and its namespace-wide row is revised only by its own write.
DEFINITION = "definition"

# The four kinds of development knowledge (`record_kinds`): a row of one is served with its
# kind and state, and is identified by its key.
KIND_TYPES: frozenset[str] = frozenset({"requirement", "hypothesis", "experiment", "decision"})

# A statement an answer cited, kept by the live plane under a key naming its source, its
# shape and the answer (`server.live.domain.proven`): two runs of one shape are two records.
PROVEN_QUERY = "proven_query"

# Types whose rows are identified by their key, not their text: a decision's key is
# its category + scenario, so two rows under different keys are two rows however
# alike they read.
KEY_IDENTIFIED_TYPES: frozenset[str] = KIND_TYPES | {DEFINITION, PROVEN_QUERY}

# Types judged against no row under another key: a definition names a term, a proven
# query is one answer's statement, and a requirement, hypothesis or experiment contradicts
# another row only through a `contradicts` link. Templated experiment runs and competing
# hypotheses read alike, and an automatic verdict on them would flag or retire rows nobody
# asked to change.
JUDGED_ALONE_TYPES: frozenset[str] = KEY_IDENTIFIED_TYPES - {"decision"}


def _row_field(row: Any, name: str) -> Any:
    return row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)


def is_definition(row: Any) -> bool:
    """Whether `row` (a mapping or a memory row) is a definition."""
    return bool(_row_field(row, "memory_type") == DEFINITION)  # the field is Any


def judged_alone(row: Any) -> bool:
    """Whether `row` (a mapping or a memory row) is of a JUDGED_ALONE_TYPES type: no write
    verdict, flag, fold or automatic retirement judges it against a row under another key."""
    return _row_field(row, "memory_type") in JUDGED_ALONE_TYPES


def is_namespace_definition(row: Any) -> bool:
    """Whether `row` (a mapping or a memory row) is a definition's namespace-wide row:
    agent, user and session all `'-'`, or stored empty, as `server.core.naming.named`
    reads them."""
    return is_definition(row) and all(
        (_row_field(row, c) or "-") == "-" for c in ("agent", "user_id", "session_id")
    )


def excluded_from_unfiltered_search() -> list[str]:
    """Every type an unfiltered memory.search / memory.ask leaves out:
    the non-searchable set plus the hidden-by-default set."""
    return sorted(NON_SEARCHABLE_TYPES | HIDDEN_FROM_UNFILTERED_SEARCH)


def is_embedded(memory_type: str, sensitivity: str = "") -> bool:
    """True iff a row of this type AND sensitivity gets an embedding row.

    A 'high' sensitivity row never does: the absence of the
    embedding row is what keeps a high row out of every search leg —
    vector, lexical and graph seed all read loom.memory_embeddings — without
    a WHERE every search leg would have to carry."""
    return is_searchable_type(memory_type) and (sensitivity or "") != "high"


def is_searchable_type(memory_type: str) -> bool:
    """True iff this memory_type gets an embedding row on write AND
    is allowed to appear in unfiltered memory.search results."""
    return memory_type not in NON_SEARCHABLE_TYPES
