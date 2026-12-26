"""The ClickHouse statements of the decision purge (`server/memory/app/decision_purge.py`):
every version and copy of the extractor's decisions, under every `memory_id` a key ever
held, removed when the document they were mined from is removed for privacy, and for a
provider's terms those of the rows any writer derived from such a decision.

What a statement binds decides whose rows it reaches. Most name the group's identity
(agent, user and session; the extractor's is `lineage.EXTRACTOR_AGENT` with `'-'` and
`'-'`) and its literal keys, or every id the purge read for them, so a repeat is a no-op.
A few tables name less of a writer: a long value's chunks, the reinforcement and entity
vector rows go by agent, user and key, a transcript chunk's links and a procedure's runs
by agent, session and key, each only at a key no row the caller keeps shares those
columns at (`kept`). The tables that name no writer go by key: the key links and graph
rows only for the keys no other identity holds live, the cached answers and precedents
citing a key, and in the derived purge the learning candidates and suggestions of a key
it takes whole (no row it keeps is there). Such a key also loses every procedure run, as
a procedure's own delete takes its key's ledger. So the extractor's purge takes no row of
another writer, and the derived purge none outside the rows it was given and their keys.
`loom.memory_versions`, `entity_edge_rows` and `entity_triple_rows` carry projections, so
they take a mutation (`ALTER TABLE ... DELETE`, `send_mutations`): sent only for what the
table still holds of the rows and while it has no unfinished mutation, one statement a
table for a group's rows or for a derived call's rows of every writer (what one form field
holds; a later call sends the rest), never waited for; `residue` says when they are done.
Every other table takes a lightweight delete waited for on every replica. Every read
decides what goes or whether it is gone: sequential, with the condition cache off.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal, NamedTuple

from server.core import ch_params
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import as_aware_utc
from server.core.hashing import hash_text
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexSpec
from server.memory.domain.decision_people import key_tags
from server.memory.domain.decision_schema import REF_FIELDS, SCRUBBED_FIELDS
from server.memory.domain.delete_marks import CASCADE_PRIVACY_TRACE
from server.memory.domain.lineage import CASCADE_ACTOR, EXTRACTOR_AGENT, MemoryKey
from server.memory.domain.search_types import SHARED_AGENT
from server.memory.domain.set_chunk_session import set_chunk_session_id
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store.record_rewrites import SIDES, conflict_holds, ref_field_holds, ref_holds
from server.memory.store.rows import IdentityKey, KeyInNamespace, key_in_namespace

# A writer's identity in a namespace: (agent, user_id, session_id).
Identity = tuple[str, str, str]
EXTRACTOR: Final[Identity] = (EXTRACTOR_AGENT, "-", "-")
# The promoted row at a key (`loom.shared`), whose vectors carry this identity.
SHARED: Final[Identity] = (SHARED_AGENT, "-", "-")


def writer_of(ident: IdentityKey) -> Identity:
    """The row's writer in its namespace: (agent, user_id, session_id)."""
    return ident[2:5]


def key_of(ident: IdentityKey) -> str:
    """The row's memory_key."""
    return ident[5]


def writer_key_of(ident: IdentityKey) -> KeyInNamespace:
    """The row within its namespace: (agent, user_id, session_id, memory_key)."""
    return ident[2:]


class Held(NamedTuple):
    """One writer's rows at a key as the derived purge finds them: the time of its last
    write that is no other hand's delete (UTC; `UNIX_EPOCH` when none is), and its newest
    version's `memory_id` ('' for the promoted row, whose own id is no memory row's)."""

    written_at: datetime
    memory_id: str


# Every table that holds an extractor decision's text, a copy of it, or what opens it,
# and how the purge removes it (tests/unit/test_decision_purge_coverage.py).
DECISION_PURGE_TABLES: Final = {
    "pg:loom.memory_current": "heads, in delete_pg_memory_keys",
    # pinned to pg_followers.delete_deliveries_sql in tests/unit/test_pg_authority.py
    "pg:loom.memory_deliveries": "the deliveries of the ids' revisions, in delete_pg_memory_keys",
    # by pg_followers.UNMARKED_CTE, checked in tests/integration/test_decision_purge.py
    "pg:loom.memory_unconfirmed": "the deleted revisions' markers, in delete_pg_memory_keys",
    "pg:loom.memory_usage_counters": "usage counters of the ids",
    # pinned equal to pg_followers.FOLLOWERS in tests/unit/test_pg_authority.py
    "pg:loom.memory_journal": "journal rows of the ids, in delete_pg_memory_keys",
    "pg:loom.memory_vector_stage": "staged vectors of the ids, in delete_pg_memory_keys",
    "pg:loom.memory_redactions": "redaction rows of the ids, in delete_pg_memory_keys",
    # pinned to pg_followers.DELETE_CONTENT_KEYS_SQL in tests/unit/test_pg_authority.py
    "pg:loom.content_keys": (
        "the ids' content keys, in delete_pg_memory_keys; unreadable once the org's next"
        " retirement deletes the wrap they sit under, which no edge waits for"
    ),
    "pg:loom.records": "the extractor's decision heads of the keys, under each key's record lock",
    "pg:loom.record_fields": "the heads' field rows (ON DELETE CASCADE)",
    "pg:loom.jobs": (
        "a transfer payload's copy of an id, and a record.publish payload's rows of the record"
        " ids, scrubbed (jobs.scrub_memories)"
    ),
    "loom.memory_embeddings": "lightweight delete by identity and key, then the vectors request",
    "loom.memory_vectors": (
        "request_purge_within or request_purge(MEMORY_INDEX), by `vectors`: a purge rebuild"
        " drops the copies"
    ),
    "loom.memory_vectors_staging": (
        "the same purge rebuild drops a build's staging copies before it fills them again"
    ),
    "loom.memory_chunk_vectors": (
        "request_purge(MEMORY_CHUNK_INDEX), by `vectors`, after the chunks' delete: a purge"
        " rebuild drops the copies"
    ),
    "loom.memory_chunk_vectors_staging": (
        "the same purge rebuild drops a build's staging copies before it fills them again"
    ),
    "loom.memory_records": "the extractor identity's records of the keys",
    "loom.memory_record_versions": "the same, every version",
    "loom.memory_record_fields": "by the record ids read first",
    "loom.memory_record_conflicts": "conflicts naming the ids",
    "loom.memory_chunks": (
        "a long value's chunks: its memory.set session and parent key, by agent and user"
    ),
    "loom.memory_doc_stats": "lexical statistics, by identity and key",
    "loom.memory_reinforcement": "reinforcement rows, by agent, user and key",
    "loom.entity_type_rows": "entity type rows, by memory_id",
    "loom.entity_edge_rows": "ALTER TABLE ... DELETE by memory_id (projection by_fact)",
    "loom.entity_triple_rows": "ALTER TABLE ... DELETE by memory_id (projection by_fact)",
    "loom.entity_edge_memories": "key links, only for keys no other live row holds",
    "loom.entity_triple_memories": "key links, as entity_edge_memories",
    "loom.entity_edges": "edges every link of which was a purged key (graph_owned_only, by hash)",
    "loom.entity_triples": (
        "triples every link of which was a purged key (graph_owned_only, by hash)"
    ),
    "loom.entity_vectors": "by the extractor identity and key",
    "loom.entity_canonical_map": (
        "every map row naming a name only the purged rows held, a mention of one mapped as"
        " itself first (names_held, then entity_names.prune_names), before any of those rows"
        " goes and again after"
    ),
    "loom.entity_name_keys": "the blocking keys of those names, in prune_names",
    "loom.entity_degree": "the degree rows of those names, in prune_names",
    "loom.entity_decisions": "the one-time pass's entries naming those names, in prune_names",
    "loom.memory_categories": "key links, as entity_edge_memories",
    "loom.derived_facts": "key links, as entity_edge_memories",
    "loom.memory_code_links": "code links, by memory_id",
    "loom.memory_event_refs": "event references, by memory_id",
    "loom.memory_change_requests": "what agents asked to change on the ids, by memory_id",
    "loom.memory_instruction_refs": "instruction references, by memory_id",
    "loom.memory_belief_sources": "belief sources, by memory_id",
    "loom.code_answers": "cached answers whose memory_keys name a purged key",
    "loom.memory_ask_precedents": "precedents citing a purged key",
    "loom.memory_versions": (
        "ALTER TABLE ... DELETE by identity and key (projection by_key); never awaited;"
        " residue-checked before the edges"
    ),
    "loom.decision_proposals": "every version of the keys' proposals, by identity and key",
    "loom.decision_reviews": (
        "review records of the purged decisions, by memory_id"
        " (decision_reviews.delete_by_memory_ids)"
    ),
    "loom.memory": "lightweight delete by identity and key, last",
    "loom.decision_sources": (
        "every edge of the key, in any state (refused included), written deleted with no"
        " text and no address once the residue check is clean; deleted outright for cause"
        " erasure (set_edge_state)"
    ),
}
# Tables naming a memory by key or id that the purge leaves, and why.
NOT_PURGED: Final = {
    "loom.agent_events": "event log rows name a key hash (decision:<hex>), never decision text",
    "loom.agent_events_private": "as agent_events: key hashes, never decision text",
    "loom.decision_strata": (
        "a measurement task's item names a sampled decision by key and id, never its text,"
        " and is served only while the reader reads an active decision record of its key; TTL"
    ),
    "loom.delete_version_checks": "bookkeeping of a delete's check, keys only, TTL",
    "loom.erasure_reversals": "an erasure's reversal record, keys only, TTL",
    "loom.knowledge_suite_results": "a regression suite's record of a key, no memory text",
    "loom.knowledge_suites": "a suite's definition names keys, no memory text",
    "loom.learnings_queue": "learning candidates are not extractor decisions",
    "loom.llm_response_cache": "7-day TTL; never served after the evidence changes",
    "loom.memory_chunk_sources": "conversation chunks' sources; extractor decisions have none",
    "loom.memory_code_link_queue": "a queue with a TTL, keys only",
    "loom.memory_projection_failures": "operator queue with a TTL, keys only",
    "loom.memory_suggestion_jobs": "a queue with a TTL, row ids only",
    "loom.memory_suggestion_rejections": (
        "refused suggestion fingerprints, no text; erased by link_suggestions.delete"
    ),
    "loom.memory_suggestions": (
        "suggested links and kinds, never extractor decisions; erased by link_suggestions.delete"
    ),
    "loom.memory_served_daily": "usage counts by id, no content",
    "loom.memory_usage_events": "usage events by id, no content",
    "loom.memory_usage_totals": "usage totals by id, no content",
    "loom.memory_user_corrections": "a person's correction of their own memories",
    "loom.memory_webhook_outbox": "delivery queue with a TTL",
    "loom.procedure_runs": "runs of procedures, never extractor decisions",
    "loom.shared": "a promoted copy is a person's write (memory.promote)",
    "loom.shared_versions": "history of promoted copies, as loom.shared",
}
# Every table that holds a row any writer derived from a decision a provider's terms
# purge, a copy of it, or what opens it, and how the derived purge removes it: the
# decision purge's statements bound to the row's identity, records of any schema, and the
# tables `NOT_PURGED` leaves only because they hold no extractor decision.
DERIVED_PURGE_TABLES: Final = {
    **{t: why for t, why in DECISION_PURGE_TABLES.items() if t != "loom.decision_sources"},
    "pg:loom.records": "the identity's record heads of the keys, any schema, under each key's lock",
    "pg:loom.jobs": (
        "a transfer payload's copy of an id, a record.publish payload's rows of the record ids"
        " and a shared.publish payload's versions of a promoted head, scrubbed"
        " (jobs.scrub_memories)"
    ),
    "pg:loom.shared_current": "a promoted row's head, by its id, in delete_pg_memory_keys",
    "pg:loom.shared_sources": "the promoted head's sources (ON DELETE CASCADE)",
    "loom.memory_records": "the identity's records of the keys, any schema",
    "loom.memory_chunks": (
        "a long value's chunks: its memory.set session and parent key, by agent and user, at"
        " a key no kept row holds under them"
    ),
    "loom.memory_reinforcement": (
        "reinforcement rows, by agent, user and key, at a key no kept row holds under them"
    ),
    "loom.entity_vectors": (
        "by the identity's agent and user and the key, at a key no kept row holds under them"
    ),
    "loom.shared": "the promoted row at the key, in the group of the shared identity",
    "loom.shared_versions": "the promoted row's history, as loom.shared",
    "loom.memory_chunk_sources": (
        "the transcript chunk links naming the key, by agent, session and key, at a key no"
        " kept row holds under them"
    ),
    "loom.memory_user_corrections": "the corrections naming the identity and key",
    "loom.memory_suggestions": (
        "every version of a suggestion of a purged row, or naming a key taken whole at an"
        " end or as its target, by fingerprint"
    ),
    "loom.memory_suggestion_rejections": "the rejections of those suggestions, by fingerprint",
    "loom.procedure_runs": (
        "a procedure's runs, by agent, session and key, at a key no kept row holds under"
        " them, and every run at a key taken whole"
    ),
    "loom.learnings_queue": "the learning candidates at a key taken whole",
}
# Tables naming a memory by key or id that the derived purge leaves, and why, for a row of
# any writer.
DERIVED_NOT_PURGED: Final = {
    "loom.agent_events": "event log rows name a key or its hash, never a memory's text",
    "loom.agent_events_private": "as agent_events: keys and hashes, never a memory's text",
    "loom.decision_strata": (
        "a measurement task's item names a sampled decision by key and id, never its text,"
        " and is served only while the reader reads an active decision record of its key; TTL"
    ),
    "loom.delete_version_checks": "bookkeeping of a delete's check, keys only, TTL",
    "loom.erasure_reversals": "an erasure's reversal record, keys only, TTL",
    "loom.knowledge_suite_results": "a regression suite's record of a key, no memory text",
    "loom.knowledge_suites": "a suite's definition names keys, no memory text",
    "loom.llm_response_cache": "7-day TTL; never served after the evidence changes",
    "loom.memory_code_link_queue": "a queue with a TTL, keys only",
    "loom.memory_projection_failures": "operator queue with a TTL, keys only",
    "loom.memory_suggestion_jobs": "a queue with a TTL, row ids only",
    "loom.memory_served_daily": "usage counts by id, no content",
    "loom.memory_usage_events": "usage events by id, no content",
    "loom.memory_usage_totals": "usage totals by id, no content",
    "loom.memory_webhook_outbox": "delivery queue with a TTL",
    "loom.decision_sources": (
        "a derived extractor decision's edges quote its own document; the cascade drops them"
        " once that document goes"
    ),
}
# The tables a purge deletes from by mutation: each carries a projection.
MUTATION_TABLES: Final = ("memory_versions", "entity_edge_rows", "entity_triple_rows")
GROUP_KEYS: Final = 500  # not a setting: the keys one group's statements name

_NS: Final = "org = {org:String} AND namespace = {ns:String}"
_KEYS: Final = " AND memory_key IN {keys:Array(String)}"
# The group's identity in a namespace: a statement never reaches another writer's row.
_MINE: Final = (
    _NS + " AND agent = {agent:String} AND user_id = {user:String}"
    " AND session_id = {session:String}" + _KEYS
)
_IDS: Final = _NS + " AND memory_id IN {ids:Array(UUID)}"
# Rows of any writers by identity and key, (agent, user_id, session_id, memory_key) each.
_ROWS: Final = (
    _NS + " AND (agent, user_id, session_id, memory_key)"
    " IN {rows:Array(Tuple(String, String, String, String))}"
)
_SYNC: Final = " SETTINGS lightweight_deletes_sync = 2"
# The group's records of the keys: a derived row's of any schema, the extractor's
# decision records only.
_WRITER: Final = (
    " AND identity_agent = {agent:String} AND user_id = {user:String}"
    " AND session_id = {session:String}" + _KEYS
)
_RECORDS: Final = _NS + _WRITER
_DECISION_RECORDS: Final = _NS + " AND schema_name = 'decision'" + _WRITER
# The record fields go first: the record ids read before any delete find them.
_RECORD_FIELDS: Final = (
    "loom.memory_record_fields",
    _NS + " AND record_id IN {record_ids:Array(UUID)}",
)
_RECORD_TABLES: Final = ("loom.memory_record_versions", "loom.memory_records")
# The group's agent and user at the keys no kept row holds under both (`_partial_keys`):
# the rows of a table that names no session serve every session of that writer.
_BY_USER: Final = (
    _NS + " AND agent = {agent:String} AND user_id = {user:String}"
    " AND memory_key IN {user_keys:Array(String)}"
)
# Each table a lightweight delete takes after the records, in order, with its rows of the
# group. A long value's chunks carry the session of their `memory.set` (`memory.set:<key>`),
# not the row's; a conversation's chunks that name the key as their parent stay.
_DELETES: Final = (
    (
        "loom.memory_record_conflicts",
        _NS + " AND (prior_memory_id IN {ids:Array(UUID)}"
        " OR incoming_memory_id IN {ids:Array(UUID)})",
    ),
    (
        "loom.memory_chunks",
        _NS + " AND session_id IN {sessions:Array(String)} AND agent = {agent:String}"
        " AND user_id = {user:String} AND parent_memory_key IN {user_keys:Array(String)}",
    ),
    ("loom.memory_doc_stats", _MINE),
    ("loom.memory_reinforcement", _BY_USER),
    ("loom.entity_type_rows", _IDS),
)
# The key-link tables, for the keys no other identity holds: a link names a key, no
# writer, so another writer's key keeps its links.
_LINKS: Final = (
    "loom.entity_edge_memories",
    "loom.entity_triple_memories",
    "loom.memory_categories",
    "loom.derived_facts",
)
# The deletes after the graph: the extractor's entity vectors, by-id refs, and the caches
# that cite a purged key.
_AFTER_GRAPH: Final = (
    ("loom.entity_vectors", _BY_USER),
    ("loom.memory_code_links", _IDS),
    ("loom.memory_event_refs", _IDS),
    ("loom.memory_change_requests", _IDS),
    ("loom.memory_instruction_refs", _IDS),
    ("loom.memory_belief_sources", _IDS),
    ("loom.code_answers", _NS + " AND hasAny(memory_keys, {keys:Array(String)})"),
    (
        "loom.memory_ask_precedents",
        _NS + " AND hasAny(arrayConcat(window_keys, cited_keys), {keys:Array(String)})",
    ),
    ("loom.decision_proposals", _MINE),
)
# Each graph table, its key-link table and the columns of its graph key: constants, never
# input.
GRAPH_PAIRS: Final = (
    ("loom.entity_edges", "loom.entity_edge_memories", "entity_a, entity_b"),
    ("loom.entity_triples", "loom.entity_triple_memories", "subject, relation, object"),
)


# The names the group's rows hold: their memory rows' entities, every version, and the
# names of their link and type rows, by every id the purge read.
_NAMES_HELD: Final = (
    "SELECT DISTINCT toString(held) AS name FROM ("
    f"SELECT arrayJoin(entities) AS held FROM loom.memory WHERE {_MINE}"
    f" UNION ALL SELECT arrayJoin(entities) FROM loom.memory_versions WHERE {_MINE}"
    f" UNION ALL SELECT entity_a FROM loom.entity_edge_rows WHERE {_IDS}"
    f" UNION ALL SELECT entity_b FROM loom.entity_edge_rows WHERE {_IDS}"
    f" UNION ALL SELECT subject FROM loom.entity_triple_rows WHERE {_IDS}"
    f" UNION ALL SELECT object FROM loom.entity_triple_rows WHERE {_IDS}"
    f" UNION ALL SELECT entity FROM loom.entity_type_rows WHERE {_IDS})"
    " WHERE held != ''"
)


# The ids of the link and type rows naming one of the names, read through each table's
# name column.
_NAMING: Final = " UNION ALL ".join(
    f"SELECT memory_id FROM {table} WHERE {_NS} AND {column} IN {{names:Array(String)}}"
    for table, column in (
        ("loom.entity_edge_rows", "entity_a"),
        ("loom.entity_edge_rows", "entity_b"),
        ("loom.entity_triple_rows", "subject"),
        ("loom.entity_triple_rows", "object"),
        ("loom.entity_type_rows", "entity"),
    )
)
# Of those, the ids whose memory row `loom.memory` no longer holds: a delete left their
# link rows for a mutation still to run.
_WITHOUT_ROWS: Final = (
    f"SELECT DISTINCT toString(memory_id) AS id FROM ({_NAMING}) WHERE memory_id NOT IN"
    f" (SELECT memory_id FROM loom.memory WHERE {_NS} AND memory_id IN ({_NAMING}))"
)


def name_holders(ids: Collection[str]) -> tuple[str, dict[str, list[str]]]:
    """A row that holds a name for another than the purge, as the prune of its names
    judges it (`prune_names`' `others`), and its parameters: a row none of `ids` names,
    the ids the purge read and those of `links_without_rows`."""
    return ch_params.none_of("memory_id", sorted(ids), "purged", of="UUID")


# The group's agent and session at the keys no kept row holds under both (`_partial_keys`).
_BY_SESSION: Final = (
    _NS + " AND agent = {agent:String} AND session_id = {session:String}"
    " AND memory_key IN {session_keys:Array(String)}"
)
# The tables only a derived row fills, by its identity and key: a transcript chunk's links
# and a procedure's runs, which name no user (a run names the agent and session that
# reported it), by agent and session, and the corrections.
_DERIVED_DELETES: Final = (
    ("loom.memory_chunk_sources", _BY_SESSION),
    ("loom.procedure_runs", _BY_SESSION),
    ("loom.memory_user_corrections", _MINE),
)
# The promoted row at a key and its history, which the shared identity's group takes.
_SHARED_TABLES: Final = ("loom.shared", "loom.shared_versions")
# The tables the derived purge takes at a key it takes whole: the learning candidates,
# which name no writer, and every procedure run, as a procedure's own delete takes its
# key's ledger (a run reported through another agent or session names that one).
_KEY_TABLES: Final = ("loom.procedure_runs", "loom.learnings_queue")
# The suggestions at a key taken whole: of a row there, or naming it at an end or as the
# target. No FINAL, so a match on any version counts.
_SUGGESTIONS_AT: Final = (
    f"SELECT DISTINCT fingerprint FROM loom.memory_suggestions WHERE {_NS}"
    " AND (memory_key IN {keys:Array(String)} OR from_key IN {keys:Array(String)}"
    " OR to_key IN {keys:Array(String)} OR target_key IN {keys:Array(String)})"
)
# The suggestions of a purged row at a key another row keeps.
_SUGGESTIONS_OF: Final = f"SELECT DISTINCT fingerprint FROM loom.memory_suggestions WHERE {_ROWS}"
_SUGGESTION_TABLES: Final = ("loom.memory_suggestions", "loom.memory_suggestion_rejections")
# Every identity holding a row at the keys, the history included (no FINAL), so a row whose
# head a purge deleted while its history is left is found again, and the promoted row at
# each key. A row's `written_at` is its last write other than another hand's delete: the
# cascade's own tombstone counts, so a row the cascade took out of reads stays found. A
# promoted row's is its promotion's time, which a demote keeps.
_IDENTITIES_AT: Final = (
    "SELECT agent, user_id, session_id, memory_key,"
    " maxIf(updated_at, tombstoned_at IS NULL OR startsWith(source_trace, {cascaded:String}))"
    " AS written_at, argMax(toString(memory_id), version) AS memory_id FROM ("
    "SELECT agent, user_id, session_id, memory_key, updated_at, tombstoned_at, source_trace,"
    f" memory_id, version FROM loom.memory WHERE {_NS}{_KEYS} UNION ALL"
    " SELECT agent, user_id, session_id, memory_key, updated_at, tombstoned_at, source_trace,"
    f" memory_id, version FROM loom.memory_versions WHERE {_NS}{_KEYS})"
    " GROUP BY agent, user_id, session_id, memory_key"
    " UNION ALL SELECT {shared:String}, '-', '-', memory_key, max(promoted_at), '' FROM ("
    f"SELECT memory_key, promoted_at FROM loom.shared WHERE {_NS}{_KEYS} UNION ALL"
    f" SELECT memory_key, promoted_at FROM loom.shared_versions WHERE {_NS}{_KEYS})"
    " GROUP BY memory_key"
)


def _scope(
    org: str, namespace: str, keys: Sequence[str], identity: Identity = EXTRACTOR
) -> dict[str, Any]:
    agent, user_id, session_id = identity
    return {
        "org": org,
        "ns": namespace,
        "agent": agent,
        "user": user_id,
        "session": session_id,
        "keys": sorted(set(keys)),
    }


def _all_ids(ids: Mapping[Any, Collection[str]]) -> list[str]:
    return sorted({str(i) for held in ids.values() for i in held})


def _partial_keys(
    keys: Sequence[str], identity: Identity, kept: Collection[KeyInNamespace]
) -> dict[str, list[str]]:
    """The keys a statement that binds part of the group's identity takes: `user_keys`
    for one that binds its agent and user, `session_keys` for its agent and session, each
    the keys where no row of `kept` holds the same columns."""
    agent, user_id, session_id = identity
    by_user = {k for a, u, _s, k in kept if (a, u) == (agent, user_id)}
    by_session = {k for a, _u, s, k in kept if (a, s) == (agent, session_id)}
    names = sorted(set(keys))
    return {
        "user_keys": [k for k in names if k not in by_user],
        "session_keys": [k for k in names if k not in by_session],
    }


# The list parameters a statement may bind: one bound to an empty list reaches no row.
_LISTS: Final = ("ids", "record_ids", "user_keys", "session_keys")


def _reaches_none(where: str, params: Mapping[str, Any]) -> bool:
    return any(f"{{{name}:" in where and not params[name] for name in _LISTS)


async def incarnations(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> dict[str, set[str]]:
    """Every `memory_id` each key held in `loom.memory_versions`, every version read (no
    FINAL): a write over a tombstoned head draws a new id, so a key mined again after a
    retire has one per incarnation. Read with sequential consistency."""
    with sequential_reads(), decision_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            "SELECT memory_key, groupUniqArray(toString(memory_id)) AS ids"
            f" FROM loom.memory_versions WHERE {_MINE} GROUP BY memory_key",
            _scope(org, namespace, keys, identity),
            "keys",
        )
    return {str(r["memory_key"]): {str(i) for i in r["ids"]} for r in rows}


async def record_ids(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    identity: Identity = EXTRACTOR,
    derived: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, set[str]]:
    """The records of each key, every version, by record id: the extractor's decision
    records, or with `derived` the identity's of any schema."""
    with sequential_reads(), decision_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            "SELECT memory_key, groupUniqArray(toString(record_id)) AS ids"
            f" FROM loom.memory_record_versions WHERE {_RECORDS if derived else _DECISION_RECORDS}"
            " GROUP BY memory_key",
            _scope(org, namespace, keys, identity),
            "keys",
        )
    return {str(r["memory_key"]): {str(i) for i in r["ids"]} for r in rows}


async def shared_keys(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> set[str]:
    """Of `keys`, those another identity holds live: their links stay."""
    with sequential_reads(), decision_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            f"SELECT DISTINCT memory_key FROM loom.memory FINAL WHERE {_NS}{_KEYS}"
            " AND tombstoned_at IS NULL AND NOT (agent = {agent:String}"
            " AND user_id = {user:String} AND session_id = {session:String})",
            _scope(org, namespace, keys, identity),
            "keys",
        )
    return {str(r["memory_key"]) for r in rows}


async def identities_at(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[IdentityKey, Held]:
    """Every identity holding a row at `keys`, in `loom.memory` or its history, a tombstone
    or an older version included, and the shared identity at each key `loom.shared` or its
    history holds (`_IDENTITIES_AT`): one keyed statement a slice of the keys at a time."""
    params = {
        "org": org,
        "ns": namespace,
        "shared": SHARED_AGENT,
        "cascaded": CASCADE_PRIVACY_TRACE,
        "keys": sorted(set(keys)),
    }
    with sequential_reads(), decision_reads():
        rows = await query_all_sliced(ch or _default_client(), _IDENTITIES_AT, params, "keys")
    out: dict[IdentityKey, Held] = {}
    for r in rows:
        ident = (
            org,
            namespace,
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        )
        out[ident] = Held(as_aware_utc(r["written_at"]), str(r["memory_id"]))
    return out


async def unfinished_mutations(
    *, tables: Sequence[str] = MUTATION_TABLES, ch: _CHClient | None = None
) -> dict[str, int]:
    """Unfinished mutations of each table, any writer's; a table with none is absent."""
    rows = await (ch or _default_client()).query_all(
        "SELECT table, count() AS n FROM system.mutations WHERE database = currentDatabase()"
        " AND is_done = 0 AND table IN {tables:Array(String)} GROUP BY table",
        {"tables": list(tables)},
    )
    return {str(r["table"]): int(r["n"]) for r in rows}


# What each entity row table still holds of the rows' ids, and which rows the history
# still holds a version of.
_HELD_IDS: Final = {
    table: f"SELECT DISTINCT toString(memory_id) AS id FROM loom.{table} WHERE {_IDS}"
    for table in MUTATION_TABLES[1:]
}
_HISTORY_HELD: Final = (
    "SELECT DISTINCT agent, user_id, session_id, memory_key FROM loom.memory_versions"
    f" WHERE {_ROWS}"
)
# Each mutation table's delete: the entity row tables by id, the history by identity and
# key.
_MUTATE: Final = {
    "entity_edge_rows": f"ALTER TABLE loom.entity_edge_rows DELETE WHERE {_IDS}",
    "entity_triple_rows": f"ALTER TABLE loom.entity_triple_rows DELETE WHERE {_IDS}",
    "memory_versions": f"ALTER TABLE loom.memory_versions DELETE WHERE {_ROWS}",
}


class Due(NamedTuple):
    """What the mutations of a purge's rows take (`mutations_due`): each entity row
    table's ids it still holds, and the rows whose history still holds a version and none
    of whose ids an entity row table holds. Until the history's mutation finishes, it is
    what names every id a row held."""

    ids: dict[str, list[str]]
    history: list[KeyInNamespace]


async def mutations_due(
    org: str,
    namespace: str,
    rows: Mapping[KeyInNamespace, Collection[str]],
    *,
    running: Collection[str] = (),
    ch: _CHClient | None = None,
) -> Due:
    """What the mutations of these rows, each with every id it held, take (`Due`): one
    sequential read a table, each list bound a slice at a time. A table of `running`
    takes no mutation now, so it is read only while the history is due, which an entity
    table's ids hold back, and the history not at all."""
    client = ch or _default_client()
    scope = {"org": org, "ns": namespace}
    every = _all_ids(rows)
    history_due = "memory_versions" not in running
    ids: dict[str, list[str]] = {}
    with sequential_reads(), decision_reads():
        for table, sql in _HELD_IDS.items():
            if table in running and not history_due:
                continue
            held = await query_all_sliced(client, sql, {**scope, "ids": every}, "ids")
            ids[table] = sorted({str(r["id"]) for r in held})
        if not history_due:
            return Due(ids, [])
        entity = {i for table_ids in ids.values() for i in table_ids}
        ready = sorted(row for row, its in rows.items() if entity.isdisjoint(its))
        history = await query_all_sliced(client, _HISTORY_HELD, {**scope, "rows": ready}, "rows")
    return Due(ids, sorted({key_in_namespace(r) for r in history}))


async def send_mutations(
    org: str,
    namespace: str,
    rows: Mapping[KeyInNamespace, Collection[str]],
    *,
    tag: str = "",
    ch: _CHClient | None = None,
) -> list[str]:
    """The mutations of these rows, each with every id it held, of any writers
    (`mutations_due`), never waited for: each only on a table running none, one statement
    a table binding the part of its list that fits one form field. The rest waits for a
    later call, which finds it still held. With `tag`, each statement's predicate carries
    it (`('<tag>' = '<tag>')`), which `system.mutations` keeps in the command, for the
    caller to find its own. Answers the tables sent."""
    client = ch or _default_client()
    tagged = " AND ({tag:String} = {tag:String})" if tag else ""
    running = await unfinished_mutations(ch=client)
    due = await mutations_due(org, namespace, rows, running=running, ch=client)
    lists: list[tuple[str, str, Sequence[Any]]] = [
        *((table, "ids", ids) for table, ids in due.ids.items()),
        ("memory_versions", "rows", due.history),
    ]
    sent: list[str] = []
    for table, name, values in lists:
        if not values or table in running:
            continue
        part = ch_params.fitting(values)
        params = {"org": org, "ns": namespace, name: part, **({"tag": tag} if tag else {})}
        await client.execute(_MUTATE[table] + tagged, params)
        sent.append(table)
    return sent


async def delete_embeddings(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    vectors: Literal["now", "window"],
    due_by: datetime | None = None,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> None:
    """The keys' embedding rows, then the request that drops their copies in the memory
    index (`request_index_purge`)."""
    client = ch or _default_client()
    await client.execute(
        f"DELETE FROM loom.memory_embeddings WHERE {_MINE}{_SYNC}",
        _scope(org, namespace, keys, identity),
    )
    await request_index_purge(
        MEMORY_INDEX, org, namespace, vectors=vectors, due_by=due_by, ch=client
    )


async def request_index_purge(
    spec: IndexSpec,
    org: str,
    namespace: str,
    *,
    vectors: Literal["now", "window"],
    due_by: datetime | None = None,
    ch: _CHClient | None = None,
) -> None:
    """The request that drops the copies of rows deleted from the source of `spec`'s
    index, sent after the delete: `window` joins the namespace's purge window (closed no
    later than `due_by`), `now` asks for the rebuild at the next audit."""
    if vectors == "window":
        await index_state.request_purge_within(
            spec, org, namespace, actor=CASCADE_ACTOR, due_by=due_by, ch=ch
        )
    else:
        await index_state.request_purge(spec, org, namespace, actor=CASCADE_ACTOR, ch=ch)


async def delete_rows(
    org: str,
    namespace: str,
    keys: Sequence[str],
    ids: Mapping[str, Collection[str]],
    records: Collection[str],
    *,
    identity: Identity = EXTRACTOR,
    derived: bool = False,
    kept: Collection[KeyInNamespace] = (),
    ch: _CHClient | None = None,
) -> int:
    """The lightweight deletes before the entity mutations: records (with `derived`, of
    any schema), conflicts, a long value's chunks, statistics, reinforcement and entity
    type rows. Answers the statements sent."""
    client = ch or _default_client()
    partial = _partial_keys(keys, identity, kept)
    params = {
        **_scope(org, namespace, keys, identity),
        **partial,
        "sessions": [set_chunk_session_id(k) for k in partial["user_keys"]],
        "ids": _all_ids(ids),
        "record_ids": sorted(records),
    }
    of_records = _RECORDS if derived else _DECISION_RECORDS
    sent = 0
    for table, where in (_RECORD_FIELDS, *((t, of_records) for t in _RECORD_TABLES), *_DELETES):
        if _reaches_none(where, params):
            continue
        await client.execute(f"DELETE FROM {table} WHERE {where}{_SYNC}", params)
        sent += 1
    return sent


async def names_held(
    org: str,
    namespace: str,
    keys: Sequence[str],
    ids: Mapping[str, Collection[str]],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> list[str]:
    """The names the identity's rows of `keys` hold (`_NAMES_HELD`), read before any of
    them goes."""
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(
            _NAMES_HELD, {**_scope(org, namespace, keys, identity), "ids": _all_ids(ids)}
        )
    return sorted(str(r["name"]) for r in rows)


async def links_without_rows(
    org: str, namespace: str, names: Collection[str], *, ch: _CHClient | None = None
) -> set[str]:
    """The ids of the link and type rows naming one of `names` in the namespace whose
    memory row `loom.memory` no longer holds (`_WITHOUT_ROWS`), whatever their writer: a
    purge or a delete took the row and its link rows wait for their mutation."""
    client = ch or _default_client()
    found: set[str] = set()
    with sequential_reads(), decision_reads():
        for part in ch_params.chunks(sorted(names)):
            rows = await client.query_all(
                _WITHOUT_ROWS, {"org": org, "ns": namespace, "names": part}
            )
            found.update(str(r["id"]) for r in rows)
    return found


async def graph_owned_only(
    pair: tuple[str, str, str],
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> list[int]:
    """The hashes of the graph keys of `pair` every link of which is one of `keys`: those
    no other key's link keeps. Read right before their delete."""
    _, links, cols = pair
    if not keys:
        return []
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT cityHash64(namespace, {cols}) AS h FROM {links} FINAL WHERE {_NS}"
            f" AND ({cols}) IN (SELECT {cols} FROM {links} WHERE {_NS}"
            " AND memory_key IN {keys:Array(String)})"
            f" GROUP BY namespace, {cols}"
            " HAVING countIf(memory_key IN {keys:Array(String)}) > 0"
            " AND countIf(memory_key NOT IN {keys:Array(String)}) = 0",
            {"org": org, "ns": namespace, "keys": sorted(set(keys))},
        )
    return sorted(int(r["h"]) for r in rows)


async def delete_graph(
    pair: tuple[str, str, str],
    org: str,
    namespace: str,
    owned: Sequence[int],
    *,
    ch: _CHClient | None = None,
) -> int:
    """The graph rows `graph_owned_only` named, by hash; both graph tables carry no
    projection. Answers the statements sent."""
    table, _, cols = pair
    client = ch or _default_client()
    sent = 0
    for part in ch_params.chunks(list(owned)):
        await client.execute(
            f"DELETE FROM {table} WHERE {_NS}"
            f" AND cityHash64(namespace, {cols}) IN {{owned:Array(UInt64)}}{_SYNC}",
            {"org": org, "ns": namespace, "owned": part},
        )
        sent += 1
    return sent


async def delete_links(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The key links of `keys`, the group's keys no other identity holds."""
    if not keys:
        return 0
    client = ch or _default_client()
    for table in _LINKS:
        await client.execute(
            f"DELETE FROM {table} WHERE {_NS} AND memory_key IN {{keys:Array(String)}}{_SYNC}",
            {"org": org, "ns": namespace, "keys": sorted(set(keys))},
        )
    return len(_LINKS)


async def delete_after_graph(
    org: str,
    namespace: str,
    keys: Sequence[str],
    ids: Mapping[str, Collection[str]],
    *,
    identity: Identity = EXTRACTOR,
    kept: Collection[KeyInNamespace] = (),
    ch: _CHClient | None = None,
) -> int:
    """The identity's entity vectors, the by-id refs, the cached answers and precedents
    citing a key, and the keys' proposals. Answers the statements sent."""
    client = ch or _default_client()
    params = {
        **_scope(org, namespace, keys, identity),
        **_partial_keys(keys, identity, kept),
        "ids": _all_ids(ids),
    }
    sent = 0
    for table, where in _AFTER_GRAPH:
        if _reaches_none(where, params):
            continue
        await client.execute(f"DELETE FROM {table} WHERE {where}{_SYNC}", params)
        sent += 1
    return sent


async def delete_derived(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    identity: Identity,
    kept: Collection[KeyInNamespace] = (),
    ch: _CHClient | None = None,
) -> int:
    """The tables only a derived row fills, by its identity and the keys: for the shared
    identity the promoted rows of the keys and their history, for any other its transcript
    chunk links, procedure runs and corrections. Answers the statements sent."""
    client = ch or _default_client()
    params = {**_scope(org, namespace, keys, identity), **_partial_keys(keys, identity, kept)}
    deletes = [(t, _NS + _KEYS) for t in _SHARED_TABLES] if identity == SHARED else _DERIVED_DELETES
    sent = 0
    for table, where in deletes:
        if _reaches_none(where, params):
            continue
        await client.execute(f"DELETE FROM {table} WHERE {where}{_SYNC}", params)
        sent += 1
    return sent


async def suggestion_prints(
    org: str,
    namespace: str,
    whole: Sequence[str],
    rows: Sequence[tuple[str, str, str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[str]:
    """The fingerprints of the suggestions at a key of `whole` (`_SUGGESTIONS_AT`) and of
    the rows `(agent, user_id, session_id, memory_key)` at other keys (`_SUGGESTIONS_OF`),
    any version matching: each one scan of the namespace's suggestions a slice."""
    client = ch or _default_client()
    scope = {"org": org, "ns": namespace}
    with sequential_reads(), decision_reads():
        found = await query_all_sliced(
            client, _SUGGESTIONS_AT, {**scope, "keys": sorted(set(whole))}, "keys"
        )
        found += await query_all_sliced(
            client, _SUGGESTIONS_OF, {**scope, "rows": sorted(set(rows))}, "rows"
        )
    # A FixedString is read as bytes, whose str() would bind its repr.
    return sorted({hash_text(r["fingerprint"]) for r in found})


async def delete_key_derived(
    org: str,
    namespace: str,
    whole: Sequence[str],
    rows: Sequence[tuple[str, str, str, str]],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Once a derived purge call, before its groups: the learning candidates and procedure
    runs at the keys of `whole`, where the call keeps no row, and every version of each
    suggestion `suggestion_prints` finds, with its rejections, by fingerprint (a version
    names only the row of its own write, so deleting the matching versions alone would let
    FINAL serve an older one again). Each list is bound a part that fits one form field at
    a time. Answers the statements sent."""
    client = ch or _default_client()
    keys = sorted(set(whole))
    sent = 0
    for part in ch_params.chunks(keys):
        for table in _KEY_TABLES:
            await client.execute(
                f"DELETE FROM {table} WHERE {_NS}{_KEYS}{_SYNC}",
                {"org": org, "ns": namespace, "keys": part},
            )
            sent += 1
    prints = await suggestion_prints(org, namespace, keys, rows, ch=client)
    for part in ch_params.chunks(prints):
        for table in _SUGGESTION_TABLES:
            await client.execute(
                f"DELETE FROM {table} WHERE {_NS}"
                f" AND fingerprint IN {{prints:Array(FixedString(64))}}{_SYNC}",
                {"org": org, "ns": namespace, "prints": part},
            )
            sent += 1
    return sent


async def delete_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> None:
    """The keys' `loom.memory` rows, last."""
    await (ch or _default_client()).execute(
        f"DELETE FROM loom.memory WHERE {_MINE}{_SYNC}", _scope(org, namespace, keys, identity)
    )


async def residue(
    org: str,
    namespace: str,
    keys: Sequence[str],
    ids: Mapping[str, Collection[str]],
    *,
    identity: Identity = EXTRACTOR,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Rows each key has left in `loom.memory`, `loom.memory_versions` and the two entity
    row tables, every incarnation's id counting for its key, and for the shared identity
    in `loom.shared` and its history. Sequential, no FINAL; a key with none is absent."""
    client = ch or _default_client()
    params = {**_scope(org, namespace, keys, identity), "ids": _all_ids(ids)}
    owner = {str(i): key for key, held in ids.items() for i in held}
    left: dict[str, int] = defaultdict(int)
    by_key = [("loom.memory", _MINE), ("loom.memory_versions", _MINE)]
    if identity == SHARED:
        by_key += [(t, _NS + _KEYS) for t in _SHARED_TABLES]
    with sequential_reads(), decision_reads():
        for table, where in by_key:
            for r in await client.query_all(
                f"SELECT memory_key, count() AS n FROM {table} WHERE {where} GROUP BY memory_key",
                params,
            ):
                left[str(r["memory_key"])] += int(r["n"])
        if params["ids"]:
            for table in ("loom.entity_edge_rows", "loom.entity_triple_rows"):
                for r in await client.query_all(
                    f"SELECT toString(memory_id) AS id, count() AS n FROM {table}"
                    f" WHERE {_IDS} GROUP BY memory_id",
                    params,
                ):
                    if (key := owner.get(str(r["id"]))) is not None:
                        left[key] += int(r["n"])
    return {key: n for key, n in left.items() if n}


# The tables a speaker erasure's census counts a purged decision's rows in, by key.
RESIDUE_TABLES: Final = ("loom.memory", "loom.memory_versions", "loom.decision_reviews")


async def rows_left(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """Rows of these extractor keys still in each table of `RESIDUE_TABLES`, every
    version (no FINAL), one count() each, read with sequential consistency; a table with
    none is absent."""
    client = ch or _default_client()
    params = _scope(org, namespace, keys)
    out: dict[str, int] = {}
    with sequential_reads(), decision_reads():
        for table in RESIDUE_TABLES:
            r = await client.query_one(f"SELECT count() AS n FROM {table} WHERE {_MINE}", params)
            if n := int((r or {}).get("n") or 0):
                out[table] = n
    return out


# ---- A person erasure's kept decisions: people fields and scrubbed versions ----

_DECISIONS: Final = _NS + " AND schema_name = 'decision'"
# A record row (`record_json`) whose owner or decision maker holds one of the person's keys.
_HOLDS_PERSON: Final = " OR ".join(
    ref_holds(f"JSONExtractString(record_json, '{f}')") for f in REF_FIELDS
)
# A field row of an owner or decision maker ref holding one of them.
_FIELD_HOLDS_PERSON: Final = ref_field_holds("value_string")
# A conflict row of an owner or decision maker ref one side of which holds one of them, by
# the record whose value that side holds: `delete_below` deletes it with that record's
# lower rows, last, so a run that stopped before finds the record again by it.
_CONFLICT_SIDES: Final = tuple((f"{s}_record_id", conflict_holds(s)) for s in SIDES)
_OF_KEY: Final = _DECISIONS + " AND memory_key = {key:String}"
_OF_KEYS: Final = _DECISIONS + " AND memory_key IN {keys:Array(String)}"
# The scrubbed records `rids` of the decision keys `keys`, and what a scrub left of them
# (`scrub_left` counts it, `records_holding` rewrites the records again): a record row
# not marked scrubbed or below its record's highest version, in either record table; a
# field row of a scrubbed text holding a value (`texts`), or below its record's highest
# version; a conflict row naming one, as `redaction.kind_record_scrubs` selects them.
_OF_SCRUBBED: Final = _OF_KEYS + " AND record_id IN {rids:Array(UUID)}"
_FIELDS_OF_SCRUBBED: Final = _DECISIONS + " AND record_id IN {rids:Array(UUID)}"


def _unsettled_records(table: str) -> str:
    return (
        f"{_OF_SCRUBBED} AND (NOT JSONExtractBool(record_json, 'scrubbed')"
        f" OR (record_id, version) NOT IN (SELECT record_id, max(version) FROM {table}"
        f" WHERE {_OF_SCRUBBED} GROUP BY record_id))"
    )


_UNSETTLED_FIELDS: Final = (
    f"{_FIELDS_OF_SCRUBBED} AND ((field_name IN {{texts:Array(String)}}"
    " AND value_state = 'value' AND value_string != '') OR (record_id, version) NOT IN"
    " (SELECT record_id, max(version) FROM loom.memory_record_fields"
    f" WHERE {_FIELDS_OF_SCRUBBED} GROUP BY record_id))"
)
_UNSETTLED_CONFLICTS: Final = (
    f"{_OF_KEYS} AND (prior_record_id IN {{rids:Array(UUID)}}"
    " OR incoming_record_id IN {rids:Array(UUID)})"
)
_UNSETTLED: Final = " UNION DISTINCT ".join(
    [
        *(
            f"SELECT record_id FROM {t} WHERE {_unsettled_records(t)}"
            for t in ("loom.memory_records", "loom.memory_record_versions")
        ),
        f"SELECT record_id FROM loom.memory_record_fields WHERE {_UNSETTLED_FIELDS}",
        "SELECT arrayJoin([prior_record_id, incoming_record_id]) AS record_id"
        f" FROM loom.memory_record_conflicts WHERE {_UNSETTLED_CONFLICTS}",
    ]
)


@dataclass(frozen=True, slots=True)
class HeldRecord:
    record_id: str
    version: int
    record_json: str


async def keys_holding(
    org: str,
    namespace: str,
    person_keys: Sequence[str],
    *,
    after: MemoryKey | None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[MemoryKey]:
    """The decisions of `namespace` after `after`, in (key, writer) order, at most `limit`:
    one per key and writer with a stored record row holding one of `person_keys` as its
    owner or decision maker, of every status and version (no FINAL), so a superseded,
    tombstoned or history-only record and a lower version a rewrite left count. Each
    writer's decision at a shared key is its own, as only the extractor's is purged whole.
    Sequential."""
    if not person_keys:
        return []
    _ns, agent, user, session, key = after or ("", "", "", "", "")
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT DISTINCT memory_key, identity_agent, user_id, session_id"
            f" FROM loom.memory_records WHERE {_DECISIONS} AND memory_key >= {{key:String}}"
            " AND (memory_key, identity_agent, user_id, session_id)"
            " > ({key:String}, {agent:String}, {user:String}, {session:String})"
            f" AND ({_HOLDS_PERSON})"
            " ORDER BY memory_key, identity_agent, user_id, session_id LIMIT {limit:UInt32}",
            {
                "org": org,
                "ns": namespace,
                "key": key,
                "agent": agent,
                "user": user,
                "session": session,
                "person_keys": sorted(set(person_keys)),
                "limit": limit,
            },
        )
    return [_decision_key(namespace, r) for r in rows]


def _decision_key(namespace: str, r: Mapping[str, Any]) -> MemoryKey:
    """The decision key of a record row: its namespace, writer and memory key."""
    return (
        namespace,
        str(r["identity_agent"]),
        str(r["user_id"]),
        str(r["session_id"]),
        str(r["memory_key"]),
    )


async def records_holding(
    org: str,
    namespace: str,
    key: str,
    person_keys: Sequence[str],
    record_ids: Collection[str],
    *,
    after: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[HeldRecord]:
    """The current (FINAL) row of each decision record of `key` whose id is in
    `record_ids` and of which a scrub left anything (`scrub_left`'s match), or one stored
    row of which holds one of `person_keys` (a row of `loom.memory_records` without
    FINAL, of `loom.memory_record_versions`, an owner or decision maker ref row of
    `loom.memory_record_fields`, or a conflict row of one whose side holding the key is
    the record's; `people_left`'s match): every status and writer, by
    record id after `after`, at most `limit`. Each record, field and conflict row either
    count counts selects its record (an edge, memory version or proposal `scrub_left`
    counts selects none), and a record a scrub settled and that holds no key is left.
    Sequential."""
    params = {
        "org": org,
        "ns": namespace,
        "key": key,
        "keys": [key],
        "rids": sorted(set(record_ids)),
        "texts": list(SCRUBBED_FIELDS),
        "person_keys": sorted(set(person_keys)),
        "after": after,
        "limit": limit,
    }
    held = " UNION DISTINCT ".join(
        [
            f"SELECT record_id FROM loom.memory_records WHERE {_OF_KEY} AND ({_HOLDS_PERSON})",
            "SELECT record_id FROM loom.memory_record_versions"
            f" WHERE {_OF_KEY} AND ({_HOLDS_PERSON})",
            f"SELECT record_id FROM loom.memory_record_fields WHERE {_DECISIONS}"
            f" AND {_FIELD_HOLDS_PERSON} AND record_id IN"
            f" (SELECT record_id FROM loom.memory_record_versions WHERE {_OF_KEY})",
            *(
                f"SELECT {rid} AS record_id FROM loom.memory_record_conflicts"
                f" WHERE {_OF_KEY} AND {match}"
                for rid, match in _CONFLICT_SIDES
            ),
        ]
    )
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT toString(record_id) AS rid, version, record_json"
            f" FROM loom.memory_records FINAL WHERE {_OF_KEY}"
            " AND record_id > toUUID({after:String})"
            f" AND ((record_id IN {{rids:Array(UUID)}} AND record_id IN ({_UNSETTLED}))"
            f" OR record_id IN ({held}))"
            " ORDER BY record_id LIMIT {limit:UInt32}",
            params,
        )
    return [HeldRecord(str(r["rid"]), int(r["version"]), str(r["record_json"])) for r in rows]


async def tagged_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    person_keys: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> list[tuple[str, str, str, str, str, str]]:
    """The identity keys (org, namespace, agent, user, session, key) of the live memory
    rows of `keys`, any writer's, whose tags hold one of the person's people tags."""
    if not keys or not person_keys:
        return []
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT agent, user_id, session_id, memory_key FROM loom.memory FINAL"
            f" WHERE {_NS} AND memory_key IN {{keys:Array(String)}}"
            " AND tombstoned_at IS NULL AND hasAny(tags, {tags:Array(String)})",
            {
                "org": org,
                "ns": namespace,
                "keys": sorted(set(keys)),
                "tags": key_tags(sorted(set(person_keys))),
            },
        )
    return sorted(
        (
            org,
            namespace,
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        )
        for r in rows
    )


async def people_left(
    org: str,
    namespace: str,
    keys: Sequence[str],
    person_keys: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Rows of these decision keys still holding one of `person_keys`, by table: live
    memory rows with one of the person's people tags, record rows (every version, status
    and writer) whose owner or decision maker holds one, owner or decision maker ref rows
    of the keys' records holding one, and conflict rows of such a ref either side of
    which holds one. One count() each, sequential; a table with none is absent."""
    if not keys or not person_keys:
        return {}
    client = ch or _default_client()
    params = {
        "org": org,
        "ns": namespace,
        "keys": sorted(set(keys)),
        "person_keys": sorted(set(person_keys)),
        "tags": key_tags(sorted(set(person_keys))),
    }
    counts = {
        "loom.memory": (
            f"SELECT count() AS n FROM loom.memory FINAL WHERE {_NS}"
            " AND memory_key IN {keys:Array(String)} AND tombstoned_at IS NULL"
            " AND hasAny(tags, {tags:Array(String)})"
        ),
        "loom.memory_records": (
            f"SELECT count() AS n FROM loom.memory_records WHERE {_OF_KEYS} AND ({_HOLDS_PERSON})"
        ),
        "loom.memory_record_versions": (
            "SELECT count() AS n FROM loom.memory_record_versions"
            f" WHERE {_OF_KEYS} AND ({_HOLDS_PERSON})"
        ),
        "loom.memory_record_fields": (
            f"SELECT count() AS n FROM loom.memory_record_fields WHERE {_DECISIONS}"
            f" AND {_FIELD_HOLDS_PERSON} AND record_id IN"
            f" (SELECT record_id FROM loom.memory_record_versions WHERE {_OF_KEYS})"
        ),
        "loom.memory_record_conflicts": (
            f"SELECT count() AS n FROM loom.memory_record_conflicts WHERE {_OF_KEYS} AND ("
            + " OR ".join(f"({match})" for _rid, match in _CONFLICT_SIDES)
            + ")"
        ),
    }
    out: dict[str, int] = {}
    with sequential_reads():
        for table, sql in counts.items():
            r = await client.query_one(sql, params)
            if n := int((r or {}).get("n") or 0):
                out[table] = n
    return out


_PROPOSALS: Final = (
    _NS + " AND agent = {agent:String} AND user_id = {user:String}"
    " AND session_id = {session:String} AND memory_key = {key:String}"
    " AND proposal_id IN {ids:Array(String)}"
)


def _key_params(key: MemoryKey, ids: Sequence[str]) -> dict[str, Any]:
    ns, agent, user, session, memory_key = key
    return {
        "ns": ns,
        "agent": agent,
        "user": user,
        "session": session,
        "key": memory_key,
        "ids": sorted(set(ids)),
    }


async def delete_proposals(
    org: str, key: MemoryKey, proposal_ids: Sequence[str], *, ch: _CHClient | None = None
) -> None:
    """Delete every version of these proposals of `key`, waited for on every replica:
    the table carries no projection. A read first sends no delete once none is stored,
    so a repeat costs one read."""
    if not proposal_ids:
        return
    client = ch or _default_client()
    params = {"org": org, **_key_params(key, proposal_ids)}
    # A decision statement: a proposal it misses keeps the person's words.
    with sequential_reads(), decision_reads():
        stored = await client.query_one(
            f"SELECT count() AS n FROM loom.decision_proposals WHERE {_PROPOSALS}", params
        )
    if int((stored or {}).get("n") or 0):
        sql = f"DELETE FROM loom.decision_proposals WHERE {_PROPOSALS}{_SYNC}"
        await client.execute(sql, params)


async def scrub_left(
    org: str,
    namespace: str,
    keys: Sequence[str],
    record_ids: Sequence[str],
    memory_versions: Sequence[tuple[MemoryKey, int]],
    proposals: Sequence[tuple[MemoryKey, str]],
    *,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """What kept decisions of `namespace` still hold of their scrubbed versions
    (`record_ids`, of the decision keys `keys`; their texts held by the memory versions
    `memory_versions`, (key, version)) and of their deleted proposals ((key, proposal
    id)), by table: a record row not marked scrubbed or below its record's highest
    version, in both record tables; a field row of a scrubbed text holding a value, or
    below its record's highest version; a conflict row naming one (as
    `redaction.kind_record_scrubs` selects them); an edge with a quote supporting only
    them or the deleted proposals; one of the memory versions not redacted; a proposal
    still stored. One count() each, however many decisions, sequential; a table with none
    is absent."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": sorted(set(keys)),
        "rids": sorted(set(record_ids)),
        "vers": sorted({(*k[1:], v) for k, v in memory_versions}),
        "props": sorted({(*k[1:], p) for k, p in proposals}),
        "texts": list(SCRUBBED_FIELDS),
        "stamped": sorted({*record_ids, *(p for _k, p in proposals)}),
        "stamped_keys": sorted({*keys, *(k[4] for k, _p in proposals)}),
    }
    counts: dict[str, str] = {}
    if record_ids:
        for table in ("loom.memory_records", "loom.memory_record_versions"):
            counts[table] = f"SELECT count() AS n FROM {table} WHERE {_unsettled_records(table)}"
        counts["loom.memory_record_fields"] = (
            f"SELECT count() AS n FROM loom.memory_record_fields WHERE {_UNSETTLED_FIELDS}"
        )
        counts["loom.memory_record_conflicts"] = (
            f"SELECT count() AS n FROM loom.memory_record_conflicts WHERE {_UNSETTLED_CONFLICTS}"
        )
    if params["stamped"]:
        # A quote tagged one, or tagged none on an edge naming only them, as
        # `decision_sources.stamp_versions` empties them, a deleted proposal's as
        # `speaker_decisions.delete_proposals` stamps it; every state, as it reads them.
        # Record and proposal ids are unique to their key, so one list serves every key.
        counts["loom.decision_sources"] = (
            "SELECT count() AS n FROM loom.decision_sources FINAL WHERE"
            f" {_NS} AND memory_key IN {{stamped_keys:Array(String)}} AND arrayExists(q ->"
            " JSONExtractString(q, 'record_id') IN {stamped:Array(String)}"
            " OR (JSONExtractString(q, 'record_id') = '' AND notEmpty(record_ids)"
            " AND hasAll({stamped:Array(String)}, record_ids)), JSONExtractArrayRaw(quotes))"
        )
    if memory_versions:
        for table in ("loom.memory", "loom.memory_versions"):
            counts[table] = (
                f"SELECT count() AS n FROM {table} WHERE {_NS}"
                " AND (agent, user_id, session_id, memory_key, version)"
                " IN {vers:Array(Tuple(String, String, String, String, UInt64))}"
                " AND redacted_at IS NULL"
            )
    if proposals:
        counts["loom.decision_proposals"] = (
            f"SELECT count() AS n FROM loom.decision_proposals WHERE {_NS}"
            " AND (agent, user_id, session_id, memory_key, proposal_id)"
            " IN {props:Array(Tuple(String, String, String, String, String))}"
        )
    client = ch or _default_client()
    out: dict[str, int] = {}
    with sequential_reads():
        for table, sql in counts.items():
            r = await client.query_one(sql, params)
            if n := int((r or {}).get("n") or 0):
                out[table] = n
    return out


async def holding_of(
    org: str,
    namespace: str,
    person_keys: Sequence[str],
    keys: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> set[MemoryKey]:
    """The decisions at the memory keys `keys` of `namespace`, one per key and writer, a
    stored record row of which, of any status or version, holds one of `person_keys` as
    its owner or decision maker (`keys_holding`'s match). Sequential."""
    if not person_keys or not keys:
        return set()
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT DISTINCT memory_key, identity_agent, user_id, session_id"
            f" FROM loom.memory_records WHERE {_OF_KEYS} AND ({_HOLDS_PERSON})",
            {
                "org": org,
                "ns": namespace,
                "keys": sorted(set(keys)),
                "person_keys": sorted(set(person_keys)),
            },
        )
    return {_decision_key(namespace, r) for r in rows}


async def version_ids(
    org: str, versions: Sequence[tuple[MemoryKey, int]], *, ch: _CHClient | None = None
) -> dict[tuple[MemoryKey, int], str]:
    """(key, version) -> the memory id of each of `versions` of the memory rows at their
    keys: a key written again over a deleted head holds another id from then on.
    Sequential."""
    if not versions:
        return {}
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT DISTINCT namespace, agent, user_id, session_id, memory_key, version,"
            " toString(memory_id) AS memory_id FROM loom.memory_versions"
            " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
            " AND (namespace, agent, user_id, session_id, memory_key, version)"
            " IN {vers:Array(Tuple(String, String, String, String, String, UInt64))}",
            {
                "org": org,
                "nss": sorted({k[0] for k, _v in versions}),
                "vers": sorted({(*k, v) for k, v in versions}),
            },
        )
    return {
        (
            (
                str(r["namespace"]),
                str(r["agent"]),
                str(r["user_id"]),
                str(r["session_id"]),
                str(r["memory_key"]),
            ),
            int(r["version"]),
        ): str(r["memory_id"])
        for r in rows
    }
